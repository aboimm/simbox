"""Optional WSL 2 GPU bridge: render x86sim devices through a Windows Vulkan helper.

WSL 2 has no Vulkan driver that x86sim accepts, so devices fall back to CPU rendering. A
bridge-capable ``mtlvk`` pair (one Linux and one Windows binary built from the same commit) sends
the work to the Windows driver instead. simbox never downloads or builds the pair: the user
registers two files, and every x86sim command started by simbox then uses them. Nothing here
applies outside WSL or before ``register``.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import stat
import subprocess
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from simbox.core.fs import atomic_write_json, atomic_write_text, read_bounded_regular_bytes
from simbox.core.host import is_wsl
from simbox.core.subproc import c_locale_env, run_bounded
from simbox.core.validate import has_control_chars, strict_json_loads
from simbox.errors import HostCheckError, SimboxError
from simbox.paths import SimboxPaths

logger = logging.getLogger("simbox.native")

_FORMAT = 1
_MAX_MANIFEST_BYTES = 64 * 1024
_MAX_PROBE_BYTES = 1024 * 1024
_PROBE_TIMEOUT = 30.0
_HASH_CHUNK = 1024 * 1024
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
# WSL's own interop socket. A terminal's socket takes the Windows helper down when it closes.
_INIT_INTEROP = Path("/run/WSL/1_interop")
# The display server may prepare a second frame while the bridge still copies the first one.
_PENV_TEXT = "backboardd SIMFB_MAX_INFLIGHT=2\n"


WSL_GPU_TRANSPORT = "Windows Vulkan helper (frames are copied between Windows and WSL)"


@dataclass(frozen=True)
class HelperFile:
    """One registered helper binary and what it looked like when it was registered."""

    path: str
    sha256: str
    size: int
    mtime_ns: int


@dataclass(frozen=True)
class WslGpuBridge:
    """The registered helper pair."""

    linux: HelperFile
    windows: HelperFile
    gpu: str
    enabled: bool


@dataclass(frozen=True)
class WslGpuBridgeStatus:
    """Result of ``simbox native gpu-bridge``."""

    wsl: bool
    registered: bool
    enabled: bool
    active: bool
    gpu: str | None
    problem: str | None
    linux_helper: str | None
    windows_helper: str | None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _bridge_dir(paths: SimboxPaths) -> Path:
    return paths.engine_dir / "wsl-gpu"


def _manifest_file(paths: SimboxPaths) -> Path:
    return _bridge_dir(paths) / "bridge.json"


def _penv_file(paths: SimboxPaths) -> Path:
    return _bridge_dir(paths) / "a64-penv"


def _parse_helper(raw: Any) -> HelperFile:
    if not isinstance(raw, dict):
        raise ValueError("helper entry is not an object")
    path, sha256 = raw.get("path"), raw.get("sha256")
    size, mtime_ns = raw.get("size"), raw.get("mtime_ns")
    if not isinstance(path, str) or has_control_chars(path) or not Path(path).is_absolute():
        raise ValueError("helper path is not an absolute path")
    if not isinstance(sha256, str) or _SHA256_RE.fullmatch(sha256) is None:
        raise ValueError("helper sha256 is malformed")
    if type(size) is not int or type(mtime_ns) is not int:
        raise ValueError("helper size or mtime is not an integer")
    return HelperFile(path=path, sha256=sha256, size=size, mtime_ns=mtime_ns)


def load_wsl_gpu_bridge(paths: SimboxPaths) -> WslGpuBridge | None:
    """Return the registered bridge, or None when there is none."""
    manifest = _manifest_file(paths)
    try:
        raw = read_bounded_regular_bytes(manifest, _MAX_MANIFEST_BYTES)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise HostCheckError(f"Cannot read the WSL GPU bridge settings {manifest}: {exc}") from exc
    try:
        doc = strict_json_loads(raw.decode("utf-8"))
        if not isinstance(doc, dict) or doc.get("format") != _FORMAT:
            raise ValueError("unknown format")
        gpu, enabled = doc.get("gpu"), doc.get("enabled")
        if not isinstance(gpu, str) or not isinstance(enabled, bool):
            raise ValueError("gpu or enabled is malformed")
        return WslGpuBridge(
            linux=_parse_helper(doc.get("linux")),
            windows=_parse_helper(doc.get("windows")),
            gpu=gpu,
            enabled=enabled,
        )
    except (ValueError, RecursionError) as exc:
        raise HostCheckError(
            f"The WSL GPU bridge settings {manifest} are invalid: {exc}",
            hint="Run 'simbox native gpu-bridge register' again.",
        ) from exc


def _save(paths: SimboxPaths, bridge: WslGpuBridge) -> None:
    atomic_write_json(_manifest_file(paths), {"format": _FORMAT, **asdict(bridge)})


def _changed(helper: HelperFile) -> str | None:
    """Why a registered helper can't be used, from its size and mtime (no hashing)."""
    try:
        info = Path(helper.path).stat()
    except OSError as exc:
        return f"{helper.path} is not readable: {exc.strerror or exc}"
    if not stat.S_ISREG(info.st_mode):
        return f"{helper.path} is not a file"
    if (info.st_size, info.st_mtime_ns) != (helper.size, helper.mtime_ns):
        return f"{helper.path} changed since it was registered"
    return None


def _bridge_problem(bridge: WslGpuBridge) -> str | None:
    return _changed(bridge.linux) or _changed(bridge.windows)


def _helper_env(linux: str, windows: str) -> dict[str, str]:
    env = {"X86SIM_MTLVK": linux, "MTLVK_WIN_EXE": windows}
    if _INIT_INTEROP.exists():
        env["WSL_INTEROP"] = str(_INIT_INTEROP)
    return env


def wsl_gpu_bridge_env(env: Mapping[str, str]) -> dict[str, str]:
    """Variables to add to an x86sim environment; empty unless a usable bridge is registered.

    The caller's own ``X86SIM_MTLVK``, ``MTLVK_REMOTE`` or ``MTLVK_WIN_EXE`` always wins. A broken
    registration is logged and skipped, so x86sim still works with CPU rendering.
    """
    if not is_wsl() or any(env.get(k) for k in ("X86SIM_MTLVK", "MTLVK_REMOTE", "MTLVK_WIN_EXE")):
        return {}
    try:
        paths = SimboxPaths.resolve()
        bridge = load_wsl_gpu_bridge(paths)
    except (SimboxError, OSError, RuntimeError, ValueError) as exc:
        logger.warning("WSL GPU bridge skipped: %s", exc)
        return {}
    if bridge is None or not bridge.enabled:
        return {}
    problem = _bridge_problem(bridge)
    if problem is not None:
        logger.warning("WSL GPU bridge skipped, rendering on the CPU: %s", problem)
        return {}
    out = _helper_env(bridge.linux.path, bridge.windows.path)
    penv = _penv_file(paths)
    if not env.get("X86SIM_A64_PENV_FILE") and penv.is_file():
        out["X86SIM_A64_PENV_FILE"] = str(penv)
    return out


def _describe_helper(path: Path) -> HelperFile:
    if has_control_chars(str(path)):
        raise HostCheckError(f"Invalid helper path: {str(path)!r}")
    digest = hashlib.sha256()
    try:
        resolved = path.resolve(strict=True)
        with resolved.open("rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise HostCheckError(f"GPU helper is not a file: {resolved}")
            while chunk := handle.read(_HASH_CHUNK):
                digest.update(chunk)
    except (OSError, RuntimeError) as exc:
        raise HostCheckError(f"Cannot read GPU helper {path}: {exc}") from exc
    return HelperFile(str(resolved), digest.hexdigest(), info.st_size, info.st_mtime_ns)


def _probe_gpu(linux: HelperFile, windows: HelperFile) -> str:
    """Name of the Windows GPU the helper pair renders on."""
    env = c_locale_env(extra=_helper_env(linux.path, windows.path))
    env["MTLVK_REMOTE"] = f"exec:{windows.path}"  # an explicit remote never falls back to the CPU
    argv = [linux.path, "--list-gpus"]
    try:
        proc = run_bounded(
            argv, env=env, cwd=None, timeout=_PROBE_TIMEOUT, max_bytes=_MAX_PROBE_BYTES
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise HostCheckError(f"The GPU helper did not run: {exc}") from exc
    if proc.returncode != 0:
        detail = (proc.stderr.strip().splitlines() or ["no message"])[-1]
        raise HostCheckError(f"The GPU helper failed with exit code {proc.returncode}: {detail}")
    try:
        gpus = strict_json_loads(proc.stdout)
    except (ValueError, RecursionError) as exc:
        raise HostCheckError("The GPU helper did not print a GPU list") from exc
    for gpu in gpus if isinstance(gpus, list) else []:
        if isinstance(gpu, dict) and gpu.get("usable") is True and gpu.get("type") != "cpu":
            name = gpu.get("name")
            if isinstance(name, str) and name and not has_control_chars(name):
                return name
    raise HostCheckError(
        "The GPU helper found no usable Windows GPU",
        hint="Update the Windows graphics driver; x86sim needs Vulkan 1.3 or newer.",
    )


def register_wsl_gpu_bridge(paths: SimboxPaths, *, linux: Path, windows: Path) -> WslGpuBridge:
    """Check a helper pair against the real GPU, then use it for every x86sim command."""
    if not is_wsl():
        raise HostCheckError("The GPU bridge is only for WSL 2; this host is not WSL")
    linux_helper, windows_helper = _describe_helper(linux), _describe_helper(windows)
    if not os.access(linux_helper.path, os.X_OK):
        raise HostCheckError(f"GPU helper is not executable: {linux_helper.path}")
    gpu = _probe_gpu(linux_helper, windows_helper)
    bridge = WslGpuBridge(linux=linux_helper, windows=windows_helper, gpu=gpu, enabled=True)
    try:
        atomic_write_text(_penv_file(paths), _PENV_TEXT)
        _save(paths, bridge)
    except OSError as exc:
        raise HostCheckError(f"Cannot save the WSL GPU bridge settings: {exc}") from exc
    return bridge


def set_wsl_gpu_bridge_enabled(paths: SimboxPaths, enabled: bool) -> WslGpuBridge:
    """Turn a registered bridge on or off without forgetting the helpers."""
    bridge = load_wsl_gpu_bridge(paths)
    if bridge is None:
        raise HostCheckError(
            "No GPU bridge is registered",
            hint="Run 'simbox native gpu-bridge register --linux FILE --windows FILE' first.",
        )
    updated = WslGpuBridge(bridge.linux, bridge.windows, bridge.gpu, enabled)
    try:
        _save(paths, updated)
    except OSError as exc:
        raise HostCheckError(f"Cannot save the WSL GPU bridge settings: {exc}") from exc
    return updated


def wsl_gpu_bridge_status(paths: SimboxPaths) -> WslGpuBridgeStatus:
    """Describe the bridge without starting it."""
    wsl = is_wsl()
    bridge = load_wsl_gpu_bridge(paths)
    if bridge is None:
        return WslGpuBridgeStatus(wsl, False, False, False, None, None, None, None)
    problem = _bridge_problem(bridge)
    return WslGpuBridgeStatus(
        wsl=wsl,
        registered=True,
        enabled=bridge.enabled,
        active=wsl and bridge.enabled and problem is None,
        gpu=bridge.gpu,
        problem=problem,
        linux_helper=bridge.linux.path,
        windows_helper=bridge.windows.path,
    )


def active_wsl_gpu() -> str | None:
    """Name of the Windows GPU that x86sim devices will use, or None without a working bridge."""
    try:
        status = wsl_gpu_bridge_status(SimboxPaths.resolve())
    except (SimboxError, OSError, RuntimeError, ValueError):
        return None
    return status.gpu if status.active else None
