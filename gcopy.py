#!/usr/bin/env python3
"""
Group Copy (`gcopy`) Scheduler:
  - Discovers all files upfront.
  - Pairs 2 Large + 2 Small files (4 active slots) and hands each to `xcopy.run_single_job`.
  - Refills finished slots immediately from waiting queues.
  - Runs gracefully (1 active slot, 2L+2S interleaved order) over SSH/Paramiko.
"""

from collections import deque
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
import threading
from typing import Callable, Optional

from xcopy import CopyJob, build_file_list, run_single_job


def _split_large_and_small(jobs: list[CopyJob]) -> tuple[deque[CopyJob], deque[CopyJob]]:
    sorted_asc = sorted(jobs, key=lambda j: j.size)
    mid = len(sorted_asc) // 2
    small_half = sorted_asc[:mid]
    large_half = list(reversed(sorted_asc[mid:]))
    return deque(large_half), deque(small_half)


def _pop_next_balanced(
    large_q: deque[CopyJob],
    small_q: deque[CopyJob],
    prefer_large: bool,
) -> Optional[CopyJob]:
    if prefer_large:
        if large_q:
            return large_q.popleft()
        if small_q:
            return small_q.popleft()
    else:
        if small_q:
            return small_q.popleft()
        if large_q:
            return large_q.popleft()
    return None


def gcopy(
    src_root: str,
    dst_root: str,
    src_sftp=None,
    dst_sftp=None,
    algo: str = "crc32",
    on_event: Optional[Callable[[str, CopyJob], None]] = None,
    cancel_event: Optional[threading.Event] = None,
    group_size: int = 4,
) -> list[CopyJob]:
    cancel = cancel_event or threading.Event()
    emit = on_event or (lambda stage, job: None)

    jobs = build_file_list(src_root, dst_root, src_sftp=src_sftp, dst_sftp=dst_sftp, algo=algo)
    if not jobs:
        return []

    large_q, small_q = _split_large_and_small(jobs)
    is_ssh = (src_sftp is not None) or (dst_sftp is not None)

    # Graceful SSH mode: 2-Large + 2-Small interleaved order, 1 active transfer at a time
    if is_ssh:
        results: list[CopyJob] = []
        pattern = [True, True, False, False]
        idx = 0
        while (large_q or small_q) and not cancel.is_set():
            job = _pop_next_balanced(large_q, small_q, prefer_large=pattern[idx % 4])
            idx += 1
            if job is None:
                break
            results.append(
                run_single_job(job, src_sftp=src_sftp, dst_sftp=dst_sftp, emit=emit, cancel=cancel)
            )
        return results

    # Normal local mode: 4 concurrent slots (2 Large + 2 Small)
    results: list[CopyJob] = []
    active_futures = {}

    def submit_slot(pool: ThreadPoolExecutor, want_large: bool) -> bool:
        if want_large and large_q:
            job, is_large = large_q.popleft(), True
        elif not want_large and small_q:
            job, is_large = small_q.popleft(), False
        elif large_q:
            job, is_large = large_q.popleft(), True
        elif small_q:
            job, is_large = small_q.popleft(), False
        else:
            return False

        fut = pool.submit(run_single_job, job, None, None, emit, cancel)
        active_futures[fut] = (job, is_large)
        return True

    with ThreadPoolExecutor(max_workers=group_size, thread_name_prefix="gcopy") as pool:
        for want_large in [True, True, False, False][:group_size]:
            if not submit_slot(pool, want_large):
                break

        while active_futures and not cancel.is_set():
            done_set, _ = wait(active_futures.keys(), return_when=FIRST_COMPLETED)
            for fut in done_set:
                finished_job, was_large = active_futures.pop(fut)
                results.append(finished_job)
                if not cancel.is_set():
                    submit_slot(pool, want_large=was_large)

    return results
