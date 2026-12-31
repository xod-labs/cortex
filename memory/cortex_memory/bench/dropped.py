"""What a dropped model gives back to the system (ADR-016 §9, 2026-12-29): `python -m cortex_memory.bench
dropped`. Neither onnxruntime nor the allocator promises anything; a model unused for a while leaves the
service's memory only as far as these numbers say, on each system.

Each round loads the model, embeds a full batch as an index does, and drops it. ``kept`` is what stays of
what the loading added, in per cent; ``trimmed``, on Linux and macOS, the same once the allocator was
asked to return its free pages.
"""

from __future__ import annotations

import ctypes
import gc
import os
import platform
import subprocess
from typing import List, Optional

ROUNDS = 3
TEXTS = 64                                # the largest batch of an index


def resident() -> int:
    """The memory of this process that is in RAM, in bytes: Windows calls it the working set."""
    if os.name == "nt":
        class Counters(ctypes.Structure):
            _fields_ = [("cb", ctypes.c_ulong), ("PageFaultCount", ctypes.c_ulong),
                        *((name, ctypes.c_size_t) for name in (
                            "PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage", "QuotaPagedPoolUsage",
                            "QuotaPeakNonPagedPoolUsage", "QuotaNonPagedPoolUsage", "PagefileUsage", "PeakPagefileUsage"))]
        found = Counters(cb=ctypes.sizeof(Counters))
        process = ctypes.windll.kernel32.GetCurrentProcess
        process.restype = ctypes.c_void_p
        if not ctypes.windll.psapi.GetProcessMemoryInfo(ctypes.c_void_p(process()), ctypes.byref(found), found.cb):
            raise OSError("Windows does not say what this process holds")
        return found.WorkingSetSize
    if os.path.exists("/proc/self/statm"):
        with open("/proc/self/statm", encoding="ascii") as handle:
            return int(handle.read().split()[1]) * os.sysconf("SC_PAGE_SIZE")
    done = subprocess.run(["ps", "-o", "rss=", "-p", str(os.getpid())], capture_output=True, text=True, check=True)
    return int(done.stdout) * 1024


def trim() -> bool:
    """Ask the allocator to give its free pages back; ``False`` where it cannot be asked."""
    try:
        if platform.system() == "Darwin":
            relief = ctypes.CDLL("/usr/lib/libSystem.B.dylib").malloc_zone_pressure_relief
            relief.argtypes, relief.restype = [ctypes.c_void_p, ctypes.c_size_t], ctypes.c_size_t
            relief(None, 0)                         # every zone, as much as it can
            return True
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except (OSError, AttributeError):
        return False
    return True


def rounds(load, texts: List[str]) -> List[dict]:
    base, rows = resident(), []
    for _ in range(ROUNDS):
        before = resident()
        model = load()
        model.embed_documents(texts)
        loaded = resident()
        del model
        gc.collect()
        dropped = resident()
        rows.append({"before": before, "loaded": loaded, "dropped": dropped,
                     "kept": kept(base, loaded, dropped), "trimmed": kept(base, loaded, resident()) if trim() else None})
    return rows


def kept(base: int, loaded: int, dropped: int) -> int:
    return round(100 * (dropped - base) / max(1, loaded - base))


def cmd_dropped(model: Optional[str], models: Optional[str]) -> int:
    import fastembed                                # noqa: F401 — what importing it takes is no model's
    from ..embedders import FastEmbedDense
    from ..settings import DEFAULT_MODEL, DEFAULT_WINDOW
    model = model or DEFAULT_MODEL
    window = DEFAULT_WINDOW if model == DEFAULT_MODEL else None

    def load():
        return FastEmbedDense(model, window=window, cache_dir=models)
    text = " ".join(f"word{i}" for i in range(2000))                         # truncated to the window
    print(f"{model} on {platform.system()} {platform.machine()}, {TEXTS} texts a round\n")
    print("| Round | Before | Loaded, a batch embedded | Dropped | Kept | Kept, trimmed |\n|---|---|---|---|---|---|")
    for number, row in enumerate(rounds(load, [f"{i} {text}" for i in range(TEXTS)]), 1):
        sizes = " | ".join(f"{row[name] / 1e6:.0f} MB" for name in ("before", "loaded", "dropped"))
        print(f"| {number} | {sizes} | {row['kept']}% | " + ("—" if row["trimmed"] is None else f"{row['trimmed']}%") + " |")
    return 0
