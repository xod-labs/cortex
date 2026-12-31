"""A model in a process of its own (ADR-016 §9, 2026-12-29): its end gives back everything it took, which
neither onnxruntime nor the allocators do on every system.

The service runs ``python -m cortex_memory.worker`` and writes what loading the model takes on its standard
input, the key among it: neither the process list nor the environment shows one. Each request that follows
is a line of JSON, ``[number, method, argument]``, and each answer too, ``[number, result, error]``, in any
order: a question is embedded while a batch is. It ends with its input, so with the service, even killed.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import suppress
from dataclasses import asdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import cortex_core
from cortex_core.vectors import SparseVector

from .chunking import Chunk, chunk_section
from .embedders import EmbedderError
from .settings import SECRETS, SPARSE_CHOICES, TESTING_EMBEDDER, ModelSettings

THREADS = 4                               # requests a model answers side by side
END_WAIT = 5.0                            # seconds it has to end once its input did


def build(model: ModelSettings, sparse: str, cache: str):
    """The dense embedder that ``model`` names, and the sparse encoder, in this process."""
    language = SPARSE_CHOICES[sparse]
    if model.embedder == TESTING_EMBEDDER:
        from .testing import HashEmbedder, HashSparseEncoder
        delay = float(os.environ.get("CORTEX_MEMORY_TESTING_DELAY", "0") or 0)
        embedder = HashEmbedder(window=model.window)
        return _Slow(embedder, delay) if delay else embedder, HashSparseEncoder() if language else None
    if model.embedder == "openai-compatible":
        from .embedders import OpenAICompatibleEmbedder
        embedder = OpenAICompatibleEmbedder(model.url, model.model, window=model.window, timeout=model.timeout, key=model.key,
                                            query_prefix=model.query_prefix, document_prefix=model.document_prefix)
    else:
        from .embedders import FastEmbedDense
        embedder = FastEmbedDense(model.model, window=model.window, cache_dir=cache)
    if not language:
        return embedder, None
    from .embedders import FastEmbedSparse
    return embedder, FastEmbedSparse("Qdrant/bm25", language=language, cache_dir=cache)


class _Slow:
    """The test embedder, slowed down: a long push, in the component's own tests."""

    def __init__(self, inner, delay: float):
        self._inner, self._delay = inner, delay

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def embed_documents(self, texts):
        time.sleep(self._delay)
        return self._inner.embed_documents(texts)


def resident() -> int:
    """The memory of this process that is in RAM, in bytes: Windows calls it the working set."""
    if os.name == "nt":
        import ctypes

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


# -- the service's side ------------------------------------------------------------------------

def _environment(key: str) -> Dict[str, str]:
    """The service's, without a server's tokens nor the variable of this model's key, and with the folders
    its own code is imported from."""
    env = {name: value for name, value in os.environ.items()
           if name.removesuffix("_FILE") not in SECRETS and not (key and value.strip() == key)}
    ours = [str(Path(file).resolve().parents[1]) for file in (__file__, cortex_core.__file__)]
    env["PYTHONPATH"] = os.pathsep.join([*ours, *filter(None, [env.get("PYTHONPATH")])])
    return env


class Worker:
    """An embedder and its sparse encoder, as an ``Indexer`` takes them, in a process of their own."""

    def __init__(self, model: ModelSettings, sparse: str, cache: str):
        flags = {"creationflags": 0x08000000} if os.name == "nt" else {}               # CREATE_NO_WINDOW
        self._process = subprocess.Popen([sys.executable, "-P", "-m", "cortex_memory.worker"], env=_environment(model.key),
                                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, **flags)
        self._lock = threading.Lock()                          # of the two below, and of what is written
        self._asked: Dict[int, Future] = {}
        self._number = 0
        loaded = self._send({"model": asdict(model), "sparse": sparse, "cache": cache})
        threading.Thread(target=self._listen, name="cortex-memory-worker", daemon=True).start()
        try:
            hello = loaded.result()
        except BaseException:
            self.close()
            raise
        self.model_id, self.dimension = hello["model_id"], hello["dimension"]
        self.sparse = Sparse(self) if hello["sparse"] else None

    @property
    def alive(self) -> bool:
        return self._process.poll() is None

    def _send(self, body: Any) -> Future:
        """Write a request: the first is number 0, what to load. Its number says which answer is its own."""
        future: Future = Future()
        with self._lock:
            number, self._number = self._number, self._number + 1
            self._asked[number] = future
            try:
                self._process.stdin.write(json.dumps([number, *body] if number else body).encode("utf-8") + b"\n")
                self._process.stdin.flush()
            except (OSError, ValueError):                      # it ended, or was closed
                del self._asked[number]
                future.set_exception(self._ended())
        return future

    def _ended(self) -> EmbedderError:
        return EmbedderError("the model's process ended, as when the machine lacks memory: ask again, and it starts again")

    def _listen(self) -> None:
        try:
            for line in self._process.stdout:
                number, result, error = json.loads(line)
                with self._lock:
                    future = self._asked.pop(number)
                if error is None:
                    future.set_result(result)
                else:
                    future.set_exception(EmbedderError(error))
        except (ValueError, KeyError):                         # an answer cut short: it was killed as it wrote
            pass
        finally:                                               # whatever happened, nobody waits for ever
            with suppress(OSError):                            # Windows refuses, of one that is ending
                self._process.kill()
            self._process.wait()
            with self._lock:
                left, self._asked = list(self._asked.values()), {}
            for future in left:
                future.set_exception(self._ended())

    def ask(self, method: str, argument: Any = None) -> Any:
        return self._send((method, argument)).result()

    def cut(self, heading: Sequence[str], text: str) -> List[Chunk]:
        return [Chunk(*fields) for fields in self.ask("cut", [list(heading), text])]

    def embed_documents(self, texts: Sequence[str]) -> List[Tuple[float, ...]]:
        return [tuple(vector) for vector in self.ask("embed_documents", list(texts))]

    def embed_query(self, text: str) -> Tuple[float, ...]:
        return tuple(self.ask("embed_query", text))

    def resident(self) -> int:
        return self.ask("resident")

    def close(self) -> None:
        try:
            self._process.stdin.close()
        except OSError:                                        # what was left to write, to a process that ended
            pass
        try:
            self._process.wait(END_WAIT)
        except subprocess.TimeoutExpired:
            self._process.kill()
            self._process.wait()


class Sparse:
    def __init__(self, worker: Worker):
        self._worker = worker

    def encode_documents(self, texts: Sequence[str]) -> List[SparseVector]:
        return [SparseVector(tuple(i), tuple(v)) for i, v in self._worker.ask("encode_documents", list(texts))]

    def encode_query(self, text: str) -> SparseVector:
        indices, values = self._worker.ask("encode_query", text)
        return SparseVector(tuple(indices), tuple(values))


# -- the model's side --------------------------------------------------------------------------

def main() -> None:
    signal.signal(signal.SIGINT, signal.SIG_IGN)               # Ctrl-C is the service's, which ends this one
    answers = os.fdopen(os.dup(1), "wb")
    os.dup2(2, 1)                                              # what a library prints goes to the log
    requests, writing = sys.stdin.buffer, threading.Lock()

    def answer(number: int, result: Any, error: Optional[str] = None) -> None:
        line = json.dumps([number, result, error]).encode("utf-8") + b"\n"
        with writing:
            answers.write(line)
            answers.flush()

    first = json.loads(requests.readline())
    ready, held = threading.Event(), {}

    def serve(number: int, method: str, argument: Any) -> None:
        try:
            ready.wait()
            answer(number, held[method](argument))
        except EmbedderError as error:
            answer(number, None, str(error))
        except Exception as error:
            answer(number, None, f"{type(error).__name__}: {error}")

    def listen() -> None:                                      # from now on: it ends with the service while it loads too
        with ThreadPoolExecutor(THREADS) as pool:
            for line in requests:
                pool.submit(serve, *json.loads(line))
            os._exit(0)
    threading.Thread(target=listen, daemon=True).start()
    try:
        embedder, sparse = build(ModelSettings(**first["model"]), first["sparse"], first["cache"])
        hello = {"model_id": embedder.model_id, "dimension": embedder.dimension, "sparse": sparse is not None}
    except Exception as error:
        answer(0, None, str(error) if isinstance(error, EmbedderError) else f"{type(error).__name__}: {error}")
        os._exit(1)                                            # not a return: the thread above still reads
    held.update(
        cut=lambda given: [[c.index, c.text, c.embedded] for c in chunk_section(embedder, *given)],
        embed_documents=embedder.embed_documents, embed_query=embedder.embed_query, resident=lambda _: resident())
    if sparse:
        held.update(encode_documents=lambda texts: [[v.indices, v.values] for v in sparse.encode_documents(texts)],
                    encode_query=lambda text: (lambda v: [v.indices, v.values])(sparse.encode_query(text)))
    answer(0, hello)
    ready.set()
    threading.Event().wait()                                   # until its input ends


if __name__ == "__main__":
    main()
