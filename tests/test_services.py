import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from docker_and_db_backer.services import DockerMySQLService


class DockerMySQLServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.service = DockerMySQLService(docker_binary='docker')

    @patch('docker_and_db_backer.services.subprocess.Popen')
    def test_backup_sql_uses_non_interactive_password_flag_for_empty_password(self, mock_popen: MagicMock) -> None:
        mock_process = MagicMock()
        mock_process.communicate.return_value = (b'', b'')
        mock_process.returncode = 0
        mock_popen.return_value = mock_process

        with tempfile.TemporaryDirectory() as tmpdir:
            destination = Path(tmpdir) / 'dump.sql'
            self.service.backup_sql('mysql', 'root', '', destination)

        cmd = mock_popen.call_args[0][0]
        self.assertIn('--password=', cmd)
        self.assertNotIn('-p', cmd, 'Legacy -p flag would cause interactive password prompt')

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
        mock_check_output.return_value = json.dumps(inspect_payload).encode()
        mock_run.return_value = subprocess.CompletedProcess(args=[], returncode=0, stdout=b'', stderr=b'')

        with tempfile.TemporaryDirectory() as tmpdir:
            archive = Path(tmpdir) / 'backup.tar.gz'
            self.service.backup_volume('mysql', archive)

        invoked_cmd = mock_run.call_args[0][0]
        self.assertIn('mysql-data-volume:/data', invoked_cmd)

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
        mock_check_output.return_value = json.dumps(inspect_payload).encode()
        mock_run.return_value = subprocess.CompletedProcess(args=[], returncode=0, stdout=b'', stderr=b'')

        with tempfile.TemporaryDirectory() as tmpdir:
            archive = Path(tmpdir) / 'backup.tar.gz'
            self.service.backup_volume('mysql', archive)

        invoked_cmd = mock_run.call_args[0][0]
        self.assertTrue(
            any(part.startswith(f'{Path(data_path).resolve()}:') for part in invoked_cmd),
            'Bind mount source should map to /data inside the helper container',
        )

    @patch('docker_and_db_backer.services.subprocess.run')
    @patch('docker_and_db_backer.services.subprocess.check_output')
    def test_restore_volume_stops_and_restarts_container(self, mock_check_output: MagicMock, mock_run: MagicMock) -> None:
        inspect_payload = [{
            'Mounts': [{
                'Destination': '/var/lib/mysql',
                'Type': 'volume',
                'Name': 'mysql-data-volume'
            }]
        }]
        mock_check_output.return_value = json.dumps(inspect_payload).encode()
        mock_run.return_value = subprocess.CompletedProcess(args=[], returncode=0, stdout=b'', stderr=b'')

        with tempfile.TemporaryDirectory() as tmpdir:
            archive = Path(tmpdir) / 'backup.tar.gz'
            archive.touch()
            self.service.restore_volume('mysql', archive)

        commands = [invocation.args[0] for invocation in mock_run.call_args_list]
        self.assertEqual(commands[0][:2], ['docker', 'stop'])
        self.assertEqual(commands[-1][:2], ['docker', 'start'])


if __name__ == '__main__':
    unittest.main()
