# services/maintenance_service.py

import time
import re
from pathlib import Path


LAST_CLEAN_FILE = Path("data/last_backup_cleanup.txt")

# VIP backups use: vip_<profile_key>.YYYY-MM-DD.bak
VIP_BACKUP_RE = re.compile(r"^(vip_.+)\\.(\\d{4}-\\d{2}-\\d{2})\\.bak$")


def _backup_group_key(bak: Path):
    """
    Returns a grouping key for backups.

    VIP backups are grouped by profile, ignoring the date:
        vip_Arina_private.2026-12-10.bak
        vip_Arina_private.2026-12-12.bak
    Both belong to the same profile group.

    Other backups retain the original behavior:
        file.json.bak -> file.json
    """
    match = VIP_BACKUP_RE.match(bak.name)
    if match:
        # Include the parent directory to avoid mixing profiles from
        # different data folders that happen to share the same name.
        return (bak.parent, match.group(1))

    return (bak.parent, bak.with_suffix("").name)


def cleanup_all_backups(base_dir=".", keep=2):
    """
    Deletes old .bak files under base_dir.
    Keeps the newest `keep` backups per original file/profile.
    """
    if keep < 1:
        raise ValueError("keep must be at least 1")

    base = Path(base_dir)
    all_bak = list(base.rglob("*.bak"))

    groups = {}
    for bak in all_bak:
        try:
            key = _backup_group_key(bak)
            groups.setdefault(key, []).append(bak)
        except OSError as e:
            print(f"⚠️ Не удалось обработать backup {bak}: {e}")

    for group_key, files in groups.items():
        existing = []
        for path in files:
            try:
                existing.append((path.stat().st_mtime, path))
            except OSError as e:
                print(f"⚠️ Не удалось прочитать backup {path}: {e}")

        files_sorted = [path for _, path in sorted(existing, key=lambda item: item[0])]

        for old in files_sorted[:-keep]:
            try:
                old.unlink()
                print(f"🗑 Удалён старый backup: {old}")
            except FileNotFoundError:
                # Another worker may already have removed this old backup.
                pass
            except Exception as e:
                print(f"⚠️ Не удалось удалить {old}: {e}")


def periodic_backup_cleanup(days: int = 5):
    """
    Runs backup cleanup every `days` days.
    Checks the last-cleanup timestamp once per hour.
    """
    interval_seconds = days * 24 * 60 * 60

    while True:
        try:
            if LAST_CLEAN_FILE.exists():
                try:
                    last_clean_ts = float(LAST_CLEAN_FILE.read_text().strip())
                except Exception:
                    last_clean_ts = 0
            else:
                last_clean_ts = 0

            now = time.time()

            if now - last_clean_ts >= interval_seconds:
                print(f"🧹 Очистка .bak файлов (прошло {days} дней)...")
                cleanup_all_backups("data", keep=2)
                print("✔ Очистка завершена")

                LAST_CLEAN_FILE.parent.mkdir(parents=True, exist_ok=True)
                LAST_CLEAN_FILE.write_text(str(now))

        except Exception as e:
            print(f"⚠ Ошибка периодической очистки .bak: {e}")

        time.sleep(3600)
