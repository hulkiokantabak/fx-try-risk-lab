"""Network-free regressions for the US release adapters and CBRT weekly window."""

from __future__ import annotations

import calendar
import io
import json
import unittest
import zipfile
from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from xml.parsers import expat

from risklab import macro
from risklab.quality import DataQualityError, checksum
from scripts import build_browser_data as lab


DAY = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=None)
RELEASE = datetime(2026, 12, 4)


def archive(files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as out:
        for name, data in files.items():
            out.writestr(name, data)
    return buf.getvalue()


def daily(last=DAY, value=4.0, count=110):
    return [lab.SeriesPoint(last - timedelta(days=n), value) for n in reversed(range(count))]


def board_xml(release):
    root = "http://www.federalreserve.gov/structure/compact/"
    chunks = [f'<root xmlns:k="{root}{release}_{release}" xmlns:f="{root}common">']
    for code, (rel, native, dims) in macro.BOARD_SERIES.items():
        if rel != release:
            continue
        attrs = " ".join(f'{k}="{v}"' for k, v in dims.items())
        unit = "Number" if release == "H10" else "Percent:_Per_Year"
        chunks.append(f'<k:Series SERIES_NAME="{native}" {attrs} UNIT="{unit}" UNIT_MULT="1">')
        chunks.append('<f:Obs OBS_STATUS="ND" OBS_VALUE="-9999" TIME_PERIOD="1990-01-01"/>')
        if code == "FEDFUNDS":
            dates = []
            for n in range(50, 0, -1):
                year, m = divmod(DAY.year * 12 + DAY.month - 1 - n, 12)
                dates.append(datetime(year, m + 1, calendar.monthrange(year, m + 1)[1]))
        else:
            dates = [p.observed_at for p in daily()]
        for d in dates:
            chunks.append(f'<f:Obs TIME_PERIOD="{d:%Y-%m-%d}" OBS_STATUS="A" OBS_VALUE="4.25"/>')
        chunks.append("</k:Series>")
    return "".join(chunks) + "</root>"


def board_bytes(release):
    return archive({release + "_data.xml": board_xml(release)})


class GlobalMacroTests(unittest.TestCase):
    def test_exact_release_mapping_uses_only_two_downloads(self):
        raw = {url: board_bytes(key) for key, url in macro.BOARD_URLS.items()}
        with patch.object(lab, "fetch_bytes", side_effect=lambda url, **kw: raw[url]) as download, \
                patch.object(lab, "fetch_fred_series") as fred:
            feeds = lab.USMacroFeeds()
            # The real 50-day age gate can intentionally make the prior month unavailable.
            with patch.object(lab, "ensure_fresh"):
                items = {code: feeds.fetch(code) for code in lab.FRED_SERIES}
            fred.assert_not_called()
            self.assertEqual(download.call_count, 2)
        self.assertEqual(items["FEDFUNDS"].native_id, "RIFSPFF_N.M")
        self.assertTrue(all(p.observed_at.day == 1 for p in items["FEDFUNDS"].value))
        self.assertEqual(items["DGS10"].native_id, "RIFLGFCY10_N.B")
        self.assertEqual(items["DGS2"].native_id, "RIFLGFCY02_N.B")
        self.assertEqual(items["DTWEXBGS"].native_id, "JRXWTFB_N.B")
        self.assertEqual(len(items["DTWEXBGS"].value), 110)

    def test_rejects_incomplete_month_wrong_index_and_unknown_status(self):
        monthly = lab.read_board_archive(board_bytes("H15"), "H15")["FEDFUNDS"]
        with self.assertRaises(DataQualityError):
            lab.validate_us_series("FEDFUNDS", monthly + [lab.SeriesPoint(DAY.replace(day=1), 4.0)])
        for old, new in (("BRD", "REAL"), ('FREQ="9"', 'FREQ="129"'), ('STATUS="A"', 'STATUS="X"')):
            xml = board_xml("H10").replace(old, new)
            with self.assertRaises(DataQualityError):
                lab.read_board_archive(archive({"H10_data.xml": xml}), "H10")

    def test_stream_is_bounded_and_checks_full_document(self):
        xml = board_xml("H15")
        with self.assertRaises(expat.ExpatError):
            lab.read_board_archive(archive({"H15_data.xml": xml + "<truncated"}), "H15")
        with self.assertRaises(lab.UnsafeRemoteDataError):
            lab.read_board_archive(archive({"H15_data.xml": "<!DOCTYPE root>" + xml}), "H15")
        with patch.dict(macro.BOARD_XML_LIMITS, {"H15": 500}):
            with self.assertRaises(lab.UnsafeRemoteDataError):
                macro.read_board_xml(io.BytesIO(xml.encode()), "H15")
        with patch.object(lab, "MAX_TEXT_RESPONSE_BYTES", 40):
            with self.assertRaises(lab.UnsafeRemoteDataError):
                lab.read_board_archive(board_bytes("H10"), "H10")

    def test_provider_urls_and_redirects_are_bound_to_the_series(self):
        url = macro.BOARD_URLS["H10"]
        lab.validate_remote_url(url)
        lab.validate_remote_url(macro.treasury_url(DAY.year))
        for bad in (url + "?x=1", url.replace("h10/", "other/"), macro.treasury_url(DAY.year - 2),
                    "https://fred.stlouisfed.org/graph/fredgraph.csv?id=OTHER"):
            with self.assertRaises(lab.UnsafeRemoteDataError):
                lab.validate_remote_url(bad)
        with self.assertRaises(lab.UnsafeRemoteDataError):
            lab.validate_destination(url, macro.BOARD_URLS["H15"])
        with patch.object(lab, "fetch_bytes", side_effect=lab.UnsafeRemoteDataError("oversize")), \
                patch.object(lab, "fetch_fred_series") as fred, self.assertRaises(lab.UnsafeRemoteDataError):
            lab.USMacroFeeds().fetch("DTWEXBGS")
        fred.assert_not_called()

    def test_treasury_year_boundary_and_shared_requests(self):
        january = DAY.replace(month=1, day=5)
        points = daily(january)

        def january_csv(url, **kwargs):
            year = int(url.split("=")[-1])
            return "Date,10 Yr,2 Yr\n" + "\n".join(
                f"{p.observed_at:%m/%d/%Y},4.8,4.1" for p in reversed(points) if p.observed_at.year == year
            )

        with patch.object(lab, "fetch_text", side_effect=january_csv) as text, \
                patch.object(lab, "fetch_bytes", side_effect=TimeoutError("private url")) as binary, \
                patch.object(lab, "datetime", wraps=datetime) as clock, patch.object(lab, "ensure_fresh"):
            clock.now.return_value = january.replace(tzinfo=UTC)
            feeds = lab.USMacroFeeds()
            short, long = feeds.fetch("DGS2"), feeds.fetch("DGS10")
        self.assertEqual((text.call_count, binary.call_count), (2, 1))
        self.assertEqual((short.value[-1].value, long.value[-1].value), (4.1, 4.8))
        self.assertEqual(short.provider, "US Treasury")
        self.assertNotIn("private url", str(short.attempts))

    def test_missing_headers_and_invalid_csv_fail(self):
        for data in ("Date,2 Yr\n", "Date,2 Yr,10 Yr\n12/04/2026,4.2,wrong"):
            with self.assertRaises(ValueError):
                macro.parse_treasury(data, 2026)
        for data in ("DATE,DGS10\n", "DATE,DGS2\n2026-12-04,wrong"):
            with patch.object(lab, "fetch_text", return_value=data), self.assertRaises(ValueError):
                lab.fetch_fred_series("DGS2")

    def test_invalid_live_candidates_fall_through_before_cache(self):
        for invalid in ([], daily(count=99), daily(DAY - timedelta(days=15)), daily(value=float("nan"))):
            with patch.object(lab.USMacroFeeds, "_board", return_value=invalid), \
                    patch.object(lab, "fetch_fred_series", return_value=daily(value=124)):
                self.assertEqual(lab.USMacroFeeds().fetch("DTWEXBGS").provider, "FRED")

    def test_provider_switch_reports_revisions_without_counting_an_extra_series(self):
        cache, warnings = {}, []
        for provider, value in (("FRED", 124), ("Federal Reserve H.10", 125)):
            item = lab.SourcedData(daily(value=value), provider, "JRXWTFB_N.B")
            lab.try_fetch("Broad dollar", lambda: item, [], warnings, cache, "fred_dtwexbgs",
                          lab.serialize_series, lab.deserialize_series)
        health = lab.build_data_health(cache, warnings)
        self.assertEqual(health["total_source_count"], 1)
        self.assertEqual(health["sources"][0]["provider_comparison"]["differences"], 110)
        self.assertTrue(any("shared dates" in w for w in warnings))

    def test_outage_is_bounded_and_original_provider_survives_fallback(self):
        cache, warnings = {}, []
        def attempt(callback):
            return lab.try_fetch("Broad dollar", callback, [], warnings, cache, "fred_dtwexbgs",
                                 lab.serialize_series, lab.deserialize_series)
        good = lab.SourcedData(daily(value=125), "Federal Reserve H.10", "JRXWTFB_N.B")
        attempt(lambda: good)
        with patch.object(lab, "fetch_bytes", side_effect=TimeoutError("hidden")), \
                patch.object(lab, "fetch_fred_series", side_effect=TimeoutError("secret")) as fred:
            feeds = lab.USMacroFeeds()
            self.assertEqual(attempt(lambda: feeds.fetch("DTWEXBGS")), good.value)
            with self.assertRaises(DataQualityError):
                feeds.fetch("FEDFUNDS")
            fred.assert_called_once()
        source = lab.build_data_health(cache, warnings)["sources"][0]
        self.assertEqual((source["status"], source["provider"]), ("cached_fallback", good.provider))
        self.assertNotIn("secret", str(warnings))
        self.assertNotIn("hidden", str(warnings))
        cache["sources"]["fred_dtwexbgs"]["payload"][0]["value"] = 0.0
        self.assertEqual(attempt(lambda: []), [])
        self.assertEqual(cache["sources"]["fred_dtwexbgs"]["status"], "unavailable")


def weekly_workbook(style=1):
    ns = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    labels = ["(Million US Dollars)", "November 2026", *lab.CBRT_IRFCL_ROW_LABELS.values(), "Deposits"]
    strings = f"<sst {ns}>" + "".join(f"<si><t>{text}</t></si>" for text in labels) + "</sst>"
    styles = f"""<styleSheet {ns}><numFmts><numFmt numFmtId="167" formatCode="dd/mm/yyyy;@"/></numFmts>
        <cellXfs><xf numFmtId="0"/><xf numFmtId="167"/></cellXfs></styleSheet>"""
    # The unstyled deposit row has more plausible date serials than the header.
    rows = [(0, 46353, 1, 46360), (2, 136657, 135508, 140249), (3, 42727, 42032, 46896),
            (4, 40945, 40869, 45713)]
    sheet = f"<worksheet {ns}><sheetData>"
    for idx, cells in enumerate(rows, 12):
        sheet += f'<row r="{idx}">'
        for col, value in zip("BCDE", cells):
            kind = "s" if col == "B" or (idx == 12 and col == "D") else "n"
            num = style if idx == 12 and col in ("C", "E") else 0
            sheet += f'<c r="{col}{idx}" t="{kind}" s="{num}"><v>{value}</v></c>'
        sheet += "</row>"
    book = archive({"xl/sharedStrings.xml": strings, "xl/styles.xml": styles,
                    "xl/worksheets/sheet1.xml": sheet + "</sheetData></worksheet>"})
    return archive({"URDL_20261204_ING.xlsx": book})


class ReserveTests(unittest.TestCase):
    page = ('<h2>Data (Weekly) - 4 December 2026</h2><a href="/monthly.zip">Monthly</a>'
            '<a href="/URDL_20261204_ING.zip?MOD=AJPERES">ZIP \n\t\t \n\t\tLink</a>')

    def test_weekly_link_units_row_and_five_real_weeks(self):
        cache = {}
        with patch.object(lab, "fetch_text", return_value=self.page), \
                patch.object(lab, "fetch_bytes", return_value=weekly_workbook()) as download:
            result = lab.fetch_cbrt_reserves(cache)
        download.assert_called_once_with("https://www.tcmb.gov.tr/URDL_20261204_ING.zip?MOD=AJPERES")
        self.assertEqual(result.native_id, "URDL_20261204_ING")
        self.assertEqual([p.value for p in result.value["official_reserve_assets"]],
                         [161063, 158950, 141972, 136657, 140249])
        self.assertEqual([p.value for p in result.value["fx_reserves"]], [49349, 51623, 42775, 42727, 46896])
        macro_view = lab.build_macro_section({key: [] for key in lab.FRED_SERIES}, [], result.value)
        self.assertEqual(macro_view["turkey"]["official_reserve_assets_change_4w"], -12.923)
        self.assertEqual(macro_view["turkey"]["fx_reserves_change_4w"], -4.971)
        self.assertIsNone(macro_view["scores"]["global_pressure"])

    def test_header_and_workbook_must_agree(self):
        for html in (self.page.replace("4 December", "3 December"), self.page + self.page,
                     self.page.replace("ING.zip", "TR.zip")):
            with self.assertRaises(DataQualityError):
                lab.extract_cbrt_irfcl_zip_url(html, lab.CBRT_RESERVES_URL)
        with self.assertRaises(DataQualityError):
            lab.parse_cbrt_weekly(weekly_workbook(), RELEASE - timedelta(weeks=1))
        with self.assertRaises(DataQualityError):
            lab.parse_cbrt_weekly(weekly_workbook(style=0), RELEASE)

    def test_stage_partial_releases_without_promoting_or_overwriting(self):
        cache = {"cbrt_weekly": dict(weeks={}, units="USD millions", checksum_sha256=checksum({}),
                                     fields=list(macro.RESERVE_FIELDS))}
        dates = [RELEASE - timedelta(weeks=i) for i in reversed(range(5))]
        for i in range(1, 4):
            with self.assertRaisesRegex(DataQualityError, "incomplete"):
                macro.merge_reserves(cache, {d: (100, 40) for d in dates[i-1:i+1]}, dates[i], "test")
            self.assertEqual(len(cache["cbrt_weekly"]["weeks"]), i+1)
            self.assertNotIn("sources", cache)
        valid = macro.merge_reserves(cache, {d: (100, 40) for d in dates[-2:]}, RELEASE, "test")
        self.assertEqual(len(valid["fx_reserves"]), 5)
        before = json.dumps(cache)
        for pair in ((101, 40), (-1, 40), (float("nan"), 40)):
            with self.assertRaises(DataQualityError):
                macro.merge_reserves(cache, {RELEASE: pair}, RELEASE, "test")
            self.assertEqual(json.dumps(cache), before)
        cache["cbrt_weekly"]["weeks"]["2026-12-04"]["values"][1] = 0
        with self.assertRaises(lab.UnsafeRemoteDataError):
            macro.merge_reserves(cache, {RELEASE: (100, 40)}, RELEASE, "test")

    def test_gaps_mismatches_short_windows_and_stale_cache(self):
        def weekly(offset=0):
            return [lab.SeriesPoint(DAY - timedelta(weeks=i + offset), 40) for i in reversed(range(5))]

        fields = macro.RESERVE_FIELDS
        for case in ([weekly(), weekly(1)], [weekly(), weekly()[:-1]], [daily(count=5), daily(count=5)]):
            with self.assertRaises(DataQualityError):
                lab.validate_reserves(dict(zip(fields, case)))
        short = {key: weekly()[-2:] for key in fields}
        self.assertIsNone(lab.build_macro_section({key: [] for key in lab.FRED_SERIES}, [], short)
                          ["turkey"]["fx_reserves_change_4w"])
        payload = lab.serialize_series_map({key: weekly(7) for key in fields})
        cache = {"sources": {"cbrt_reserves": {"payload": payload, "checksum_sha256": checksum(payload)}}}
        value = lab.try_fetch("CBRT", lambda: short, {}, [], cache, "cbrt_reserves",
                              lab.serialize_series_map, lab.deserialize_series_map)
        self.assertEqual(value, {})
        self.assertEqual(cache["sources"]["cbrt_reserves"]["status"], "unavailable")


if __name__ == "__main__":
    unittest.main()
