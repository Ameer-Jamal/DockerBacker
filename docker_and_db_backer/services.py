import json
import subprocess
from pathlib import Path
from typing import List, Tuple


class DockerCommandError(RuntimeError):
    """Raised when a Docker command fails."""


class DockerMySQLService:
    """Encapsulates Docker command execution for MySQL backup/restore tasks."""

    MYSQL_DATA_DIR = '/var/lib/mysql'

    def __init__(self, docker_binary: str = 'docker') -> None:
        self.docker_binary = docker_binary

    # -----------------
    # Public operations
    # -----------------
    def list_containers(self) -> List[str]:
        """Return the names of all Docker containers (running and stopped)."""
        cmd = [self.docker_binary, 'ps', '-a', '--format', '{{.Names}}']
        output = self._check_output(cmd, 'Unable to list Docker containers')
        return [line for line in output.splitlines() if line]

    def backup_sql(self, container: str, user: str, password: str, destination: Path) -> None:
        """Dump all databases from the specified container to the destination path."""
        destination = Path(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)

        password_flag = self._password_flag(password)
        cmd = [
            self.docker_binary, 'exec', container,
            'mysqldump', f'-u{user}', password_flag, '--all-databases'
        ]

        try:
            with destination.open('wb') as handle:
                process = subprocess.Popen(cmd, stdout=handle, stderr=subprocess.PIPE)
                _, err = process.communicate()
        except OSError as exc:
            raise DockerCommandError(str(exc)) from exc

        if process.returncode != 0:
            raise DockerCommandError(err.decode().strip() or 'mysqldump failed unexpectedly')

    def restore_sql(self, container: str, user: str, password: str, dump_path: Path) -> None:
        """Restore databases from the supplied SQL file into the container."""
        dump_path = Path(dump_path)
        if not dump_path.exists():
            raise DockerCommandError(f'SQL file not found: {dump_path}')

        password_flag = self._password_flag(password)
        existing_dbs = self._list_databases(container, user, password_flag)
        system_dbs = {'information_schema', 'mysql', 'performance_schema', 'sys'}
        for db in existing_dbs:
            if db in system_dbs:
                continue
            drop_cmd = [
                self.docker_binary, 'exec', container,
                'mysql', f'-u{user}', password_flag,
                '-e', f"DROP DATABASE IF EXISTS `{db}`; CREATE DATABASE `{db}`;"
            ]
            self._run(drop_cmd, f'Failed to reset database {db!r}')

        restore_cmd = [
            self.docker_binary, 'exec', '-i', container,
            'mysql', f'-u{user}', password_flag
        ]

        try:
            with dump_path.open('rb') as sql_file:
                process = subprocess.Popen(
                    restore_cmd, stdin=sql_file, stdout=subprocess.PIPE, stderr=subprocess.PIPE
                )
                _, err = process.communicate()
        except OSError as exc:
            raise DockerCommandError(str(exc)) from exc

        if process.returncode != 0:
            raise DockerCommandError(err.decode().strip() or 'mysql restore failed')

    def backup_volume(self, container: str, archive_path: Path) -> None:
        """Create a tar archive of the MySQL data directory mounted into a container."""
        archive_path = Path(archive_path)
        archive_path.parent.mkdir(parents=True, exist_ok=True)

        mount_type, source = self._resolve_mysql_mount(container)
        data_mount = self._format_data_mount(mount_type, source)

        backup_dir = str(archive_path.parent.resolve())
        tar_name = archive_path.name
        cmd = [
            self.docker_binary, 'run', '--rm',
            '-v', data_mount,
            '-v', f'{backup_dir}:/backup',
            'alpine', 'tar', 'czf', f'/backup/{tar_name}', '-C', '/data', '.'
        ]
        self._run(cmd, 'Failed to create volume backup')

    def restore_volume(self, container: str, archive_path: Path) -> None:
        """Restore the MySQL data directory from a tar archive."""
        archive_path = Path(archive_path)
        if not archive_path.exists():
            raise DockerCommandError(f'Backup archive not found: {archive_path}')

        mount_type, source = self._resolve_mysql_mount(container)
        data_mount = self._format_data_mount(mount_type, source)

        backup_dir = str(archive_path.parent.resolve())
        tar_name = archive_path.name

        self._run(
            [self.docker_binary, 'stop', container],
            f'Failed to stop container {container!r} before restoring volume'
        )

        try:
            self._run(
                [
                    self.docker_binary, 'run', '--rm',
                    '-v', data_mount,
                    '-v', f'{backup_dir}:/backup',
                    'alpine', 'sh', '-c', f'tar xzf /backup/{tar_name} -C /data'
                ],
                f'Failed to restore volume data for {container!r}'
            )
        finally:
            self._run(
                [self.docker_binary, 'start', container],
                f'Failed to restart container {container!r} after restoring volume'
            )

    # --------------------
    # Internal helpers
    # --------------------
    def _password_flag(self, password: str) -> str:
        return f'--password={password}' if password else '--password='

    def _list_databases(self, container: str, user: str, password_flag: str) -> List[str]:
        cmd = [
            self.docker_binary, 'exec', container,
            'mysql', f'-u{user}', password_flag, '-e', 'SHOW DATABASES;'
        ]
        output = self._check_output(cmd, 'Failed to enumerate databases')
        return [db.strip() for db in output.splitlines()[1:] if db.strip()]

    def _resolve_mysql_mount(self, container: str) -> Tuple[str, str]:
        cmd = [self.docker_binary, 'inspect', container]
        output = self._check_output(cmd, f'Unable to inspect container {container!r}')
        info = json.loads(output)
        mounts = info[0].get('Mounts', []) if info else []
        for mount in mounts:
            if mount.get('Destination') == self.MYSQL_DATA_DIR:
                mount_type = mount.get('Type')
                if mount_type == 'volume' and mount.get('Name'):
                    return mount_type, mount['Name']
                if mount_type == 'bind' and mount.get('Source'):
                    return mount_type, mount['Source']
        raise DockerCommandError(
            f'No mount targeting {self.MYSQL_DATA_DIR!r} found on container {container!r}'
        )

    def _format_data_mount(self, mount_type: str, source: str) -> str:
        if mount_type == 'volume':
            return f'{source}:/data'
        resolved = str(Path(source).resolve())
        return f'{resolved}:/data'

    def _run(self, cmd: List[str], error_message: str) -> subprocess.CompletedProcess:
        completed = subprocess.run(
            cmd, check=False, stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )
        if completed.returncode != 0:
            stderr = completed.stderr.decode().strip()
            stdout = completed.stdout.decode().strip()
            detail = stderr or stdout or f'Command failed: {" ".join(cmd)}'
            raise DockerCommandError(f'{error_message}: {detail}')
        return completed

    def _check_output(self, cmd: List[str], error_message: str) -> str:
        try:
            output = subprocess.check_output(cmd, stderr=subprocess.PIPE)
        except subprocess.CalledProcessError as exc:
            stderr = exc.stderr.decode().strip()
            raise DockerCommandError(f'{error_message}: {stderr or str(exc)}') from exc
        return output.decode()
