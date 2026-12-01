#!/usr/bin/env python3
"""
Shared low-level path and formatting primitives:
  - CHUNK size constant (1 MiB)
  - make_dir / ensure_dir (local and SFTP)
  - Byte size, transfer speed (MB/s), and ETA formatters
"""

import os
import stat

CHUNK = 1024 * 1024  # 1 MiB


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
