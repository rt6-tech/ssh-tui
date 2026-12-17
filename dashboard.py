#!/usr/bin/env python3
"""
Live Telemetry & Curses Dashboard Renderer:
  - Tracks real-time xcopy/gcopy/mover stage counts, rolling speed, and ETA.
  - Delegates color styling to `color.py` and spinner frames to `anim.py`.
"""

import time
import curses
import threading
from dataclasses import dataclass, field

from xcopy import CopyJob
from utils import fmt_bytes, fmt_speed, fmt_eta
from color import ThemeColors
from anim import SpinnerAnimator


@dataclass
class TransferMetrics:
    mode: str = "IDLE"
    active: bool = False
    total_files: int = 0
    total_bytes: int = 0
    hashed_files: int = 0
    copied_files: int = 0
    verified_files: int = 0
    moved_files: int = 0
    failed_files: int = 0
    completed_bytes: int = 0
    current_file: str = ""
    current_speed_mbps: float = 0.0
    started_at: float = 0.0
    _seen_sizes: dict[str, int] = field(default_factory=dict)

    def reset(self, mode: str, jobs: list[CopyJob] | None = None):
        self.mode = mode.upper()
        self.active = True
        self.total_files = len(jobs) if jobs else 0
        self.total_bytes = sum(j.size for j in jobs) if jobs else 0
        self.hashed_files = 0
        self.copied_files = 0
        self.verified_files = 0
        self.moved_files = 0
        self.failed_files = 0
        self.completed_bytes = 0
        self.current_file = ""
        self.current_speed_mbps = 0.0
        self.started_at = time.perf_counter()
        self._seen_sizes.clear()

    def finish(self):
        self.active = False
        self.mode = "IDLE"
        self.current_file = ""


class Dashboard:
    def __init__(self):
        self._lock = threading.Lock()
        self.metrics = TransferMetrics()
        self.theme = ThemeColors()
        self.spinner = SpinnerAnimator()
        self.loading_dir = False

    def start_batch(self, mode: str, jobs: list[CopyJob] | None = None):
        with self._lock:
            self.metrics.reset(mode, jobs)

    def finish_batch(self):
        with self._lock:
            self.metrics.finish()

    def set_external_speed(self, mbps: float):
        with self._lock:
            self.metrics.current_speed_mbps = mbps

    def get_last_speed(self) -> float:
        with self._lock:
            return self.metrics.current_speed_mbps

    def record_event(self, stage: str, job: CopyJob):
        with self._lock:
            m = self.metrics
            m.current_file = job.rel_path
            if job.speed_mbps > 0:
                m.current_speed_mbps = job.speed_mbps

            if stage == "hashed":
                m.hashed_files += 1
            elif stage == "copied":
                m.copied_files += 1
                if job.rel_path not in m._seen_sizes:
                    m._seen_sizes[job.rel_path] = job.size
                    m.completed_bytes += job.size
            elif stage == "verified":
                m.verified_files += 1
            elif stage == "moved":
                m.moved_files += 1
            elif stage in ("failed", "aborted_duplicate"):
                m.failed_files += 1

    def render(self, stdscr, tui_state):
        self.theme.init()
        stdscr.erase()
        h, w = stdscr.getmaxyx()
        if h < 16 or w < 64:
            stdscr.addstr(0, 0, "Terminal too small (need >= 64x16)", self.theme.yellow())
            stdscr.refresh()
            return

        pane = tui_state.active_pane
        link_txt = pane.link_mgr.show_link()

        with self._lock:
            m = self.metrics
            is_busy = m.active or self.loading_dir
            spin = self.spinner.current(is_busy)
            activity_tag = "LOADING DIR" if self.loading_dir else m.mode
            speed_str = fmt_speed(m.current_speed_mbps)
            total_f = max(m.total_files, m.hashed_files, m.verified_files + m.failed_files)
            done_f = m.verified_files + m.failed_files
            rem_bytes = max(0, m.total_bytes - m.completed_bytes)
            eta_str = fmt_eta(rem_bytes, m.current_speed_mbps) if m.active else "--:--"
            counters = (
                f"H:{m.hashed_files} C:{m.copied_files} "
                f"V:{m.verified_files} M:{m.moved_files} ERR:{m.failed_files}"
            )
            cur_file = m.current_file

        # Row 0: Top Header
        header = (
            f" {spin} [{pane.name}] USER: {pane.session.whoami()} | "
            f"MODE: {activity_tag} | SPEED: {speed_str} | ETA: {eta_str}"
        )
        header_attr = (
            self.theme.magenta(curses.A_BOLD | curses.A_REVERSE)
            if is_busy
            else self.theme.cyan(curses.A_BOLD | curses.A_REVERSE)
        )
        stdscr.addstr(0, 0, header[: w - 1].ljust(w - 1), header_attr)

        # Row 1: PWD (parent root) vs CWD (current directory)
        paths_line = f" PWD(root): {pane.session.pwd()}   CWD: {pane.session.cwd()}"
        stdscr.addstr(1, 0, paths_line[: w - 1], self.theme.blue())

        # Row 2: Link health & worker counters
        link_attr = (
            self.theme.yellow()
            if "CLOSED" in link_txt or "UNKNOWN" in link_txt
            else self.theme.cyan()
        )
        link_line = f" {link_txt}  |  {counters}"
        stdscr.addstr(2, 0, link_line[: w - 1], link_attr)

        # Row 3: Progress bar
        ratio = (done_f / total_f) if total_f > 0 else 0.0
        bar_w = max(10, min(30, w // 4))
        filled = int(bar_w * min(1.0, ratio))
        bar = "#" * filled + "-" * (bar_w - filled)
        spin_prefix = f"{spin} " if is_busy else ""
        prog_line = f" {spin_prefix}[{bar}] {done_f}/{total_f} ({ratio * 100:5.1f}%) {cur_file}"
        stdscr.addstr(3, 0, prog_line[: w - 1], self.theme.magenta() if is_busy else self.theme.blue())

        # Dual Panes
        mid_x = w // 2
        header_row = 4
        list_top = 5
        log_height = 6
        list_bottom = h - log_height - 2
        visible_rows = max(1, list_bottom - list_top)

        for key, x_start, box_w in (("A", 0, mid_x - 1), ("B", mid_x, w - mid_x - 1)):
            p = tui_state.panes[key]
            is_act = key == tui_state.active_key
            tag = "SSH" if p.session.is_ssh else "LOCAL"
            sort_tag = p.session.sort_label()
            title = f" {'*' if is_act else ' '}Pane {key} [{tag}|{sort_tag}]: {p.session.cwd()} "
            title_attr = (
                self.theme.cyan(curses.A_BOLD | curses.A_UNDERLINE)
                if is_act
                else self.theme.blue(curses.A_BOLD)
            )
            stdscr.addstr(header_row, x_start, title[:box_w].ljust(box_w), title_attr)

            if p.cursor < p.scroll:
                p.scroll = p.cursor
            elif p.cursor >= p.scroll + visible_rows:
                p.scroll = p.cursor - visible_rows + 1

            for row_idx in range(visible_rows):
                ent_idx = p.scroll + row_idx
                y = list_top + row_idx
                if ent_idx >= len(p.entries):
                    break
                ent = p.entries[ent_idx]
                prefix = "[D] " if ent.is_dir else "    "
                sz = "<DIR>" if ent.is_dir else fmt_bytes(ent.size)
                name_space = max(5, box_w - 12)
                line = f"{prefix}{ent.name[:name_space]:<{name_space}} {sz:>7}"

                if is_act and ent_idx == p.cursor:
                    stdscr.addstr(
                        y,
                        x_start,
                        line[:box_w],
                        self.theme.yellow(curses.A_BOLD | curses.A_REVERSE),
                    )
                else:
                    row_attr = self.theme.cyan() if ent.is_dir else self.theme.blue()
                    stdscr.addstr(y, x_start, line[:box_w], row_attr)

        for y in range(header_row, list_bottom):
            stdscr.addch(y, mid_x - 1, "|", self.theme.blue())

        # Log panel
        stdscr.hline(list_bottom, 0, "-", w - 1, self.theme.blue())
        with tui_state.lock:
            recent_logs = tui_state.logs[-(log_height - 1) :]
        for idx, line in enumerate(recent_logs):
            stdscr.addstr(list_bottom + 1 + idx, 0, line[: w - 1], self.theme.for_log_line(line))

        # Command prompt
        prompt = f"[{tui_state.active_key}]$ {tui_state.cmd_buffer}"
        stdscr.addstr(
            h - 1,
            0,
            prompt[: w - 1].ljust(w - 1),
            self.theme.magenta(curses.A_BOLD),
        )
        stdscr.refresh()
