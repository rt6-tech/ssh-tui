# Dual-Pane Adaptive File Copier & TUI Manager (`xcopy`)

A modular, dual-pane terminal file manager and verified transfer engine built in Python. Designed to work seamlessly across **Local** filesystems and **SSH/SFTP** connections, it dynamically adapts its execution strategy—using a multi-worker concurrent pipeline locally and a graceful single-channel sequential mode over SSH/Paramiko.

---

## Core Architecture & Design Philosophy

The project follows a strict **single-responsibility principle** across **12 independent Python modules**. Every file handles one core job (or two tightly coupled aspects of that same job), making the codebase easy to test, maintain, or embed into standalone automation scripts outside the TUI.

### Adaptive Execution Modes
1. **Normal (Local) Mode:**
   * Leverages multi-threading (`queue.Queue` and `ThreadPoolExecutor`) so disk reads, CPU checksum hashing, disk writes, and verification overlap simultaneously across multiple files.
2. **Graceful SSH / Paramiko Mode:**
   * Automatically activates whenever either source or destination uses an SFTP session (`src_sftp` or `dst_sftp`).
   * Reuses the existing SFTP channel sequentially (`Hash Source` $\rightarrow$ `Copy Stream` $\rightarrow$ `Verify Destination` per file) with `prefetch()` and pipelined writes enabled—preventing SSH channel saturation, TCP window starvation, and server `MaxSessions` errors.

---

## Key Features & Internal Pipelines

### 1. Universal `xcopy` Engine (`xcopy.py`)
* **Upfront Discovery (`build_file_list`):** Walks the source tree (local or SFTP) before starting transfers to construct an ordered list of `CopyJob` dataclasses (`rel_path`, `src_path`, `dst_path`, `size`, `algo`). Symlinks are skipped safely.
* **3-Stage Local Pipeline:**
  * **Worker 1 (`xcopy-hasher`):** Computes source file checksums one by one and queues jobs for copying.
  * **Worker 2 (`xcopy-copier`):** Streams file chunks (`1 MiB`), calculates live throughput (`MB/s`), hands finished files immediately to Worker 3, and moves on to the next job.
  * **Worker 3 (`xcopy-verifier`):** Reads back the copied destination file, computes its checksum, matches it against the source digest, and marks `job.verified = True`.

### 2. Group Copy Scheduler (`gcopy.py`)
* Prevents small files from getting stuck behind massive video/archive transfers.
* Sorts discovered `CopyJob` items by byte size and splits them at the median into `large_q` (largest first) and `small_q` (smallest first).
* Launches **4 concurrent active slots** paired as **2 Large + 2 Small**. The instant any slot finishes in `xcopy`, `gcopy` pulls the next waiting file from the corresponding size queue so the 2L+2S balance is maintained throughout the batch.

### 3. Safe Delete (`remover.py`) & Verified Move (`mover.py`)
* **`remover` (`..trash`):** Never permanently deletes files. Moving `a/file.mp4` relocates it to `a/..trash/file.mp4`. If a file with the same name already exists in `..trash`, a Unix timestamp suffix (`file_1732343580.mp4`) is appended to prevent overwrites.
* **`mover`:** Builds the job list upfront, delegates the transfer to `xcopy`, and hands source files to `remover` **only** when `job.verified is True`. If a transfer fails or fails checksum verification, the source file remains untouched. Empty source subdirectories are cleaned up bottom-up once all contents verify.

### 4. Multi-Algorithm Checksum Verification (`checksums_check.py`)
* Supports **`crc32`** (default, fast unsigned 32-bit integer), **`md5`**, **`sha1`**, **`sha256`**, and **`blake2b`**.
* Used uniformly by `xcopy`, `gcopy`, `mover`, and `compare`.

### 5. Smart Link Monitor (`link_monitor.py`)
* **SSH Mode:**
  * `get_link` starts a daemon thread that probes the SSH transport every **2 minutes (120s)** via thread-safe `transport.send_ignore()` calls, classifying the connection as **`ACTIVE`**, **`CLOSED`**, or **`UNKNOWN`**.
  * **Auto-Active Hook:** Whenever `xcopy` is actively transferring data, `LinkManager` automatically marks the link **`ACTIVE` (`True`)** on every chunk heartbeat without sending competing packets over the SFTP channel.
  * `show_link` returns the cached status and last-checked age immediately without blocking.
* **Local Mode:**
  * `get_link` verifies directory accessibility and returns `<path> | ACTIVE (True)`.
  * `show_link` returns **only** the current path string.

### 6. Anchored `pwd` vs. Dynamic `cwd` (`session.py`)
* **`pwd` (Parent / Root Working Directory):** Fixed to the directory where the pane started or connected. Typing `cd ~` snaps back to `pwd`.
* **`cwd` (Current Working Directory):** Starts equal to `pwd` and updates dynamically as you navigate with `cd`.

---

## Project File Breakdown (12 Modules)

| File | Responsibility |
| :--- | :--- |
| **`tui.py`** | **Main Runner:** Curses event loop, Pane A / Pane B switching, blocking character-by-character SSH prompts, and command routing. |
| **`dashboard.py`** | **Telemetry & Renderer:** Aggregates live stage counters (`H`, `C`, `V`, `M`, `ERR`), rolling `MB/s`, ETA, and renders the split-screen TUI. |
| **`xcopy.py`** | **Universal Transfer Engine:** Discovers files upfront and runs the 3-worker local pipeline or graceful SSH single-job lifecycle. |
| **`gcopy.py`** | **Group Copy Scheduler:** Pairs 2 Large + 2 Small files into `xcopy` slots and replenishes finished slots immediately. |
| **`mover.py`** | **Verified Move Orchestrator:** Runs `xcopy` first, then passes verified source files to `remover` and cleans up empty directories. |
| **`remover.py`** | **Safe Trash Remover:** Moves files/directories into `<parent>/..trash/` with timestamp collision safety. |
| **`compare.py`** | **Diff & Duplicate Scanner:** Compares local or remote files and directories using checksums and file sizes. |
| **`checksums_check.py`** | **Checksum Engine:** Computes and verifies `crc32`, `md5`, `sha1`, `sha256`, and `blake2b` digests over streams and files. |
| **`ssh_connect.py`** | **SSH / SFTP Connector:** Performs a pre-handshake TCP reachability check before establishing Paramiko SSH/SFTP sessions. |
| **`link_monitor.py`** | **Link Watcher & Speed Test:** Manages `get_link` (2-minute watcher), `show_link`, `xcopy` auto-`ACTIVE` hooks, and `measure_link_speed`. |
| **`session.py`** | **Session & Path State:** Implements `pwd` (parent root), `cwd` (current directory), `cd`, `ls`, and `whoami`. |
| **`utils.py`** | **Shared Primitives:** Holds `CHUNK` (`1 MiB`), recursive `make_dir`, and byte/speed/ETA formatters. |

---

## Installation & Setup

### Quick Project Initialization
```bash
mkdir -p xcopy_project && cd xcopy_project
touch checksums_check.py ssh_connect.py compare.py xcopy.py gcopy.py remover.py mover.py link_monitor.py session.py utils.py dashboard.py tui.py
```

### Linux / macOS
```bash
pip install paramiko
```

### Windows
```bash
pip install paramiko windows-curses
```

### Android (Termux)
Install Termux's pre-compiled `python-cryptography` package first so `paramiko` installs cleanly without compiling native Rust/C extensions:
```bash
pkg update && pkg install python python-cryptography
pip install paramiko
termux-setup-storage
```

---

## Running the TUI

Launch the main application from inside the project directory:
```bash
python3 tui.py
```

> **Terminal Size Requirement:** The TUI requires a minimum viewport of **64 columns × 16 rows**. On mobile devices (Termux), pinch-to-zoom out slightly or rotate to landscape mode if prompted.

---

## TUI Controls & Command Reference

### Keyboard Shortcuts
* **`Tab`** — Switch active focus between **Pane A** and **Pane B**.
* **`Up` / `Down`** — Move selection cursor in the active pane.
* **`Enter`** — Execute typed command, or open highlighted directory if the command bar is empty.
* **`Backspace`** — Delete typed character, or move up one directory (`cd ..`) if the command bar is empty.
* **`Esc`** — Cancel an active SSH connection input prompt.

### Command Bar Reference

#### Navigation & Identity
* `cd <dir>` — Change `cwd` in the active pane (`cd ~` returns to anchored `pwd`).
* `ls [dir]` — List directory contents without changing `cwd`.
* `pwd` — Display the anchored parent/root working directory.
* `cwd` — Display the current working directory.
* `whoami` — Display active username (`user` locally, `user@host` over SSH).

#### File Transfers & Safe Operations
* `copy <src> [dst]` *(aliases: `cp`, `xcopy`, `scopy`)* — Copy file/folder using `xcopy` (defaults to highlighted item $\rightarrow$ opposite pane `cwd`).
* `gcopy <src> [dst]` — Group copy pairing 2 Large + 2 Small files into `xcopy`.
* `mv <src> [dst]` *(alias: `move`)* — Copy & verify via `xcopy`, then move verified source files to `<parent>/..trash/`.
* `rm <path>` *(alias: `remove`)* — Safely move target into `<parent>/..trash/`.
* `mkdir <dir>` — Create directory (and intermediate parents) locally or over SFTP.
* `cancel` — Abort the currently running transfer cleanly.

#### Comparison & Checksums
* `compare <a> [b]` *(aliases: `diff`, `cmp`)* — Compare two files or directories (defaults to active pane `cwd` vs. opposite pane `cwd`).
* `algo <crc32|md5|sha1|sha256|blake2b>` — Switch the active checksum algorithm (default: `crc32`).

#### Connection & Link Telemetry
* `connect` — Connect the currently active pane (`A` or `B`) to an SSH/SFTP server.
* `disconnect` — Close the active pane's SSH session and return to local mode.
* `get link` — Start/query the 2-minute SSH health monitor (`ACTIVE` / `CLOSED` / `UNKNOWN`) or check local path state.
* `show link` — Show cached SSH link status (auto-reports `ACTIVE` while `xcopy` is running) or current local path.
* `link speed` — Display last `xcopy` speed and run a 2 MiB bandwidth benchmark on the active pane.
* `pane <a|b>` — Switch active pane via command.
* `quit` *(aliases: `exit`, `q`)* — Cleanly stop background monitors, close SSH sessions, and exit.

---

## Programmatic Usage (Without TUI)

All core modules can be imported directly in standalone Python scripts:

```python
from ssh_connect import open_sftp_session
from xcopy import xcopy
from gcopy import gcopy
from mover import mover
from compare import compare_paths

# 1. Local multi-worker xcopy with SHA-256 verification
jobs = xcopy("./source_dir", "./backup_dir", algo="sha256")
print("All verified:", all(j.verified for j in jobs))

# 2. Group copy (2 Large + 2 Small paired slots) over SSH (auto-graceful mode)
client, sftp = open_sftp_session("192.168.1.50", 22, "ubuntu", "secret")
try:
    ssh_jobs = gcopy("./media", "/remote/media", dst_sftp=sftp, algo="crc32")
    is_same, report = compare_paths("./media", "/remote/media", sftp_b=sftp)
    print(report)
finally:
    sftp.close()
    client.close()
```

---

## Troubleshooting

* **SSH Connection Refused / Timeout:** `ssh_connect.py` runs a raw TCP socket check before initiating the SSH handshake, clearly distinguishing firewall/port issues from authentication failures.
* **Transfer Interrupted Mid-Batch:** If `cancel` is triggered or a network drop occurs during `mover`, only files that already completed checksum verification (`verified == True`) are moved to `..trash`; unverified files remain intact in the source directory.
* **Permission Denied on Android/Termux:** Run `termux-setup-storage` and navigate into `~/storage/shared` rather than `/sdcard` directly if scoped storage restrictions apply.