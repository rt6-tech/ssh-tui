#!/usr/bin/env python3
"""
Session Navigation, Sorting, Change-Detection & Identity Module:
  - pwd           : Anchored parent/initial root path (stays fixed).
  - cwd           : Current working directory (updates on `cd`).
  - cd            : Changes `cwd`.
  - ls            : Lists directory contents sorted by active `sort_mode`.
  - dir_signature : Lightweight snapshot hash/tuple to detect folder modifications.
  - whoami        : Returns active local or SSH user identity.

Supported sort modes (case-insensitive):
  - 'name' / 'n'                 : Alphabetical (directories first)
  - 's' / 'sd' / 'sfd'           : Size descending (default when 's' selected)
  - 'sa' / 'sfa'                 : Size ascending
  - 'stn' / 'sdn' / 'stdn'       : Creation date/time, newer first
  - 'sto' / 'sdo' / 'stdo'       : Creation date/time, older first
"""

import os
import stat
import getpass
import posixpath
from dataclasses import dataclass
from typing import Optional

SORT_ALIASES: dict[str, str] = {
    "name": "name",
    "n": "name",
    "s": "sd",
    "sd": "sd",
    "sfd": "sd",
    "sa": "sa",
    "sfa": "sa",
    "stn": "stn",
    "sdn": "stn",
    "stdn": "stn",
    "sto": "sto",
    "sdo": "sto",
    "stdo": "sto",
}

SORT_LABELS: dict[str, str] = {
    "name": "NAME",
    "sd": "SIZE DESC",
    "sa": "SIZE ASC",
    "stn": "DATE NEWEST",
    "sto": "DATE OLDEST",
}


@dataclass
class DirEntry:
    name: str
    is_dir: bool
    size: int
    mode: int
    created_at: float = 0.0


def _extract_created_ts(st) -> float:
    """Extracts creation/birth timestamp if available, falling back to ctime/mtime."""
    for attr in ("st_birthtime", "st_ctime", "st_mtime"):
        val = getattr(st, attr, None)
        if val is not None:
            return float(val)
    return 0.0


class FileSession:
    def __init__(
        self,
        root_path: str,
        is_ssh: bool = False,
        ssh_client=None,
        sftp_client=None,
        host: str = "",
        port: int = 22,
        user: str = "",
    ):
        self.is_ssh = is_ssh
        self.ssh_client = ssh_client
        self.sftp = sftp_client
        self.host = host
        self.port = port
        self.user = user if is_ssh else (user or getpass.getuser())
        self.sort_mode: str = "name"

        if self.is_ssh:
            clean = root_path.strip() or "."
            try:
                resolved = self.sftp.normalize(clean)
            except IOError:
                resolved = clean if clean.startswith("/") else f"/{clean}"
            self._pwd: str = resolved
            self._cwd: str = resolved
        else:
            resolved = os.path.abspath(os.path.expanduser(root_path or os.getcwd()))
            if not os.path.isdir(resolved):
                raise FileNotFoundError(f"Initial directory not found: {resolved}")
            self._pwd: str = resolved
            self._cwd: str = resolved

    def set_sort(self, mode: str) -> str:
        key = mode.strip().lower()
        if key not in SORT_ALIASES:
            raise ValueError(
                f"Unknown sort mode '{mode}'. Use: s/sd/sfd, sa/sfa, stn/sdn/stdn, sto/sdo/stdo, or name"
            )
        self.sort_mode = SORT_ALIASES[key]
        return self.sort_mode

    def sort_label(self) -> str:
        return SORT_LABELS.get(self.sort_mode, self.sort_mode.upper())

    def _sort_entries(self, entries: list[DirEntry]):
        mode = self.sort_mode
        if mode == "sd":
            entries.sort(key=lambda e: (not e.is_dir, -e.size, e.name.lower()))
        elif mode == "sa":
            entries.sort(key=lambda e: (not e.is_dir, e.size, e.name.lower()))
        elif mode == "stn":
            entries.sort(key=lambda e: (not e.is_dir, -e.created_at, e.name.lower()))
        elif mode == "sto":
            entries.sort(key=lambda e: (not e.is_dir, e.created_at, e.name.lower()))
        else:
            entries.sort(key=lambda e: (not e.is_dir, e.name.lower()))

    def dir_signature(self, target: Optional[str] = None) -> tuple:
        """Returns a lightweight signature of directory mtime + children metadata."""
        scan_path = self.resolve_path(target)
        if self.is_ssh:
            st = self.sftp.stat(scan_path)
            children = sorted(
                (a.filename, a.st_size or 0, a.st_mtime or 0, a.st_mode or 0)
                for a in self.sftp.listdir_attr(scan_path)
            )
            return (scan_path, getattr(st, "st_mtime", 0), tuple(children))

        st = os.stat(scan_path)
        items = []
        with os.scandir(scan_path) as it:
            for entry in it:
                try:
                    est = entry.stat(follow_symlinks=False)
                    items.append((entry.name, est.st_size, est.st_mtime_ns, est.st_mode))
                except OSError:
                    continue
        items.sort()
        return (scan_path, st.st_mtime_ns, st.st_ctime_ns, tuple(items))

    def resolve_path(self, target: Optional[str] = None) -> str:
        if not target or target == ".":
            return self._cwd
        if target == "~":
            return self._pwd

        if self.is_ssh:
            if target.startswith("~/"):
                target = posixpath.join(self._pwd, target[2:])
            if target.startswith("/"):
                return posixpath.normpath(target)
            return posixpath.normpath(posixpath.join(self._cwd, target))

        if target.startswith("~/") or target.startswith("~\\"):
            return os.path.abspath(os.path.join(self._pwd, target[2:]))
        if os.path.isabs(target):
            return os.path.abspath(target)
        return os.path.abspath(os.path.join(self._cwd, target))

    def pwd(self) -> str:
        return self._pwd

    def cwd(self) -> str:
        return self._cwd

    def whoami(self) -> str:
        if self.is_ssh:
            u = self.user if self.user else "(blank)"
            return f"{u}@{self.host}"
        return getpass.getuser()

    def cd(self, target: str = "~") -> str:
        new_path = self.resolve_path(target)
        if self.is_ssh:
            try:
                st = self.sftp.stat(new_path)
            except IOError:
                raise FileNotFoundError(f"Remote directory not found: {new_path}")
            if not stat.S_ISDIR(st.st_mode):
                raise NotADirectoryError(f"Not a directory: {new_path}")
            self._cwd = new_path
            return self._cwd

        if not os.path.exists(new_path):
            raise FileNotFoundError(f"Directory not found: {new_path}")
        if not os.path.isdir(new_path):
            raise NotADirectoryError(f"Not a directory: {new_path}")
        self._cwd = new_path
        return self._cwd

    def ls(self, target: Optional[str] = None) -> list[DirEntry]:
        scan_path = self.resolve_path(target)
        entries: list[DirEntry] = []

        if self.is_ssh:
            try:
                st = self.sftp.stat(scan_path)
            except IOError:
                raise FileNotFoundError(f"Remote path not found: {scan_path}")

            if not stat.S_ISDIR(st.st_mode):
                return [
                    DirEntry(
                        name=posixpath.basename(scan_path),
                        is_dir=False,
                        size=st.st_size,
                        mode=st.st_mode,
                        created_at=_extract_created_ts(st),
                    )
                ]

            for attr in self.sftp.listdir_attr(scan_path):
                entries.append(
                    DirEntry(
                        name=attr.filename,
                        is_dir=stat.S_ISDIR(attr.st_mode),
                        size=attr.st_size or 0,
                        mode=attr.st_mode or 0,
                        created_at=_extract_created_ts(attr),
                    )
                )
        else:
            if not os.path.exists(scan_path):
                raise FileNotFoundError(f"Path not found: {scan_path}")

            if not os.path.isdir(scan_path):
                st = os.stat(scan_path)
                return [
                    DirEntry(
                        name=os.path.basename(scan_path),
                        is_dir=False,
                        size=st.st_size,
                        mode=st.st_mode,
                        created_at=_extract_created_ts(st),
                    )
                ]

            with os.scandir(scan_path) as it:
                for entry in it:
                    try:
                        st = entry.stat(follow_symlinks=False)
                        entries.append(
                            DirEntry(
                                name=entry.name,
                                is_dir=entry.is_dir(follow_symlinks=False),
                                size=st.st_size,
                                mode=st.st_mode,
                                created_at=_extract_created_ts(st),
                            )
                        )
                    except OSError:
                        continue

        self._sort_entries(entries)
        return entries
