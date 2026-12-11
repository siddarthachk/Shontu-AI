"""Phase 3 tests: graph/dialog contract (availability vs performance, return type, placeholders, cluster)."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pytest

from mfd_dashboard.benchmark_graph import (
    _classify_folio,
    _folio_node,
    get_benchmark_graph,
)
from mfd_dashboard.calculations import calculate_folio_metrics, DatedAmount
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
# 1. Separate availability vs performance in _classify_folio
# ============================================================

def test_classify_folio_returns_availability_and_performance_separately(db):
    """_classify_folio should return primary_status (availability) and note for performance."""
    batch = _make_batch(db)
    today = date.today()

    scheme = Scheme(name="Test Scheme", name_key="test scheme", normalized_name="test scheme")
    db.add(scheme)
    db.flush()

    client = Client(name="Test Client", name_key="test client", iwell_code="C001")
    db.add(client)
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
        value_date=today,
        dedupe_key="dedupe-1",
    )
    db.add(folio)
    db.flush()

    db.add(Transaction(
        batch_id=batch.id,
        folio_id=folio.id,
        scheme_id=scheme.id,
        transaction_date=today - timedelta(days=400),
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

    valuation = PortfolioValuation(
        batch_id=batch.id,
        client_id=client.id,
        source_client_name="Test Client",
        current_value=Decimal("15000"),
        purchase_value=Decimal("10000"),
        gain=Decimal("5000"),
        absolute_return=Decimal("50.0"),
        cagr=Decimal("22.47"),
        avg_holding_days=400,
        valuation_date=today,
        dedupe_key="test-key",
    )
    db.add(valuation)
    db.flush()

    db.add(BenchmarkLevel(
        benchmark_name="Nifty 50 TRI",
        benchmark_name_key=normalize_header("Nifty 50 TRI"),
        level_date=today - timedelta(days=400),
        level=Decimal("10000"),
        source_file="seed",
    ))
    db.add(BenchmarkLevel(
        benchmark_name="Nifty 50 TRI",
        benchmark_name_key=normalize_header("Nifty 50 TRI"),
        level_date=today,
        level=Decimal("12500"),
        source_file="seed",
    ))
    db.commit()

    valuation_by_client = {valuation.client_id: valuation}
    levels = {normalize_header("Nifty 50 TRI"): {
        today - timedelta(days=400): Decimal("10000"),
        today: Decimal("12500"),
    }}

    primary_status, benchmark_return, benchmark_diff, note, method, source = _classify_folio(
        folio, valuation, levels, today
    )

    # Primary status should be availability status "available" when all conditions met
    assert primary_status == "available"
    assert benchmark_return is not None
    assert method == "point_to_point"
    assert note is None
    assert source == "valuation"


def test_classify_folio_unmapped_availability(db):
    """Unmapped folio should have availability status 'unmapped'."""
    batch = _make_batch(db)
    today = date.today()

    scheme = Scheme(name="Test Scheme", name_key="test scheme", normalized_name="test scheme")
    db.add(scheme)
    db.flush()

    client = Client(name="Test Client", name_key="test client", iwell_code="C001")
    db.add(client)
    db.flush()

    # No benchmark mapping

    folio = Folio(
        batch_id=batch.id,
        scheme_id=scheme.id,
        client_id=client.id,
        folio_number="F001",
        normalized_folio_number="f001",
        units=Decimal("100"),
        aum=Decimal("10000"),
        value_date=today,
        dedupe_key="dedupe-1",
    )
    db.add(folio)
    db.flush()

    db.add(Transaction(
        batch_id=batch.id,
        folio_id=folio.id,
        scheme_id=scheme.id,
        transaction_date=today - timedelta(days=400),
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

    valuation = PortfolioValuation(
        batch_id=batch.id,
        client_id=client.id,
        source_client_name="Test Client",
        current_value=Decimal("15000"),
        purchase_value=Decimal("10000"),
        gain=Decimal("5000"),
        absolute_return=Decimal("50.0"),
        cagr=Decimal("22.47"),
        avg_holding_days=400,
        valuation_date=today,
        dedupe_key="test-key",
    )
    db.add(valuation)
    db.commit()

    valuation_by_client = {valuation.client_id: valuation}
    levels = {}

    primary_status, _, _, note, _, _ = _classify_folio(
        folio, valuation, levels, today
    )

    assert primary_status == "unmapped"
    assert "mapping" in note.lower()


def test_classify_folio_no_valuation_availability(db):
    """Folio without valuation should have availability status 'no_valuation'."""
    batch = _make_batch(db)
    today = date.today()

    scheme = Scheme(name="Test Scheme", name_key="test scheme", normalized_name="test scheme")
    db.add(scheme)
    db.flush()

    client = Client(name="Test Client", name_key="test client", iwell_code="C001")
    db.add(client)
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
        value_date=today,
        dedupe_key="dedupe-1",
    )
    db.add(folio)
    db.flush()

    db.add(Transaction(
        batch_id=batch.id,
        folio_id=folio.id,
        scheme_id=scheme.id,
        transaction_date=today - timedelta(days=400),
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
    db.commit()

    # No valuation
    valuation_by_client = {}
    levels = {normalize_header("Nifty 50 TRI"): {today: Decimal("10000")}}

    primary_status, _, _, note, _, _ = _classify_folio(
        folio, None, levels, today
    )

    assert primary_status == "no_valuation"
    assert "valuation" in note.lower()


def test_classify_folio_insufficient_history_availability(db):
    """Folio with no purchase transactions should have 'insufficient_history'."""
    batch = _make_batch(db)
    today = date.today()

    scheme = Scheme(name="Test Scheme", name_key="test scheme", normalized_name="test scheme")
    db.add(scheme)
    db.flush()

    client = Client(name="Test Client", name_key="test client", iwell_code="C001")
    db.add(client)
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
        value_date=today,
        dedupe_key="dedupe-1",
    )
    db.add(folio)
    db.flush()

    # Only redemption, no purchase
    db.add(Transaction(
        batch_id=batch.id,
        folio_id=folio.id,
        scheme_id=scheme.id,
        transaction_date=today - timedelta(days=100),
        transaction_type_raw="REDEMPTION",
        transaction_type="redemption",
        amount=Decimal("5000"),
        units=Decimal("50"),
        nav=Decimal("100"),
        description="REDEMPTION",
        source_scheme_name="",
        target_scheme_name="",
        source_folio_number="F001",
        normalized_folio_number="f001",
        source_iwell_code="C001",
    ))

    valuation = PortfolioValuation(
        batch_id=batch.id,
        client_id=client.id,
        source_client_name="Test Client",
        current_value=Decimal("15000"),
        purchase_value=Decimal("10000"),
        gain=Decimal("5000"),
        absolute_return=Decimal("50.0"),
        cagr=Decimal("22.47"),
        avg_holding_days=400,
        valuation_date=today,
        dedupe_key="test-key",
    )
    db.add(valuation)
    db.flush()

    db.add(BenchmarkLevel(
        benchmark_name="Nifty 50 TRI",
        benchmark_name_key=normalize_header("Nifty 50 TRI"),
        level_date=today,
        level=Decimal("12500"),
        source_file="seed",
    ))
    db.commit()

    valuation_by_client = {valuation.client_id: valuation}
    levels = {normalize_header("Nifty 50 TRI"): {today: Decimal("12500")}}

    primary_status, _, _, note, _, _ = _classify_folio(
        folio, valuation, levels, today
    )

    assert primary_status == "insufficient_history"
    assert "purchase" in note.lower() or "transaction" in note.lower()


def test_classify_folio_data_not_available_availability(db):
    """Folio with holding period but missing TRI levels should be 'data_not_available'."""
    batch = _make_batch(db)
    today = date.today()

    scheme = Scheme(name="Test Scheme", name_key="test scheme", normalized_name="test scheme")
    db.add(scheme)
    db.flush()

    client = Client(name="Test Client", name_key="test client", iwell_code="C001")
    db.add(client)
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
        value_date=today,
        dedupe_key="dedupe-1",
    )
    db.add(folio)
    db.flush()

    db.add(Transaction(
        batch_id=batch.id,
        folio_id=folio.id,
        scheme_id=scheme.id,
        transaction_date=today - timedelta(days=400),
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

    valuation = PortfolioValuation(
        batch_id=batch.id,
        client_id=client.id,
        source_client_name="Test Client",
        current_value=Decimal("15000"),
        purchase_value=Decimal("10000"),
        gain=Decimal("5000"),
        absolute_return=Decimal("50.0"),
        cagr=Decimal("22.47"),
        avg_holding_days=400,
        valuation_date=today,
        dedupe_key="test-key",
    )
    db.add(valuation)
    db.commit()

    valuation_by_client = {valuation.client_id: valuation}
    # No TRI levels for this benchmark
    levels = {}

    primary_status, _, _, note, _, _ = _classify_folio(
        folio, valuation, levels, today
    )

    assert primary_status == "data_not_available"
    assert "tri" in note.lower() or "level" in note.lower()


# ============================================================
# 2. _folio_node populates placeholders (invested_amount, first_investment_date)
# ============================================================

def test_folio_node_populates_invested_amount_and_first_date(db):
    """_folio_node should compute invested_amount and first_investment_date from transactions."""
    batch = _make_batch(db)
    today = date.today()

    scheme = Scheme(name="Test Scheme", name_key="test scheme", normalized_name="test scheme")
    db.add(scheme)
    db.flush()

    client = Client(name="Test Client", name_key="test client", iwell_code="C001")
    db.add(client)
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
        aum=Decimal("15000"),
        value_date=today,
        dedupe_key="dedupe-1",
    )
    db.add(folio)
    db.flush()

    first_date = today - timedelta(days=400)
    second_date = today - timedelta(days=200)

    db.add(Transaction(
        batch_id=batch.id,
        folio_id=folio.id,
        scheme_id=scheme.id,
        transaction_date=first_date,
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
    db.add(Transaction(
        batch_id=batch.id,
        folio_id=folio.id,
        scheme_id=scheme.id,
        transaction_date=second_date,
        transaction_type_raw="SIP",
        transaction_type="sip",
        amount=Decimal("5000"),
        units=Decimal("50"),
        nav=Decimal("100"),
        description="SIP",
        source_scheme_name="",
        target_scheme_name="",
        source_folio_number="F001",
        normalized_folio_number="f001",
        source_iwell_code="C001",
    ))

    valuation = PortfolioValuation(
        batch_id=batch.id,
        client_id=client.id,
        source_client_name="Test Client",
        current_value=Decimal("15000"),
        purchase_value=Decimal("10000"),
        gain=Decimal("5000"),
        absolute_return=Decimal("50.0"),
        cagr=Decimal("22.47"),
        avg_holding_days=400,
        valuation_date=today,
        dedupe_key="test-key",
    )
    db.add(valuation)
    db.flush()

    db.add(BenchmarkLevel(
        benchmark_name="Nifty 50 TRI",
        benchmark_name_key=normalize_header("Nifty 50 TRI"),
        level_date=first_date,
        level=Decimal("10000"),
        source_file="seed",
    ))
    db.add(BenchmarkLevel(
        benchmark_name="Nifty 50 TRI",
        benchmark_name_key=normalize_header("Nifty 50 TRI"),
        level_date=today,
        level=Decimal("12500"),
        source_file="seed",
    ))
    db.commit()

    valuation_by_client = {valuation.client_id: valuation}
    levels = {normalize_header("Nifty 50 TRI"): {
        first_date: Decimal("10000"),
        today: Decimal("12500"),
    }}

    node = _folio_node(folio, valuation, levels, today)

    # Placeholders should be populated
    assert node["invested_amount"] == 15000.0  # 10000 + 5000
    assert node["gross_invested"] == 15000.0
    assert node["first_investment_date"] == first_date.isoformat()
    # holding_period should match derived from transactions
    assert node["holding_period"] == 400
    # benchmark_return_type should be "cagr" (not absolute/xirr)
    assert node["benchmark_return_type"] == "cagr"
    # benchmark_xirr should be None (not same as CAGR)
    assert node["benchmark_xirr"] is None


# ============================================================
# 3. benchmark_return_type includes "cagr"
# ============================================================

def test_benchmark_return_type_includes_cagr():
    """Type should allow 'cagr' in benchmark_return_type union."""
    # This is a type-check test; the actual type is in types.ts
    # Here we just verify the graph returns 'cagr'
    pass  # Will be verified by above test


# ============================================================
# 4. benchmark_missing_dates populated from coverage logic
# ============================================================

def test_folio_node_includes_missing_dates(db):
    """_folio_node should include actual missing dates from TRI coverage."""
    batch = _make_batch(db)
    today = date.today()

    scheme = Scheme(name="Test Scheme", name_key="test scheme", normalized_name="test scheme")
    db.add(scheme)
    db.flush()

    client = Client(name="Test Client", name_key="test client", iwell_code="C001")
    db.add(client)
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
        aum=Decimal("15000"),
        value_date=today,
        dedupe_key="dedupe-1",
    )
    db.add(folio)
    db.flush()

    first_date = today - timedelta(days=400)
    db.add(Transaction(
        batch_id=batch.id,
        folio_id=folio.id,
        scheme_id=scheme.id,
        transaction_date=first_date,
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

    valuation = PortfolioValuation(
        batch_id=batch.id,
        client_id=client.id,
        source_client_name="Test Client",
        current_value=Decimal("15000"),
        purchase_value=Decimal("10000"),
        gain=Decimal("5000"),
        absolute_return=Decimal("50.0"),
        cagr=Decimal("22.47"),
        avg_holding_days=400,
        valuation_date=today,
        dedupe_key="test-key",
    )
    db.add(valuation)
    db.flush()

    # Only level for today (missing first_date)
    db.add(BenchmarkLevel(
        benchmark_name="Nifty 50 TRI",
        benchmark_name_key=normalize_header("Nifty 50 TRI"),
        level_date=today,
        level=Decimal("12500"),
        source_file="seed",
    ))
    db.commit()

    valuation_by_client = {valuation.client_id: valuation}
    levels = {normalize_header("Nifty 50 TRI"): {today: Decimal("12500")}}

    node = _folio_node(folio, valuation, levels, today)

    # Should have missing_dates for first_date
    assert node["benchmark_missing_date_count"] == 1
    assert first_date.isoformat() in node["benchmark_missing_dates"]
    assert node["benchmark_comparison_status"] == "data_not_available"


# ============================================================
# 5. Cluster stats: invested_value / gross_invested populated
# ============================================================

def test_cluster_stats_invested_value_populated(db):
    """Cluster stats should have invested_value and gross_invested from folio data."""
    batch = _make_batch(db)
    today = date.today()

    scheme = Scheme(name="Test Scheme", name_key="test scheme", normalized_name="test scheme")
    db.add(scheme)
    db.flush()

    client = Client(name="Test Client", name_key="test client", iwell_code="C001")
    db.add(client)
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
        aum=Decimal("15000"),
        value_date=today,
        dedupe_key="dedupe-1",
    )
    db.add(folio)
    db.flush()

    first_date = today - timedelta(days=400)
    db.add(Transaction(
        batch_id=batch.id,
        folio_id=folio.id,
        scheme_id=scheme.id,
        transaction_date=first_date,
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

    valuation = PortfolioValuation(
        batch_id=batch.id,
        client_id=client.id,
        source_client_name="Test Client",
        current_value=Decimal("15000"),
        purchase_value=Decimal("10000"),
        gain=Decimal("5000"),
        absolute_return=Decimal("50.0"),
        cagr=Decimal("22.47"),
        avg_holding_days=400,
        valuation_date=today,
        dedupe_key="test-key",
    )
    db.add(valuation)
    db.flush()

    db.add(BenchmarkLevel(
        benchmark_name="Nifty 50 TRI",
        benchmark_name_key=normalize_header("Nifty 50 TRI"),
        level_date=first_date,
        level=Decimal("10000"),
        source_file="seed",
    ))
    db.add(BenchmarkLevel(
        benchmark_name="Nifty 50 TRI",
        benchmark_name_key=normalize_header("Nifty 50 TRI"),
        level_date=today,
        level=Decimal("12500"),
        source_file="seed",
    ))
    db.commit()

    graph = get_benchmark_graph(db)

    # Find the Nifty 50 TRI cluster
    nifty_cluster = next(c for c in graph["clusters"] if c["name"] == "Nifty 50 TRI")

    assert nifty_cluster["stats"]["invested_value"] == 10000.0
    assert nifty_cluster["stats"]["current_value"] == 15000.0
    assert nifty_cluster["stats"]["avg_holding_days"] == 400
    assert nifty_cluster["stats"]["folio_count"] == 1