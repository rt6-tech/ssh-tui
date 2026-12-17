#!/usr/bin/env python3
"""
Shared Low-Level Path, Formatting & Auto-Refresh Primitives:
  - CHUNK size constant (1 MiB)
  - make_dir (local and SFTP)
  - Byte size, transfer speed (MB/s), and ETA formatters
  - DirectoryAutoRefresher (5-second interval check; skips SSH panes when jobs are active)
"""

import os
import stat
import time
from typing import Callable, Iterable

CHUNK = 1024 * 1024  # 1 MiB
AUTO_REFRESH_INTERVAL_SEC = 5.0


def make_dir(path: str, sftp=None) -> str:
    """Creates a directory (and intermediate parents) locally or over SFTP."""
    if not path:
        raise ValueError("Directory path cannot be empty.")

    if sftp is None:
        full_path = os.path.abspath(os.path.expanduser(path))
        os.makedirs(full_path, exist_ok=True)
        return full_path

    parts = path.strip("/").split("/")
    current = "/" if path.startswith("/") else ""
    for part in parts:
        current = f"{current}/{part}" if current not in ("", "/") else f"{current}{part}"
        try:
            st = sftp.stat(current)
            if not stat.S_ISDIR(st.st_mode):
                raise FileExistsError(f"Remote path exists and is not a directory: {current}")
        except IOError:
            try:
                sftp.mkdir(current)
            except IOError:
                pass
    return current


def fmt_bytes(num: float) -> str:
    """Formats byte count into human-readable units."""
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if num < 1024:
            return f"{num:.0f}{unit}" if unit == "B" else f"{num:.1f}{unit}"
        num /= 1024
    return f"{num:.1f}PB"


def fmt_speed(mbps: float) -> str:
    """Formats throughput in MB/s."""
    return f"{mbps:.2f} MB/s"


def fmt_eta(remaining_bytes: int, speed_mbps: float) -> str:
    """Estimates remaining transfer duration from remaining bytes and MB/s."""
    if speed_mbps <= 0.01 or remaining_bytes <= 0:
        return "--:--"
    secs = int((remaining_bytes / (1024 * 1024)) / speed_mbps)
    mins, s = divmod(secs, 60)
    hrs, m = divmod(mins, 60)
    return f"{hrs:d}:{m:02d}:{s:02d}" if hrs else f"{m:02d}:{s:02d}"


class DirectoryAutoRefresher:
    """
    Polls panes every `interval_sec` (default 5.0s) and triggers
    `pane.refresh_if_modified()` when directory contents change.
    When `skip_ssh=True`, SSH panes are skipped while local panes continue refreshing.
    """

    def __init__(self, interval_sec: float = AUTO_REFRESH_INTERVAL_SEC):
        self.interval_sec = interval_sec
        self._last_poll = 0.0

    def is_due(self) -> bool:
        return (time.monotonic() - self._last_poll) >= self.interval_sec

    def poll(
        self,
        panes: Iterable,
        on_start: Callable[[], None] | None = None,
        on_end: Callable[[], None] | None = None,
        skip_ssh: bool = False,
    ) -> list[str]:
        """
        Checks eligible panes if the 5-second interval has elapsed.
        When `skip_ssh=True`, SSH panes are skipped while local panes still refresh.
        Returns a list of pane names that were refreshed.
        """
        now = time.monotonic()
        if now - self._last_poll < self.interval_sec:
            return []
        self._last_poll = now

        eligible = [
            p for p in panes
            if not (skip_ssh and getattr(p.session, "is_ssh", False))
        ]
        if not eligible:
            return []

        refreshed: list[str] = []
        if on_start:
            on_start()
        try:
            for pane in eligible:
                if pane.refresh_if_modified():
                    refreshed.append(getattr(pane, "name", ""))
        finally:
            if on_end:
                on_end()
        return refreshed
