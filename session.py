#!/usr/bin/env python3
"""
Session Navigation & Identity Module:
  - pwd    : Anchored parent/initial root path (stays fixed).
  - cwd    : Current working directory (updates on `cd`).
  - cd     : Changes `cwd`.
  - ls     : Lists directory contents without changing `cwd`.
  - whoami : Returns active local or SSH user identity.
"""

import os
import stat
import getpass
import posixpath
from dataclasses import dataclass
from typing import Optional


@dataclass
class DirEntry:
    name: str
    is_dir: bool
    size: int
    mode: int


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
        self.user = user or getpass.getuser()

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
        return f"{self.user}@{self.host}" if self.is_ssh else getpass.getuser()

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
                    )
                ]

            for attr in self.sftp.listdir_attr(scan_path):
                entries.append(
                    DirEntry(
                        name=attr.filename,
                        is_dir=stat.S_ISDIR(attr.st_mode),
                        size=attr.st_size or 0,
                        mode=attr.st_mode or 0,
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
                            )
                        )
                    except OSError:
                        continue

        entries.sort(key=lambda e: (not e.is_dir, e.name.lower()))
        return entries
