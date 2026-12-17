#!/usr/bin/env python3
"""
Dedicated SSH / SFTP Connection Module:
  - Performs a plain TCP reachability check before SSH handshake.
  - Authenticates via Paramiko and returns connected SSH/SFTP clients.
  - Supports blank-user-first fallback to $USER when username is omitted.
"""

import os
import socket
import getpass


def connect_ssh(host: str, port: int, user: str, password: str):
    """Establishes an authenticated Paramiko SSHClient with clear failure diagnostics."""
    try:
        import paramiko
    except ImportError:
        raise RuntimeError("paramiko is required for SSH mode. Install with: pip install paramiko")

    # Step 1: Plain TCP check to separate network/port problems from SSH auth errors
    try:
        socket.create_connection((host, port), timeout=10).close()
    except socket.timeout:
        raise ConnectionError(
            f"TCP timeout: {host}:{port} not reachable (wrong IP, firewall, or sshd not running)."
        )
    except ConnectionRefusedError:
        raise ConnectionError(
            f"Connection refused on {host}:{port}: nothing is listening on that port."
        )
    except OSError as e:
        raise ConnectionError(f"Network error reaching {host}:{port}: {e}")

    # Step 2: SSH handshake + password login
    client = paramiko.SSHClient()
    client.load_system_host_keys()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        client.connect(
            host,
            port=port,
            username=user,
            password=password,
            timeout=15,
            banner_timeout=30,
            auth_timeout=30,
            allow_agent=False,
            look_for_keys=False,
        )
    except paramiko.AuthenticationException:
        raise PermissionError("Authentication failed: wrong username/password, or key-only login.")
    except paramiko.BadAuthenticationType as e:
        raise PermissionError(f"Server rejected password auth. Allowed methods: {e.allowed_types}")
    except paramiko.SSHException as e:
        raise ConnectionError(f"SSH protocol error: {e}")

    return client


def open_sftp_session(host: str, port: int, user: str, password: str):
    """
    Opens `(ssh_client, sftp_client, effective_user)`.
    If `user` is blank, tries blank username first, then falls back to `$USER`.
    """
    if user:
        client = connect_ssh(host, port, user, password)
        return client, client.open_sftp(), user

    fallback_user = os.environ.get("USER") or getpass.getuser()
    try:
        client = connect_ssh(host, port, "", password)
        return client, client.open_sftp(), ""
    except PermissionError:
        client = connect_ssh(host, port, fallback_user, password)
        return client, client.open_sftp(), fallback_user
