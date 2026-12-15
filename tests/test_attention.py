"""Contracts for complete, paired article views and retired discussion coverage."""

import json
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError

from risklab import attention
from risklab.quality import DataQualityError, checksum, iso_utc
from scripts import build_browser_data as builder
from scripts.validate_browser_bundle import ValidationError, validate_cache_coherence


class ReadershipTests(unittest.TestCase):
    def setUp(self):
        self.today = datetime.now(UTC).date()
        self.end = self.today - timedelta(days=1)
        self.cache = {"sources": {"reddit_rss": {"status": "fresh", "payload": ["old"]}}}
        self.data = {}
        for lang, article in attention.ARTICLES.items():
            self.data[lang] = [
                {
                    "project": f"{lang}.wikipedia", "article": article, "access": "all-access",
                    "granularity": "daily", "agent": "user",
                    "timestamp": (self.end - timedelta(days=offset)).strftime("%Y%m%d00"),
                    "views": 10 if offset >= 14 else (15 if lang == "tr" else 8),
                }
                for offset in reversed(range(45))
            ]

    def fetch(self, url, *, accept):
        self.assertEqual(accept, "application/json")
        lang = "tr" if "/tr.wikipedia.org/" in url else "en"
        self.assertEqual(url, attention.pageviews_url(lang, self.end))
        return json.dumps({"items": self.data[lang]})

    def refresh(self, error=None):
        warnings = []
        with patch.object(builder, "fetch_text", side_effect=error or self.fetch):
            result = builder.build_attention_section(self.cache, warnings, self.today)
        self.entry = self.cache["sources"]["wikimedia_lira"]
        self.latest = {
            "generated_at": iso_utc(), "lira_attention": result,
            "data_health": builder.build_data_health(self.cache, warnings),
        }
        validate_cache_coherence(self.cache, self.latest)
        return result

    def test_complete_window_replaces_retired_source_without_changing_news(self):
        views = self.refresh()
        self.assertEqual(views["tr"], {"views": 210, "previous_views": 140, "change_pct": 50.0})
        self.assertEqual(views["en"], {"views": 112, "previous_views": 140, "change_pct": -20.0})
        self.assertEqual(views["window_start"], (self.end - timedelta(days=13)).isoformat())
        self.assertEqual(views["previous_end"], (self.end - timedelta(days=14)).isoformat())
        self.assertEqual(views["previous_start"], (self.end - timedelta(days=27)).isoformat())
        self.assertEqual(self.entry["item_count"], 28)
        self.assertEqual(list(self.cache["sources"]), ["wikimedia_lira"])
        self.assertEqual(self.latest["data_health"]["fresh_count"], 1)
        headlines = [builder.FeedEntry("Example", None, datetime.now(UTC).replace(tzinfo=None))] * 7
        news = builder.build_news_section(headlines)
        self.assertEqual(news["score"], 5.7)
        self.assertNotIn("chatter_count_14d", news)
        self.assertEqual(len(news["recent_headlines"]), 6)

    def test_different_publication_times_share_earlier_window_end(self):
        self.data["en"].pop()
        views = self.refresh()
        self.assertEqual(views["window_end"], (self.end - timedelta(days=1)).isoformat())
        self.assertEqual(views["tr"]["views"], 205)
        self.assertEqual(views["en"]["views"], 114)

    def test_zero_baseline_has_no_percentage_change(self):
        for row in self.data["tr"][:-14]:
            row["views"] = 0
        self.assertIsNone(self.refresh()["tr"]["change_pct"])

    def test_bad_dimensions_dates_and_counts_are_rejected(self):
        for key, value in [
            ("article", "Lira"), ("access", "mobile-web"), ("agent", "spider"),
            ("project", "en.wikipedia"), ("granularity", "monthly"), ("timestamp", "2026023000"),
            ("timestamp", self.today.strftime("%Y%m%d00")), ("timestamp", "2020010112"),
            ("timestamp", self.data["tr"][-2]["timestamp"]),
            ("views", -1), ("views", 1.5), ("views", True), ("views", "10"), ("views", 2**53),
        ]:
            with self.subTest(key=key, value=value), self.assertRaises(DataQualityError):
                items = self.data["tr"][:-1] + [{**self.data["tr"][-1], key: value}]
                attention.parse_views(json.dumps({"items": items}), "tr", self.end)
        for raw in ("<html>", "[]", "{}", '{"items": []}'):
            with self.assertRaises(DataQualityError):
                attention.parse_views(raw, "tr", self.end)

    def test_missing_previous_week_loses_pair_and_never_reuses_reddit(self):
        self.data["en"].pop(-19)
        self.assertIsNone(self.refresh())
        self.assertEqual(self.entry["status"], "unavailable")
        self.assertEqual(self.latest["data_health"]["unavailable_sources"], ["wikimedia_lira"])
        self.assertNotIn("reddit_rss", self.cache["sources"])

    def test_valid_cache_then_bad_checksum(self):
        current = self.refresh()
        self.assertEqual(self.refresh(RuntimeError("offline")), current)
        self.assertEqual(self.entry["status"], "cached_fallback")
        self.entry["payload"][0]["tr"] += 1
        self.assertIsNone(self.refresh(RuntimeError("offline")))
        self.assertEqual(self.entry["status"], "unavailable")

    def test_checksum_alone_cannot_authorize_old_or_invalid_history(self):
        for problem in ("old", "gap", "partial", "bad count"):
            with self.subTest(problem=problem):
                self.refresh()
                days = self.entry["payload"]
                if problem == "gap":
                    days[-2] = days[-1]
                elif problem == "bad count":
                    days[-1]["en"] = False
                else:
                    shift = timedelta(days=-4 if problem == "old" else 1)
                    for row in days:
                        row["observed_at"] = (datetime.fromisoformat(row["observed_at"]) + shift).isoformat()
                self.entry["checksum_sha256"] = checksum(days)
                self.assertIsNone(self.refresh(RuntimeError("offline")))

    def test_bundle_rejects_modified_summary_or_orphaned_health(self):
        self.refresh()
        self.latest["lira_attention"]["en"]["views"] += 1
        with self.assertRaises(ValidationError):
            validate_cache_coherence(self.cache, self.latest)
        self.refresh()
        self.cache["sources"]["reddit_rss"] = {"status": "fresh"}
        with self.assertRaises(ValidationError):
            validate_cache_coherence(self.cache, self.latest)

    def test_only_exact_urls_allowed_and_no_redirect_to_another_edition(self):
        url = attention.pageviews_url("tr", self.end)
        self.assertIn("/user/T%C3%BCrk_liras%C4%B1/daily/", url)
        builder.validate_remote_url(url)
        for other in (
            url + "?extra=1", url.replace("/user/", "/spider/"), url.replace("https:", "http:"),
            url.replace("wikimedia.org", "api.wikimedia.org"), "https://www.reddit.com/search.rss",
            attention.pageviews_url("tr", self.today),
        ):
            with self.assertRaises(builder.UnsafeRemoteDataError):
                builder.validate_remote_url(other)
        with self.assertRaises(builder.UnsafeRemoteDataError):
            builder.validate_destination(url, attention.pageviews_url("en", self.end))

    def test_identified_bounded_request_and_no_retry_on_rate_limit(self):
        url = attention.pageviews_url("tr", self.end)
        response = MagicMock()
        response.headers = {}
        response.geturl.return_value = url
        response.read.return_value = b"x" * 65537
        with patch.object(builder.REMOTE_OPENER, "open") as send:
            send.return_value.__enter__.return_value = response
            with self.assertRaises(builder.UnsafeRemoteDataError):
                builder.fetch_text(url)
            request = send.call_args.args[0]
            self.assertEqual(request.get_header("User-agent"), attention.USER_AGENT)
            response.read.assert_called_once_with(65537)
        for status in (403, 429):
            with patch.object(builder.REMOTE_OPENER, "open", side_effect=HTTPError(url, status, "", {}, None)) as send:
                with self.assertRaisesRegex(RuntimeError, str(status)):
                    builder.fetch_text(url)
                send.assert_called_once()
