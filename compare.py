#!/usr/bin/env python3
"""
Directory & File Diff / Compare Module:
  - Scans local or SFTP files/directories using `checksums_check.py`.
  - Reports identical, missing, and content-mismatched files.
"""

import os
import stat
from typing import Callable, Optional, Union

from checksums_check import compute_file_checksum, format_checksum


def scan_target(
    root: str,
    sftp=None,
    algo: str = "crc32",
    on_progress: Optional[Callable[[int, str], None]] = None,
) -> dict[str, tuple[int, Union[int, str]]]:
    """
    Scans a file or directory (local or SFTP) into `{rel_path: (size, checksum)}`.
    """
    result: dict[str, tuple[int, Union[int, str]]] = {}

    if sftp is None:
        full_root = os.path.abspath(os.path.expanduser(root))
        if not os.path.exists(full_root):
            raise FileNotFoundError(f"Local path not found: {full_root}")

        if os.path.isfile(full_root):
            digest = compute_file_checksum(full_root, algo=algo, sftp=None)
            name = os.path.basename(full_root)
            result[name] = (os.path.getsize(full_root), digest)
            if on_progress:
                on_progress(1, name)
            return result

        for dirpath, _dirs, files in os.walk(full_root, followlinks=False):
            for name in files:
                full = os.path.join(dirpath, name)
                if os.path.islink(full):
                    continue
                rel = os.path.relpath(full, full_root).replace(os.sep, "/")
                try:
                    digest = compute_file_checksum(full, algo=algo, sftp=None)
                    result[rel] = (os.path.getsize(full), digest)
                    if on_progress:
                        on_progress(len(result), rel)
                except OSError:
                    continue
        return result

    # Remote SFTP scan
    clean_root = root.rstrip("/") or "/"
    try:
        st = sftp.stat(clean_root)
    except IOError:
        raise FileNotFoundError(f"Remote path not found: {clean_root}")

    if stat.S_ISREG(st.st_mode):
        digest = compute_file_checksum(clean_root, algo=algo, sftp=sftp)
        name = clean_root.rsplit("/", 1)[-1]
        result[name] = (st.st_size, digest)
        if on_progress:
            on_progress(1, name)
        return result

    stack = [clean_root]
    while stack:
        current = stack.pop()
        try:
            entries = sftp.listdir_attr(current)
        except IOError:
            continue
        for ent in entries:
            full = f"{current.rstrip('/')}/{ent.filename}"
            if stat.S_ISLNK(ent.st_mode):
                continue
            if stat.S_ISDIR(ent.st_mode):
                stack.append(full)
            elif stat.S_ISREG(ent.st_mode):
                rel = full[len(clean_root):].lstrip("/")
                try:
                    digest = compute_file_checksum(full, algo=algo, sftp=sftp)
                    result[rel] = (ent.st_size, digest)
                    if on_progress:
                        on_progress(len(result), rel)
                except IOError:
                    continue

    return result


def compare_dicts(
    a: dict[str, tuple[int, Union[int, str]]],
    b: dict[str, tuple[int, Union[int, str]]],
    algo: str = "crc32",
) -> tuple[bool, str]:
    """Compares two scanned dictionaries and returns `(is_duplicate, formatted_report)`."""
    only_a = sorted(set(a) - set(b))
    only_b = sorted(set(b) - set(a))
    common = set(a) & set(b)
    mismatched = sorted(p for p in common if a[p] != b[p])
    matched = len(common) - len(mismatched)

    lines = [
        "=" * 60,
        f"Files in A: {len(a)}   Files in B: {len(b)}",
        f"Identical (same path, size, {algo.upper()}): {matched}",
        f"Only in A: {len(only_a)}",
        f"Only in B: {len(only_b)}",
        f"Different content: {len(mismatched)}",
        "=" * 60,
    ]

    for title, items in (("Only in A", only_a), ("Only in B", only_b)):
        if items:
            lines.append(f"\n{title}:")
            for p in items:
                lines.append(f"  {p}")

    if mismatched:
        lines.append(f"\nContent differs (size, {algo.upper()}):")
        for p in mismatched:
            sa, ca = a[p]
            sb, cb = b[p]
            lines.append(
                f"  {p}\n    A: {sa} bytes, {format_checksum(ca)}\n    B: {sb} bytes, {format_checksum(cb)}"
            )

    is_dup = not (only_a or only_b or mismatched)
    lines.append(
        "\nRESULT: "
        + (
            "TRUE DUPLICATES - targets are identical."
            if is_dup
            else "NOT duplicates - targets differ."
        )
    )
    return is_dup, "\n".join(lines)


def compare_paths(
    path_a: str,
    path_b: str,
    sftp_a=None,
    sftp_b=None,
    algo: str = "crc32",
) -> tuple[bool, str]:
    """End-to-end comparison between two local or remote files/directories."""
    map_a = scan_target(path_a, sftp=sftp_a, algo=algo)
    map_b = scan_target(path_b, sftp=sftp_b, algo=algo)
    return compare_dicts(map_a, map_b, algo=algo)
