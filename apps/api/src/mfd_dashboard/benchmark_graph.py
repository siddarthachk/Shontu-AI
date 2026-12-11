from __future__ import annotations

from statistics import fmean
from datetime import date, timedelta
from typing import Any, Literal
from collections import defaultdict

from sqlalchemy import select, func
from sqlalchemy.orm import Session, joinedload

from mfd_dashboard.benchmark_data import load_benchmark_levels
from mfd_dashboard.benchmark_mappings import DEFAULT_BENCHMARK, available_benchmark_names
from mfd_dashboard.db.models import (
    Client,
    Folio,
    PortfolioValuation,
    Scheme,
    SchemeBenchmark,
    Transaction,
    UploadBatch,
)
from mfd_dashboard.ingest.values import normalize_header

# Primary status types for folios
FolioPrimaryStatus = Literal[
    "unmapped",
    "no_valuation",
    "insufficient_history",
    "data_not_available",
    "ahead",
    "behind",
    "in_line",
]

# Availability status (separate from performance)
FolioAvailabilityStatus = Literal[
    "unmapped",
    "no_valuation",
    "insufficient_history",
    "data_not_available",
    "available",
]


def _average(values: list[float | None]) -> float | None:
    present = [float(value) for value in values if value is not None]
    return round(fmean(present), 4) if present else None


def _calculate_benchmark_cagr(
    levels: dict[date, float],
    from_date: date,
    to_date: date,
) -> tuple[float | None, str | None]:
    """Calculate annualized CAGR for a benchmark over a date range.

    Returns (cagr, note) where note explains why CAGR couldn't be calculated if None.
    """
    if not levels:
        return None, "No TRI data available"

    sorted_dates = sorted(levels.keys())
    earliest_date = sorted_dates[0]
    latest_date = sorted_dates[-1]

    # Adjust from_date if it's before earliest available data
    effective_from_date = from_date
    if from_date < earliest_date:
        effective_from_date = earliest_date

    # Adjust to_date if it's after latest available data
    effective_to_date = to_date
    if to_date > latest_date:
        effective_to_date = latest_date

    from_level = None
    for d, v in sorted(levels.items()):
        if d <= effective_from_date:
            from_level = float(v)
        else:
            break

    to_level = None
    for d, v in sorted(levels.items()):
        if d <= effective_to_date:
            to_level = float(v)
        else:
            break

    if from_level is None or to_level is None or from_level == 0:
        if from_level is None:
            return None, f"TRI data starts {earliest_date}; cluster holding period begins {from_date}"
        if to_level is None:
            return None, f"TRI data ends {latest_date}; valuation date {to_date} is after available data"
        return None, "Invalid TRI level (zero)"

    days = (effective_to_date - effective_from_date).days
    if days <= 0:
        return None, "Invalid date range for CAGR calculation"
    years = days / 365.25

    try:
        cagr = ((to_level / from_level) ** (1.0 / years) - 1) * 100
        return round(cagr, 2), None
    except (OverflowError, ZeroDivisionError):
        return None, "CAGR calculation overflow or division by zero"


def _classify_folio(
    folio: Folio,
    valuation: PortfolioValuation | None,
    benchmark_levels: dict[str, dict[date, float]],
    valuation_date: date,
) -> tuple[FolioAvailabilityStatus, str | None, float | None, str | None, str | None, str | None]:
    """
    Classify a folio into exactly one availability status.
    
    Returns:
        (availability_status, benchmark_return, benchmark_difference, comparison_note, comparison_method, holding_period_source)
    """
    scheme = folio.scheme
    client = folio.client
    mapping = scheme.benchmark if scheme else None

    benchmark_name = mapping.benchmark_name if mapping else None
    normalized_benchmark = normalize_header(benchmark_name) if benchmark_name else None
    mapping_status = mapping.status if mapping else "needs_mapping"

    # Get holding period from PortfolioValuation (client-level, correct)
    holding_days = valuation.avg_holding_days if valuation and valuation.avg_holding_days else None

    # Check if folio has any buy/sip/purchase/switch_in transactions
    buy_transactions = [t for t in folio.transactions if t.transaction_type in ("buy", "switch_in", "purchase", "sip")]

    # 1. UNMAPPED
    if not mapping or not benchmark_name or benchmark_name == DEFAULT_BENCHMARK or mapping_status == "needs_mapping":
        return "unmapped", None, None, "No benchmark mapping", None, None

    # 2. NO VALUATION
    if not folio.client_id or not valuation:
        return "no_valuation", None, None, "No client PortfolioValuation", None, None

    # 3. INSUFFICIENT HISTORY
    # - No usable transaction history
    # - OR holding period cannot be determined
    if not folio.transactions:
        return "insufficient_history", None, None, "No transaction history", None, None
    if not any(t.transaction_type in ("buy", "switch_in", "purchase", "sip") for t in folio.transactions):
        return "insufficient_history", None, None, "No purchase/SIP/switch-in transaction", None, None
    if holding_days is None:
        return "insufficient_history", None, None, "Holding period not available", None, None

    # 4. DATA NOT AVAILABLE
    # - Valuation exists, holding period usable
    # - But benchmark has no TRI levels
    # - OR TRI data does not cover required holding period through comparison_end_date
    levels = benchmark_levels.get(normalized_benchmark, {})
    if not levels:
        return "data_not_available", None, None, "No TRI levels for benchmark", None, "valuation"

    sorted_dates = sorted(levels.keys())
    latest_tri_date = sorted_dates[-1]

    # The comparison end date is the earlier of valuation date and latest available TRI date
    # Both client and benchmark returns must be calculated to the same end date
    comparison_end_date = min(valuation_date, latest_tri_date)
    
    folio_end_date = valuation_date
    folio_start_date = folio_end_date - timedelta(days=holding_days)
    
    # TRI coverage check: we need TRI data covering from (comparison_end_date - holding_days) to comparison_end_date
    comparison_start_date = comparison_end_date - timedelta(days=holding_days)
    
    # Check if TRI data covers the required period through comparison_end_date
    if sorted_dates[0] > comparison_start_date or sorted_dates[-1] < comparison_end_date:
        # TRI data doesn't cover the required period through comparison_end_date
        return "data_not_available", None, None, "TRI data does not cover holding period through comparison end date", None, "valuation"

    # TRI covers the required period through comparison_end_date
    from_date = comparison_end_date - timedelta(days=holding_days)
    to_date = comparison_end_date

    # 5. AVAILABLE - calculate benchmark comparison
    cagr, note = _calculate_benchmark_cagr(levels, from_date, to_date)
    if cagr is None:
        return "data_not_available", None, None, note, None, "valuation"

    # Use client's valuation CAGR directly (annualized return from PortfolioValuation)
    # This covers the period: valuation_date - avg_holding_days to valuation_date
    # Benchmark CAGR covers the aligned period: comparison_end_date - holding_days to comparison_end_date
    client_return = float(valuation.cagr) if valuation.cagr is not None else None
    
    if client_return is None:
        return "data_not_available", None, None, "Client return not available", None, "valuation"

    benchmark_return = cagr
    benchmark_difference = round(client_return - cagr, 2)
    comparison_method = "point_to_point"

    if benchmark_difference > 0.5:
        return "available", benchmark_return, benchmark_difference, None, comparison_method, "valuation"
    elif benchmark_difference < -0.5:
        return "available", benchmark_return, benchmark_difference, None, comparison_method, "valuation"
    else:
        return "available", benchmark_return, benchmark_difference, None, comparison_method, "valuation"


def _folio_node(
    folio: Folio,
    valuation: PortfolioValuation | None,
    benchmark_levels: dict[str, dict[date, float]],
    valuation_date: date,
) -> dict[str, Any]:
    """Convert a folio to graph node format with benchmark comparison."""
    scheme = folio.scheme
    client = folio.client
    mapping = scheme.benchmark if scheme else None

    benchmark_name = mapping.benchmark_name if mapping else None
    normalized_benchmark = normalize_header(benchmark_name) if benchmark_name else None
    mapping_status = mapping.status if mapping else "needs_mapping"

    # Get folio value from PortfolioValuation (client-level, we'll proportionally allocate)
    current_value = float(folio.aum) if folio.aum is not None else None

    # Determine holding period from PortfolioValuation (client-level, correct)
    holding_days = valuation.avg_holding_days if valuation and valuation.avg_holding_days else None

    # Compute invested_amount, gross_invested, first_investment_date from transactions
    invested_amount = None
    gross_invested = None
    first_investment_date = None
    if folio.transactions:
        buy_flows = [
            t for t in folio.transactions
            if t.transaction_type in ("purchase", "sip", "switch_in")
            and t.amount is not None
            and t.transaction_date is not None
        ]
        if buy_flows:
            invested_amount = sum(float(t.amount) for t in buy_flows if t.amount is not None and t.amount > 0)
            gross_invested = invested_amount
            first_dates = [t.transaction_date for t in buy_flows if t.transaction_date is not None]
            if first_dates:
                first_investment_date = min(first_dates)

    # Determine primary status and benchmark comparison
    availability_status, benchmark_return, benchmark_difference, comparison_note, comparison_method, holding_period_source = _classify_folio(
        folio, valuation, benchmark_levels, valuation_date
    )

    # Compute missing dates for TRI coverage
    missing_dates = []
    if benchmark_name and normalized_benchmark and benchmark_levels:
        levels = benchmark_levels.get(normalized_benchmark, {})
        if levels and folio.transactions and holding_days:
            comparison_end_date = min(valuation_date, max(levels.keys()))
            comparison_start_date = comparison_end_date - timedelta(days=holding_days)
            available_dates = set(levels.keys())
            for t in folio.transactions:
                if t.transaction_type in ("purchase", "sip", "switch_in") and t.transaction_date:
                    if t.transaction_date not in available_dates:
                        missing_dates.append(t.transaction_date.isoformat())
            if valuation_date not in available_dates:
                missing_dates.append(valuation_date.isoformat())
    missing_dates = sorted(set(missing_dates))

    # Build node with availability status and detailed info
    return {
        "id": f"folio:{folio.id}",
        "folio_id": folio.id,
        "client_id": client.id if client else None,
        "client_name": client.name if client else "Unassigned",
        "folio_number": folio.folio_number,
        "scheme_name": scheme.name if scheme else "Unknown Scheme",
        "benchmark_name": mapping.benchmark_name if mapping else DEFAULT_BENCHMARK,
        "benchmark_status": mapping_status,
        "aum": float(folio.aum) if folio.aum is not None else None,
        "invested_amount": invested_amount,
        "gross_invested": gross_invested,
        "holding_period": holding_days,
        "first_investment_date": first_investment_date.isoformat() if first_investment_date else None,
        "value_date": folio.value_date.isoformat() if folio.value_date else None,
        "absolute_return": float(valuation.absolute_return) if valuation and valuation.absolute_return is not None else None,
        "xirr": float(valuation.cagr) if valuation and valuation.cagr is not None else None,
        "benchmark_return": benchmark_return,
        "benchmark_return_type": "cagr" if benchmark_return is not None else None,
        "benchmark_xirr": None,
        "folio_comparison_return": float(valuation.cagr) if valuation and valuation.cagr is not None else None,
        "benchmark_difference": benchmark_difference,
        "benchmark_comparison_status": availability_status,
        "benchmark_availability_status": availability_status,
        "holding_period_source": holding_period_source,
        "benchmark_comparison_method": comparison_method,
        "benchmark_comparison_note": comparison_note,
        "benchmark_missing_dates": missing_dates,
        "benchmark_missing_date_count": len(missing_dates),
        "performance": (
            "ahead" if availability_status == "available" and benchmark_difference and benchmark_difference > 0.5
            else "behind" if availability_status == "available" and benchmark_difference and benchmark_difference < -0.5
            else "in_line" if availability_status == "available" and benchmark_difference is not None
            else availability_status
        ),
    }


def _cluster_review_state(
    *,
    benchmark_name: str,
    folios: list[dict[str, Any]],
    ahead: int,
    behind: int,
    in_line: int,
    needs_review: int,
    data_not_available: int,
    no_valuation: int,
    insufficient_history: int,
) -> str:
    if not folios:
        return "no_folios"
    if benchmark_name == DEFAULT_BENCHMARK:
        return "needs_mapping"
    if any(f["performance"] == "unmapped" for f in folios):
        return "needs_mapping"
    if any(f["performance"] == "no_valuation" for f in folios):
        return "needs_valuation"
    if any(f["performance"] == "insufficient_history" for f in folios):
        return "insufficient_history"
    if any(f["performance"] == "data_not_available" for f in folios):
        return "data_not_available"
    if ahead + behind + in_line > 0:
        return "ready"
    return "no_comparison"


def get_benchmark_graph(db: Session) -> dict[str, Any]:
    """Return benchmark nuclei and their connected folio nodes.

    Groups folios by their assigned benchmark. Each benchmark becomes one cluster.
    Special clusters for Unmapped, No Valuation, Insufficient History.
    """

    # Load all folios with relationships
    folios = db.scalars(
        select(Folio)
        .options(
            joinedload(Folio.scheme).joinedload(Scheme.benchmark),
            joinedload(Folio.client),
            joinedload(Folio.transactions),
        )
        .order_by(Folio.id)
    ).unique().all()

    # Load all client valuations for returns
    valuations = db.scalars(
        select(PortfolioValuation).where(PortfolioValuation.client_id.is_not(None))
    ).all()
    valuation_by_client = {v.client_id: v for v in valuations if v.client_id is not None}

    # Load benchmark levels for CAGR calculation
    all_levels = load_benchmark_levels(db)

    # Get valuation date
    batch = db.scalars(
        select(UploadBatch).order_by(UploadBatch.confirmed_at.desc()).limit(1)
    ).first()
    valuation_date = batch.report_date if batch else date.today()

    # Group folios by benchmark using the new classification
    clusters_by_benchmark: dict[str, list[dict[str, Any]]] = defaultdict(list)
    unmapped_folios: list[dict[str, Any]] = []
    no_valuation_folios: list[dict[str, Any]] = []
    insufficient_history_folios: list[dict[str, Any]] = []

    for folio in folios:
        scheme = folio.scheme
        mapping = scheme.benchmark if scheme else None

        node = _folio_node(folio, valuation_by_client.get(folio.client_id), all_levels, valuation_date)

        # Route to appropriate cluster based on primary status
        if node["performance"] == "unmapped":
            unmapped_folios.append(node)
        elif node["performance"] == "no_valuation":
            no_valuation_folios.append(node)
        elif node["performance"] == "insufficient_history":
            insufficient_history_folios.append(node)
        else:
            benchmark_name = mapping.benchmark_name if scheme and scheme.benchmark else None
            if benchmark_name and benchmark_name != DEFAULT_BENCHMARK:
                clusters_by_benchmark[benchmark_name].append(node)

    # Get all available benchmark names (from keyword rules / configuration)
    available_benchmarks = available_benchmark_names(db, include_master=False)
    # Remove DEFAULT_BENCHMARK from available if present
    available_benchmarks = [b for b in available_benchmarks if b != DEFAULT_BENCHMARK]

    # Build clusters
    clusters: list[dict[str, Any]] = []

    # Regular benchmark clusters - include ALL configured benchmarks, even empty ones
    for benchmark_name in available_benchmarks:
        folio_nodes = clusters_by_benchmark.get(benchmark_name, [])
        normalized_benchmark = normalize_header(benchmark_name)
        levels = all_levels.get(normalized_benchmark, {})
        level_count = len(levels)

        # Calculate cluster stats
        ahead = sum(1 for f in folio_nodes if f["performance"] == "ahead")
        behind = sum(1 for f in folio_nodes if f["performance"] == "behind")
        in_line = sum(1 for f in folio_nodes if f["performance"] == "in_line")
        data_not_available = sum(1 for f in folio_nodes if f["performance"] == "data_not_available")
        no_valuation = sum(1 for f in folio_nodes if f["performance"] == "no_valuation")
        insufficient_history = sum(1 for f in folio_nodes if f["performance"] == "insufficient_history")

        # Portfolio weight and values
        total_invested = sum(f["invested_amount"] or 0 for f in folio_nodes)
        total_current = sum(f["aum"] or 0 for f in folio_nodes)

        # Calculate average holding days
        holding_days = [f["holding_period"] for f in folio_nodes if f.get("holding_period") is not None]
        avg_holding_days = int(fmean(holding_days)) if holding_days else None

        # Calculate cluster-level benchmark CAGR
        tri_return = None
        tri_return_note = None
        if avg_holding_days is not None:
            from_date = valuation_date - timedelta(days=avg_holding_days)
            tri_return, note = _calculate_benchmark_cagr(levels, from_date, valuation_date)
            if tri_return is None:
                tri_return_note = note or f"Benchmark CAGR unavailable for the last {avg_holding_days} days"
        else:
            tri_return_note = "No holding period data"

        # Client count
        client_ids = set(f["client_id"] for f in folio_nodes if f["client_id"] is not None)
        client_count = len(client_ids)

        # Folio return (using client valuation CAGR as proxy)
        avg_folio_return = _average([f["folio_comparison_return"] for f in folio_nodes if f["folio_comparison_return"] is not None])
        avg_benchmark_return = _average([f["benchmark_return"] for f in folio_nodes if f["benchmark_return"] is not None])

        cluster = {
            "id": f"benchmark:{normalized_benchmark}",
            "name": benchmark_name,
            "normalized_name": normalized_benchmark,
            "level_count": level_count,
            "folios": folio_nodes,
            "stats": {
                "folio_count": len(folio_nodes),
                "client_count": client_count,
                "invested_value": round(total_invested, 2) if total_invested else None,
                "current_value": round(total_current, 2) if total_current else None,
                "portfolio_weight": None,  # Will calculate after all clusters
                "ahead": ahead,
                "behind": behind,
                "in_line": in_line,
                "data_not_available": data_not_available,
                "no_valuation": no_valuation,
                "insufficient_history": insufficient_history,
                "missing_folio_aum": sum(1 for f in folio_nodes if f["aum"] is None),
                "average_difference": _average([f["benchmark_difference"] for f in folio_nodes if f["benchmark_difference"] is not None]),
                "average_folio_return": avg_folio_return,
                "average_benchmark_return": avg_benchmark_return,
                "avg_holding_days": avg_holding_days,
                "benchmark_tri_return": tri_return,
                "benchmark_tri_return_note": tri_return_note,
                "benchmark_return_difference": (
                    round(float(avg_folio_return) - float(tri_return), 2)
                    if tri_return is not None and avg_folio_return is not None
                    else None
                ),
            },
            "review_state": _cluster_review_state(
                benchmark_name=benchmark_name,
                folios=folio_nodes,
                ahead=ahead,
                behind=behind,
                in_line=in_line,
                needs_review=0,
                data_not_available=data_not_available,
                no_valuation=no_valuation,
                insufficient_history=insufficient_history,
            ),
        }
        clusters.append(cluster)

    # No Valuation cluster
    if no_valuation_folios:
        total_invested = sum(f["invested_amount"] or 0 for f in no_valuation_folios)
        total_current = sum(f["aum"] or 0 for f in no_valuation_folios)
        client_ids = set(f["client_id"] for f in no_valuation_folios if f["client_id"] is not None)

        cluster = {
            "id": "benchmark:no_valuation",
            "name": "No Valuation",
            "normalized_name": "no_valuation",
            "level_count": 0,
            "folios": no_valuation_folios,
            "stats": {
                "folio_count": len(no_valuation_folios),
                "client_count": len(client_ids),
                "invested_value": round(total_invested, 2) if total_invested else None,
                "current_value": round(total_current, 2) if total_current else None,
                "portfolio_weight": None,
                "ahead": 0,
                "behind": 0,
                "in_line": 0,
                "data_not_available": 0,
                "no_valuation": len(no_valuation_folios),
                "insufficient_history": 0,
                "missing_folio_aum": sum(1 for f in no_valuation_folios if f["aum"] is None),
                "average_difference": None,
                "average_folio_return": None,
                "average_benchmark_return": None,
                "avg_holding_days": None,
                "benchmark_tri_return": None,
                "benchmark_tri_return_note": "No client PortfolioValuation",
                "benchmark_return_difference": None,
            },
            "review_state": "needs_valuation",
        }
        clusters.append(cluster)

    # Insufficient History cluster
    if insufficient_history_folios:
        total_invested = sum(f["invested_amount"] or 0 for f in insufficient_history_folios)
        total_current = sum(f["aum"] or 0 for f in insufficient_history_folios)
        client_ids = set(f["client_id"] for f in insufficient_history_folios if f["client_id"] is not None)

        cluster = {
            "id": "benchmark:insufficient_history",
            "name": "Insufficient History",
            "normalized_name": "insufficient_history",
            "level_count": 0,
            "folios": insufficient_history_folios,
            "stats": {
                "folio_count": len(insufficient_history_folios),
                "client_count": len(client_ids),
                "invested_value": round(total_invested, 2) if total_invested else None,
                "current_value": round(total_current, 2) if total_current else None,
                "portfolio_weight": None,
                "ahead": 0,
                "behind": 0,
                "in_line": 0,
                "data_not_available": 0,
                "no_valuation": 0,
                "insufficient_history": len(insufficient_history_folios),
                "missing_folio_aum": sum(1 for f in insufficient_history_folios if f["aum"] is None),
                "average_difference": None,
                "average_folio_return": None,
                "average_benchmark_return": None,
                "avg_holding_days": None,
                "benchmark_tri_return": None,
                "benchmark_tri_return_note": "No transaction history or holding period",
                "benchmark_return_difference": None,
            },
            "review_state": "insufficient_history",
        }
        clusters.append(cluster)

    # Unmapped cluster
    if unmapped_folios:
        total_invested = sum(f["invested_amount"] or 0 for f in unmapped_folios)
        total_current = sum(f["aum"] or 0 for f in unmapped_folios)
        client_ids = set(f["client_id"] for f in unmapped_folios if f["client_id"] is not None)

        cluster = {
            "id": f"benchmark:{normalize_header(DEFAULT_BENCHMARK)}",
            "name": DEFAULT_BENCHMARK,
            "normalized_name": normalize_header(DEFAULT_BENCHMARK),
            "level_count": 0,
            "folios": unmapped_folios,
            "stats": {
                "folio_count": len(unmapped_folios),
                "client_count": len(client_ids),
                "invested_value": round(total_invested, 2) if total_invested else None,
                "current_value": round(total_current, 2) if total_current else None,
                "portfolio_weight": None,
                "ahead": 0,
                "behind": 0,
                "in_line": 0,
                "data_not_available": 0,
                "no_valuation": 0,
                "insufficient_history": 0,
                "missing_folio_aum": sum(1 for f in unmapped_folios if f["aum"] is None),
                "average_difference": None,
                "average_folio_return": None,
                "average_benchmark_return": None,
                "avg_holding_days": None,
                "benchmark_tri_return": None,
                "benchmark_tri_return_note": "No benchmark mapping",
                "benchmark_return_difference": None,
            },
            "review_state": "needs_mapping",
        }
        clusters.append(cluster)

    # Calculate portfolio weights
    total_portfolio_value = sum(c["stats"]["current_value"] or 0 for c in clusters)
    for cluster in clusters:
        if total_portfolio_value > 0 and cluster["stats"]["current_value"]:
            cluster["stats"]["portfolio_weight"] = round(
                (cluster["stats"]["current_value"] / total_portfolio_value) * 100, 2
            )

    # Sort clusters: special clusters last, then by folio count desc
    def cluster_sort_key(c: dict[str, Any]) -> tuple:
        is_special = c["id"] in (
            "benchmark:no_valuation",
            "benchmark:insufficient_history",
            f"benchmark:{normalize_header(DEFAULT_BENCHMARK)}",
        )
        return (is_special, -c["stats"]["folio_count"], c["name"].casefold())

    clusters.sort(key=cluster_sort_key)

    # Build reconciliation data (7 primary categories)
    all_folios = [f for c in clusters for f in c["folios"]]
    total_folios = len(folios)
    folios_unmapped = len(unmapped_folios)
    folios_no_valuation = len(no_valuation_folios)
    folios_insufficient_history = len(insufficient_history_folios)
    folios_data_not_available = len([f for f in all_folios if f["performance"] == "data_not_available"])
    folios_ahead = sum(1 for f in all_folios if f["performance"] == "ahead")
    folios_behind = sum(1 for f in all_folios if f["performance"] == "behind")
    folios_in_line = sum(1 for f in all_folios if f["performance"] == "in_line")

    # In Benchmark Clusters is a derived subtotal: data_not_available + ahead + behind + in_line
    folios_in_benchmark_clusters = folios_data_not_available + folios_ahead + folios_behind + folios_in_line

    reconciliation = {
        "total_folios": total_folios,
        "folios_in_benchmark_clusters": folios_in_benchmark_clusters,
        "folios_unmapped": folios_unmapped,
        "folios_no_valuation": folios_no_valuation,
        "folios_insufficient_history": folios_insufficient_history,
        "folios_data_not_available": folios_data_not_available,
        "folios_ahead": folios_ahead,
        "folios_behind": folios_behind,
        "folios_in_line": folios_in_line,
        "reconciles": total_folios == (
            folios_unmapped + folios_no_valuation + folios_insufficient_history + 
            folios_data_not_available + folios_ahead + folios_behind + folios_in_line
        ),
    }

    # Summary statistics
    all_clients = all_folios
    summary = {
        "benchmarks": len([c for c in clusters if c["id"] not in ("benchmark:no_valuation", "benchmark:insufficient_history", f"benchmark:{normalize_header(DEFAULT_BENCHMARK)}")]),
        "folios": len(all_clients),
        "ahead": sum(1 for f in all_clients if f["performance"] == "ahead"),
        "behind": sum(1 for f in all_clients if f["performance"] == "behind"),
        "in_line": sum(1 for f in all_clients if f["performance"] == "in_line"),
        "data_not_available": sum(1 for f in all_clients if f["performance"] == "data_not_available"),
        "no_valuation": sum(1 for f in all_clients if f["performance"] == "no_valuation"),
        "insufficient_history": sum(1 for f in all_clients if f["performance"] == "insufficient_history"),
        "unmapped": sum(1 for f in all_clients if f["performance"] == "unmapped"),
        "missing_folio_aum": sum(1 for f in all_clients if f["aum"] is None),
        "total_invested_value": round(sum(c["stats"]["invested_value"] or 0 for c in clusters), 2),
        "total_current_value": round(total_portfolio_value, 2),
    }

    return {
        "summary": summary,
        "clusters": clusters,
        "reconciliation": reconciliation,
        "meta": {
            "has_data": len(folios) > 0,
            "valuation_date": valuation_date.isoformat() if valuation_date else None,
            "benchmark_data": "Folio-level benchmark grouping with TRI comparison",
            "source": "Scheme benchmark mappings + folio AUM + Portfolio Valuation returns",
        },
    }