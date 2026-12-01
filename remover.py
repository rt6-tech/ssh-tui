#!/usr/bin/env python3
"""
Safe Remover Module:
  - Moves files or directories into `<parent>/..trash/<name>`.
  - Cleans up empty directories left after verified moves.
"""

import os
import stat
import time
import shutil
from utils import make_dir

TRASH_DIR_NAME = "..trash"


def _unique_trash_target(trash_dir: str, name: str, sftp=None) -> str:
    if sftp is None:
        candidate = os.path.join(trash_dir, name)
        if not os.path.exists(candidate) and not os.path.islink(candidate):
            return candidate
        stem, ext = os.path.splitext(name)
        return os.path.join(trash_dir, f"{stem}_{int(time.time())}{ext}")

    candidate = f"{trash_dir.rstrip('/')}/{name}"
    try:
        sftp.lstat(candidate)
        stem, ext = os.path.splitext(name)
        return f"{trash_dir.rstrip('/')}/{stem}_{int(time.time())}{ext}"
    except IOError:
        return candidate


def remover(target_path: str, sftp=None) -> str:
    """Safely moves `a/file.mp4` -> `a/..trash/file.mp4` locally or over SFTP."""
    if sftp is None:
        full_src = os.path.abspath(os.path.expanduser(target_path))
        if not os.path.exists(full_src) and not os.path.islink(full_src):
            raise FileNotFoundError(f"Path not found: {full_src}")

        parent_dir = os.path.dirname(full_src)
        base_name = os.path.basename(full_src)
        if base_name == TRASH_DIR_NAME:
            raise ValueError(f"Refusing to trash '{TRASH_DIR_NAME}' itself.")

        trash_dir = os.path.join(parent_dir, TRASH_DIR_NAME)
        make_dir(trash_dir, sftp=None)
        trash_dst = _unique_trash_target(trash_dir, base_name, sftp=None)
        shutil.move(full_src, trash_dst)
        return trash_dst

    clean_src = target_path.rstrip("/") or "/"
    if clean_src == "/":
        raise ValueError("Refusing to remove root '/'.")
    sftp.lstat(clean_src)

    parent_dir = clean_src.rsplit("/", 1)[0] if "/" in clean_src else "."
    parent_dir = "/" if parent_dir == "" else parent_dir
    base_name = clean_src.rsplit("/", 1)[-1]
    if base_name == TRASH_DIR_NAME:
        raise ValueError(f"Refusing to trash '{TRASH_DIR_NAME}' itself.")

    trash_dir = f"{parent_dir.rstrip('/')}/{TRASH_DIR_NAME}" if parent_dir != "/" else f"/{TRASH_DIR_NAME}"
    make_dir(trash_dir, sftp=sftp)
    trash_dst = _unique_trash_target(trash_dir, base_name, sftp=sftp)
    sftp.rename(clean_src, trash_dst)
    return trash_dst


def cleanup_empty_dirs(src_root: str, sftp=None):
    """Removes empty subdirectories left behind after verified moves."""
    if sftp is None:
        src_root = os.path.abspath(os.path.expanduser(src_root))
        if not os.path.isdir(src_root):
            return
        for dirpath, _dirs, _files in os.walk(src_root, topdown=False):
            if TRASH_DIR_NAME in dirpath.split(os.sep):
                continue
            if not os.listdir(dirpath):
                try:
                    os.rmdir(dirpath)
                except OSError:
                    pass
        return

    clean_root = src_root.rstrip("/") or "/"
    try:
        if not stat.S_ISDIR(sftp.stat(clean_root).st_mode):
            return
    except IOError:
        return

    all_dirs = []
    stack = [clean_root]
    while stack:
        curr = stack.pop()
        if TRASH_DIR_NAME in curr.split("/"):
            continue
        all_dirs.append(curr)
        try:
            for ent in sftp.listdir_attr(curr):
                if stat.S_ISDIR(ent.st_mode) and ent.filename != TRASH_DIR_NAME:
                    stack.append(f"{curr.rstrip('/')}/{ent.filename}")
        except IOError:
            pass

    for d in reversed(all_dirs):
        try:
            if not sftp.listdir(d):
                sftp.rmdir(d)
        except IOError:
            pass
