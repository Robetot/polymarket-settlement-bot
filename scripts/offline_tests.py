#!/usr/bin/env python3
"""Run the whole test suite with networking switched off (AUD offline-isolation evidence).

Every way Python opens a connection or looks up a host raises NetworkBlocked, so any test that
tried to reach a live API would fail. Pass --expect-blocked to also prove the block works by
attempting a real HTTPS request first. Exit code is 0 only if every test passes offline.
"""
from __future__ import annotations

import os
import socket
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


class NetworkBlocked(OSError):
    pass


attempts: list[str] = []


def _blocked(name):
    def f(*a, **k):
        attempts.append(f"{name}{a[1:2] if name.startswith('socket.') else a[:1]}")
        raise NetworkBlocked(f"network blocked during offline tests: {name}")
    return f


def block_network() -> None:
    socket.socket.connect = _blocked("socket.connect")
    socket.socket.connect_ex = _blocked("socket.connect_ex")
    socket.socket.sendto = _blocked("socket.sendto")
    socket.create_connection = _blocked("create_connection")
    socket.getaddrinfo = _blocked("getaddrinfo")
    socket.gethostbyname = _blocked("gethostbyname")


def main() -> int:
    block_network()
    from settlebot import http
    try:
        http.get_json("https://gamma-api.polymarket.com/markets?limit=1", retries=0)
        print("FAIL: a live request got through the block")
        return 1
    except Exception as e:  # noqa: BLE001
        print(f"block check: live request refused ({type(e).__name__})")
    attempts.clear()

    suite = unittest.defaultTestLoader.discover(os.path.join(ROOT, "tests"), top_level_dir=ROOT)
    res = unittest.TextTestRunner(verbosity=2, stream=sys.stdout).run(suite)
    print(f"\nnetwork attempts made by the tests: {len(attempts)}")
    for a in attempts:
        print("  ", a)
    ok = res.wasSuccessful() and not attempts
    print("OFFLINE RESULT:", "PASS" if ok else "FAIL",
          f"({res.testsRun} tests, {len(res.failures)} failures, {len(res.errors)} errors)")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
