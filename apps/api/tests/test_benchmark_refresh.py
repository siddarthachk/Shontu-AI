"""Tests for NSE TRI refresh reliability and incremental fetching."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pytest

from mfd_dashboard.benchmark_data import (
    _refresh_fetch_ranges,
    refresh_benchmark_levels,
)
from mfd_dashboard.db.models import BenchmarkLevel, Scheme, SchemeBenchmark
from mfd_dashboard.db.session import SessionLocal
from mfd_dashboard.ingest.values import normalize_header
from mfd_dashboard.tri_fetcher import NseTriFetcher, TriFetchError

BENCHMARK = "Nifty 50 TRI"


class FakeFetcher:
    def __init__(self, supported: set[str]):
        self.supported = supported
        self.calls: list[tuple[str, date, date]] = []
        self.rows: list[tuple[date, float]] = []
        self.error: Exception | None = None

    def is_supported(self, name: str) -> bool:
        return name in self.supported

    def fetch_tri_history(
        self, name: str, from_date: date, to_date: date
    ) -> list[tuple[date, float]]:
        self.calls.append((name, from_date, to_date))
        if self.error is not None:
            raise self.error
        return list(self.rows)


@pytest.fixture
def db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def fake_fetcher(monkeypatch):
    fetcher = FakeFetcher(set(NseTriFetcher.NSE_INDEX_NAMES))
    monkeypatch.setattr(
        "mfd_dashboard.tri_fetcher.NseTriFetcher", lambda *args, **kwargs: fetcher
    )
    monkeypatch.setattr(
        "mfd_dashboard.client_benchmark.get_client_benchmark_comparison",
        lambda session: {"clients": []},
    )
    return fetcher


def _add_mapping(db, benchmark_name: str = BENCHMARK) -> None:
    scheme = Scheme(
        name="Test Scheme",
        name_key="test scheme",
        normalized_name="test scheme",
    )
    db.add(scheme)
    db.flush()
    db.add(
        SchemeBenchmark(
            scheme_id=scheme.id,
            benchmark_name=benchmark_name,
            normalized_scheme_name="test scheme",
            status="reviewed",
            source="manual",
        )
    )
    db.commit()


def _seed_level(db, level_date: date, value: Decimal, source: str = "seed") -> None:
    db.add(
        BenchmarkLevel(
            benchmark_name=BENCHMARK,
            benchmark_name_key=normalize_header(BENCHMARK),
            level_date=level_date,
            level=value,
            source_file=source,
        )
    )
    db.commit()


def test_refresh_records_fetch_error_without_crashing(db, fake_fetcher):
    _add_mapping(db)
    fake_fetcher.error = TriFetchError("boom")

    result = refresh_benchmark_levels(db, years=1)

    assert result["attempted"] == 1
    assert result["succeeded"] == 0
    assert result["failed"] == 1
    assert result["errors"] == [{"benchmark": BENCHMARK, "error": "boom"}]


def test_refresh_does_not_update_unchanged_decimal_levels(db, fake_fetcher):
    today = date.today()
    _add_mapping(db)
    seeded_date = today - timedelta(days=10)
    _seed_level(db, seeded_date, Decimal("123.45"))
    fake_fetcher.rows = [(seeded_date, 123.45), (today - timedelta(days=5), 130.0)]

    result = refresh_benchmark_levels(db, years=1)

    assert result["stats"] == {"created": 1, "updated": 0, "skipped": 1}
    stored = db.query(BenchmarkLevel).filter_by(level_date=seeded_date).one()
    assert stored.level == Decimal("123.45")
    assert stored.source_file == "seed"


def test_refresh_skips_fetch_when_data_current(db, fake_fetcher):
    today = date.today()
    _add_mapping(db)
    _seed_level(db, today - timedelta(days=365 + 30), Decimal("100"))
    _seed_level(db, today, Decimal("110"))

    result = refresh_benchmark_levels(db, years=1)

    assert fake_fetcher.calls == []
    assert result["succeeded"] == 1
    assert result["stats"] == {"created": 0, "updated": 0, "skipped": 0}
    assert BENCHMARK in result["benchmarks"]


def test_refresh_fetches_only_newer_tail(db, fake_fetcher):
    today = date.today()
    _add_mapping(db)
    latest_seed = today - timedelta(days=5)
    _seed_level(db, today - timedelta(days=365 + 30), Decimal("100"))
    _seed_level(db, latest_seed, Decimal("110"))
    fake_fetcher.rows = [(today - timedelta(days=1), 120.0)]

    result = refresh_benchmark_levels(db, years=1)

    assert fake_fetcher.calls == [(BENCHMARK, latest_seed, today)]
    assert result["stats"]["created"] == 1


def test_refresh_backfills_earlier_gap(db, fake_fetcher):
    today = date.today()
    _add_mapping(db)
    earliest_seed = today - timedelta(days=100)
    _seed_level(db, earliest_seed, Decimal("100"))
    _seed_level(db, today, Decimal("110"))
    fake_fetcher.rows = [(today - timedelta(days=200), 90.0)]

    result = refresh_benchmark_levels(db, years=1)

    expected_from = today - timedelta(days=365 + 10)
    assert fake_fetcher.calls == [(BENCHMARK, expected_from, earliest_seed)]
    assert result["stats"]["created"] == 1


def test_refresh_fetch_ranges_selection():
    required = date(2026, 1, 1)
    end = date(2026, 12, 31)

    assert _refresh_fetch_ranges(required, end, None, None) == [(required, end)]
    assert _refresh_fetch_ranges(required, end, required, end) == []
    assert _refresh_fetch_ranges(required, end, date(2025, 1, 1), end) == []
    assert _refresh_fetch_ranges(
        required, end, required, date(2026, 6, 1)
    ) == [(date(2026, 6, 1), end)]
    assert _refresh_fetch_ranges(
        required, end, date(2026, 3, 1), date(2026, 6, 1)
    ) == [(required, date(2026, 3, 1)), (date(2026, 6, 1), end)]


@pytest.mark.parametrize(
    "value",
    ["0", "-1", "-0.5", "nan", "inf", "-inf", "", "-", None, "abc"],
)
def test_parse_row_rejects_invalid_levels(value):
    row = {"Date": "01 Jan 2024", "TotalReturnsIndex": value}
    assert NseTriFetcher._parse_row(row) is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("123.45", 123.45),
        ("1,234.5", 1234.5),
    ],
)
def test_parse_row_accepts_valid_levels(raw, expected):
    row = {"Date": "01 Jan 2024", "TotalReturnsIndex": raw}
    assert NseTriFetcher._parse_row(row) == (date(2024, 1, 1), expected)


def test_parse_row_falls_back_to_close_column():
    row = {"Date": "01 Jan 2024", "CLOSE": "100.5"}
    assert NseTriFetcher._parse_row(row) == (date(2024, 1, 1), 100.5)


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


def test_parse_response_wraps_malformed_nested_json():
    with pytest.raises(TriFetchError):
        NseTriFetcher._parse_response(_FakeResponse({"d": "not-json"}))


def test_parse_response_handles_empty_and_list_payloads():
    assert NseTriFetcher._parse_response(_FakeResponse({"d": ""})) == []
    rows = [{"Date": "01 Jan 2024", "TotalReturnsIndex": "100"}]
    assert NseTriFetcher._parse_response(_FakeResponse(rows)) == rows
    with pytest.raises(TriFetchError):
        NseTriFetcher._parse_response(_FakeResponse("unexpected"))
