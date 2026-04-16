from pathlib import Path
import inspect
from datetime import datetime
from typing import Any, Callable, Dict, Optional

from PyQt5.QtCore import QObject, QThread, Qt, pyqtSignal, pyqtSlot
from PyQt5.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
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
    QProgressDialog,
    QPlainTextEdit,
)

from .services import DockerMySQLService
from .widgets import ContainerSelector


class _OperationWorker(QObject):
    """Run a callable on a worker thread and funnel the outcome via signals."""

    finished = pyqtSignal()
    error = pyqtSignal(object)
    success = pyqtSignal(object)
    progress = pyqtSignal(str)

    def __init__(self, func: Callable[..., Any], *args: Any, **kwargs: Any) -> None:
        super().__init__()
        self._func = func
        self._args = args
        self._kwargs = kwargs

    @pyqtSlot()
    def run(self) -> None:
        kwargs = dict(self._kwargs)
        try:
            if self._supports_keyword(self._func, 'progress_callback'):
                kwargs['progress_callback'] = self.progress.emit
            result = self._func(*self._args, **kwargs)
        except Exception as exc:  # noqa: BLE001 - surface the underlying error
            self.error.emit(exc)
        else:
            self.success.emit(result)
        finally:
            self.finished.emit()

    @staticmethod
    def _supports_keyword(func: Callable[..., Any], keyword: str) -> bool:
        try:
            sig = inspect.signature(func)
        except (TypeError, ValueError):
            return False
        for param in sig.parameters.values():
            if param.kind == inspect.Parameter.VAR_KEYWORD:
                return True
            if param.name == keyword and param.kind in (
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                inspect.Parameter.KEYWORD_ONLY,
            ):
                return True
        return False


class _LongTaskMixin:
    """Mixin providing busy-state handling and background execution helpers."""

    def _init_task_support(self) -> None:
        self._task_thread: Optional[QThread] = None
        self._task_worker: Optional[_OperationWorker] = None
        self._task_dialog: Optional[QProgressDialog] = None

    def _execute_long_task(
        self,
        *,
        title: str,
        func: Callable[..., Any],
        args: tuple[Any, ...] = (),
        kwargs: Optional[Dict[str, Any]] = None,
        success_title: str = 'Success',
        success_message: Optional[str] = None,
        error_title: str = 'Error',
        on_success: Optional[Callable[[Any], None]] = None,
    ) -> None:
        if self._task_thread is not None:
            QMessageBox.information(self, 'Please Wait', 'An operation is already in progress.')
            return

        self._set_busy(True)

        dialog = QProgressDialog(title, None, 0, 0, self)
        dialog.setWindowModality(Qt.ApplicationModal)
        dialog.setWindowTitle('Working...')
        dialog.setAutoClose(False)
        dialog.setAutoReset(False)
        dialog.setCancelButton(None)
        dialog.setMinimumDuration(0)
        dialog.show()

        worker = _OperationWorker(func, *(args or ()), **(kwargs or {}))
        thread = QThread(self)
        worker.moveToThread(thread)

        worker.error.connect(lambda exc: self._handle_task_error(error_title, exc))
        worker.success.connect(lambda result: self._handle_task_success(success_title, success_message, on_success, result))
        worker.progress.connect(dialog.setLabelText)
        worker.finished.connect(lambda: self._finalize_task())

        thread.started.connect(worker.run)
        worker.finished.connect(thread.quit)
        worker.finished.connect(worker.deleteLater)
        thread.finished.connect(thread.deleteLater)

        self._task_thread = thread
        self._task_worker = worker
        self._task_dialog = dialog

        thread.start()

    def _handle_task_error(self, title: str, exc: Exception) -> None:
        QMessageBox.critical(self, title, str(exc))

    def _handle_task_success(
        self,
        title: str,
        message: Optional[str],
        callback: Optional[Callable[[Any], None]],
        result: Any,
    ) -> None:
        if callback:
            callback(result)
        if message:
            QMessageBox.information(self, title, message)

    def _finalize_task(self) -> None:
        if self._task_dialog:
            self._task_dialog.close()
            self._task_dialog = None
        self._task_thread = None
        self._task_worker = None
        self._set_busy(False)

    def _set_busy(self, busy: bool) -> None:
        raise NotImplementedError


class _RiskReviewDialog(QDialog):
    """Modal risk review requiring explicit checkbox confirmation."""

    def __init__(self, title: str, summary: str, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(680, 420)

        layout = QVBoxLayout()
        label = QLabel('Review risk summary before continuing:')
        layout.addWidget(label)

        text = QPlainTextEdit()
        text.setReadOnly(True)
        text.setPlainText(summary)
        layout.addWidget(text)

        self._confirm_checkbox = QCheckBox('I reviewed the target and backup details and want to continue.')
        layout.addWidget(self._confirm_checkbox)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setEnabled(False)
        self._confirm_checkbox.stateChanged.connect(
            lambda _: buttons.button(QDialogButtonBox.Ok).setEnabled(self._confirm_checkbox.isChecked())
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self.setLayout(layout)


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


class SqlTab(_LongTaskMixin, QWidget):
    """Tab handling SQL dump backup and restore."""

    def __init__(self, service: DockerMySQLService, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._service = service
        self._init_task_support()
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
        if not file_path.lower().endswith('.sql'):
            file_path = f'{file_path}.sql'
        container = self._container_selector.currentText().strip()
        if not container:
            QMessageBox.warning(self, 'Input Error', 'Please select or enter a container name.')
            return

        self._execute_long_task(
            title='Creating SQL backup... This may take a moment.',
            func=self._service.backup_sql,
            args=(container, user, password, Path(file_path)),
            success_message=f'SQL backup saved to: {file_path}',
            error_title='Backup Error',
        )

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
        container = self._container_selector.currentText().strip()
        if not container:
            QMessageBox.warning(self, 'Input Error', 'Please select or enter a container name.')
            return

        decision = QMessageBox.question(
            self,
            'SQL Restore Mode',
            (
                'Do you want to drop and recreate all non-system databases before importing?\n\n'
                'Yes = destructive full reset before import.\n'
                'No = safer mode; import without pre-dropping databases.'
            ),
            QMessageBox.Yes | QMessageBox.No | QMessageBox.Cancel,
            QMessageBox.No,
        )
        if decision == QMessageBox.Cancel:
            return
        reset_non_system_databases = decision == QMessageBox.Yes
        if not self._confirm_sql_restore_risk(container, file_path, reset_non_system_databases):
            return

        self._execute_long_task(
            title='Restoring SQL backup... Please wait.',
            func=self._service.restore_sql,
            args=(container, user, password, Path(file_path), reset_non_system_databases),
            success_message='SQL restore completed successfully!',
            error_title='Restore Error',
        )

    def _confirm_sql_restore_risk(self, container: str, file_path: str, destructive_mode: bool) -> bool:
        backup_path = Path(file_path)
        stat = backup_path.stat()
        modified = datetime.fromtimestamp(stat.st_mtime).strftime('%Y-%m-%d %H:%M:%S')
        manifest = self._service.read_manifest(backup_path)
        manifest_text = 'missing'
        if manifest:
            verified = manifest.get('verified')
            verification = manifest.get('verification', {}).get('status')
            manifest_text = f'present (verified={verified}, status={verification})'
        summary = (
            f'Restore Type: SQL\n'
            f'Target Container: {container}\n'
            f'Backup File: {backup_path}\n'
            f'Backup Modified: {modified}\n'
            f'Backup Size: {stat.st_size} bytes\n'
            f'Destructive Mode: {"YES (drop/recreate non-system DBs)" if destructive_mode else "NO (import only)"}\n'
            f'Manifest: {manifest_text}\n'
        )
        dialog = _RiskReviewDialog('Confirm SQL Restore', summary, self)
        return dialog.exec_() == QDialog.Accepted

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

    def _set_busy(self, busy: bool) -> None:
        self._backup_button.setEnabled(not busy)
        self._restore_button.setEnabled(not busy)
        self._container_selector.setEnabled(not busy)
        self._user_input.setEnabled(not busy)
        self._password_input.setEnabled(not busy)


class VolumeTab(_LongTaskMixin, QWidget):
    """Tab handling volume backup and restore operations."""

    def __init__(self, service: DockerMySQLService, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._service = service
        self._init_task_support()
        self._init_ui()

    def _init_ui(self) -> None:
        form = QFormLayout()

        self._container_selector = ContainerSelector(
            self._service, placeholder='Select container for volume backup/restore'
        )
        form.addRow('Container Name:', self._container_selector)

        hint = QLabel('The container will be stopped automatically during volume backup and restore.')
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
        if not file_path.lower().endswith('.tar.gz'):
            file_path = f'{file_path}.tar.gz'
        self._execute_long_task(
            title='Creating volume backup... The container will restart automatically.',
            func=self._service.backup_volume,
            args=(container, Path(file_path)),
            success_message=f'Volume backup saved to: {file_path}',
            error_title='Volume Backup Error',
        )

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
        if not self._confirm_volume_restore_risk(container, file_path):
            return
        self._execute_long_task(
            title='Restoring volume... The container will restart automatically.',
            func=self._service.restore_volume,
            args=(container, Path(file_path)),
            success_message='Volume restore completed successfully!',
            error_title='Volume Restore Error',
        )

    def _confirm_volume_restore_risk(self, container: str, file_path: str) -> bool:
        backup_path = Path(file_path)
        stat = backup_path.stat()
        modified = datetime.fromtimestamp(stat.st_mtime).strftime('%Y-%m-%d %H:%M:%S')
        manifest = self._service.read_manifest(backup_path)
        manifest_text = 'missing'
        if manifest:
            manifest_text = (
                'present '
                f"(verified={manifest.get('verified')}, "
                f"status={manifest.get('verification', {}).get('status')}, "
                f"sha256={manifest.get('backup_sha256', 'n/a')})"
            )
        summary = (
            f'Restore Type: Volume (staged apply)\n'
            f'Target Container: {container}\n'
            f'Backup Archive: {backup_path}\n'
            f'Backup Modified: {modified}\n'
            f'Backup Size: {stat.st_size} bytes\n'
            f'Manifest: {manifest_text}\n'
            f'Action: Stop target -> validate staged restore -> apply staged data -> restart target\n'
        )
        dialog = _RiskReviewDialog('Confirm Volume Restore', summary, self)
        return dialog.exec_() == QDialog.Accepted

    def _set_busy(self, busy: bool) -> None:
        self._backup_button.setEnabled(not busy)
        self._restore_button.setEnabled(not busy)
        self._container_selector.setEnabled(not busy)
