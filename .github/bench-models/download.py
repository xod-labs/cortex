"""Download one model at its pinned revision, and the engine's sparse encoder.

This step has the network and runs no code from the model. The bench has no network and may run it.
"""
import json
import os
import sys
import time
from pathlib import Path

from fastembed import SparseTextEmbedding
from huggingface_hub import snapshot_download

HERE = Path(__file__).resolve().parent
HUB = Path(os.environ["HF_HOME"]) / "hub"
# The same weights in other formats: the bench reads safetensors, or PyTorch's when there is no other.
OTHER_FORMATS = ["*.onnx*", "onnx/*", "openvino/*", "*.gguf", "*.h5", "*.msgpack", "*.ot", "imgs/*"]
PYTORCH_ONLY = {"BAAI/bge-m3"}


def retried(download):
    """The runners share addresses, and the hub limits each one: wait, then ask again."""
    for wait in (30, 120, 300, None):
        try:
            return download()
        except Exception as error:
            if wait is None:
                raise
            print(f"{type(error).__name__}, again in {wait} s: {str(error)[:200]}", flush=True)
            time.sleep(wait)


def fetch(repository, revision, **options):
    retried(lambda: snapshot_download(repository, revision=revision, **options))
    # Offline, transformers looks for a model's code at `main`: make it the pinned revision.
    refs = HUB / f"models--{repository.replace('/', '--')}" / "refs"
    refs.mkdir(parents=True, exist_ok=True)
    (refs / "main").write_text(revision, encoding="utf-8")


def main():
    entry = next(m for m in json.loads((HERE / "models.json").read_text(encoding="utf-8")) if m["model"] == sys.argv[1])
    skipped = OTHER_FORMATS + ([] if entry["model"] in PYTORCH_ONLY else ["*.bin", "*.pt"])
    fetch(entry["model"], entry["revision"], ignore_patterns=skipped)
    if "code" in entry:
        fetch(entry["code"]["repository"], entry["code"]["revision"], allow_patterns=["*.py", "*.json"])
    retried(lambda: SparseTextEmbedding("Qdrant/bm25", cache_dir=f"{os.environ['HF_HOME']}/fastembed"))


if __name__ == "__main__":
    main()
