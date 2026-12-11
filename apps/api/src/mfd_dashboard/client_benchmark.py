"""Client-level benchmark comparison using Portfolio Valuation data.

This module calculates benchmark comparisons at the client level using
Portfolio Valuation XIRR/CAGR/absolute_return instead of reconstructing
from folio transactions.
"""

from __future__ import annotations

from datetime import date, timedelta
from math import log
from statistics import fmean
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from mfd_dashboard.benchmark_data import load_benchmark_levels
from mfd_dashboard.benchmark_mappings import DEFAULT_BENCHMARK, available_benchmark_names
from mfd_dashboard.db.models import Client, Folio, PortfolioValuation, Scheme, SchemeBenchmark, UploadBatch
from mfd_dashboard.ingest.values import normalize_header

NEEDS_REVIEW_STATUSES = {
    "mapping_missing",
    "mapping_needs_review",
    "levels_missing",
}


def _average(values: list[float | None]) -> float | None:
    present = [float(value) for value in values if value is not None]
    return round(fmean(present), 4) if present else None


def _derive_cagr_from_absolute_return(
    absolute_return: float | None,
    holding_days: int | None,
) -> float | None:
    """Derive CAGR from absolute return percentage and holding period in days.

    CAGR = ((1 + abs_return/100) ** (365.25 / days)) - 1) * 100

    Guards: days > 0, factor > 0.
    """
    if absolute_return is None or holding_days is None or holding_days <= 0:
        return None
    factor = 1.0 + absolute_return / 100.0
    if factor <= 0:
        return None
    try:
        years = holding_days / 365.25
        cagr = (factor ** (1.0 / years) - 1.0) * 100.0
        return round(cagr, 2)
    except (OverflowError, ZeroDivisionError, ValueError):
        return None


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
            return None, f"TRI data starts {earliest_date}; folio holding period begins {from_date}"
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


def _calculate_benchmark_5y_cagr(
    levels: dict[date, float],
    to_date: date,
) -> float | None:
    """Calculate 5-year CAGR for a benchmark ending at to_date."""
    from_date = to_date - timedelta(days=5 * 365)
    result, _ = _calculate_benchmark_cagr(levels, from_date, to_date)
    return result


def _determine_client_benchmark(
    client: Client,
    folios_by_client: dict[int, list],
    scheme_benchmarks: dict[int, SchemeBenchmark],
) -> tuple[str, str, str] | None:
    """Determine the primary benchmark for a client from their folios.

    Returns (benchmark_name, normalized_benchmark_name, mapping_status) or None if no mapping.
    """
    client_folios = folios_by_client.get(client.id, [])
    if not client_folios:
        return None

    benchmark_counts: dict[str, tuple[int, str]] = {}  # benchmark_name -> (count, status)
    for folio in client_folios:
        mapping = scheme_benchmarks.get(folio.scheme_id)
        if mapping and mapping.benchmark_name and mapping.benchmark_name != DEFAULT_BENCHMARK:
            count, status = benchmark_counts.get(mapping.benchmark_name, (0, "needs_review"))
            benchmark_counts[mapping.benchmark_name] = (count + 1, mapping.status)

    if not benchmark_counts:
        return None

    primary_benchmark = max(benchmark_counts.items(), key=lambda x: x[1][0])[0]
    status = benchmark_counts[primary_benchmark][1]
    return primary_benchmark, normalize_header(primary_benchmark), status


def _client_performance(
    client_return: float | None,
    benchmark_return: float | None,
    tolerance: float = 0.5,
) -> str:
    """Classify client performance vs benchmark."""
    if client_return is None or benchmark_return is None:
        return "not_available"
    diff = client_return - benchmark_return
    if diff > tolerance:
        return "ahead"
    if diff < -tolerance:
        return "behind"
    return "in_line"


def get_client_benchmark_comparison(db: Session) -> dict[str, Any]:
    """Build client-level benchmark comparison using Portfolio Valuation data.

    Returns a dict with client comparisons and summary statistics.
    """
    # Load data
    clients = db.scalars(select(Client).order_by(Client.name)).all()

    valuations = db.scalars(
        select(PortfolioValuation).where(PortfolioValuation.client_id.is_not(None))
    ).all()

    folios = db.scalars(
        select(Folio)
        .options(
            joinedload(Folio.scheme).joinedload(Scheme.benchmark)
        )
    ).all()

    scheme_benchmarks = {
        item.scheme_id: item
        for item in db.scalars(select(SchemeBenchmark)).all()
    }

    benchmark_levels = load_benchmark_levels(db)
    valuation_by_client = {v.client_id: v for v in valuations if v.client_id is not None}
    folios_by_client: dict[int, list] = {}
    for folio in folios:
        if folio.client_id is not None:
            folios_by_client.setdefault(folio.client_id, []).append(folio)

    # Get valuation date for benchmark calculation
    batch = db.scalars(
        select(UploadBatch).order_by(UploadBatch.confirmed_at.desc()).limit(1)
    ).first()
    valuation_date = batch.report_date if batch else date.today()

    client_comparisons: list[dict[str, Any]] = []
    summary = {
        "total_clients": 0,
        "clients_with_valuation": 0,
        "ahead": 0,
        "behind": 0,
        "in_line": 0,
        "not_available": 0,
        "needs_review": 0,
    }

    for client in clients:
        summary["total_clients"] += 1
        valuation = valuation_by_client.get(client.id)
        if not valuation:
            continue

        summary["clients_with_valuation"] += 1

        # Get client's primary benchmark
        benchmark_info = _determine_client_benchmark(client, folios_by_client, scheme_benchmarks)
        if not benchmark_info:
            client_comparisons.append({
                "client_id": client.id,
                "client_name": client.name,
                "current_value": float(valuation.current_value) if valuation.current_value else None,
                "purchase_value": float(valuation.purchase_value) if valuation.purchase_value else None,
                "gain": float(valuation.gain) if valuation.gain else None,
                "absolute_return": float(valuation.absolute_return) if valuation.absolute_return else None,
                "cagr": float(valuation.cagr) if valuation.cagr else None,
                "avg_holding_days": valuation.avg_holding_days,
                "xirr": None,
                "benchmark_name": None,
                "benchmark_return": None,
                "benchmark_return_source": None,
                "difference": None,
                "performance": "needs_review",
                "comparison_note": "No reviewed benchmark mapping for client's folios",
            })
            summary["needs_review"] += 1
            continue

        benchmark_name, benchmark_key, mapping_status = benchmark_info
        
        # If mapping is not reviewed, performance is needs_review regardless of levels
        if mapping_status in ("needs_review", "needs_mapping"):
            client_comparisons.append({
                "client_id": client.id,
                "client_name": client.name,
                "current_value": float(valuation.current_value) if valuation.current_value else None,
                "purchase_value": float(valuation.purchase_value) if valuation.purchase_value else None,
                "gain": float(valuation.gain) if valuation.gain else None,
                "absolute_return": float(valuation.absolute_return) if valuation.absolute_return else None,
                "cagr": float(valuation.cagr) if valuation.cagr else None,
                "avg_holding_days": valuation.avg_holding_days,
                "xirr": None,
                "benchmark_name": benchmark_name,
                "benchmark_return": None,
                "benchmark_return_source": None,
                "difference": None,
                "performance": "needs_review",
                "comparison_note": f"Benchmark mapping status: {mapping_status}",
            })
            summary["needs_review"] += 1
            continue

        levels = benchmark_levels.get(benchmark_key, {})

        # Determine client return (prefer CAGR, fallback to absolute_return,
        # derive CAGR from absolute_return when CAGR missing but holding period exists)
        client_return = None
        client_return_source = "valuation_cagr"
        if valuation.cagr is not None:
            client_return = float(valuation.cagr)
            client_return_source = "valuation_cagr"
        elif valuation.absolute_return is not None:
            abs_ret = float(valuation.absolute_return)
            derived = _derive_cagr_from_absolute_return(abs_ret, valuation.avg_holding_days)
            if derived is not None:
                client_return = derived
                client_return_source = "derived_from_absolute_return"
            else:
                # Fallback: use absolute_return directly for comparison
                client_return = abs_ret
                client_return_source = "valuation_absolute_return"

        if client_return is None:
            client_comparisons.append({
                "client_id": client.id,
                "client_name": client.name,
                "current_value": float(valuation.current_value) if valuation.current_value else None,
                "purchase_value": float(valuation.purchase_value) if valuation.purchase_value else None,
                "gain": float(valuation.gain) if valuation.gain else None,
                "absolute_return": float(valuation.absolute_return) if valuation.absolute_return else None,
                "cagr": float(valuation.cagr) if valuation.cagr else None,
                "avg_holding_days": valuation.avg_holding_days,
                "xirr": None,
                "benchmark_name": benchmark_name,
                "benchmark_return": None,
                "benchmark_return_source": None,
                "difference": None,
                "performance": "not_available",
                "comparison_note": "Client return (CAGR/absolute) not available in Portfolio Valuation",
            })
            summary["not_available"] += 1
            continue

        # Calculate benchmark return
        benchmark_return = None
        benchmark_return_source = None

        if valuation.avg_holding_days and valuation.avg_holding_days > 0:
            from_date = valuation_date - timedelta(days=valuation.avg_holding_days)
            benchmark_return, note = _calculate_benchmark_cagr(levels, from_date, valuation_date)
            if benchmark_return is not None:
                benchmark_return_source = f"Benchmark CAGR over {valuation.avg_holding_days} days ({from_date.isoformat()} to {valuation_date.isoformat()})"
            else:
                benchmark_return_source = note or "Benchmark levels missing for holding period"
        else:
            benchmark_return = _calculate_benchmark_5y_cagr(levels, valuation_date)
            if benchmark_return is not None:
                benchmark_return_source = "Benchmark 5-year CAGR"
            else:
                benchmark_return_source = "Benchmark 5-year CAGR unavailable"

        if benchmark_return is None:
            # Mapping is reviewed but TRI data doesn't cover the holding period
            # This is "Data Not Available" not "Needs Review"
            client_comparisons.append({
                "client_id": client.id,
                "client_name": client.name,
                "current_value": float(valuation.current_value) if valuation.current_value else None,
                "purchase_value": float(valuation.purchase_value) if valuation.purchase_value else None,
                "gain": float(valuation.gain) if valuation.gain else None,
                "absolute_return": float(valuation.absolute_return) if valuation.absolute_return else None,
                "cagr": float(valuation.cagr) if valuation.cagr else None,
                "avg_holding_days": valuation.avg_holding_days,
                "xirr": None,
                "benchmark_name": benchmark_name,
                "benchmark_return": None,
                "benchmark_return_source": benchmark_return_source,
                "difference": None,
                "performance": "not_available",
                "comparison_note": benchmark_return_source,
            })
            summary["not_available"] += 1
            continue

        difference = round(client_return - benchmark_return, 2)
        performance = _client_performance(client_return, benchmark_return)

        if performance == "ahead":
            summary["ahead"] += 1
        elif performance == "behind":
            summary["behind"] += 1
        elif performance == "in_line":
            summary["in_line"] += 1
        else:
            summary["not_available"] += 1

        client_comparisons.append({
            "client_id": client.id,
            "client_name": client.name,
            "current_value": float(valuation.current_value) if valuation.current_value else None,
            "purchase_value": float(valuation.purchase_value) if valuation.purchase_value else None,
            "gain": float(valuation.gain) if valuation.gain else None,
            "absolute_return": float(valuation.absolute_return) if valuation.absolute_return else None,
            "cagr": float(valuation.cagr) if valuation.cagr else None,
            "avg_holding_days": valuation.avg_holding_days,
            "xirr": None,
            "benchmark_name": benchmark_name,
            "benchmark_return": benchmark_return,
            "benchmark_return_source": benchmark_return_source,
            "client_return_source": client_return_source,
            "difference": difference,
            "performance": performance,
            "comparison_note": None,
        })

    # Calculate averages
    available_comparisons = [c for c in client_comparisons if c["performance"] in ("ahead", "behind", "in_line")]
    avg_client_return = _average([c["cagr"] if c["cagr"] is not None else c["absolute_return"] for c in available_comparisons])
    avg_benchmark_return = _average([c["benchmark_return"] for c in available_comparisons])
    avg_difference = _average([c["difference"] for c in available_comparisons])

    return {
        "summary": {
            **summary,
            "avg_client_return": avg_client_return,
            "avg_benchmark_return": avg_benchmark_return,
            "avg_difference": avg_difference,
        },
        "clients": client_comparisons,
    }