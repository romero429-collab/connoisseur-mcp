"""Pluggable vector embedding engines for Connoisseur AI V2 hybrid search.

Provides:
  - ``Embedder`` protocol
  - ``TfidfEmbedder`` (``tfidf-v1``): zero-download deterministic NumPy TF-IDF embedder
    using word unigrams, word bigrams, and character 3-5 n-grams projected into a fixed
    L2-normalized float32 vector space (default dim=384) with serializable IDF state.
  - ``OllamaEmbedder``: optional local Ollama ``nomic-embed-text`` adapter for Sprint 4.
"""

from __future__ import annotations

import hashlib
import math
import re
from collections import Counter
from collections.abc import Sequence
from typing import Any, Protocol, runtime_checkable

import numpy as np

_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "for",
        "from",
        "in",
        "into",
        "is",
        "it",
        "of",
        "on",
        "or",
        "place",
        "restaurant",
        "restaurants",
        "spot",
        "that",
        "the",
        "their",
        "this",
        "to",
        "with",
    }
)

_TOKEN_RE = re.compile(r"[a-z0-9]+")


@runtime_checkable
class Embedder(Protocol):
    """Protocol implemented by all Connoisseur AI vector embedders."""

    model_id: str
    dim: int

    def embed_texts(self, texts: Sequence[str]) -> np.ndarray:
        """Embed a sequence of texts into an L2-normalized float32 array of shape ``(N, dim)``."""
        ...

    def embed_query(self, text: str) -> np.ndarray:
        """Embed a single query string into an L2-normalized float32 vector of shape ``(dim,)``."""
        ...


def _extract_weighted_features(text: str) -> Counter[str]:
    """Extract weighted word unigrams, word bigrams, and character 3-5 n-grams.

    Word features carry higher base weight while character 3-5 n-grams bridge
    morphological paraphrases (e.g., 'theater' <-> 'theatrical', 'chefs' <-> 'chef',
    'cliffside' <-> 'cliffs').
    """
    lowered = text.lower()
    raw_words = _TOKEN_RE.findall(lowered)
    words = [w for w in raw_words if len(w) >= 2 and w not in _STOPWORDS]
    if not words:
        words = raw_words

    features: Counter[str] = Counter()

    # Word unigrams (weight 3.0)
    for w in words:
        features[f"w:{w}"] += 3.0

    # Word bigrams (weight 2.0)
    for i in range(len(words) - 1):
        features[f"b:{words[i]}_{words[i + 1]}"] += 2.0

    # Character 3-5 n-grams within each word (weight 0.55)
    for w in words:
        if len(w) < 3:
            continue
        padded = f"<{w}>"
        max_n = min(5, len(padded))
        for n in range(3, max_n + 1):
            for idx in range(len(padded) - n + 1):
                gram = padded[idx : idx + n]
                features[f"c{n}:{gram}"] += 0.55

    return features


def _hash_bucket_and_sign(feature: str, dim: int) -> tuple[int, float]:
    """Deterministically hash a feature token to ``(bucket_index, sign)`` via BLAKE2b."""
    digest = hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest()
    val = int.from_bytes(digest, "little")
    bucket = val % dim
    sign = 1.0 if ((val >> 32) & 1) == 0 else -1.0
    return bucket, sign


class TfidfEmbedder:
    """Zero-download deterministic NumPy TF-IDF embedder (``tfidf-v1``).

    Fits smoothed IDF weights over the indexed venue corpus and projects weighted
    word + char 3-5 n-gram features into a fixed-dimension L2-normalized float32 space
    using deterministic signed feature hashing (CountSketch). The fitted IDF dictionary
    is persisted in SQLite ``store_meta`` so query embeddings match stored blobs identically
    across process restarts.
    """

    model_id: str = "tfidf-v1"

    def __init__(
        self,
        dim: int = 384,
        idf: dict[str, float] | None = None,
        doc_count: int = 0,
    ) -> None:
        if dim < 32 or dim > 4096:
            raise ValueError("dim must be between 32 and 4096.")
        self.dim = int(dim)
        self._idf: dict[str, float] = dict(idf) if idf else {}
        self._doc_count: int = int(doc_count)

    @property
    def is_fitted(self) -> bool:
        return self._doc_count > 0 and bool(self._idf)

    def fit(self, corpus: Sequence[str]) -> TfidfEmbedder:
        """Fit smoothed IDF weights on ``corpus``."""
        n_docs = len(corpus)
        self._doc_count = n_docs
        if n_docs == 0:
            self._idf = {}
            return self

        df: Counter[str] = Counter()
        for doc in corpus:
            feats = _extract_weighted_features(doc)
            for feat in feats:
                df[feat] += 1

        self._idf = {
            feat: math.log((1.0 + n_docs) / (1.0 + count)) + 1.0
            for feat, count in df.items()
        }
        return self

    def _default_idf(self) -> float:
        if self._doc_count <= 0:
            return 1.0
        return math.log((1.0 + self._doc_count) / 1.0) + 1.0

    def _embed_single(self, text: str) -> np.ndarray:
        vec = np.zeros(self.dim, dtype=np.float32)
        if not text or not text.strip():
            return vec

        feats = _extract_weighted_features(text)
        if not feats:
            return vec

        default_idf = self._default_idf()
        use_fitted = bool(self._idf)

        for feat, raw_weight in feats.items():
            if use_fitted:
                idf_weight = self._idf.get(feat)
                if idf_weight is None:
                    # Unknown feature not present in corpus vocabulary; skip to keep
                    # cosine similarity cleanly aligned with indexed documents.
                    continue
            else:
                idf_weight = default_idf

            # Sublinear TF damping keeps long descriptions from dominating short queries
            tf_weight = 1.0 + math.log(raw_weight) if raw_weight > 1.0 else raw_weight
            weight = float(tf_weight * idf_weight)
            bucket, sign = _hash_bucket_and_sign(feat, self.dim)
            vec[bucket] += np.float32(sign * weight)

        norm = float(np.linalg.norm(vec))
        if norm > 1e-12:
            vec /= np.float32(norm)
        return vec

    def embed_texts(self, texts: Sequence[str]) -> np.ndarray:
        """Embed a sequence of documents into an L2-normalized ``(N, dim)`` float32 matrix."""
        if not texts:
            return np.zeros((0, self.dim), dtype=np.float32)
        rows = [self._embed_single(t) for t in texts]
        return np.vstack(rows).astype(np.float32, copy=False)

    def embed_query(self, text: str) -> np.ndarray:
        """Embed a query string into an L2-normalized ``(dim,)`` float32 vector."""
        return self._embed_single(text)

    def to_state(self) -> dict[str, Any]:
        """Serialize fitted vocabulary/IDF weights for persistence in SQLite ``store_meta``."""
        return {
            "model_id": self.model_id,
            "dim": self.dim,
            "doc_count": self._doc_count,
            "idf": self._idf,
        }

    @classmethod
    def from_state(cls, state: dict[str, Any]) -> TfidfEmbedder:
        """Restore a fitted ``TfidfEmbedder`` from persisted ``store_meta`` state."""
        return cls(
            dim=int(state.get("dim", 384)),
            idf={str(k): float(v) for k, v in dict(state.get("idf", {})).items()},
            doc_count=int(state.get("doc_count", 0)),
        )


class OllamaEmbedder:
    """Optional local Ollama embedding adapter (e.g., ``nomic-embed-text``) for Sprint 4."""

    def __init__(
        self,
        model: str = "nomic-embed-text",
        base_url: str = "http://localhost:11434",
        dim: int = 768,
        timeout_seconds: float = 15.0,
    ) -> None:
        from engine.guardrails import validate_provider_url

        self.model = model.strip() or "nomic-embed-text"
        self.model_id = f"ollama:{self.model}"
        self.base_url = validate_provider_url(base_url, allow_loopback=True).rstrip("/")
        self.dim = int(dim)
        self.timeout_seconds = float(timeout_seconds)

    def _call_ollama(self, text: str) -> np.ndarray:
        import httpx

        resp = httpx.post(
            f"{self.base_url}/api/embeddings",
            json={"model": self.model, "prompt": text},
            timeout=self.timeout_seconds,
            follow_redirects=False,
        )
        resp.raise_for_status()
        data = resp.json()
        emb = data.get("embedding")
        if not isinstance(emb, list) or not emb:
            raise RuntimeError("Ollama embeddings endpoint returned an empty vector.")
        vec = np.asarray(emb, dtype=np.float32)
        self.dim = int(vec.shape[0])
        norm = float(np.linalg.norm(vec))
        if norm > 1e-12:
            vec /= np.float32(norm)
        return vec

    def embed_texts(self, texts: Sequence[str]) -> np.ndarray:
        if not texts:
            return np.zeros((0, self.dim), dtype=np.float32)
        return np.vstack([self._call_ollama(t) for t in texts]).astype(np.float32, copy=False)

    def embed_query(self, text: str) -> np.ndarray:
        return self._call_ollama(text)
