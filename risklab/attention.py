"""Paired, complete UTC windows of lira article views for context only."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from urllib.parse import quote

from risklab.quality import DataQualityError

ARTICLES = {"tr": "Türk_lirası", "en": "Turkish_lira"}
WINDOW = 14
REQUEST_DAYS = 45
USER_AGENT = "FX-TRY-Risk-Lab/1.0 (+https://github.com/hulkiokantabak/fx-try-risk-lab)"


@dataclass(frozen=True)
class ViewDay:
    observed_at: datetime
    tr: int
    en: int


def pageviews_url(lang: str, through: date) -> str:
    start = through - timedelta(days=REQUEST_DAYS - 1)
    return (
        "https://wikimedia.org/api/rest_v1/metrics/pageviews/per-article/"
        f"{lang}.wikipedia.org/all-access/user/{quote(ARTICLES[lang])}/daily/{start:%Y%m%d}/{through:%Y%m%d}"
    )


def valid_count(value: object) -> bool:
    # Keep each displayed 14-day total within JavaScript's safe integer range.
    return type(value) is int and 0 <= value <= (2**53 - 1) // WINDOW


def parse_views(raw: str, lang: str, through: date) -> dict[datetime, int]:
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise DataQualityError("invalid pageview JSON") from exc
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list) or not 2 * WINDOW <= len(items) <= REQUEST_DAYS:
        raise DataQualityError("unexpected pageview history length")
    expected = {
        "project": f"{lang}.wikipedia", "article": ARTICLES[lang],
        "agent": "user", "access": "all-access", "granularity": "daily",
    }
    views = {}
    last = None
    for item in items:
        if not isinstance(item, dict) or any(item.get(k) != v for k, v in expected.items()):
            raise DataQualityError("unexpected pageview article or dimensions")
        stamp = item.get("timestamp")
        if not isinstance(stamp, str) or not re.fullmatch(r"[0-9]{8}00", stamp):
            raise DataQualityError("invalid pageview timestamp")
        try:
            day = datetime.strptime(stamp, "%Y%m%d00")
        except ValueError as exc:
            raise DataQualityError("invalid pageview date") from exc
        if not 0 <= (through - day.date()).days < REQUEST_DAYS or (last and day <= last):
            raise DataQualityError("out-of-range, duplicate or unordered pageview dates")
        if not valid_count(item.get("views")):
            raise DataQualityError("invalid pageview count")
        views[day] = item["views"]
        last = day
    return views


def validate_attention(days: list[ViewDay], *, as_of: date | None = None) -> None:
    if len(days) != 2 * WINDOW:
        raise DataQualityError("need two complete pageview windows")
    today = as_of or datetime.now(UTC).date()
    for i, day in enumerate(days):
        when = day.observed_at
        if when.tzinfo or when != datetime.combine(when.date(), datetime.min.time()) or when.date() >= today:
            raise DataQualityError("expected complete UTC pageview days")
        if i and when - days[i - 1].observed_at != timedelta(days=1):
            raise DataQualityError("missing or duplicate pageview date")
        if not valid_count(day.tr) or not valid_count(day.en):
            raise DataQualityError("invalid pageview count")


def fetch_views(fetch_text, through: date) -> list[ViewDay]:
    series = {
        lang: parse_views(fetch_text(pageviews_url(lang, through), accept="application/json"), lang, through)
        for lang in ARTICLES
    }
    # One edition may publish later. Never shift just one comparison or fill a missing day with zero.
    end = min(max(values) for values in series.values())
    days = []
    for offset in reversed(range(2 * WINDOW)):
        day = end - timedelta(days=offset)
        if any(day not in values for values in series.values()):
            raise DataQualityError("incomplete paired pageview history")
        days.append(ViewDay(day, series["tr"][day], series["en"][day]))
    return days


def serialize_views(days: list[ViewDay]) -> list[dict]:
    return [{"observed_at": day.observed_at.isoformat(), "tr": day.tr, "en": day.en} for day in days]


def deserialize_views(payload: list[dict]) -> list[ViewDay]:
    return [ViewDay(datetime.fromisoformat(row["observed_at"]), row["tr"], row["en"]) for row in payload]


def attention_summary(days: list[ViewDay]) -> dict | None:
    if not days:
        return None
    previous, current = days[:WINDOW], days[WINDOW:]
    result = {
        "window_start": current[0].observed_at.date().isoformat(),
        "window_end": current[-1].observed_at.date().isoformat(),
        "previous_start": previous[0].observed_at.date().isoformat(),
        "previous_end": previous[-1].observed_at.date().isoformat(),
    }
    for lang in ARTICLES:
        before = sum(getattr(day, lang) for day in previous)
        now = sum(getattr(day, lang) for day in current)
        result[lang] = {
            "views": now, "previous_views": before,
            "change_pct": round((now - before) * 100 / before, 1) if before else None,
        }
    return result
