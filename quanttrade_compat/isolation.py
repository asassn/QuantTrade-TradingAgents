"""Defense-in-depth process guards for one-shot QuantTrade sidecar execution."""

import builtins
import io
import os
import socket
import subprocess
from contextlib import ExitStack, contextmanager
from unittest.mock import patch

from .errors import ContractError


class IsolationViolation(ContractError):
    def __init__(self, message="QuantTrade isolation boundary violation"):
        super().__init__(message, "POLICY_VIOLATION")


def _deny_network(*_args, **_kwargs):
    raise IsolationViolation("Outbound network access is disabled")


def _deny_process(*_args, **_kwargs):
    raise IsolationViolation("Subprocess execution is disabled")


def _deny_filesystem_mutation(*_args, **_kwargs):
    raise IsolationViolation("Filesystem mutation is disabled")


def _read_only_open(original):
    def guarded(file, mode="r", *args, **kwargs):
        if any(flag in mode for flag in "wax+"):
            _deny_filesystem_mutation()
        return original(file, mode, *args, **kwargs)

    return guarded


def _read_only_os_open(original):
    write_flags = 0
    for name in ("O_WRONLY", "O_RDWR", "O_APPEND", "O_CREAT", "O_TRUNC", "O_EXCL"):
        write_flags |= getattr(os, name, 0)

    def guarded(path, flags, *args, **kwargs):
        if flags & write_flags:
            _deny_filesystem_mutation()
        return original(path, flags, *args, **kwargs)

    return guarded


@contextmanager
def quanttrade_isolation():
    """Block process-level escape paths after all required modules are imported.

    The future one-shot runner owns this process-global, single-threaded boundary.
    It is defense in depth and does not replace deployment-level sandboxing.
    """

    with ExitStack() as stack:
        stack.enter_context(patch.object(builtins, "open", _read_only_open(builtins.open)))
        stack.enter_context(patch.object(io, "open", _read_only_open(io.open)))
        stack.enter_context(patch.object(os, "open", _read_only_os_open(os.open)))

        for name in (
            "remove",
            "unlink",
            "rename",
            "replace",
            "mkdir",
            "makedirs",
            "rmdir",
            "removedirs",
            "link",
            "symlink",
            "truncate",
        ):
            if hasattr(os, name):
                stack.enter_context(patch.object(os, name, _deny_filesystem_mutation))

        stack.enter_context(patch.object(socket, "create_connection", _deny_network))
        stack.enter_context(patch.object(socket, "getaddrinfo", _deny_network))
        for name in ("connect", "connect_ex", "sendto", "sendmsg"):
            if hasattr(socket.socket, name):
                stack.enter_context(patch.object(socket.socket, name, _deny_network))

        for name in ("Popen", "run", "call", "check_call", "check_output"):
            stack.enter_context(patch.object(subprocess, name, _deny_process))
        stack.enter_context(patch.object(os, "system", _deny_process))
        for name in dir(os):
            if name.startswith("spawn"):
                stack.enter_context(patch.object(os, name, _deny_process))

        yield
