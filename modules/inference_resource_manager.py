"""Hardware-aware inference resource manager for Niblit Core.

Inspects CPU, system RAM, GPU backend availability (e.g. Vulkan0 Radeon RX 580),
estimates model + KV-cache memory requirements, and prevents OOM multi-model loads.
"""
from __future__ import annotations

import ctypes
import os
import re
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_DEVICE_LINE_RE = re.compile(
    r"^\s*([A-Za-z0-9_]+):\s+(.+?)\s+\((\d+)\s*MiB,\s*(\d+)\s*MiB\s+free\)\s*$"
)
_CACHE_TTL_S = 10.0
_DEVICE_CACHE: dict[str, Any] = {"ts": 0.0, "devices": []}


def _system_ram_mb() -> tuple[int, int]:
    """Return (total_mb, available_mb) without requiring third-party packages."""
    if os.name == "nt":
        class _MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]
        stat = _MEMORYSTATUSEX()
        stat.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):  # type: ignore[attr-defined]
            return int(stat.ullTotalPhys // (1024 * 1024)), int(stat.ullAvailPhys // (1024 * 1024))
    try:
        meminfo = Path("/proc/meminfo").read_text(encoding="utf-8")
        vals: dict[str, int] = {}
        for line in meminfo.splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                vals[parts[0].rstrip(":")] = int(parts[1]) // 1024
        return vals.get("MemTotal", 0), vals.get("MemAvailable", vals.get("MemFree", 0))
    except OSError:
        return 0, 0


def probe_llama_devices(llama_bin: str | None = None, *, force: bool = False) -> list[dict[str, Any]]:
    """Run `llama-server --list-devices` to observe real GPU/Vulkan availability."""
    now = time.monotonic()
    if not force and (now - _DEVICE_CACHE["ts"]) < _CACHE_TTL_S and _DEVICE_CACHE["devices"]:
        return list(_DEVICE_CACHE["devices"])
    binary = (llama_bin or os.getenv("NIBLIT_LLAMA_SERVER_BIN") or "").strip()
    if not binary or not os.path.isfile(binary):
        default_bin = r"D:\NiblitAIOS\toolchains\llama.cpp\build\bin\Release\llama-server.exe"
        if os.path.isfile(default_bin):
            binary = default_bin
        else:
            return []
    try:
        proc = subprocess.run(
            [binary, "--list-devices"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        output = (proc.stdout or "") + "\n" + (proc.stderr or "")
    except (OSError, subprocess.SubprocessError):
        return []

    devices: list[dict[str, Any]] = []
    for line in output.splitlines():
        m = _DEVICE_LINE_RE.match(line)
        if m:
            devices.append({
                "device_id": m.group(1),
                "name": m.group(2).strip(),
                "total_vram_mb": int(m.group(3)),
                "free_vram_mb": int(m.group(4)),
                "backend": "vulkan" if m.group(1).lower().startswith("vulkan") else "gpu",
            })
    _DEVICE_CACHE["ts"] = now
    _DEVICE_CACHE["devices"] = devices
    return list(devices)


def estimate_model_memory_mb(
    file_size_bytes: int,
    ctx_size: int = 4096,
    kv_cache_type: str = "f16",
    n_gpu_layers: int = -1,
) -> dict[str, Any]:
    """Conservative memory estimate for GGUF weights + KV cache + compute buffer."""
    weights_mb = max(1, int(round(file_size_bytes / (1024 * 1024))))
    kv_factor = 0.08 if kv_cache_type.lower().startswith(("q4", "q5")) else (
        0.12 if kv_cache_type.lower().startswith(("q8", "f8")) else 0.22
    )
    kv_mb = max(64, int(round((ctx_size / 1024.0) * 64 * kv_factor * 4)))
    compute_mb = 384
    total_mb = weights_mb + kv_mb + compute_mb
    vram_mb = 0 if n_gpu_layers == 0 else total_mb
    return {
        "weights_mb": weights_mb,
        "kv_cache_mb": kv_mb,
        "compute_buffer_mb": compute_mb,
        "total_estimated_mb": total_mb,
        "vram_estimated_mb": vram_mb,
    }


@dataclass
class ResourceAdmissionDecision:
    allowed: bool
    reason: str
    backend: str
    explicit_cpu_fallback: bool = False
    estimated: dict[str, Any] = field(default_factory=dict)
    snapshot: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "reason": self.reason,
            "backend": self.backend,
            "explicit_cpu_fallback": self.explicit_cpu_fallback,
            "estimated": dict(self.estimated),
            "snapshot": dict(self.snapshot),
        }


def get_resource_snapshot(
    *,
    llama_bin: str | None = None,
    active_models: list[str] | None = None,
) -> dict[str, Any]:
    total_ram_mb, avail_ram_mb = _system_ram_mb()
    devices = probe_llama_devices(llama_bin)
    primary_gpu = devices[0] if devices else None
    return {
        "cpu_count": os.cpu_count() or 1,
        "system_ram_total_mb": total_ram_mb,
        "system_ram_available_mb": avail_ram_mb,
        "gpu_devices": devices,
        "primary_gpu": primary_gpu,
        "vulkan_available": any(d.get("backend") == "vulkan" for d in devices),
        "rocm_available_windows": False,
        "active_loaded_models": list(active_models or []),
        "observed_at": time.time(),
    }


def check_model_fit(
    *,
    file_size_bytes: int,
    ctx_size: int = 4096,
    kv_cache_type: str = "f16",
    n_gpu_layers: int = -1,
    active_loaded_models: list[str] | None = None,
    allow_cpu_fallback: bool = False,
    llama_bin: str | None = None,
) -> ResourceAdmissionDecision:
    snap = get_resource_snapshot(llama_bin=llama_bin, active_models=active_loaded_models)
    est = estimate_model_memory_mb(file_size_bytes, ctx_size, kv_cache_type, n_gpu_layers)
    active = list(active_loaded_models or [])

    if n_gpu_layers == 0:
        fits_ram = snap["system_ram_available_mb"] == 0 or est["total_estimated_mb"] < snap["system_ram_available_mb"]
        return ResourceAdmissionDecision(
            allowed=fits_ram,
            reason="Explicit CPU-only profile fits available RAM" if fits_ram else "Insufficient system RAM for CPU load",
            backend="cpu",
            explicit_cpu_fallback=True,
            estimated=est,
            snapshot=snap,
        )

    gpu = snap.get("primary_gpu")
    if not gpu:
        if allow_cpu_fallback:
            return ResourceAdmissionDecision(
                allowed=True,
                reason="No Vulkan GPU device detected; explicit CPU fallback permitted",
                backend="cpu",
                explicit_cpu_fallback=True,
                estimated=est,
                snapshot=snap,
            )
        return ResourceAdmissionDecision(
            allowed=False,
            reason="No Vulkan GPU device detected and silent CPU fallback is disabled",
            backend="unavailable",
            explicit_cpu_fallback=False,
            estimated=est,
            snapshot=snap,
        )

    free_vram = int(gpu.get("free_vram_mb") or 0)
    total_vram = int(gpu.get("total_vram_mb") or 0)
    if len(active) >= 1 and est["vram_estimated_mb"] > max(0, free_vram - 512):
        return ResourceAdmissionDecision(
            allowed=False,
            reason=(
                f"Insufficient free VRAM ({free_vram} MiB free / {total_vram} MiB total) "
                f"while {active} is loaded; unload existing model first"
            ),
            backend="vulkan",
            estimated=est,
            snapshot=snap,
        )
    if est["vram_estimated_mb"] > total_vram + 2048:
        return ResourceAdmissionDecision(
            allowed=False,
            reason=(
                f"Model requires ~{est['vram_estimated_mb']} MiB VRAM which exceeds "
                f"GPU {gpu['name']} capacity ({total_vram} MiB)"
            ),
            backend="vulkan",
            estimated=est,
            snapshot=snap,
        )
    return ResourceAdmissionDecision(
        allowed=True,
        reason=f"Fits {gpu['name']} ({free_vram} MiB free VRAM)",
        backend="vulkan",
        estimated=est,
        snapshot=snap,
    )
