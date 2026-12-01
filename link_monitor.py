#!/usr/bin/env python3
"""
Connection Link Health & Bandwidth Monitor:
  - `get_link` / `show_link`: 2-minute SSH health check (ACTIVE / CLOSED / UNKNOWN),
    auto-marked ACTIVE (True) whenever `xcopy` is running.
  - `measure_link_speed`: On-demand 2 MiB bandwidth test for SFTP or local disk.
"""

import os
import time
import socket
import threading
from dataclasses import dataclass
from typing import Callable, Optional

CHECK_INTERVAL_SEC = 120  # 2 minutes


@dataclass
class LinkState:
    mode: str
    status: str
    active: bool
    target: str
    last_checked: float = 0.0
    detail: str = ""

    def age_str(self) -> str:
        if self.last_checked <= 0:
            return "never"
        secs = int(time.time() - self.last_checked)
        return f"{secs}s ago" if secs < 60 else f"{secs // 60}m {secs % 60}s ago"


class LinkManager:
    def __init__(
        self,
        is_ssh: bool = False,
        ssh_client=None,
        sftp_client=None,
        host: str = "",
        port: int = 22,
        user: str = "",
        cwd: str = ".",
        interval: int = CHECK_INTERVAL_SEC,
        on_status_change: Optional[Callable[[LinkState], None]] = None,
    ):
        self.is_ssh = is_ssh
        self.ssh_client = ssh_client
        self.sftp_client = sftp_client
        self.host = host
        self.port = port
        self.user = user
        self.cwd = cwd if is_ssh else os.path.abspath(os.path.expanduser(cwd))
        self.interval = interval
        self.on_status_change = on_status_change

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._xcopy_active = threading.Event()
        self._monitor_thread: Optional[threading.Thread] = None

        self._state = LinkState(
            mode="ssh" if is_ssh else "local",
            status="UNKNOWN" if is_ssh else "ACTIVE",
            active=not is_ssh,
            target=self._format_target(),
            last_checked=0.0,
        )

    def _format_target(self) -> str:
        if self.is_ssh:
            return f"{self.user}@{self.host}:{self.port}:{self.cwd}"
        return self.cwd

    def update_cwd(self, new_cwd: str):
        with self._lock:
            self.cwd = new_cwd if self.is_ssh else os.path.abspath(os.path.expanduser(new_cwd))
            self._state.target = self._format_target()

    def notify_xcopy_start(self):
        self._xcopy_active.set()
        self._mark_active_from_xcopy()

    def notify_xcopy_heartbeat(self):
        self._xcopy_active.set()

    def notify_xcopy_end(self):
        self._xcopy_active.clear()

    def _mark_active_from_xcopy(self) -> LinkState:
        now = time.time()
        new_state = LinkState(
            mode="ssh" if self.is_ssh else "local",
            status="ACTIVE",
            active=True,
            target=self._format_target(),
            last_checked=now,
            detail="xcopy active (auto-verified).",
        )
        with self._lock:
            prev_status = self._state.status
            self._state = new_state
        if self.on_status_change and prev_status != new_state.status:
            self.on_status_change(new_state)
        return new_state

    def _probe_ssh(self) -> LinkState:
        if self._xcopy_active.is_set():
            return self._mark_active_from_xcopy()

        now = time.time()
        target = self._format_target()

        if self.ssh_client is None:
            return LinkState("ssh", "CLOSED", False, target, now, "No SSH client.")

        transport = self.ssh_client.get_transport()
        if transport is None or not transport.is_active():
            return LinkState("ssh", "CLOSED", False, target, now, "SSH transport closed.")

        try:
            transport.send_ignore()
            return LinkState("ssh", "ACTIVE", True, target, now, "SSH transport alive.")
        except (EOFError, ConnectionResetError, BrokenPipeError) as e:
            return LinkState("ssh", "CLOSED", False, target, now, f"Connection closed: {e}")
        except (socket.timeout, TimeoutError) as e:
            return LinkState("ssh", "UNKNOWN", False, target, now, f"Probe timed out: {e}")
        except Exception as e:
            return LinkState("ssh", "UNKNOWN", False, target, now, f"Indeterminate: {e}")

    def _probe_local(self) -> LinkState:
        if self._xcopy_active.is_set():
            return self._mark_active_from_xcopy()

        now = time.time()
        full_path = os.path.abspath(os.path.expanduser(self.cwd))
        exists = os.path.isdir(full_path)
        return LinkState(
            mode="local",
            status="ACTIVE" if exists else "CLOSED",
            active=exists,
            target=full_path,
            last_checked=now,
            detail="Local path accessible." if exists else "Local directory missing.",
        )

    def check_now(self) -> LinkState:
        if self._xcopy_active.is_set():
            return self._mark_active_from_xcopy()

        new_state = self._probe_ssh() if self.is_ssh else self._probe_local()
        with self._lock:
            prev_status = self._state.status
            self._state = new_state

        if self.on_status_change and prev_status != new_state.status:
            self.on_status_change(new_state)
        return new_state

    def start_monitor(self):
        if not self.is_ssh:
            self.check_now()
            return
        if self._monitor_thread and self._monitor_thread.is_alive():
            return

        self._stop_event.clear()
        self.check_now()

        def _loop():
            while not self._stop_event.wait(self.interval):
                self.check_now()

        self._monitor_thread = threading.Thread(
            target=_loop, name="ssh-link-monitor", daemon=True
        )
        self._monitor_thread.start()

    def stop_monitor(self):
        self._stop_event.set()

    def get_link(self) -> str:
        """SSH: ensures 2-min monitor & returns live state. Local: path + ACTIVE (True)."""
        if self.is_ssh:
            if not (self._monitor_thread and self._monitor_thread.is_alive()):
                self.start_monitor()
            state = self.check_now()
            return (
                f"LINK [{state.status}] (active={state.active}) | "
                f"{state.target} | checked {state.age_str()} | {state.detail}"
            )

        state = self._probe_local()
        with self._lock:
            self._state = state
        return f"{state.target} | {state.status} ({state.active})"

    def show_link(self) -> str:
        """SSH: returns cached link status. Local: returns ONLY current path."""
        if not self.is_ssh:
            with self._lock:
                return self.cwd

        if self._xcopy_active.is_set():
            state = self._mark_active_from_xcopy()
        else:
            with self._lock:
                state = self._state
            if state.last_checked == 0.0:
                state = self.check_now()

        return f"LINK STATUS: {state.status} | {state.target} (checked {state.age_str()})"

    def measure_link_speed(self, probe_dir: str, last_xcopy_mbps: float = 0.0) -> tuple[float, str]:
        """Runs a 2 MiB upload/download or disk I/O benchmark and returns `(peak_mbps, summary)`."""
        payload = os.urandom(2 * 1024 * 1024)
        probe_name = ".speed_probe.tmp"

        if self.is_ssh and self.sftp_client is not None:
            remote_probe = f"{probe_dir.rstrip('/')}/{probe_name}"
            try:
                t0 = time.perf_counter()
                with self.sftp_client.open(remote_probe, "wb") as f:
                    f.set_pipelined(True)
                    f.write(payload)
                up_mbps = 2.0 / max(time.perf_counter() - t0, 1e-6)

                t1 = time.perf_counter()
                with self.sftp_client.open(remote_probe, "rb") as f:
                    f.prefetch()
                    _ = f.read()
                down_mbps = 2.0 / max(time.perf_counter() - t1, 1e-6)

                peak = max(up_mbps, down_mbps)
                return peak, (
                    f"SSH Speed -> Up: {up_mbps:.2f} MB/s | Down: {down_mbps:.2f} MB/s "
                    f"(Last xcopy: {last_xcopy_mbps:.2f} MB/s)"
                )
            finally:
                try:
                    self.sftp_client.remove(remote_probe)
                except IOError:
                    pass

        local_probe = os.path.join(probe_dir, probe_name)
        try:
            t0 = time.perf_counter()
            with open(local_probe, "wb") as f:
                f.write(payload)
                f.flush()
            mbps = 2.0 / max(time.perf_counter() - t0, 1e-6)
            return mbps, f"Local I/O Speed: {mbps:.2f} MB/s (Last xcopy: {last_xcopy_mbps:.2f} MB/s)"
        finally:
            if os.path.exists(local_probe):
                os.remove(local_probe)
