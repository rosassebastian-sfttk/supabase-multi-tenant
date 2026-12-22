from __future__ import annotations

import errno
import importlib.util
import os
import sys
import types
from pathlib import Path
from unittest.mock import patch

import pytest

PROJECT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_DIR / "scripts"))

import common


def load_windows_lock(fake_msvcrt: types.ModuleType):
    path = PROJECT_DIR / "scripts" / "file_lock.py"
    spec = importlib.util.spec_from_file_location("windows_file_lock_test", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    with patch("platform.system", return_value="Windows"), patch.dict(
        sys.modules, {"msvcrt": fake_msvcrt}
    ):
        spec.loader.exec_module(module)
    return module


def test_windows_lock_retries_only_when_another_process_holds_it(tmp_path: Path) -> None:
    fake = types.ModuleType("msvcrt")
    fake.LK_NBLCK = 1
    fake.LK_UNLCK = 2
    fake.calls = []
    fake.busy_attempts = 2

    def locking(descriptor: int, operation: int, count: int) -> None:
        fake.calls.append((descriptor, operation, count))
        if operation == fake.LK_NBLCK and fake.busy_attempts:
            fake.busy_attempts -= 1
            raise OSError(errno.EACCES, "locked by another process")

    fake.locking = locking
    lock = load_windows_lock(fake)
    descriptor = os.open(tmp_path / "catalog.lock", os.O_CREAT | os.O_RDWR)
    try:
        with patch("time.sleep") as sleep:
            lock.flock(descriptor, lock.LOCK_EX)
        assert len([call for call in fake.calls if call[1] == fake.LK_NBLCK]) == 3
        assert sleep.call_count == 2
        lock.flock(descriptor, lock.LOCK_UN)
        assert fake.calls[-1] == (descriptor, fake.LK_UNLCK, 1)
        assert Path(tmp_path / "catalog.lock").stat().st_size == 1
    finally:
        os.close(descriptor)


def test_windows_lock_propagates_permanent_errors() -> None:
    fake = types.ModuleType("msvcrt")
    fake.LK_NBLCK = 1
    fake.LK_UNLCK = 2
    fake.locking = lambda *_args: (_ for _ in ()).throw(OSError(errno.EBADF, "bad descriptor"))
    lock = load_windows_lock(fake)
    descriptor = os.open(Path(__file__), os.O_RDONLY)
    try:
        with pytest.raises(OSError) as captured:
            lock.flock(descriptor, lock.LOCK_EX)
        assert captured.value.errno == errno.EBADF
    finally:
        os.close(descriptor)


@pytest.mark.parametrize("system", ["Darwin", "Linux"])
def test_unix_commands_keep_the_script_shebang(system: str) -> None:
    with patch.object(common.platform, "system", return_value=system):
        assert common.shell_script_command("./scripts/full-stack.sh", "up") == [
            "./scripts/full-stack.sh",
            "up",
        ]


def test_windows_commands_use_explicit_sh(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(common.platform, "system", lambda: "Windows")
    monkeypatch.setattr(common.shutil, "which", lambda _name: "C:/Git/bin/sh.exe")
    assert common.shell_script_command("./scripts/full-stack.sh", "up") == [
        "C:/Git/bin/sh.exe",
        "./scripts/full-stack.sh",
        "up",
    ]


def test_windows_reports_a_missing_sh_instead_of_running_a_script_directly(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(common.platform, "system", lambda: "Windows")
    monkeypatch.setattr(common.shutil, "which", lambda _name: None)
    monkeypatch.setattr(Path, "exists", lambda _self: False)
    with pytest.raises(RuntimeError, match="Install Git for Windows"):
        common.shell_script_command("./scripts/full-stack.sh", "up")
