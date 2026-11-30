"""The component's settings (ADR-016 §3.8): environment variables, each with a flag of the same
name — but for tokens and keys, which a flag would show in the process list and the shell's
history. A token is read from its variable, or from a file its ``_FILE`` variable names.

#431 maps the cascade's ``memory.*`` keys onto these; until then they are the whole configuration.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import List, Mapping, Optional, Sequence

from .sources import cortex_home

DEFAULT_MODEL = "intfloat/multilingual-e5-large"
DEFAULT_WINDOW = 512
#: Hybrid's default awaits the maintainer's decision (docs/memory/bench.md): BM25 with its French
#: stemmer measured best. ``off`` searches the dense vectors alone.
DEFAULT_SPARSE = "bm25-fr"
SPARSE_CHOICES = {"bm25-fr": "french", "bm25-en": "english", "off": None}
EMBEDDERS = ("local", "openai-compatible")
#: A hashed, deterministic embedder for the component's own tests. Never offered to users: it is
#: refused unless CORTEX_MEMORY_TESTING is set.
TESTING_EMBEDDER = "testing"


class SettingsError(ValueError):
    """A setting that cannot be used, with what to do instead."""


#: Every setting: (attribute, environment variable, flag, help). The tokens and keys have no flag.
SETTINGS = (
    ("home", "CORTEX_MEMORY_HOME", "--home", "the data folder (default: memory/ in Cortex's store)"),
    ("docs", "CORTEX_MEMORY_DOCS", "--docs", "the docs roots, for a local index; several joined by the path separator"),
    ("sources", "CORTEX_MEMORY_SOURCES", "--source", "checkouts added to the project's sources; several joined by the path separator"),
    ("ref", "CORTEX_MEMORY_REF", "--ref", "on a server, the ref each source is held at (default: its remote's default branch)"),
    ("url", "CORTEX_MEMORY_URL", "--url", "a server: every command is its client, and nothing local starts"),
    ("embedder", "CORTEX_MEMORY_EMBEDDER", "--embedder", "local (the default) or openai-compatible"),
    ("embedder_url", "CORTEX_MEMORY_EMBEDDER_URL", "--embedder-url", "the external embedder's endpoint"),
    ("embedder_model", "CORTEX_MEMORY_EMBEDDER_MODEL", "--embedder-model", f"the model (local default: {DEFAULT_MODEL})"),
    ("embedder_window", "CORTEX_MEMORY_EMBEDDER_WINDOW", "--embedder-window", "the model's window in tokens"),
    ("embedder_key_env", "CORTEX_MEMORY_EMBEDDER_KEY_ENV", "--embedder-key-env", "the variable holding the external embedder's key"),
    ("sparse", "CORTEX_MEMORY_SPARSE", "--sparse", "hybrid search: bm25-fr (the default), bm25-en, or off"),
    ("models", "CORTEX_MEMORY_MODELS", "--models", "a folder of models, for a machine with no network"),
    ("qdrant_url", "CORTEX_MEMORY_QDRANT_URL", "--qdrant-url", "a qdrant server behind the service"),
    ("qdrant_key_env", "CORTEX_MEMORY_QDRANT_KEY_ENV", "--qdrant-key-env", "the variable holding the qdrant server's key"),
)
EMBEDDER_SETTINGS = ("embedder", "embedder_url", "embedder_model", "embedder_window", "embedder_key_env", "sparse")
SECRETS = ("CORTEX_MEMORY_TOKEN", "CORTEX_MEMORY_INDEX_TOKEN")


@dataclass(frozen=True)
class Settings:
    home: Path
    docs: Optional[List[str]] = None
    sources: List[str] = field(default_factory=list)
    ref: str = ""
    url: str = ""
    embedder: str = "local"
    embedder_url: str = ""
    embedder_model: str = ""
    embedder_window: int = 0
    embedder_key_env: str = ""
    sparse: str = DEFAULT_SPARSE
    models: str = ""
    qdrant_url: str = ""
    qdrant_key_env: str = ""
    token: str = ""                       # a server's read token
    index_token: str = ""                 # a server's index token
    testing: bool = False
    explicit: frozenset = frozenset()     # the settings given, by flag or variable

    @property
    def data(self) -> Path:
        return self.home

    @property
    def remote(self) -> bool:
        return bool(self.url)


def secret(environ: Mapping[str, str], name: str) -> str:
    """A token, from its variable or from the file its ``_FILE`` variable names."""
    value = environ.get(name, "")
    path = environ.get(f"{name}_FILE", "")
    if value and path:
        raise SettingsError(f"{name} and {name}_FILE are both set: keep one")
    if path:
        try:
            value = Path(path).read_text(encoding="utf-8").strip()
        except OSError as error:
            raise SettingsError(f"{name}_FILE names {path}, which cannot be read: {error.strerror}") from None
        if not value:
            raise SettingsError(f"{name}_FILE names {path}, which is empty")
    return value.strip()


def _paths(value: str) -> List[str]:
    return [p for p in value.split(os.pathsep) if p]


def load(environ: Mapping[str, str] = os.environ, flags: Optional[Mapping[str, object]] = None) -> Settings:
    """The settings: a flag wins over its variable."""
    flags = {k: v for k, v in (flags or {}).items() if v not in (None, "", [])}
    raw = {}
    for attr, env, _, _ in SETTINGS:
        if attr in flags:
            raw[attr] = flags[attr]
        elif environ.get(env):
            raw[attr] = environ[env]
    explicit = frozenset(raw)
    home = Path(str(raw["home"])) if "home" in raw else cortex_home(environ) / "memory"

    def listed(attr: str) -> Optional[List[str]]:
        value = raw.get(attr)
        if value is None:
            return None
        return list(value) if isinstance(value, (list, tuple)) else _paths(str(value))

    window = raw.get("embedder_window", 0)
    try:
        window = int(window)
    except (TypeError, ValueError):
        raise SettingsError(f"CORTEX_MEMORY_EMBEDDER_WINDOW is a number of tokens, not {window!r}") from None
    if window < 0:
        raise SettingsError(f"CORTEX_MEMORY_EMBEDDER_WINDOW is a positive number of tokens, not {window}")
    testing = bool(environ.get("CORTEX_MEMORY_TESTING"))
    embedder = str(raw.get("embedder", "local"))
    if embedder not in EMBEDDERS and not (testing and embedder == TESTING_EMBEDDER):
        raise SettingsError(f"CORTEX_MEMORY_EMBEDDER is local or openai-compatible, not {embedder!r}")
    sparse = str(raw.get("sparse", DEFAULT_SPARSE))
    if sparse not in SPARSE_CHOICES:
        raise SettingsError(f"CORTEX_MEMORY_SPARSE is bm25-fr, bm25-en or off, not {sparse!r}")
    url = str(raw.get("url", "")).rstrip("/")
    if url and not url.startswith(("http://", "https://")):
        raise SettingsError(f"CORTEX_MEMORY_URL is http(s)://host[:port], not {url!r}")
    return Settings(
        home=home, docs=listed("docs"), sources=listed("sources") or [], ref=str(raw.get("ref", "")),
        url=url, embedder=embedder, embedder_url=str(raw.get("embedder_url", "")),
        embedder_model=str(raw.get("embedder_model", "")), embedder_window=window,
        embedder_key_env=str(raw.get("embedder_key_env", "")), sparse=sparse,
        models=str(raw.get("models", "")), qdrant_url=str(raw.get("qdrant_url", "")),
        qdrant_key_env=str(raw.get("qdrant_key_env", "")),
        token=secret(environ, "CORTEX_MEMORY_TOKEN"), index_token=secret(environ, "CORTEX_MEMORY_INDEX_TOKEN"),
        testing=testing, explicit=explicit,
    )


def client_embedder_settings(settings: Settings) -> Sequence[str]:
    """The embedder settings a client of a server sets: refused, since the server's model is the one."""
    names = {attr: env for attr, env, _, _ in SETTINGS}
    return [names[a] for a in EMBEDDER_SETTINGS if a in settings.explicit]


def with_home(settings: Settings, home: Path) -> Settings:
    return replace(settings, home=home)
