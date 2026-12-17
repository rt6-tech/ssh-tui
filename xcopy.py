#!/usr/bin/env python3
"""
Universal xcopy Engine:
  - Builds upfront CopyJob list (`build_file_list`).
  - Handles destination collisions:
      * Compares checksums if destination file already exists.
      * Aborts copy if checksums match ("abort copying as file already exists").
      * Otherwise renames existing destination file to `<stem>_<uuid_1><ext>`
        and copies incoming file as `<stem>_<uuid_2><ext>`.
  - Runs 3 concurrent workers (Hasher -> Copier -> Verifier) in local mode.
  - Runs gracefully (1 file at a time over active channel) in SSH/Paramiko mode.
  - Exposes `run_single_job()` for `gcopy` and `mover`.
"""

import os
import stat
import time
import uuid
import queue
import threading
from dataclasses import dataclass
from typing import Callable, Optional, Union

from utils import CHUNK, make_dir
from checksums_check import compute_file_checksum, verify_checksums, format_checksum

_SENTINEL = object()


@dataclass
class CopyJob:
    rel_path: str
    src_path: str
    dst_path: str
    size: int = 0
    algo: str = "crc32"
    src_crc: Optional[Union[int, str]] = None
    dst_crc: Optional[Union[int, str]] = None
    verified: bool = False
    aborted_duplicate: bool = False
    renamed_from: Optional[str] = None
    renamed_to: Optional[str] = None
    speed_mbps: float = 0.0
    error: Optional[str] = None


def _short_uuid() -> str:
    return uuid.uuid4().hex[:8]


def _with_uuid_suffix(path: str, uid: str, is_sftp: bool = False) -> str:
    if is_sftp:
        if "/" in path:
            parent, name = path.rsplit("/", 1)
            stem, ext = os.path.splitext(name)
            return f"{parent}/{stem}_{uid}{ext}"
        stem, ext = os.path.splitext(path)
        return f"{stem}_{uid}{ext}"

    parent = os.path.dirname(path)
    name = os.path.basename(path)
    stem, ext = os.path.splitext(name)
    return os.path.join(parent, f"{stem}_{uid}{ext}")


def _dst_exists(path: str, sftp=None) -> bool:
    if sftp is None:
        return os.path.exists(path) or os.path.islink(path)
    try:
        sftp.stat(path)
        return True
    except IOError:
        return False


def _rename_dst(old_path: str, new_path: str, sftp=None):
    if sftp is None:
        os.replace(old_path, new_path)
    else:
        sftp.rename(old_path, new_path)


def _resolve_destination_collision(
    job: CopyJob,
    dst_sftp=None,
    notify: Optional[Callable[[str, CopyJob], None]] = None,
) -> bool:
    """
    Checks if `job.dst_path` already exists.
      - Returns False if checksums match (aborts copy as duplicate).
      - Returns True if no collision exists, OR after renaming existing file to
        `<stem>_<uuid_1><ext>` and updating `job.dst_path` to `<stem>_<uuid_2><ext>`.
    """
    if not _dst_exists(job.dst_path, sftp=dst_sftp):
        return True

    existing_crc = compute_file_checksum(job.dst_path, algo=job.algo, sftp=dst_sftp)
    if verify_checksums(job.src_crc, existing_crc):
        job.aborted_duplicate = True
        job.verified = False
        job.error = f"Abort copying as file already exists: {job.rel_path}"
        if notify:
            notify("aborted_duplicate", job)
        return False

    uuid_1 = _short_uuid()
    uuid_2 = _short_uuid()
    is_sftp = dst_sftp is not None

    old_dst = job.dst_path
    renamed_existing = _with_uuid_suffix(old_dst, uuid_1, is_sftp=is_sftp)
    new_incoming_dst = _with_uuid_suffix(old_dst, uuid_2, is_sftp=is_sftp)

    _rename_dst(old_dst, renamed_existing, sftp=dst_sftp)
    job.renamed_from = os.path.basename(old_dst)
    job.renamed_to = f"{os.path.basename(renamed_existing)} & {os.path.basename(new_incoming_dst)}"
    job.dst_path = new_incoming_dst

    if notify:
        notify("renamed_collision", job)
    return True


def build_file_list(
    src_root: str,
    dst_root: str,
    src_sftp=None,
    dst_sftp=None,
    algo: str = "crc32",
) -> list[CopyJob]:
    """Creates the ordered list of CopyJob items before transfer starts."""
    jobs: list[CopyJob] = []

    if src_sftp is None:
        src_root = os.path.abspath(os.path.expanduser(src_root))
        if os.path.isfile(src_root):
            name = os.path.basename(src_root)
            dst_file = (
                f"{dst_root.rstrip('/')}/{name}"
                if dst_sftp is not None
                else os.path.join(dst_root, name)
            )
            return [
                CopyJob(
                    rel_path=name,
                    src_path=src_root,
                    dst_path=dst_file,
                    size=os.path.getsize(src_root),
                    algo=algo,
                )
            ]

        for dirpath, _dirs, files in os.walk(src_root, followlinks=False):
            for name in sorted(files):
                full_src = os.path.join(dirpath, name)
                if os.path.islink(full_src):
                    continue
                rel = os.path.relpath(full_src, src_root).replace(os.sep, "/")
                full_dst = (
                    f"{dst_root.rstrip('/')}/{rel}"
                    if dst_sftp is not None
                    else os.path.join(dst_root, *rel.split("/"))
                )
                jobs.append(
                    CopyJob(
                        rel_path=rel,
                        src_path=full_src,
                        dst_path=full_dst,
                        size=os.path.getsize(full_src),
                        algo=algo,
                    )
                )
    else:
        src_root = src_root.rstrip("/") or "/"
        st = src_sftp.stat(src_root)
        if stat.S_ISREG(st.st_mode):
            name = src_root.rsplit("/", 1)[-1]
            dst_file = (
                f"{dst_root.rstrip('/')}/{name}"
                if dst_sftp is not None
                else os.path.join(dst_root, name)
            )
            return [
                CopyJob(
                    rel_path=name,
                    src_path=src_root,
                    dst_path=dst_file,
                    size=st.st_size,
                    algo=algo,
                )
            ]

        stack = [src_root]
        while stack:
            current = stack.pop()
            for ent in sorted(src_sftp.listdir_attr(current), key=lambda e: e.filename):
                full_src = f"{current.rstrip('/')}/{ent.filename}"
                if stat.S_ISLNK(ent.st_mode):
                    continue
                if stat.S_ISDIR(ent.st_mode):
                    stack.append(full_src)
                elif stat.S_ISREG(ent.st_mode):
                    rel = full_src[len(src_root):].lstrip("/")
                    full_dst = (
                        f"{dst_root.rstrip('/')}/{rel}"
                        if dst_sftp is not None
                        else os.path.join(dst_root, *rel.split("/"))
                    )
                    jobs.append(
                        CopyJob(
                            rel_path=rel,
                            src_path=full_src,
                            dst_path=full_dst,
                            size=ent.st_size,
                            algo=algo,
                        )
                    )

    return jobs


def _copy_stream(job: CopyJob, src_sftp=None, dst_sftp=None, emit=None, cancel=None):
    dst_parent = (
        job.dst_path.rsplit("/", 1)[0]
        if dst_sftp is not None
        else os.path.dirname(job.dst_path)
    )
    make_dir(dst_parent, sftp=dst_sftp)

    src_opener = src_sftp.open if src_sftp else open
    dst_opener = dst_sftp.open if dst_sftp else open

    bytes_copied = 0
    t0 = time.perf_counter()

    with src_opener(job.src_path, "rb") as fsrc, dst_opener(job.dst_path, "wb") as fdst:
        if src_sftp:
            fsrc.prefetch()
        if dst_sftp:
            fdst.set_pipelined(True)

        while not (cancel and cancel.is_set()):
            buf = fsrc.read(CHUNK)
            if not buf:
                break
            fdst.write(buf)
            bytes_copied += len(buf)
            elapsed = max(time.perf_counter() - t0, 1e-6)
            job.speed_mbps = (bytes_copied / (1024 * 1024)) / elapsed
            if emit:
                emit("copying", job)

    elapsed = max(time.perf_counter() - t0, 1e-6)
    job.speed_mbps = (bytes_copied / (1024 * 1024)) / elapsed


def run_single_job(
    job: CopyJob,
    src_sftp=None,
    dst_sftp=None,
    emit: Optional[Callable[[str, CopyJob], None]] = None,
    cancel: Optional[threading.Event] = None,
) -> CopyJob:
    """Executes Hash -> Collision Check -> Copy -> Verify for a single CopyJob."""
    notify = emit or (lambda stage, j: None)

    if cancel and cancel.is_set():
        return job

    try:
        job.src_crc = compute_file_checksum(job.src_path, algo=job.algo, sftp=src_sftp)
        notify("hashed", job)
    except Exception as e:
        job.error = f"Checksum error: {e}"
        notify("failed", job)
        return job

    if cancel and cancel.is_set():
        return job

    try:
        should_proceed = _resolve_destination_collision(job, dst_sftp=dst_sftp, notify=notify)
        if not should_proceed:
            return job
    except Exception as e:
        job.error = f"Collision check error: {e}"
        notify("failed", job)
        return job

    if cancel and cancel.is_set():
        return job

    try:
        _copy_stream(job, src_sftp, dst_sftp, emit=notify, cancel=cancel)
        notify("copied", job)
    except Exception as e:
        job.error = f"Copy error: {e}"
        notify("failed", job)
        return job

    if cancel and cancel.is_set():
        return job

    try:
        job.dst_crc = compute_file_checksum(job.dst_path, algo=job.algo, sftp=dst_sftp)
        if verify_checksums(job.src_crc, job.dst_crc):
            job.verified = True
            notify("verified", job)
        else:
            job.verified = False
            job.error = (
                f"{job.algo.upper()} mismatch "
                f"(src={format_checksum(job.src_crc)}, dst={format_checksum(job.dst_crc)})"
            )
            notify("failed", job)
    except Exception as e:
        job.verified = False
        job.error = f"Verify error: {e}"
        notify("failed", job)

    return job


def _run_normal_pipeline(
    jobs: list[CopyJob],
    emit: Callable[[str, CopyJob], None],
    cancel: threading.Event,
) -> list[CopyJob]:
    """Concurrent 3-worker pipeline for local transfers."""
    q_hash: queue.Queue = queue.Queue()
    q_copy: queue.Queue = queue.Queue()
    q_verify: queue.Queue = queue.Queue()
    results: list[CopyJob] = []
    results_lock = threading.Lock()

    for job in jobs:
        q_hash.put(job)
    q_hash.put(_SENTINEL)

    def worker_hash():
        while not cancel.is_set():
            item = q_hash.get()
            if item is _SENTINEL:
                q_copy.put(_SENTINEL)
                break
            job: CopyJob = item
            try:
                job.src_crc = compute_file_checksum(job.src_path, algo=job.algo, sftp=None)
                emit("hashed", job)
                q_copy.put(job)
            except Exception as e:
                job.error = f"Checksum error: {e}"
                emit("failed", job)
                with results_lock:
                    results.append(job)

    def worker_copy():
        while not cancel.is_set():
            item = q_copy.get()
            if item is _SENTINEL:
                q_verify.put(_SENTINEL)
                break
            job: CopyJob = item
            try:
                should_proceed = _resolve_destination_collision(job, dst_sftp=None, notify=emit)
                if not should_proceed:
                    with results_lock:
                        results.append(job)
                    continue

                _copy_stream(job, None, None, emit=emit, cancel=cancel)
                emit("copied", job)
                q_verify.put(job)
            except Exception as e:
                job.error = f"Copy error: {e}"
                emit("failed", job)
                with results_lock:
                    results.append(job)

    def worker_verify():
        while not cancel.is_set():
            item = q_verify.get()
            if item is _SENTINEL:
                break
            job: CopyJob = item
            try:
                job.dst_crc = compute_file_checksum(job.dst_path, algo=job.algo, sftp=None)
                if verify_checksums(job.src_crc, job.dst_crc):
                    job.verified = True
                    emit("verified", job)
                else:
                    job.verified = False
                    job.error = (
                        f"{job.algo.upper()} mismatch "
                        f"(src={format_checksum(job.src_crc)}, dst={format_checksum(job.dst_crc)})"
                    )
                    emit("failed", job)
            except Exception as e:
                job.verified = False
                job.error = f"Verify error: {e}"
                emit("failed", job)
            with results_lock:
                results.append(job)

    threads = [
        threading.Thread(target=worker_hash, name="xcopy-hasher", daemon=True),
        threading.Thread(target=worker_copy, name="xcopy-copier", daemon=True),
        threading.Thread(target=worker_verify, name="xcopy-verifier", daemon=True),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    return results


def xcopy(
    src_root: str,
    dst_root: str,
    src_sftp=None,
    dst_sftp=None,
    algo: str = "crc32",
    on_event: Optional[Callable[[str, CopyJob], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> list[CopyJob]:
    """Runs concurrent 3-worker pipeline locally, or graceful single-channel mode over SSH."""
    cancel = cancel_event or threading.Event()
    emit = on_event or (lambda stage, job: None)

    jobs = build_file_list(src_root, dst_root, src_sftp=src_sftp, dst_sftp=dst_sftp, algo=algo)
    if not jobs:
        return []

    is_ssh = (src_sftp is not None) or (dst_sftp is not None)
    if is_ssh:
        return [
            run_single_job(j, src_sftp=src_sftp, dst_sftp=dst_sftp, emit=emit, cancel=cancel)
            for j in jobs
            if not cancel.is_set()
        ]
    return _run_normal_pipeline(jobs, emit, cancel)
