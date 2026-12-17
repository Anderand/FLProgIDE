"""Host-aware parallel build job planning and compiler OOM detection.

This module deliberately depends only on the Python standard library so it can
be used by the editor before starting a build tool.
"""
from __future__ import annotations

import ctypes
import os
import re
from dataclasses import dataclass
from typing import Optional, Tuple

_MIB = 1024 * 1024
# Compiler processes generally use less than their worst-case peak. Leave a
# host reserve and budget each job against both physical and commit headroom.
# Explicit host OOM failures can be retried by the build runner at lower jobs.
_MEMORY_RESERVE_MIB = 1024
_MEMORY_PER_JOB_MIB = 512


@dataclass(frozen=True)
class JobPlan:
    jobs: int
    requested: int
    cpu_count: int
    available_mib: Optional[int]
    commit_mib: Optional[int]


class _MemoryStatusEx(ctypes.Structure):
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


def _positive_cpu_count() -> int:
    """Return the process CPU limit where available, otherwise host CPUs."""
    process_cpu_count = getattr(os, "process_cpu_count", None)
    try:
        count = process_cpu_count() if process_cpu_count is not None else None
    except (OSError, ValueError):
        count = None
    if not count:
        try:
            count = os.cpu_count()
        except (OSError, ValueError):
            count = None
    try:
        return max(1, int(count or 1))
    except (TypeError, ValueError, OverflowError):
        return 1


def _windows_memory_mib() -> Tuple[Optional[int], Optional[int]]:
    """Read available physical and commit memory using GlobalMemoryStatusEx."""
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        function = kernel32.GlobalMemoryStatusEx
        function.argtypes = [ctypes.POINTER(_MemoryStatusEx)]
        function.restype = ctypes.c_int
        status = _MemoryStatusEx()
        status.dwLength = ctypes.sizeof(status)
        if not function(ctypes.byref(status)):
            return None, None
        return int(status.ullAvailPhys // _MIB), int(status.ullAvailPageFile // _MIB)
    except (AttributeError, OSError, TypeError, ValueError):
        return None, None


def _available_memory_mib() -> Tuple[Optional[int], Optional[int]]:
    if os.name == "nt":
        return _windows_memory_mib()
    # Linux exposes MemAvailable, which already accounts for reclaimable cache.
    try:
        with open("/proc/meminfo", "r", encoding="ascii") as meminfo:
            for line in meminfo:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) // 1024, None
    except (OSError, ValueError, IndexError):
        pass
    return None, None


def plan_jobs(requested: int = 0) -> JobPlan:
    """Plan parallel build jobs; a positive request is an exact manual value."""
    try:
        requested = int(requested)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("requested must be a non-negative integer") from exc
    if requested < 0:
        raise ValueError("requested must be a non-negative integer")

    cpu_count = _positive_cpu_count()
    available_mib, commit_mib = _available_memory_mib()
    if requested > 0:
        jobs = requested
    elif available_mib is None or (os.name == "nt" and commit_mib is None):
        # Unavailable telemetry must not reduce ordinary build capability.
        jobs = min(cpu_count, 2)
    else:
        effective_mib = available_mib
        if commit_mib is not None:
            effective_mib = min(effective_mib, commit_mib)
        memory_jobs = max(1, (effective_mib - _MEMORY_RESERVE_MIB) // _MEMORY_PER_JOB_MIB)
        jobs = min(cpu_count, memory_jobs)
    return JobPlan(jobs, requested, cpu_count, available_mib, commit_mib)


def format_jobs(plan: JobPlan, language: str = "ru") -> str:
    """Format a compact localized summary suitable for the build log."""
    language = (language or "ru").lower().split("-", 1)[0]
    mode = ("Авто" if plan.requested == 0 else "Вручную") if language == "ru" else (
        "Auto" if plan.requested == 0 else "Manual")
    allocated_mib = (min(plan.available_mib, plan.commit_mib)
                     if plan.available_mib is not None and plan.commit_mib is not None
                     else plan.available_mib)
    if plan.available_mib is None:
        memory = "память неизвестна" if language == "ru" else "memory unknown"
    elif language == "ru":
        memory = (f"свободно ОЗУ {plan.available_mib} МиБ · доступно для выделения {allocated_mib} МиБ")
    else:
        memory = (f"free RAM {plan.available_mib} MiB · available to allocate {allocated_mib} MiB")
    if language == "ru":
        return f"{mode} · потоков {plan.jobs} из {plan.cpu_count} · {memory}"
    return f"{mode} · jobs {plan.jobs} of {plan.cpu_count} · {memory}"


_OOM_RE = re.compile(
    r"(?:out\s+of\s+memory\s+allocating|"
    r"virtual\s+memory\s+exhausted\s*:\s*cannot\s+allocate\s+memory|"
    r"cannot\s+allocate\s+memory|"
    r"not\s+enough\s+memory\s+to\s+continue|"
    r"paging\s+file\s+is\s+too\s+small|"
    r"the\s+paging\s+file\s+is\s+too\s+small|"
    r"insufficient\s+system\s+resources\s+exist\s+to\s+complete\s+the\s+requested\s+service)",
    re.IGNORECASE,
)
_OOM_TOOL_PREFIX_RE = re.compile(
    r"^\s*(?:(?:[A-Za-z]:)?[^:\r\n|\"<>]*[\\/])?(?:[\w.+-]*-)?"
    r"(?:gcc|g\+\+|cc1(?:plus)?|ld|collect2)(?:\.exe)?\s*:", re.I)
_BARE_VIRTUAL_MEMORY_RE = re.compile(r"^\s*virtual\s+memory\s+exhausted\s*:", re.I)


def is_host_oom(line: str) -> bool:
    """Return true only for explicit host-memory failures from GNU build tools."""
    if not isinstance(line, str):
        return False
    if not _OOM_RE.search(line):
        return False
    # Require a recognizable compiler/linker marker so target memory reports
    # (for example, an MCU's flash/RAM overflow) are never treated as host OOM.
    return bool(_OOM_TOOL_PREFIX_RE.search(line) or _BARE_VIRTUAL_MEMORY_RE.search(line))
