from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from simbox.cli import main
from simbox.cli.formatting import format_native_gpu_report
from simbox.core.host import is_wsl
from simbox.doctor import _check_native_ios
from simbox.errors import HostCheckError
from simbox.native import wsl_gpu
from simbox.native.models import X86SimGpu, X86SimGpuReport, build_x86sim_env
from simbox.native.wsl_gpu import (
    register_wsl_gpu_bridge,
    set_wsl_gpu_bridge_enabled,
    wsl_gpu_bridge_env,
    wsl_gpu_bridge_status,
)
from simbox.paths import SimboxPaths

_RADEON = '[{"name": "Test Radeon", "type": "integrated", "usable": true}]'
_CPU_ONLY = '[{"name": "llvmpipe", "type": "cpu", "usable": true}]'


@pytest.fixture(autouse=True)
def _wsl_host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    interop = tmp_path / "1_interop"
    interop.touch()
    monkeypatch.setattr(wsl_gpu, "is_wsl", lambda: True)
    monkeypatch.setattr(wsl_gpu, "_INIT_INTEROP", interop)
    for key in ("X86SIM_MTLVK", "MTLVK_REMOTE", "MTLVK_WIN_EXE", "X86SIM_A64_PENV_FILE"):
        monkeypatch.delenv(key, raising=False)


def _helpers(tmp_path: Path, *, output: str = _RADEON, code: int = 0) -> tuple[Path, Path]:
    linux = tmp_path / "mtlvk"
    linux.write_text(f"#!/bin/sh\necho '{output}'\necho boom >&2\nexit {code}\n")
    linux.chmod(0o755)
    windows = tmp_path / "mtlvk.exe"
    windows.write_bytes(b"MZ")
    return linux, windows


def _register(tmp_path: Path) -> tuple[SimboxPaths, Path, Path]:
    paths = SimboxPaths.resolve()
    linux, windows = _helpers(tmp_path)
    register_wsl_gpu_bridge(paths, linux=linux, windows=windows)
    return paths, linux, windows


def test_is_wsl_reads_the_kernel_release(tmp_path: Path) -> None:
    release = tmp_path / "osrelease"
    release.write_text("6.18.33.1-microsoft-standard-WSL2\n")
    assert is_wsl(release)
    release.write_text("6.12.10-arch1-1\n")
    assert not is_wsl(release)
    assert not is_wsl(tmp_path / "missing")


def test_registered_bridge_reaches_the_x86sim_environment(tmp_path: Path) -> None:
    assert wsl_gpu_bridge_env({}) == {}
    paths, linux, windows = _register(tmp_path)

    env = build_x86sim_env(tmp_path / "x86sim")
    assert env["X86SIM_MTLVK"] == str(linux)
    assert env["MTLVK_WIN_EXE"] == str(windows)
    # A terminal's own socket would take the helper down when that terminal closes.
    assert env["WSL_INTEROP"] == str(tmp_path / "1_interop")
    assert "SIMFB_MAX_INFLIGHT=2" in Path(env["X86SIM_A64_PENV_FILE"]).read_text()

    status = wsl_gpu_bridge_status(paths)
    assert status.active
    assert status.gpu == "Test Radeon"


@pytest.mark.parametrize("key", ["X86SIM_MTLVK", "MTLVK_REMOTE", "MTLVK_WIN_EXE"])
def test_user_settings_win(tmp_path: Path, key: str) -> None:
    _register(tmp_path)
    assert wsl_gpu_bridge_env({key: "0"}) == {}


def test_bridge_is_ignored_outside_wsl(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths, linux, windows = _register(tmp_path)
    monkeypatch.setattr(wsl_gpu, "is_wsl", lambda: False)
    assert wsl_gpu_bridge_env({}) == {}
    assert not wsl_gpu_bridge_status(paths).active
    with pytest.raises(HostCheckError, match="not WSL"):
        register_wsl_gpu_bridge(paths, linux=linux, windows=windows)


def test_missing_or_changed_helper_falls_back_to_the_cpu(tmp_path: Path) -> None:
    paths, linux, windows = _register(tmp_path)
    windows.write_bytes(b"MZ changed")
    assert wsl_gpu_bridge_env({}) == {}
    assert "changed since" in (wsl_gpu_bridge_status(paths).problem or "")
    register_wsl_gpu_bridge(paths, linux=linux, windows=windows)
    assert wsl_gpu_bridge_env({})
    linux.unlink()
    assert wsl_gpu_bridge_env({}) == {}
    assert "not readable" in (wsl_gpu_bridge_status(paths).problem or "")


def test_disable_and_enable(tmp_path: Path) -> None:
    paths = SimboxPaths.resolve()
    with pytest.raises(HostCheckError, match="No GPU bridge"):
        set_wsl_gpu_bridge_enabled(paths, False)
    _register(tmp_path)
    set_wsl_gpu_bridge_enabled(paths, False)
    assert wsl_gpu_bridge_env({}) == {}
    set_wsl_gpu_bridge_enabled(paths, True)
    assert wsl_gpu_bridge_env({})


@pytest.mark.parametrize(
    ("output", "code", "message"),
    [
        (_CPU_ONLY, 0, "no usable Windows GPU"),
        ("not json", 0, "did not print a GPU list"),
        (_RADEON, 1, "exit code 1: boom"),
    ],
)
def test_register_needs_a_working_gpu(tmp_path: Path, output: str, code: int, message: str) -> None:
    paths = SimboxPaths.resolve()
    linux, windows = _helpers(tmp_path, output=output, code=code)
    with pytest.raises(HostCheckError, match=message):
        register_wsl_gpu_bridge(paths, linux=linux, windows=windows)
    assert wsl_gpu_bridge_env({}) == {}
    assert not wsl_gpu_bridge_status(paths).registered


@pytest.mark.parametrize("text", ["{", "[]", '{"format": 2}', '{"format": 1, "gpu": "x"}'])
def test_invalid_settings_never_stop_x86sim(tmp_path: Path, text: str) -> None:
    paths, _, _ = _register(tmp_path)
    (paths.engine_dir / "wsl-gpu" / "bridge.json").write_text(text)
    assert wsl_gpu_bridge_env({}) == {}
    with pytest.raises(HostCheckError, match="invalid"):
        wsl_gpu_bridge_status(paths)


def test_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    linux, windows = _helpers(tmp_path)
    pair = ["--linux", str(linux), "--windows", str(windows)]
    assert main(["native", "gpu-bridge", "status"]) == 0
    assert "not registered" in capsys.readouterr().out
    assert main(["native", "gpu-bridge", "register", "--linux", str(linux)]) != 0
    assert main(["native", "gpu-bridge", "status", *pair]) != 0
    capsys.readouterr()
    assert main(["native", "gpu-bridge", "register", *pair, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["active"] is True
    assert main(["native", "gpu-bridge", "disable"]) == 0
    assert "off, devices draw on the CPU" in capsys.readouterr().out
    os.utime(windows, ns=(1, 1))
    assert main(["native", "gpu-bridge", "status"]) == 1
    assert "NOT WORKING" in capsys.readouterr().out


def test_gpu_advice_names_the_bridge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("platform.system", lambda: "Linux")
    monkeypatch.setattr("platform.machine", lambda: "x86_64")
    gpu = X86SimGpu(index=0, name="Test Radeon", gpu_type="integrated", driver="AMD", is_auto=True)
    report = X86SimGpuReport(gpus=(gpu,))
    assert "/dev/udmabuf" in format_native_gpu_report(report)

    paths, _, windows = _register(tmp_path)
    assert "Windows Vulkan helper" in format_native_gpu_report(report)
    assert "/dev/udmabuf" not in format_native_gpu_report(report)
    assert "Test Radeon" in _check_native_ios(paths, (), udmabuf_ok=False).detail

    windows.unlink()
    assert "lavapipe" in _check_native_ios(paths, (), udmabuf_ok=False).detail
