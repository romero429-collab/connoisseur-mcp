"""Pluggable restaurant catalog dataset loader with Zero-Trust Security Guardrails."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

PROJECT_ROOT: Path = Path(__file__).resolve().parent
ALLOWED_DATA_DIR: Path = (PROJECT_ROOT / "data").resolve()
MAX_FILE_SIZE_BYTES: int = 5 * 1024 * 1024  # 5 MB read-only hard cap
MAX_QUERY_LENGTH: int = 500

CULINARY_MAP_FILENAME = "california_culinary_map.txt"
RESTAURANTS_FILENAME = "restaurants.json"
REVIEWS_FILENAME = "augmented_reviews.json"

_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "at",
        "by",
        "for",
        "from",
        "in",
        "into",
        "of",
        "on",
        "or",
        "place",
        "restaurant",
        "restaurants",
        "spot",
        "the",
        "to",
        "vibe",
        "vibes",
        "with",
    }
)


def get_data_dir(override_dir: str | Path | None = None) -> Path:
    """Resolve the active catalog data directory strictly contained inside PROJECT_ROOT.

    Precedence: explicit ``override_dir`` -> ``DATA_DIR`` environment variable ->
    default ``data/`` directory under ``PROJECT_ROOT``. Raises ``ValueError`` if the
    resolved directory escapes ``PROJECT_ROOT`` or does not exist.
    """
    raw_dir: str | Path | None = override_dir
    if raw_dir is None:
        env_dir = os.environ.get("DATA_DIR", "").strip()
        raw_dir = env_dir if env_dir else ALLOWED_DATA_DIR

    raw_str = str(raw_dir)
    if "\x00" in raw_str:
        raise ValueError("Invalid DATA_DIR: null byte detected.")

    candidate = Path(raw_str)
    if not candidate.is_absolute():
        candidate = PROJECT_ROOT / candidate

    resolved = candidate.resolve(strict=False)
    if not resolved.is_relative_to(PROJECT_ROOT):
        raise ValueError(
            "DATA_DIR containment violation: data directory must reside within project root."
        )
    if not resolved.exists() or not resolved.is_dir():
        raise ValueError("Configured data directory does not exist or is not a directory.")

    return resolved


def safe_resolve_path(filename: str, data_dir: str | Path | None = None) -> Path:
    """Resolve a catalog filename strictly within the permitted data directory.

    Rejects null bytes, parent traversal (``..``), UNC/absolute paths, drive-letter
    escapes, symlinks escaping ``data_dir``, missing files, non-regular files, and
    files exceeding ``MAX_FILE_SIZE_BYTES``.
    """
    if not isinstance(filename, str) or not filename.strip():
        raise ValueError("Filename must be a non-empty string.")
    if "\x00" in filename:
        raise ValueError("Invalid filename: null byte detected.")

    if filename.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", filename):
        raise ValueError("Invalid filename: absolute, drive, or UNC paths are forbidden.")

    raw_parts = re.split(r"[/\\]+", filename)
    if any(part == ".." for part in raw_parts):
        raise ValueError("Invalid filename: path traversal ('..') is forbidden.")

    candidate_rel = Path(filename)
    if candidate_rel.is_absolute():
        raise ValueError("Invalid filename: absolute paths are forbidden.")

    resolved_data_dir = get_data_dir(data_dir)
    candidate_full = resolved_data_dir / candidate_rel

    try:
        resolved = candidate_full.resolve(strict=True)
    except FileNotFoundError as exc:
        raise FileNotFoundError(f"Requested data file was not found: {filename}") from exc

    if not resolved.is_relative_to(resolved_data_dir):
        raise ValueError("Path containment violation: resolved path escapes data directory.")
    if not resolved.is_file():
        raise ValueError("Requested path is not a regular file.")

    file_size = resolved.stat().st_size
    if file_size > MAX_FILE_SIZE_BYTES:
        raise ValueError(
            f"Data file exceeds maximum allowed size ({MAX_FILE_SIZE_BYTES} bytes)."
        )

    return resolved


def read_text_safe(filename: str, data_dir: str | Path | None = None) -> str:
    """Read a UTF-8 text file safely under Zero-Trust path containment and size guards."""
    resolved = safe_resolve_path(filename, data_dir=data_dir)
    with resolved.open("r", encoding="utf-8") as fh:
        content = fh.read(MAX_FILE_SIZE_BYTES + 1)
    if len(content.encode("utf-8")) > MAX_FILE_SIZE_BYTES:
        raise ValueError("Data file content exceeds maximum allowed size.")
    return content


def read_json_safe(filename: str, data_dir: str | Path | None = None) -> Any:
    """Read and parse a UTF-8 JSON catalog file safely."""
    raw = read_text_safe(filename, data_dir=data_dir)
    return json.loads(raw)


def normalize_name(text: str) -> str:
    """Normalize venue names and filter terms for case- and punctuation-insensitive lookup."""
    lowered = text.strip().lower()
    cleaned = re.sub(r"[^a-z0-9]+", " ", lowered)
    return re.sub(r"\s+", " ", cleaned).strip()


def _normalize_compact(text: str) -> str:
    """Remove all non-alphanumeric characters for compact matching (e.g. 'single thread' == 'singlethread')."""
    return re.sub(r"[^a-z0-9]+", "", text.strip().lower())


def validate_query(query: str, field_name: str = "query") -> str:
    """Validate required tool string inputs for type, emptiness, and maximum length."""
    if not isinstance(query, str):
        raise ValueError(f"{field_name} must be a string.")
    stripped = query.strip()
    if not stripped:
        raise ValueError(f"{field_name} cannot be empty.")
    if len(stripped) > MAX_QUERY_LENGTH:
        raise ValueError(
            f"{field_name} exceeds maximum allowed length of {MAX_QUERY_LENGTH} characters."
        )
    return stripped


def _validate_optional_filter(value: str, field_name: str) -> str:
    """Validate an optional string filter parameter."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string.")
    stripped = value.strip()
    if len(stripped) > MAX_QUERY_LENGTH:
        raise ValueError(
            f"{field_name} exceeds maximum allowed length of {MAX_QUERY_LENGTH} characters."
        )
    return stripped


def load_culinary_map_text(data_dir: str | Path | None = None) -> str:
    """Load the raw culinary guide narrative text."""
    return read_text_safe(CULINARY_MAP_FILENAME, data_dir=data_dir)


def parse_culinary_map_sections(raw_text: str) -> dict[str, str]:
    """Parse ``=== Restaurant Name (...) ===`` sections from the narrative guide.

    Returns a dictionary mapping normalized restaurant name to section narrative body.
    """
    sections: dict[str, str] = {}
    header_pattern = re.compile(r"^===\s+([^=\r\n]+?)\s+===\s*$", re.MULTILINE)
    matches = list(header_pattern.finditer(raw_text))

    for idx, match in enumerate(matches):
        header_title = match.group(1).strip()
        name_only = re.sub(r"\s*\([^)]*\)\s*$", "", header_title).strip()
        body_start = match.end()
        body_end = matches[idx + 1].start() if idx + 1 < len(matches) else len(raw_text)
        body = raw_text[body_start:body_end].strip()
        if name_only and body:
            sections[normalize_name(name_only)] = body
            sections[_normalize_compact(name_only)] = body

    return sections


def _normalize_restaurant_record(record: dict[str, Any], fallback_name: str = "") -> dict[str, Any]:
    """Normalize a single restaurant record into a consistent canonical schema."""
    name = str(record.get("name") or record.get("restaurant_name") or fallback_name).strip()
    raw_vibes = record.get("vibes", [])
    if isinstance(raw_vibes, str):
        vibes = [v.strip() for v in raw_vibes.split(",") if v.strip()]
    elif isinstance(raw_vibes, list):
        vibes = [str(v).strip() for v in raw_vibes if str(v).strip()]
    else:
        vibes = []

    raw_dishes = record.get("signature_dishes", [])
    if isinstance(raw_dishes, str):
        dishes = [d.strip() for d in raw_dishes.split(",") if d.strip()]
    elif isinstance(raw_dishes, list):
        dishes = [str(d).strip() for d in raw_dishes if str(d).strip()]
    else:
        dishes = []

    normalized: dict[str, Any] = {
        "name": name,
        "city": str(record.get("city", "")).strip(),
        "region": str(record.get("region", "")).strip(),
        "cuisine": str(record.get("cuisine", "")).strip(),
        "price_tier": str(record.get("price_tier", "")).strip(),
        "vibes": vibes,
        "signature_dishes": dishes,
        "hours": str(record.get("hours", "")).strip(),
        "description": str(record.get("description", "")).strip(),
    }
    # Preserve custom hospitality metadata fields (e.g. reservation_url, dietary_options)
    for key, val in record.items():
        if key not in normalized and key != "restaurant_name":
            normalized[key] = val
    return normalized


def load_restaurants(data_dir: str | Path | None = None) -> list[dict[str, Any]]:
    """Load and normalize ``restaurants.json`` supporting list-based and dict-keyed schemas."""
    payload = read_json_safe(RESTAURANTS_FILENAME, data_dir=data_dir)
    records: list[dict[str, Any]] = []

    if isinstance(payload, list):
        for item in payload:
            if isinstance(item, dict):
                records.append(_normalize_restaurant_record(item))
    elif isinstance(payload, dict):
        if isinstance(payload.get("restaurants"), list):
            for item in payload["restaurants"]:
                if isinstance(item, dict):
                    records.append(_normalize_restaurant_record(item))
        else:
            for key, value in payload.items():
                if isinstance(value, dict):
                    records.append(_normalize_restaurant_record(value, fallback_name=str(key)))
    else:
        raise ValueError("restaurants.json must contain a JSON list or object.")

    return [r for r in records if r["name"]]


def _normalize_review_record(record: dict[str, Any], fallback_name: str = "") -> dict[str, Any]:
    """Normalize a single curated review record into a consistent canonical schema."""
    restaurant_name = str(
        record.get("restaurant_name") or record.get("name") or fallback_name
    ).strip()

    def _to_list(val: Any) -> list[str]:
        if isinstance(val, list):
            return [str(x).strip() for x in val if str(x).strip()]
        if isinstance(val, str) and val.strip():
            return [val.strip()]
        return []

    normalized: dict[str, Any] = {
        "restaurant_name": restaurant_name,
        "rating": record.get("rating"),
        "critic_summary": str(record.get("critic_summary", "")).strip(),
        "atmosphere_notes": str(record.get("atmosphere_notes", "")).strip(),
        "must_order": _to_list(record.get("must_order", [])),
        "best_for": _to_list(record.get("best_for", [])),
        "augmented_insights": str(record.get("augmented_insights", "")).strip(),
        "diner_highlights": _to_list(record.get("diner_highlights", [])),
    }
    for key, val in record.items():
        if key not in normalized and key != "name":
            normalized[key] = val
    return normalized


def load_reviews(data_dir: str | Path | None = None) -> list[dict[str, Any]]:
    """Load and normalize ``augmented_reviews.json`` supporting list-based and dict-keyed schemas."""
    payload = read_json_safe(REVIEWS_FILENAME, data_dir=data_dir)
    records: list[dict[str, Any]] = []

    if isinstance(payload, list):
        for item in payload:
            if isinstance(item, dict):
                records.append(_normalize_review_record(item))
    elif isinstance(payload, dict):
        if isinstance(payload.get("reviews"), list):
            for item in payload["reviews"]:
                if isinstance(item, dict):
                    records.append(_normalize_review_record(item))
        elif isinstance(payload.get("augmented_reviews"), list):
            for item in payload["augmented_reviews"]:
                if isinstance(item, dict):
                    records.append(_normalize_review_record(item))
        else:
            for key, value in payload.items():
                if isinstance(value, dict):
                    records.append(_normalize_review_record(value, fallback_name=str(key)))
    else:
        raise ValueError("augmented_reviews.json must contain a JSON list or object.")

    return [r for r in records if r["restaurant_name"]]


def _match_ranked_records(
    query: str,
    records: list[dict[str, Any]],
    name_field: str,
) -> tuple[str | None, list[dict[str, Any]]]:
    """Rank records using exact > prefix > substring matching on normalized names."""
    norm_q = normalize_name(query)
    compact_q = _normalize_compact(query)
    if not norm_q and not compact_q:
        return None, []

    exact: list[dict[str, Any]] = []
    prefix: list[dict[str, Any]] = []
    substring: list[dict[str, Any]] = []

    for rec in records:
        rec_name = str(rec.get(name_field, ""))
        norm_name = normalize_name(rec_name)
        compact_name = _normalize_compact(rec_name)

        if norm_q == norm_name or (compact_q and compact_q == compact_name):
            exact.append(rec)
        elif norm_name.startswith(norm_q) or (compact_q and compact_name.startswith(compact_q)):
            prefix.append(rec)
        elif (
            norm_q in norm_name
            or (compact_q and compact_q in compact_name)
            or (len(norm_name) >= 3 and norm_name in norm_q)
        ):
            substring.append(rec)

    if exact:
        return "exact", exact
    if prefix:
        return "partial", prefix + substring
    if substring:
        return "partial", substring
    return None, []


def _tokenize_vibe(vibe_query: str) -> tuple[str, list[str]]:
    """Extract normalized phrase and deduplicated meaningful tokens from a vibe query."""
    norm_phrase = normalize_name(vibe_query)
    raw_tokens = norm_phrase.split()
    filtered = [t for t in raw_tokens if len(t) >= 2 and t not in _STOPWORDS]
    tokens = filtered if filtered else raw_tokens
    deduped = list(dict.fromkeys(tokens))
    return norm_phrase, deduped


def _extract_narrative_excerpt(
    section_text: str, description: str, terms: list[str], max_chars: int = 260
) -> str:
    """Extract the most relevant narrative sentence(s) from the culinary guide section."""
    source = section_text.strip() if section_text.strip() else description.strip()
    if not source:
        return ""

    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", source) if s.strip()]
    if not sentences:
        return source[:max_chars]

    scored_sentences: list[tuple[int, int, str]] = []
    for idx, sent in enumerate(sentences):
        sent_lower = sent.lower()
        hits = sum(1 for t in terms if t in sent_lower)
        scored_sentences.append((hits, -idx, sent))

    scored_sentences.sort(reverse=True)
    best_hits, _, best_sent = scored_sentences[0]
    if best_hits == 0:
        excerpt = sentences[0]
    else:
        excerpt = best_sent
        if len(scored_sentences) > 1 and scored_sentences[1][0] > 0:
            candidate = f"{best_sent} {scored_sentences[1][2]}"
            if len(candidate) <= max_chars:
                excerpt = candidate

    if len(excerpt) > max_chars:
        return excerpt[: max_chars - 3].rstrip() + "..."
    return excerpt
