import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import structlog

logger = structlog.get_logger(__name__)
RETENTION_DIRECTORIES = ("logs", "artifacts", "backups")


@dataclass(frozen=True)
class CleanupSummary:
    deleted_files: int
    freed_bytes: int
    remaining_bytes: int


class CleanupService:
    """Bounded retention for generated logs and artifacts in the local workspace."""

    def __init__(
        self,
        *,
        root: Path,
        max_age_days: int = 7,
        max_size_mb: int = 100,
        interval_hours: int = 24,
    ) -> None:
        if max_age_days < 1 or max_size_mb < 1 or interval_hours < 1:
            raise ValueError("Cleanup limits and interval must be positive")
        self.root = Path(root).resolve()
        self.max_age_seconds = max_age_days * 24 * 60 * 60
        self.max_size_bytes = max_size_mb * 1024 * 1024
        self.interval_seconds = interval_hours * 60 * 60

    def cleanup_once(self, now: datetime | None = None) -> CleanupSummary:
        current_time = (now or datetime.now(UTC)).timestamp()
        cutoff = current_time - self.max_age_seconds
        entries: list[tuple[Path, int, float]] = []

        directories = [
            self.root / name
            for name in RETENTION_DIRECTORIES
            if not (self.root / name).is_symlink() and (self.root / name).is_dir()
        ]
        for directory in directories:
            for path in directory.rglob("*"):
                if path.name == ".gitkeep" or path.is_symlink() or not path.is_file():
                    continue
                try:
                    file_stat = path.stat()
                except OSError as exc:
                    logger.warning("cleanup_stat_failed", path=str(path), error=str(exc))
                    continue
                entries.append((path, file_stat.st_size, file_stat.st_mtime))

        entries.sort(key=lambda item: (item[2], str(item[0])))
        retained = list(entries)
        total_bytes = sum(item[1] for item in entries)
        deleted_files = 0
        freed_bytes = 0

        for entry in entries:
            if entry[2] >= cutoff:
                continue
            if self._delete(entry[0]):
                retained.remove(entry)
                total_bytes -= entry[1]
                deleted_files += 1
                freed_bytes += entry[1]

        for entry in list(retained):
            if total_bytes <= self.max_size_bytes:
                break
            if self._delete(entry[0]):
                retained.remove(entry)
                total_bytes -= entry[1]
                deleted_files += 1
                freed_bytes += entry[1]

        for directory in directories:
            for path in sorted(directory.rglob("*"), key=lambda item: len(item.parts), reverse=True):
                if path.is_symlink() or not path.is_dir():
                    continue
                try:
                    next(path.iterdir())
                except StopIteration:
                    try:
                        path.rmdir()
                    except FileNotFoundError:
                        continue
                    except OSError as exc:
                        logger.warning("cleanup_directory_failed", path=str(path), error=str(exc))
                except OSError as exc:
                    logger.warning("cleanup_directory_scan_failed", path=str(path), error=str(exc))

        return CleanupSummary(deleted_files, freed_bytes, max(total_bytes, 0))

    async def run_forever(self) -> None:
        while True:
            try:
                summary = await asyncio.to_thread(self.cleanup_once)
                logger.info(
                    "cleanup_completed",
                    deleted_files=summary.deleted_files,
                    freed_bytes=summary.freed_bytes,
                    remaining_bytes=summary.remaining_bytes,
                )
            except OSError as exc:
                logger.error("cleanup_failed", root=str(self.root), error=str(exc))
            await asyncio.sleep(self.interval_seconds)

    def _delete(self, path: Path) -> bool:
        try:
            path.unlink()
            return True
        except FileNotFoundError:
            return True
        except OSError as exc:
            logger.warning("cleanup_delete_failed", path=str(path), error=str(exc))
            return False
