"""
tests/test_embedding_config.py
The embedder settings in agent/retrieval.py: how EMBED_MODEL,
EMBED_MODEL_REVISION and EMBEDDING_CACHE_DIR are read, what reaches the ONNX
embedder (agent/onnx_embedder.py), and what goes into the embedding-cache key.

The settings are read when the module is imported, so each test executes a
fresh, private copy of agent/retrieval.py under exactly the environment it
needs. The shared agent.retrieval module that other tests use is never
touched, and OnnxEmbedder is replaced by a recorder: nothing is downloaded and
no model is loaded. tests/test_onnx_embedder.py runs the real model.
"""

from __future__ import annotations

import hashlib
import importlib.util
import itertools
from pathlib import Path

import pytest

RETRIEVAL_PY = Path(__file__).resolve().parent.parent / "agent" / "retrieval.py"

# Every variable agent/retrieval.py reads. Each test starts with all of them
# unset, because the process may already hold values that another module
# loaded from a developer's .env.
SETTINGS = (
    "EMBED_MODEL", "EMBED_TOKEN_LIMIT", "EMBED_MODEL_REVISION",
    "EMBEDDING_CACHE_DIR", "RETRIEVAL_MAX_DISTANCE",
    # No longer read; set in some tests to show it changes nothing.
    "EMBED_TRUST_REMOTE_CODE",
)

PINNED = "0123456789abcdef0123456789abcdef01234567"   # a made-up commit sha
CODE = "def paginate(items, size):\n    return items[:size]\n"

_module_ids = itertools.count()


@pytest.fixture
def load(monkeypatch):
    """load(error=None, **env) -> (module, calls).

    Imports a private copy of agent/retrieval.py with exactly `env` set among
    SETTINGS; OnnxEmbedder only appends (args, kwargs) to `calls` and returns
    a bare object, or raises `error` when given.
    """
    import agent.onnx_embedder as onnx_mod

    def _load(error: Exception | None = None, **env: str):
        for name in SETTINGS:
            monkeypatch.delenv(name, raising=False)
        for name, value in env.items():
            monkeypatch.setenv(name, value)

        spec = importlib.util.spec_from_file_location(
            f"_retrieval_under_test_{next(_module_ids)}", RETRIEVAL_PY)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        calls: list[tuple[tuple, dict]] = []

        def recording_embedder(*args, **kwargs):
            calls.append((args, kwargs))
            if error is not None:
                raise error
            return object()

        monkeypatch.setattr(onnx_mod, "OnnxEmbedder", recording_embedder)
        return module, calls

    return _load


# ── what reaches the embedder ────────────────────────────────────────────────

def test_default_load(load):
    module, calls = load()
    module.get_embedder()
    assert calls == [(("all-MiniLM-L6-v2",), {"revision": None})]


def test_model_and_revision_reach_the_embedder(load):
    module, calls = load(EMBED_MODEL="owner/code-model", EMBED_MODEL_REVISION=PINNED)
    module.get_embedder()
    assert calls == [(("owner/code-model",), {"revision": PINNED})]


def test_blank_revision_means_none(load):
    module, calls = load(EMBED_MODEL_REVISION="  ")
    module.get_embedder()
    assert calls[0][1] == {"revision": None}


def test_the_model_is_loaded_once(load):
    module, calls = load()
    first = module.get_embedder()
    assert module.get_embedder() is first
    assert len(calls) == 1


def test_a_failed_load_is_final_for_the_process(load):
    """index_repo embeds file by file; without this, every file would try to
    load (and download) the model again."""
    module, calls = load(error=RuntimeError("no ONNX export"))
    for _ in range(3):
        with pytest.raises(RuntimeError, match="failed to load embedding model 'all-MiniLM-L6-v2'"):
            module.get_embedder()
    assert len(calls) == 1


def test_remote_code_setting_is_gone(load):
    """ONNX runs no code from the model repository, so there is nothing to
    trust: the old setting neither exists nor changes the cache key."""
    module, calls = load(EMBED_TRUST_REMOTE_CODE="true")
    assert not hasattr(module, "EMBED_TRUST_REMOTE_CODE")
    module.get_embedder()
    assert calls == [(("all-MiniLM-L6-v2",), {"revision": None})]
    assert module.chunk_hash(CODE) == load()[0].chunk_hash(CODE)


# ── the embedding-cache key ──────────────────────────────────────────────────

def test_cache_key_is_unchanged_by_the_onnx_switch(load):
    """Existing caches stay valid: the default key is the one earlier versions
    wrote, sha1 of "<model>\\0<chunk text>". ONNX reproduces the PyTorch
    vectors (tests/test_onnx_embedder.py), so the backend is not in it."""
    module, _ = load()
    expected = hashlib.sha1(f"all-MiniLM-L6-v2\0{CODE}".encode()).hexdigest()
    assert module.chunk_hash(CODE) == expected


def test_cache_key_separates_models_and_revisions(load):
    keys = {
        "default": load()[0].chunk_hash(CODE),
        "pinned": load(EMBED_MODEL_REVISION=PINNED)[0].chunk_hash(CODE),
        "another pin": load(EMBED_MODEL_REVISION="f" * 40)[0].chunk_hash(CODE),
        "another model": load(EMBED_MODEL="owner/code-model")[0].chunk_hash(CODE),
    }
    assert len(set(keys.values())) == len(keys), keys


# ── EMBEDDING_CACHE_DIR ──────────────────────────────────────────────────────

def test_blank_embedding_cache_dir_means_the_default(load):
    """A blank EMBEDDING_CACHE_DIR — an `EMBEDDING_CACHE_DIR=` line in a .env
    given to `docker run --env-file`, or a compose file passing
    ${EMBEDDING_CACHE_DIR:-} — must not become Path(''), the working
    directory. (The shipped docker-compose.yml passes the worker image's cache
    directory instead; tests/test_compose_env.py checks that.)"""
    module, _ = load(EMBEDDING_CACHE_DIR="")
    assert module.CACHE_DIR == RETRIEVAL_PY.parent / ".embedding_cache"


def test_embedding_cache_dir_is_honoured(load, tmp_path):
    module, _ = load(EMBEDDING_CACHE_DIR=str(tmp_path / "vectors"))
    assert module.CACHE_DIR == tmp_path / "vectors"
