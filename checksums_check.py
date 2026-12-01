#!/usr/bin/env python3
"""
Dedicated Checksum & Digest Verification Module.
Supports: crc32, md5, sha1, sha256, blake2b (and any hashlib algorithm).
"""

import hashlib
import zlib
from typing import Union
from utils import CHUNK

SUPPORTED_ALGOS = ("crc32", "md5", "sha1", "sha256", "blake2b")


def compute_stream_checksum(fobj, algo: str = "crc32") -> Union[int, str]:
    """
    Computes a checksum over an open binary stream in 1 MiB chunks.
      - 'crc32' returns an unsigned 32-bit int.
      - 'md5', 'sha1', 'sha256', 'blake2b' return a lowercase hex string.
    """
    algo_clean = algo.lower().strip()

    if algo_clean == "crc32":
        crc = 0
        while True:
            data = fobj.read(CHUNK)
            if not data:
                break
            crc = zlib.crc32(data, crc)
        return crc & 0xFFFFFFFF

    try:
        hasher = hashlib.new(algo_clean)
    except ValueError:
        raise ValueError(
            f"Unsupported checksum algorithm '{algo}'. Supported: {', '.join(SUPPORTED_ALGOS)}"
        )

    while True:
        data = fobj.read(CHUNK)
        if not data:
            break
        hasher.update(data)
    return hasher.hexdigest()


def compute_file_checksum(path: str, algo: str = "crc32", sftp=None) -> Union[int, str]:
    """Opens a local or SFTP file and computes its checksum using `algo`."""
    opener = sftp.open if sftp is not None else open
    with opener(path, "rb") as f:
        if sftp is not None:
            f.prefetch()
        return compute_stream_checksum(f, algo=algo)


def format_checksum(digest: Union[int, str]) -> str:
    """Formats an integer CRC32 or hex string digest uniformly for display."""
    if isinstance(digest, int):
        return f"{digest:08X}"
    return str(digest).lower()


def verify_checksums(src_digest: Union[int, str], dst_digest: Union[int, str]) -> bool:
    """Compares two checksums (handles int CRC32 or case-insensitive hex strings)."""
    if isinstance(src_digest, int) and isinstance(dst_digest, int):
        return src_digest == dst_digest
    return format_checksum(src_digest).lower() == format_checksum(dst_digest).lower()
