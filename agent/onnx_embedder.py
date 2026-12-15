"""
agent/onnx_embedder.py
Sentence embeddings with ONNX Runtime instead of PyTorch.

Why: the worker used sentence-transformers, which loads PyTorch. On a 1 GB VM
that was most of the worker's peak memory (~700 MB during a run) and 2 GB of
its image. ONNX Runtime runs the same model (the ONNX export that
sentence-transformers' own Hugging Face repositories publish) in a fraction of
the memory, and is already installed: chromadb depends on it, as it does on
tokenizers and huggingface_hub.

What it reproduces from sentence-transformers, read from the model's own
repository files so another EMBED_MODEL works the same way:
  - the tokenizer (tokenizer.json), truncated at max_seq_length from
    sentence_bert_config.json (256 for all-MiniLM-L6-v2; the tokenizer file
    itself says 128, which sentence-transformers overrides)
  - the pooling layer (1_Pooling/config.json): mean, CLS, max or last token
  - the Normalize layer, when modules.json lists one
The vectors match sentence-transformers' to within float rounding
(tests/test_onnx_embedder.py checks recorded reference values).

Safety: an ONNX file is a computation graph, not code. Nothing from the model
repository is ever executed in this process, so models that ship their own
modelling code (which sentence-transformers could load only by running that
code) need no trust setting: either the repository publishes an ONNX export,
or it cannot be used here.
"""

from __future__ import annotations

import json
import logging
from typing import Sequence

import numpy as np

log = logging.getLogger(__name__)

ONNX_FILE = "onnx/model.onnx"
DEFAULT_MAX_SEQ_LENGTH = 256
# Small batches on purpose. A batch's working memory grows with its size times
# the padded length squared (attention), and on CPU larger batches are not
# faster. Measured on 64 chunks of 256 tokens with all-MiniLM-L6-v2: batch 32
# peaked at 617 MB in 3.0 s, batch 8 at 400 MB in 2.1 s, batch 4 at 301 MB in
# 1.9 s, with the model itself 250 MB of that.
BATCH_SIZE = 4


class EmbedderError(RuntimeError):
    """The model cannot be loaded or used."""


def repo_id(name: str) -> str:
    """'all-MiniLM-L6-v2' -> 'sentence-transformers/all-MiniLM-L6-v2', as
    sentence-transformers resolves bare names; 'owner/model' is kept."""
    return name if "/" in name else f"sentence-transformers/{name}"


class OnnxEmbedder:
    """`encode(text)` -> 1-D vector; `encode([texts])` -> 2-D array."""

    def __init__(self, name: str, revision: str | None = None):
        import onnxruntime as ort
        from tokenizers import Tokenizer

        self.repo = repo_id(name)
        self.revision = revision
        try:
            model_path = self._fetch(ONNX_FILE)
        except EmbedderError:
            raise EmbedderError(
                f"{self.repo} publishes no ONNX export ({ONNX_FILE}), which is "
                f"what IssueForge runs; choose a model whose repository has one "
                f"(most sentence-transformers models do)") from None
        self.tokenizer = Tokenizer.from_file(self._fetch("tokenizer.json"))
        self.max_seq_length = int(self._json("sentence_bert_config.json", {})
                                  .get("max_seq_length") or DEFAULT_MAX_SEQ_LENGTH)
        modules = self._json("modules.json", [])
        pooling_dir = next((m.get("path") for m in modules
                            if "Pooling" in str(m.get("type", ""))), "1_Pooling")
        self.pooling = _pooling_mode(self._json(f"{pooling_dir}/config.json", {}))
        self.normalize = any("Normalize" in str(m.get("type", "")) for m in modules)

        self.tokenizer.enable_truncation(max_length=self.max_seq_length)
        pad_token = self._pad_token()
        pad_id = self.tokenizer.token_to_id(pad_token)
        self.tokenizer.enable_padding(pad_id=pad_id if pad_id is not None else 0,
                                      pad_token=pad_token)

        opts = ort.SessionOptions()
        # Give memory back between batches instead of keeping a growing arena:
        # the worker shares a small VM with everything else.
        opts.enable_cpu_mem_arena = False
        opts.log_severity_level = 3
        self.session = ort.InferenceSession(model_path, sess_options=opts,
                                            providers=["CPUExecutionProvider"])
        self.input_names = {i.name for i in self.session.get_inputs()}
        outputs = [o.name for o in self.session.get_outputs()]
        self.output = "sentence_embedding" if "sentence_embedding" in outputs else outputs[0]
        log.info("embedder %s: ONNX, max %d tokens, %s pooling%s", self.repo,
                 self.max_seq_length, self.pooling, ", normalized" if self.normalize else "")

    # ── loading ──────────────────────────────────────────────────────────────

    def _fetch(self, filename: str) -> str:
        """Local path of one repository file: the Hugging Face cache first (the
        worker image has the default model baked in), the network otherwise."""
        from huggingface_hub import hf_hub_download
        last: Exception | None = None
        for local_only in (True, False):
            try:
                return hf_hub_download(self.repo, filename, revision=self.revision,
                                       local_files_only=local_only)
            except Exception as e:   # not cached / not in the repository / offline
                last = e
        raise EmbedderError(f"could not get {filename} from {self.repo}: {last}")

    def _json(self, filename: str, default):
        try:
            with open(self._fetch(filename), encoding="utf-8") as f:
                return json.load(f)
        except (EmbedderError, OSError, ValueError):
            return default

    def _pad_token(self) -> str:
        pad = self._json("tokenizer_config.json", {}).get("pad_token")
        if isinstance(pad, dict):
            pad = pad.get("content")
        return pad if isinstance(pad, str) and pad else "[PAD]"

    # ── encoding ─────────────────────────────────────────────────────────────

    def encode(self, texts: str | Sequence[str]) -> np.ndarray:
        single = isinstance(texts, str)
        items = [texts] if single else list(texts)
        if not items:
            return np.zeros((0, 0), dtype=np.float32)
        out = np.concatenate([self._encode_batch(items[i:i + BATCH_SIZE])
                              for i in range(0, len(items), BATCH_SIZE)])
        return out[0] if single else out

    def _encode_batch(self, batch: list[str]) -> np.ndarray:
        enc = self.tokenizer.encode_batch(batch)
        ids = np.array([e.ids for e in enc], dtype=np.int64)
        mask = np.array([e.attention_mask for e in enc], dtype=np.int64)
        feed = {"input_ids": ids, "attention_mask": mask}
        if "token_type_ids" in self.input_names:
            feed["token_type_ids"] = np.array([e.type_ids for e in enc], dtype=np.int64)
        feed = {k: v for k, v in feed.items() if k in self.input_names}
        hidden = self.session.run([self.output], feed)[0]
        vec = hidden if hidden.ndim == 2 else _pool(hidden, mask, self.pooling)
        if self.normalize:
            vec = vec / np.clip(np.linalg.norm(vec, axis=1, keepdims=True), 1e-12, None)
        return vec.astype(np.float32)


def _pooling_mode(cfg: dict) -> str:
    for key, mode in (("pooling_mode_cls_token", "cls"), ("pooling_mode_max_tokens", "max"),
                      ("pooling_mode_lasttoken", "last"), ("pooling_mode_mean_tokens", "mean")):
        if cfg.get(key):
            return mode
    return "mean"


def _pool(hidden: np.ndarray, mask: np.ndarray, mode: str) -> np.ndarray:
    m = mask[..., None].astype(hidden.dtype)
    if mode == "cls":
        return hidden[:, 0]
    if mode == "max":
        return np.where(m > 0, hidden, -1e9).max(axis=1)
    if mode == "last":
        last = np.maximum(mask.sum(axis=1) - 1, 0)
        return hidden[np.arange(hidden.shape[0]), last]
    return (hidden * m).sum(axis=1) / np.clip(m.sum(axis=1), 1e-9, None)
