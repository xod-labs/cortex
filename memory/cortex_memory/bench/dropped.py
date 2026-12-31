"""What a model gives back to the system (ADR-016 §9, 2026-12-29): `python -m cortex_memory.bench dropped`.

Twice, on each system: a model dropped inside a process, which neither onnxruntime nor the allocator promises
to give back, and one that the service lets go, in a process of its own. The first numbers are why there
is the second.

Each round loads the model, embeds a full batch as an index does, and drops it. ``kept`` is what stays of
what the loading added, in per cent; ``trimmed``, on Linux and macOS, the same once the allocator was
asked to return its free pages.
"""

from __future__ import annotations

import ctypes
import gc
import platform
import tempfile
import time
from pathlib import Path
from typing import List, Optional

from ..worker import resident

ROUNDS = 3
TEXTS = 64                                # the largest batch of an index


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


def served(model: str, models: Optional[str], texts: List[str]) -> List[dict]:
    """The same rounds in the service's engine, its store included: what a search's model takes, in both
    processes, and what is left once nothing used it."""
    from ..engine import Engine
    from ..settings import load
    with tempfile.TemporaryDirectory() as home:
        given = {"CORTEX_MEMORY_HOME": home, "CORTEX_MEMORY_EMBEDDER_MODEL": model, **({"CORTEX_MEMORY_MODELS": models} if models else {})}
        docs = Path(home, "project", "docs")
        docs.mkdir(parents=True)
        (docs / "guide.md").write_text("\n".join(f"# {i}\n\n{text[:300]}\n" for i, text in enumerate(texts)), encoding="utf-8")
        source = {"id": "project", "kind": "local", "root": str(docs.parent), "ref": "local:project"}
        engine = Engine(load(given), server=False)
        engine.open()
        base, rows = resident(), []
        for _ in range(ROUNDS):
            before = resident()
            with engine.ready(background=True) as indexer:
                indexer.embedder.embed_documents(texts)
                task = engine.index_local(str(docs.parent), [source])
                while task.state == "running":
                    time.sleep(0.1)
                engine.search("word1", [source])
                loaded = resident() + indexer.embedder.resident()
            engine.rest(0.0)
            dropped = resident()
            rows.append({"before": before, "loaded": loaded, "dropped": dropped, "kept": kept(base, loaded, dropped), "trimmed": None})
        engine.close()
    return rows


def kept(base: int, loaded: int, dropped: int) -> int:
    return round(100 * (dropped - base) / max(1, loaded - base))


def cmd_dropped(model: Optional[str], models: Optional[str]) -> int:
    from ..embedders import FastEmbedDense
    from ..settings import DEFAULT_MODEL, DEFAULT_WINDOW
    model = model or DEFAULT_MODEL
    window = DEFAULT_WINDOW if model == DEFAULT_MODEL else None

    def load():
        import fastembed                            # noqa: F401
        return FastEmbedDense(model, window=window, cache_dir=models)
    text = " ".join(f"word{i}" for i in range(2000))                         # truncated to the window
    texts = [f"{i} {text}" for i in range(TEXTS)]
    for title, rows in (("In a process of its own, as the service runs it", served(model, models, texts)),
                        ("Dropped inside a process", rounds(load, texts))):
        print(f"{title}: {model} on {platform.system()} {platform.machine()}, {TEXTS} texts a round\n")
        print("| Round | Before | Loaded, a batch embedded | Dropped | Kept | Kept, trimmed |\n|---|---|---|---|---|---|")
        for number, row in enumerate(rows, 1):
            sizes = " | ".join(f"{row[name] / 1e6:.0f} MB" for name in ("before", "loaded", "dropped"))
            print(f"| {number} | {sizes} | {row['kept']}% | " + ("—" if row["trimmed"] is None else f"{row['trimmed']}%") + " |")
        print(flush=True)
    return 0
