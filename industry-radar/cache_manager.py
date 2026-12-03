import copy
import os
import json
import threading
import time
import hashlib
from functools import lru_cache

from json_io import (
    canonical_json as _canonical_json,
    locked_file as _locked_cache_file,
    write_json_atomic as _shared_write_json_atomic,
)
from url_identity import canonicalize_article_url

CACHE_FILE = os.path.abspath(
    os.environ.get(
        "RADAR_CACHE_FILE",
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "article_cache.json"),
    )
)
CACHE_TTL_DAYS = 30
SECONDS_IN_A_DAY = 86400

# Roughly one month of the current 300-article/day candidate volume.  The
# previous 1,000-entry cap retained only about three runs and defeated the
# content-hash cache on otherwise unchanged articles.
MAX_CACHE_ENTRIES = int(os.environ.get("RADAR_MAX_CACHE_ENTRIES", "10000"))
CACHE_SCHEMA_VERSION = 3
SEMANTIC_CACHE_SCHEMA_VERSION = 1
PRIORITY_DISPLAY_CACHE_SCHEMA_VERSION = 1
PRIORITY_DISPLAY_CONTRACT_VERSION = "chinese-display-only-v1"
PRIORITY_DISPLAY_CACHE_FILE = os.path.abspath(
    os.environ.get(
        "RADAR_PRIORITY_DISPLAY_CACHE_FILE",
        os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            ".cache",
            "priority-display-cache.json",
        ),
    )
)
DEEP_DIVE_MISS_SCHEMA_VERSION = 1
DEEP_DIVE_POLICY_VERSION = "verified-independent-primary-v1"
DEEP_DIVE_MISS_TTL_SECONDS = 24 * 60 * 60
MANUAL_REVIEW_REVOCATIONS_FILE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "config", "manual_review_cache_revocations.json",
)


@lru_cache(maxsize=8)
def _load_manual_review_revocations(path):
    # This is deployment policy, not mutable runtime cache. A missing policy
    # must not silently restore scores whose review evidence was invalidated.
    try:
        with open(path, encoding="utf-8") as handle:
            policy = json.load(handle)
        if policy.get("schema_version") != 1 or not isinstance(policy.get("incidents"), list):
            raise ValueError("invalid schema")
        revoked = set()
        for incident in policy["incidents"]:
            run_id = incident["source_run_id"]
            if not isinstance(run_id, str) or not run_id or not incident["reason"]:
                raise ValueError("invalid incident provenance")
            for entry in incident["entries"]:
                key = entry["semantic_input_sha256"]
                fingerprint = entry["score_data_sha256"]
                if any(not isinstance(v, str) or len(v) != 64 or
                       any(c not in "0123456789abcdef" for c in v)
                       for v in (key, fingerprint)):
                    raise ValueError("invalid score identity")
                revoked.add((run_id, key, fingerprint))
        return frozenset(revoked)
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
        raise RuntimeError("Manual review cache revocation policy unavailable or invalid") from error


def is_revoked_manual_score(entry):
    """Reject only the exact score and run provenance covered by an incident."""
    if not isinstance(entry, dict) or "manual_review_provenance" not in entry:
        return False
    revoked = _load_manual_review_revocations(MANUAL_REVIEW_REVOCATIONS_FILE)
    provenance = entry.get("manual_review_provenance") or {}
    fingerprint = hashlib.sha256(_canonical_json(entry.get("score_data")).encode("utf-8")).hexdigest()
    return (
        provenance.get("source_run_id"),
        entry.get("semantic_cache_key") or entry.get("cache_key"),
        fingerprint,
    ) in revoked


def _canonical_url(url):
    return canonicalize_article_url(url)


def build_cache_key(article, config, prompt_version, provider, model):
    """Build a content- and execution-versioned cache key.

    URL alone is insufficient because publishers can update an article in place,
    and scoring semantics change when the rubric, model, or configuration changes.
    """
    payload = {
        "schema_version": CACHE_SCHEMA_VERSION,
        "url": _canonical_url(article.get("link") or article.get("url")),
        "content": {
            "title": article.get("title", ""),
            "summary": article.get("summary", ""),
            "content": article.get("content", ""),
        },
        "source_evidence": {
            "source_id": article.get("source_id"),
            "source_tier": article.get("source_tier"),
            "source_lane": article.get("source_lane"),
            "source_domains": sorted(article.get("source_domains") or []),
            "authority_for": sorted(article.get("authority_for") or []),
            "trade_eligible": article.get("trade_eligible"),
            "requires_corroboration": article.get("requires_corroboration"),
        },
        "prompt_version": str(prompt_version),
        "provider": str(provider),
        "model": str(model),
        "config": config,
    }
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def build_semantic_cache_key(article, config, prompt_version, rules_sha256):
    """Return the provider-independent identity of an actual scoring request.

    Provider and model remain cache-entry provenance. They are deliberately not
    part of this key: an already validated score for the exact same article,
    source evidence, prompt contract, and deterministic rules must not incur a
    second API charge merely because the operator changes the provider order.
    """

    payload = {
        "semantic_schema_version": SEMANTIC_CACHE_SCHEMA_VERSION,
        "url": _canonical_url(article.get("link") or article.get("url")),
        "content": {
            "title": article.get("title", ""),
            "summary": article.get("summary", ""),
            "content": article.get("content", ""),
            "published_at": article.get("published_at", ""),
        },
        "source_evidence": {
            "source": article.get("source"),
            "source_id": article.get("source_id"),
            "source_tier": article.get("source_tier"),
            "source_lane": article.get("source_lane"),
            "source_domains": sorted(article.get("source_domains") or []),
            "authority_for": sorted(article.get("authority_for") or []),
            "trade_eligible": article.get("trade_eligible"),
            "requires_corroboration": article.get("requires_corroboration"),
        },
        "prompt_version": str(prompt_version),
        "rules_sha256": str(rules_sha256),
        "config": config,
    }
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def _priority_translation_input(article):
    """Return exactly the source fields supplied to the display translator."""

    return {
        "url": _canonical_url(article.get("link") or article.get("url")),
        "title": str(article.get("title") or ""),
        "summary": str(article.get("summary") or "")[:600],
        "content": str(article.get("content") or "")[:1200],
    }


def build_priority_display_cache_key(article):
    """Content-address a Chinese-only priority display, never a score."""

    payload = {
        "schema_version": PRIORITY_DISPLAY_CACHE_SCHEMA_VERSION,
        "translation_contract_version": PRIORITY_DISPLAY_CONTRACT_VERSION,
        "input": _priority_translation_input(article),
    }
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def get_cached_priority_display(entry, expected_cache_key):
    """Return an untrusted cached display only for an exact source identity."""

    if not isinstance(entry, dict):
        return None
    if entry.get("schema_version") != PRIORITY_DISPLAY_CACHE_SCHEMA_VERSION:
        return None
    if entry.get("cache_key") != expected_cache_key:
        return None
    display = entry.get("priority_display")
    return dict(display) if isinstance(display, dict) else None


def make_priority_display_cache_entry(cache_key, article, priority_display):
    """Build a cache entry whose provenance is limited to display translation."""

    source_input = _priority_translation_input(article)
    return {
        "schema_version": PRIORITY_DISPLAY_CACHE_SCHEMA_VERSION,
        "cache_key": cache_key,
        "timestamp": time.time(),
        "translation_contract_version": PRIORITY_DISPLAY_CONTRACT_VERSION,
        "source_input_sha256": hashlib.sha256(
            _canonical_json(source_input).encode("utf-8")
        ).hexdigest(),
        "priority_display": dict(priority_display),
    }


def make_cache_entry(cache_key, score_data, **extra):
    entry = {
        "schema_version": CACHE_SCHEMA_VERSION,
        "cache_key": cache_key,
        "timestamp": time.time(),
        "score_data": score_data,
    }
    entry.update(extra)
    return entry


def get_cached_score(entry, expected_cache_key):
    if not isinstance(entry, dict):
        return None
    if entry.get("schema_version") != CACHE_SCHEMA_VERSION:
        return None
    if entry.get("cache_key") != expected_cache_key:
        return None
    if is_revoked_manual_score(entry):
        return None
    score_data = entry.get("score_data")
    return score_data if isinstance(score_data, dict) else None


def make_deep_dive_miss(reason, *, now=None):
    return {
        "schema_version": DEEP_DIVE_MISS_SCHEMA_VERSION,
        "policy_version": DEEP_DIVE_POLICY_VERSION,
        "attempted_at": float(time.time() if now is None else now),
        "reason": str(reason),
    }


def is_fresh_deep_dive_miss(entry, *, now=None):
    if not isinstance(entry, dict):
        return False
    miss = entry.get("deep_dive_miss")
    if not isinstance(miss, dict):
        return False
    if miss.get("schema_version") != DEEP_DIVE_MISS_SCHEMA_VERSION:
        return False
    if miss.get("policy_version") != DEEP_DIVE_POLICY_VERSION:
        return False
    if not miss.get("reason"):
        return False
    try:
        age = float(time.time() if now is None else now) - float(
            miss["attempted_at"]
        )
    except (KeyError, TypeError, ValueError):
        return False
    return 0 <= age < DEEP_DIVE_MISS_TTL_SECONDS

def _current_reachable_identity():
    """Return the (prompt_version, rules_sha256) reachable via current keys."""
    try:
        from pipeline_scoring import (
            scoring_prompt_identity,
            scoring_rules_sha256,
        )

        return str(scoring_prompt_identity()), str(scoring_rules_sha256())
    except Exception:
        return None


# A stale-version entry remains reachable while any older run's article still
# carries its original _cache_key (cross-version manual-score reuse looks the
# old key up directly). Only entries past every realistic reuse horizon may
# therefore be evicted for their version alone.
UNREACHABLE_VERSION_TTL_SECONDS = 90 * SECONDS_IN_A_DAY


def _prune_cache(cache_data, *, now=None, reachable_identity=None):
    # Validated scores are content-addressed facts. Evicting them by age or an
    # arbitrary capacity cap would violate the no-rescore contract and create
    # avoidable API charges. Prune expired deep-dive negative caches and
    # malformed/stale miss-only entries without deleting validated score_data.
    # A bounded exception exists for entries whose prompt/rules identity is
    # provably unreachable via CURRENT semantic keys AND whose reuse horizon
    # has passed (90 days): the semantic key binds the identity, and the
    # 17.6MB cache had accumulated v6/v7/v8-era entries for months (OPT-12).
    if not isinstance(cache_data, dict):
        return 0, 0
    current_time = float(time.time() if now is None else now)
    if reachable_identity is not None:
        current_prompt, current_rules = (
            str(reachable_identity[0]),
            str(reachable_identity[1]),
        )
        if current_prompt and current_rules:
            for key, value in list(cache_data.items()):
                if not isinstance(value, dict):
                    continue
                entry_prompt = str(value.get("prompt_version") or "")
                entry_rules = str(value.get("rules_sha256") or "")
                if (
                    not entry_prompt
                    or not entry_rules
                    or (entry_prompt, entry_rules) != (current_prompt, current_rules)
                ):
                    try:
                        age = current_time - float(value.get("timestamp", 0.0))
                    except (TypeError, ValueError):
                        age = UNREACHABLE_VERSION_TTL_SECONDS + 1
                    if age >= UNREACHABLE_VERSION_TTL_SECONDS:
                        del cache_data[key]
    expired = 0
    for key, value in list(cache_data.items()):
        if not isinstance(value, dict):
            del cache_data[key]
            expired += 1
            continue
        has_score = isinstance(value.get("score_data"), dict)
        if "deep_dive_miss" in value and not is_fresh_deep_dive_miss(
            value, now=current_time
        ):
            value.pop("deep_dive_miss", None)
            if not has_score:
                del cache_data[key]
            expired += 1
            continue
        if not has_score and "deep_dive_miss" not in value:
            try:
                age = current_time - float(value.get("timestamp", 0.0))
            except (TypeError, ValueError):
                age = CACHE_TTL_DAYS * SECONDS_IN_A_DAY + 1
            if age >= CACHE_TTL_DAYS * SECONDS_IN_A_DAY:
                del cache_data[key]
                expired += 1
    return expired, 0


def _read_existing_cache_dict(target_path):
    if not os.path.exists(target_path):
        return {}
    try:
        with open(target_path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
        return payload if isinstance(payload, dict) else {}
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {}


_STAT_CACHE_LOCK = threading.RLock()
_STAT_CACHE: dict[str, tuple[tuple[int, int, int], object, dict]] = {}
_MAX_STAT_CACHE_ENTRIES = 8


def load_cache():
    target_path = os.path.abspath(CACHE_FILE)
    if os.path.exists(target_path):
        try:
            with _locked_cache_file(target_path):
                stat_result = os.stat(target_path)
                file_sig = (
                    int(stat_result.st_ino),
                    int(stat_result.st_size),
                    int(stat_result.st_mtime_ns),
                )
                reachable_identity = _current_reachable_identity()
                with _STAT_CACHE_LOCK:
                    cached = _STAT_CACHE.get(target_path)
                    if (
                        cached is not None
                        and cached[0] == file_sig
                        and cached[1] == reachable_identity
                    ):
                        return copy.deepcopy(cached[2])

                with open(target_path, "r", encoding="utf-8") as f:
                    cache_data = json.load(f)

                expired, overflow = _prune_cache(
                    cache_data, reachable_identity=reachable_identity
                )
                if expired:
                    print(f"Pruned {expired} expired cache entries.", flush=True)
                if overflow:
                    print(
                        f"Pruned {overflow} cache entries to maintain max size.",
                        flush=True,
                    )
                with _STAT_CACHE_LOCK:
                    if len(_STAT_CACHE) >= _MAX_STAT_CACHE_ENTRIES:
                        _STAT_CACHE.clear()
                    _STAT_CACHE[target_path] = (
                        file_sig,
                        reachable_identity,
                        copy.deepcopy(cache_data),
                    )
                return cache_data
        except Exception as e:
            print(f"Error loading cache: {e}. Starting with empty cache.", flush=True)
            return {}
    with _STAT_CACHE_LOCK:
        _STAT_CACHE.pop(target_path, None)
    return {}


def load_priority_display_cache():
    """Load display-only cache entries; malformed entries are cache misses."""

    target_path = os.path.abspath(PRIORITY_DISPLAY_CACHE_FILE)
    if not os.path.exists(target_path):
        return {}
    try:
        with _locked_cache_file(target_path):
            with open(target_path, "r", encoding="utf-8") as handle:
                cache_data = json.load(handle)
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        print(
            f"Error loading priority display cache: {error}. Starting empty.",
            flush=True,
        )
        return {}
    if not isinstance(cache_data, dict):
        print("Priority display cache must be an object. Starting empty.", flush=True)
        return {}
    return cache_data


def _write_json_atomic(target_path, payload, *, allow_nan=True):
    _shared_write_json_atomic(
        target_path,
        payload,
        indent=None,
        sort_keys=False,
        allow_nan=allow_nan,
        compact=True,
        replace_fn=os.replace,
    )


def save_priority_display_cache(cache_data):
    """Atomically checkpoint validated display translations after each batch."""

    if not isinstance(cache_data, dict):
        raise ValueError("priority display cache must be an object")
    target_path = os.path.abspath(PRIORITY_DISPLAY_CACHE_FILE)
    with _locked_cache_file(target_path):
        merged = _read_existing_cache_dict(target_path)
        merged.update(cache_data)
        _write_json_atomic(target_path, merged)


def save_cache(cache_data):
    # Ensure newly added entries have a timestamp
    current_time = time.time()
    for key, value in cache_data.items():
        if isinstance(value, dict) and "timestamp" not in value:
            value["timestamp"] = current_time
    reachable_identity = _current_reachable_identity()

    target_path = os.path.abspath(CACHE_FILE)
    try:
        with _locked_cache_file(target_path):
            merged = _read_existing_cache_dict(target_path)
            merged.update(cache_data)
            expired, overflow = _prune_cache(
                merged,
                now=current_time,
                reachable_identity=reachable_identity,
            )
            if expired or overflow:
                print(
                    f"Pruned cache during save: expired={expired}, overflow={overflow}.",
                    flush=True,
                )
            _write_json_atomic(target_path, merged)
            with _STAT_CACHE_LOCK:
                _STAT_CACHE.pop(target_path, None)
    except Exception as e:
        print(f"Error saving cache: {e}", flush=True)


def merge_verified_cache_entries(entries, *, existing_entry_blocks=None):
    """Atomically merge importer-verified scores into the content cache.

    Manual-review imports run after the interactive capture has paused.  A
    locked read/modify/write prevents a concurrent legitimate cache writer from
    being lost.  An exact semantic identity is immutable: conflicting scores
    fail closed rather than using whichever import happened last.  Revoked
    entries never block.  When ``existing_entry_blocks(key, entry)`` is
    given, a stored entry it votes not to block (for example a certified
    manual entry whose evidence chain can no longer be revalidated, which
    the reuse gate would refuse anyway) is superseded by the fresh
    validated entry instead of colliding.
    """

    if not isinstance(entries, dict) or any(
        not isinstance(key, str)
        or not key
        or not isinstance(value, dict)
        or value.get("cache_key") != key
        for key, value in entries.items()
    ):
        raise ValueError("verified cache entries are malformed")
    if not entries:
        return
    target_path = os.path.abspath(CACHE_FILE)
    with _locked_cache_file(target_path):
        if os.path.exists(target_path):
            try:
                with open(target_path, "r", encoding="utf-8") as handle:
                    cache_data = json.load(handle)
            except (OSError, UnicodeError, json.JSONDecodeError) as error:
                raise RuntimeError(
                    f"Cannot read score cache for verified merge: {error}"
                ) from error
            if not isinstance(cache_data, dict):
                raise RuntimeError("Score cache root must be a JSON object")
        else:
            cache_data = {}

        def _existing_blocks(key, existing):
            if is_revoked_manual_score(existing):
                return False
            if existing_entry_blocks is None:
                return True
            return bool(existing_entry_blocks(key, existing))

        for key, entry in entries.items():
            if is_revoked_manual_score(entry):
                raise RuntimeError("Cannot import revoked manual review score " + key)
            existing = cache_data.get(key)
            if isinstance(existing, dict) and existing.get(
                "score_data"
            ) != entry.get("score_data") and _existing_blocks(key, existing):
                raise RuntimeError(
                    "Conflicting validated scores for semantic cache key " + key
                )
            cache_data[key] = entry

        first = next(iter(entries.values()))
        identity = (
            str(first.get("prompt_version") or ""),
            str(first.get("rules_sha256") or ""),
        )
        _prune_cache(
            cache_data,
            reachable_identity=identity if all(identity) else None,
        )
        _write_json_atomic(target_path, cache_data, allow_nan=False)
        with _STAT_CACHE_LOCK:
            _STAT_CACHE.pop(target_path, None)
