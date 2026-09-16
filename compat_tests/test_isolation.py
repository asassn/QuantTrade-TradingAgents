"""Process isolation is explicit, reversible, and fail closed."""

import os
import socket
import subprocess
from pathlib import Path

import pytest

from quanttrade_compat.isolation import IsolationViolation, quanttrade_isolation


def test_network_paths_are_denied():
    sock = socket.socket()
    try:
        with quanttrade_isolation():
            with pytest.raises(IsolationViolation):
                socket.getaddrinfo("example.com", 443)
            with pytest.raises(IsolationViolation):
                socket.create_connection(("127.0.0.1", 9))
            with pytest.raises(IsolationViolation):
                sock.connect(("127.0.0.1", 9))
            with pytest.raises(IsolationViolation):
                sock.sendto(b"blocked", ("127.0.0.1", 9))
    finally:
        sock.close()


def test_filesystem_reads_are_allowed_but_mutations_are_denied(tmp_path):
    readable = tmp_path / "readable.txt"
    readable.write_text("frozen", encoding="utf-8")
    target = tmp_path / "blocked.txt"
    with quanttrade_isolation():
        assert readable.read_text(encoding="utf-8") == "frozen"
        with pytest.raises(IsolationViolation):
            target.write_text("blocked", encoding="utf-8")
        with pytest.raises(IsolationViolation):
            os.open(target, os.O_WRONLY | os.O_CREAT)
        with pytest.raises(IsolationViolation):
            Path(tmp_path / "directory").mkdir()
        with pytest.raises(IsolationViolation):
            readable.unlink()
    assert not target.exists()
    assert readable.exists()


def test_subprocess_escape_paths_are_denied():
    with quanttrade_isolation():
        with pytest.raises(IsolationViolation):
            subprocess.run(["true"], check=False)
        with pytest.raises(IsolationViolation):
            os.system("true")


def test_isolation_is_reversible(tmp_path):
    target = tmp_path / "after.txt"
    with quanttrade_isolation(), pytest.raises(IsolationViolation):
        target.write_text("blocked", encoding="utf-8")
    target.write_text("allowed after exit", encoding="utf-8")
    assert target.read_text(encoding="utf-8") == "allowed after exit"


def test_violation_is_always_review_and_policy_violation(tmp_path):
    target = tmp_path / "forbidden"
    with quanttrade_isolation(), pytest.raises(IsolationViolation) as caught:
        target.write_text("no", encoding="utf-8")
    assert caught.value.status == "POLICY_VIOLATION"
    assert caught.value.rating == "REVIEW"
