"""Project picker ordering, independent of the frequent bridge state polls."""
import os
import stat
from pathlib import Path

SKIP = {".git", ".hg", ".svn", ".venv", "node_modules", "__pycache__", ".pytest_cache",
        ".mypy_cache", ".ruff_cache", ".next", "DerivedData", ".build", "target", "dist", "build"}


def recent_projects(root: Path) -> list[str]:
    def linked(entry):
        if entry.is_symlink():
            return True
        return os.name == "nt" and bool(
            entry.stat(follow_symlinks=False).st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
        )

    def changed(project):
        newest = 0
        pending = [project]
        while pending:
            try:
                with os.scandir(pending.pop()) as entries:
                    for entry in entries:
                        try:
                            if entry.name in SKIP or entry.is_symlink():
                                continue
                            if entry.is_dir(follow_symlinks=False):
                                if not linked(entry):
                                    pending.append(entry.path)
                            elif entry.is_file(follow_symlinks=False):
                                newest = max(newest, entry.stat(follow_symlinks=False).st_mtime_ns)
                        except OSError:
                            continue
            except OSError:
                continue
        try:
            return newest or project.stat().st_mtime_ns
        except OSError:
            return newest

    if not root.is_dir():
        return []
    projects = [p for p in root.iterdir() if not p.name.startswith(".") and p.is_dir()
                and not linked(p)]
    return [p.name for p in sorted(projects, key=lambda p: (-changed(p), p.name.casefold()))]
