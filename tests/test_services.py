import json
import io
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from docker_and_db_backer.services import DockerCommandError, DockerMySQLService


class DockerMySQLServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.service = DockerMySQLService(docker_binary='docker', enable_backup_drill=False)

    @patch.object(DockerMySQLService, '_safe_get_container_image', return_value='img')
    @patch('docker_and_db_backer.services.subprocess.Popen')
    def test_backup_sql_uses_non_interactive_password_flag_for_empty_password(
        self,
        mock_popen: MagicMock,
        _mock_image: MagicMock,
    ) -> None:
        class _FakePopen:
            def __init__(self) -> None:
                self.stdout = io.BytesIO(b'CREATE DATABASE testdb;')
                self.stderr = io.BytesIO(b'')
                self.returncode = 0

            def wait(self) -> int:
                self.returncode = 0
                return 0

        mock_popen.return_value = _FakePopen()

        with tempfile.TemporaryDirectory() as tmpdir:
            destination = Path(tmpdir) / 'dump.sql'
            self.service.backup_sql('mysql', 'root', '', destination)

        cmd = mock_popen.call_args[0][0]
        self.assertIn('--password=', cmd)
        self.assertNotIn('-p', cmd, 'Legacy -p flag would cause interactive password prompt')

    @patch.object(DockerMySQLService, '_safe_get_container_image', return_value='img')
    @patch('docker_and_db_backer.services.subprocess.Popen')
    def test_backup_sql_reports_progress_messages(
        self,
        mock_popen: MagicMock,
        _mock_image: MagicMock,
    ) -> None:
        class _FakePopen:
            def __init__(self) -> None:
                self.stdout = io.BytesIO(b'X' * (30 * 1024 * 1024))
                self.stderr = io.BytesIO(b'')
                self.returncode = 0

            def wait(self) -> int:
                self.returncode = 0
                return 0

        mock_popen.return_value = _FakePopen()
        updates: list[str] = []

        with tempfile.TemporaryDirectory() as tmpdir:
            destination = Path(tmpdir) / 'dump.sql'
            self.service.backup_sql('mysql', 'root', 'pw', destination, progress_callback=updates.append)

        self.assertTrue(any('Creating SQL backup from' in message for message in updates))
        self.assertTrue(any('MB written' in message for message in updates))
        self.assertTrue(any('SQL backup complete' in message for message in updates))

    @patch('docker_and_db_backer.services.subprocess.run')
    @patch('docker_and_db_backer.services.subprocess.check_output')
    def test_backup_volume_supports_named_volume(self, mock_check_output: MagicMock, mock_run: MagicMock) -> None:
        inspect_payload = [{
            'Mounts': [{
                'Destination': '/var/lib/mysql',
                'Type': 'volume',
                'Name': 'mysql-data-volume'
            }]
        }]
        mock_check_output.side_effect = [json.dumps(inspect_payload).encode(), b'false', json.dumps(inspect_payload).encode()]
        mock_run.return_value = subprocess.CompletedProcess(args=[], returncode=0, stdout=b'', stderr=b'')

        with tempfile.TemporaryDirectory() as tmpdir:
            archive = Path(tmpdir) / 'backup.tar.gz'
            archive.write_bytes(b'mock backup')
            self.service.backup_volume('mysql', archive)

        commands = [invocation.args[0] for invocation in mock_run.call_args_list]
        self.assertEqual(commands[0][:2], ['docker', 'stop'])
        self.assertEqual(commands[-1][:2], ['docker', 'start'])
        backup_cmd = commands[1]
        self.assertIn('mysql-data-volume:/data', backup_cmd)

    @patch('docker_and_db_backer.services.subprocess.run')
    @patch('docker_and_db_backer.services.subprocess.check_output')
    def test_backup_volume_supports_bind_mount(self, mock_check_output: MagicMock, mock_run: MagicMock) -> None:
        data_path = '/tmp/mysql-data'
        inspect_payload = [{
            'Mounts': [{
                'Destination': '/var/lib/mysql',
                'Type': 'bind',
                'Source': data_path
            }]
        }]
        mock_check_output.side_effect = [json.dumps(inspect_payload).encode(), b'false', json.dumps(inspect_payload).encode()]
        mock_run.return_value = subprocess.CompletedProcess(args=[], returncode=0, stdout=b'', stderr=b'')

        with tempfile.TemporaryDirectory() as tmpdir:
            archive = Path(tmpdir) / 'backup.tar.gz'
            archive.write_bytes(b'mock backup')
            self.service.backup_volume('mysql', archive)

        commands = [invocation.args[0] for invocation in mock_run.call_args_list]
        self.assertEqual(commands[0][:2], ['docker', 'stop'])
        self.assertEqual(commands[-1][:2], ['docker', 'start'])
        invoked_cmd = commands[1]
        self.assertTrue(
            any(part.startswith(f'{Path(data_path).resolve()}:') for part in invoked_cmd),
            'Bind mount source should map to /data inside the helper container',
        )

    @patch('docker_and_db_backer.services.subprocess.run')
    @patch('docker_and_db_backer.services.subprocess.check_output')
    def test_backup_volume_reports_progress_messages(self, mock_check_output: MagicMock, mock_run: MagicMock) -> None:
        inspect_payload = [{
            'Mounts': [{
                'Destination': '/var/lib/mysql',
                'Type': 'volume',
                'Name': 'mysql-data-volume'
            }]
        }]
        mock_check_output.side_effect = [json.dumps(inspect_payload).encode(), b'false', json.dumps(inspect_payload).encode()]
        mock_run.return_value = subprocess.CompletedProcess(args=[], returncode=0, stdout=b'', stderr=b'')

        updates: list[str] = []
        with tempfile.TemporaryDirectory() as tmpdir:
            archive = Path(tmpdir) / 'backup.tar.gz'
            archive.write_bytes(b'mock backup')
            self.service.backup_volume('mysql', archive, progress_callback=updates.append)

        self.assertTrue(any('Preparing volume backup' in message for message in updates))
        self.assertTrue(any('Stopping container' in message for message in updates))
        self.assertTrue(any('Archiving MySQL data directory' in message for message in updates))
        self.assertTrue(any('Starting container' in message for message in updates))
        self.assertTrue(any('Volume backup complete' in message for message in updates))

    @patch('docker_and_db_backer.services.subprocess.run')
    @patch('docker_and_db_backer.services.subprocess.check_output')
    @patch.object(DockerMySQLService, '_run_stage_container_drill')
    def test_restore_volume_stops_and_restarts_container(
        self,
        _mock_drill: MagicMock,
        mock_check_output: MagicMock,
        mock_run: MagicMock,
    ) -> None:
        inspect_payload = [{
            'Mounts': [{
                'Destination': '/var/lib/mysql',
                'Type': 'volume',
                'Name': 'mysql-data-volume'
            }]
        }]
        mock_check_output.side_effect = [
            b'./ibdata1\n./mysql/\n',
            json.dumps(inspect_payload).encode(),
            b'false',
        ]
        mock_run.return_value = subprocess.CompletedProcess(args=[], returncode=0, stdout=b'', stderr=b'')

        with tempfile.TemporaryDirectory() as tmpdir:
            archive = Path(tmpdir) / 'backup.tar.gz'
            archive.touch()
            self.service.restore_volume('mysql', archive)

        commands = [invocation.args[0] for invocation in mock_run.call_args_list]
        self.assertEqual(commands[0][:2], ['docker', 'volume'])
        self.assertEqual(commands[-1][:2], ['docker', 'start'])
        self.assertTrue(
            any('tar' in cmd and 'czf' in cmd for cmd in commands),
            'Restore should create a rollback snapshot before mutating live data',
        )
        self.assertTrue(
            any('rm -rf /live/*' in ' '.join(cmd) for cmd in commands),
            'Restore should clean live target before copying staged data',
        )
        self.assertTrue(
            any('grep -Eq' in ' '.join(cmd) for cmd in commands),
            'Restore should validate extracted datadir before restart',
        )

    @patch('docker_and_db_backer.services.subprocess.run')
    @patch('docker_and_db_backer.services.subprocess.check_output')
    @patch.object(DockerMySQLService, '_run_stage_container_drill')
    def test_restore_volume_reports_progress_messages(
        self,
        _mock_drill: MagicMock,
        mock_check_output: MagicMock,
        mock_run: MagicMock,
    ) -> None:
        inspect_payload = [{
            'Mounts': [{
                'Destination': '/var/lib/mysql',
                'Type': 'volume',
                'Name': 'mysql-data-volume'
            }]
        }]
        mock_check_output.side_effect = [
            b'./ibdata1\n./mysql/\n',
            json.dumps(inspect_payload).encode(),
            b'false',
        ]
        mock_run.return_value = subprocess.CompletedProcess(args=[], returncode=0, stdout=b'', stderr=b'')

        updates: list[str] = []
        with tempfile.TemporaryDirectory() as tmpdir:
            archive = Path(tmpdir) / 'backup.tar.gz'
            archive.touch()
            self.service.restore_volume('mysql', archive, progress_callback=updates.append)

        self.assertTrue(any('Preparing volume restore' in message for message in updates))
        self.assertTrue(any('preflight checks' in message.lower() for message in updates))
        self.assertTrue(any('Stopping container' in message for message in updates))
        self.assertTrue(any('Creating rollback snapshot' in message for message in updates))
        self.assertTrue(any('Applying staged volume to target data directory' in message for message in updates))
        self.assertTrue(any('Extracting archive' in message for message in updates))
        self.assertTrue(any('Validating MySQL datadir layout for Live target' in message for message in updates))
        self.assertTrue(any('Starting container' in message for message in updates))
        self.assertTrue(any('completed successfully' in message for message in updates))

    @patch('docker_and_db_backer.services.subprocess.run')
    @patch('docker_and_db_backer.services.subprocess.check_output')
    def test_restore_volume_rejects_archive_without_required_mysql_layout(
        self,
        mock_check_output: MagicMock,
        mock_run: MagicMock,
    ) -> None:
        # Missing ibdata1/mysql directory should fail during preflight before any mutation.
        mock_check_output.return_value = b'./random.txt\n'
        mock_run.return_value = subprocess.CompletedProcess(args=[], returncode=0, stdout=b'', stderr=b'')

        with tempfile.TemporaryDirectory() as tmpdir:
            archive = Path(tmpdir) / 'backup.tar.gz'
            archive.touch()
            with self.assertRaises(DockerCommandError):
                self.service.restore_volume('mysql', archive)

        self.assertEqual(mock_run.call_count, 0, 'Preflight failure must occur before stop/mutation commands')

    @patch.object(DockerMySQLService, '_list_databases', return_value=[])
    @patch('docker_and_db_backer.services.subprocess.Popen')
    def test_restore_sql_reports_progress_messages(
        self,
        mock_popen: MagicMock,
        _mock_list_databases: MagicMock,
    ) -> None:
        class _FakePopen:
            def __init__(self) -> None:
                self.stdin = io.BytesIO()
                self.stderr = io.BytesIO(b'')
                self.returncode = 0

            def wait(self) -> int:
                self.returncode = 0
                return 0

        mock_popen.return_value = _FakePopen()

        updates: list[str] = []
        with tempfile.TemporaryDirectory() as tmpdir:
            dump_path = Path(tmpdir) / 'dump.sql'
            dump_path.write_bytes(b'CREATE DATABASE testdb;')
            self.service.restore_sql('mysql', 'root', 'pw', dump_path, progress_callback=updates.append)

        self.assertTrue(any('Preparing SQL restore' in message for message in updates))
        self.assertTrue(any('Importing SQL dump' in message for message in updates))
        self.assertTrue(any('completed successfully' in message for message in updates))

    @patch('docker_and_db_backer.services.subprocess.Popen')
    @patch.object(DockerMySQLService, '_run')
    @patch.object(DockerMySQLService, '_list_databases', return_value=['engine', 'mysql'])
    def test_restore_sql_does_not_reset_databases_by_default(
        self,
        _mock_list_databases: MagicMock,
        mock_run: MagicMock,
        mock_popen: MagicMock,
    ) -> None:
        class _FakePopen:
            def __init__(self) -> None:
                self.stdin = io.BytesIO()
                self.stderr = io.BytesIO(b'')
                self.returncode = 0

            def wait(self) -> int:
                self.returncode = 0
                return 0

        mock_popen.return_value = _FakePopen()

        with tempfile.TemporaryDirectory() as tmpdir:
            dump_path = Path(tmpdir) / 'dump.sql'
            dump_path.write_bytes(b'CREATE DATABASE testdb;')
            self.service.restore_sql('mysql', 'root', 'pw', dump_path)

        self.assertEqual(mock_run.call_count, 0, 'Default restore path must not pre-drop databases')

    @patch('docker_and_db_backer.services.subprocess.Popen')
    @patch.object(DockerMySQLService, '_run')
    @patch.object(DockerMySQLService, '_list_databases', return_value=['appdb', 'mysql'])
    def test_restore_sql_can_reset_non_system_databases_when_requested(
        self,
        _mock_list_databases: MagicMock,
        mock_run: MagicMock,
        mock_popen: MagicMock,
    ) -> None:
        class _FakePopen:
            def __init__(self) -> None:
                self.stdin = io.BytesIO()
                self.stderr = io.BytesIO(b'')
                self.returncode = 0

            def wait(self) -> int:
                self.returncode = 0
                return 0

        mock_popen.return_value = _FakePopen()

        with tempfile.TemporaryDirectory() as tmpdir:
            dump_path = Path(tmpdir) / 'dump.sql'
            dump_path.write_bytes(b'CREATE DATABASE appdb;')
            self.service.restore_sql('mysql', 'root', 'pw', dump_path, reset_non_system_databases=True)

        self.assertGreaterEqual(mock_run.call_count, 1)


if __name__ == '__main__':
    unittest.main()
