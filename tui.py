#!/usr/bin/env python3
"""
Dual-Pane Curses TUI Entrypoint:
  - Uses `DirectoryAutoRefresher` from `utils.py` (5-second polling; skips SSH panes while jobs are active).
  - Uses `ThemeColors` from `color.py` and `SpinnerAnimator` via `Dashboard`.
  - Logs directory listing errors directly to the TUI activity log.
  - Runs SSH comparisons asynchronously with a status message, active spinner, and LinkManager guard.
  - Supports `ssh connect [user@]<ip>[:port]` shorthand, blank-user -> $USER fallback,
    and `reconnect` reusing the active/previous SSH host & port.
  - Supports case-insensitive sort commands (`s`, `sa`, `sfa`, `sd`, `sfd`, `stn`, `sdn`,
    `stdn`, `sto`, `sdo`, `stdo`, `name`) and `xcopy *` routed through `gcopy`.
"""

import os
import shlex
import curses
import threading
from typing import Callable, Optional

from utils import make_dir, fmt_bytes, DirectoryAutoRefresher
from checksums_check import format_checksum, SUPPORTED_ALGOS
from ssh_connect import open_sftp_session
from compare import compare_paths
from xcopy import CopyJob, build_file_list, xcopy
from gcopy import gcopy
from remover import remover
from mover import mover
from link_monitor import LinkManager
from session import FileSession, DirEntry, SORT_ALIASES
from dashboard import Dashboard


class PaneContext:
    def __init__(
        self,
        name: str,
        session: FileSession,
        link_mgr: LinkManager,
        on_error: Optional[Callable[[str], None]] = None,
    ):
        self.name = name
        self.session = session
        self.link_mgr = link_mgr
        self.on_error = on_error
        self.entries: list[DirEntry] = []
        self.cursor: int = 0
        self.scroll: int = 0
        self.last_sig: Optional[tuple] = None
        self.last_ssh_target: Optional[dict] = None

    def refresh(self):
        try:
            self.entries = self.session.ls()
            self.last_sig = self.session.dir_signature()
        except Exception as e:
            self.entries = []
            if self.on_error:
                self.on_error(f"[Pane {self.name} ls error] {e}")
        if self.cursor >= len(self.entries):
            self.cursor = max(0, len(self.entries) - 1)

    def refresh_if_modified(self) -> bool:
        try:
            sig = self.session.dir_signature()
            if sig != self.last_sig:
                selected_name = (
                    self.entries[self.cursor].name
                    if self.entries and 0 <= self.cursor < len(self.entries)
                    else None
                )
                self.entries = self.session.ls()
                self.last_sig = sig
                if selected_name:
                    for idx, ent in enumerate(self.entries):
                        if ent.name == selected_name:
                            self.cursor = idx
                            break
                if self.cursor >= len(self.entries):
                    self.cursor = max(0, len(self.entries) - 1)
                return True
        except Exception as e:
            if self.on_error:
                self.on_error(f"[Pane {self.name} auto-refresh error] {e}")
        return False


def _parse_ssh_target_spec(spec: str) -> tuple[Optional[str], str, Optional[int]]:
    """Parses `[username@]IP[:PORT]` into `(user_or_None, host, port_or_None)`."""
    user: Optional[str] = None
    host_port = spec.strip()

    if "@" in host_port:
        user, host_port = host_port.split("@", 1)

    host = host_port
    port: Optional[int] = None
    if ":" in host_port:
        host_part, port_part = host_port.rsplit(":", 1)
        if port_part.isdigit():
            host = host_part
            port = int(port_part)

    return user, host, port


class FileCopierTUI:
    def __init__(self, stdscr):
        self.stdscr = stdscr
        self.lock = threading.Lock()
        self.dashboard = Dashboard()
        self.auto_refresher = DirectoryAutoRefresher(interval_sec=5.0)
        self.algo = "crc32"

        self.cmd_buffer: str = ""
        self.logs: list[str] = [
            "Ready. Type 'help' for commands. Tab switches Pane A / Pane B. Press 's' to sort by size."
        ]

        start_dir = os.getcwd()
        sess_a = FileSession(start_dir, is_ssh=False)
        link_a = LinkManager(is_ssh=False, cwd=start_dir)
        link_a.start_monitor()

        sess_b = FileSession(start_dir, is_ssh=False)
        link_b = LinkManager(is_ssh=False, cwd=start_dir)
        link_b.start_monitor()

        self.panes = {
            "A": PaneContext("A", sess_a, link_a, on_error=self.log),
            "B": PaneContext("B", sess_b, link_b, on_error=self.log),
        }
        self.active_key = "A"

        self.cancel_event = threading.Event()
        self.worker_thread: Optional[threading.Thread] = None
        self.compare_thread: Optional[threading.Thread] = None

        self._refresh_pane_with_spinner(self.panes["A"])
        self._refresh_pane_with_spinner(self.panes["B"])

    @property
    def active_pane(self) -> PaneContext:
        return self.panes[self.active_key]

    @property
    def other_pane(self) -> PaneContext:
        return self.panes["B" if self.active_key == "A" else "A"]

    def _has_active_job(self) -> bool:
        transfer_busy = bool(self.worker_thread and self.worker_thread.is_alive())
        compare_busy = bool(self.compare_thread and self.compare_thread.is_alive())
        return transfer_busy or compare_busy

    def log(self, msg: str):
        with self.lock:
            for line in str(msg).splitlines():
                self.logs.append(line)
            if len(self.logs) > 200:
                self.logs = self.logs[-200:]

    def _set_loading(self, active: bool):
        self.dashboard.loading_dir = active

    def _refresh_pane_with_spinner(self, pane: PaneContext):
        self._set_loading(True)
        self.dashboard.render(self.stdscr, self)
        try:
            pane.refresh()
        finally:
            self._set_loading(False)

    def _apply_sort(self, mode_token: str):
        pane = self.active_pane
        resolved = pane.session.set_sort(mode_token)
        pane.cursor = 0
        pane.scroll = 0
        self._refresh_pane_with_spinner(pane)
        self.log(f"[Pane {pane.name}] Sorted by: {pane.session.sort_label()} ({resolved})")

    def _on_xcopy_event(self, stage: str, job: CopyJob):
        self.panes["A"].link_mgr.notify_xcopy_heartbeat()
        self.panes["B"].link_mgr.notify_xcopy_heartbeat()
        self.dashboard.record_event(stage, job)

        if stage == "aborted_duplicate":
            self.log(f"[ABORTED] Abort copying as file already exists: {job.rel_path}")
        elif stage == "renamed_collision":
            self.log(f"[COLLISION RENAMED] {job.renamed_from} -> {job.renamed_to}")
        elif stage == "verified":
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
        if self._has_active_job():
            self.log("A transfer or comparison is already running. Type 'cancel' to abort.")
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
                aborted = sum(1 for j in jobs if j.aborted_duplicate)
                extra = f" ({aborted} skipped as identical)" if aborted else ""
                self.log(f"{mode.upper()} complete: {ok}/{len(jobs)} verified True{extra}.")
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

    def _prompt_input(self, label: str, secret: bool = False) -> Optional[str]:
        """
        Reads interactive prompt input reliably using blocking `getch()`.
        Returns `None` if cancelled with Esc, or the stripped string (may be `""`).
        """
        h, w = self.stdscr.getmaxyx()
        curses.flushinp()
        self.stdscr.timeout(-1)
        curses.curs_set(1)
        buf = ""
        prompt_attr = self.dashboard.theme.yellow(curses.A_BOLD | curses.A_REVERSE)

        try:
            while True:
                shown = ("*" * len(buf)) if secret else buf
                prompt_text = f"{label}: {shown}"
                self.stdscr.attron(prompt_attr)
                self.stdscr.addstr(h - 1, 0, " " * (w - 1))
                self.stdscr.addstr(h - 1, 0, prompt_text[: w - 1])
                self.stdscr.attroff(prompt_attr)
                self.stdscr.refresh()

                ch = self.stdscr.getch()
                if ch in (10, 13):  # Enter
                    return buf.strip()
                elif ch == 27:  # Esc
                    return None
                elif ch in (curses.KEY_BACKSPACE, 127, 8):
                    buf = buf[:-1]
                elif 32 <= ch <= 126:
                    buf += chr(ch)
        finally:
            curses.curs_set(0)
            self.stdscr.timeout(250)

    def _connect_active_pane_ssh(
        self,
        preset_host: Optional[str] = None,
        preset_port: Optional[int] = None,
        preset_user: Optional[str] = None,
        preset_dir: Optional[str] = None,
        ask_user_always: bool = False,
    ):
        target_key = self.active_key
        prev_target = self.panes[target_key].last_ssh_target

        # 1. Host
        host = preset_host
        if not host:
            host = self._prompt_input(f"[Pane {target_key}] SSH Host / IP")
            if not host:
                self.log("SSH connect cancelled.")
                return

        # 2. Port
        port = preset_port
        if port is None:
            port_in = self._prompt_input("SSH Port [22]")
            if port_in is None:
                self.log("SSH connect cancelled.")
                return
            port = int(port_in) if port_in else 22

        # 3. Username (blank allowed -> open_sftp_session tries blank first, then $USER)
        user = preset_user
        if user is None or ask_user_always:
            user_in = self._prompt_input("SSH Username [blank -> $USER]")
            if user_in is None:
                self.log("SSH connect cancelled.")
                return
            user = user_in

        # 4. Password
        password = self._prompt_input("SSH Password", secret=True)
        if password is None:
            self.log("SSH connect cancelled.")
            return

        # 5. Remote directory
        remote_path = preset_dir
        if remote_path is None:
            dir_in = self._prompt_input("Remote Directory [.]")
            if dir_in is None:
                self.log("SSH connect cancelled.")
                return
            remote_path = dir_in or "."

        display_user = user if user else "(blank -> $USER)"
        self.log(f"Connecting Pane {target_key} to {display_user}@{host}:{port}...")
        self._set_loading(True)
        self.dashboard.render(self.stdscr, self)
        try:
            client, sftp, effective_user = open_sftp_session(host, port, user, password)
            sess = FileSession(
                remote_path,
                is_ssh=True,
                ssh_client=client,
                sftp_client=sftp,
                host=host,
                port=port,
                user=effective_user,
            )
            self.panes[target_key].link_mgr.stop_monitor()
            if self.panes[target_key].session.ssh_client:
                self.panes[target_key].session.ssh_client.close()

            link_mgr = LinkManager(
                is_ssh=True,
                ssh_client=client,
                sftp_client=sftp,
                host=host,
                port=port,
                user=effective_user,
                cwd=sess.cwd(),
            )
            link_mgr.start_monitor()
            new_pane = PaneContext(target_key, sess, link_mgr, on_error=self.log)
            new_pane.last_ssh_target = {
                "host": host,
                "port": port,
                "cwd": sess.cwd(),
            }
            self.panes[target_key] = new_pane
            self.panes[target_key].refresh()
            self.log(f"Pane {target_key} connected: {sess.whoami()}:{sess.cwd()}")
        except Exception as e:
            if prev_target and not self.panes[target_key].last_ssh_target:
                self.panes[target_key].last_ssh_target = prev_target
            self.log(f"SSH connect failed: {e}")
        finally:
            self._set_loading(False)

    def _reconnect_active_pane(self):
        pane = self.active_pane
        if pane.session.is_ssh:
            host = pane.session.host
            port = pane.session.port
            remote_dir = pane.session.cwd()
        elif pane.last_ssh_target:
            host = pane.last_ssh_target["host"]
            port = pane.last_ssh_target["port"]
            remote_dir = pane.last_ssh_target.get("cwd", ".")
        else:
            self.log(f"Pane {pane.name} has no existing SSH connection to reconnect.")
            return

        self.log(f"Reconnecting Pane {pane.name} to {host}:{port} ({remote_dir})...")
        self._connect_active_pane_ssh(
            preset_host=host,
            preset_port=port,
            preset_user=None,
            preset_dir=remote_dir,
            ask_user_always=True,
        )

    def _disconnect_active_pane(self):
        target_key = self.active_key
        p = self.panes[target_key]
        if not p.session.is_ssh:
            self.log(f"Pane {target_key} is already in LOCAL mode.")
            return

        saved_target = {
            "host": p.session.host,
            "port": p.session.port,
            "cwd": p.session.cwd(),
        }
        p.link_mgr.stop_monitor()
        if p.session.ssh_client:
            p.session.ssh_client.close()

        local_dir = os.getcwd()
        sess = FileSession(local_dir, is_ssh=False)
        link_mgr = LinkManager(is_ssh=False, cwd=local_dir)
        link_mgr.start_monitor()
        new_pane = PaneContext(target_key, sess, link_mgr, on_error=self.log)
        new_pane.last_ssh_target = saved_target
        self.panes[target_key] = new_pane
        self._refresh_pane_with_spinner(self.panes[target_key])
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
                    "sort <s|sa|sfa|sd|sfd|stn|sdn|stdn|sto|sdo|stdo|name> | "
                    "copy/xcopy <src|*> [dst] | gcopy <src> [dst] | mv <src> [dst] | "
                    "rm <path> | mkdir <dir> | compare <a> [b] | algo <crc32|md5|sha256> | "
                    "ssh connect [user@]ip[:port] | reconnect | disconnect | "
                    "get link | show link | link speed | pane a|b | cancel | quit"
                )

            elif cmd in SORT_ALIASES and not args:
                self._apply_sort(cmd)

            elif cmd == "sort":
                self._apply_sort(args[0] if args else "sd")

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

            elif cmd == "connect" or (cmd == "ssh" and args and args[0].lower() == "connect"):
                spec_args = args[1:] if cmd == "ssh" else args
                if spec_args:
                    p_user, p_host, p_port = _parse_ssh_target_spec(spec_args[0])
                    p_dir = spec_args[1] if len(spec_args) > 1 else None
                    self._connect_active_pane_ssh(
                        preset_host=p_host,
                        preset_port=p_port,
                        preset_user=p_user,
                        preset_dir=p_dir,
                    )
                else:
                    self._connect_active_pane_ssh()

            elif cmd == "reconnect":
                self._reconnect_active_pane()

            elif cmd == "disconnect":
                self._disconnect_active_pane()

            elif cmd == "cancel":
                self.cancel_event.set()
                self.log("Cancel signal sent.")

            elif cmd == "cd":
                new_cwd = pane.session.cd(args[0] if args else "~")
                pane.link_mgr.update_cwd(new_cwd)
                pane.cursor = 0
                self._refresh_pane_with_spinner(pane)
                self.log(f"cwd -> {new_cwd}")

            elif cmd == "ls":
                self._set_loading(True)
                self.dashboard.render(self.stdscr, self)
                try:
                    items = pane.session.ls(args[0] if args else None)
                finally:
                    self._set_loading(False)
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
                if args and args[0] == "*":
                    src = pane.session.cwd()
                    dst = pane.session.resolve_path(args[1]) if len(args) > 1 else other.session.cwd()
                    self._run_transfer_async("gcopy", src, dst, pane, other)
                    return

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
                if self._has_active_job():
                    self.log("Wait for the current transfer/comparison to finish first.")
                    return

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
                is_ssh_cmp = (sftp_a is not None) or (sftp_b is not None)

                if is_ssh_cmp:
                    self.log("Wait, doing comparison over SSH...")
                else:
                    self.log(f"Comparing ({self.algo}) {path_a} <-> {path_b}...")

                self._set_loading(True)
                self.dashboard.render(self.stdscr, self)

                def _compare_job():
                    self.panes["A"].link_mgr.notify_xcopy_start()
                    self.panes["B"].link_mgr.notify_xcopy_start()
                    try:
                        _is_dup, report = compare_paths(
                            path_a, path_b, sftp_a=sftp_a, sftp_b=sftp_b, algo=self.algo
                        )
                        for ln in report.splitlines()[-15:]:
                            self.log(ln)
                    except Exception as e:
                        self.log(f"[FAILED] Compare error: {e}")
                    finally:
                        self.panes["A"].link_mgr.notify_xcopy_end()
                        self.panes["B"].link_mgr.notify_xcopy_end()
                        self._set_loading(False)

                if is_ssh_cmp:
                    self.compare_thread = threading.Thread(target=_compare_job, daemon=True)
                    self.compare_thread.start()
                else:
                    _compare_job()

            elif cmd in ("rm", "remove"):
                if not args:
                    if not pane.entries:
                        return
                    target = pane.session.resolve_path(pane.entries[pane.cursor].name)
                else:
                    target = pane.session.resolve_path(args[0])

                sftp = pane.session.sftp if pane.session.is_ssh else None
                trashed = remover(target, sftp=sftp)
                self._refresh_pane_with_spinner(pane)
                self.log(f"Moved to trash: {trashed}")

            elif cmd == "mkdir":
                if not args:
                    self.log("Usage: mkdir <directory_name>")
                    return
                target = pane.session.resolve_path(args[0])
                sftp = pane.session.sftp if pane.session.is_ssh else None
                created = make_dir(target, sftp=sftp)
                self._refresh_pane_with_spinner(pane)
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
            self.auto_refresher.poll(
                (self.panes["A"], self.panes["B"]),
                on_start=lambda: self._set_loading(True),
                on_end=lambda: self._set_loading(False),
                skip_ssh=self._has_active_job(),
            )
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
            elif ch in (ord("s"), ord("S")) and not self.cmd_buffer:
                self._apply_sort("sd")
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
