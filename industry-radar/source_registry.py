"""Validated source metadata for provenance-aware industry intelligence."""

import re
from pathlib import Path
from urllib.parse import urlsplit

import yaml

from event_contract import INDUSTRIAL_EVENT_TYPES


SOURCE_TIERS = {"T0", "T1", "T2", "T3"}
SOURCE_LANES = {"evidence", "discovery", "research"}
SOURCE_ADAPTERS = {"rss", "official_newsroom", "official_space_newsroom"}
TRADE_ELIGIBILITY = {True, False, "conditional"}
AUTHORITY_TYPES = INDUSTRIAL_EVENT_TYPES
EXPECTED_CADENCES = {"daily", "weekly", "monthly", "irregular"}


class SourceRegistryError(ValueError):
    pass


def _string_list(value, field, source_id, *, allow_empty=False):
    if not isinstance(value, list) or (not allow_empty and not value):
        raise SourceRegistryError(
            f"source {source_id!r} {field} must be a list"
            + ("" if allow_empty else " with at least one item")
        )
    if any(not isinstance(item, str) or not item.strip() for item in value):
        raise SourceRegistryError(
            f"source {source_id!r} {field} must contain non-empty strings"
        )
    return [item.strip() for item in value]


def load_source_registry(config):
    """Return entries keyed by URL and enforce adapter/metadata alignment."""
    raw_entries = config.get("source_registry")
    registry_file = config.get("source_registry_file")
    if raw_entries is not None and registry_file is not None:
        raise SourceRegistryError(
            "configure source_registry or source_registry_file, not both"
        )
    if registry_file is not None:
        if not isinstance(registry_file, str) or not registry_file.strip():
            raise SourceRegistryError("source_registry_file must be non-empty")
        path = Path(registry_file)
        if not path.is_absolute():
            path = Path(__file__).resolve().parent / path
        try:
            payload = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError) as error:
            raise SourceRegistryError(
                f"cannot load source_registry_file {path}: {error}"
            ) from error
        raw_entries = (
            payload.get("source_registry") if isinstance(payload, dict) else payload
        )
    feeds = config.get("rss_feeds", [])
    official_newsrooms = config.get("official_newsrooms", [])
    official_space_newsrooms = config.get("official_space_newsrooms", [])
    if raw_entries is None:
        if feeds:
            raise SourceRegistryError(
                "source registry alignment failed: rss_feeds are configured "
                "without source_registry metadata"
            )
        return {}
    if not isinstance(raw_entries, list):
        raise SourceRegistryError("source_registry must be a list")
    registry = {}
    seen_ids = set()
    for index, raw in enumerate(raw_entries):
        if not isinstance(raw, dict):
            raise SourceRegistryError(f"source_registry[{index}] must be an object")
        source_id = raw.get("id")
        if not isinstance(source_id, str) or not re.fullmatch(
            r"[a-z0-9][a-z0-9_-]*", source_id
        ):
            raise SourceRegistryError(f"source_registry[{index}] has invalid id")
        if source_id in seen_ids:
            raise SourceRegistryError(f"duplicate source id {source_id!r}")
        seen_ids.add(source_id)
        url = raw.get("url")
        if not isinstance(url, str) or not url.startswith(("https://", "http://")):
            raise SourceRegistryError(f"source {source_id!r} has invalid url")
        if url in registry:
            raise SourceRegistryError(f"duplicate source url {url!r}")
        adapter = raw.get("adapter")
        tier = raw.get("tier")
        lane = raw.get("lane")
        if adapter not in SOURCE_ADAPTERS:
            raise SourceRegistryError(f"source {source_id!r} has invalid adapter")
        if tier not in SOURCE_TIERS:
            raise SourceRegistryError(f"source {source_id!r} has invalid tier")
        if lane not in SOURCE_LANES:
            raise SourceRegistryError(f"source {source_id!r} has invalid lane")
        trade_eligible = raw.get("trade_eligible")
        if trade_eligible not in TRADE_ELIGIBILITY:
            raise SourceRegistryError(
                f"source {source_id!r} has invalid trade_eligible"
            )
        if tier in {"T2", "T3"} and trade_eligible is not False:
            raise SourceRegistryError(
                f"source {source_id!r} secondary/social evidence cannot be trade eligible"
            )
        requires_corroboration = raw.get("requires_corroboration")
        if type(requires_corroboration) is not bool:
            raise SourceRegistryError(
                f"source {source_id!r} requires_corroboration must be boolean"
            )
        publisher_identity = raw.get("publisher_identity")
        issuer_identity = raw.get("issuer_identity")
        if trade_eligible == "conditional":
            for field, value in (
                ("publisher_identity", publisher_identity),
                ("issuer_identity", issuer_identity),
            ):
                if not isinstance(value, str) or not value.strip():
                    raise SourceRegistryError(
                        f"source {source_id!r} conditional {field} must be a "
                        "non-empty audited identity"
                    )
            _string_list(
                raw.get("identity_aliases"),
                "identity_aliases",
                source_id,
            )
        cadence = raw.get("expected_cadence")
        if cadence not in EXPECTED_CADENCES:
            raise SourceRegistryError(
                f"source {source_id!r} has invalid expected_cadence"
            )
        entry = dict(raw)
        if "official_hosts" in raw:
            hosts = _string_list(raw["official_hosts"], "official_hosts", source_id)
            if any(not re.fullmatch(r"[a-z0-9]+(?:[.-][a-z0-9]+)*\.[a-z]{2,}", host)
                   for host in hosts):
                raise SourceRegistryError(f"source {source_id!r} has invalid official_hosts")
            if (urlsplit(url).hostname or "").lower().removeprefix("www.") not in hosts:
                raise SourceRegistryError(f"source {source_id!r} feed host is not audited")
            entry["official_hosts"] = hosts
        entry["domains"] = _string_list(raw.get("domains"), "domains", source_id)
        entry["authority_for"] = _string_list(
            raw.get("authority_for", []),
            "authority_for",
            source_id,
            allow_empty=True,
        )
        if "identity_aliases" in raw:
            entry["identity_aliases"] = _string_list(
                raw["identity_aliases"],
                "identity_aliases",
                source_id,
            )
        if "audited_platform_aliases" in raw:
            entry["audited_platform_aliases"] = _string_list(
                raw["audited_platform_aliases"],
                "audited_platform_aliases",
                source_id,
            )
        unknown_authority = set(entry["authority_for"]) - AUTHORITY_TYPES
        if unknown_authority:
            raise SourceRegistryError(
                f"source {source_id!r} has unsupported authority_for values: "
                + ", ".join(sorted(unknown_authority))
            )
        if tier == "T0" and not entry["authority_for"]:
            raise SourceRegistryError(
                f"source {source_id!r} T0 authority_for must not be empty"
            )
        registry[url] = entry

    feed_urls = list(feeds)
    registry_rss_urls = [
        url for url, entry in registry.items() if entry["adapter"] == "rss"
    ]
    if len(feed_urls) != len(set(feed_urls)):
        raise SourceRegistryError("source registry alignment failed: duplicate rss_feeds")
    if set(feed_urls) != set(registry_rss_urls):
        missing = sorted(set(feed_urls) - set(registry_rss_urls))
        extra = sorted(set(registry_rss_urls) - set(feed_urls))
        raise SourceRegistryError(
            "source registry alignment failed: "
            f"unregistered={missing}, registry_only={extra}"
        )
    registered_newsrooms = [
        url
        for url, entry in registry.items()
        if entry["adapter"] == "official_newsroom"
    ]
    if not isinstance(official_newsrooms, list) or any(
        not isinstance(url, str) or not url.strip()
        for url in official_newsrooms
    ):
        raise SourceRegistryError("official_newsrooms must be a list of URLs")
    if len(official_newsrooms) != len(set(official_newsrooms)):
        raise SourceRegistryError(
            "source registry alignment failed: duplicate official_newsrooms"
        )
    if set(official_newsrooms) != set(registered_newsrooms):
        missing = sorted(set(official_newsrooms) - set(registered_newsrooms))
        extra = sorted(set(registered_newsrooms) - set(official_newsrooms))
        raise SourceRegistryError(
            "official newsroom registry alignment failed: "
            f"unregistered={missing}, registry_only={extra}"
        )
    registered_space_newsrooms = [
        url
        for url, entry in registry.items()
        if entry["adapter"] == "official_space_newsroom"
    ]
    if not isinstance(official_space_newsrooms, list) or any(
        not isinstance(url, str) or not url.strip()
        for url in official_space_newsrooms
    ):
        raise SourceRegistryError(
            "official_space_newsrooms must be a list of URLs"
        )
    if len(official_space_newsrooms) != len(set(official_space_newsrooms)):
        raise SourceRegistryError(
            "source registry alignment failed: duplicate official_space_newsrooms"
        )
    if set(official_space_newsrooms) != set(registered_space_newsrooms):
        missing = sorted(
            set(official_space_newsrooms) - set(registered_space_newsrooms)
        )
        extra = sorted(
            set(registered_space_newsrooms) - set(official_space_newsrooms)
        )
        raise SourceRegistryError(
            "official space newsroom registry alignment failed: "
            f"unregistered={missing}, registry_only={extra}"
        )
    return registry


def _metadata(entry):
    metadata = {
        "source_id": entry["id"],
        "source_tier": entry["tier"],
        "source_lane": entry["lane"],
        "source_domains": list(entry["domains"]),
        "authority_for": list(entry["authority_for"]),
        "trade_eligible": entry["trade_eligible"],
        "requires_corroboration": entry["requires_corroboration"],
        "expected_cadence": entry["expected_cadence"],
    }
    for field in ("publisher_identity", "issuer_identity"):
        value = entry.get(field)
        if isinstance(value, str) and value.strip():
            metadata[field] = value.strip()
    for field in ("identity_aliases", "audited_platform_aliases", "official_hosts"):
        value = entry.get(field)
        if isinstance(value, list):
            metadata[field] = list(value)
    return metadata


def _normalized_host(value):
    try:
        host = (urlsplit(str(value or "")).hostname or "").lower()
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


def _matches_official_launch(title, url, entry):
    """Match a complete issuer-led release headline to its announcement slug."""
    if entry["tier"] != "T1" or "product_launch" not in entry["authority_for"]:
        return False
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or parsed.netloc != parsed.hostname
            or parsed.query or parsed.fragment or not parsed.path.isascii()):
        return False
    match = re.fullmatch(
        r"(.+?) (?:releases|launches|introduces) ([a-z0-9]+(?:[ .-][a-z0-9]+)+)(?:: .+)?",
        title.strip(), flags=re.ASCII | re.IGNORECASE,
    )
    if not match or match[1].casefold() not in {
        alias.casefold() for alias in entry.get("identity_aliases", ())
    }:
        return False
    product = match[2].lower()
    if re.search(r"\b(and|or|vs|versus)\b", product):
        return False
    slug = re.sub(r"[ .]", "-", product)
    return bool(re.fullmatch(
        r"/(?:index|news|blog|innovation-and-ai)(?:/[a-z0-9-]+)*/introducing-"
        + re.escape(slug) + r"/?", parsed.path
    ))


def _registered_primary_references(article, registry):
    """Classify explicit links to configured T0/T1 domains without guessing."""
    primary_by_host = {}
    for entry in registry.values():
        if entry["tier"] not in {"T0", "T1"}:
            continue
        host = _normalized_host(entry["url"])
        if host:
            primary_by_host.setdefault(host, []).append(entry)

    references = []
    for reference_url in article.get("reference_urls") or []:
        matches = primary_by_host.get(_normalized_host(reference_url), [])
        # Ambiguous domain ownership fails closed.
        if len(matches) != 1:
            continue
        entry = matches[0]
        references.append(
            {
                "url": str(reference_url),
                "source_id": entry["id"],
                "source_tier": entry["tier"],
                "authority_for": list(entry["authority_for"]),
            }
        )
        if _matches_official_launch(str(article.get("title") or ""), reference_url, entry):
            references[-1]["exact_launch"] = True
    return references


def enrich_articles(articles, registry):
    enriched = []
    for article in articles:
        copied = dict(article)
        # Host authorization comes only from the checked-in registry, never
        # publisher/feed/fixture fields (including obsolete captured metadata).
        copied.pop("official_hosts", None)
        url = copied.get("feed_url")
        if url in registry:
            copied.update(_metadata(registry[url]))
        elif registry:
            raise SourceRegistryError(
                f"article {copied.get('title', '<untitled>')!r} lacks a registered feed_url"
            )
        copied.pop("registered_primary_references", None)
        registered_references = _registered_primary_references(copied, registry)
        if registered_references:
            copied["registered_primary_references"] = registered_references
        enriched.append(copied)
    return enriched


def enrich_health(health, registry):
    enriched = []
    for item in health:
        copied = dict(item)
        url = copied.get("url")
        if url not in registry:
            if registry:
                raise SourceRegistryError(f"health entry has unregistered url {url!r}")
        else:
            copied.update(_metadata(registry[url]))
        enriched.append(copied)
    return enriched
