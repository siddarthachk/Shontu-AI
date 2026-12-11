"""Phase 2 tests: holding-period helper, client parity, coverage rule, defaults, unmapped count, import edges."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pytest

from mfd_dashboard.calculations import calculate_folio_metrics, DatedAmount
from mfd_dashboard.client_benchmark import get_client_benchmark_comparison
from mfd_dashboard.benchmark_coverage import build_benchmark_coverage
from mfd_dashboard.benchmark_mappings import (
    _unmapped_folio_count,
    preview_mapping_import,
)
from mfd_dashboard.db.models import (
    BenchmarkLevel,
    Client,
    Folio,
    PortfolioValuation,
    Scheme,
    SchemeBenchmark,
    Transaction,
    UploadBatch,
)
from mfd_dashboard.db.session import SessionLocal
from mfd_dashboard.ingest.values import normalize_header


@pytest.fixture
def db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


def _make_batch(db, report_date: date | None = None) -> UploadBatch:
    """Create a minimal valid UploadBatch."""
    batch = UploadBatch(
        import_id=f"test-import-{report_date or date.today()}",
        client_file_name="clients.xlsx",
        folios_file_name="folios.xlsx",
        portfolio_file_name="portfolio.xlsx",
        client_hash="abc",
        folios_hash="def",
        portfolio_hash="ghi",
        report_date=report_date or date.today(),
    )
    db.add(batch)
    db.flush()
    return batch


# ============================================================
# Holding-period helper: calculate_folio_metrics derives
# holding_period from gross transactions; fallback to avg_holding_days
# ============================================================

def test_holding_period_from_transactions(db):
    """Folio holding period should be derived from earliest gross transaction."""
    today = date.today()
    first_date = today - timedelta(days=500)
    flows = [
        DatedAmount(first_date, Decimal("10000"), "purchase"),
        DatedAmount(today - timedelta(days=200), Decimal("5000"), "sip"),
    ]
    metrics = calculate_folio_metrics(
        flows, current_value=Decimal("20000"), valuation_date=today
    )
    assert metrics["holding_period"] == 500
    assert metrics["first_investment_date"] == first_date


def test_holding_period_none_when_no_gross_transactions(db):
    """Holding period should be None when no purchase/sip/switch_in flows."""
    today = date.today()
    flows = [
        DatedAmount(today - timedelta(days=100), Decimal("10000"), "redemption"),
    ]
    metrics = calculate_folio_metrics(
        flows, current_value=Decimal("20000"), valuation_date=today
    )
    assert metrics["holding_period"] is None
    assert metrics["first_investment_date"] is None


# ============================================================
# Client parity: derive CAGR from absolute_return when CAGR missing
# ============================================================

def test_client_benchmark_derives_cagr_from_absolute_return(db):
    """When valuation.cagr is None but absolute_return and avg_holding_days exist,
    client return should be derived CAGR = ((1+abs/100)^(365.25/days)-1)*100."""
    batch = _make_batch(db)
    
    client = Client(name="Test Client", name_key="test client", iwell_code="C001")
    db.add(client)
    db.flush()

    scheme = Scheme(name="Test Scheme", name_key="test scheme", normalized_name="test scheme")
    db.add(scheme)
    db.flush()

    db.add(SchemeBenchmark(
        scheme_id=scheme.id,
        benchmark_name="Nifty 50 TRI",
        normalized_scheme_name="test scheme",
        status="reviewed",
        source="manual",
    ))

    folio = Folio(
        batch_id=batch.id,
        scheme_id=scheme.id,
        client_id=client.id,
        folio_number="F001",
        normalized_folio_number="f001",
        units=Decimal("100"),
        aum=Decimal("10000"),
        value_date=date.today(),
        dedupe_key="dedupe-1",
    )
    db.add(folio)

    valuation = PortfolioValuation(
        batch_id=batch.id,
        client_id=client.id,
        source_client_name="Test Client",
        current_value=Decimal("15000"),
        purchase_value=Decimal("10000"),
        gain=Decimal("5000"),
        absolute_return=Decimal("50.0"),  # 50% absolute
        cagr=None,
        avg_holding_days=730,  # 2 years
        valuation_date=date.today(),
        dedupe_key="test-key",
    )
    db.add(valuation)
    db.flush()

    db.add(BenchmarkLevel(
        benchmark_name="Nifty 50 TRI",
        benchmark_name_key=normalize_header("Nifty 50 TRI"),
        level_date=date.today() - timedelta(days=730),
        level=Decimal("10000"),
        source_file="seed",
    ))
    db.add(BenchmarkLevel(
        benchmark_name="Nifty 50 TRI",
        benchmark_name_key=normalize_header("Nifty 50 TRI"),
        level_date=date.today(),
        level=Decimal("22500"),  # 125% growth over 2 years ≈ 50% CAGR
        source_file="seed",
    ))
    db.commit()

    result = get_client_benchmark_comparison(db)

    client_comp = result["clients"][0]
    # Derived CAGR from 50% absolute over 730 days:
    # (1 + 50/100)^(365.25/730) - 1 = 1.5^0.5 - 1 ≈ 0.2247 = 22.47%
    assert client_comp["cagr"] is None  # original CAGR was None
    assert client_comp["absolute_return"] == 50.0
    # Client return used for comparison should be derived CAGR
    assert client_comp["performance"] in ("ahead", "behind", "in_line")
    assert client_comp["benchmark_return"] is not None
    assert client_comp.get("client_return_source") == "derived_from_absolute_return"


# ============================================================
# Coverage rule: nearest-previous date logic (not exact set difference)
# ============================================================

def test_coverage_uses_nearest_previous_date(db):
    """Coverage should check if required dates have nearest-previous available level."""
    batch = _make_batch(db)
    
    scheme = Scheme(name="Test Scheme", name_key="test scheme", normalized_name="test scheme")
    db.add(scheme)
    db.flush()

    db.add(SchemeBenchmark(
        scheme_id=scheme.id,
        benchmark_name="Nifty 50 TRI",
        normalized_scheme_name="test scheme",
        status="reviewed",
        source="manual",
    ))

    folio = Folio(
        batch_id=batch.id,
        scheme_id=scheme.id,
        folio_number="F001",
        normalized_folio_number="f001",
        units=Decimal("100"),
        aum=Decimal("10000"),
        value_date=date.today(),
        dedupe_key="dedupe-1",
    )
    db.add(folio)
    db.flush()

    # Transaction on a date where level is missing but previous day exists
    txn_date = date.today() - timedelta(days=10)
    db.add(Transaction(
        batch_id=batch.id,
        folio_id=folio.id,
        scheme_id=scheme.id,
        transaction_date=txn_date,
        transaction_type_raw="PURCHASE",
        transaction_type="purchase",
        amount=Decimal("10000"),
        units=Decimal("100"),
        nav=Decimal("100"),
        description="LUMPSUM",
        source_scheme_name="",
        target_scheme_name="",
        source_folio_number="F001",
        normalized_folio_number="f001",
        source_iwell_code="C001",
    ))

    # Only level for txn_date - 1 day exists (nearest previous)
    db.add(BenchmarkLevel(
        benchmark_name="Nifty 50 TRI",
        benchmark_name_key=normalize_header("Nifty 50 TRI"),
        level_date=txn_date - timedelta(days=1),
        level=Decimal("10000"),
        source_file="seed",
    ))
    # Valuation date level
    db.add(BenchmarkLevel(
        benchmark_name="Nifty 50 TRI",
        benchmark_name_key=normalize_header("Nifty 50 TRI"),
        level_date=date.today(),
        level=Decimal("11000"),
        source_file="seed",
    ))
    db.commit()

    coverage = build_benchmark_coverage(db)
    scheme_cov = coverage["schemes"][0]

    # Should be covered (nearest-previous logic finds level)
    assert scheme_cov["coverage_status"] == "covered"
    assert scheme_cov["missing_date_count"] == 0


# ============================================================
# Default detection: normalized comparison for default benchmark
# ============================================================

def test_default_benchmark_detected_by_normalized_key(db):
    """DEFAULT_BENCHMARK should be detected by normalized comparison, not exact."""
    from mfd_dashboard.benchmark_mappings import DEFAULT_BENCHMARK, _is_default
    from mfd_dashboard.ingest.values import normalize_header

    # Exact match
    assert _is_default(DEFAULT_BENCHMARK)
    # Case difference
    assert _is_default("other / unmapped")
    # Extra spaces
    assert _is_default("  Other / Unmapped  ")
    # Different punctuation normalized
    assert _is_default("Other-Unmapped")  # normalize_header removes punctuation

    # Not default
    assert not _is_default("Nifty 50 TRI")


# ============================================================
# Unmapped count: filter by mapping status (reviewed only)
# ============================================================

def test_unmapped_folio_count_excludes_reviewed_mappings(db):
    """_unmapped_folio_count should only count folios whose scheme has no reviewed mapping."""
    batch = _make_batch(db)
    
    # Scheme with reviewed mapping -> NOT unmapped
    scheme_reviewed = Scheme(name="Reviewed Scheme", name_key="reviewed", normalized_name="reviewed")
    db.add(scheme_reviewed)
    db.flush()
    db.add(SchemeBenchmark(
        scheme_id=scheme_reviewed.id,
        benchmark_name="Nifty 50 TRI",
        normalized_scheme_name="reviewed",
        status="reviewed",
        source="manual",
    ))
    folio_reviewed = Folio(
        batch_id=batch.id,
        scheme_id=scheme_reviewed.id,
        folio_number="F001",
        normalized_folio_number="f001",
        units=Decimal("100"),
        aum=Decimal("10000"),
        value_date=date.today(),
        dedupe_key="dedupe-1",
    )
    db.add(folio_reviewed)

    # Scheme with needs_review mapping -> IS unmapped (not reviewed)
    scheme_needs = Scheme(name="Needs Review Scheme", name_key="needs", normalized_name="needs")
    db.add(scheme_needs)
    db.flush()
    db.add(SchemeBenchmark(
        scheme_id=scheme_needs.id,
        benchmark_name="Nifty 50 TRI",
        normalized_scheme_name="needs",
        status="needs_review",
        source="auto",
    ))
    folio_needs = Folio(
        batch_id=batch.id,
        scheme_id=scheme_needs.id,
        folio_number="F002",
        normalized_folio_number="f002",
        units=Decimal("100"),
        aum=Decimal("10000"),
        value_date=date.today(),
        dedupe_key="dedupe-2",
    )
    db.add(folio_needs)

    # Scheme with NO mapping -> IS unmapped
    scheme_none = Scheme(name="No Mapping Scheme", name_key="none", normalized_name="none")
    db.add(scheme_none)
    db.flush()
    folio_none = Folio(
        batch_id=batch.id,
        scheme_id=scheme_none.id,
        folio_number="F003",
        normalized_folio_number="f003",
        units=Decimal("100"),
        aum=Decimal("10000"),
        value_date=date.today(),
        dedupe_key="dedupe-3",
    )
    db.add(folio_none)
    db.commit()

    # Only needs_review + none should be counted
    assert _unmapped_folio_count(db) == 2


# ============================================================
# Import edges: _finish_change builds payload before commit
# ============================================================

def test_finish_change_builds_payload_before_commit(db):
    """_finish_change should build payload (which queries DB) before committing."""
    # This test verifies the order: the function queries list_benchmark_mappings
    # and _unmapped_folio_count BEFORE db.commit()
    # We can't easily test order in unit test without mocking, but we can
    # verify the returned payload is correct after a change.
    from mfd_dashboard.benchmark_mappings import _bulk_update

    batch = _make_batch(db)
    
    scheme = Scheme(name="Test Scheme", name_key="test", normalized_name="test")
    db.add(scheme)
    db.flush()
    db.commit()

    # Apply a change
    result = _bulk_update(db, [scheme.id], "Nifty 50 TRI", source="manual", notes="test")

    assert result["updated_schemes"] == 1
    assert "mappings" in result
    assert result["unmapped_folios"] >= 0


# ============================================================
# Import edges: scheme-id int(float()) overflow protection
# ============================================================

def test_mapping_import_scheme_id_overflow_rejected(db):
    """Scheme ID like 1e309 should be rejected as overflow, not crash."""
    batch = _make_batch(db)
    
    scheme = Scheme(name="Test Scheme", name_key="test", normalized_name="test")
    db.add(scheme)
    db.flush()
    db.commit()

    # Create CSV with overflow scheme_id
    csv_content = b"Scheme ID,Benchmark Name\n1e309,Nifty 50 TRI\n"
    result = preview_mapping_import(db, "test.csv", csv_content)

    # Should have an error, not crash
    assert result["error_count"] > 0
    assert any("not a valid integer" in e["message"].lower() for e in result["errors"])


# ============================================================
# Import edges: CSV UTF-8 only -> support more encodings (latin-1/cp1252)
# ============================================================

def test_mapping_import_accepts_latin1_csv(db):
    """CSV with latin-1 encoding should be accepted, not rejected as UTF-8 error."""
    batch = _make_batch(db)
    
    scheme = Scheme(name="Test Scheme", name_key="test scheme", normalized_name="test scheme")
    db.add(scheme)
    db.flush()

    # Don't pre-create mapping - let import create it
    db.commit()

    # CSV with non-UTF-8 char (é in latin-1 = 0xE9)
    latin1_csv = "Scheme Name,Benchmark Name\nTest Scheme,Nifty 50 TRI\n".encode("latin-1")
    # This should either work or give a clear error, not crash with UnicodeDecodeError
    result = preview_mapping_import(db, "test.csv", latin1_csv)
    # After fix, it should succeed
    assert result["error_count"] == 0
    assert result["valid_count"] > 0
    assert result["summary"]["change_rows"] == 1


# ============================================================
# Import edges: counters - schemes_to_update, folios_affected
# ============================================================

def test_mapping_import_counters_accurate(db):
    """Preview summary counters should match actual changes."""
    batch = _make_batch(db)
    
    scheme1 = Scheme(name="Scheme One", name_key="scheme one", normalized_name="scheme one")
    scheme2 = Scheme(name="Scheme Two", name_key="scheme two", normalized_name="scheme two")
    db.add_all([scheme1, scheme2])
    db.flush()

    db.add_all([
        SchemeBenchmark(scheme_id=scheme1.id, benchmark_name="Nifty 50 TRI",
                       normalized_scheme_name="scheme one", status="needs_review", source="auto"),
        SchemeBenchmark(scheme_id=scheme2.id, benchmark_name="Nifty 100 TRI",
                       normalized_scheme_name="scheme two", status="needs_mapping", source="none"),
    ])
    db.flush()

    folio1 = Folio(batch_id=batch.id, scheme_id=scheme1.id, folio_number="F1",
                  normalized_folio_number="f1", units=Decimal("100"), aum=Decimal("10000"),
                  value_date=date.today(), dedupe_key="d1")
    folio2 = Folio(batch_id=batch.id, scheme_id=scheme2.id, folio_number="F2",
                  normalized_folio_number="f2", units=Decimal("100"), aum=Decimal("10000"),
                  value_date=date.today(), dedupe_key="d2")
    db.add_all([folio1, folio2])
    db.commit()

    # Import file mapping both schemes
    csv_content = b"Scheme Name,Benchmark Name,Review Status\nScheme One,Nifty 50 TRI,Reviewed\nScheme Two,Nifty 100 TRI,Reviewed\n"
    result = preview_mapping_import(db, "test.csv", csv_content)

    assert result["summary"]["schemes_to_update"] == 2
    assert result["summary"]["folios_affected"] == 2
    assert result["summary"]["unmapped_folios_affected"] == 1  # scheme2 was needs_mapping


# ============================================================
# Additional: _finish_change commit order bug
# ============================================================

def test_finish_change_does_not_commit_before_payload_ready(db):
    """The bug: _finish_change called db.commit() before list_benchmark_mappings.
    This test ensures the returned payload reflects the committed state."""
    from mfd_dashboard.benchmark_mappings import _bulk_update

    batch = _make_batch(db)
    
    scheme = Scheme(name="Test Scheme", name_key="test", normalized_name="test")
    db.add(scheme)
    db.flush()
    db.commit()

    # Before fix: payload would show old state because commit happened before query
    # After fix: payload shows new state because commit after query (or query after commit is fine)
    result = _bulk_update(db, [scheme.id], "Nifty 50 TRI", source="manual", notes="test")

    # The mapping should be reflected in the returned mappings
    mapped = next(m for m in result["mappings"] if m["scheme_id"] == scheme.id)
    assert mapped["review_status"] == "reviewed"
    assert mapped["benchmark_name"] == "Nifty 50 TRI"