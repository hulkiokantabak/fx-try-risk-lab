"""Source-specific contracts for the contextual macro inputs. No forecast inputs."""

from __future__ import annotations

import calendar
import csv
import math
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from io import StringIO
from xml.parsers import expat

from risklab.quality import DataQualityError, checksum, iso_utc, validate_series, validate_series_map


class UnsafeRemoteDataError(ValueError):
    """Raised when a remote response violates an explicit trust boundary."""


@dataclass(frozen=True)
class SeriesPoint:
    observed_at: datetime
    value: float


@dataclass(frozen=True)
class SourcedData:
    value: list | dict
    provider: str
    native_id: str
    attempts: tuple[str, ...] = ()


BOARD_URLS = {
    "H15": "https://www.federalreserve.gov/releases/h15/data/FRB_h15_xml.zip",
    "H10": "https://www.federalreserve.gov/releases/h10/data/FRB_h10_xml.zip",
}
# The release archives include discontinued, real, monthly and other similar series.
BOARD_SERIES = {
    "FEDFUNDS": ("H15", "RIFSPFF_N.M", {"FREQ": "129", "INSTRUMENT": "FF", "MATURITY": "O"}),
    "DGS2": ("H15", "RIFLGFCY02_N.B", {"FREQ": "9", "INSTRUMENT": "TCMNOM", "MATURITY": "Y2"}),
    "DGS10": ("H15", "RIFLGFCY10_N.B", {"FREQ": "9", "INSTRUMENT": "TCMNOM", "MATURITY": "Y10"}),
    "DTWEXBGS": ("H10", "JRXWTFB_N.B", {"FREQ": "9", "FX": "BRD"}),
}
TREASURY_COLUMNS = {"DGS2": "2 Yr", "DGS10": "10 Yr"}
BOARD_XML_LIMITS = {"H15": 80 * 1024 * 1024, "H10": 32 * 1024 * 1024}
RESERVE_FIELDS = ("official_reserve_assets", "fx_reserves")


def treasury_url(year: int) -> str:
    return (
        "https://home.treasury.gov/resource-center/data-chart-center/interest-rates/"
        f"daily-treasury-rates.csv/{year}/all?type=daily_treasury_yield_curve"
        f"&page=&_format=csv&field_tdr_date_value={year}"
    )


def validate_us_series(code: str, points: list[SeriesPoint]) -> None:
    monthly = code == "FEDFUNDS"
    index = code == "DTWEXBGS"
    validate_series(
        points, minimum_count=50 if monthly else 100, positive=index,
        plausible_range=None if index else (-1.0 if monthly else -5.0, 30.0),
    )
    today = datetime.now(UTC).date()
    if points[-1].observed_at.date() > today:
        raise DataQualityError("future US observation")
    if monthly and (any(p.observed_at.day != 1 for p in points)
                    or points[-1].observed_at.date() >= today.replace(day=1)):
        raise DataQualityError("expected completed months with month-start labels")


def read_board_xml(stream, release: str) -> dict[str, list[SeriesPoint]]:
    """Consume the complete SDMX member in chunks, retaining only named active series."""
    namespace = "http://www.federalreserve.gov/structure/compact/"
    series_tag = namespace + release + "_" + release + "}Series"
    targets = {native: (code, attrs) for code, (rel, native, attrs) in BOARD_SERIES.items() if rel == release}
    result = {}
    active = None
    depth = 0
    series_depth = 0
    count = 0

    def start(tag, attrs):
        nonlocal active, depth, series_depth, count
        depth += 1
        if depth > 32:
            raise UnsafeRemoteDataError("Board XML is nested too deeply")
        if tag == series_tag and attrs.get("SERIES_NAME") in targets:
            code, required = targets[attrs["SERIES_NAME"]]
            if active or code in result:
                raise DataQualityError("ambiguous Board series")
            unit = "Number" if release == "H10" else "Percent:_Per_Year"
            if (attrs.get("UNIT") != unit or attrs.get("UNIT_MULT") != "1"
                    or any(attrs.get(k) != v for k, v in required.items())):
                raise DataQualityError("unexpected Board series dimensions")
            active, series_depth = code, depth
            result[code] = []
        elif active and tag == namespace + "common}Obs" and depth == series_depth + 1:
            count += 1
            if count > 100_000:
                raise UnsafeRemoteDataError("too many Board observations")
            if attrs.get("OBS_STATUS") == "ND":
                return
            if attrs.get("OBS_STATUS") != "A":
                raise DataQualityError("unexpected Board observation status")
            when = datetime.strptime(attrs["TIME_PERIOD"], "%Y-%m-%d")
            if active == "FEDFUNDS":
                if when.day != calendar.monthrange(when.year, when.month)[1]:
                    raise DataQualityError("expected month-end Board average")
                # FRED labels that same monthly average on day one. Keep its age gate.
                when = when.replace(day=1)
            result[active].append(SeriesPoint(when, float(attrs["OBS_VALUE"])))

    def end(tag):
        nonlocal active, depth
        if tag == series_tag and depth == series_depth:
            active = None
        depth -= 1

    def reject(*_args):
        raise UnsafeRemoteDataError("forbidden DTD or entity in Board XML")

    parser = expat.ParserCreate(namespace_separator="}")
    parser.StartDoctypeDeclHandler = parser.EntityDeclHandler = parser.ExternalEntityRefHandler = reject
    parser.StartElementHandler, parser.EndElementHandler = start, end
    total = 0
    while chunk := stream.read(64 * 1024):
        total += len(chunk)
        if total > BOARD_XML_LIMITS[release]:
            raise UnsafeRemoteDataError("Board XML exceeds streaming limit")
        parser.Parse(chunk, False)
    parser.Parse(b"", True)  # Check the tail even after every requested series was seen.
    return result


def parse_treasury(text: str, year: int) -> dict[str, list[SeriesPoint]]:
    reader = csv.DictReader(StringIO(text.lstrip("\ufeff")), strict=True)
    fields = reader.fieldnames or []
    if any(fields.count(field) != 1 for field in ("Date", *TREASURY_COLUMNS.values())):
        raise DataQualityError("missing or ambiguous Treasury columns")
    result = {code: [] for code in TREASURY_COLUMNS}
    dates = []
    for i, row in enumerate(reader):
        if i >= 366:
            raise UnsafeRemoteDataError("too many annual Treasury rows")
        when = datetime.strptime(row["Date"], "%m/%d/%Y")
        if when.year != year or None in row:
            raise DataQualityError("unexpected Treasury year or row shape")
        dates.append(when)
        for code, column in TREASURY_COLUMNS.items():
            if row[column] not in ("", "N/A", "NA", "ND", "."):
                result[code].append(SeriesPoint(when, float(row[column])))
    if len(set(dates)) != len(dates) or dates not in (sorted(dates), sorted(dates, reverse=True)):
        raise DataQualityError("unexpected Treasury chronology")
    for series in result.values():
        series.sort(key=lambda p: p.observed_at)
    return result


def validate_reserves(series: dict) -> None:
    validate_series_map(series, required_keys=RESERVE_FIELDS, minimum_count=5)
    dates = [p.observed_at for p in series[RESERVE_FIELDS[0]]]
    if dates != [p.observed_at for p in series[RESERVE_FIELDS[1]]]:
        raise DataQualityError("reserve dates differ between fields")
    if dates[-1].date() > datetime.now(UTC).date():
        raise DataQualityError("future reserve date")
    if any(dates[-i - 1] != dates[-1] - timedelta(weeks=i) for i in range(1, 5)):
        raise DataQualityError("expected five consecutive weekly observations")


def merge_reserves(cache: dict, fragment: dict, release: datetime, source: str) -> dict:
    """Stage validated weekly pairs even if we cannot publish a full window yet."""
    stage = cache["cbrt_weekly"]
    rows = stage["weeks"]
    if (stage["checksum_sha256"] != checksum(rows) or stage["units"] != "USD millions"
            or stage["fields"] != list(RESERVE_FIELDS)):
        raise UnsafeRemoteDataError("invalid CBRT weekly history checksum, units or field order")
    if not fragment or max(fragment) != release or release.date() > datetime.now(UTC).date():
        raise DataQualityError("CBRT date disagrees with weekly release")
    if rows and max(rows) > release.date().isoformat():
        raise DataQualityError("CBRT release predates staged history")
    merged = rows.copy()
    for when, pair in fragment.items():
        if (len(pair) != 2 or any(not math.isfinite(v) or v <= 0 for v in pair)
                or (release - when) % timedelta(weeks=1)):
            raise DataQualityError("invalid CBRT weekly observation")
        key = when.date().isoformat()
        if key in rows:
            if rows[key]["values"] != list(pair):
                raise DataQualityError(f"conflicting CBRT revision for {key}")
            continue
        merged[key] = dict(values=list(pair), source=source, release=release.date().isoformat(),
                           first_seen=iso_utc())
    weeks = {date: merged[date] for date in sorted(merged)[-12:]}
    stage.update(weeks=weeks, checksum_sha256=checksum(weeks))
    result = {key: [] for key in RESERVE_FIELDS}
    for offset in range(4, -1, -1):
        when = release - timedelta(weeks=offset)
        row = weeks.get(when.date().isoformat())
        if not row:
            raise DataQualityError("incomplete four-week reserve window, staged weekly data")
        for key, value in zip(RESERVE_FIELDS, row["values"], strict=True):
            result[key].append(SeriesPoint(when, value))
    validate_reserves(result)
    return result
