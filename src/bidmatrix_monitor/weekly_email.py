from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
import hashlib
import html
import json
import os
import re
import time
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse
from urllib.request import Request, urlopen

from dotenv import load_dotenv

from .weekly import build_weekly_digest


class WeeklyEmailError(RuntimeError):
    """Raised when weekly email preview or test delivery cannot continue."""


WEEKLY_EMAIL_TARGET_ITEMS = 5
WEEKLY_EMAIL_MINIMUM_EXTERNAL_ITEMS = 5
WEEKLY_EMAIL_FALLBACK_DAYS = 7
WEEKLY_EMAIL_MAX_BCC_RECIPIENTS = 49
WEEKLY_EMAIL_SITE_URL = "https://www.bid-matrix.com"
WEEKLY_EMAIL_COMPANY_ADDRESS = (
    "Bid Matrix Pte. Ltd. · 8 Eu Tong Sen Street, #16-81, The Central, Singapore 059818"
)
WEEKLY_EMAIL_LAUNCH_DATE = date(2026, 9, 28)
WEEKLY_EMAIL_LAUNCH_INTRO = (
    "Hi everyone! 👋 Ksenia here, Marketing Manager at BidMatrix.\n\n"
    "Thanks to vibe coding, we no longer need to browse dozens of industry publications or scroll through "
    "LinkedIn to stay up to date. I’ve automated the process of finding and selecting important news, so every "
    "week we can receive a short digest with the developments that are genuinely worth knowing about. 📰\n\n"
    "From now on, this industry news digest will arrive automatically every Monday. It will help us spot market "
    "changes earlier, follow competitors, and keep emerging trends in mind as we plan and improve our work. 🚀\n\n"
    "I’d love to hear your feedback and suggestions. Let’s make this digest as useful as possible for the whole team. 💡"
)
WEEKLY_EMAIL_PUBLIC_LAUNCH_INTRO = (
    "Hello from BidMatrix! 👋\n\n"
    "This is the BidMatrix Weekly Growth Brief — our weekly roundup of the most important news across "
    "programmatic advertising, app growth, measurement, AI, and media buying.\n\n"
    "Every week, we’ll share a short selection of industry developments worth knowing, with context on "
    "what they mean for marketers. It’s designed to help you stay current without spending hours following "
    "industry feeds."
)


def build_weekly_email_preview(
    report_dir: str | Path,
    days: int = 7,
    *,
    run_date: date | None = None,
    source_report_dir: str | Path | None = None,
) -> tuple[Path, Path, Path, dict[str, Any]]:
    output_dir = Path(report_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    output_date = run_date or date.today()

    digest_source_dir = Path(source_report_dir) if source_report_dir else output_dir
    digest = select_weekly_email_digest(digest_source_dir, days, output_date)
    digest = {
        **digest,
        "run_date": output_date.isoformat(),
        "email_subject": weekly_email_subject(digest),
        "include_launch_intro": output_date == WEEKLY_EMAIL_LAUNCH_DATE,
        "include_public_launch_intro": _public_intro_enabled(output_date),
    }

    stem = f"weekly-email-preview-{output_date.isoformat()}"
    html_path = output_dir / f"{stem}.html"
    text_path = output_dir / f"{stem}.txt"
    manifest_path = output_dir / f"{stem}.json"
    manifest = build_weekly_email_manifest(digest, output_date, html_path, text_path, days)
    digest = {**digest, "email_preview": manifest}

    html_path.write_text(render_weekly_email_html(digest), encoding="utf-8")
    text_path.write_text(render_weekly_email_text(digest), encoding="utf-8")
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return html_path, text_path, manifest_path, digest


def select_weekly_email_digest(digest_source_dir: Path, days: int, output_date: date) -> dict[str, Any]:
    digest = build_weekly_digest(digest_source_dir, days, run_date=output_date)
    public = _env_flag("WEEKLY_EMAIL_PUBLIC_LAUNCH")
    if public:
        path = Path(__file__).resolve().parents[2] / "config" / "public_editions" / f"{output_date}.json"
        picks = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
        picks = [item for item in picks if item.get("url", "").startswith("https://")
                 and _pipeline_quality_rank({"published_date": item.get("date")}, output_date)[0]]
        digest = {**digest, "what_actually_happened": _merge_distinct_developments(
            [item for item in picks if not _mentions_competitor(item)], _top_items(digest))}
    if len(_top_items(digest)) < WEEKLY_EMAIL_TARGET_ITEMS:
        archived = _recent_telegram_developments(digest_source_dir, output_date)
        if public:
            archived = [item for item in archived if not _mentions_competitor(item)]
        if archived:
            combined = _merge_distinct_developments(_top_items(digest), archived)
            digest = {
                **digest,
                "what_actually_happened": combined,
                "week_in_one_line": _email_week_in_one_line(combined),
                "limited_signal_volume": len(combined) < WEEKLY_EMAIL_MINIMUM_EXTERNAL_ITEMS,
                "why_it_matters_for_bidmatrix": _unique_text([item.get("why_it_matters") or "" for item in combined])[:2],
            }
    if len(_top_items(digest)) < WEEKLY_EMAIL_TARGET_ITEMS:
        digest = _prefer_pipeline_selected_digest_items(
            digest,
            digest_source_dir,
            max(days, WEEKLY_EMAIL_FALLBACK_DAYS),
            output_date,
        )
    else:
        diagnostics = dict(digest.get("diagnostics") or {})
        diagnostics["weekly_email_selection_source"] = "weekly_digest"
        digest = {**digest, "diagnostics": diagnostics}
    final = _top_items(digest)
    if public:
        digest.update(what_actually_happened=final, week_in_one_line=_email_week_in_one_line(final),
                      why_it_matters_for_bidmatrix=[item["why_it_matters"] for item in final if item.get("why_it_matters")],
                      limited_signal_volume=len(final) < WEEKLY_EMAIL_MINIMUM_EXTERNAL_ITEMS)
    return {**digest, "item_count": len(final)}


def _recent_telegram_developments(report_dir: Path, output_date: date) -> list[dict[str, Any]]:
    cutoff = output_date - timedelta(days=WEEKLY_EMAIL_FALLBACK_DAYS)
    items = []
    for path in sorted(report_dir.glob("bidmatrix-weekly-digest-*.json"), reverse=True):
        try:
            edition = date.fromisoformat(path.stem.removeprefix("bidmatrix-weekly-digest-"))
            if not cutoff <= edition <= output_date:
                continue
            data = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            continue
        for item in data.get("what_actually_happened") or []:
            if not isinstance(item, dict) or not item.get("company") or not item.get("event"):
                continue
            url = urlparse(str(item.get("url") or ""))
            published = _pipeline_item_date({"published_date": item.get("date")})
            if url.scheme in {"https", "http"} and url.hostname and published and cutoff <= published <= output_date:
                items.append(item)
    return items


def build_weekly_email_manifest(
    digest: dict[str, Any],
    output_date: date,
    html_path: Path,
    text_path: Path,
    days: int,
) -> dict[str, Any]:
    items = _top_items(digest)
    items_count = len(items)
    minimum_external_items = WEEKLY_EMAIL_MINIMUM_EXTERNAL_ITEMS
    external_send_ready = items_count >= minimum_external_items and not bool(digest.get("limited_signal_volume"))
    approval_required = _env_flag("WEEKLY_EMAIL_REQUIRE_APPROVAL")
    approved = not approval_required or _env_flag("WEEKLY_EMAIL_APPROVED")
    return {
        "status": "ready_to_send",
        "approval_required": approval_required,
        "approved": approved,
        "send_approval_enforced": approval_required,
        "approved_by": None,
        "approved_at": None,
        "external_send_ready": external_send_ready,
        "recommended_audience": "internal_team",
        "run_date": str(digest.get("run_date") or output_date.isoformat()),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "preview_files": {
            "html": str(html_path),
            "text": str(text_path),
        },
        "email_subject": str(digest.get("email_subject") or weekly_email_subject(digest)),
        "items_count": items_count,
        "minimum_external_items": minimum_external_items,
        "limited_signal_volume": bool(digest.get("limited_signal_volume")),
        "days": days,
        "selected_items": [
            {
                "company": _company(item),
                "event": _event(item),
                "source": _url_or_source(item),
            }
            for item in items[:WEEKLY_EMAIL_TARGET_ITEMS]
        ],
    }


def _prefer_pipeline_selected_digest_items(
    digest: dict[str, Any],
    report_dir: Path,
    days: int,
    output_date: date,
) -> dict[str, Any]:
    pipeline_items = _load_pipeline_selected_items(report_dir, days, output_date)
    if not pipeline_items:
        return digest

    source_item_count = len(pipeline_items)
    quality_items = [
        item
        for item in pipeline_items
        if _is_quality_fallback_item(item) and _pipeline_quality_rank(item, output_date)[0] > 0
        and not (_env_flag("WEEKLY_EMAIL_PUBLIC_LAUNCH") and _mentions_competitor(item))
    ]
    quality_items.sort(key=lambda item: _pipeline_quality_rank(item, output_date), reverse=True)
    quality_items = _dedupe_pipeline_items(quality_items)
    priority_items = _distinct_pipeline_company_items(_priority_pipeline_company_items(quality_items))
    fallback_items = _quality_fallback_pipeline_items(quality_items, priority_items)
    selected_items = _distinct_pipeline_company_items(priority_items + fallback_items)[:WEEKLY_EMAIL_TARGET_ITEMS]
    developments = _email_developments_from_pipeline_items(selected_items)
    if not developments:
        diagnostics = dict(digest.get("diagnostics") or {})
        diagnostics.update(
            {
                "weekly_email_selection_source": "pipeline_selected_items",
                "weekly_email_selected_items_count": 0,
                "weekly_email_unrecognized_company_items_skipped": source_item_count,
                "weekly_email_target_items": WEEKLY_EMAIL_TARGET_ITEMS,
                "weekly_email_minimum_external_items": WEEKLY_EMAIL_MINIMUM_EXTERNAL_ITEMS,
            }
        )
        return {**digest, "diagnostics": diagnostics}

    telegram_items = [item for item in _top_items(digest) if item.get("date") and item.get("url")]
    developments = _merge_distinct_developments(telegram_items, developments)

    diagnostics = dict(digest.get("diagnostics") or {})
    diagnostics.update(
        {
            "weekly_email_selection_source": "pipeline_selected_items",
            "weekly_email_selected_items_count": len(developments),
            "weekly_email_base_weekly_items_count": len(_top_items(digest)),
            "weekly_email_priority_items_count": len(priority_items),
            "weekly_email_fallback_items_count": len(selected_items) - len(priority_items),
            "weekly_email_unrecognized_company_items_skipped": source_item_count - len(selected_items),
            "weekly_email_target_items": WEEKLY_EMAIL_TARGET_ITEMS,
            "weekly_email_minimum_external_items": WEEKLY_EMAIL_MINIMUM_EXTERNAL_ITEMS,
        }
    )
    return {
        **digest,
        "item_count": len(developments),
        "limited_signal_volume": len(developments) < WEEKLY_EMAIL_MINIMUM_EXTERNAL_ITEMS,
        "week_in_one_line": _email_week_in_one_line(developments),
        "what_actually_happened": developments,
        "why_it_matters_for_bidmatrix": _unique_text(
            [_clean_sentence(item.get("why_it_matters") or item.get("market_context") or "", 220) for item in developments]
        )[:2],
        "diagnostics": diagnostics,
    }


def _merge_distinct_developments(
    primary: list[dict[str, Any]],
    fallback: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    selected: list[dict[str, Any]] = []
    seen_companies: set[str] = set()
    seen_urls: set[str] = set()
    for item in [*primary, *fallback]:
        company_key = _company_dedupe_key(_company(item))
        url = _url_or_source(item).split("?", 1)[0].rstrip("/").lower()
        if company_key and company_key in seen_companies:
            continue
        if url and url in seen_urls:
            continue
        selected.append(item)
        if company_key:
            seen_companies.add(company_key)
        if url:
            seen_urls.add(url)
        if len(selected) >= WEEKLY_EMAIL_TARGET_ITEMS:
            break
    return selected


def _load_pipeline_selected_items(report_dir: Path, days: int, output_date: date) -> list[dict[str, Any]]:
    cutoff = output_date - timedelta(days=max(1, days) - 1)
    selected: list[dict[str, Any]] = []
    for path in sorted(report_dir.glob("bidmatrix-monitor-*-curated.json"), reverse=True):
        report_date = _date_from_daily_curated_filename(path)
        if report_date is None or report_date < cutoff or report_date > output_date:
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            continue
        for key in (
            "daily_digest_items",
            "daily_signals",
            "adjacent_watchlist",
            "top_news",
            "actually_new_today",
            "partner_signals",
            "competitor_moves",
            "fresh_weak_confidence",
        ):
            for item in data.get(key, []):
                if isinstance(item, dict):
                    enriched = dict(item)
                    enriched.setdefault("_weekly_email_source_report", str(path))
                    enriched.setdefault("_weekly_email_source_report_date", report_date.isoformat())
                    enriched.setdefault("_weekly_email_source_section", key)
                    selected.append(enriched)
    return selected


def _date_from_daily_curated_filename(path: Path) -> date | None:
    prefix = "bidmatrix-monitor-"
    suffix = "-curated.json"
    name = path.name
    if not name.startswith(prefix) or not name.endswith(suffix):
        return None
    try:
        return datetime.strptime(name[len(prefix) : -len(suffix)], "%Y-%m-%d").date()
    except ValueError:
        return None


def _dedupe_pipeline_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    selected: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    seen_company_topics: set[tuple[str, str]] = set()
    for item in items:
        url = str(item.get("url") or item.get("source_url") or "").split("?", 1)[0].rstrip("/").lower()
        company = _company_from_pipeline_item(item).lower()
        topic = _topic_key(item)
        key = (company, topic)
        if url and url in seen_urls:
            continue
        if company and topic and key in seen_company_topics:
            continue
        selected.append(item)
        if url:
            seen_urls.add(url)
        if company and topic:
            seen_company_topics.add(key)
    return selected


def _distinct_pipeline_company_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    selected: list[dict[str, Any]] = []
    seen_companies: set[str] = set()
    for item in items:
        company_key = _company_dedupe_key(_company_from_pipeline_item(item))
        if company_key and company_key in seen_companies:
            continue
        selected.append(item)
        if company_key:
            seen_companies.add(company_key)
    return selected


def _priority_pipeline_company_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    priority_keys = _weekly_email_priority_company_keys()
    return [item for item in items if _matches_priority_company(_company_from_pipeline_item(item), priority_keys)]


def _quality_fallback_pipeline_items(
    items: list[dict[str, Any]],
    priority_items: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    fallback_needed = max(0, WEEKLY_EMAIL_TARGET_ITEMS - len(priority_items))
    if fallback_needed == 0:
        return []
    priority_keys = {_company_dedupe_key(_company_from_pipeline_item(item)) for item in priority_items}
    fallback: list[dict[str, Any]] = []
    for item in items:
        company_key = _company_dedupe_key(_company_from_pipeline_item(item))
        if not company_key or company_key in priority_keys:
            continue
        if not _is_quality_fallback_item(item):
            continue
        fallback.append(item)
        priority_keys.add(company_key)
        if len(fallback) >= fallback_needed:
            break
    return fallback


def _is_quality_fallback_item(item: dict[str, Any]) -> bool:
    page_type = str(item.get("page_type") or "").strip().lower()
    if page_type and page_type not in {"news_article", "press_release", "report_page", "thought_leadership"}:
        return False
    source_type = str(item.get("source_type") or "").strip().lower()
    if source_type and source_type not in {"industry_media", "official_company"}:
        return False
    score = _int_value(item.get("score"))
    if score is not None and score < 8:
        return False
    url = str(item.get("url") or item.get("source_url") or "").strip()
    domain = urlparse(url).netloc.lower().removeprefix("www.")
    if not domain or domain.startswith("status.") or domain not in _weekly_email_high_signal_domains():
        return False
    description = str(item.get("what_happened") or item.get("summary") or "").strip()
    minimum_description_length = 60 if page_type or source_type else 35
    return len(description) >= minimum_description_length


def _pipeline_quality_rank(item: dict[str, Any], output_date: date) -> tuple[int, int, int]:
    published = _pipeline_item_date(item)
    age_days = (output_date - published).days if published else WEEKLY_EMAIL_FALLBACK_DAYS + 1
    if 0 <= age_days <= WEEKLY_EMAIL_FALLBACK_DAYS:
        freshness_rank = 3
    else:
        freshness_rank = 0
    confidence_rank = {"high": 2, "medium": 1}.get(str(item.get("confidence") or "medium").lower(), 0)
    return (freshness_rank, _int_value(item.get("score")) or 0, confidence_rank)


def _pipeline_item_date(item: dict[str, Any]) -> date | None:
    value = str(item.get("published_date") or "").strip()
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


@lru_cache(maxsize=1)
def _weekly_email_high_signal_domains() -> frozenset[str]:
    config_path = Path(__file__).resolve().parents[2] / "config" / "priority_sources.json"
    data = json.loads(config_path.read_text(encoding="utf-8"))
    return frozenset(str(value).strip().lower() for value in data.get("high_signal_domains", []) if str(value).strip())


@lru_cache(maxsize=1)
def _weekly_email_priority_company_keys() -> frozenset[str]:
    config_dir = Path(__file__).resolve().parents[2] / "config"
    names: list[str] = []
    competitors = json.loads((config_dir / "tracked_competitors.json").read_text(encoding="utf-8"))
    companies = json.loads((config_dir / "tracked_companies.json").read_text(encoding="utf-8"))
    names.extend(str(value) for value in competitors)
    names.extend(str(value) for value in companies.get("partners", []))
    names.extend(str(value) for value in companies.get("watchlist", []))
    return frozenset(_company_dedupe_key(name) for name in names if _company_dedupe_key(name))


def _matches_priority_company(company: str, priority_keys: frozenset[str]) -> bool:
    company_key = _company_dedupe_key(company)
    if not company_key:
        return False
    return any(
        company_key == known
        or known.startswith(f"{company_key} ")
        or company_key.startswith(f"{known} ")
        for known in priority_keys
    )


def _email_developments_from_pipeline_items(items: list[dict[str, Any]]) -> list[dict[str, str]]:
    developments = []
    for item in items:
        company = _company_from_pipeline_item(item)
        developments.append(
            {
                "company": company,
                "event": _clean_sentence(item.get("what_happened") or item.get("summary") or item.get("title"), 220),
                "source": _source_from_pipeline_item(item),
                "date": str(item.get("published_date") or "").strip() or None,
                "url": str(item.get("url") or item.get("source_url") or "").strip() or None,
                "summary": _clean_sentence(item.get("summary") or item.get("what_happened") or item.get("title"), 190),
                "why_now": _clean_sentence(item.get("why_now") or item.get("why_it_matters") or item.get("summary"), 170),
                "market_context": _clean_sentence(
                    item.get("market_context") or item.get("why_it_matters") or item.get("why_now") or item.get("summary"),
                    170,
                ),
                "why_it_matters": _clean_sentence(
                    item.get("why_it_matters_for_bidmatrix")
                    or item.get("bidmatrix_angle")
                    or item.get("why_it_matters")
                    or item.get("summary"),
                    170,
                ),
                "content_angle": _clean_sentence(
                    item.get("content_angle")
                    or item.get("linkedin_post_angle")
                    or item.get("partner_or_sales_action")
                    or item.get("concrete_action")
                    or item.get("summary"),
                    170,
                ),
                "pr_angle": _clean_sentence(item.get("pr_angle") or item.get("why_now") or item.get("summary"), 170),
                "watch": _clean_sentence(item.get("watch_next") or item.get("concrete_action") or item.get("summary"), 150),
            }
        )
    return [item for item in developments if item["event"]]


def _company_from_pipeline_item(item: dict[str, Any]) -> str:
    company = str(item.get("company_or_topic") or "").strip()
    companies = [str(value).strip() for value in item.get("mentioned_companies", []) if str(value).strip()]
    if company and not _looks_like_topic_subject(company):
        return _clean_sentence(company, 80).rstrip(".")
    if companies:
        return _clean_sentence(companies[0], 80).rstrip(".")
    if company:
        return _clean_sentence(company, 80).rstrip(".")
    return _clean_sentence(str(item.get("title") or "Company").split(" ", 1)[0], 80).rstrip(".")


def _looks_like_topic_subject(value: str) -> bool:
    text = str(value or "").strip().lower()
    if not text:
        return False
    if "/" in text:
        return True
    topic_terms = (
        "automation",
        "measurement",
        "media buying",
        "creative",
        "agentic",
        "attribution",
        "fraud",
        "privacy",
        "programmatic",
        "ad tech",
        "adtech",
        "antitrust",
        "remedies",
        "guarantees",
        "integration",
        "expansion",
    )
    return any(term in text for term in topic_terms)


def _source_from_pipeline_item(item: dict[str, Any]) -> str:
    return str(item.get("source_label") or item.get("source") or item.get("source_domain") or "source").strip()


def _topic_key(item: dict[str, Any]) -> str:
    text = " ".join(
        [
            str(item.get("signal_type") or ""),
            str(item.get("title") or ""),
            str(item.get("summary") or ""),
            str(item.get("why_now") or ""),
            " ".join(str(value) for value in item.get("hot_topics", []) or []),
        ]
    ).lower()
    for key, terms in (
        ("measurement", ("measurement", "attribution", "incrementality", "skan", "mmp")),
        ("fraud", ("fraud", "invalid traffic", "traffic quality", "brand safety")),
        ("ctv", ("ctv", "streaming", "tv")),
        ("ai", ("ai", "agentic", "automation", "optimization")),
        ("programmatic", ("programmatic", "dsp", "ssp", "inventory", "marketplace")),
        ("partnership", ("partner", "integration", "agency")),
    ):
        if any(term in text for term in terms):
            return key
    return "other"


def _email_week_in_one_line(developments: list[dict[str, str]]) -> str:
    companies = [item["company"] for item in developments[:3] if item.get("company")]
    if len(companies) >= 3:
        return f"This week's clearest moves came from {companies[0]}, {companies[1]}, and {companies[2]}."
    if companies:
        return f"This week's clearest moves came from {', '.join(companies)}."
    return "This week's clearest moves show where app growth and adtech teams are putting buyer attention."


def _unique_text(values: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        text = " ".join(str(value).split()).strip()
        if not text or text.lower() in seen:
            continue
        seen.add(text.lower())
        result.append(text)
    return result


def send_weekly_email_test(
    manifest_path: str | Path,
    *,
    dry_run: bool = False,
    env_path: str | Path | None = None,
) -> dict[str, Any]:
    if env_path:
        load_dotenv(dotenv_path=env_path)
    else:
        load_dotenv()
    manifest_file = Path(manifest_path)
    manifest = _load_manifest(manifest_file)
    html_path = _manifest_preview_path(manifest_file, manifest, "html")
    text_path = _manifest_preview_path(manifest_file, manifest, "text")

    subject = str(manifest.get("email_subject") or "BidMatrix Weekly Growth Brief")
    recipient_value = _weekly_email_recipient_value()
    segment_id = os.environ.get("WEEKLY_EMAIL_SEGMENT_ID", "").strip()
    skip_reason = _weekly_email_send_skip_reason(manifest)
    if skip_reason and not dry_run:
        return {
            "mode": "skipped",
            "skip_reason": skip_reason,
            "to": recipient_value,
            "recipients": _optional_email_recipients(recipient_value),
            "from": os.environ.get("WEEKLY_EMAIL_FROM", "").strip(),
            "subject": subject,
            "manifest_path": str(manifest_file),
            "html_path": str(html_path),
            "text_path": str(text_path),
            "approval_required": bool(manifest.get("approval_required")),
            "approved": bool(manifest.get("approved")),
            "recommended_audience": manifest.get("recommended_audience"),
            "items_count": manifest.get("items_count"),
            "minimum_external_items": manifest.get("minimum_external_items"),
            "external_send_ready": manifest.get("external_send_ready"),
        }

    sender = _required_env("WEEKLY_EMAIL_FROM")
    reply_to = os.environ.get("WEEKLY_EMAIL_REPLY_TO", "").strip()
    html_body = html_path.read_text(encoding="utf-8")
    text_body = text_path.read_text(encoding="utf-8")
    _validate_public_delivery_config(
        segment_id=segment_id,
        sender=sender,
        reply_to=reply_to,
        html_body=html_body,
        text_body=text_body,
    )

    if segment_id:
        broadcast_payload = {
            "segment_id": segment_id,
            "from": sender,
            "subject": subject,
            "html": _with_broadcast_unsubscribe_html(html_body),
            "text": _with_broadcast_unsubscribe_text(text_body),
            "send": True,
        }
        if reply_to:
            broadcast_payload["reply_to"] = reply_to
        result = {
            "mode": "dry_run" if dry_run else "sent",
            "delivery_method": "broadcast",
            "segment_id": segment_id,
            "to": "Resend segment",
            "recipients": [],
            "from": sender,
            "subject": subject,
            "manifest_path": str(manifest_file),
            "html_path": str(html_path),
            "text_path": str(text_path),
            "approval_required": bool(manifest.get("approval_required")),
            "approved": bool(manifest.get("approved")),
            "recommended_audience": manifest.get("recommended_audience"),
            "items_count": manifest.get("items_count"),
            "minimum_external_items": manifest.get("minimum_external_items"),
            "external_send_ready": manifest.get("external_send_ready"),
            "batch_count": 1,
        }
        if dry_run:
            return {**result, "broadcast_payload": broadcast_payload}
        response = _send_resend_broadcast(
            broadcast_payload,
            idempotency_key=_weekly_email_broadcast_idempotency_key(manifest, subject, segment_id),
        )
        return {**result, "resend_response": response, "broadcast_response": response}

    recipients = _email_recipients(_required_weekly_email_recipients())

    payload = {
        "from": sender,
        "to": [sender],
        "bcc": recipients,
        "subject": subject,
        "html": html_body,
        "text": text_body,
    }
    if reply_to:
        payload["reply_to"] = reply_to
    result = {
        "mode": "dry_run" if dry_run else "sent",
        "delivery_method": "transactional_bcc",
        "to": ", ".join(recipients),
        "recipients": recipients,
        "from": sender,
        "subject": subject,
        "manifest_path": str(manifest_file),
        "html_path": str(html_path),
        "text_path": str(text_path),
        "approval_required": bool(manifest.get("approval_required")),
        "approved": bool(manifest.get("approved")),
        "recommended_audience": manifest.get("recommended_audience"),
        "items_count": manifest.get("items_count"),
        "minimum_external_items": manifest.get("minimum_external_items"),
        "external_send_ready": manifest.get("external_send_ready"),
        "batch_count": len(_recipient_batches(recipients)),
    }
    if dry_run:
        return result

    responses: list[dict[str, Any]] = []
    batches = _recipient_batches(recipients)
    for batch_index, batch in enumerate(batches, start=1):
        batch_payload = {**payload, "bcc": batch}
        idempotency_key = _weekly_email_idempotency_key(manifest, subject, batch, batch_index)
        responses.append(_send_resend_email(batch_payload, idempotency_key=idempotency_key))
    return {
        **result,
        "resend_response": responses[0] if len(responses) == 1 else responses,
        "resend_responses": responses,
    }


def _weekly_email_send_skip_reason(manifest: dict[str, Any]) -> str | None:
    if _env_flag("WEEKLY_EMAIL_PUBLIC_LAUNCH") and any(_mentions_competitor(item) for item in manifest.get("selected_items", [])):
        return "public_competitor_story"
    if bool(manifest.get("send_approval_enforced")) and not bool(manifest.get("approved")):
        return "approval_required"
    items_count = _int_value(manifest.get("items_count"))
    minimum_items = _int_value(manifest.get("minimum_external_items")) or WEEKLY_EMAIL_TARGET_ITEMS
    if items_count is not None and items_count < minimum_items:
        return f"insufficient_items:{items_count}_of_{minimum_items}"
    if bool(manifest.get("limited_signal_volume")):
        return "limited_signal_volume"
    if manifest.get("external_send_ready") is False:
        return "external_send_not_ready"
    return None


def _int_value(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def build_and_send_weekly_email_test_run(
    report_dir: str | Path,
    days: int = 7,
    *,
    source_report_dir: str | Path | None = None,
    dry_run: bool = False,
    env_path: str | Path | None = None,
) -> dict[str, Any]:
    html_path, text_path, manifest_path, digest = build_weekly_email_preview(
        report_dir,
        days=days,
        source_report_dir=source_report_dir,
    )
    send_result = send_weekly_email_test(manifest_path, dry_run=dry_run, env_path=env_path)
    return {
        **send_result,
        "html_path": str(html_path),
        "text_path": str(text_path),
        "manifest_path": str(manifest_path),
        "items_count": digest.get("email_preview", {}).get("items_count"),
        "external_send_ready": digest.get("email_preview", {}).get("external_send_ready"),
    }


def weekly_email_subject(digest: dict[str, Any]) -> str:
    items = _top_items(digest)
    themes = _theme_labels(items)
    if themes:
        return f"BidMatrix Weekly Growth Brief: {', '.join(themes[:2])}"
    return "BidMatrix Weekly Growth Brief"


def render_weekly_email_text(digest: dict[str, Any]) -> str:
    subject = str(digest.get("email_subject") or weekly_email_subject(digest))
    items = _top_items(digest)
    run_date = str(digest.get("run_date") or date.today().isoformat())

    lines = [
        f"Subject: {subject}",
        "",
        f"BidMatrix Weekly Growth Brief - {run_date}",
        "",
    ]
    if digest.get("include_launch_intro"):
        lines.extend([WEEKLY_EMAIL_LAUNCH_INTRO, "", "---", ""])
    if digest.get("include_public_launch_intro"):
        lines.extend([WEEKLY_EMAIL_PUBLIC_LAUNCH_INTRO, "", "---", ""])
    lines.extend([
        "This week's market story:",
        _takeaway(digest),
        "",
        "Moves worth reading:",
    ])

    if items:
        for index, item in enumerate(items[:WEEKLY_EMAIL_TARGET_ITEMS], start=1):
            lines.extend(
                [
                    f"{index}. {_company(item)} - {_event(item)}",
                    f"What it means: {_item_why(item)}",
                    f"How to use it: {_item_angle(item)}",
                    f"Source: {_tracked_source(item, run_date)}",
                    "",
                ]
            )
    else:
        lines.extend(["No weekly moves were ready for this email preview.", ""])

    lines.extend(["---", f"BidMatrix · {_tracked_site_url(run_date)}"])
    company_address = os.environ.get("WEEKLY_EMAIL_COMPANY_ADDRESS", WEEKLY_EMAIL_COMPANY_ADDRESS).strip()
    lines.append(company_address)
    lines.append("Unsubscribe: {{{RESEND_UNSUBSCRIBE_URL}}}")

    return "\n".join(lines).rstrip() + "\n"


def render_weekly_email_html(digest: dict[str, Any]) -> str:
    subject = str(digest.get("email_subject") or weekly_email_subject(digest))
    items = _top_items(digest)
    run_date = str(digest.get("run_date") or date.today().isoformat())
    theme_line = _subject_theme(subject)
    item_blocks = "\n".join(
        _item_html(item, index, run_date) for index, item in enumerate(items[:WEEKLY_EMAIL_TARGET_ITEMS], start=1)
    )
    if not item_blocks:
        item_blocks = (
            '<p style="margin:0; font-size:15px; line-height:1.55; color:#000000;">'
            "No weekly moves were ready for this email preview.</p>"
        )
    launch_intro = _launch_intro_html(WEEKLY_EMAIL_LAUNCH_INTRO) if digest.get("include_launch_intro") else ""
    public_launch_intro = (
        _launch_intro_html(WEEKLY_EMAIL_PUBLIC_LAUNCH_INTRO)
        if digest.get("include_public_launch_intro")
        else ""
    )
    return f"""<!doctype html>
<html>
  <head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>{html.escape(subject)}</title>
  </head>
  <body style="margin:0; padding:0; background:#D9D9D9; font-family:Roboto, Arial, Helvetica, sans-serif; color:#000000;">
    <div style="display:none; max-height:0; overflow:hidden; opacity:0; color:transparent;">
      {_email_preheader(digest)}
    </div>
    <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background:#D9D9D9; padding:28px 12px;">
      <tr>
        <td align="center">
          <table role="presentation" width="640" cellspacing="0" cellpadding="0" style="width:640px; max-width:100%; background:#ffffff; border:1px solid #D9D9D9; border-radius:18px; overflow:hidden;">
            <tr>
              <td style="padding:30px 32px 24px; background:#000000;">
                {_logo_html()}
                <h1 style="margin:22px 0 0; font-family:Oswald, Oswaldo, Arial, Helvetica, sans-serif; font-weight:400; font-size:34px; line-height:1.12; color:#ffffff;">Weekly Growth Brief</h1>
                <p style="margin:12px 0 0; font-size:16px; line-height:1.45; color:#ffffff;">{html.escape(theme_line)}</p>
                <p style="margin:18px 0 0; color:#09CAB6; font-size:13px;">{html.escape(run_date)}</p>
              </td>
            </tr>
            <tr>
              <td style="padding:24px 32px 8px;">
                {launch_intro}
                {public_launch_intro}
                <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background:#ffffff; border:1px solid #D9D9D9; border-left:4px solid #09CAB6; border-radius:10px;">
                  <tr>
                    <td style="padding:18px 20px;">
                      <p style="margin:0 0 6px; color:#09CAB6; font-size:14px; font-weight:bold;">This week's market story</p>
                      <p style="font-size:16px; line-height:1.55; margin:0; color:#000000;">{html.escape(_takeaway(digest))}</p>
                    </td>
                  </tr>
                </table>
              </td>
            </tr>
            <tr>
              <td style="padding:12px 32px 4px;">
                <h2 style="font-family:Oswald, Oswaldo, Arial, Helvetica, sans-serif; font-weight:400; font-size:24px; margin:18px 0 14px; color:#000000;">Moves worth reading</h2>
                {item_blocks}
              </td>
            </tr>
            <tr>
              <td style="padding:20px 32px 24px; background:#000000; text-align:center;">
                {_public_footer_html(run_date)}
              </td>
            </tr>
          </table>
        </td>
      </tr>
    </table>
  </body>
</html>
"""


def _item_html(item: dict[str, Any], index: int, run_date: str) -> str:
    source = _tracked_source(item, run_date)
    return f"""
<table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="border-top:1px solid #D9D9D9;">
  <tr>
    <td style="padding:18px 0 20px;">
      <table role="presentation" cellspacing="0" cellpadding="0" style="margin:0 0 10px;">
        <tr>
          <td style="background:#09CAB6; color:#000000; border-radius:999px; font-size:14px; font-weight:bold; padding:6px 10px;">{index}</td>
          <td style="padding-left:12px; color:#000000; font-size:18px; font-weight:bold;">{html.escape(_company(item))}</td>
        </tr>
      </table>
      <h3 style="margin:0 0 12px; font-family:Oswald, Oswaldo, Arial, Helvetica, sans-serif; font-weight:400; font-size:22px; line-height:1.3; color:#000000;">{html.escape(_item_headline(item))}</h3>
      <p style="margin:0 0 10px; font-size:15px; line-height:1.55; color:#000000;"><strong style="color:#000000;">What it means:</strong> {html.escape(_item_why(item))}</p>
      <p style="margin:0 0 14px; font-size:15px; line-height:1.55; color:#000000;"><strong style="color:#000000;">How to use it:</strong> {html.escape(_item_angle(item))}</p>
      {_source_link_html(item, source)}
    </td>
  </tr>
</table>
"""


def _top_items(digest: dict[str, Any]) -> list[dict[str, Any]]:
    items = digest.get("what_actually_happened") or []
    public = _env_flag("WEEKLY_EMAIL_PUBLIC_LAUNCH")
    return _distinct_company_items([item for item in items if isinstance(item, dict)
                                    and not (public and _mentions_competitor(item))])


@lru_cache(maxsize=1)
def _competitor_pattern() -> re.Pattern:
    path = Path(__file__).resolve().parents[2] / "config" / "tracked_competitors.json"
    names = json.loads(path.read_text(encoding="utf-8"))
    variants = [r"[\W_]*".join(map(re.escape, re.findall(r"\w+", name))) for name in [*names, "Trade Desk"]]
    return re.compile(r"(?<![a-z0-9])(?:" + "|".join(variants + ["TTD"]) + r")(?![a-z0-9])", re.I)


def _mentions_competitor(item: dict[str, Any]) -> bool:
    fields = ("company", "company_or_topic", "mentioned_companies", "title", "source_title", "event", "summary",
              "what_happened", "why_it_matters", "market_context", "why_it_matters_for_bidmatrix",
              "content_angle", "bidmatrix_angle", "pr_angle", "watch", "url", "source", "source_url", "source_domain")
    return any(_competitor_pattern().search(str(item.get(key) or "")) for key in fields)


def _distinct_company_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    selected: list[dict[str, Any]] = []
    seen_companies: set[str] = set()
    for item in items:
        company_key = _company_dedupe_key(_company(item))
        if company_key and company_key in seen_companies:
            continue
        selected.append(item)
        if company_key:
            seen_companies.add(company_key)
    return selected


def _company_dedupe_key(company: str) -> str:
    normalized = html.unescape(str(company or "")).lower().replace("&", " and ")
    normalized = re.split(r"\s+(?:and|with|x)\s+", normalized, maxsplit=1)[0]
    normalized = re.sub(r"[^a-z0-9]+", " ", normalized).strip()
    return " ".join(normalized.split())


def _logo_html() -> str:
    return (
        '<p style="margin:0; color:#09CAB6; font-family:Oswald, Oswaldo, Arial, Helvetica, sans-serif; '
        'font-size:24px; line-height:1; font-weight:400;">BidMatrix</p>'
    )


def _launch_intro_html(intro: str) -> str:
    paragraphs = "".join(
        '<p style="margin:{}; font-size:15px; line-height:1.55; color:#000000;">{}</p>'.format(
            "0" if index == 0 else "12px 0 0",
            html.escape(paragraph),
        )
        for index, paragraph in enumerate(intro.split("\n\n"))
    )
    return (
        '<table role="presentation" width="100%" cellspacing="0" cellpadding="0" '
        'style="margin:0 0 20px; background:#ffffff; border:1px solid #D9D9D9; border-radius:10px;">'
        f'<tr><td style="padding:18px 20px;">{paragraphs}</td></tr></table>'
    )


def _email_preheader(digest: dict[str, Any]) -> str:
    return html.escape(_clean_sentence(_takeaway(digest), 140))


def _subject_theme(subject: str) -> str:
    if ":" not in subject:
        return "A short weekly read on the moves shaping mobile growth and performance marketing."
    theme = subject.split(":", 1)[1].strip()
    if not theme:
        return "A short weekly read on the moves shaping mobile growth and performance marketing."
    return f"This week's focus: {theme}."


def _takeaway(digest: dict[str, Any]) -> str:
    line = str(digest.get("week_in_one_line") or "").strip()
    if line:
        return _clean_sentence(line, 280)
    items = _top_items(digest)
    if items:
        companies = ", ".join(_company(item) for item in items[:3])
        return f"{companies} show where performance marketing companies are trying to move buyer attention this week."
    return "This week was quiet, so the preview stays focused on the few market moves worth watching."


def _why_it_matters(digest: dict[str, Any]) -> str:
    values = digest.get("why_it_matters_for_bidmatrix") or digest.get("what_this_suggests") or []
    if values:
        return _externalize_bidmatrix_copy(_clean_sentence(str(values[0]), 260))
    return "The useful part is not just the news, but how companies are framing growth, measurement, AI, and performance proof."


def _theme_labels(items: list[dict[str, Any]]) -> list[str]:
    text = " ".join(f"{_event(item)} {_item_why(item)} {_item_angle(item)}" for item in items).lower()
    labels: list[str] = []
    for label, terms in (
        ("AI in ad buying", ("ai", "agent", "automation", "autopilot")),
        ("measurement proof", ("measurement", "attribution", "incrementality", "mmp")),
        ("CTV performance", ("ctv", "streaming", "tv")),
        ("fraud and traffic quality", ("fraud", "traffic quality", "verified")),
        ("partner distribution", ("partner", "agency", "integration")),
    ):
        if any(term in text for term in terms):
            labels.append(label)
    return labels


def _company(item: dict[str, Any]) -> str:
    return _clean_sentence(str(item.get("company") or "Company"), 80).rstrip(".")


def _event(item: dict[str, Any]) -> str:
    return _clean_sentence(str(item.get("event") or item.get("summary") or "A relevant market move emerged."), 220)


def _item_headline(item: dict[str, Any]) -> str:
    company = _company(item)
    event = _event(item)
    if event.lower().startswith(company.lower()):
        return event
    return f"{company} {event[0].lower() + event[1:] if event else 'shared a relevant market update.'}"


def _item_why(item: dict[str, Any]) -> str:
    value = item.get("why_it_matters") or item.get("market_context") or item.get("why_now") or item.get("summary")
    return _externalize_bidmatrix_copy(
        _clean_sentence(str(value or "It points to how adtech companies are trying to make performance claims more credible."), 220)
    )


def _item_angle(item: dict[str, Any]) -> str:
    value = item.get("content_angle") or item.get("pr_angle") or item.get("watch")
    return _externalize_bidmatrix_copy(
        _clean_sentence(str(value or "Turn this into a short content or BD hook about measurable growth."), 220)
    )


def _url_or_source(item: dict[str, Any]) -> str:
    url = str(item.get("url") or "").strip()
    if url:
        return url
    return str(item.get("source") or "source unavailable").strip()


def _source_link_html(item: dict[str, Any], source: str) -> str:
    url = source if source.startswith(("http://", "https://")) else ""
    label = _clean_source_label(str(item.get("source") or source).strip())
    if url.startswith("http://") or url.startswith("https://"):
        return (
            f'<a href="{html.escape(url, quote=True)}" '
            'style="display:inline-block; background:#09CAB6; color:#000000; text-decoration:none; '
            'border-radius:999px; padding:9px 13px; font-size:13px; font-weight:bold;">'
            f"Read source: {html.escape(label)}</a>"
        )
    return (
        '<p style="margin:0; font-size:14px; line-height:1.5; color:#000000;">'
        f"<strong>Source:</strong> {html.escape(_clean_source_label(source))}</p>"
    )


def _tracked_source(item: dict[str, Any], run_date: str) -> str:
    url = str(item.get("url") or "").strip()
    if not url.startswith(("http://", "https://")):
        return _url_or_source(item)
    parsed = urlparse(url)
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    query.update(
        {
            "utm_source": "bidmatrix_weekly_email",
            "utm_medium": "email",
            "utm_campaign": f"weekly_growth_brief_{run_date.replace('-', '_')}",
            "utm_content": _utm_value(_company(item)),
        }
    )
    return urlunparse(parsed._replace(query=urlencode(query)))


def _utm_value(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", value.lower()).strip("_") or "story"


def _tracked_site_url(_run_date: str) -> str:
    parsed = urlparse(WEEKLY_EMAIL_SITE_URL)
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    query.update(
        {
            "utm_source": "bidmatrix_weekly_email",
            "utm_medium": "email",
        }
    )
    return urlunparse(parsed._replace(query=urlencode(query)))


def _public_footer_html(run_date: str) -> str:
    company_address = os.environ.get("WEEKLY_EMAIL_COMPANY_ADDRESS", WEEKLY_EMAIL_COMPANY_ADDRESS).strip()
    site_url = html.escape(_tracked_site_url(run_date), quote=True)
    address_html = (
        f'<p style="margin:6px 0 0; color:#D9D9D9; font-size:11px; line-height:1.4;">'
        f"{html.escape(company_address)}</p>"
    )
    return (
        '<p style="margin:0; color:#ffffff; font-size:13px; line-height:1.5;">'
        f'BidMatrix · <a href="{site_url}" style="color:#09CAB6;">bid-matrix.com</a></p>'
        f"{address_html}"
        '<p style="margin:10px 0 0; color:#D9D9D9; font-size:12px; line-height:1.5;">'
        '<a href="{{{RESEND_UNSUBSCRIBE_URL}}}" style="color:#09CAB6; text-decoration:underline;">'
        "Unsubscribe</a></p>"
    )


def _clean_source_label(value: str) -> str:
    cleaned = value.replace("(high-signal)", "").replace("high-signal", "")
    cleaned = cleaned.replace("(medium-signal)", "").replace("medium-signal", "")
    cleaned = " ".join(cleaned.replace("()", "").split()).strip(" -")
    return cleaned or "source"


def _load_manifest(manifest_path: Path) -> dict[str, Any]:
    if not manifest_path.exists():
        raise WeeklyEmailError(f"Weekly email manifest not found: {manifest_path}")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise WeeklyEmailError(f"Weekly email manifest is invalid JSON: {manifest_path}") from exc
    if not isinstance(manifest, dict):
        raise WeeklyEmailError("Weekly email manifest must be a JSON object.")
    return manifest


def _manifest_preview_path(manifest_path: Path, manifest: dict[str, Any], key: str) -> Path:
    value = (manifest.get("preview_files") or {}).get(key)
    if not value:
        raise WeeklyEmailError(f"Weekly email manifest is missing preview_files.{key}.")
    path = Path(str(value))
    if not path.is_absolute():
        path = manifest_path.parent / path.name
    if not path.exists():
        raise WeeklyEmailError(f"Weekly email {key} preview file not found: {path}")
    return path


def _required_env(key: str) -> str:
    value = os.environ.get(key, "").strip()
    if not value:
        raise WeeklyEmailError(f"Missing required environment variable: {key}")
    return value


def _env_flag(key: str) -> bool:
    return os.environ.get(key, "").strip().lower() in {"1", "true", "yes", "on"}


def _public_intro_enabled(output_date: date) -> bool:
    if _env_flag("WEEKLY_EMAIL_INCLUDE_PUBLIC_INTRO"):
        return True
    configured_date = os.environ.get("WEEKLY_EMAIL_PUBLIC_INTRO_DATE", "").strip()
    return bool(configured_date and configured_date == output_date.isoformat())


def _validate_public_delivery_config(
    *,
    segment_id: str,
    sender: str,
    reply_to: str,
    html_body: str,
    text_body: str,
) -> None:
    if not _env_flag("WEEKLY_EMAIL_PUBLIC_LAUNCH"):
        return
    errors: list[str] = []
    if not segment_id:
        errors.append("WEEKLY_EMAIL_SEGMENT_ID is required")
    if "@updates.bid-matrix.com" not in sender.lower():
        errors.append("WEEKLY_EMAIL_FROM must use updates.bid-matrix.com")
    if "@" not in reply_to or reply_to.startswith("@"):
        errors.append("WEEKLY_EMAIL_REPLY_TO must be a monitored email address")
    if "{{{RESEND_UNSUBSCRIBE_URL}}}" not in html_body:
        errors.append("HTML must include the Resend unsubscribe URL")
    if "{{{RESEND_UNSUBSCRIBE_URL}}}" not in text_body:
        errors.append("plain text must include the Resend unsubscribe URL")
    if errors:
        raise WeeklyEmailError("Public weekly email preflight failed: " + "; ".join(errors))


def _weekly_email_recipient_value() -> str:
    return os.environ.get("WEEKLY_EMAIL_TO", "").strip() or os.environ.get("WEEKLY_EMAIL_TEST_TO", "").strip()


def _required_weekly_email_recipients() -> str:
    value = _weekly_email_recipient_value()
    if not value:
        raise WeeklyEmailError("Missing required environment variable: WEEKLY_EMAIL_TO")
    return value


def _email_recipients(value: str) -> list[str]:
    recipients = [part.strip() for part in value.replace(";", ",").split(",") if part.strip()]
    if not recipients:
        raise WeeklyEmailError("WEEKLY_EMAIL_TO must include at least one recipient.")
    invalid = [recipient for recipient in recipients if "@" not in recipient or recipient.startswith("@")]
    if invalid:
        raise WeeklyEmailError(f"WEEKLY_EMAIL_TO contains invalid recipient(s): {', '.join(invalid)}")
    unique: list[str] = []
    seen: set[str] = set()
    for recipient in recipients:
        key = recipient.lower()
        if key in seen:
            continue
        seen.add(key)
        unique.append(recipient)
    return unique


def _recipient_batches(recipients: list[str]) -> list[list[str]]:
    return [
        recipients[index:index + WEEKLY_EMAIL_MAX_BCC_RECIPIENTS]
        for index in range(0, len(recipients), WEEKLY_EMAIL_MAX_BCC_RECIPIENTS)
    ]


def _weekly_email_idempotency_key(
    manifest: dict[str, Any],
    subject: str,
    recipients: list[str],
    batch_index: int,
) -> str:
    run_date = str(manifest.get("run_date") or "undated")
    identity = "\n".join([run_date, subject, *[recipient.lower() for recipient in recipients]])
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24]
    return f"weekly-email/{run_date}/{batch_index}/{digest}"


def _weekly_email_broadcast_idempotency_key(
    manifest: dict[str, Any],
    subject: str,
    segment_id: str,
) -> str:
    run_date = str(manifest.get("run_date") or "undated")
    identity = "\n".join([run_date, subject, segment_id])
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24]
    return f"weekly-email-broadcast/{run_date}/{digest}"


def _with_broadcast_unsubscribe_html(html_body: str) -> str:
    if "{{{RESEND_UNSUBSCRIBE_URL}}}" in html_body:
        return html_body
    footer = '<p><a href="{{{RESEND_UNSUBSCRIBE_URL}}}">Unsubscribe</a></p>'
    return html_body.replace("</body>", f"{footer}\n  </body>") if "</body>" in html_body else html_body + footer


def _with_broadcast_unsubscribe_text(text_body: str) -> str:
    if "{{{RESEND_UNSUBSCRIBE_URL}}}" in text_body:
        return text_body
    return text_body.rstrip() + "\n\nUnsubscribe: {{{RESEND_UNSUBSCRIBE_URL}}}\n"


def _optional_email_recipients(value: str) -> list[str]:
    if not value.strip():
        return []
    return _email_recipients(value)


def _send_resend_email(
    payload: dict[str, Any],
    *,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    return _post_resend_json("https://api.resend.com/emails", payload, idempotency_key)


def _send_resend_broadcast(
    payload: dict[str, Any],
    *,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    return _post_resend_json("https://api.resend.com/broadcasts", payload, idempotency_key)


def _post_resend_json(
    url: str,
    payload: dict[str, Any],
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    api_key = _required_env("RESEND_API_KEY")
    body = json.dumps(payload).encode("utf-8")
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "User-Agent": "bidmatrix-monitor-weekly-email/0.1",
    }
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    for attempt in range(3):
        request = Request(url, data=body, method="POST", headers=headers)
        try:
            with urlopen(request, timeout=30) as response:
                raw = response.read().decode("utf-8")
            return json.loads(raw) if raw else {}
        except HTTPError as exc:
            details = exc.read().decode("utf-8", errors="replace")
            if exc.code not in {408, 429, 500, 502, 503, 504} or attempt == 2:
                raise WeeklyEmailError(f"Resend API returned HTTP {exc.code}: {details}") from exc
            retry_after = exc.headers.get("Retry-After", "") if exc.headers else ""
            delay = min(30.0, float(retry_after)) if retry_after.replace(".", "", 1).isdigit() else 2.0 ** attempt
        except URLError as exc:
            if attempt == 2:
                raise WeeklyEmailError(f"Resend API request failed: {exc.reason}") from exc
            delay = 2.0 ** attempt
        print(f"WEEKLY_EMAIL_DELIVERY_RETRY attempt={attempt + 2} delay_seconds={delay:g}")
        time.sleep(delay)
    raise WeeklyEmailError("Resend API request failed after retries")


def _clean_sentence(value: str, limit: int) -> str:
    cleaned = " ".join(str(value or "").replace("\n", " ").split()).strip(" -")
    if not cleaned:
        return ""
    if len(cleaned) <= limit:
        return cleaned.rstrip(".") + "."
    clipped = cleaned[: limit - 1].rsplit(" ", 1)[0].rstrip(" ,;:")
    return clipped.rstrip(".") + "."


def _externalize_bidmatrix_copy(value: str) -> str:
    replacements = (
        ("BidMatrix can use this to ", "Marketers can use this to "),
        ("BidMatrix can use this ", "Marketers can use this "),
        ("BidMatrix can connect ", "Growth teams can connect "),
        ("BidMatrix can frame ", "Growth teams can frame "),
        ("BidMatrix can comment on ", "Marketing teams can comment on "),
        ("BidMatrix can ", "Growth teams can "),
        ("Gives BidMatrix a concrete angle on ", "Gives marketers a concrete way to discuss "),
        ("Creates a timely opening for BidMatrix to comment on ", "Creates a timely opening to discuss "),
        ("BidMatrix's ", "a growth team's "),
        ("BidMatrix positioning", "positioning"),
    )
    result = value
    for old, new in replacements:
        result = result.replace(old, new)
    return result
