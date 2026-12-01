#!/usr/bin/env python3
"""
Verified Mover Module:
  1. Builds upfront job list.
  2. Hands control to `xcopy`.
  3. Passes only `verified == True` files to `remover`.
"""

import threading
from typing import Callable, Optional

from xcopy import CopyJob, build_file_list, xcopy
from remover import remover, cleanup_empty_dirs


def mover(
    src_root: str,
    dst_root: str,
    src_sftp=None,
    dst_sftp=None,
    algo: str = "crc32",
    on_event: Optional[Callable[[str, CopyJob], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> list[CopyJob]:
    emit = on_event or (lambda stage, job: None)

    jobs = build_file_list(src_root, dst_root, src_sftp=src_sftp, dst_sftp=dst_sftp, algo=algo)
    if not jobs:
        return []

    completed = xcopy(
        src_root=src_root,
        dst_root=dst_root,
        src_sftp=src_sftp,
        dst_sftp=dst_sftp,
        algo=algo,
        on_event=emit,
        cancel_event=cancel_event,
    )

    for job in completed:
        if job.verified is True:
            try:
                remover(job.src_path, sftp=src_sftp)
                emit("moved", job)
            except Exception as e:
                job.error = f"Verified, but remover failed: {e}"
                emit("failed", job)

    if all(j.verified for j in completed):
        cleanup_empty_dirs(src_root, sftp=src_sftp)

    return completed
