# Docker And DB Backer

A PyQt5 desktop utility that backs up and restores MySQL databases running inside Docker containers. The application supports both logical dumps (SQL backups) and raw volume archives, and has been refactored for better testability and production readiness.

## Features
- Discover Docker containers via a refreshable dropdown.
- Backup and restore all MySQL databases through `mysqldump`.
- Backup and restore the MySQL data directory whether it is mounted as a named volume or bind mount.
- Prompts for missing MySQL passwords to avoid hanging Docker commands.
- Modular architecture (`docker_and_db_backer` package) with unit-tested Docker helpers.

## Requirements
- Python 3.9 or newer.
- PyQt5.
- Docker CLI accessible on the host.
- Docker must be able to pull the `alpine` image (used for tar operations).

Install Python dependencies with:

```bash
pip install PyQt5
```

## Running The App
From the project root:

```bash
python main.py
```

The GUI exposes two tabs:

1. **SQL Backup/Restore**
   - Select a container from the dropdown (or type a container name manually).
   - Provide MySQL credentials. If the password field is empty, the app prompts for one before running Docker commands.
   - Create a full SQL dump or restore from an existing `.sql` file.
   - SQL restore is now safe-by-default: it imports without pre-dropping databases unless you explicitly choose destructive reset mode in the confirmation prompt.
   - Before restore, the app shows a risk review panel and requires explicit checkbox confirmation.
   - SQL backups now include `--single-transaction --routines --events --triggers` and emit a manifest (`<backup>.manifest.json`) containing hash and metadata.

2. **Volume Backup/Restore**
   - Works with both named volumes and bind mounts. The app inspects the container to determine how `/var/lib/mysql` is mounted.
   - Backups are stored as `.tar.gz` archives using a disposable Alpine container.
   - Backups and restores both stop the container, operate on the mounted data path, and then start the container again to avoid hot-copy inconsistency.
   - Every volume backup emits a manifest (`<backup>.manifest.json`) with SHA256, metadata, and verification status.
   - Volume backups automatically run a restore drill against a temporary staged volume/container and mark the manifest `verified=true` only when the drill succeeds.
   - Volume restore uses staged apply: preflight archive checks, restore into a temporary staged volume, validate and drill it, then stop target and copy staged data into live mount with rollback snapshot retained.
   - Before restore, the app shows a risk review panel and requires explicit checkbox confirmation.
   - Ensure MySQL is not actively serving traffic when performing a volume backup or restore.

## Testing
Unit tests focus on the Docker service layer to guard against regressions in command-building logic:

```bash
python -m unittest discover -s tests -p "test_*.py"
```

## Operational Checklist
- Confirm Docker is running and you can execute `docker ps` successfully before launching the app.
- For volume backups/restores, verify you have valid backups and sufficient disk space. The container will be stopped temporarily.
- Consider running test backups and restores in a staging environment before using this tool with production data.

## Project Structure

```
docker_and_db_backer/
    main_window.py   # PyQt widgets and main window
    services.py      # Docker command helpers with error handling
    widgets.py       # Shared GUI widgets (container selector)
main.py              # Application entry point
tests/               # Unit tests for services
```

The code follows the Single Responsibility Principle: UI classes focus on presentation, while `DockerMySQLService` encapsulates Docker interactions, making the application easier to maintain and extend.
