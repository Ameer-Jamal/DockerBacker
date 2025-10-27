import sys
from PyQt5.QtWidgets import QApplication

from docker_and_db_backer.main_window import BackupRestoreApp


def main() -> None:
    app = QApplication(sys.argv)
    window = BackupRestoreApp()
    window.show()
    sys.exit(app.exec_())


if __name__ == '__main__':
    main()
