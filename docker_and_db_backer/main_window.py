from pathlib import Path
from typing import Optional

from PyQt5.QtWidgets import (
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from .services import DockerCommandError, DockerMySQLService
from .widgets import ContainerSelector


class BackupRestoreApp(QWidget):
    """Main application window with SQL and volume backup/restore tabs."""

    def __init__(self, service: Optional[DockerMySQLService] = None) -> None:
        super().__init__()
        self._service = service or DockerMySQLService()
        self.setWindowTitle('Docker MySQL Backup & Restore')
        self._init_ui()

    def _init_ui(self) -> None:
        layout = QVBoxLayout()
        self._tabs = QTabWidget()
        self._tabs.addTab(SqlTab(self._service), 'SQL Backup/Restore')
        self._tabs.addTab(VolumeTab(self._service), 'Volume Backup/Restore')
        layout.addWidget(self._tabs)
        self.setLayout(layout)


class SqlTab(QWidget):
    """Tab handling SQL dump backup and restore."""

    def __init__(self, service: DockerMySQLService, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._service = service
        self._init_ui()

    def _init_ui(self) -> None:
        form = QFormLayout()

        self._container_selector = ContainerSelector(self._service)
        form.addRow('Container Name:', self._container_selector)

        self._user_input = QLineEdit()
        self._user_input.setText('root')
        form.addRow('MySQL Username:', self._user_input)

        self._password_input = QLineEdit()
        self._password_input.setEchoMode(QLineEdit.Password)
        form.addRow('MySQL Password:', self._password_input)

        button_row = QHBoxLayout()
        self._backup_button = QPushButton('Backup All Databases')
        self._restore_button = QPushButton('Restore from SQL File')
        button_row.addWidget(self._backup_button)
        button_row.addWidget(self._restore_button)
        form.addRow(button_row)

        self.setLayout(form)
        self._backup_button.clicked.connect(self._backup_sql)
        self._restore_button.clicked.connect(self._restore_sql)

    def _backup_sql(self) -> None:
        password = self._resolve_password()
        if password is None:
            return
        user = self._user_input.text().strip()
        file_path, _ = QFileDialog.getSaveFileName(
            self, 'Save SQL Backup', '', 'SQL Files (*.sql);;All Files (*)'
        )
        if not file_path:
            return
        try:
            container = self._container_selector.currentText().strip()
            if not container:
                QMessageBox.warning(self, 'Input Error', 'Please select or enter a container name.')
                return
            self._service.backup_sql(container, user, password, Path(file_path))
        except DockerCommandError as exc:
            QMessageBox.critical(self, 'Backup Error', str(exc))
        else:
            QMessageBox.information(self, 'Success', f'SQL backup saved to: {file_path}')

    def _restore_sql(self) -> None:
        password = self._resolve_password()
        if password is None:
            return
        user = self._user_input.text().strip()
        file_path, _ = QFileDialog.getOpenFileName(
            self, 'Select SQL Backup', '', 'SQL Files (*.sql);;All Files (*)'
        )
        if not file_path:
            return
        try:
            container = self._container_selector.currentText().strip()
            if not container:
                QMessageBox.warning(self, 'Input Error', 'Please select or enter a container name.')
                return
            self._service.restore_sql(container, user, password, Path(file_path))
        except DockerCommandError as exc:
            QMessageBox.critical(self, 'Restore Error', str(exc))
        else:
            QMessageBox.information(self, 'Success', 'SQL restore completed successfully!')

    def _resolve_password(self) -> Optional[str]:
        container = self._container_selector.currentText().strip()
        if not container:
            QMessageBox.warning(self, 'Input Error', 'Please select or enter a container name.')
            return None

        user = self._user_input.text().strip()
        if not user:
            QMessageBox.warning(self, 'Input Error', 'Please enter the MySQL username.')
            return None

        password = self._password_input.text()
        if password:
            return password

        password, ok = QInputDialog.getText(
            self,
            'MySQL Password Required',
            'Enter the MySQL password:',
            QLineEdit.Password,
        )
        if not ok:
            return None
        self._password_input.setText(password)
        return password


class VolumeTab(QWidget):
    """Tab handling volume backup and restore operations."""

    def __init__(self, service: DockerMySQLService, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._service = service
        self._init_ui()

    def _init_ui(self) -> None:
        form = QFormLayout()

        self._container_selector = ContainerSelector(
            self._service, placeholder='Select container for volume backup/restore'
        )
        form.addRow('Container Name:', self._container_selector)

        hint = QLabel('The container will be stopped automatically during volume restore.')
        hint.setWordWrap(True)
        form.addRow(hint)

        button_row = QHBoxLayout()
        self._backup_button = QPushButton('Backup Volume')
        self._restore_button = QPushButton('Restore Volume')
        button_row.addWidget(self._backup_button)
        button_row.addWidget(self._restore_button)
        form.addRow(button_row)

        self.setLayout(form)
        self._backup_button.clicked.connect(self._backup_volume)
        self._restore_button.clicked.connect(self._restore_volume)

    def _backup_volume(self) -> None:
        container = self._container_selector.currentText().strip()
        if not container:
            QMessageBox.warning(self, 'Input Error', 'Please select or enter a container name.')
            return
        file_path, _ = QFileDialog.getSaveFileName(
            self, 'Save Volume Backup', '', 'Tarballs (*.tar.gz);;All Files (*)'
        )
        if not file_path:
            return
        try:
            self._service.backup_volume(container, Path(file_path))
        except DockerCommandError as exc:
            QMessageBox.critical(self, 'Volume Backup Error', str(exc))
        else:
            QMessageBox.information(self, 'Success', f'Volume backup saved to: {file_path}')

    def _restore_volume(self) -> None:
        container = self._container_selector.currentText().strip()
        if not container:
            QMessageBox.warning(self, 'Input Error', 'Please select or enter a container name.')
            return
        file_path, _ = QFileDialog.getOpenFileName(
            self, 'Select Volume Backup', '', 'Tarballs (*.tar.gz);;All Files (*)'
        )
        if not file_path:
            return
        try:
            self._service.restore_volume(container, Path(file_path))
        except DockerCommandError as exc:
            QMessageBox.critical(self, 'Volume Restore Error', str(exc))
        else:
            QMessageBox.information(self, 'Success', 'Volume restore completed successfully!')
