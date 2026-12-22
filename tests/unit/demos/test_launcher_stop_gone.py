"""``launcher.stop`` on a process group that is already exiting (4C audit follow-up): ``os.killpg``
answers ESRCH (``ProcessLookupError``) or — on macOS, once the group leader is a zombie — EPERM
(``PermissionError``). Both mean "already gone"; ``stop`` must not raise (the flake behind
``test_crashed_demo_shows_error_then_restarts``)."""

from __future__ import annotations

import signal
import subprocess
import sys
from pathlib import Path

import pytest

from code0.demos import launcher


class FakePopen:
    pid = 424242

    def __init__(self):
        self.waits = 0

    def wait(self, timeout=None):
        self.waits += 1
        return 0


@pytest.mark.parametrize("error", [PermissionError(1, "Operation not permitted"),
                                   ProcessLookupError(3, "No such process")])
def test_stop_treats_eperm_and_esrch_as_already_gone(monkeypatch, tmp_path, error):
    calls = []

    def killpg(pgid, sig):
        calls.append((pgid, sig))
        raise error

    monkeypatch.setattr(launcher.os, "killpg", killpg)
    popen = FakePopen()
    proc = launcher.DemoProcess(build_id="b_abcdefghij", port=1, popen=popen, dir=Path(tmp_path))
    launcher.stop(proc, grace_s=0.01)          # no exception
    assert calls == [(424242, signal.SIGTERM), (424242, signal.SIGKILL)]
    assert popen.waits == 2


def test_stop_still_raises_unexpected_os_errors(monkeypatch, tmp_path):
    def killpg(pgid, sig):
        raise OSError(22, "Invalid argument")

    monkeypatch.setattr(launcher.os, "killpg", killpg)
    proc = launcher.DemoProcess(build_id="b_abcdefghij", port=1, popen=FakePopen(), dir=Path(tmp_path))
    with pytest.raises(OSError):
        launcher.stop(proc, grace_s=0.01)


def test_stop_twice_on_a_real_exited_group(tmp_path):
    popen = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
    popen.wait(timeout=10)
    proc = launcher.DemoProcess(build_id="b_abcdefghij", port=1, popen=popen, dir=Path(tmp_path))
    launcher.stop(proc, grace_s=0.1)
    launcher.stop(proc, grace_s=0.1)
