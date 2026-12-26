"""Client RAM estimates, the system's available RAM, and the RAM budget of one batch."""

import contextlib
import ctypes
import re
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple

_MIB = 1024 * 1024
_GIB = 1024 * 1024 * 1024
_RAM_SAFETY_FLOOR = 2 * _GIB
_FALLBACK_RAM_BUDGET = 4 * _GIB
_MIN_AUTO_RAM_BUDGET = 256 * _MIB
_MAX_AUTO_RAM_BUDGET = 16 * _GIB
_VM_STAT_PAGE_SIZE = re.compile(r"page size of (\d+) bytes", re.IGNORECASE)
_VM_STAT_LINE = re.compile(r"^([^:]+):\s+(\d+)\.?$")


class RamPlan(NamedTuple):
    """The RAM limits of one batch, in bytes. budget and safety_floor are None when the guard is disabled."""

    budget: int | None
    safety_floor: int | None
    initial_avail: int | None
    source: str  # "disabled", "override", "fallback" or "auto"


def estimate_ram_bytes(payload_bytes):
    """Estimate added client RAM for one v1.1 hybrid torrent (~4 MiB per GiB of payload)."""
    if not isinstance(payload_bytes, int) or payload_bytes <= 0:
        return 0
    return (payload_bytes * 4 + 1023) // 1024


def _linux_available_ram_bytes(meminfo_path=Path("/proc/meminfo")):
    """Read available system RAM in bytes from /proc/meminfo (MemAvailable, or MemFree+Buffers+Cached)."""
    text = meminfo_path.read_text(encoding="utf-8", errors="replace")
    fields = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0].endswith(":"):
            key = parts[0][:-1]
            if key in ("MemAvailable", "MemFree", "Buffers", "Cached"):
                with contextlib.suppress(ValueError):
                    unit = parts[2].lower() if len(parts) >= 3 else "kb"
                    fields[key] = int(parts[1]) * (1024 if unit == "kb" else 1)
    if "MemAvailable" in fields:
        return fields["MemAvailable"]
    if "MemFree" in fields:
        return fields["MemFree"] + fields.get("Buffers", 0) + fields.get("Cached", 0)
    return None


def _windows_available_ram_bytes():
    """Query available physical RAM in bytes on Windows via GlobalMemoryStatusEx (stdlib ctypes)."""

    class _MemoryStatusEx(ctypes.Structure):
        _fields_ = [
            ("dwLength", ctypes.c_uint32),
            ("dwMemoryLoad", ctypes.c_uint32),
            ("ullTotalPhys", ctypes.c_uint64),
            ("ullAvailPhys", ctypes.c_uint64),
            ("ullTotalPageFile", ctypes.c_uint64),
            ("ullAvailPageFile", ctypes.c_uint64),
            ("ullTotalVirtual", ctypes.c_uint64),
            ("ullAvailVirtual", ctypes.c_uint64),
            ("ullAvailExtendedVirtual", ctypes.c_uint64),
        ]

    kernel32 = getattr(getattr(ctypes, "windll", None), "kernel32", None)
    if kernel32 is None:
        return None
    status = _MemoryStatusEx(ctypes.sizeof(_MemoryStatusEx))
    if not kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        return None
    return int(status.ullAvailPhys)


def _parse_macos_vm_stat(text, page_size=None):
    """Compute available RAM in bytes from macOS vm_stat output (free + inactive + speculative pages)."""
    if page_size is None:
        match = _VM_STAT_PAGE_SIZE.search(text)
        if match:
            page_size = int(match.group(1))
    if not page_size or page_size <= 0:
        return None
    pages = {}
    for line in text.splitlines():
        match = _VM_STAT_LINE.match(line.strip())
        if match:
            pages[match.group(1).strip().lower()] = int(match.group(2))
    avail_keys = ("pages free", "pages inactive", "pages speculative")
    if not any(key in pages for key in avail_keys):
        return None
    return sum(pages.get(key, 0) for key in avail_keys) * page_size


def _macos_available_ram_bytes():
    """Query available RAM in bytes on macOS via vm_stat (with sysctl hw.pagesize fallback)."""
    out = subprocess.run(["vm_stat"], capture_output=True, text=True, timeout=5, check=True).stdout
    page_size = None
    if not _VM_STAT_PAGE_SIZE.search(out):
        ps = subprocess.run(
            ["sysctl", "-n", "hw.pagesize"], capture_output=True, text=True, timeout=5, check=True
        ).stdout
        page_size = int(ps.strip())
    return _parse_macos_vm_stat(out, page_size=page_size)


def available_ram_bytes():
    """Best-effort available system RAM in bytes using stdlib only, or None if unavailable."""
    try:
        if sys.platform.startswith("linux"):
            return _linux_available_ram_bytes()
        if sys.platform == "win32":
            return _windows_available_ram_bytes()
        if sys.platform == "darwin":
            return _macos_available_ram_bytes()
    except Exception:
        return None
    return None


def _ram_plan(max_ram_gb):
    """The RamPlan for this batch, from --max-ram-gb or the RAM available now."""
    if max_ram_gb == 0:
        return RamPlan(None, None, None, "disabled")
    avail = available_ram_bytes()
    if max_ram_gb is not None:
        return RamPlan(max(1, round(max_ram_gb * _GIB)), _RAM_SAFETY_FLOOR, avail, "override")
    if avail is None:
        return RamPlan(_FALLBACK_RAM_BUDGET, _RAM_SAFETY_FLOOR, None, "fallback")
    headroom = max(0, avail - _RAM_SAFETY_FLOOR)
    budget = max(_MIN_AUTO_RAM_BUDGET, min(_MAX_AUTO_RAM_BUDGET, avail // 2, headroom))
    return RamPlan(budget, _RAM_SAFETY_FLOOR, avail, "auto")
