from __future__ import annotations

import csv
import json
import re
import struct
import sys
import zipfile
from csv import DictReader
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from email.utils import parsedate_to_datetime
from html import unescape
from html.parser import HTMLParser
from io import BytesIO, StringIO
from pathlib import Path, PurePosixPath
from statistics import mean
from time import sleep
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from xml.etree import ElementTree
from xml.parsers import expat


ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from risklab.attention import (  # noqa: E402
    ARTICLES, USER_AGENT as WIKIMEDIA_USER_AGENT, attention_summary, deserialize_views,
    fetch_views, pageviews_url, serialize_views, validate_attention,
)
from risklab.forecast import MODEL_VERSION, build_empirical_forecast  # noqa: E402
from risklab.ledger import ledger_summary, update_forecast_ledger  # noqa: E402
from risklab.macro import (  # noqa: E402
    BOARD_SERIES, BOARD_URLS, BOARD_XML_LIMITS, TREASURY_COLUMNS,
    SeriesPoint, SourcedData, UnsafeRemoteDataError, merge_reserves,
    parse_treasury, read_board_xml, treasury_url, validate_reserves, validate_us_series,
)
from risklab.quality import (  # noqa: E402
    DataQualityError,
    age_days,
    checksum,
    ensure_fresh,
    iso_utc,
    item_count,
    latest_observation,
    validate_feed,
    validate_series,
)


DOCS_DIR = ROOT / "docs"
DATA_DIR = DOCS_DIR / "data"
LATEST_PATH = DATA_DIR / "latest.json"
HISTORY_PATH = DATA_DIR / "history.json"
SOURCE_CACHE_PATH = DATA_DIR / "source_cache.json"
FORECAST_LEDGER_PATH = DATA_DIR / "forecast_ledger.json"
EXPERT_PATH = DATA_DIR / "expert-latest.json"

THRESHOLDS = {
    "1w": 2,
    "1m": 5,
    "3m": 10,
    "6m": 15,
    "1y": 25,
}

ECB_SERIES = {
    "EURTRY": "D.TRY.EUR.SP00.A",
    "EURUSD": "D.USD.EUR.SP00.A",
    "EURZAR": "D.ZAR.EUR.SP00.A",
    "EURBRL": "D.BRL.EUR.SP00.A",
    "EURHUF": "D.HUF.EUR.SP00.A",
    "EURPLN": "D.PLN.EUR.SP00.A",
}

FRED_SERIES = {
    "FEDFUNDS": "Monthly Effective Federal Funds Rate",
    "DGS10": "US 10-Year Treasury Yield",
    "DGS2": "US 2-Year Treasury Yield",
    "DTWEXBGS": "Broad Trade-Weighted US Dollar Index",
}

CBOE_SERIES = {
    "VIX": "Cboe VIX",
    "VIX9D": "Cboe VIX9D",
    "VVIX": "Cboe VVIX",
    "VXEEM": "Cboe VXEEM",
    "OVX": "Cboe OVX",
    "GVZ": "Cboe GVZ",
}

CBOE_HISTORY_HOST = "cdn-api.cboe.com"
CBOE_HISTORY_PATHS = {
    symbol: f"/api/global/us_indices/daily_prices/{symbol}_History.csv"
    for symbol in CBOE_SERIES
}

GOOGLE_RSS_URL = (
    "https://news.google.com/rss/search?"
    "q=(Turkish+lira+OR+CBRT+OR+Turkey+inflation)&hl=en-US&gl=US&ceid=US:en"
)
CBRT_POLICY_RATE_URL = (
    "https://www.tcmb.gov.tr/wps/wcm/connect/EN/TCMB%2BEN/Main%2BMenu/"
    "Core%2BFunctions/Monetary%2BPolicy/Central%2BBank%2BInterest%2BRates/1%2BWeek%2BRepo"
)
CBRT_RESERVES_URL = (
    "https://www.tcmb.gov.tr/wps/wcm/connect/EN/TCMB%2BEN/Main%2BMenu/Statistics/"
    "Balance%2Bof%2BPayments%2Band%2BRelated%2BStatistics/International%2BReserves"
    "%2Band%2BForeign%2BCurrency%2BLiquidity/"
)
CBRT_IRFCL_WEEKLY_ZIP_TEXT = "zip link"
CBRT_IRFCL_ROW_LABELS = {
    "official_reserve_assets": "I.A Official reserve assets",
    "fx_reserves": "I.A.1 Foreign currency reserves (in convertible foreign currencies)",
}

# Remote inputs are untrusted even when they come from an expected public
# institution.  These limits bound the refresh job's memory/CPU exposure and
# prevent a compromised source page from turning its downloadable link into an
# arbitrary request from the GitHub Actions runner.
ALLOWED_REMOTE_HOSTS = frozenset(
    {
        "data-api.ecb.europa.eu",
        "news.google.com",
        "tcmb.gov.tr",
        "www.tcmb.gov.tr",
    }
)
ALLOWED_REMOTE_HOST_SUFFIXES = (".tcmb.gov.tr",)
MAX_TEXT_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_BINARY_RESPONSE_BYTES = 32 * 1024 * 1024
MAX_OUTER_ARCHIVE_ENTRIES = 32
MAX_WORKBOOK_ARCHIVE_ENTRIES = 2_048
MAX_WORKBOOK_BYTES = 32 * 1024 * 1024
MAX_ARCHIVE_MEMBER_BYTES = 32 * 1024 * 1024
MAX_ARCHIVE_TOTAL_BYTES = 128 * 1024 * 1024
MAX_ARCHIVE_COMPRESSION_RATIO = 250
MAX_CENTRAL_DIRECTORY_BYTES_PER_ENTRY = 2_048
MAX_SHARED_STRINGS = 100_000
MAX_SHEET_ROWS = 20_000
MAX_SHEET_CELLS = 500_000
MAX_FEED_TITLE_CHARS = 500
MAX_FEED_LINK_CHARS = 2_048
MAX_HTML_TEXT_PARTS = 100_000
MAX_HTML_ANCHORS = 10_000
MAX_TABULAR_ROWS = 100_000

SOURCE_RULES = {
    "ecb_eurtry": (lambda value: validate_series(value, minimum_count=750, positive=True), 10),
    "ecb_eurusd": (lambda value: validate_series(value, minimum_count=750, positive=True), 10),
    "ecb_eurzar": (lambda value: validate_series(value, minimum_count=750, positive=True), 10),
    "ecb_eurbrl": (lambda value: validate_series(value, minimum_count=750, positive=True), 10),
    "ecb_eurhuf": (lambda value: validate_series(value, minimum_count=750, positive=True), 10),
    "ecb_eurpln": (lambda value: validate_series(value, minimum_count=750, positive=True), 10),
    "cbrt_policy_rate": (
        lambda value: validate_series(value, minimum_count=2, plausible_range=(0.0, 100.0)),
        75,
    ),
    "cbrt_reserves": (validate_reserves, 45),
    "google_news_rss": (lambda value: validate_feed(value, minimum_count=1), 14),
    "wikimedia_lira": (validate_attention, 3),
}
for _code in FRED_SERIES:
    SOURCE_RULES[f"fred_{_code.casefold()}"] = (
        lambda value, code=_code: validate_us_series(code, value),
        50 if _code == "FEDFUNDS" else 14,
    )
for _symbol in CBOE_SERIES:
    SOURCE_RULES[f"cboe_{_symbol.casefold()}"] = (
        lambda value: validate_series(value, minimum_count=100, positive=True),
        10,
    )


@dataclass(frozen=True)
class FeedEntry:
    title: str
    link: str | None
    published_at: datetime


def validate_remote_url(url: str) -> None:
    """Require HTTPS, a trusted host and no embedded credentials."""

    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError as exc:
        raise UnsafeRemoteDataError("remote URL is malformed") from exc
    host = (parsed.hostname or "").casefold().rstrip(".")
    allowed_host = host in ALLOWED_REMOTE_HOSTS or any(
        host.endswith(suffix) and host != suffix.removeprefix(".")
        for suffix in ALLOWED_REMOTE_HOST_SUFFIXES
    )
    if host == "wikimedia.org":
        # A refresh begun just before UTC midnight can finish the following day.
        today = datetime.now(UTC).date()
        allowed_host = url in {
            pageviews_url(lang, today - timedelta(days=lag)) for lang in ARTICLES for lag in (1, 2)
        }
    if host == "www.federalreserve.gov":
        allowed_host = url in BOARD_URLS.values()
    if host == "home.treasury.gov":
        current = datetime.now(UTC).year
        allowed_host = url in {treasury_url(current), treasury_url(current - 1)}
    if host == "fred.stlouisfed.org":
        allowed_host = url in {f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={code}" for code in FRED_SERIES}
    if host == CBOE_HISTORY_HOST:
        # Cboe moved the public history CSVs to this host. Do not admit any
        # other endpoint at the CDN or expand its trust to sibling hosts.
        allowed_host = parsed.path in CBOE_HISTORY_PATHS.values() and not parsed.query and not parsed.fragment
    if parsed.scheme.casefold() != "https":
        raise UnsafeRemoteDataError("remote URL must use HTTPS")
    if not allowed_host:
        raise UnsafeRemoteDataError(f"remote host {host or '<missing>'!r} is not allowlisted")
    if parsed.username is not None or parsed.password is not None:
        raise UnsafeRemoteDataError("remote URL must not contain credentials")
    if port not in (None, 443):
        raise UnsafeRemoteDataError("remote URL must use the default HTTPS port")


def validate_destination(original: str, final: str) -> None:
    validate_remote_url(final)
    # Never let a redirect silently change the provider, series or dated archive.
    if original != final and (
        urlsplit(original).hostname in {"home.treasury.gov", "www.federalreserve.gov", "fred.stlouisfed.org", "wikimedia.org"}
        or urlsplit(original).path.casefold().endswith(".zip")
    ):
        raise UnsafeRemoteDataError("unexpected feed redirect")


class SafeRedirectHandler(HTTPRedirectHandler):
    """Validate every redirect before urllib makes the follow-up request."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001, ANN201
        validate_destination(req.full_url, newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


REMOTE_OPENER = build_opener(SafeRedirectHandler())


class VisibleTextParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        cleaned = data.strip()
        if cleaned:
            if len(self.parts) >= MAX_HTML_TEXT_PARTS:
                raise UnsafeRemoteDataError("HTML response contains too many text parts")
            self.parts.append(unescape(cleaned))

    def text(self) -> str:
        return "\n".join(self.parts)


class AnchorCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.anchors: list[tuple[str, str]] = []
        self._href: str | None = None
        self._parts: list[str] = []
        self._anchor_count = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.casefold() != "a":
            return
        if self._anchor_count >= MAX_HTML_ANCHORS:
            raise UnsafeRemoteDataError("HTML response contains too many anchors")
        self._anchor_count += 1
        attr_map = {key.casefold(): value for key, value in attrs}
        self._href = attr_map.get("href")
        self._parts = []

    def handle_data(self, data: str) -> None:
        if self._href is None:
            return
        cleaned = data.strip()
        if cleaned:
            self._parts.append(unescape(cleaned))

    def handle_endtag(self, tag: str) -> None:
        if tag.casefold() != "a" or self._href is None:
            return
        self.anchors.append((self._href, " ".join(self._parts).strip()))
        self._href = None
        self._parts = []


def main() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    source_cache = load_source_cache()
    snapshot = build_snapshot(source_cache)
    ledger = snapshot.pop("_ledger_payload")
    history = update_history(snapshot)
    snapshot.setdefault("charts", {})["score_history"] = build_score_history_chart(history)
    source_cache["updated_at"] = snapshot["generated_at"]
    atomic_write_json(LATEST_PATH, snapshot)
    atomic_write_json(HISTORY_PATH, history)
    atomic_write_json(SOURCE_CACHE_PATH, source_cache)
    # Commit the append-only live record last, after every published dependency
    # has serialized successfully.
    atomic_write_json(FORECAST_LEDGER_PATH, ledger)
    health = snapshot["data_health"]
    print(f"Source health | {health['fresh_count']} fresh | {health['stale_count']} cached | "
          f"{health['unavailable_count']} unavailable")
    for row in health["sources"]:
        if row["key"].startswith("fred_") or row["key"] in {"cbrt_reserves", "wikimedia_lira"}:
            print(row["key"], row["status"], row.get("provider"), row.get("native_id"),
                  row["latest_observation"], row.get("provider_failures", []))
    if health["unavailable_or_stale_sources"]:
        print("::warning::Cached or unavailable feeds - " + ", ".join(health["unavailable_or_stale_sources"]))
    if all(f"fred_{code.casefold()}" in health["unavailable_sources"] for code in FRED_SERIES):
        print("::warning::All US macro evidence is unavailable")
    print(f"Wrote {LATEST_PATH}")
    print(f"Wrote {HISTORY_PATH}")
    print(f"Wrote {SOURCE_CACHE_PATH}")
    print(f"Wrote {FORECAST_LEDGER_PATH}")


def build_snapshot(source_cache: dict[str, object]) -> dict:
    generated_at = datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    warnings: list[str] = []
    eur_try = try_fetch(
        "ECB EUR/TRY",
        lambda: fetch_ecb_series(ECB_SERIES["EURTRY"]),
        [],
        warnings,
        source_cache,
        "ecb_eurtry",
        serialize_series_long,
        deserialize_series,
    )
    eur_usd = try_fetch(
        "ECB EUR/USD",
        lambda: fetch_ecb_series(ECB_SERIES["EURUSD"]),
        [],
        warnings,
        source_cache,
        "ecb_eurusd",
        serialize_series_long,
        deserialize_series,
    )
    peer_pairs = {
        "USD/ZAR": derive_usd_cross(
            try_fetch(
                "ECB EUR/ZAR",
                lambda: fetch_ecb_series(ECB_SERIES["EURZAR"], last_n=800),
                [],
                warnings,
                source_cache,
                "ecb_eurzar",
                serialize_series,
                deserialize_series,
            ),
            eur_usd,
        ),
        "USD/BRL": derive_usd_cross(
            try_fetch(
                "ECB EUR/BRL",
                lambda: fetch_ecb_series(ECB_SERIES["EURBRL"], last_n=800),
                [],
                warnings,
                source_cache,
                "ecb_eurbrl",
                serialize_series,
                deserialize_series,
            ),
            eur_usd,
        ),
        "USD/HUF": derive_usd_cross(
            try_fetch(
                "ECB EUR/HUF",
                lambda: fetch_ecb_series(ECB_SERIES["EURHUF"], last_n=800),
                [],
                warnings,
                source_cache,
                "ecb_eurhuf",
                serialize_series,
                deserialize_series,
            ),
            eur_usd,
        ),
        "USD/PLN": derive_usd_cross(
            try_fetch(
                "ECB EUR/PLN",
                lambda: fetch_ecb_series(ECB_SERIES["EURPLN"], last_n=800),
                [],
                warnings,
                source_cache,
                "ecb_eurpln",
                serialize_series,
                deserialize_series,
            ),
            eur_usd,
        ),
    }
    usd_try = derive_usd_cross(eur_try, eur_usd)

    us_feeds = USMacroFeeds()
    fred = {
        code: try_fetch(
            FRED_SERIES[code],
            lambda code=code: us_feeds.fetch(code),
            [],
            warnings,
            source_cache,
            f"fred_{code.casefold()}",
            serialize_series,
            deserialize_series,
        )
        for code in FRED_SERIES
    }
    cboe = {
        symbol: try_fetch(
            f"CBOE {symbol}",
            lambda symbol=symbol: fetch_cboe_series(symbol),
            [],
            warnings,
            source_cache,
            f"cboe_{symbol.casefold()}",
            serialize_series,
            deserialize_series,
        )
        for symbol in CBOE_SERIES
    }
    policy_rate = try_fetch(
        "CBRT policy rate",
        fetch_cbrt_policy_rate,
        [],
        warnings,
        source_cache,
        "cbrt_policy_rate",
        serialize_series,
        deserialize_series,
    )
    reserves = try_fetch(
        "CBRT reserves",
        lambda: fetch_cbrt_reserves(source_cache),
        {"official_reserve_assets": [], "fx_reserves": []},
        warnings,
        source_cache,
        "cbrt_reserves",
        serialize_series_map,
        deserialize_series_map,
    )
    headlines = try_fetch(
        "Google News RSS",
        lambda: fetch_rss_entries(GOOGLE_RSS_URL),
        [],
        warnings,
        source_cache,
        "google_news_rss",
        serialize_feed,
        deserialize_feed,
    )
    attention = build_attention_section(source_cache, warnings, datetime.fromisoformat(generated_at).date())

    market = build_market_section(usd_try, peer_pairs, cboe)
    macro = build_macro_section(fred, policy_rate, reserves)
    news = build_news_section(
        headlines,
        headline_available=source_is_usable(source_cache, "google_news_rss"),
    )
    forecast = build_empirical_forecast(usd_try, THRESHOLDS)
    curve = {
        horizon: specification["probability"]
        for horizon, specification in forecast["horizons"].items()
    }
    uncertainty = {
        horizon: specification["uncertainty"]
        for horizon, specification in forecast["horizons"].items()
    }
    primary_horizon = "1m"
    primary_score = curve[primary_horizon]
    ledger, forecast_id = update_forecast_ledger(
        FORECAST_LEDGER_PATH,
        forecast,
        usd_try,
        issued_at=generated_at,
        persist=False,
    )
    data_health = build_data_health(source_cache, warnings)
    calibration_samples = [
        specification["sample"]["calibration_examples"]
        for specification in forecast["horizons"].values()
    ]
    calibration_status = "calibrated" if forecast["model"]["is_calibrated"] else "experimental"
    calibration = {
        "status": calibration_status,
        "method": "as-of local reliability shrinkage on resolved walk-forward forecasts",
        "sample_size": min(calibration_samples),
        "horizons": forecast["backtest"]["metrics"],
        **forecast["backtest"],
    }
    briefing = build_briefing(primary_horizon, primary_score, market, macro, news, warnings)
    why_read = build_why_read(market, macro, news, briefing)
    trigger_cards = build_trigger_cards(market, macro, news)
    history_entry = {
        "as_of": generated_at,
        "primary_horizon": primary_horizon,
        "primary_score": primary_score,
        "curve": curve,
        "market_regime": market["regime_label"],
        "macro_regime": macro["regime_label"],
        "headline": briefing["house_call"],
        "stance": briefing["stance"],
        "evidence_coverage": briefing["evidence_coverage"],
        # Retained for schema compatibility with older history consumers. This
        # describes contextual data coverage, not forecast confidence.
        "confidence": briefing["evidence_coverage"],
        "forecast_id": forecast_id,
        "model_version": MODEL_VERSION,
        "data_cutoff": forecast["data_cutoff"],
    }
    snapshot = {
        "schema_version": "2.0",
        "forecast_id": forecast_id,
        "generated_at": generated_at,
        "data_cutoff": forecast["data_cutoff"],
        "primary_horizon": primary_horizon,
        "thresholds": THRESHOLDS,
        "curve": curve,
        "uncertainty": uncertainty,
        "primary_score": primary_score,
        "headline": briefing["house_call"],
        "briefing": briefing,
        "summary": build_summary(primary_score, market, macro, news, briefing),
        "why_read": why_read,
        "trigger_cards": trigger_cards,
        "charts": {
            "market_trend": build_market_trend_chart(usd_try, peer_pairs),
        },
        "market": market,
        "macro": macro,
        "news": news,
        "lira_attention": attention,
        "reasons": build_reasons(market, macro, news),
        "watchlist": build_watchlist(market, macro, news),
        "warnings": warnings,
        "history_entry": history_entry,
        "model": forecast["model"],
        "baseline": forecast["baseline"],
        "target": forecast["target"],
        "event_definition": forecast["event_definition"],
        "forecast": forecast,
        "calibration": calibration,
        "signed_drivers": forecast["signed_drivers"],
        "data_health": data_health,
        "source_freshness": {
            source["key"]: {
                "status": source["status"],
                "latest_observation": source.get("latest_observation"),
                "age_days": source.get("age_days"),
                "stale_after_days": source.get("stale_after_days"),
            }
            for source in data_health["sources"]
        },
        "track_record": {
            "live_ledger": ledger_summary(ledger),
            "backtest": forecast["backtest"],
            "warning": "Backtest results are not live outcomes; the append-only ledger is the live record.",
        },
        "_ledger_payload": ledger,
    }
    path_risk = build_path_risk(forecast)
    if path_risk is not None:
        snapshot["path_risk"] = path_risk
    expert_view = load_expert_view(
        EXPERT_PATH,
        forecast_id=forecast_id,
        model_version=MODEL_VERSION,
    )
    if expert_view is not None:
        snapshot["expert_view"] = expert_view
    return snapshot


def build_path_risk(forecast: dict[str, object]) -> dict[str, object] | None:
    """Normalize an optional any-time-breach contract for the browser bundle.

    The empirical terminal forecast remains the primary ``curve``.  This
    secondary object has its own event definition, labels and calibration so a
    probability of touching a level anywhere in the window cannot be mistaken
    for the probability at the exact terminal observation.
    """

    published = forecast.get("path_risk")
    if isinstance(published, dict):
        return published

    horizons = forecast.get("touch_horizons")
    event_definition = forecast.get("touch_event_definition")
    if not isinstance(horizons, dict) or not isinstance(event_definition, dict):
        return None
    normalized_event = dict(event_definition)
    normalized_event.setdefault(
        "relationship_to_terminal",
        (
            "A breach at any observed ECB daily reference-rate observation from t+1 through t+h is a different "
            "event from the primary exact-terminal event at t+h. The two probabilities are not "
            "interchangeable."
        ),
    )
    return {
        "contract": "any_time_breach",
        "event_definition": normalized_event,
        "horizons": horizons,
        "backtest": forecast.get("touch_backtest"),
        "signed_drivers": forecast.get("touch_signed_drivers"),
    }


def load_expert_view(
    path: Path,
    *,
    forecast_id: str,
    model_version: str,
) -> dict[str, object] | None:
    """Load judgment only when it was formed from this exact frozen forecast.

    A model refresh intentionally makes an older debate disappear from the
    live snapshot until experts have reviewed the new evidence.  The archive
    remains available in ``expert-latest.json``; it is never silently carried
    over or blended into the empirical estimate.
    """

    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"invalid expert archive {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError(f"invalid expert archive {path}: root must be an object")
    evidence = payload.get("evidence")
    if not isinstance(evidence, dict):
        raise ValueError(f"invalid expert archive {path}: evidence must be an object")
    if evidence.get("forecast_id") != forecast_id or evidence.get("model_version") != model_version:
        return None
    return payload


def atomic_write_json(path: Path, payload: object) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    temporary.replace(path)


def try_fetch(
    label: str,
    fetcher,
    fallback,
    warnings: list[str],
    source_cache: dict[str, object] | None = None,
    cache_key: str | None = None,
    serializer=None,
    deserializer=None,
):
    attempted_at = iso_utc()
    sources = source_cache.setdefault("sources", {}) if source_cache is not None else {}
    rule = SOURCE_RULES.get(cache_key or "")
    validator = rule[0] if rule is not None else (lambda _value: None)
    maximum_age_days = rule[1] if rule is not None else 30
    try:
        result = fetcher()
        metadata = {}
        if isinstance(result, SourcedData):
            value = result.value
            metadata = {"provider": result.provider, "native_id": result.native_id,
                        "provider_failures": list(result.attempts)}
        else:
            value = result
        validator(value)
        ensure_fresh(value, maximum_age_days=maximum_age_days)
        if source_cache is not None and cache_key and serializer is not None:
            payload = serializer(value)
            old = sources.get(cache_key)
            if cache_key.startswith("fred_") and isinstance(old, dict) and metadata:
                old_provider = old.get("provider", "FRED")
                history = old.get("payload")
                if (metadata["provider"] != old_provider and isinstance(history, list)
                        and old.get("checksum_sha256") == checksum(history)):
                    try:
                        previous = {p.observed_at: p.value for p in deserialize_series(history)}
                    except (TypeError, ValueError, OverflowError):
                        previous = {}
                    common = [p for p in value if p.observed_at in previous]
                    revisions = sum(previous[p.observed_at] != p.value for p in common)
                    metadata["provider_comparison"] = {
                        "previous": old_provider, "overlap": len(common), "differences": revisions,
                    }
                    if revisions:
                        warnings.append(f"{label} differs from {old_provider} on {revisions} shared dates")
            observed_at = latest_observation(value)
            sources[cache_key] = {
                **metadata,
                "label": label,
                "payload": payload,
                "fetched_at": attempted_at,
                "last_attempt_at": attempted_at,
                "latest_observation": iso_utc(observed_at) if observed_at is not None else None,
                "item_count": item_count(payload),
                "checksum_sha256": checksum(payload),
                "status": "fresh",
                "used_cache": False,
                "stale_after_days": maximum_age_days,
                "last_error": None,
            }
        return value
    except Exception as exc:  # noqa: BLE001
        failure_message = f"{label}: {exc}"
        entry = sources.get(cache_key) if cache_key else None
        if isinstance(entry, dict) and "payload" in entry and deserializer is not None:
            try:
                cached_payload = entry["payload"]
                recorded_checksum = entry.get("checksum_sha256")
                actual_checksum = checksum(cached_payload)
                if not isinstance(recorded_checksum, str) or not re.fullmatch(
                    r"[0-9a-f]{64}", recorded_checksum
                ):
                    raise UnsafeRemoteDataError("cached payload has no valid SHA-256 checksum")
                if recorded_checksum != actual_checksum:
                    raise UnsafeRemoteDataError("cached payload checksum does not match its content")
                cached = deserializer(cached_payload)
                validator(cached)
                ensure_fresh(cached, maximum_age_days=maximum_age_days)
            except Exception as cache_exc:  # noqa: BLE001
                failure_message += f"; cached fallback also failed: {cache_exc}"
                entry["status"] = "unavailable"
                entry["used_cache"] = False
                entry["last_attempt_at"] = attempted_at
                entry["last_error"] = str(exc)
            else:
                warnings.append(f"{label}: {exc}; using cached last-good data")
                entry["status"] = "cached_fallback"
                entry["used_cache"] = True
                entry["last_attempt_at"] = attempted_at
                entry["last_error"] = str(exc)
                return cached
        warnings.append(failure_message)
        if source_cache is not None and cache_key:
            if not isinstance(entry, dict):
                entry = {
                    "label": label,
                    "payload": None,
                    "fetched_at": None,
                    "latest_observation": None,
                    "item_count": 0,
                    "checksum_sha256": None,
                }
                sources[cache_key] = entry
            entry.update(
                {
                    "status": "unavailable",
                    "used_cache": False,
                    "last_attempt_at": attempted_at,
                    "stale_after_days": maximum_age_days,
                    "last_error": str(exc),
                }
            )
        return fallback


def source_is_usable(source_cache: dict[str, object], key: str) -> bool:
    sources = source_cache.get("sources", {})
    if not isinstance(sources, dict):
        return False
    entry = sources.get(key)
    return isinstance(entry, dict) and entry.get("status") in {"fresh", "cached_fallback"}


def build_market_section(
    usd_try: list[SeriesPoint],
    peer_pairs: dict[str, list[SeriesPoint]],
    cboe: dict[str, list[SeriesPoint]],
) -> dict:
    usd_try_latest = latest_point(usd_try)
    usd_try_5d = percent_change(usd_try, 5)
    usd_try_20d = percent_change(usd_try, 20)
    peer_changes_20d = {
        label: percent_change(points, 20)
        for label, points in peer_pairs.items()
    }
    valid_peer_changes = [value for value in peer_changes_20d.values() if value is not None]
    peer_avg_20d = mean(valid_peer_changes) if valid_peer_changes else None
    try_gap_20d = safe_subtract(usd_try_20d, peer_avg_20d)

    vix = latest_value(cboe["VIX"])
    vxeem = latest_value(cboe["VXEEM"])
    vvix = latest_value(cboe["VVIX"])
    ovx = latest_value(cboe["OVX"])
    gvz = latest_value(cboe["GVZ"])

    market_pressure = mean_available(
        [
            score_scale(usd_try_5d, -1.5, 4.0),
            score_scale(usd_try_20d, -2.0, 10.0),
            score_scale(try_gap_20d, -3.0, 8.0),
        ]
    )
    volatility_pressure = mean_available(
        [
            score_scale(vix, 12.0, 35.0),
            score_scale(vxeem, 18.0, 40.0),
            score_scale(vvix, 80.0, 150.0),
            mean_available([score_scale(ovx, 20.0, 60.0), score_scale(gvz, 10.0, 30.0)]),
        ]
    )
    if market_pressure is None:
        regime_label = "Market-pressure data unavailable"
    elif market_pressure >= 66:
        regime_label = "TRY under acute market pressure"
    elif market_pressure >= 48:
        regime_label = "Broad EM stress with TRY vulnerability"
    else:
        regime_label = "Market pressure contained"

    return {
        "regime_label": regime_label,
        "usd_try": {
            "latest": round_or_none(usd_try_latest.value if usd_try_latest else None, 4),
            "date": format_date(usd_try_latest.observed_at if usd_try_latest else None),
            "change_5d": round_or_none(usd_try_5d, 3),
            "change_20d": round_or_none(usd_try_20d, 3),
        },
        "peer_avg_20d": round_or_none(peer_avg_20d, 3),
        "try_gap_20d": round_or_none(try_gap_20d, 3),
        "peers": [
            {
                "label": label,
                "change_20d": round_or_none(change, 3),
                "latest": round_or_none(latest_value(points), 4),
            }
            for label, points in peer_pairs.items()
            for change in [peer_changes_20d[label]]
        ],
        "volatility": {
            "VIX": round_or_none(vix, 2),
            "VXEEM": round_or_none(vxeem, 2),
            "VVIX": round_or_none(vvix, 2),
            "OVX": round_or_none(ovx, 2),
            "GVZ": round_or_none(gvz, 2),
        },
        "scores": {
            "market_pressure": round_or_none(market_pressure, 1),
            "volatility_pressure": round_or_none(volatility_pressure, 1),
        },
    }


def build_macro_section(
    fred: dict[str, list[SeriesPoint]],
    policy_rate: list[SeriesPoint],
    reserves: dict[str, list[SeriesPoint]],
) -> dict:
    dxy_change_20d = percent_change(fred["DTWEXBGS"], 20)
    fed_funds = latest_value(fred["FEDFUNDS"])
    us10y = latest_value(fred["DGS10"])
    us2y = latest_value(fred["DGS2"])
    policy_latest = latest_value(policy_rate)
    official_reserves_latest = latest_value(reserves["official_reserve_assets"])
    fx_reserves_latest = latest_value(reserves["fx_reserves"])
    official_reserves_change = percent_change(reserves["official_reserve_assets"], 4)
    fx_reserves_change = percent_change(reserves["fx_reserves"], 4)

    global_pressure = mean_available(
        [
            score_scale(dxy_change_20d, -1.0, 4.0),
            score_scale(us2y, 2.0, 5.5),
            score_scale(fed_funds, 2.0, 5.5),
        ]
    )
    policy_support_score = score_scale(policy_latest, 10.0, 50.0)
    domestic_pressure = mean_available(
        [
            100.0 - policy_support_score if policy_support_score is not None else None,
            score_scale(negative_or_zero(official_reserves_change), 0.0, 12.0),
            score_scale(negative_or_zero(fx_reserves_change), 0.0, 12.0),
        ]
    )

    policy_available = policy_latest is not None
    reserves_available = official_reserves_change is not None or fx_reserves_change is not None

    if not policy_available and not reserves_available:
        regime_label = "Domestic-policy and reserve data unavailable"
    elif policy_available and not reserves_available:
        regime_label = "Policy-rate signal available; reserve trend unavailable"
    elif reserves_available and not policy_available:
        regime_label = "Reserve trend available; policy rate unavailable"
    elif domestic_pressure >= 66:
        regime_label = "Domestic cushion is thin"
    elif domestic_pressure >= 48:
        regime_label = "Domestic support is mixed"
    else:
        regime_label = "Domestic policy and reserves are supportive"
    return {
        "regime_label": regime_label,
        "global": {
            "fed_funds": round_or_none(fed_funds, 2),
            "us_2y": round_or_none(us2y, 2),
            "us_10y": round_or_none(us10y, 2),
            "broad_dollar_change_20d": round_or_none(dxy_change_20d, 3),
        },
        "turkey": {
            "policy_rate": round_or_none(policy_latest, 2),
            "official_reserve_assets": round_or_none(official_reserves_latest, 1),
            "fx_reserves": round_or_none(fx_reserves_latest, 1),
            "official_reserve_assets_change_4w": round_or_none(official_reserves_change, 3),
            "fx_reserves_change_4w": round_or_none(fx_reserves_change, 3),
        },
        "scores": {
            "global_pressure": round_or_none(global_pressure, 1),
            "domestic_pressure": round_or_none(domestic_pressure, 1),
        },
    }


def build_attention_section(source_cache: dict, warnings: list[str], as_of: date) -> dict | None:
    # Never carry the retired search feed into current coverage or use it as a fallback.
    source_cache.setdefault("sources", {}).pop("reddit_rss", None)
    days = try_fetch(
        "Wikipedia lira views (TR and EN)",
        lambda: SourcedData(
            fetch_views(fetch_text, as_of - timedelta(days=1)),
            "Wikimedia Analytics", "Türk lirası (TR) · Turkish lira (EN)",
        ),
        [], warnings, source_cache, "wikimedia_lira", serialize_views, deserialize_views,
    )
    return attention_summary(days)


def build_news_section(
    headlines: list[FeedEntry],
    *,
    headline_available: bool = True,
) -> dict:
    now = datetime.now(UTC).replace(tzinfo=None)
    lookback = now - timedelta(days=14)
    headline_recent = [entry for entry in headlines if entry.published_at >= lookback]
    headline_count = len(headline_recent) if headline_available else None
    news_pressure = score_scale(headline_count, 5, 40)
    return {
        "headline_count_14d": headline_count,
        "headline_feed_available": headline_available,
        "score": round(news_pressure, 1) if news_pressure is not None else None,
        "recent_headlines": [
            {
                "title": entry.title,
                "link": entry.link,
                "published_at": format_date(entry.published_at),
            }
            for entry in headline_recent[:6]
        ],
    }


def build_market_trend_chart(
    usd_try: list[SeriesPoint],
    peer_pairs: dict[str, list[SeriesPoint]],
    lookback: int = 20,
) -> dict:
    usd_path = normalized_change_points(usd_try, lookback)
    peer_path = build_peer_basket_path(peer_pairs, lookback)
    return {
        "title": "USD/TRY vs peer basket",
        "subtitle": "Last 20 sessions, normalized to 0% at the start of the window.",
        "unit": "Percent change from start",
        "series": [
            {"label": "USD/TRY", "points": usd_path},
            {"label": "Peer basket", "points": peer_path},
        ],
    }


def build_score_history_chart(history: list[dict], lookback: int = 30) -> dict:
    comparable = [
        entry
        for entry in history
        if entry.get("model_version") == MODEL_VERSION and entry.get("forecast_id")
    ]
    points = [
        {
            "date": entry.get("as_of", "")[:10],
            "value": round(entry.get("primary_score", 0.0), 1),
            "stance": entry.get("stance", "n/a"),
        }
        for entry in comparable[-lookback:]
        if entry.get("as_of") and entry.get("primary_score") is not None
    ]
    return {
        "title": "Primary score history",
        "subtitle": f"Publications from model {MODEL_VERSION} only; legacy index history is excluded.",
        "unit": "Experimental probability estimate (%)",
        "series": [
            {
                "label": "Primary score",
                "points": points,
            }
        ],
    }


def build_peer_basket_path(peer_pairs: dict[str, list[SeriesPoint]], lookback: int) -> list[dict]:
    normalized_paths = [
        normalized_change_points(points, lookback)
        for points in peer_pairs.values()
    ]
    usable_paths = [path for path in normalized_paths if len(path) >= 2]
    if not usable_paths:
        return []

    common_length = min(len(path) for path in usable_paths)
    trimmed = [path[-common_length:] for path in usable_paths]
    return [
        {
            "date": trimmed[0][index]["date"],
            "value": round(mean(path[index]["value"] for path in trimmed), 2),
        }
        for index in range(common_length)
    ]


def normalized_change_points(points: list[SeriesPoint], lookback: int) -> list[dict]:
    if len(points) < 2:
        return []
    trimmed = points[-lookback:]
    base_value = trimmed[0].value
    if base_value == 0:
        return []
    return [
        {
            "date": format_date(point.observed_at),
            "value": round(((point.value - base_value) / base_value) * 100.0, 2),
        }
        for point in trimmed
    ]


def build_summary(primary_score: float, market: dict, macro: dict, news: dict, briefing: dict) -> dict:
    return {
        "deck": briefing["house_call"],
        "primary_message": briefing["house_call"],
        "market_message": (
            f"USD/TRY is {format_change(market['usd_try']['change_20d'])} over 20 sessions, "
            f"with TRY vs peers at {format_change(market['try_gap_20d'])}."
        ),
        "macro_message": build_macro_message(macro),
        "news_message": build_news_message(news),
    }


def build_briefing(
    primary_horizon: str,
    primary_score: float,
    market: dict,
    macro: dict,
    news: dict,
    warnings: list[str],
) -> dict:
    stance = risk_band_label(primary_score).replace(" risk", "").replace(" backdrop", "")
    evidence_coverage = infer_evidence_coverage(market, macro, warnings)
    caveat = build_caveat_summary(macro, warnings)
    return {
        "stance": stance,
        "probability": round(primary_score, 1),
        "primary_horizon": primary_horizon,
        "evidence_coverage": evidence_coverage,
        # Compatibility alias for the v2 browser schema. It must not be
        # interpreted as statistical or expert confidence.
        "confidence": evidence_coverage,
        "caveat_severity": caveat["severity"],
        "caveat_message": caveat["message"],
        "house_call": build_house_call(primary_score, market, macro, news, caveat),
    }


def build_why_read(market: dict, macro: dict, news: dict, briefing: dict) -> list[dict]:
    return [
        {
            "label": "Pressure",
            "title": "Reference-rate pressure is visible",
            "detail": (
                f"TRY is {format_change(market['try_gap_20d'])} weaker than the peer basket over 20 sessions, "
                f"while USD/TRY is {format_change(market['usd_try']['change_20d'])} over the same window."
            ),
        },
        {
            "label": "Domestic context",
            "title": domestic_lens_title(macro),
            "detail": domestic_lens_detail(macro),
        },
        {
            "label": "Unclear",
            "title": "External macro is still cloudy",
            "detail": build_unclear_message(macro, news, briefing),
        },
    ]


def build_trigger_cards(market: dict, macro: dict, news: dict) -> list[dict]:
    triggers = [
        {
            "title": "TRY vs peers",
            "detail": (
                f"If TRY keeps lagging the peer basket beyond the current {format_change(market['try_gap_20d'])} gap, "
                "that would strengthen the contextual depreciation-pressure case. It does not mechanically "
                "change the empirical curve."
            ),
            "now": f"Now {format_change(market['try_gap_20d'])} over 20 sessions",
        },
        {
            "title": "Reserve trend",
            "detail": (
                "A fresh multi-week CBRT reserve series is required before reserve momentum can be described as "
                "supportive or deteriorating."
                if macro["turkey"]["official_reserve_assets_change_4w"] is None
                else (
                    "A renewed decline would weaken the contextual reserve cushion. It does not mechanically "
                    "change the empirical curve."
                )
            ),
            "now": (
                "Unavailable in this snapshot"
                if macro["turkey"]["official_reserve_assets_change_4w"] is None
                else f"Now {format_change(macro['turkey']['official_reserve_assets_change_4w'])} over 4 weeks"
            ),
        },
    ]

    if macro["global"]["broad_dollar_change_20d"] is None and macro["global"]["us_2y"] is None:
        triggers.append(
            {
                "title": "Global macro clarity",
                "detail": (
                    "Global-rates and dollar context is UNKNOWN until valid feeds return. Stronger USD pressure in "
                    "restored data would strengthen the contextual risk case; no value is assumed in the meantime."
                ),
                "now": "Now: UNKNOWN — required global feeds are unavailable",
            }
        )
    else:
        triggers.append(
            {
                "title": "Volatility regime",
                "detail": (
                    "If global and EM volatility break higher together, that would flag greater short-horizon "
                    "contextual stress. The empirical estimate changes only with its price-history inputs."
                ),
                "now": (
                    f"Now VIX/VXEEM are {format_number(market['volatility']['VIX'])}/"
                    f"{format_number(market['volatility']['VXEEM'])}"
                ),
            }
        )

    if count_at_least(news["headline_count_14d"], 6):
        triggers[2] = {
            "title": "Headline intensity",
            "detail": (
                "A denser cluster of policy, inflation, or sanctions headlines would raise qualitative event-risk "
                "attention; headline counts do not enter the empirical estimate."
            ),
            "now": f"Now {format_count(news['headline_count_14d'])} news items in 14 days",
        }

    return triggers


def build_reasons(market: dict, macro: dict, news: dict) -> list[dict]:
    candidates = [
        (
            market["scores"]["market_pressure"],
            "Price action",
            f"USD/TRY 20-session move is {format_change(market['usd_try']['change_20d'])}.",
        ),
        (
            market["scores"]["volatility_pressure"],
            "Volatility",
            (
                f"VIX is {format_number(market['volatility']['VIX'])}, "
                f"VXEEM is {format_number(market['volatility']['VXEEM'])}."
            ),
        ),
        (
            macro["scores"]["global_pressure"],
            "Global macro",
            build_global_reason(macro),
        ),
        (
            macro["scores"]["domestic_pressure"],
            "Turkey policy and reserves",
            domestic_lens_detail(macro),
        ),
        (
            news["score"],
            "Headline flow",
            build_news_message(news),
        ),
    ]
    candidates = [item for item in candidates if isinstance(item[0], (int, float))]
    candidates.sort(key=lambda item: item[0], reverse=True)
    return [
        {"title": title, "detail": detail, "score": round(score, 1)}
        for score, title, detail in candidates[:4]
    ]


def build_watchlist(market: dict, macro: dict, news: dict) -> list[str]:
    return [
        (
            "Watch whether USD/TRY keeps outrunning the peer basket; "
            f"current 20-session gap is {format_change(market['try_gap_20d'])}."
        ),
        (
            "Watch for a fresh CBRT reserve series before drawing a trend conclusion."
            if macro["turkey"]["official_reserve_assets_change_4w"] is None
            else "Watch reserve trend updates from CBRT; official reserve assets are "
            f"{format_change(macro['turkey']['official_reserve_assets_change_4w'])} over the latest reserve window."
        ),
        (
            "Watch global volatility proxies; VIX/VXEEM are "
            f"{format_number(market['volatility']['VIX'])}/{format_number(market['volatility']['VXEEM'])}."
        ),
        (
            "Watch headline intensity; the current 14-day count is "
            f"{format_count(news['headline_count_14d'])} news items."
        ),
    ]


def risk_band_label(primary_score: float) -> str:
    if primary_score >= 70:
        return "High depreciation risk"
    if primary_score >= 50:
        return "Elevated depreciation risk"
    if primary_score >= 35:
        return "Moderate depreciation risk"
    return "Contained depreciation risk"


def build_house_call(primary_score: float, market: dict, macro: dict, news: dict, caveat: dict) -> str:
    model_read = (
        f"The primary exact-terminal estimate is {primary_score:.1f}% "
        f"({risk_band_label(primary_score).lower()})."
    )
    if caveat["severity"] == "high":
        return (
            f"{model_read} Material contextual evidence is unavailable and remains UNKNOWN; "
            "inspect source health before drawing a macro conclusion."
        )
    if count_at_least(news["headline_count_14d"], 6):
        return (
            f"{model_read} Public headline volume is elevated, but it remains contextual and is not an input "
            "to the empirical estimate."
        )
    return (
        f"{model_read} Market, macro and news lenses are displayed separately and do not alter this model output."
    )


def infer_evidence_coverage(market: dict, macro: dict, warnings: list[str]) -> str:
    """Classify contextual feed coverage; this is not forecast confidence."""
    score = 0
    if market["usd_try"]["latest"] is not None:
        score += 2
    if market["try_gap_20d"] is not None:
        score += 1
    if market["volatility"]["VIX"] is not None and market["volatility"]["VXEEM"] is not None:
        score += 1
    if macro["turkey"]["policy_rate"] is not None:
        score += 1
    if macro["turkey"]["official_reserve_assets"] is not None:
        score += 1
    if any(
        value is not None
        for value in (
            macro["global"]["fed_funds"],
            macro["global"]["us_2y"],
            macro["global"]["broad_dollar_change_20d"],
        )
    ):
        score += 1
    score -= min(len(warnings), 4) * 0.5

    if score >= 5.5:
        return "high"
    if score >= 3.5:
        return "medium"
    return "low"


def build_caveat_summary(macro: dict, warnings: list[str]) -> dict:
    global_missing = (
        macro["global"]["fed_funds"] is None
        and macro["global"]["us_2y"] is None
        and macro["global"]["broad_dollar_change_20d"] is None
    )
    policy_missing = macro["turkey"]["policy_rate"] is None
    reserves_missing = macro["turkey"]["official_reserve_assets_change_4w"] is None
    if global_missing:
        return {
            "severity": "high",
            "message": (
                "Global rates and dollar feeds were incomplete, so the external macro read is less certain than the "
                "market and domestic read."
            ),
        }
    if policy_missing and reserves_missing:
        return {
            "severity": "high",
            "message": (
                "Fresh CBRT policy-rate and multi-week reserve evidence was unavailable. The price-history model can "
                "still run, but its domestic macro context is incomplete."
            ),
        }
    if policy_missing or reserves_missing or warnings:
        return {
            "severity": "medium",
            "message": (
                "One or more contextual public feeds were unavailable. The core price-history model is unaffected, "
                "but the missing context must not be read as neutral evidence."
            ),
        }
    return {
        "severity": "low",
        "message": "Public feeds landed cleanly in this snapshot.",
    }


def build_data_health(source_cache: dict[str, object], warnings: list[str]) -> dict:
    sources_payload = source_cache.get("sources", {})
    sources: list[dict] = []
    if isinstance(sources_payload, dict):
        for key, value in sorted(sources_payload.items()):
            if not isinstance(value, dict):
                continue
            latest_text = value.get("latest_observation")
            latest_date = None
            if isinstance(latest_text, str):
                try:
                    latest_date = datetime.fromisoformat(latest_text.replace("Z", "+00:00"))
                except ValueError:
                    latest_date = None
            sources.append(
                {
                    "key": key,
                    "id": key,
                    "label": value.get("label", key),
                    **{field: value[field] for field in ("provider", "native_id", "provider_failures", "provider_comparison")
                       if field in value},
                    "status": value.get("status", "unknown"),
                    "fetched_at": value.get("fetched_at"),
                    "latest_observation": latest_text,
                    "observed_at": latest_text,
                    "age_days": round(age_days(latest_date), 1) if latest_date is not None else None,
                    "item_count": value.get("item_count", 0),
                    "checksum_sha256": value.get("checksum_sha256"),
                    "used_cache": bool(value.get("used_cache", False)),
                    "stale_after_days": value.get("stale_after_days"),
                    "last_error": value.get("last_error"),
                }
            )
    for source in sources:
        if source.get("observed_at") is None:
            source.pop("observed_at", None)
    status_by_key = {source["key"]: source["status"] for source in sources}
    usable_statuses = {"fresh", "cached_fallback"}
    forecast_required = ("ecb_eurtry", "ecb_eurusd")
    forecast_ready = all(status_by_key.get(key) in usable_statuses for key in forecast_required)
    unavailable = [source["key"] for source in sources if source["status"] not in usable_statuses]
    unavailable_or_stale = [source["key"] for source in sources if source["status"] != "fresh"]
    overall = "healthy" if not unavailable_or_stale and not warnings else "degraded"
    if not forecast_ready:
        overall = "blocked"
    fresh_count = sum(source["status"] == "fresh" for source in sources)
    stale_count = sum(source["status"] == "cached_fallback" for source in sources)
    unavailable_count = sum(source["status"] not in usable_statuses for source in sources)
    return {
        "status": overall,
        "overall_status": overall,
        "forecast_ready": forecast_ready,
        "forecast_required_sources": list(forecast_required),
        "available_source_count": sum(source["status"] in usable_statuses for source in sources),
        "total_source_count": len(sources),
        "fresh_count": fresh_count,
        "stale_count": stale_count,
        "unavailable_count": unavailable_count,
        "coverage_ratio": round(
            sum(source["status"] in usable_statuses for source in sources) / len(sources), 3
        ) if sources else 0.0,
        "unavailable_sources": unavailable,
        "unavailable_or_stale_sources": unavailable_or_stale,
        "missing_data_policy": (
            "Missing, stale, empty or semantically invalid inputs are unavailable; they are never converted to neutral evidence."
        ),
        "cache_policy": (
            "Only semantically valid, fresh responses replace last-good payloads. Cached data must independently pass "
            "the same validation and observation-age gate."
        ),
        "sources": sources,
    }


def build_unclear_message(macro: dict, news: dict, briefing: dict) -> str:
    if briefing["caveat_severity"] == "high":
        return briefing["caveat_message"]
    if news["headline_count_14d"] == 0:
        return (
            "Google News captured no recent headlines. This is descriptive context and does not change "
            "the price-history model."
        )
    if macro["global"]["broad_dollar_change_20d"] is None:
        return "The external macro lens is UNKNOWN because key global-rate feeds were incomplete."
    return briefing["caveat_message"]


def load_source_cache() -> dict[str, object]:
    if not SOURCE_CACHE_PATH.exists():
        return {"schema_version": "2.0", "sources": {}}
    try:
        payload = json.loads(SOURCE_CACHE_PATH.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {"schema_version": "2.0", "sources": {}}
    if isinstance(payload, dict) and isinstance(payload.get("sources"), dict):
        payload["schema_version"] = "2.0"
        return payload

    # One-time migration from the v1 payload-only cache. The old data remains
    # available as a fallback but must pass the v2 semantic and freshness gates.
    migrated: dict[str, object] = {"schema_version": "2.0", "sources": {}}
    generated_at = None
    try:
        generated_at = json.loads(LATEST_PATH.read_text(encoding="utf-8")).get("generated_at")
    except (OSError, json.JSONDecodeError, AttributeError):
        pass
    for key, cached_payload in payload.items() if isinstance(payload, dict) else []:
        migrated["sources"][key] = {
            "label": key,
            "payload": cached_payload,
            "fetched_at": generated_at,
            "last_attempt_at": None,
            "latest_observation": _latest_serialized_observation(cached_payload),
            "item_count": _serialized_item_count(cached_payload),
            "checksum_sha256": checksum(cached_payload),
            "status": "legacy_unverified",
            "used_cache": False,
            "stale_after_days": SOURCE_RULES.get(key, (None, 30))[1],
            "last_error": None,
        }
    return migrated


def _latest_serialized_observation(payload: object) -> str | None:
    candidates: list[str] = []
    if isinstance(payload, list):
        for item in payload:
            if not isinstance(item, dict):
                continue
            value = item.get("observed_at") or item.get("published_at")
            if isinstance(value, str):
                candidates.append(value)
    elif isinstance(payload, dict):
        for value in payload.values():
            nested = _latest_serialized_observation(value)
            if nested is not None:
                candidates.append(nested)
    if not candidates:
        return None
    latest = max(candidates)
    try:
        return iso_utc(datetime.fromisoformat(latest.replace("Z", "+00:00")))
    except ValueError:
        return latest


def _serialized_item_count(payload: object) -> int:
    if isinstance(payload, list):
        return len(payload)
    if isinstance(payload, dict):
        return sum(_serialized_item_count(value) for value in payload.values())
    return 0


def serialize_series(points: list[SeriesPoint], keep: int = 800) -> list[dict]:
    trimmed = points[-keep:]
    return [
        {
            "observed_at": point.observed_at.isoformat(),
            "value": point.value,
        }
        for point in trimmed
    ]


def serialize_series_long(points: list[SeriesPoint]) -> list[dict]:
    """Retain the long FX/peer history required by the empirical model."""
    return serialize_series(points, keep=5000)


def deserialize_series(payload: object) -> list[SeriesPoint]:
    if not isinstance(payload, list):
        return []
    return [
        SeriesPoint(
            observed_at=datetime.fromisoformat(str(item["observed_at"])),
            value=float(item["value"]),
        )
        for item in payload
        if isinstance(item, dict) and "observed_at" in item and "value" in item
    ]


def serialize_series_map(series_map: dict[str, list[SeriesPoint]]) -> dict[str, list[dict]]:
    return {
        key: serialize_series(points)
        for key, points in series_map.items()
    }


def deserialize_series_map(payload: object) -> dict[str, list[SeriesPoint]]:
    if not isinstance(payload, dict):
        return {}
    return {
        str(key): deserialize_series(value)
        for key, value in payload.items()
    }


def serialize_feed(entries: list[FeedEntry]) -> list[dict]:
    return [
        {
            "title": entry.title,
            "link": entry.link,
            "published_at": entry.published_at.isoformat(),
        }
        for entry in entries
    ]


def deserialize_feed(payload: object) -> list[FeedEntry]:
    if not isinstance(payload, list):
        return []
    return [
        FeedEntry(
            title=str(item["title"]),
            link=str(item["link"]) if item.get("link") is not None else None,
            published_at=datetime.fromisoformat(str(item["published_at"])),
        )
        for item in payload
        if isinstance(item, dict) and "title" in item and "published_at" in item
    ]


def update_history(snapshot: dict) -> list[dict]:
    if HISTORY_PATH.exists():
        history = json.loads(HISTORY_PATH.read_text(encoding="utf-8"))
    else:
        history = []

    entry = snapshot["history_entry"]
    entry_day = entry["as_of"][:10]
    updated = False
    for index, existing in enumerate(history):
        if existing.get("as_of", "")[:10] == entry_day:
            history[index] = entry
            updated = True
            break
    if not updated:
        history.append(entry)
    history.sort(key=lambda item: item.get("as_of", ""))
    # Keep enough daily publications for more than one year. The dedicated
    # forecast ledger is append-only and is never trimmed.
    return history[-550:]


def fetch_ecb_series(series_code: str, *, last_n: int = 5000) -> list[SeriesPoint]:
    url = (
        "https://data-api.ecb.europa.eu/service/data/EXR/"
        f"{series_code}?lastNObservations={last_n}&format=csvdata"
    )
    csv_text = fetch_text(url, accept="text/csv, */*")
    points: list[SeriesPoint] = []
    for row_index, row in enumerate(DictReader(StringIO(csv_text))):
        if row_index >= MAX_TABULAR_ROWS:
            raise UnsafeRemoteDataError("ECB response contains too many rows")
        date_value = parse_date(row.get("TIME_PERIOD"))
        close_value = parse_float(row.get("OBS_VALUE"))
        if date_value is None or close_value is None:
            continue
        points.append(SeriesPoint(date_value, close_value))
    return sorted(points, key=lambda item: item.observed_at)


def read_board_archive(payload: bytes, release: str) -> dict[str, list[SeriesPoint]]:
    options = dict(label=f"Board {release}", maximum_entries=MAX_OUTER_ARCHIVE_ENTRIES)
    preflight_zip_bytes(payload, maximum_bytes=MAX_TEXT_RESPONSE_BYTES, **options)
    name = f"{release}_data.xml"
    with zipfile.ZipFile(BytesIO(payload)) as archive:
        # Only the streamed H.15 member can exceed the in-memory member cap.
        validate_zip_archive(archive, maximum_member_bytes=BOARD_XML_LIMITS[release],
                             maximum_total_bytes=MAX_ARCHIVE_TOTAL_BYTES, **options)
        if any(i.filename != name and i.file_size > MAX_ARCHIVE_MEMBER_BYTES for i in archive.infolist()):
            raise UnsafeRemoteDataError("oversized auxiliary Board member")
        if archive.namelist().count(name) != 1:
            raise DataQualityError("missing or ambiguous Board data member")
        with archive.open(name) as stream:
            return read_board_xml(stream, release)


class USMacroFeeds:
    """Share downloads and timeouts for one build only, never across refreshes."""

    def __init__(self):
        self.releases = {}
        self.fred_timed_out = False

    def _once(self, key, fetch):
        if key not in self.releases:
            try:
                self.releases[key] = fetch()
            except Exception as exc:
                self.releases[key] = exc
        result = self.releases[key]
        if isinstance(result, Exception):
            raise result
        return result

    def _board(self, release, code):
        def download():
            raw = fetch_bytes(BOARD_URLS[release], maximum_bytes=MAX_TEXT_RESPONSE_BYTES)
            return read_board_archive(raw, release)

        return self._once(release, download)[code]

    def _treasury(self, code):
        def annual(year):
            return self._once(year, lambda: parse_treasury(
                fetch_text(treasury_url(year), accept="text/csv, */*"), year
            ))[code]

        year = datetime.now(UTC).year
        points = annual(year)
        if len(points) < 100:
            points = annual(year - 1) + points
        return points

    def fetch(self, code: str) -> SourcedData:
        release, native, _ = BOARD_SERIES[code]
        feeds = [(f"Federal Reserve H.{release[1:]}", native, lambda: self._board(release, code))]
        if code in TREASURY_COLUMNS:
            feeds.append(("US Treasury", TREASURY_COLUMNS[code], lambda: self._treasury(code)))
        feeds.append(("FRED", code, lambda: fetch_fred_series(code)))
        attempts = []
        validate, days = SOURCE_RULES[f"fred_{code.casefold()}"]
        for provider, native_id, load in feeds:
            if provider == "FRED" and self.fred_timed_out:
                attempts.append("FRED skipped after timeout")
                continue
            try:
                points = load()
                validate(points)
                ensure_fresh(points, maximum_age_days=days)
                return SourcedData(points, provider, native_id, tuple(attempts))
            except UnsafeRemoteDataError:
                raise
            except (OSError, ValueError, RuntimeError, KeyError, TypeError, csv.Error,
                    expat.ExpatError, zipfile.BadZipFile, EOFError) as exc:
                # Never copy response text or transport URLs into the public bundle.
                cause = exc.__cause__ or exc
                if provider == "FRED" and isinstance(getattr(cause, "reason", cause), TimeoutError):
                    self.fred_timed_out = True
                reason = str(cause) if isinstance(cause, DataQualityError) else type(cause).__name__
                attempts.append(f"{provider} {reason}")
        raise DataQualityError(", ".join(attempts))


def fetch_fred_series(series_code: str) -> list[SeriesPoint]:
    if series_code not in FRED_SERIES:
        raise UnsafeRemoteDataError("unknown FRED series")
    url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_code}"
    csv_text = fetch_text(url, accept="text/csv, */*")
    reader = DictReader(StringIO(csv_text.lstrip("\ufeff")), strict=True)
    if reader.fieldnames not in (["DATE", series_code], ["observation_date", series_code]):
        raise DataQualityError("unexpected FRED columns")
    points = []
    for row_index, row in enumerate(reader):
        if row_index >= MAX_TABULAR_ROWS:
            raise UnsafeRemoteDataError("FRED response contains too many rows")
        if None in row or row[series_code] is None:
            raise DataQualityError("invalid FRED record")
        if row[series_code] not in ("", "."):
            when = datetime.strptime(row[reader.fieldnames[0]], "%Y-%m-%d")
            points.append(SeriesPoint(when, float(row[series_code])))
    return points


def fetch_cboe_series(symbol: str) -> list[SeriesPoint]:
    path = CBOE_HISTORY_PATHS.get(symbol)
    if not path:
        raise UnsafeRemoteDataError("unknown Cboe history series")
    url = f"https://{CBOE_HISTORY_HOST}{path}"
    csv_text = fetch_text(url, accept="text/csv, */*")
    points: list[SeriesPoint] = []
    for row_index, row in enumerate(DictReader(StringIO(csv_text))):
        if row_index >= MAX_TABULAR_ROWS:
            raise UnsafeRemoteDataError("Cboe response contains too many rows")
        date_value = parse_date(row.get("DATE"))
        close_value = parse_float(
            row.get("CLOSE")
            or row.get(symbol)
            or row.get(symbol.upper())
            or row.get(symbol.lower())
        )
        if date_value is None or close_value is None:
            continue
        points.append(SeriesPoint(date_value, close_value))
    return sorted(points, key=lambda item: item.observed_at)


def fetch_cbrt_policy_rate() -> list[SeriesPoint]:
    html_text = fetch_text(CBRT_POLICY_RATE_URL)
    parser = VisibleTextParser()
    parser.feed(html_text)
    matches = re.findall(
        r"(?P<date>\d{2}\.\d{2}\.\d{4})\s*-\s*(?P<rate>\d{1,2}(?:[.,]\d{1,2})?)",
        parser.text(),
    )
    points: dict[datetime, SeriesPoint] = {}
    for date_text, rate_text in matches:
        date_value = parse_date(date_text)
        rate_value = parse_float(rate_text)
        if date_value is None or rate_value is None:
            continue
        points[date_value] = SeriesPoint(date_value, rate_value)
    return sorted(points.values(), key=lambda item: item.observed_at)


def fetch_cbrt_reserves(cache: dict) -> SourcedData:
    page = fetch_text(CBRT_RESERVES_URL)
    url = extract_cbrt_irfcl_zip_url(page, CBRT_RESERVES_URL)
    filename = PurePosixPath(urlsplit(url).path).stem
    release = datetime.strptime(filename.split("_")[1], "%Y%m%d")
    fragment = parse_cbrt_weekly(fetch_bytes(url), release)
    if "cbrt_weekly" not in cache:
        # Initial observations from dated CBRT releases. They can never stand in
        # for a current download or replace a damaged staging file.
        seed = Path(__file__).with_name("cbrt_weekly_seed.json")
        cache["cbrt_weekly"] = json.loads(seed.read_text(encoding="utf-8"))
    series = merge_reserves(cache, fragment, release, url.split("?")[0])
    return SourcedData(series, "CBRT", filename)


def fetch_rss_entries(url: str) -> list[FeedEntry]:
    xml_text = fetch_text(url, accept="application/rss+xml, application/xml, text/xml, */*")
    root = parse_xml_document(xml_text, label="RSS feed")
    channel = root.find("channel")
    items = channel.findall("item") if channel is not None else root.findall(".//item")
    entries: list[FeedEntry] = []
    for item in items[:25]:
        title = clean_xml_text(item.findtext("title")) or "Untitled entry"
        link = clean_xml_text(item.findtext("link"))
        published = parse_feed_datetime(clean_xml_text(item.findtext("pubDate")))
        if published is None:
            continue
        title = title[:MAX_FEED_TITLE_CHARS]
        if link is not None:
            link = sanitize_feed_link(link)
        entries.append(FeedEntry(title=title, link=link, published_at=published))
    return entries


def derive_usd_cross(series_in_quote: list[SeriesPoint], eur_usd: list[SeriesPoint]) -> list[SeriesPoint]:
    eur_usd_map = {point.observed_at.date(): point.value for point in eur_usd}
    derived: list[SeriesPoint] = []
    for point in series_in_quote:
        eur_usd_value = eur_usd_map.get(point.observed_at.date())
        if eur_usd_value is None or eur_usd_value == 0:
            continue
        derived.append(SeriesPoint(point.observed_at, point.value / eur_usd_value))
    return derived


def read_bounded_response(response, *, maximum_bytes: int, label: str) -> bytes:  # noqa: ANN001
    """Read at most ``maximum_bytes`` and reject misleading length metadata."""

    raw_length = response.headers.get("Content-Length")
    if raw_length is not None:
        try:
            declared_length = int(raw_length)
        except (TypeError, ValueError) as exc:
            raise UnsafeRemoteDataError(f"{label} has an invalid Content-Length") from exc
        if declared_length < 0:
            raise UnsafeRemoteDataError(f"{label} has a negative Content-Length")
        if declared_length > maximum_bytes:
            raise UnsafeRemoteDataError(
                f"{label} declares {declared_length} bytes; limit is {maximum_bytes}"
            )
    payload = response.read(maximum_bytes + 1)
    if len(payload) > maximum_bytes:
        raise UnsafeRemoteDataError(f"{label} exceeds the {maximum_bytes}-byte limit")
    return payload


def transport_error(url: str, cause: Exception | None) -> RuntimeError:
    reason = f"HTTP {cause.code}" if isinstance(cause, HTTPError) else type(getattr(cause, "reason", cause)).__name__
    return RuntimeError(f"Fetch failed for {urlsplit(url).hostname} ({reason})")


def fetch_text(url: str, *, accept: str | None = None) -> str:
    validate_remote_url(url)
    last_error: Exception | None = None
    user_agents = [
        (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/135.0 Safari/537.36"
        ),
        "Mozilla/5.0",
    ]
    wikimedia = urlsplit(url).hostname == "wikimedia.org"
    if wikimedia:
        user_agents = [WIKIMEDIA_USER_AGENT]
    for attempt in range(2):
        request = Request(
            url,
            headers={
                "User-Agent": user_agents[attempt % len(user_agents)],
                "Connection": "close",
                **({"Accept": accept} if accept else {}),
            },
        )
        try:
            with REMOTE_OPENER.open(request, timeout=15) as response:
                validate_destination(url, response.geturl())
                payload = read_bounded_response(
                    response,
                    maximum_bytes=64 * 1024 if wikimedia else MAX_TEXT_RESPONSE_BYTES,
                    label="text response",
                )
                return payload.decode("utf-8", errors="replace")
        except UnsafeRemoteDataError:
            raise
        except (HTTPError, URLError, TimeoutError) as exc:
            last_error = exc
            if wikimedia and isinstance(exc, HTTPError) and exc.code in (403, 429):
                break
            if attempt < 1:
                sleep(1)
    raise transport_error(url, last_error) from last_error


def fetch_bytes(url: str, *, maximum_bytes: int = MAX_BINARY_RESPONSE_BYTES) -> bytes:
    validate_remote_url(url)
    last_error: Exception | None = None
    user_agents = [
        (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/135.0 Safari/537.36"
        ),
        "Mozilla/5.0",
    ]
    for attempt in range(2):
        request = Request(
            url,
            headers={
                "User-Agent": user_agents[attempt % len(user_agents)],
                "Connection": "close",
            },
        )
        try:
            with REMOTE_OPENER.open(request, timeout=15) as response:
                validate_destination(url, response.geturl())
                return read_bounded_response(
                    response,
                    maximum_bytes=maximum_bytes,
                    label="binary response",
                )
        except UnsafeRemoteDataError:
            raise
        except (HTTPError, URLError, TimeoutError) as exc:
            last_error = exc
            if attempt < 1:
                sleep(1)
    raise transport_error(url, last_error) from last_error


def sanitize_feed_link(value: str) -> str | None:
    """Retain only bounded HTTPS navigation links from untrusted feeds."""

    if len(value) > MAX_FEED_LINK_CHARS:
        return None
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme.casefold() != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or port not in (None, 443)
    ):
        return None
    return value


def extract_cbrt_irfcl_zip_url(html_text: str, base_url: str) -> str:
    anchors = AnchorCollector()
    anchors.feed(html_text)
    links = set()
    for href, label in anchors.anchors:
        if ".zip" not in href.casefold() or normalize_match_key(label) != CBRT_IRFCL_WEEKLY_ZIP_TEXT:
            continue
        url = urljoin(base_url, href)
        validate_remote_url(url)
        parsed = urlsplit(url)
        if parsed.hostname not in {"www.tcmb.gov.tr", "tcmb.gov.tr"}:
            raise UnsafeRemoteDataError("unexpected CBRT archive origin")
        if re.search(r"/URDL_\d{8}_ING\.zip$", parsed.path, re.I):
            links.add(url)
    visible = VisibleTextParser()
    visible.feed(html_text)
    headings = re.findall(r"Data\s*\(Weekly\)\s*[-–]\s*(\d{1,2}\s+\w+\s+\d{4})", visible.text(), re.I)
    if len(links) != 1 or len(headings) != 1:
        raise DataQualityError("expected a single dated weekly CBRT release")
    release = datetime.strptime(headings[0], "%d %B %Y")
    url = links.pop()
    if not urlsplit(url).path.casefold().endswith(f"/urdl_{release:%Y%m%d}_ing.zip"):
        raise DataQualityError("CBRT weekly heading and ZIP dates disagree")
    return url


def preflight_zip_bytes(
    payload: bytes,
    *,
    label: str,
    maximum_bytes: int,
    maximum_entries: int,
) -> None:
    """Bound a ZIP central directory before ``ZipFile`` allocates its entries."""

    if len(payload) > maximum_bytes:
        raise UnsafeRemoteDataError(f"{label} exceeds its compressed size limit")
    # EOCD is at least 22 bytes and can be followed only by its declared
    # comment (maximum 65,535 bytes). ZIP64 and split archives are unnecessary
    # for this feed and expand the parser attack surface, so they are rejected.
    search_start = max(0, len(payload) - (22 + 65_535))
    eocd_offset = payload.rfind(b"PK\x05\x06", search_start)
    if eocd_offset < 0 or eocd_offset + 22 > len(payload):
        raise UnsafeRemoteDataError(f"{label} has no valid ZIP end record")
    (
        _signature,
        disk_number,
        central_disk,
        entries_on_disk,
        total_entries,
        central_size,
        central_offset,
        comment_length,
    ) = struct.unpack_from("<4s4H2LH", payload, eocd_offset)
    if eocd_offset + 22 + comment_length != len(payload):
        raise UnsafeRemoteDataError(f"{label} has inconsistent trailing data")
    if disk_number != 0 or central_disk != 0 or entries_on_disk != total_entries:
        raise UnsafeRemoteDataError(f"{label} uses an unsupported split archive")
    if total_entries == 0xFFFF or central_size == 0xFFFFFFFF or central_offset == 0xFFFFFFFF:
        raise UnsafeRemoteDataError(f"{label} uses unsupported ZIP64 metadata")
    if total_entries > maximum_entries:
        raise UnsafeRemoteDataError(f"{label} contains too many entries")
    central_limit = max(
        65_536,
        maximum_entries * MAX_CENTRAL_DIRECTORY_BYTES_PER_ENTRY,
    )
    if central_size > central_limit:
        raise UnsafeRemoteDataError(f"{label} central directory is oversized")
    if central_offset + central_size > eocd_offset:
        raise UnsafeRemoteDataError(f"{label} has an invalid central directory")


def validate_zip_archive(
    archive: zipfile.ZipFile,
    *,
    label: str,
    maximum_entries: int,
    maximum_member_bytes: int,
    maximum_total_bytes: int,
) -> None:
    """Reject encrypted, oversized, unusual or path-confusing ZIP members."""

    members = archive.infolist()
    if len(members) > maximum_entries:
        raise UnsafeRemoteDataError(f"{label} contains too many entries")
    total_size = 0
    for info in members:
        path = PurePosixPath(info.filename)
        if (
            not info.filename
            or "\\" in info.filename
            or path.is_absolute()
            or ".." in path.parts
        ):
            raise UnsafeRemoteDataError(f"{label} contains an unsafe member path")
        if info.flag_bits & 0x1:
            raise UnsafeRemoteDataError(f"{label} contains an encrypted member")
        if info.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}:
            raise UnsafeRemoteDataError(f"{label} uses an unsupported compression method")
        if info.is_dir():
            continue
        if info.file_size > maximum_member_bytes:
            raise UnsafeRemoteDataError(f"{label} contains an oversized member")
        total_size += info.file_size
        if total_size > maximum_total_bytes:
            raise UnsafeRemoteDataError(f"{label} expands beyond its total size limit")
        if info.file_size:
            if info.compress_size <= 0:
                raise UnsafeRemoteDataError(f"{label} member has an invalid compressed size")
            ratio = info.file_size / info.compress_size
            if ratio > MAX_ARCHIVE_COMPRESSION_RATIO:
                raise UnsafeRemoteDataError(f"{label} member exceeds the compression-ratio limit")


def read_zip_member(archive: zipfile.ZipFile, name: str) -> bytes:
    try:
        info = archive.getinfo(name)
    except KeyError as exc:
        raise UnsafeRemoteDataError(f"workbook is missing required member {name!r}") from exc
    if info.file_size > MAX_ARCHIVE_MEMBER_BYTES:
        raise UnsafeRemoteDataError(f"workbook member {name!r} is oversized")
    return archive.read(info)


def parse_xml_document(payload: str | bytes, *, label: str) -> ElementTree.Element:
    """Parse bounded XML after rejecting DTD/entity declarations."""

    raw = payload.encode("utf-8") if isinstance(payload, str) else payload
    if re.search(br"<!\s*(?:DOCTYPE|ENTITY)\b", raw, flags=re.IGNORECASE):
        raise UnsafeRemoteDataError(f"{label} contains a forbidden DTD or entity declaration")
    try:
        return ElementTree.fromstring(raw)
    except ElementTree.ParseError as exc:
        raise UnsafeRemoteDataError(f"{label} is not well-formed XML") from exc


def parse_cbrt_weekly(zip_bytes: bytes, release: datetime) -> dict[datetime, tuple[float, float]]:
    preflight_zip_bytes(
        zip_bytes,
        label="CBRT reserve archive",
        maximum_bytes=MAX_BINARY_RESPONSE_BYTES,
        maximum_entries=MAX_OUTER_ARCHIVE_ENTRIES,
    )
    with zipfile.ZipFile(BytesIO(zip_bytes)) as outer_zip:
        validate_zip_archive(
            outer_zip,
            label="CBRT reserve archive",
            maximum_entries=MAX_OUTER_ARCHIVE_ENTRIES,
            maximum_member_bytes=MAX_WORKBOOK_BYTES,
            maximum_total_bytes=MAX_WORKBOOK_BYTES,
        )
        books = [i for i in outer_zip.infolist() if i.filename.casefold().endswith(".xlsx")]
        if len(books) != 1 or books[0].filename.casefold() != f"urdl_{release:%Y%m%d}_ing.xlsx":
            raise DataQualityError("expected one CBRT workbook matching the weekly release")
        workbook_bytes = outer_zip.read(books[0])

    preflight_zip_bytes(
        workbook_bytes,
        label="CBRT reserve workbook",
        maximum_bytes=MAX_WORKBOOK_BYTES,
        maximum_entries=MAX_WORKBOOK_ARCHIVE_ENTRIES,
    )
    with zipfile.ZipFile(BytesIO(workbook_bytes)) as workbook_zip:
        validate_zip_archive(
            workbook_zip,
            label="CBRT reserve workbook",
            maximum_entries=MAX_WORKBOOK_ARCHIVE_ENTRIES,
            maximum_member_bytes=MAX_ARCHIVE_MEMBER_BYTES,
            maximum_total_bytes=MAX_ARCHIVE_TOTAL_BYTES,
        )
        if len(set(workbook_zip.namelist())) != len(workbook_zip.namelist()):
            raise UnsafeRemoteDataError("ambiguous CBRT workbook members")
        shared_strings = read_shared_strings(workbook_zip)
        rows, date_cells = read_sheet_rows(workbook_zip, shared_strings)
    return reserve_fragment(rows, date_cells, release)


def date_styles(archive: zipfile.ZipFile) -> set[int]:
    styles = parse_xml_document(read_zip_member(archive, "xl/styles.xml"), label="workbook styles")
    formats = {"14", "15"}  # Built-in dates with day, month and year.
    for fmt in styles.findall("{*}numFmts/{*}numFmt"):
        code = fmt.get("formatCode", "").casefold().split(";")[0]
        if all(token in code for token in ("d", "m", "y")):
            formats.add(fmt.get("numFmtId"))
    return {i for i, xf in enumerate(styles.findall("{*}cellXfs/{*}xf")) if xf.get("numFmtId") in formats}


def reserve_fragment(rows, date_cells, release):
    def locate(label):
        matches = [number for number, row in rows.items()
                   if any(normalize_match_key(value) == normalize_match_key(label) for value in row.values())]
        if len(matches) != 1:
            raise DataQualityError("missing or ambiguous CBRT row")
        return matches[0]

    header = locate("(Million US Dollars)")
    assets, fx = [locate(label) for label in CBRT_IRFCL_ROW_LABELS.values()]
    if not header < assets < fx:
        raise DataQualityError("unexpected CBRT reserve layout")
    # A balance can be a perfectly plausible Excel serial. Only the units row
    # may carry dates. Ignore month-only comparators interleaved with weeks.
    eligible = {
        column: value for column, value in rows[header].items()
        if (header, column) in date_cells or re.fullmatch(r"\d{1,4}[-./]\d{1,2}[-./]\d{1,4}", value)
    }
    fragment = {}
    for col, when in weekly_columns(eligible):
        if when in fragment or when > release or (release - when) % timedelta(weeks=1):
            raise DataQualityError("ambiguous or off-week CBRT observation")
        try:
            values = (float(rows[assets][col]), float(rows[fx][col]))
        except (KeyError, ValueError) as exc:
            raise DataQualityError("missing or non-numeric CBRT reserve pair") from exc
        fragment[when] = values
    if not fragment or max(fragment) != release:
        raise DataQualityError("CBRT sheet disagrees with release date")
    return fragment


def read_shared_strings(workbook_zip: zipfile.ZipFile) -> list[str]:
    shared_strings_xml = read_zip_member(workbook_zip, "xl/sharedStrings.xml")
    root = parse_xml_document(shared_strings_xml, label="workbook shared strings")
    namespace = {"a": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    values: list[str] = []
    for item in root.findall("a:si", namespace):
        if len(values) >= MAX_SHARED_STRINGS:
            raise UnsafeRemoteDataError("workbook contains too many shared strings")
        values.append("".join(node.text or "" for node in item.iterfind(".//a:t", namespace)))
    return values


def read_sheet_rows(workbook_zip: zipfile.ZipFile, shared_strings: list[str]) -> tuple[dict, set]:
    formats = date_styles(workbook_zip)
    date_cells = set()
    sheet_xml = read_zip_member(workbook_zip, "xl/worksheets/sheet1.xml")
    root = parse_xml_document(sheet_xml, label="workbook worksheet")
    namespace = {"a": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    rows: dict[int, dict[str, str]] = {}
    cell_count = 0
    for row in root.findall(".//a:sheetData/a:row", namespace):
        if len(rows) >= MAX_SHEET_ROWS:
            raise UnsafeRemoteDataError("workbook contains too many worksheet rows")
        row_number = int(row.attrib["r"])
        if row_number in rows:
            raise DataQualityError("duplicate spreadsheet row")
        values: dict[str, str] = {}
        for cell in row.findall("a:c", namespace):
            cell_count += 1
            if cell_count > MAX_SHEET_CELLS:
                raise UnsafeRemoteDataError("workbook contains too many worksheet cells")
            reference = cell.attrib.get("r", "")
            column = "".join(character for character in reference if character.isalpha())
            raw_value = cell.findtext("a:v", default="", namespaces=namespace)
            if not column or raw_value == "":
                continue
            if cell.attrib.get("t") == "s":
                shared_index = int(raw_value)
                if not 0 <= shared_index < len(shared_strings):
                    raise UnsafeRemoteDataError("workbook references an invalid shared string")
                value = shared_strings[shared_index]
            else:
                value = raw_value
            if column in values:
                raise DataQualityError("duplicate spreadsheet cell")
            if cell.get("t", "n") == "n" and int(cell.get("s", "0")) in formats:
                date_cells.add((row_number, column))
            values[column] = value
        rows[row_number] = values
    return rows, date_cells


def weekly_columns(header_row: dict[str, str]) -> list[tuple[str, datetime]]:
    columns: list[tuple[str, datetime]] = []
    for column, value in header_row.items():
        date_value = parse_irfcl_header_date(value)
        if date_value is not None:
            columns.append((column, date_value))
    columns.sort(key=lambda item: item[1])
    return columns


def parse_irfcl_header_date(value: str | None) -> datetime | None:
    candidate = parse_date(value) if value and not value.isdigit() else None
    if candidate is None:
        numeric = parse_float(value)
        if numeric is None or not numeric.is_integer() or not 1 <= numeric < 100_000:
            return None
        candidate = datetime(1899, 12, 30) + timedelta(days=numeric)
    earliest = datetime(1990, 1, 1)
    latest = datetime.now(UTC).replace(tzinfo=None) + timedelta(days=31)
    return candidate if earliest <= candidate <= latest else None


def latest_point(points: list[SeriesPoint]) -> SeriesPoint | None:
    return points[-1] if points else None


def latest_value(points: list[SeriesPoint]) -> float | None:
    point = latest_point(points)
    return point.value if point is not None else None


def percent_change(points: list[SeriesPoint], steps_back: int) -> float | None:
    if len(points) <= steps_back:
        return None
    current = points[-1].value
    previous = points[-1 - steps_back].value
    if previous == 0:
        return None
    return ((current - previous) / previous) * 100.0


def score_scale(value: float | None, low: float, high: float) -> float | None:
    if value is None:
        return None
    if high == low:
        return 50.0
    scaled = ((value - low) / (high - low)) * 100.0
    return max(0.0, min(100.0, scaled))


def mean_available(values: list[float | None]) -> float | None:
    available = [value for value in values if value is not None]
    return mean(available) if available else None


def negative_or_zero(value: float | None) -> float | None:
    if value is None:
        return None
    return max(0.0, -value)


def parse_date(value: str | None) -> datetime | None:
    if not value:
        return None
    normalized = value.strip()
    for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d-%m-%Y", "%m/%d/%Y"):
        try:
            return datetime.strptime(normalized, fmt)
        except ValueError:
            continue
    if len(normalized) == 4 and normalized.isdigit():
        return datetime(int(normalized), 1, 1)
    return None


def parse_float(value: object) -> float | None:
    if value in (None, "", ".", "NA", "N/A", "-"):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        normalized = value.strip().replace(",", ".")
        try:
            return float(normalized)
        except ValueError:
            return None
    return None


def clean_xml_text(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = unescape(value).strip()
    return cleaned or None


def parse_feed_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return None
    if parsed.tzinfo is None:
        return parsed
    return parsed.astimezone(UTC).replace(tzinfo=None)


def normalize_match_key(value: str) -> str:
    tokens: list[str] = []
    current: list[str] = []
    for character in value.casefold():
        if character.isalnum():
            current.append(character)
            continue
        if current:
            tokens.append("".join(current))
            current = []
    if current:
        tokens.append("".join(current))
    return " ".join(tokens)


def safe_subtract(left: float | None, right: float | None) -> float | None:
    if left is None or right is None:
        return None
    return left - right


def round_or_none(value: float | None, digits: int) -> float | None:
    return round(value, digits) if value is not None else None


def format_date(value: datetime | None) -> str | None:
    return value.strftime("%Y-%m-%d") if value is not None else None


def format_change(value: float | None) -> str:
    if value is None:
        return "n/a"
    return f"{value:+.2f}%"


def format_number(value: float | None) -> str:
    if value is None:
        return "n/a"
    return f"{value:.2f}"


def format_count(value: int | None) -> str:
    return "unavailable" if value is None else str(value)


def count_at_least(value: int | None, threshold: int) -> bool:
    return value is not None and value >= threshold


def build_news_message(news: dict) -> str:
    headline_count = news.get("headline_count_14d")
    if headline_count is None:
        return "Google News coverage is unavailable for this snapshot."
    noun = "headline" if headline_count == 1 else "headlines"
    return f"Google News captured {format_count(headline_count)} {noun} over the last 14 days."


def build_macro_message(macro: dict) -> str:
    broad_dollar = macro["global"]["broad_dollar_change_20d"]
    reserve_change = macro["turkey"]["official_reserve_assets_change_4w"]
    if broad_dollar is None:
        return (
            "Global-rates feeds were incomplete in this snapshot. They were marked unavailable and did not alter "
            "the price-history model."
        )
    if reserve_change is None:
        return (
            f"Broad dollar change is {format_change(broad_dollar)}; a valid multi-week CBRT reserve trend was "
            "unavailable in this snapshot."
        )
    return (
        f"Broad dollar change is {format_change(broad_dollar)}, while official reserves are "
        f"{format_change(reserve_change)} over the latest reserve window."
    )


def domestic_lens_title(macro: dict) -> str:
    policy = macro["turkey"]["policy_rate"]
    reserve_change = macro["turkey"]["official_reserve_assets_change_4w"]
    if policy is None and reserve_change is None:
        return "Domestic lens is incomplete"
    if policy is None:
        return "Policy-rate observation is unavailable"
    if reserve_change is None:
        return "Reserve trend is unavailable"
    return "Domestic policy and reserve context"


def domestic_lens_detail(macro: dict) -> str:
    policy = macro["turkey"]["policy_rate"]
    reserve_change = macro["turkey"]["official_reserve_assets_change_4w"]
    if policy is None and reserve_change is None:
        return "Fresh policy-rate and multi-week reserve observations were unavailable; no domestic signal was inferred."
    if policy is None:
        return f"Policy rate is unavailable; official reserves changed {format_change(reserve_change)} over the latest valid window."
    if reserve_change is None:
        return f"Policy rate is {format_number(policy)}%; a valid multi-week reserve trend was unavailable."
    return (
        f"Policy rate is {format_number(policy)}%, and official reserves changed "
        f"{format_change(reserve_change)} over the latest valid window."
    )


def build_global_reason(macro: dict) -> str:
    broad_dollar = macro["global"]["broad_dollar_change_20d"]
    us_2y = macro["global"]["us_2y"]
    if broad_dollar is None and us_2y is None:
        return "Global-rates and broad-dollar context is UNKNOWN because the required feeds were incomplete."
    return (
        f"Broad dollar is {format_change(broad_dollar)} over 20 sessions, "
        f"with US 2Y at {format_number(us_2y)}%."
    )


if __name__ == "__main__":
    main()
