#!/usr/bin/env python3
"""
Dual-Pane Curses TUI Entrypoint:
  - Handles keyboard navigation and command routing.
  - Supports connecting either active pane (A or B) to SSH/SFTP and disconnecting back to local.
  - Uses blocking character-by-character input for SSH prompts so prompts never vanish mid-typing.
"""

import os
import shlex
import curses
import threading
from typing import Optional

from utils import make_dir, fmt_bytes
from checksums_check import format_checksum, SUPPORTED_ALGOS
from ssh_connect import open_sftp_session
from compare import compare_paths
from xcopy import CopyJob, build_file_list, xcopy
from gcopy import gcopy
from remover import remover
from mover import mover
from link_monitor import LinkManager
from session import FileSession, DirEntry
from dashboard import Dashboard


class PaneContext:
    def __init__(self, name: str, session: FileSession, link_mgr: LinkManager):
        self.name = name
        self.session = session
        self.link_mgr = link_mgr
        self.entries: list[DirEntry] = []
        self.cursor: int = 0
        self.scroll: int = 0

    def refresh(self):
        try:
            self.entries = self.session.ls()
        except Exception:
            self.entries = []
        if self.cursor >= len(self.entries):
            self.cursor = max(0, len(self.entries) - 1)


class FileCopierTUI:
    def __init__(self, stdscr):
        self.stdscr = stdscr
        self.lock = threading.Lock()
        self.dashboard = Dashboard()
        self.algo = "crc32"

        start_dir = os.getcwd()
        sess_a = FileSession(start_dir, is_ssh=False)
        link_a = LinkManager(is_ssh=False, cwd=start_dir)
        link_a.start_monitor()

        sess_b = FileSession(start_dir, is_ssh=False)
        link_b = LinkManager(is_ssh=False, cwd=start_dir)
        link_b.start_monitor()

        self.panes = {
            "A": PaneContext("A", sess_a, link_a),
            "B": PaneContext("B", sess_b, link_b),
        }
        self.active_key = "A"

        self.cancel_event = threading.Event()
        self.worker_thread: Optional[threading.Thread] = None
        self.cmd_buffer: str = ""
        self.logs: list[str] = [
            "Ready. Type 'help' for commands. Tab switches Pane A / Pane B."
        ]

        self.panes["A"].refresh()
        self.panes["B"].refresh()

    @property
    def active_pane(self) -> PaneContext:
        return self.panes[self.active_key]

    @property
    def other_pane(self) -> PaneContext:
        return self.panes["B" if self.active_key == "A" else "A"]

    def log(self, msg: str):
        with self.lock:
            for line in str(msg).splitlines():
                self.logs.append(line)
            if len(self.logs) > 200:
                self.logs = self.logs[-200:]

    def _on_xcopy_event(self, stage: str, job: CopyJob):
        self.panes["A"].link_mgr.notify_xcopy_heartbeat()
        self.panes["B"].link_mgr.notify_xcopy_heartbeat()
        self.dashboard.record_event(stage, job)

        if stage == "verified":
            self.log(
                f"[VERIFIED=True] {job.rel_path} "
                f"({job.algo.upper()}={format_checksum(job.dst_crc)}, {job.speed_mbps:.2f} MB/s)"
            )
        elif stage == "moved":
            self.log(f"[MOVED -> ..trash] {job.rel_path}")
        elif stage == "failed":
            self.log(f"[FAILED] {job.rel_path}: {job.error}")

    def _run_transfer_async(
        self,
        mode: str,
        src_path: str,
        dst_path: str,
        src_pane: PaneContext,
        dst_pane: PaneContext,
    ):
        if self.worker_thread and self.worker_thread.is_alive():
            self.log("A transfer is already running. Type 'cancel' to abort.")
            return

        self.cancel_event.clear()
        src_sftp = src_pane.session.sftp if src_pane.session.is_ssh else None
        dst_sftp = dst_pane.session.sftp if dst_pane.session.is_ssh else None
        algo = self.algo

        def _job():
            self.panes["A"].link_mgr.notify_xcopy_start()
            self.panes["B"].link_mgr.notify_xcopy_start()
            try:
                planned = build_file_list(
                    src_path, dst_path, src_sftp=src_sftp, dst_sftp=dst_sftp, algo=algo
                )
                self.dashboard.start_batch(mode, planned)

                if mode == "copy":
                    jobs = xcopy(
                        src_path,
                        dst_path,
                        src_sftp=src_sftp,
                        dst_sftp=dst_sftp,
                        algo=algo,
                        on_event=self._on_xcopy_event,
                        cancel_event=self.cancel_event,
                    )
                elif mode == "gcopy":
                    jobs = gcopy(
                        src_path,
                        dst_path,
                        src_sftp=src_sftp,
                        dst_sftp=dst_sftp,
                        algo=algo,
                        on_event=self._on_xcopy_event,
                        cancel_event=self.cancel_event,
                    )
                elif mode == "move":
                    jobs = mover(
                        src_path,
                        dst_path,
                        src_sftp=src_sftp,
                        dst_sftp=dst_sftp,
                        algo=algo,
                        on_event=self._on_xcopy_event,
                        cancel_event=self.cancel_event,
                    )
                else:
                    jobs = []

                ok = sum(1 for j in jobs if j.verified)
                self.log(f"{mode.upper()} complete: {ok}/{len(jobs)} verified True.")
            except Exception as e:
                self.log(f"{mode.upper()} error: {e}")
            finally:
                self.panes["A"].link_mgr.notify_xcopy_end()
                self.panes["B"].link_mgr.notify_xcopy_end()
                self.dashboard.finish_batch()
                self.panes["A"].refresh()
                self.panes["B"].refresh()

        self.worker_thread = threading.Thread(target=_job, daemon=True)
        self.worker_thread.start()

    def _prompt_input(self, label: str, secret: bool = False) -> str:
        """
        Reads interactive prompt input reliably using blocking `getch()`
        so `timeout(250)` from the main render loop never cuts prompts short.
        """
        h, w = self.stdscr.getmaxyx()
        curses.flushinp()
        self.stdscr.timeout(-1)
        curses.curs_set(1)
        buf = ""

        try:
            while True:
                shown = ("*" * len(buf)) if secret else buf
                prompt_text = f"{label}: {shown}"
                self.stdscr.attron(curses.A_REVERSE)
                self.stdscr.addstr(h - 1, 0, " " * (w - 1))
                self.stdscr.addstr(h - 1, 0, prompt_text[: w - 1])
                self.stdscr.attroff(curses.A_REVERSE)
                self.stdscr.refresh()

                ch = self.stdscr.getch()
                if ch in (10, 13):  # Enter
                    return buf.strip()
                elif ch == 27:  # Esc
                    return ""
                elif ch in (curses.KEY_BACKSPACE, 127, 8):
                    buf = buf[:-1]
                elif 32 <= ch <= 126:
                    buf += chr(ch)
        finally:
            curses.curs_set(0)
            self.stdscr.timeout(250)

    def _connect_active_pane_ssh(self):
        target_key = self.active_key
        host = self._prompt_input(f"[Pane {target_key}] SSH Host / IP")
        if not host:
            self.log("SSH connect cancelled.")
            return
        port_str = self._prompt_input("SSH Port [22]") or "22"
        user = self._prompt_input("SSH Username")
        if not user:
            self.log("SSH connect cancelled (no username).")
            return
        password = self._prompt_input("SSH Password", secret=True)
        remote_path = self._prompt_input("Remote Directory [.]") or "."

        self.log(f"Connecting Pane {target_key} to {user}@{host}:{port_str}...")
        self.dashboard.render(self.stdscr, self)
        try:
            client, sftp = open_sftp_session(host, int(port_str), user, password)
            sess = FileSession(
                remote_path,
                is_ssh=True,
                ssh_client=client,
                sftp_client=sftp,
                host=host,
                port=int(port_str),
                user=user,
            )
            self.panes[target_key].link_mgr.stop_monitor()
            if self.panes[target_key].session.ssh_client:
                self.panes[target_key].session.ssh_client.close()

            link_mgr = LinkManager(
                is_ssh=True,
                ssh_client=client,
                sftp_client=sftp,
                host=host,
                port=int(port_str),
                user=user,
                cwd=sess.cwd(),
            )
            link_mgr.start_monitor()
            self.panes[target_key] = PaneContext(target_key, sess, link_mgr)
            self.panes[target_key].refresh()
            self.log(f"Pane {target_key} connected: {sess.whoami()}:{sess.cwd()}")
        except Exception as e:
            self.log(f"SSH connect failed: {e}")

    def _disconnect_active_pane(self):
        target_key = self.active_key
        p = self.panes[target_key]
        if not p.session.is_ssh:
            self.log(f"Pane {target_key} is already in LOCAL mode.")
            return

        p.link_mgr.stop_monitor()
        if p.session.ssh_client:
            p.session.ssh_client.close()

        local_dir = os.getcwd()
        sess = FileSession(local_dir, is_ssh=False)
        link_mgr = LinkManager(is_ssh=False, cwd=local_dir)
        link_mgr.start_monitor()
        self.panes[target_key] = PaneContext(target_key, sess, link_mgr)
        self.panes[target_key].refresh()
        self.log(f"Pane {target_key} switched back to LOCAL: {local_dir}")

    def execute_command(self, raw_cmd: str):
        raw_cmd = raw_cmd.strip()
        if not raw_cmd:
            return
        self.log(f"> {raw_cmd}")

        try:
            parts = shlex.split(raw_cmd)
        except ValueError as e:
            self.log(f"Parse error: {e}")
            return

        cmd = parts[0].lower()
        args = parts[1:]
        pane = self.active_pane
        other = self.other_pane

        try:
            if cmd in ("quit", "exit", "q"):
                raise KeyboardInterrupt

            elif cmd == "help":
                self.log(
                    "cd <dir> | ls [dir] | pwd | cwd | whoami | "
                    "copy/xcopy/scopy <src> [dst] | gcopy <src> [dst] | mv <src> [dst] | "
                    "rm <path> | mkdir <dir> | compare <a> [b] | algo <crc32|md5|sha256> | "
                    "get link | show link | link speed | connect | disconnect | pane a|b | cancel | quit"
                )

            elif cmd == "algo" and args:
                chosen = args[0].lower()
                if chosen in SUPPORTED_ALGOS:
                    self.algo = chosen
                    self.log(f"Checksum algorithm set to: {self.algo}")
                else:
                    self.log(f"Supported algorithms: {', '.join(SUPPORTED_ALGOS)}")

            elif cmd == "pane" and args:
                target = args[0].upper()
                if target in ("A", "B"):
                    self.active_key = target
                    self.log(f"Switched active pane to {target}")

            elif cmd == "connect":
                self._connect_active_pane_ssh()

            elif cmd == "disconnect":
                self._disconnect_active_pane()

            elif cmd == "cancel":
                self.cancel_event.set()
                self.log("Cancel signal sent.")

            elif cmd == "cd":
                new_cwd = pane.session.cd(args[0] if args else "~")
                pane.link_mgr.update_cwd(new_cwd)
                pane.cursor = 0
                pane.refresh()
                self.log(f"cwd -> {new_cwd}")

            elif cmd == "ls":
                items = pane.session.ls(args[0] if args else None)
                listing = ", ".join(
                    f"{e.name}/" if e.is_dir else f"{e.name} ({fmt_bytes(e.size)})"
                    for e in items[:25]
                )
                self.log(f"[{len(items)} items] {listing or '(empty)'}")

            elif cmd == "pwd":
                self.log(f"pwd (parent root): {pane.session.pwd()}")

            elif cmd == "cwd":
                self.log(f"cwd (current dir): {pane.session.cwd()}")

            elif cmd == "whoami":
                self.log(pane.session.whoami())

            elif cmd in ("copy", "cp", "xcopy", "scopy", "gcopy"):
                if not args:
                    if not pane.entries:
                        self.log("Nothing selected.")
                        return
                    src = pane.session.resolve_path(pane.entries[pane.cursor].name)
                    dst = other.session.cwd()
                elif len(args) == 1:
                    src = pane.session.resolve_path(args[0])
                    dst = other.session.cwd()
                else:
                    src = pane.session.resolve_path(args[0])
                    dst = other.session.resolve_path(args[1])

                mode = "gcopy" if cmd == "gcopy" else "copy"
                self._run_transfer_async(mode, src, dst, pane, other)

            elif cmd in ("mv", "move"):
                if not args:
                    if not pane.entries:
                        self.log("Nothing selected.")
                        return
                    src = pane.session.resolve_path(pane.entries[pane.cursor].name)
                    dst = other.session.cwd()
                elif len(args) == 1:
                    src = pane.session.resolve_path(args[0])
                    dst = other.session.cwd()
                else:
                    src = pane.session.resolve_path(args[0])
                    dst = other.session.resolve_path(args[1])

                self._run_transfer_async("move", src, dst, pane, other)

            elif cmd in ("compare", "diff", "cmp"):
                if len(args) == 0:
                    path_a = pane.session.cwd()
                    path_b = other.session.cwd()
                elif len(args) == 1:
                    path_a = pane.session.resolve_path(args[0])
                    path_b = other.session.resolve_path(args[0])
                else:
                    path_a = pane.session.resolve_path(args[0])
                    path_b = other.session.resolve_path(args[1])

                sftp_a = pane.session.sftp if pane.session.is_ssh else None
                sftp_b = other.session.sftp if other.session.is_ssh else None
                self.log(f"Comparing ({self.algo}) {path_a} <-> {path_b}...")
                self.dashboard.render(self.stdscr, self)
                _is_dup, report = compare_paths(
                    path_a, path_b, sftp_a=sftp_a, sftp_b=sftp_b, algo=self.algo
                )
                for ln in report.splitlines()[-15:]:
                    self.log(ln)

            elif cmd in ("rm", "remove"):
                if not args:
                    if not pane.entries:
                        return
                    target = pane.session.resolve_path(pane.entries[pane.cursor].name)
                else:
                    target = pane.session.resolve_path(args[0])

                sftp = pane.session.sftp if pane.session.is_ssh else None
                trashed = remover(target, sftp=sftp)
                pane.refresh()
                self.log(f"Moved to trash: {trashed}")

            elif cmd == "mkdir":
                if not args:
                    self.log("Usage: mkdir <directory_name>")
                    return
                target = pane.session.resolve_path(args[0])
                sftp = pane.session.sftp if pane.session.is_ssh else None
                created = make_dir(target, sftp=sftp)
                pane.refresh()
                self.log(f"Created directory: {created}")

            elif cmd == "get" and args and args[0].lower() == "link":
                self.log(pane.link_mgr.get_link())

            elif cmd == "show" and args and args[0].lower() == "link":
                self.log(pane.link_mgr.show_link())

            elif cmd == "link" and args and args[0].lower() == "speed":
                self.log("Measuring link speed...")
                self.dashboard.render(self.stdscr, self)
                peak, summary = pane.link_mgr.measure_link_speed(
                    pane.session.cwd(), last_xcopy_mbps=self.dashboard.get_last_speed()
                )
                self.dashboard.set_external_speed(peak)
                self.log(summary)

            else:
                self.log(f"Unknown command: {cmd} (type 'help')")

        except KeyboardInterrupt:
            raise
        except Exception as e:
            self.log(f"Error: {e}")

    def run(self):
        curses.curs_set(0)
        self.stdscr.timeout(250)

        while True:
            self.dashboard.render(self.stdscr, self)
            ch = self.stdscr.getch()
            if ch == -1:
                continue

            if ch == 9:  # Tab
                self.active_key = "B" if self.active_key == "A" else "A"
            elif ch == curses.KEY_UP:
                p = self.active_pane
                if p.cursor > 0:
                    p.cursor -= 1
            elif ch == curses.KEY_DOWN:
                p = self.active_pane
                if p.cursor < len(p.entries) - 1:
                    p.cursor += 1
            elif ch in (10, 13):  # Enter
                if self.cmd_buffer.strip():
                    cmd = self.cmd_buffer
                    self.cmd_buffer = ""
                    self.execute_command(cmd)
                else:
                    p = self.active_pane
                    if p.entries and p.entries[p.cursor].is_dir:
                        self.execute_command(f'cd "{p.entries[p.cursor].name}"')
            elif ch in (curses.KEY_BACKSPACE, 127, 8):
                if self.cmd_buffer:
                    self.cmd_buffer = self.cmd_buffer[:-1]
                else:
                    self.execute_command("cd ..")
            elif 32 <= ch <= 126:
                self.cmd_buffer += chr(ch)


def main():
    def _wrapped(stdscr):
        app = FileCopierTUI(stdscr)
        try:
            app.run()
        except KeyboardInterrupt:
            pass
        finally:
            for key in ("A", "B"):
                app.panes[key].link_mgr.stop_monitor()
                if app.panes[key].session.ssh_client:
                    app.panes[key].session.ssh_client.close()

    curses.wrapper(_wrapped)


if __name__ == "__main__":
    main()
