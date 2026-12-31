"""The component's settings (ADR-016 §3.8): environment variables, each with a flag of the same
name — but for tokens and keys, which a flag would show in the process list and the shell's
history. A token is read from its variable, or from a file its ``_FILE`` variable names.

#431 maps the cascade's ``memory.*`` keys onto these; until then they are the whole configuration.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

from .embedders import MODELS, external_id, local_id
from .sources import cortex_home
from .transport import address, header_secret

DEFAULT_MODEL = "ibm-granite/granite-embedding-97m-multilingual-r2"
DEFAULT_WINDOW = 512
#: Hybrid is on (docs/memory/bench.md): the default model passes the bench's gate only with BM25,
#: and its French stemmer measured best. ``off`` searches the dense vectors alone.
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
    ("embedder_query_prefix", "CORTEX_MEMORY_EMBEDDER_QUERY_PREFIX", "--embedder-query-prefix", "what the external embedder's model reads before a question"),
    ("embedder_document_prefix", "CORTEX_MEMORY_EMBEDDER_DOCUMENT_PREFIX", "--embedder-document-prefix", "what the external embedder's model reads before a document"),
    ("embedder_timeout", "CORTEX_MEMORY_EMBEDDER_TIMEOUT", "--embedder-timeout", "seconds the external embedder has to answer a request (default: 60)"),
    ("embedder_key_env", "CORTEX_MEMORY_EMBEDDER_KEY_ENV", "--embedder-key-env", "the variable holding the external embedder's key"),
    ("embedder_key_file", "CORTEX_MEMORY_EMBEDDER_KEY_FILE", "--embedder-key-file", "the file holding it, in place of the variable"),
    ("source_models", "CORTEX_MEMORY_SOURCE_MODELS", "--source-models", "on a server, the file that gives a source its model"),
    ("sparse", "CORTEX_MEMORY_SPARSE", "--sparse", "hybrid search: bm25-fr (the default), bm25-en, or off"),
    ("models", "CORTEX_MEMORY_MODELS", "--models", "a folder of models, for a machine with no network"),
    ("qdrant_url", "CORTEX_MEMORY_QDRANT_URL", "--qdrant-url", "a qdrant server behind the service"),
    ("qdrant_key_env", "CORTEX_MEMORY_QDRANT_KEY_ENV", "--qdrant-key-env", "the variable holding the qdrant server's key"),
)
EMBEDDER_SETTINGS = ("embedder", "embedder_url", "embedder_model", "embedder_window", "embedder_query_prefix",
                     "embedder_document_prefix", "embedder_timeout", "embedder_key_env", "embedder_key_file", "sparse")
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
    embedder_query_prefix: str = ""
    embedder_document_prefix: str = ""
    embedder_timeout: float = 60.0
    embedder_key_env: str = ""
    embedder_key_file: str = ""
    source_models: str = ""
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
    return _secret_file(path, f"{name}_FILE") if path else _header(value, name)


def _header(value: str, where: str) -> str:
    try:
        return header_secret(value, where)
    except ValueError as error:
        raise SettingsError(str(error)) from None


def _secret_file(path: str, name: str) -> str:
    """The token or the key held by the file that ``name`` names."""
    try:
        value = Path(path).read_text(encoding="utf-8").strip()
    except OSError as error:
        raise SettingsError(f"{name} names {path}, which cannot be read: {error.strerror}") from None
    except UnicodeDecodeError:
        raise SettingsError(f"{name} names {path}, which holds no text") from None
    if not value:
        raise SettingsError(f"{name} names {path}, which is empty")
    return _header(value, f"{path}, which {name} names,")


def _address(raw: Mapping[str, object], attr: str, env: str) -> str:
    try:
        return address(str(raw[attr]), env) if raw.get(attr) else ""
    except ValueError as error:
        raise SettingsError(f"{error}: a key has its own variable") from None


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
    # Absolute: the service runs in its data folder, not in the command's.
    home = (Path(str(raw["home"])) if "home" in raw else cortex_home(environ) / "memory").absolute()
    models, key_file, source_models = (str(Path(str(raw[name])).absolute()) if raw.get(name) else ""
                                       for name in ("models", "embedder_key_file", "source_models"))
    if key_file and raw.get("embedder_key_env"):
        raise SettingsError("CORTEX_MEMORY_EMBEDDER_KEY_ENV and CORTEX_MEMORY_EMBEDDER_KEY_FILE are both set: keep one")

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
    timeout = raw.get("embedder_timeout", 60.0)
    try:
        timeout = float(timeout)
    except (TypeError, ValueError):
        raise SettingsError(f"CORTEX_MEMORY_EMBEDDER_TIMEOUT is a number of seconds, not {timeout!r}") from None
    if not 0 < timeout < float("inf"):
        raise SettingsError(f"CORTEX_MEMORY_EMBEDDER_TIMEOUT is a positive number of seconds, not {timeout:g}")
    testing = bool(environ.get("CORTEX_MEMORY_TESTING"))
    embedder = str(raw.get("embedder", "local"))
    if embedder not in EMBEDDERS and not (testing and embedder == TESTING_EMBEDDER):
        raise SettingsError(f"CORTEX_MEMORY_EMBEDDER is local or openai-compatible, not {embedder!r}")
    sparse = str(raw.get("sparse", DEFAULT_SPARSE))
    if sparse not in SPARSE_CHOICES:
        raise SettingsError(f"CORTEX_MEMORY_SPARSE is bm25-fr, bm25-en or off, not {sparse!r}")
    url = _address(raw, "url", "CORTEX_MEMORY_URL")
    if url and not url.startswith(("http://", "https://")):
        raise SettingsError(f"CORTEX_MEMORY_URL is http(s)://host[:port], not {url!r}")
    return Settings(
        home=home, docs=listed("docs"), sources=listed("sources") or [], ref=str(raw.get("ref", "")),
        url=url, embedder=embedder, embedder_url=_address(raw, "embedder_url", "CORTEX_MEMORY_EMBEDDER_URL"),
        embedder_model=str(raw.get("embedder_model", "")), embedder_window=window,
        embedder_query_prefix=str(raw.get("embedder_query_prefix", "")),
        embedder_document_prefix=str(raw.get("embedder_document_prefix", "")), embedder_timeout=timeout,
        embedder_key_env=str(raw.get("embedder_key_env", "")), embedder_key_file=key_file, source_models=source_models,
        sparse=sparse,
        models=models, qdrant_url=_address(raw, "qdrant_url", "CORTEX_MEMORY_QDRANT_URL"),
        qdrant_key_env=str(raw.get("qdrant_key_env", "")),
        token=secret(environ, "CORTEX_MEMORY_TOKEN"), index_token=secret(environ, "CORTEX_MEMORY_INDEX_TOKEN"),
        testing=testing, explicit=explicit,
    )


def client_embedder_settings(settings: Settings) -> Sequence[str]:
    """The embedder settings a client of a server sets: refused, since the server's model is the one."""
    names = {attr: env for attr, env, _, _ in SETTINGS}
    return [names[a] for a in EMBEDDER_SETTINGS if a in settings.explicit]


def shared_settings(settings: Settings) -> Dict[str, str]:
    """What every model of a service shares: the service records it, and a later command compares its own."""
    return {attr: str(getattr(settings, attr) or "") for attr in ("sparse", "qdrant_url")}


# -- the models --------------------------------------------------------------------------------

@dataclass(frozen=True)
class ModelSettings:
    """All that loading a model takes, as a call carries it (§9, 2026-12-29). The key stays in memory: it
    is in no file, no log and no answer."""
    embedder: str = "local"
    model: str = DEFAULT_MODEL
    window: int = DEFAULT_WINDOW
    url: str = ""
    query_prefix: str = ""
    document_prefix: str = ""
    timeout: float = 60.0
    key: str = field(default="", repr=False)

    @property
    def id(self) -> str:
        """The model's id, as its embedder gives it: known before it loads."""
        if self.embedder == TESTING_EMBEDDER:
            return f"test:hashed-trigrams-64-w{self.window}"
        if self.embedder == "local":
            return local_id(self.model, self.window)
        return external_id(self.url, self.model, self.window, self.document_prefix)


def model_settings(raw: Any, *, testing: bool = False, what: str = "`model`") -> ModelSettings:
    """The model that a call, a file or the settings name, checked, a default given by its name being
    the default. No message shows a value that may be the key."""
    if not isinstance(raw, Mapping):
        raise SettingsError(f"{what} is an object")
    kinds = {"embedder": str, "model": str, "window": int, "url": str, "query_prefix": str, "document_prefix": str,
             "timeout": (int, float), "key": str}
    for name, value in raw.items():
        if name not in kinds:
            raise SettingsError(f"{what} takes {', '.join(kinds)}, not {name!r}")
        if not isinstance(value, kinds[name]) or isinstance(value, bool):
            raise SettingsError(f"{what}: `{name}` is a {'number' if name in ('window', 'timeout') else 'string'}")
    embedder, model, window = raw.get("embedder") or "local", raw.get("model", ""), raw.get("window", 0)
    if window < 0:
        raise SettingsError(f"{what}: `window` is a positive number of tokens")
    if embedder == TESTING_EMBEDDER and testing:
        return ModelSettings(embedder, "", window or 128)
    if embedder == "local":
        model = model or DEFAULT_MODEL
        return ModelSettings(embedder, model, window or (MODELS[model].trained if model in MODELS else 0))
    if embedder != "openai-compatible":
        raise SettingsError(f"{what}: `embedder` is local or openai-compatible, not {embedder!r}")
    if not raw.get("url") or not model:
        raise SettingsError("the openai-compatible embedder needs its address and its model: CORTEX_MEMORY_EMBEDDER_URL "
                            "and CORTEX_MEMORY_EMBEDDER_MODEL")
    try:
        url = address(raw["url"], f"{what}: `url`")
    except ValueError as error:
        raise SettingsError(f"{error}: a key has its own variable") from None
    timeout = float(raw.get("timeout") or 60.0)
    if not 0 < timeout < float("inf"):
        raise SettingsError(f"{what}: `timeout` is a positive number of seconds")
    return ModelSettings(embedder, model, window or DEFAULT_WINDOW, url, raw.get("query_prefix", ""),
                         raw.get("document_prefix", ""), timeout, _header(raw.get("key", ""), f"{what}: `key`"))


def model_of(settings: Settings, environ: Mapping[str, str] = os.environ) -> ModelSettings:
    """The model this machine's settings name, with its key: from its variable, or from its file."""
    key = ""
    if settings.embedder == "openai-compatible":
        name = settings.embedder_key_env
        key = _header(environ.get(name, ""), f"${name}") if name else ""
        if name and not key:
            raise SettingsError(f"the external embedder's key is read from ${name}, which is not set")
        if settings.embedder_key_file:
            key = _secret_file(settings.embedder_key_file, "CORTEX_MEMORY_EMBEDDER_KEY_FILE")
    return model_settings({
        "embedder": settings.embedder, "model": settings.embedder_model, "window": settings.embedder_window,
        "url": settings.embedder_url, "query_prefix": settings.embedder_query_prefix,
        "document_prefix": settings.embedder_document_prefix, "timeout": settings.embedder_timeout, "key": key},
        testing=settings.testing, what="the embedder")


def source_models(settings: Settings, environ: Mapping[str, str] = os.environ) -> Dict[str, ModelSettings]:
    """On a server, the sources that have a model of their own, as the file's ``[[model]]`` tables say."""
    path, found = settings.source_models, {}
    if not path:
        return found
    name = "CORTEX_MEMORY_SOURCE_MODELS"
    try:
        tables = tomllib.loads(Path(path).read_text(encoding="utf-8")).get("model")
    except OSError as error:
        raise SettingsError(f"{name} names {path}, which cannot be read: {error.strerror}") from None
    except (ValueError, RecursionError) as error:
        raise SettingsError(f"{name} names {path}, which is no TOML: {error}") from None
    if not isinstance(tables, list) or not all(isinstance(table, dict) for table in tables):
        raise SettingsError(f"{path}: each model is a [[model]] table, with its `sources`")
    for number, table in enumerate(tables, 1):
        what, sources = f"{path}, model {number}", table.pop("sources", None)
        if not isinstance(sources, list) or not sources or not all(isinstance(source, str) for source in sources):
            raise SettingsError(f"{what}: `sources` lists the ids of its sources")
        if "key" in table:
            raise SettingsError(f"{what}: a key is not written here: `key_env` names its variable, or `key_file` its file")
        variable, file = table.pop("key_env", ""), table.pop("key_file", "")
        if variable and file or not isinstance(variable, str) or not isinstance(file, str):
            raise SettingsError(f"{what}: `key_env` names a variable, or `key_file` a file, and not both")
        if variable and not environ.get(variable):
            raise SettingsError(f"{what}: its key is read from ${variable}, which is not set")
        if variable or file:
            table["key"] = _header(environ[variable], f"${variable}") if variable else _secret_file(file, f"{what}: `key_file`")
        model = model_settings(table, testing=settings.testing, what=what)
        for source in sources:
            if source in found:
                raise SettingsError(f"{what}: {source} has a model already")
            found[source] = model
    return found


def with_home(settings: Settings, home: Path) -> Settings:
    return replace(settings, home=home)
