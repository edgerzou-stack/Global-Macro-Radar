#!/usr/bin/env python3
"""Validate an audited folder-agent review and compile a scored fixture."""

import argparse
from collections import OrderedDict
import hashlib
import json
from pathlib import Path

_CERTIFIED_BUNDLE_CACHE = OrderedDict()
_CERTIFIED_BUNDLE_CACHE_MAX_SIZE = 64


def _certified_manual_entry_blocks(key, existing):
    """Mirror the reuse gate when deciding a merge conflict.

    A schema2 certified manual entry blocks a conflicting import only while
    its evidence chain is still revalidatable — exactly the entries the
    reuse path would accept again.  An entry whose certificate chain is
    gone is refused by reuse (forcing re-review) and must not block the
    fresh validated import; a non-certified entry blocks only while its
    score passes current validation.  Regression: 2026-11-19 production
    resume crashed on a certified entry whose source run directory no
    longer exists.
    """

    if not isinstance(existing, dict):
        return True
    provenance = existing.get("manual_review_provenance")
    if isinstance(provenance, dict) and provenance.get("schema_version") == 2:
        from pipeline_scoring import _verified_manual_review_provenance

        try:
            verified = _verified_manual_review_provenance(
                existing, key, existing.get("score_data")
            )
        except (OSError, ValueError, RuntimeError, TypeError, KeyError):
            verified = None
        return verified is not None
    try:
        _validate_score_result(dict(existing.get("score_data") or {}))
    except ValueError:
        return False
    return True

from json_io import canonical_json as _canonical_json, read_json, sha256_file as _sha256_file, write_json_atomic as _write_json_atomic
from llm_cost_policy import (
    bounded_interactive_review_text,
    manual_review_response_contract,
    validate_unscored_priority_display,
)
from manual_review_response_contract import (
    is_unscored_priority as _is_unscored_priority,
    validate_manual_review_row_shape,
)
from score import validate_priority_industry_review, validate_scoring_rubric
from cache_manager import make_cache_entry, merge_verified_cache_entries
from score import _validate_score_result


def _priority_display_by_id(response):
    """Return already-validated display-only copy for scoreless entries."""

    return {
        item["request_id"]: dict(item["priority_display"])
        for item in response["scores"]
        if _is_unscored_priority(item.get("score_data"))
    }


def _priority_industry_review_by_id(response):
    return {
        item["request_id"]: dict(item["priority_industry_review"])
        for item in response["scores"]
        if _is_unscored_priority(item.get("score_data"))
    }


def _load_json_object(path, label):
    try:
        payload = read_json(path, label=label)
    except ValueError as error:
        raise ValueError(f"cannot load {label}: {error}") from error
    if not isinstance(payload, dict):
        raise ValueError(f"{label} must be a JSON object")
    return payload


def _request_identity(request):
    identity = {
        "prompt_version": request.get("prompt_version"),
        "rules_sha256": request.get("rules_sha256"),
        "articles": request.get("articles"),
    }
    if request.get("schema_version") == 4 or "rubric" in request or "rubric_sha256" in request:
        identity["rubric"] = request.get("rubric")
        identity["rubric_sha256"] = request.get("rubric_sha256")
    if request.get("schema_version") == 4:
        identity.update(
            {
                "run_id": request.get("run_id"),
                "effective_date": request.get("effective_date"),
                "config_sha256": request.get("config_sha256"),
                "no_manual_review_needed": request.get("no_manual_review_needed"),
                "response_contract": request.get("response_contract"),
                "rss_fixture": request.get("rss_fixture"),
                "base_scores": request.get("base_scores"),
            }
        )
    return identity


def _validate_manual_response(request, response):
    if set(response) != {"schema_version", "request_sha256", "reviewer", "scores"}:
        raise ValueError("manual review response has invalid top-level fields")
    if response.get("schema_version") != 1:
        raise ValueError("unsupported manual review response schema")
    if response.get("request_sha256") != request.get("request_sha256"):
        raise ValueError("manual review response does not bind the exact request")
    reviewer = str(response.get("reviewer") or "")
    if reviewer not in {"gemini_ui", "codex_folder", "other_folder_ai"}:
        raise ValueError("manual reviewer must be an audited folder-AI identity")
    articles = request.get("articles")
    scores = response.get("scores")
    if not isinstance(articles, list) or not isinstance(scores, list):
        raise ValueError("manual review articles and scores must be lists")
    expected_article_fields = {
        "request_id", "semantic_input_sha256", "title", "summary", "content",
        "link", "published_at", "source", "source_id", "source_tier",
        "source_lane", "authority_for",
    }
    if request.get("schema_version") == 4:
        expected_article_fields.update({"content_basis", "review_text"})
    for index, item in enumerate(articles):
        if not isinstance(item, dict) or set(item) != expected_article_fields:
            raise ValueError(f"manual review request article {index} has invalid fields")
        if item.get("request_id") != item.get("semantic_input_sha256"):
            raise ValueError("manual review request semantic identity mismatch")
        if request.get("schema_version") == 4:
            content = str(item.get("content") or "")
            summary = str(item.get("summary") or "")
            expected_basis = "feed_body" if content.strip() else "summary_only"
            expected_text = bounded_interactive_review_text(content if content.strip() else summary)
            if (
                not expected_text.strip()
                or item.get("content_basis") != expected_basis
                or item.get("review_text") != expected_text
            ):
                raise ValueError(
                    f"manual review request article {index} review material mismatch"
                )
    article_by_id = {item.get("request_id"): item for item in articles}
    if len(article_by_id) != len(articles) or None in article_by_id:
        raise ValueError("manual review request ids must be unique")
    score_by_id = {}
    for index, item in enumerate(scores):
        try:
            is_priority = validate_manual_review_row_shape(item)
        except ValueError as error:
            raise ValueError(f"manual score {index} has invalid fields: {error}") from error
        request_id = item.get("request_id")
        if request_id in score_by_id:
            raise ValueError("manual review response contains a duplicate request_id")
        if request_id not in article_by_id:
            raise ValueError("manual review response contains an unknown request_id")
        score_data = item.get("score_data")
        if is_priority:
            try:
                validate_unscored_priority_display(item["priority_display"])
                validate_priority_industry_review(
                    item["priority_industry_review"], article_by_id[request_id]
                )
            except ValueError as error:
                raise ValueError(
                    f"manual priority score {index} has invalid display: {error}"
                ) from error
        if request.get("schema_version") == 4:
            required = set(
                request["response_contract"]["score_data_required_fields"]
            )
            if (
                not isinstance(score_data, dict)
                or (
                    set(score_data) != required
                    and not _is_unscored_priority(score_data)
                )
            ):
                raise ValueError(
                    f"manual score {index} score_data fields do not match contract"
                )
        if _is_unscored_priority(score_data):
            score_by_id[request_id] = dict(score_data)
        else:
            score_by_id[request_id] = _validate_score_result(dict(score_data))
    if set(score_by_id) != set(article_by_id):
        raise ValueError("manual review response request set mismatch")
    return reviewer, article_by_id, score_by_id


def _bound_artifact(request_path, binding, label):
    if not isinstance(binding, dict) or set(binding) != {"name", "sha256"}:
        raise ValueError(f"manual review request has invalid {label} binding")
    name = binding.get("name")
    if not isinstance(name, str) or not name or Path(name).name != name:
        raise ValueError(f"manual review request has unsafe {label} name")
    path = request_path.parent / name
    if not path.is_file() or _sha256_file(path) != binding.get("sha256"):
        raise ValueError(f"manual review {label} hash mismatch")
    return path


def _compile_complete_fixture(
    request_path,
    request,
    article_by_id,
    score_by_id,
    priority_display_by_id=None,
    priority_industry_review_by_id=None,
):
    priority_display_by_id = priority_display_by_id or {}
    priority_industry_review_by_id = priority_industry_review_by_id or {}
    priority_ids = {
        request_id for request_id, score_data in score_by_id.items()
        if _is_unscored_priority(score_data)
    }
    if (
        set(priority_display_by_id) != priority_ids
        or set(priority_industry_review_by_id) != priority_ids
    ):
        raise ValueError("manual priority display/review set mismatch")
    rss_path = _bound_artifact(request_path, request.get("rss_fixture"), "RSS fixture")
    base_path = _bound_artifact(request_path, request.get("base_scores"), "base scores")
    rss = _load_json_object(rss_path, "RSS fixture")
    base = _load_json_object(base_path, "base scores")
    required_rss = {"schema_version", "articles", "health"}
    if set(rss) not in (required_rss, required_rss | {"capture_clock"}) or rss.get("schema_version") != 1:
        raise ValueError("interactive RSS fixture has invalid schema")
    rss_articles = rss.get("articles")
    if not isinstance(rss_articles, list):
        raise ValueError("interactive RSS fixture articles must be a list")
    rss_links = [item.get("link") if isinstance(item, dict) else None for item in rss_articles]
    if any(not isinstance(link, str) or not link for link in rss_links) or len(set(rss_links)) != len(rss_links):
        raise ValueError("interactive RSS fixture links must be unique and non-empty")
    expected_base_fields = {
        "schema_version", "component", "run_id", "effective_date",
        "config_sha256", "prompt_version", "rules_sha256", "rss_fixture", "scores",
    }
    if set(base) != expected_base_fields or base.get("schema_version") != 1 or base.get("component") != "interactive-scoring-base":
        raise ValueError("interactive base scores have invalid schema")
    for field in (
        "run_id", "effective_date", "config_sha256", "prompt_version", "rules_sha256"
    ):
        if base.get(field) != request.get(field):
            raise ValueError(f"interactive base/request {field} mismatch")
    if base.get("rss_fixture") != request.get("rss_fixture"):
        raise ValueError("interactive base/request RSS binding mismatch")
    rows = base.get("scores")
    if not isinstance(rows, list):
        raise ValueError("interactive base scores must be a list")
    base_by_link = {}
    manual_by_id = {}
    for index, row in enumerate(rows):
        if not isinstance(row, dict) or set(row) != {
            "link", "semantic_input_sha256", "resolution", "score_data"
        }:
            raise ValueError(f"interactive base score {index} has invalid fields")
        link = row.get("link")
        if not isinstance(link, str) or not link or link in base_by_link:
            raise ValueError("interactive base scores contain invalid/duplicate link")
        resolution = row.get("resolution")
        if resolution not in {"cache", "deterministic", "manual"}:
            raise ValueError("interactive base score has invalid resolution")
        if resolution == "manual":
            if row.get("score_data") is not None:
                raise ValueError("manual base score must be an unresolved placeholder")
            request_id = row.get("semantic_input_sha256")
            if request_id in manual_by_id:
                raise ValueError("interactive base scores duplicate a manual request id")
            manual_by_id[request_id] = link
        else:
            if not isinstance(row.get("score_data"), dict):
                raise ValueError("resolved base score must contain score_data")
            _validate_score_result(dict(row["score_data"]))
        base_by_link[link] = row
    if set(base_by_link) != set(rss_links):
        raise ValueError("interactive base score URL set does not match complete RSS")
    request_manual = {
        request_id: item.get("link") for request_id, item in article_by_id.items()
    }
    if manual_by_id != request_manual:
        raise ValueError("manual request set does not match base placeholders")
    compiled = []
    for link in rss_links:
        row = base_by_link[link]
        score_data = (
            score_by_id[row["semantic_input_sha256"]]
            if row["resolution"] == "manual"
            else row["score_data"]
        )
        if _is_unscored_priority(score_data):
            compiled.append(
                {
                    "link": link,
                    "review_outcome": "unscored_priority",
                    "priority_display": priority_display_by_id[
                        row["semantic_input_sha256"]
                    ],
                    "priority_industry_review": priority_industry_review_by_id[
                        row["semantic_input_sha256"]
                    ],
                }
            )
        else:
            compiled.append({"link": link, "score_data": score_data})
    return {"schema_version": 1, "scores": compiled}, rss_path, base_path


def _persist_verified_manual_scores(
    request,
    score_by_id,
    receipt,
    receipt_path,
    request_path,
    response_path,
    output_path,
    review_certificate=None,
):
    """Persist only scores that passed the complete manual-import contract."""

    if request.get("schema_version") != 4 or not score_by_id:
        return 0
    provenance_common = {
        "schema_version": 1,
        "source_run_id": request.get("run_id"),
        "source_effective_date": request.get("effective_date"),
        "request_sha256": request.get("request_sha256"),
        "request_file_sha256": receipt.get("request_file_sha256"),
        "request_path": str(Path(request_path).resolve()),
        "response_file_sha256": receipt.get("response_file_sha256"),
        "response_path": str(Path(response_path).resolve()),
        "receipt_file_sha256": _sha256_file(receipt_path),
        "receipt_path": str(Path(receipt_path).resolve()),
        "output_sha256": receipt.get("output_sha256"),
        "output_path": str(Path(output_path).resolve()),
        "reviewer": receipt.get("reviewer"),
        "prompt_version": request.get("prompt_version"),
        "rules_sha256": request.get("rules_sha256"),
        "config_sha256": request.get("config_sha256"),
        "response_contract_sha256": hashlib.sha256(
            _canonical_json(request.get("response_contract")).encode("utf-8")
        ).hexdigest(),
    }
    certificate_path = (
        Path(request_path).resolve().parent / "review-completion-certificate.json"
    )
    session_receipt_path = certificate_path.parent / "folder-agent-review-receipt.json"
    if session_receipt_path.is_file() and _load_json_object(
        session_receipt_path, "manual review session receipt"
    ).get("schema_version") == 5 and not certificate_path.is_file():
        raise ValueError("v5 manual review requires its completion certificate")
    if certificate_path.is_file() or review_certificate is not None:
        # This is the new v5 transport certificate, not a relaxation of the
        # schema-v1 provenance/completed-run gate. Never fabricate a certificate
        # for an older sealed or failed session.
        if review_certificate is None:
            review_certificate = _validated_review_completion_certificate(
                Path(request_path).resolve().parent.parent,
                receipt["reviewer"],
            )
        _validate_certificate_import_binding(
            review_certificate, request, request_path, response_path,
        )
        provenance_common.update({
            "schema_version": 2,
            "review_certificate_path": str(certificate_path),
            "review_certificate_file_sha256": _sha256_file(certificate_path),
        })
    entries = {}
    for semantic_key, score_data in score_by_id.items():
        if _is_unscored_priority(score_data):
            continue
        score_sha256 = hashlib.sha256(
            _canonical_json(score_data).encode("utf-8")
        ).hexdigest()
        provenance = {
            **provenance_common,
            "semantic_input_sha256": semantic_key,
            "score_data_sha256": score_sha256,
        }
        entries[semantic_key] = make_cache_entry(
            semantic_key,
            score_data,
            provider="manual_review",
            model=str(receipt.get("reviewer") or "unknown"),
            semantic_cache_key=semantic_key,
            rules_sha256=request.get("rules_sha256"),
            prompt_version=request.get("prompt_version"),
            manual_review_provenance=provenance,
        )
    if entries:
        merge_verified_cache_entries(
            entries, existing_entry_blocks=_certified_manual_entry_blocks
        )
    return len(entries)


def _validated_review_completion_certificate(run_dir, reviewer):
    """Read the private transport's pure validator without an import cycle.

    Public Radar exports do not include private production operators. Missing
    private validation code must fail closed for certified provenance, while
    ordinary public imports and the legacy cache path remain independent.
    """

    import importlib.util
    import sys

    run_dir = Path(run_dir).resolve()
    certificate_path = run_dir / "radar" / "review-completion-certificate.json"
    if not certificate_path.is_file():
        raise ValueError("review completion certificate is missing")
    module_path = (
        Path(__file__).resolve().parents[1]
        / "scripts" / "folder_agent_parallel_review.py"
    )
    if not module_path.is_file():
        raise ValueError("certified review transport validator is unavailable")
    module_name = "_gmr_certified_parallel_review"
    try:
        module = sys.modules.get(module_name)
        if module is None:
            spec = importlib.util.spec_from_file_location(module_name, module_path)
            if spec is None or spec.loader is None:
                raise ValueError("cannot load certified review transport validator")
            module = importlib.util.module_from_spec(spec)
            sys.modules[module_name] = module
            try:
                spec.loader.exec_module(module)
            except Exception:
                sys.modules.pop(module_name, None)
                raise
        certificate = module.validate_review_completion_certificate(run_dir, reviewer)
    except (OSError, ValueError, RuntimeError, TypeError, KeyError) as error:
        raise ValueError(f"invalid review completion certificate: {error}") from error
    if not isinstance(certificate, dict):
        raise ValueError("review completion certificate validator returned invalid data")
    return certificate


def _validate_certificate_import_binding(
    certificate, request, request_path, response_path,
):
    expected = {
        "schema_version": 1,
        "component": "folder-agent-review-completion-certificate",
        "validation": "passed",
        "run_id": request.get("run_id"),
        "reviewer": _load_json_object(response_path, "manual review response").get("reviewer"),
        "request_sha256": request.get("request_sha256"),
        "request_file_sha256": _sha256_file(request_path),
        "response_sha256": _sha256_file(response_path),
        "rules_sha256": request.get("rules_sha256"),
        "config_sha256": request.get("config_sha256"),
        "prompt_version": request.get("prompt_version"),
        "rubric_sha256": request.get("rubric_sha256"),
    }
    if any(certificate.get(key) != value for key, value in expected.items()):
        raise ValueError("review completion certificate/import binding mismatch")


def _validated_imported_review_artifacts(request_path, response_path, output_path):
    """Rebuild the complete immutable import chain without writing anything."""

    request_path = Path(request_path).resolve()
    response_path = Path(response_path).resolve()
    output_path = Path(output_path).resolve()
    radar_dir = request_path.parent
    if (
        radar_dir.name != "radar"
        or request_path.name != "llm-review-request.json"
        or response_path != radar_dir / "llm-review-response.json"
        or output_path != radar_dir / "llm-review-scored-articles.json"
    ):
        raise ValueError("certified cache publication requires canonical run-local paths")
    request = _load_json_object(request_path, "manual review request")
    response = _load_json_object(response_path, "manual review response")
    output = _load_json_object(output_path, "compiled scored fixture")
    receipt_path = output_path.with_suffix(output_path.suffix + ".receipt.json")
    receipt = _load_json_object(receipt_path, "manual review import receipt")
    expected_fields = {
        "schema_version", "run_id", "effective_date", "mode",
        "prompt_version", "rules_sha256", "rubric", "rubric_sha256",
        "request_sha256", "item_count", "articles", "config_sha256",
        "no_manual_review_needed", "response_contract", "rss_fixture", "base_scores",
    }
    if (
        set(request) != expected_fields
        or request.get("schema_version") != 4
        or request.get("mode") != "interactive"
        or request.get("run_id") != radar_dir.parent.name
        or not isinstance(request.get("articles"), list)
        or not request["articles"]
        or request.get("item_count") != len(request["articles"])
        or request.get("no_manual_review_needed") is not False
        or request.get("response_contract") != manual_review_response_contract()
    ):
        raise ValueError("certified cache requires a complete non-empty interactive request")
    validate_scoring_rubric(request.get("rubric"), request.get("rubric_sha256"))
    expected_request_sha = hashlib.sha256(
        _canonical_json(_request_identity(request)).encode("utf-8")
    ).hexdigest()
    if request.get("request_sha256") != expected_request_sha:
        raise ValueError("manual review request content hash mismatch")
    reviewer, article_by_id, score_by_id = _validate_manual_response(request, response)
    expected_output, rss_path, base_path = _compile_complete_fixture(
        request_path, request, article_by_id, score_by_id,
        _priority_display_by_id(response), _priority_industry_review_by_id(response),
    )
    if output != expected_output:
        raise ValueError("compiled scored fixture differs from complete sealed review")
    expected_receipt = {
        "schema_version": 1,
        "component": "manual-review-import",
        "request_sha256": request["request_sha256"],
        "request_file_sha256": _sha256_file(request_path),
        "response_file_sha256": _sha256_file(response_path),
        "reviewer": reviewer,
        "run_id": request["run_id"],
        "effective_date": request["effective_date"],
        "manual_item_count": len(score_by_id),
        "unscored_priority_count": sum(
            _is_unscored_priority(value) for value in score_by_id.values()
        ),
        "total_item_count": len(expected_output["scores"]),
        "output": str(output_path),
        "output_sha256": _sha256_file(output_path),
        "validation": "passed",
        "rss_fixture_sha256": _sha256_file(rss_path),
        "base_scores_sha256": _sha256_file(base_path),
    }
    if "verified_cache_persisted_count" in receipt:
        expected_receipt["verified_cache_persisted_count"] = sum(
            not _is_unscored_priority(value) for value in score_by_id.values()
        )
    if receipt != expected_receipt:
        raise ValueError("manual review import receipt changed before certified publication")
    return request, response, score_by_id, receipt, receipt_path


def _session_stat_fingerprint(radar_dir):
    tokens = []
    review_receipt = radar_dir / "folder-agent-review-receipt.json"
    if review_receipt.exists():
        st = review_receipt.stat()
        tokens.append(("receipt", st.st_mtime_ns, st.st_size))
    for subdir in sorted(p for p in radar_dir.iterdir() if p.is_dir() and not p.is_symlink()):
        for child in sorted(subdir.rglob("*")):
            if child.is_file() and not child.is_symlink() and not child.name.startswith("."):
                st = child.stat()
                tokens.append((str(child.relative_to(radar_dir)), st.st_mtime_ns, st.st_size))
    return tuple(tokens)


def validate_certified_cache_provenance(provenance, semantic_key, score_data):
    """Reject unsealed, changed, partial or self-rehashed cached judgments."""

    if not isinstance(provenance, dict) or provenance.get("schema_version") != 2:
        raise ValueError("certified cache provenance schema mismatch")
    certificate_path = Path(
        str(provenance.get("review_certificate_path") or "")
    ).resolve()
    cert_sha = _sha256_file(certificate_path) if certificate_path.is_file() else None
    if (
        certificate_path.name != "review-completion-certificate.json"
        or certificate_path.parent.name != "radar"
        or cert_sha is None
        or cert_sha != provenance.get("review_certificate_file_sha256")
    ):
        raise ValueError("certified cache certificate hash/path mismatch")
    radar_dir = certificate_path.parent
    run_dir = radar_dir.parent
    canonical_paths = {
        "request_path": radar_dir / "llm-review-request.json",
        "response_path": radar_dir / "llm-review-response.json",
        "output_path": radar_dir / "llm-review-scored-articles.json",
        "receipt_path": radar_dir / "llm-review-scored-articles.json.receipt.json",
    }
    if any(
        str(path) != provenance.get(field)
        for field, path in canonical_paths.items()
    ):
        raise ValueError("certified cache provenance has noncanonical artifact paths")
    req_sha = _sha256_file(canonical_paths["request_path"])
    resp_sha = _sha256_file(canonical_paths["response_path"])
    out_sha = _sha256_file(canonical_paths["output_path"])
    rcpt_sha = _sha256_file(canonical_paths["receipt_path"])
    cache_key = (str(run_dir), cert_sha, req_sha, resp_sha, out_sha, rcpt_sha)
    session_stat = _session_stat_fingerprint(radar_dir)
    validators = (
        _validated_imported_review_artifacts,
        _validated_review_completion_certificate,
        _validate_certificate_import_binding,
    )
    cached_bundle = _CERTIFIED_BUNDLE_CACHE.get(cache_key)
    if (
        cached_bundle is not None
        and cached_bundle["session_stat"] == session_stat
        and cached_bundle["validators"] == validators
        and cached_bundle["rss_path"].is_file()
        and _sha256_file(cached_bundle["rss_path"]) == cached_bundle["rss_sha256"]
        and cached_bundle["base_path"].is_file()
        and _sha256_file(cached_bundle["base_path"]) == cached_bundle["base_sha256"]
    ):
        _CERTIFIED_BUNDLE_CACHE.move_to_end(cache_key)
        scores = cached_bundle["scores"]
        provenance_base = cached_bundle["provenance_base"]
    else:
        request, _response, scores, receipt, receipt_path = _validated_imported_review_artifacts(
            canonical_paths["request_path"],
            canonical_paths["response_path"],
            canonical_paths["output_path"],
        )
        certificate = _validated_review_completion_certificate(
            run_dir, receipt["reviewer"],
        )
        _validate_certificate_import_binding(
            certificate, request, canonical_paths["request_path"],
            canonical_paths["response_path"],
        )
        provenance_base = {
            "schema_version": 2,
            "source_run_id": request["run_id"],
            "source_effective_date": request["effective_date"],
            "request_sha256": request["request_sha256"],
            "request_file_sha256": req_sha,
            "request_path": str(canonical_paths["request_path"]),
            "response_file_sha256": resp_sha,
            "response_path": str(canonical_paths["response_path"]),
            "receipt_file_sha256": rcpt_sha,
            "receipt_path": str(receipt_path),
            "output_sha256": out_sha,
            "output_path": str(canonical_paths["output_path"]),
            "reviewer": receipt["reviewer"],
            "prompt_version": request["prompt_version"],
            "rules_sha256": request["rules_sha256"],
            "config_sha256": request["config_sha256"],
            "response_contract_sha256": hashlib.sha256(
                _canonical_json(request["response_contract"]).encode("utf-8")
            ).hexdigest(),
            "review_certificate_path": str(certificate_path),
            "review_certificate_file_sha256": cert_sha,
        }
        rss_fixture = request["rss_fixture"]
        base_scores = request["base_scores"]
        _CERTIFIED_BUNDLE_CACHE[cache_key] = {
            "session_stat": session_stat,
            "validators": validators,
            "rss_path": radar_dir / rss_fixture["name"],
            "rss_sha256": rss_fixture["sha256"],
            "base_path": radar_dir / base_scores["name"],
            "base_sha256": base_scores["sha256"],
            "scores": scores,
            "provenance_base": provenance_base,
        }
        _CERTIFIED_BUNDLE_CACHE.move_to_end(cache_key)
        while len(_CERTIFIED_BUNDLE_CACHE) > _CERTIFIED_BUNDLE_CACHE_MAX_SIZE:
            _CERTIFIED_BUNDLE_CACHE.popitem(last=False)

    expected_score = scores.get(semantic_key)
    if (
        expected_score is None
        or _is_unscored_priority(expected_score)
        or score_data != expected_score
    ):
        raise ValueError("cached score differs from its exact sealed article judgment")
    expected_provenance = {
        **provenance_base,
        "semantic_input_sha256": semantic_key,
        "score_data_sha256": hashlib.sha256(
            _canonical_json(expected_score).encode("utf-8")
        ).hexdigest(),
    }
    if provenance != expected_provenance:
        raise ValueError("certified cache provenance differs from immutable review evidence")
    return dict(provenance)


def persist_certified_review_cache(request_path, response_path, output_path):
    """Publish a v5-certified review independently of downstream run success."""

    request_path = Path(request_path).resolve()
    response_path = Path(response_path).resolve()
    output_path = Path(output_path).resolve()
    certificate_path = request_path.parent / "review-completion-certificate.json"
    if not certificate_path.is_file():
        raise ValueError("certified cache publication requires a v5 completion certificate")
    request, _response, scores, receipt, receipt_path = _validated_imported_review_artifacts(
        request_path, response_path, output_path,
    )
    certificate = _validated_review_completion_certificate(
        request_path.parent.parent, receipt["reviewer"],
    )
    _validate_certificate_import_binding(
        certificate, request, request_path, response_path,
    )
    promotion = {
        "schema_version": 1,
        "component": "certified-manual-review-cache-promotion",
        "validation": "passed",
        "run_id": request["run_id"],
        "effective_date": request["effective_date"],
        "reviewer": receipt["reviewer"],
        "request_file_sha256": _sha256_file(request_path),
        "response_file_sha256": _sha256_file(response_path),
        "import_receipt_file_sha256": _sha256_file(receipt_path),
        "output_sha256": _sha256_file(output_path),
        "review_certificate_file_sha256": _sha256_file(certificate_path),
        "persisted_count": sum(
            not _is_unscored_priority(value) for value in scores.values()
        ),
    }
    promotion_path = output_path.with_suffix(
        output_path.suffix + ".certified-cache-promotion.json"
    )
    if promotion_path.exists():
        if _load_json_object(promotion_path, "certified cache promotion receipt") != promotion:
            raise ValueError("a different certified cache promotion receipt already exists")
        return promotion_path
    _persist_verified_manual_scores(
        request, scores, receipt, receipt_path, request_path,
        response_path, output_path, review_certificate=certificate,
    )
    _write_json_atomic(promotion_path, promotion)
    return promotion_path


def import_review(
    request_path,
    response_path,
    output_path,
    *,
    persist_verified_cache=False,
):
    request_path = Path(request_path).resolve()
    response_path = Path(response_path).resolve()
    output_path = Path(output_path).resolve()
    request = _load_json_object(request_path, "manual review request")
    response = _load_json_object(response_path, "manual review response")
    if request.get("schema_version") not in {1, 4} or request.get("mode") != "interactive":
        raise ValueError("unsupported manual review request")
    if request.get("schema_version") == 4 or "rubric" in request or "rubric_sha256" in request:
        validate_scoring_rubric(request.get("rubric"), request.get("rubric_sha256"))
    if request.get("schema_version") == 4:
        expected_request_fields = {
            "schema_version", "run_id", "effective_date", "mode",
            "prompt_version", "rules_sha256", "rubric", "rubric_sha256",
            "request_sha256", "item_count",
            "articles", "config_sha256", "no_manual_review_needed",
            "response_contract",
            "rss_fixture", "base_scores",
        }
        if set(request) != expected_request_fields:
            raise ValueError("manual review request has invalid top-level fields")
        if request.get("item_count") != len(request.get("articles") or []):
            raise ValueError("manual review request item_count mismatch")
        if type(request.get("no_manual_review_needed")) is not bool:
            raise ValueError("manual review request has invalid no-manual flag")
        if request["no_manual_review_needed"] is not (request["item_count"] == 0):
            raise ValueError("manual review request no-manual flag mismatch")
        if request.get("response_contract") != manual_review_response_contract():
            raise ValueError("manual review request response contract mismatch")
    expected_request_sha = hashlib.sha256(
        _canonical_json(_request_identity(request)).encode("utf-8")
    ).hexdigest()
    if request.get("request_sha256") != expected_request_sha:
        raise ValueError("manual review request content hash mismatch")
    reviewer, article_by_id, score_by_id = _validate_manual_response(request, response)
    priority_display_by_id = _priority_display_by_id(response)
    priority_industry_review_by_id = _priority_industry_review_by_id(response)
    if request.get("schema_version") == 4:
        fixture, rss_path, base_path = _compile_complete_fixture(
            request_path,
            request,
            article_by_id,
            score_by_id,
            priority_display_by_id,
            priority_industry_review_by_id,
        )
    else:
        fixture = {
            "schema_version": 1,
            "scores": [
                (
                    {
                        "link": article_by_id[request_id]["link"],
                        "review_outcome": "unscored_priority",
                        "priority_display": priority_display_by_id[request_id],
                        "priority_industry_review": priority_industry_review_by_id[request_id],
                    }
                    if _is_unscored_priority(score_by_id[request_id])
                    else {
                        "link": article_by_id[request_id]["link"],
                        "score_data": score_by_id[request_id],
                    }
                )
                for request_id in sorted(article_by_id)
            ],
        }
        rss_path = base_path = None
    _write_json_atomic(output_path, fixture)
    receipt = {
        "schema_version": 1,
        "component": "manual-review-import",
        "request_sha256": request["request_sha256"],
        "request_file_sha256": _sha256_file(request_path),
        "response_file_sha256": _sha256_file(response_path),
        "reviewer": reviewer,
        "run_id": request.get("run_id"),
        "effective_date": request.get("effective_date"),
        "manual_item_count": len(score_by_id),
        "unscored_priority_count": sum(
            _is_unscored_priority(value) for value in score_by_id.values()
        ),
        "total_item_count": len(fixture["scores"]),
        "output": str(output_path),
        "output_sha256": _sha256_file(output_path),
        "validation": "passed",
    }
    if rss_path is not None:
        receipt["rss_fixture_sha256"] = _sha256_file(rss_path)
        receipt["base_scores_sha256"] = _sha256_file(base_path)
    if persist_verified_cache:
        receipt["verified_cache_persisted_count"] = sum(
            not _is_unscored_priority(score_data)
            for score_data in score_by_id.values()
        )
    receipt_path = output_path.with_suffix(output_path.suffix + ".receipt.json")
    _write_json_atomic(receipt_path, receipt)
    if persist_verified_cache:
        _persist_verified_manual_scores(
            request,
            score_by_id,
            receipt,
            receipt_path,
            request_path,
            response_path,
            output_path,
        )
    return fixture, receipt_path


def compile_without_manual_review(request_path, output_path):
    """Compile a fully resolved interactive base without inventing a response."""

    request_path = Path(request_path).resolve()
    output_path = Path(output_path).resolve()
    request = _load_json_object(request_path, "manual review request")
    expected_fields = {
        "schema_version", "run_id", "effective_date", "mode",
        "prompt_version", "rules_sha256", "rubric", "rubric_sha256",
        "request_sha256", "item_count",
        "articles", "config_sha256", "no_manual_review_needed",
        "response_contract",
        "rss_fixture", "base_scores",
    }
    if (
        request.get("schema_version") != 4
        or request.get("mode") != "interactive"
        or set(request) != expected_fields
    ):
        raise ValueError("unsupported no-manual interactive request")
    validate_scoring_rubric(request.get("rubric"), request.get("rubric_sha256"))
    expected_sha = hashlib.sha256(
        _canonical_json(_request_identity(request)).encode("utf-8")
    ).hexdigest()
    if request.get("request_sha256") != expected_sha:
        raise ValueError("manual review request content hash mismatch")
    if (
        request.get("no_manual_review_needed") is not True
        or request.get("item_count") != 0
        or request.get("articles") != []
    ):
        raise ValueError("manual review is still required")
    fixture, rss_path, base_path = _compile_complete_fixture(
        request_path, request, {}, {}
    )
    _write_json_atomic(output_path, fixture)
    receipt = {
        "schema_version": 1,
        "component": "manual-review-import",
        "request_sha256": request["request_sha256"],
        "request_file_sha256": _sha256_file(request_path),
        "response_file_sha256": None,
        "rss_fixture_sha256": _sha256_file(rss_path),
        "base_scores_sha256": _sha256_file(base_path),
        "reviewer": "deterministic",
        "run_id": request.get("run_id"),
        "effective_date": request.get("effective_date"),
        "manual_item_count": 0,
        "total_item_count": len(fixture["scores"]),
        "no_manual_review_needed": True,
        "output": str(output_path),
        "output_sha256": _sha256_file(output_path),
        "validation": "passed",
    }
    receipt_path = output_path.with_suffix(output_path.suffix + ".receipt.json")
    _write_json_atomic(receipt_path, receipt)
    return fixture, receipt_path


def persist_completed_review_cache(request_path, response_path, output_path):
    """Publish already-imported scores only after their source run completed.

    Compilation and cache publication are deliberately separate transactions.
    A production resume may compile before running downstream stages, but its
    scores are reusable only after the terminal operator state is successful.
    """

    request_path = Path(request_path).resolve()
    response_path = Path(response_path).resolve()
    output_path = Path(output_path).resolve()
    receipt_path = output_path.with_suffix(output_path.suffix + ".receipt.json")
    promotion_path = output_path.with_suffix(
        output_path.suffix + ".cache-promotion.json"
    )
    request = _load_json_object(request_path, "manual review request")
    response = _load_json_object(response_path, "manual review response")
    output = _load_json_object(output_path, "compiled scored fixture")
    receipt = _load_json_object(receipt_path, "manual review import receipt")
    if request.get("schema_version") != 4:
        raise ValueError("cache publication requires a complete interactive request")
    validate_scoring_rubric(request.get("rubric"), request.get("rubric_sha256"))
    expected_request_sha = hashlib.sha256(
        _canonical_json(_request_identity(request)).encode("utf-8")
    ).hexdigest()
    if request.get("request_sha256") != expected_request_sha:
        raise ValueError("manual review request content hash mismatch")
    reviewer, article_by_id, score_by_id = _validate_manual_response(
        request, response
    )
    priority_display_by_id = _priority_display_by_id(response)
    priority_industry_review_by_id = _priority_industry_review_by_id(response)
    expected_output, _rss_path, _base_path = _compile_complete_fixture(
        request_path,
        request,
        article_by_id,
        score_by_id,
        priority_display_by_id,
        priority_industry_review_by_id,
    )
    if output != expected_output:
        raise ValueError("compiled scored fixture changed before cache publication")
    expected_receipt = {
        "request_sha256": request["request_sha256"],
        "request_file_sha256": _sha256_file(request_path),
        "response_file_sha256": _sha256_file(response_path),
        "reviewer": reviewer,
        "run_id": request.get("run_id"),
        "effective_date": request.get("effective_date"),
        "output": str(output_path),
        "output_sha256": _sha256_file(output_path),
        "validation": "passed",
    }
    if any(receipt.get(key) != value for key, value in expected_receipt.items()):
        raise ValueError("manual review import receipt changed before cache publication")

    run_dir = request_path.parent.parent
    production_state_path = run_dir / "gemini-production-state.json"
    invocation_state_path = run_dir / "folder-agent-operator-invocation.json"
    if production_state_path.is_file():
        state = _load_json_object(production_state_path, "production operator state")
        # A degraded production attempt is a failed terminal state under the
        # live contract.  Its manual judgment must not become reusable input
        # for a later report.
        allowed_status = {"completed"}
        expected_component = "folder-agent-production-state"
    elif invocation_state_path.is_file():
        state = _load_json_object(invocation_state_path, "Folder-Agent operator state")
        allowed_status = {"completed"}
        expected_component = "folder-agent-full-flow-invocation"
    else:
        raise ValueError("cache publication requires a terminal Folder-Agent state")
    if (
        state.get("component") != expected_component
        or state.get("run_id") != request.get("run_id")
        or state.get("reviewer") != reviewer
        or state.get("status") not in allowed_status
    ):
        raise ValueError("source Folder-Agent run is not successfully completed")

    promotion = {
        "schema_version": 1,
        "component": "manual-review-cache-promotion",
        "validation": "passed",
        "run_id": request.get("run_id"),
        "effective_date": request.get("effective_date"),
        "reviewer": reviewer,
        "request_file_sha256": _sha256_file(request_path),
        "response_file_sha256": _sha256_file(response_path),
        "import_receipt_file_sha256": _sha256_file(receipt_path),
        "output_sha256": _sha256_file(output_path),
        "persisted_count": sum(
            not _is_unscored_priority(score_data)
            for score_data in score_by_id.values()
        ),
    }
    if promotion_path.exists():
        if _load_json_object(promotion_path, "cache promotion receipt") != promotion:
            raise ValueError("a different cache promotion receipt already exists")
        return promotion_path
    _persist_verified_manual_scores(
        request,
        score_by_id,
        receipt,
        receipt_path,
        request_path,
        response_path,
        output_path,
    )
    _write_json_atomic(promotion_path, promotion)
    return promotion_path


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--request", required=True)
    parser.add_argument("--response", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--no-persist-verified-cache", action="store_true")
    parser.add_argument("--persist-certified-cache-if-present", action="store_true")
    promotion_group = parser.add_mutually_exclusive_group()
    promotion_group.add_argument("--persist-completed-cache-only", action="store_true")
    promotion_group.add_argument("--persist-certified-cache-only", action="store_true")
    args = parser.parse_args(argv)
    if args.persist_certified_cache_only:
        receipt = persist_certified_review_cache(
            args.request,
            args.response,
            args.output,
        )
        print(f"MANUAL_REVIEW_CERTIFIED_CACHE_PROMOTION_RECEIPT={receipt}")
        return
    if args.persist_completed_cache_only:
        receipt = persist_completed_review_cache(
            args.request,
            args.response,
            args.output,
        )
        print(f"MANUAL_REVIEW_CACHE_PROMOTION_RECEIPT={receipt}")
        return
    _, receipt = import_review(
        args.request,
        args.response,
        args.output,
        persist_verified_cache=not args.no_persist_verified_cache,
    )
    print(f"MANUAL_REVIEW_IMPORT_RECEIPT={receipt}")
    if args.persist_certified_cache_if_present:
        certificate_path = (
            Path(args.request).resolve().parent / "review-completion-certificate.json"
        )
        if certificate_path.is_file():
            cert_receipt = persist_certified_review_cache(
                args.request,
                args.response,
                args.output,
            )
            print(f"MANUAL_REVIEW_CERTIFIED_CACHE_PROMOTION_RECEIPT={cert_receipt}")


if __name__ == "__main__":
    main()
