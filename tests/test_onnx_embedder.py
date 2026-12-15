"""
tests/test_onnx_embedder.py
agent/onnx_embedder.py: the ONNX Runtime embedder that replaced
sentence-transformers (and with it PyTorch) in the worker.

The real-model tests run the default model from the Hugging Face cache, where
the worker image puts it at build time, with the network blocked. Their
reference values were produced by sentence-transformers 5.6.0 with PyTorch on
the same texts, before the switch: the vectors must stay the ones the old
backend produced, or every cached vector and every measured retrieval result
would silently change meaning. Without the cached model they are skipped.
"""

from __future__ import annotations

import socket

import numpy as np
import pytest

from agent import onnx_embedder as oe

TEXTS = [
    "def paginate(items, size):\n    return items[:size]\n",
    "class Cart:\n    def total(self):\n        return sum(l.price * l.qty for l in self.lines)\n",
    "Product search crashes when there are fewer than 10 results",
]
# First six dimensions of each text's vector from
# SentenceTransformer("sentence-transformers/all-MiniLM-L6-v2").encode(TEXTS).
REFERENCE = [
    [0.01488, 0.070373, -0.016123, -0.012879, -0.01064, 0.004786],
    [-0.024891, 0.043634, -0.009827, 0.030998, -0.102781, -0.036647],
    [0.056174, -0.044267, 0.050386, -0.034141, 0.019912, 0.079526],
]


@pytest.fixture
def no_network(monkeypatch):
    attempts = []

    def refuse(*args, **kwargs):
        attempts.append(args)
        raise OSError("network access is blocked in this test")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    return attempts


@pytest.fixture(scope="module")
def minilm():
    from huggingface_hub import try_to_load_from_cache
    cached = try_to_load_from_cache("sentence-transformers/all-MiniLM-L6-v2", oe.ONNX_FILE)
    if not isinstance(cached, str):
        pytest.skip("the default model is not in the Hugging Face cache (the worker image has it)")
    return oe.OnnxEmbedder("all-MiniLM-L6-v2")


def test_vectors_match_the_pytorch_model(minilm, no_network):
    vecs = minilm.encode(TEXTS)
    assert vecs.shape == (3, 384) and vecs.dtype == np.float32
    np.testing.assert_allclose(vecs[:, :6], np.array(REFERENCE), atol=2e-5)
    assert no_network == []


def test_vectors_are_normalized(minilm):
    np.testing.assert_allclose(np.linalg.norm(minilm.encode(TEXTS), axis=1), 1.0, atol=1e-5)


def test_reads_the_settings_sentence_transformers_used(minilm):
    assert minilm.max_seq_length == 256          # not the tokenizer file's 128
    assert minilm.pooling == "mean" and minilm.normalize


def test_one_text_gives_one_vector_and_batches_agree(minilm):
    one = minilm.encode(TEXTS[0])
    assert one.shape == (384,)
    np.testing.assert_allclose(one, minilm.encode(TEXTS)[0], atol=1e-5)
    many = minilm.encode(TEXTS * 15)               # more than one batch, with padding
    np.testing.assert_allclose(many[-1], minilm.encode(TEXTS[2]), atol=1e-5)


def test_text_past_the_window_is_truncated(minilm):
    long = "def f():\n" + "    value = compute(alpha, beta) + other\n" * 200
    np.testing.assert_allclose(minilm.encode(long), minilm.encode(long + "\nimport os\n" * 50),
                               atol=1e-6)


def test_empty_list(minilm):
    assert minilm.encode([]).shape[0] == 0


# ── without the model ────────────────────────────────────────────────────────

def test_bare_names_resolve_like_sentence_transformers():
    assert oe.repo_id("all-MiniLM-L6-v2") == "sentence-transformers/all-MiniLM-L6-v2"
    assert oe.repo_id("jinaai/jina-embeddings-v2-base-code") == "jinaai/jina-embeddings-v2-base-code"


def test_a_repository_without_an_onnx_export_is_refused(monkeypatch):
    import huggingface_hub

    def missing(repo, filename, **kw):
        raise FileNotFoundError(f"{repo} has no {filename}")

    monkeypatch.setattr(huggingface_hub, "hf_hub_download", missing)
    with pytest.raises(oe.EmbedderError, match="publishes no ONNX export"):
        oe.OnnxEmbedder("someone/pytorch-only-model")


@pytest.mark.parametrize("cfg, mode", [
    ({"pooling_mode_mean_tokens": True}, "mean"),
    ({"pooling_mode_cls_token": True, "pooling_mode_mean_tokens": False}, "cls"),
    ({"pooling_mode_max_tokens": True}, "max"),
    ({"pooling_mode_lasttoken": True}, "last"),
    ({}, "mean"),
])
def test_pooling_mode(cfg, mode):
    assert oe._pooling_mode(cfg) == mode


def test_pooling_ignores_padding():
    hidden = np.array([[[1.0, 2.0], [3.0, 4.0], [100.0, 100.0]]])   # last token is padding
    mask = np.array([[1, 1, 0]])
    np.testing.assert_allclose(oe._pool(hidden, mask, "mean"), [[2.0, 3.0]])
    np.testing.assert_allclose(oe._pool(hidden, mask, "max"), [[3.0, 4.0]])
    np.testing.assert_allclose(oe._pool(hidden, mask, "cls"), [[1.0, 2.0]])
    np.testing.assert_allclose(oe._pool(hidden, mask, "last"), [[3.0, 4.0]])
