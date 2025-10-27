from typing import List, Optional

from PyQt5.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QMessageBox,
    QPushButton,
    QWidget,
)

from .services import DockerCommandError, DockerMySQLService


class ContainerSelector(QWidget):
    """Reusable container selector with refresh support."""

    def __init__(
        self,
        service: DockerMySQLService,
        placeholder: str = 'Select or type a container name',
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._service = service
        self._placeholder = placeholder
        self._combo = QComboBox()
        self._combo.setEditable(True)
        self._combo.setInsertPolicy(QComboBox.NoInsert)
        self._combo.lineEdit().setPlaceholderText(self._placeholder)
        self._refresh_button = QPushButton('Refresh')
        self._refresh_button.clicked.connect(self.refresh)

        layout = QHBoxLayout()
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self._combo)
        layout.addWidget(self._refresh_button)
        self.setLayout(layout)
        self.refresh()

    def currentText(self) -> str:
        return self._combo.currentText()

    def setCurrentText(self, text: str) -> None:
        self._combo.setEditText(text)

    def refresh(self) -> None:
        current_text = self._combo.currentText()
        try:
            containers = self._service.list_containers()
        except DockerCommandError as exc:
            self._show_error(str(exc))
            containers = []

        self._combo.blockSignals(True)
        self._combo.clear()
        self._combo.addItems(containers)
        if current_text and current_text not in containers:
            self._combo.addItem(current_text)
        if current_text:
            self._combo.setEditText(current_text)
        self._combo.blockSignals(False)

    def setItems(self, items: List[str]) -> None:
        self._combo.clear()
        self._combo.addItems(items)

    def _show_error(self, message: str) -> None:
        QMessageBox.warning(self, 'Docker Error', message)
