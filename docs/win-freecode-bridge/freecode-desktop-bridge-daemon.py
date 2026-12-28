#!/usr/bin/env python3
"""Windowless logon launcher for freecode_desktop_bridge.py (loopback only, default 127.0.0.1:18080).

Checks if the bridge port is already listening before starting; idempotent.
"""
import os
import socket
import subprocess
import sys
from pathlib import Path

PORT = int(os.environ.get("FREECODE_BRIDGE_PORT", "18080"))
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
BRIDGE_PY = os.path.join(SCRIPT_DIR, "freecode_desktop_bridge.py")
PYTHON_EXE = Path(os.environ.get("FREECODE_BRIDGE_PYTHON", sys.executable))
PYTHON_W = PYTHON_EXE.with_name("pythonw.exe")


def port_open(host="127.0.0.1", port=PORT):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex((host, port)) == 0


def main():
    if port_open():
        return 0
    env = os.environ.copy()
    env["FREECODE_BRIDGE_PORT"] = str(PORT)
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    exe = str(PYTHON_W if PYTHON_W.exists() else PYTHON_EXE)
    subprocess.Popen(
        [exe, BRIDGE_PY],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=flags,
        close_fds=True,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
