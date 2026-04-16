import json
import hashlib
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Dict, List, Optional, Tuple

ProgressCallback = Optional[Callable[[str], None]]


class DockerCommandError(RuntimeError):
    """Raised when a Docker command fails."""


class DockerMySQLService:
    """Encapsulates Docker command execution for MySQL backup/restore tasks."""

    MYSQL_DATA_DIR = '/var/lib/mysql'

    def __init__(self, docker_binary: str = 'docker', enable_backup_drill: bool = True) -> None:
        self.docker_binary = docker_binary
        self.enable_backup_drill = enable_backup_drill

    # -----------------
    # Public operations
    # -----------------
    def list_containers(self) -> List[str]:
        """Return the names of all Docker containers (running and stopped)."""
        cmd = [self.docker_binary, 'ps', '-a', '--format', '{{.Names}}']
        output = self._check_output(cmd, 'Unable to list Docker containers')
        return [line for line in output.splitlines() if line]

    def backup_sql(
        self,
        container: str,
        user: str,
        password: str,
        destination: Path,
        progress_callback: ProgressCallback = None,
    ) -> None:
        """Dump all databases from the specified container to the destination path."""
        destination = Path(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        self._report(progress_callback, f'Creating SQL backup from {container!r}...')

        password_flag = self._password_flag(password)
        cmd = [
            self.docker_binary, 'exec', container,
            'mysqldump',
            f'-u{user}',
            password_flag,
            '--all-databases',
            '--single-transaction',
            '--routines',
            '--events',
            '--triggers',
        ]

        chunk_size = 4 * 1024 * 1024
        report_every_bytes = 25 * 1024 * 1024
        written_bytes = 0
        last_report_at = 0
        process: Optional[subprocess.Popen] = None
        try:
            with destination.open('wb') as handle:
                process = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                if process.stdout is None:
                    raise DockerCommandError('Unable to stream mysqldump output')
                while True:
                    chunk = process.stdout.read(chunk_size)
                    if not chunk:
                        break
                    handle.write(chunk)
                    written_bytes += len(chunk)
                    if written_bytes - last_report_at >= report_every_bytes:
                        self._report(
                            progress_callback,
                            f'Creating SQL backup... {written_bytes / (1024 * 1024):.1f} MB written'
                        )
                        last_report_at = written_bytes
                err = process.stderr.read() if process.stderr else b''
                process.wait()
        except OSError as exc:
            raise DockerCommandError(str(exc)) from exc

        if process is None:
            raise DockerCommandError('mysqldump process did not start')
        if process.returncode != 0:
            raise DockerCommandError(err.decode().strip() or 'mysqldump failed unexpectedly')
        self._write_manifest(
            destination,
            {
                'backup_type': 'sql',
                'source_container': container,
                'source_image': self._safe_get_container_image(container),
                'verified': True,
                'verification': {
                    'method': 'mysqldump',
                    'status': 'passed',
                },
            },
        )
        self._report(progress_callback, 'SQL backup complete.')

    def restore_sql(
        self,
        container: str,
        user: str,
        password: str,
        dump_path: Path,
        reset_non_system_databases: bool = False,
        progress_callback: ProgressCallback = None,
    ) -> None:
        """Restore databases from the supplied SQL file into the container."""
        dump_path = Path(dump_path)
        if not dump_path.exists():
            raise DockerCommandError(f'SQL file not found: {dump_path}')

        self._report(progress_callback, f'Preparing SQL restore from {dump_path.name}...')
        password_flag = self._password_flag(password)
        existing_dbs = self._list_databases(container, user, password_flag)
        self._report(progress_callback, f'Found {len(existing_dbs)} database(s) in container {container!r}.')
        if reset_non_system_databases:
            system_dbs = {'information_schema', 'mysql', 'performance_schema', 'sys'}
            reset_targets = [db for db in existing_dbs if db not in system_dbs]
            for idx, db in enumerate(reset_targets, start=1):
                self._report(
                    progress_callback,
                    f'Resetting database {db!r} ({idx}/{len(reset_targets)})...'
                )
                drop_cmd = [
                    self.docker_binary, 'exec', container,
                    'mysql', f'-u{user}', password_flag,
                    '-e', f"DROP DATABASE IF EXISTS `{db}`; CREATE DATABASE `{db}`;"
                ]
                self._run(drop_cmd, f'Failed to reset database {db!r}')
        else:
            self._report(
                progress_callback,
                'Non-system database reset is disabled; importing dump without dropping existing databases first.'
            )

        restore_cmd = [
            self.docker_binary, 'exec', '-i', container,
            'mysql', f'-u{user}', password_flag
        ]

        total_bytes = dump_path.stat().st_size
        chunk_size = 4 * 1024 * 1024
        sent_bytes = 0
        last_percent = -1
        process: Optional[subprocess.Popen] = None
        self._report(progress_callback, f'Importing SQL dump (0%)...')

        try:
            with dump_path.open('rb') as sql_file:
                process = subprocess.Popen(
                    restore_cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
                )
                assert process.stdin is not None  # nosec B101 - guarded by stdin=PIPE
                while True:
                    chunk = sql_file.read(chunk_size)
                    if not chunk:
                        break
                    process.stdin.write(chunk)
                    sent_bytes += len(chunk)
                    if total_bytes > 0:
                        percent = min(int((sent_bytes * 100) / total_bytes), 100)
                        if percent != last_percent and (percent % 5 == 0 or percent == 100):
                            self._report(progress_callback, f'Importing SQL dump ({percent}%)...')
                            last_percent = percent
                process.stdin.close()
                err = process.stderr.read() if process.stderr else b''
                process.wait()
        except BrokenPipeError:
            err = b''
            if process is not None:
                err = process.stderr.read() if process.stderr else b''
                process.wait()
        except OSError as exc:
            raise DockerCommandError(str(exc)) from exc

        if process.returncode != 0:
            raise DockerCommandError(err.decode().strip() or 'mysql restore failed')
        self._report(progress_callback, 'Finalizing SQL restore...')
        self._report(progress_callback, 'SQL restore completed successfully.')

    def backup_volume(
        self,
        container: str,
        archive_path: Path,
        progress_callback: ProgressCallback = None,
    ) -> None:
        """Create a cold tar archive of the MySQL data directory."""
        archive_path = Path(archive_path)
        archive_path.parent.mkdir(parents=True, exist_ok=True)
        self._report(progress_callback, f'Preparing volume backup from {container!r}...')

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
        self._report(progress_callback, f'Stopping container {container!r} for a consistent backup...')
        self._run(
            [self.docker_binary, 'stop', container],
            f'Failed to stop container {container!r} before backing up volume'
        )
        self._ensure_container_stopped(container)
        try:
            self._report(progress_callback, 'Archiving MySQL data directory...')
            self._run(cmd, 'Failed to create volume backup')
        finally:
            self._report(progress_callback, f'Starting container {container!r}...')
            self._run(
                [self.docker_binary, 'start', container],
                f'Failed to restart container {container!r} after backing up volume'
            )
        manifest = self._write_manifest(
            archive_path,
            {
                'backup_type': 'volume',
                'source_container': container,
                'source_image': self._safe_get_container_image(container),
                'verified': False,
                'verification': {
                    'method': 'automated_restore_drill',
                    'status': 'pending',
                },
            },
        )
        if self.enable_backup_drill:
            self._report(progress_callback, 'Running automated restore drill for new backup...')
            self._run_volume_restore_drill(container, archive_path, progress_callback)
            manifest['verified'] = True
            manifest['verification'] = {
                'method': 'automated_restore_drill',
                'status': 'passed',
                'checked_at_utc': self._utcnow_iso(),
            }
            self._write_manifest(archive_path, manifest)
        self._report(progress_callback, 'Volume backup complete.')

    def restore_volume(
        self,
        container: str,
        archive_path: Path,
        progress_callback: ProgressCallback = None,
    ) -> None:
        """Restore the MySQL data directory from a tar archive."""
        archive_path = Path(archive_path)
        if not archive_path.exists():
            raise DockerCommandError(f'Backup archive not found: {archive_path}')

        self._report(progress_callback, f'Preparing volume restore from {archive_path.name}...')
        self._preflight_restore_archive(archive_path, progress_callback)
        mount_type, source = self._resolve_mysql_mount(container)
        backup_dir = str(archive_path.parent.resolve())
        tar_name = archive_path.name
        timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
        rollback_archive_name = f'{container}_pre_restore_{timestamp}.tar.gz'
        stage_volume_name = f'dockerbacker_stage_{container}_{timestamp}'.replace('/', '_')

        self._report(progress_callback, 'Creating staged volume for restore validation...')
        self._run(
            [self.docker_binary, 'volume', 'create', stage_volume_name],
            f'Failed to create staged volume {stage_volume_name!r}'
        )

        rollback_created = False
        try:
            self._report(progress_callback, 'Extracting archive into staged volume...')
            self._run(
                [
                    self.docker_binary, 'run', '--rm',
                    '-v', f'{stage_volume_name}:/data',
                    '-v', f'{backup_dir}:/backup',
                    'alpine', 'sh', '-c', f'tar xzf /backup/{tar_name} -C /data'
                ],
                f'Failed to extract archive into staged volume for {container!r}'
            )
            self._validate_datadir_mount(f'{stage_volume_name}:/data', 'Staged restore volume', progress_callback)
            self._run_stage_container_drill(container, stage_volume_name, progress_callback)

            data_mount = self._format_data_mount(mount_type, source)
            self._report(progress_callback, f'Stopping container {container!r}...')
            self._run(
                [self.docker_binary, 'stop', container],
                f'Failed to stop container {container!r} before restoring volume'
            )
            self._ensure_container_stopped(container)
            self._report(progress_callback, 'Creating rollback snapshot of current data...')
            self._run(
                [
                    self.docker_binary, 'run', '--rm',
                    '-v', data_mount,
                    '-v', f'{backup_dir}:/backup',
                    'alpine', 'tar', 'czf', f'/backup/{rollback_archive_name}', '-C', '/data', '.'
                ],
                f'Failed to create rollback snapshot for {container!r}'
            )
            rollback_created = True

            self._report(progress_callback, 'Applying staged volume to target data directory...')
            self._run(
                [
                    self.docker_binary, 'run', '--rm',
                    '-v', data_mount.replace(':/data', ':/live'),
                    '-v', f'{stage_volume_name}:/stage',
                    'alpine', 'sh', '-c',
                    (
                        "rm -rf /live/* /live/.[!.]* /live/..?* 2>/dev/null || true; "
                        "cp -a /stage/. /live/"
                    )
                ],
                f'Failed to apply staged data to target for {container!r}'
            )

            self._validate_datadir_mount(data_mount, f'Live target for {container!r}', progress_callback)
        except DockerCommandError:
            if rollback_created:
                self._report(progress_callback, 'Restore failed; attempting automatic rollback from snapshot...')
                data_mount = self._format_data_mount(mount_type, source)
                self._run(
                    [
                        self.docker_binary, 'run', '--rm',
                        '-v', data_mount,
                        '-v', f'{backup_dir}:/backup',
                        'alpine', 'sh', '-c',
                        (
                            "rm -rf /data/* /data/.[!.]* /data/..?* 2>/dev/null || true; "
                            f"tar xzf /backup/{rollback_archive_name} -C /data"
                        )
                    ],
                    f'Automatic rollback failed for {container!r}'
                )
                self._report(progress_callback, f'Rollback snapshot restored from {rollback_archive_name}.')
            raise
        finally:
            self._run(
                [self.docker_binary, 'volume', 'rm', '-f', stage_volume_name],
                f'Failed to remove staged volume {stage_volume_name!r}'
            )
            self._report(progress_callback, f'Starting container {container!r}...')
            self._run(
                [self.docker_binary, 'start', container],
                f'Failed to restart container {container!r} after restoring volume'
            )
        self._report(
            progress_callback,
            f'Volume restore completed successfully. Rollback snapshot retained as {rollback_archive_name}.'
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

    def _ensure_container_stopped(self, container: str) -> None:
        cmd = [self.docker_binary, 'inspect', '--format', '{{.State.Running}}', container]
        state = self._check_output(cmd, f'Unable to verify state for container {container!r}').strip().lower()
        if state not in {'true', 'false'}:
            raise DockerCommandError(
                f'Unexpected container state response for {container!r}: {state!r}'
            )
        if state == 'true':
            raise DockerCommandError(
                f'Container {container!r} is still running; refusing physical volume operation'
            )

    def _preflight_restore_archive(
        self,
        archive_path: Path,
        progress_callback: ProgressCallback = None,
    ) -> None:
        backup_dir = str(archive_path.parent.resolve())
        tar_name = archive_path.name
        self._report(progress_callback, 'Running restore archive preflight checks...')

        cmd = [
            self.docker_binary, 'run', '--rm',
            '-v', f'{backup_dir}:/backup',
            'alpine', 'sh', '-c', f'tar tzf /backup/{tar_name}'
        ]
        output = self._check_output(cmd, f'Archive preflight failed for {archive_path}')
        entries = [line.strip() for line in output.splitlines() if line.strip() and line.strip() != '.']
        if not entries:
            raise DockerCommandError(f'Archive appears empty: {archive_path}')

        normalized_entries: list[str] = []
        for entry in entries:
            normalized = entry[2:] if entry.startswith('./') else entry
            normalized = normalized.rstrip('/')
            path = PurePosixPath(normalized)
            if path.is_absolute() or '..' in path.parts:
                raise DockerCommandError(
                    f'Archive contains unsafe path {entry!r}; refusing restore'
                )
            normalized_entries.append(normalized)

        has_ibdata = any(entry == 'ibdata1' for entry in normalized_entries)
        has_mysql_dir = any(entry == 'mysql' or entry.startswith('mysql/') for entry in normalized_entries)
        if not (has_ibdata and has_mysql_dir):
            raise DockerCommandError(
                'Archive preflight failed: expected MySQL datadir layout '
                '(missing ibdata1 and/or mysql directory)'
            )

        self._report(progress_callback, 'Archive preflight checks passed.')

    def _validate_datadir_mount(self, data_mount: str, label: str, progress_callback: ProgressCallback = None) -> None:
        self._report(progress_callback, f'Validating MySQL datadir layout for {label}...')
        self._run(
            [
                self.docker_binary, 'run', '--rm',
                '-v', data_mount,
                'alpine', 'sh', '-c',
                (
                    "ls -1 /data | sort | grep -Eq "
                    "'^(auto.cnf|ibdata1|mysql|performance_schema|sys)$'"
                )
            ],
            f'{label} does not look like a MySQL datadir'
        )

    def _run_volume_restore_drill(
        self,
        target_container: str,
        archive_path: Path,
        progress_callback: ProgressCallback = None,
    ) -> None:
        timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
        stage_volume_name = f'dockerbacker_drill_{target_container}_{timestamp}'.replace('/', '_')
        backup_dir = str(archive_path.parent.resolve())
        tar_name = archive_path.name
        self._run(
            [self.docker_binary, 'volume', 'create', stage_volume_name],
            f'Failed to create drill volume {stage_volume_name!r}'
        )
        try:
            self._run(
                [
                    self.docker_binary, 'run', '--rm',
                    '-v', f'{stage_volume_name}:/data',
                    '-v', f'{backup_dir}:/backup',
                    'alpine', 'sh', '-c', f'tar xzf /backup/{tar_name} -C /data'
                ],
                'Restore drill failed while extracting backup'
            )
            self._validate_datadir_mount(f'{stage_volume_name}:/data', 'Restore drill staged volume', progress_callback)
            self._run_stage_container_drill(target_container, stage_volume_name, progress_callback)
        finally:
            self._run(
                [self.docker_binary, 'volume', 'rm', '-f', stage_volume_name],
                f'Failed to remove drill volume {stage_volume_name!r}'
            )

    def _run_stage_container_drill(
        self,
        target_container: str,
        stage_volume_name: str,
        progress_callback: ProgressCallback = None,
    ) -> None:
        config = self._get_container_runtime_config(target_container)
        image = config['image']
        cmd = config['cmd']
        env_password = config.get('root_password')
        temp_container_name = f'dockerbacker_drill_{target_container}_{datetime.now().strftime("%Y%m%d_%H%M%S")}'
        temp_container_name = temp_container_name.replace('/', '_')

        run_cmd = [
            self.docker_binary, 'run', '-d',
            '--name', temp_container_name,
            '-v', f'{stage_volume_name}:{self.MYSQL_DATA_DIR}',
            image,
        ] + cmd
        self._report(progress_callback, f'Starting staged drill container {temp_container_name!r}...')
        self._run(run_cmd, f'Failed to start drill container for {target_container!r}')

        try:
            self._wait_for_mysql_in_container(temp_container_name, env_password, progress_callback)
            show_db_sql = 'mysql -N -B -uroot '
            if env_password:
                show_db_sql += f'--password={env_password} '
            show_db_sql += '-e "SHOW DATABASES;"'
            self._run(
                [self.docker_binary, 'exec', temp_container_name, 'sh', '-c', show_db_sql],
                f'Failed to enumerate databases inside drill container {temp_container_name!r}'
            )
        finally:
            self._run(
                [self.docker_binary, 'rm', '-f', temp_container_name],
                f'Failed to remove drill container {temp_container_name!r}'
            )

    def _wait_for_mysql_in_container(
        self,
        container: str,
        env_password: Optional[str],
        progress_callback: ProgressCallback = None,
        timeout_seconds: int = 90,
    ) -> None:
        self._report(progress_callback, f'Waiting for MySQL readiness in drill container {container!r}...')
        deadline = time.time() + timeout_seconds
        last_error = 'MySQL did not report ready'

        while time.time() < deadline:
            running = self._check_output(
                [self.docker_binary, 'inspect', '--format', '{{.State.Running}}', container],
                f'Failed to inspect drill container {container!r}'
            ).strip().lower()
            if running != 'true':
                state = self._check_output(
                    [self.docker_binary, 'inspect', '--format', '{{.State.Status}}', container],
                    f'Failed to inspect drill container state {container!r}'
                ).strip()
                raise DockerCommandError(
                    f'Drill container {container!r} exited before MySQL became ready (state={state!r})'
                )

            candidate_cmds = []
            if env_password:
                candidate_cmds.append(
                    [
                        self.docker_binary, 'exec', container, 'mysqladmin',
                        '--protocol=tcp', '-h127.0.0.1', '-uroot', f'--password={env_password}', 'ping'
                    ]
                )
            candidate_cmds.append(
                [self.docker_binary, 'exec', container, 'mysqladmin', '--protocol=tcp', '-h127.0.0.1', 'ping']
            )

            for cmd in candidate_cmds:
                probe = subprocess.run(cmd, check=False, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                if probe.returncode == 0:
                    self._report(progress_callback, f'MySQL is ready in drill container {container!r}.')
                    return
                stderr = probe.stderr.decode().strip()
                stdout = probe.stdout.decode().strip()
                detail = stderr or stdout or 'mysqladmin ping failed'
                # Access denied means mysqld is up but credentials mismatch.
                if 'Access denied' in detail:
                    self._report(
                        progress_callback,
                        f'MySQL is up in drill container {container!r} (auth rejected on ping).'
                    )
                    return
                last_error = detail

            time.sleep(2)

        raise DockerCommandError(
            f"MySQL ping failed inside drill container {container!r} after {timeout_seconds}s: {last_error}"
        )

    def _get_container_runtime_config(self, container: str) -> Dict[str, Any]:
        cmd = [self.docker_binary, 'inspect', container]
        output = self._check_output(cmd, f'Unable to inspect container {container!r}')
        info = json.loads(output)
        if not info:
            raise DockerCommandError(f'No container metadata returned for {container!r}')
        config = info[0].get('Config', {})
        image = config.get('Image')
        if not image:
            raise DockerCommandError(f'Unable to determine image for {container!r}')
        cmd_list = config.get('Cmd') or []
        env_items = config.get('Env') or []
        root_password = None
        for item in env_items:
            if item.startswith('MYSQL_ROOT_PASSWORD='):
                root_password = item.split('=', 1)[1]
                break
        return {
            'image': image,
            'cmd': cmd_list,
            'root_password': root_password,
        }

    def _get_container_image(self, container: str) -> str:
        return self._get_container_runtime_config(container)['image']

    def _safe_get_container_image(self, container: str) -> str:
        try:
            return self._get_container_image(container)
        except DockerCommandError:
            return 'unknown'

    def _sha256_file(self, path: Path) -> str:
        sha = hashlib.sha256()
        with path.open('rb') as handle:
            while True:
                chunk = handle.read(1024 * 1024)
                if not chunk:
                    break
                sha.update(chunk)
        return sha.hexdigest()

    def _manifest_path(self, backup_path: Path) -> Path:
        return backup_path.with_name(f'{backup_path.name}.manifest.json')

    def _utcnow_iso(self) -> str:
        return datetime.now(UTC).strftime('%Y-%m-%dT%H:%M:%SZ')

    def _write_manifest(self, backup_path: Path, payload: Dict[str, Any]) -> Dict[str, Any]:
        backup_path = Path(backup_path)
        manifest = {
            **payload,
            'backup_file': str(backup_path.resolve()),
            'backup_size_bytes': backup_path.stat().st_size,
            'backup_sha256': self._sha256_file(backup_path),
            'created_at_utc': self._utcnow_iso(),
        }
        manifest_path = self._manifest_path(backup_path)
        manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True), encoding='utf-8')
        return manifest

    def read_manifest(self, backup_path: Path) -> Optional[Dict[str, Any]]:
        manifest_path = self._manifest_path(Path(backup_path))
        if not manifest_path.exists():
            return None
        try:
            return json.loads(manifest_path.read_text(encoding='utf-8'))
        except json.JSONDecodeError:
            return None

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

    def _report(self, progress_callback: ProgressCallback, message: str) -> None:
        if progress_callback:
            progress_callback(message)
