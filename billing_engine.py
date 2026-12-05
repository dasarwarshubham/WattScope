"""
billing_engine.py
Maharashtra MSEDCL LT-I(B) Residential Billing Engine (MERC Case No. 75 of 2025, FY 2026-27):
- Telescopic progressive slabs:
    1-100 units:   ₹3.96 / kWh
    101-300 units: ₹10.80 / kWh
    301-500 units: ₹15.03 / kWh
    500+ units:    ₹17.53 / kWh
- Separate Wheeling Charge (₹1.60 / kWh)
- Single-Phase (₹130/mo) and Three-Phase (₹435/mo) fixed charges + separate ₹10/mo Municipal Corp supplement
- Slab- and billing-month-configurable Fuel Adjustment Charge (FAC)
- 16% Maharashtra Electricity Duty
- Time-of-Day (ToD) Solar-Hour (09:00-17:00 IST) rebate (-₹0.85 / kWh when enabled)
- Household Baseline Slab Mode (Standalone PC Bill vs. True Marginal Household Impact)
- Month-End Bill Projection & Honest Printed-Bill Reconciliation Helper
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional

from config import TariffProfile, TariffSlab


@dataclass(frozen=True)
class EnergyOnlyBreakdown:
    total_kwh: float
    solar_kwh: float
    energy_charge_inr: float
    wheeling_charge_inr: float
    fac_charge_inr: float
    fixed_charge_inr: float
    municipal_charge_inr: float
    tod_rebate_inr: float
    duty_base_inr: float
    electricity_duty_inr: float
    total_bill_inr: float


@dataclass(frozen=True)
class BillCalculationResult:
    pc_kwh: float
    pc_solar_kwh: float
    household_baseline_kwh: float
    standalone_breakdown: EnergyOnlyBreakdown
    standalone_total_inr: float
    marginal_total_inr: float
    effective_rate_per_kwh_inr: float
    live_burn_rate_per_hour_inr: float


@dataclass(frozen=True)
class ProjectedBillResult:
    current_kwh: float
    projected_kwh: float
    projected_solar_kwh: float
    projected_standalone_inr: float
    projected_marginal_inr: float
    effective_rate_per_kwh_inr: float


@dataclass(frozen=True)
class BillReconciliationResult:
    total_billed_units_kwh: float
    total_bill_amount_inr: float
    pc_measured_kwh: float
    implied_household_baseline_kwh: float
    expected_bill_from_tariff_inr: float
    unexplained_variance_inr: float
    explanation: str


def _compute_slab_energy_and_fac(
    units_kwh: float,
    slabs: List[TariffSlab],
    monthly_fac_overrides: Optional[Dict[int, float]] = None,
) -> tuple[float, float]:
    """
    Calculate progressive telescopic energy charge and slab-wise FAC charge.
    Returns (energy_charge_inr, fac_charge_inr).
    """
    remaining_top = max(0.0, units_kwh)
    if remaining_top <= 0.0:
        return 0.0, 0.0

    sorted_slabs = sorted(slabs, key=lambda s: s.min_kwh)
    energy_inr = 0.0
    fac_inr = 0.0

    for idx, slab in enumerate(sorted_slabs):
        if remaining_top <= slab.min_kwh:
            break
        upper = slab.max_kwh if slab.max_kwh is not None else remaining_top
        slab_units = max(0.0, min(remaining_top, upper) - slab.min_kwh)
        if slab_units <= 0.0:
            continue

        fac_rate = (
            monthly_fac_overrides[idx]
            if (monthly_fac_overrides is not None and idx in monthly_fac_overrides)
            else slab.fac_rate_inr
        )
        energy_inr += slab_units * slab.energy_rate_inr
        fac_inr += slab_units * fac_rate

    return energy_inr, fac_inr


def calculate_meter_bill(
    total_kwh: float,
    solar_kwh: float,
    profile: TariffProfile,
    include_fixed: bool = True,
    prorate_fixed_days: float = 1.0,
    monthly_fac_overrides: Optional[Dict[int, float]] = None,
) -> EnergyOnlyBreakdown:
    """
    Compute complete MSEDCL LT-I(B) bill breakdown for a given meter consumption.
    """
    billed_kwh = max(0.0, total_kwh)
    billed_solar_kwh = max(0.0, min(billed_kwh, solar_kwh))

    energy_inr, fac_inr = _compute_slab_energy_and_fac(
        units_kwh=billed_kwh,
        slabs=profile.slabs,
        monthly_fac_overrides=monthly_fac_overrides,
    )
    wheeling_inr = billed_kwh * profile.wheeling_charge_per_kwh

    if include_fixed and profile.include_fixed_charge:
        base_fixed = (
            profile.fixed_charge_three_phase_inr
            if profile.phase_type == "THREE_PHASE"
            else profile.fixed_charge_single_phase_inr
        )
        fixed_inr = base_fixed * max(0.0, prorate_fixed_days)
    else:
        fixed_inr = 0.0

    if include_fixed and profile.include_municipal_supplement:
        municipal_inr = profile.municipal_corp_supplement_inr * max(0.0, prorate_fixed_days)
    else:
        municipal_inr = 0.0

    tod_rebate_inr = (
        billed_solar_kwh * profile.tod_solar_rebate_per_kwh
        if profile.tod_solar_rebate_enabled
        else 0.0
    )

    # Energy + wheeling + FAC reduced by ToD rebate (floored at 0) before fixed charges
    net_variable_inr = max(0.0, energy_inr + wheeling_inr + fac_inr - tod_rebate_inr)
    duty_base_inr = fixed_inr + municipal_inr + net_variable_inr
    duty_inr = duty_base_inr * (profile.electricity_duty_pct / 100.0)
    total_inr = duty_base_inr + duty_inr

    return EnergyOnlyBreakdown(
        total_kwh=round(billed_kwh, 4),
        solar_kwh=round(billed_solar_kwh, 4),
        energy_charge_inr=round(energy_inr, 2),
        wheeling_charge_inr=round(wheeling_inr, 2),
        fac_charge_inr=round(fac_inr, 2),
        fixed_charge_inr=round(fixed_inr, 2),
        municipal_charge_inr=round(municipal_inr, 2),
        tod_rebate_inr=round(tod_rebate_inr, 2),
        duty_base_inr=round(duty_base_inr, 2),
        electricity_duty_inr=round(duty_inr, 2),
        total_bill_inr=round(total_inr, 2),
    )


def calculate_maharashtra_bill(
    pc_kwh: float,
    pc_solar_kwh: float,
    profile: TariffProfile,
    current_wall_watts: float = 0.0,
    prorate_fixed_days: float = 1.0,
    monthly_fac_overrides: Optional[Dict[int, float]] = None,
) -> BillCalculationResult:
    """
    Calculate both Standalone PC Bill and True Marginal Household Bill Impact
    when household_baseline_kwh > 0.
    """
    safe_pc_kwh = max(0.0, pc_kwh)
    safe_solar_kwh = max(0.0, min(safe_pc_kwh, pc_solar_kwh))
    baseline_kwh = max(0.0, profile.household_baseline_kwh)

    standalone = calculate_meter_bill(
        total_kwh=safe_pc_kwh,
        solar_kwh=safe_solar_kwh,
        profile=profile,
        include_fixed=True,
        prorate_fixed_days=prorate_fixed_days,
        monthly_fac_overrides=monthly_fac_overrides,
    )

    if baseline_kwh > 0.0:
        # Marginal household cost excludes fixed charges (already paid by household baseline)
        bill_with_pc = calculate_meter_bill(
            total_kwh=baseline_kwh + safe_pc_kwh,
            solar_kwh=safe_solar_kwh,
            profile=profile,
            include_fixed=False,
            prorate_fixed_days=0.0,
            monthly_fac_overrides=monthly_fac_overrides,
        )
        bill_without_pc = calculate_meter_bill(
            total_kwh=baseline_kwh,
            solar_kwh=0.0,
            profile=profile,
            include_fixed=False,
            prorate_fixed_days=0.0,
            monthly_fac_overrides=monthly_fac_overrides,
        )
        marginal_total = max(0.0, bill_with_pc.total_bill_inr - bill_without_pc.total_bill_inr)
    else:
        marginal_total = standalone.total_bill_inr

    # Effective per-kWh rate for per-app cost allocation and live ₹/hr burn rate
    if safe_pc_kwh > 1e-6:
        effective_rate = (
            marginal_total / safe_pc_kwh
            if baseline_kwh > 0.0
            else standalone.total_bill_inr / safe_pc_kwh
        )
    else:
        # Instantaneous marginal rate at baseline_kwh when 0 kWh recorded so far
        probe = calculate_meter_bill(
            total_kwh=baseline_kwh + 1.0,
            solar_kwh=0.0,
            profile=profile,
            include_fixed=False,
            prorate_fixed_days=0.0,
            monthly_fac_overrides=monthly_fac_overrides,
        )
        base_probe = calculate_meter_bill(
            total_kwh=baseline_kwh,
            solar_kwh=0.0,
            profile=profile,
            include_fixed=False,
            prorate_fixed_days=0.0,
            monthly_fac_overrides=monthly_fac_overrides,
        )
        effective_rate = max(0.0, probe.total_bill_inr - base_probe.total_bill_inr)

    live_burn_hr = (max(0.0, current_wall_watts) / 1000.0) * effective_rate

    return BillCalculationResult(
        pc_kwh=round(safe_pc_kwh, 4),
        pc_solar_kwh=round(safe_solar_kwh, 4),
        household_baseline_kwh=round(baseline_kwh, 2),
        standalone_breakdown=standalone,
        standalone_total_inr=round(standalone.total_bill_inr, 2),
        marginal_total_inr=round(marginal_total, 2),
        effective_rate_per_kwh_inr=round(effective_rate, 2),
        live_burn_rate_per_hour_inr=round(live_burn_hr, 2),
    )


def project_month_end_bill(
    cycle_kwh: float,
    cycle_solar_kwh: float,
    elapsed_days: float,
    total_cycle_days: int,
    profile: TariffProfile,
    monthly_fac_overrides: Optional[Dict[int, float]] = None,
) -> ProjectedBillResult:
    """Project end-of-billing-cycle kWh and ₹ cost from current cycle run rate."""
    safe_elapsed = max(1.0 / 24.0, elapsed_days)
    scale = max(1.0, float(total_cycle_days) / safe_elapsed)
    proj_kwh = max(0.0, cycle_kwh) * scale
    proj_solar = max(0.0, cycle_solar_kwh) * scale

    proj_bill = calculate_maharashtra_bill(
        pc_kwh=proj_kwh,
        pc_solar_kwh=proj_solar,
        profile=profile,
        prorate_fixed_days=1.0,
        monthly_fac_overrides=monthly_fac_overrides,
    )
    return ProjectedBillResult(
        current_kwh=round(cycle_kwh, 3),
        projected_kwh=round(proj_kwh, 2),
        projected_solar_kwh=round(proj_solar, 2),
        projected_standalone_inr=proj_bill.standalone_total_inr,
        projected_marginal_inr=proj_bill.marginal_total_inr,
        effective_rate_per_kwh_inr=proj_bill.effective_rate_per_kwh_inr,
    )


def reconcile_with_printed_bill(
    total_billed_units_kwh: float,
    total_bill_amount_inr: float,
    profile: TariffProfile,
    pc_measured_kwh: float = 0.0,
    printed_fac_inr: Optional[float] = None,
) -> BillReconciliationResult:
    """
    Reconcile actual printed MSEDCL bill line items against configured tariff rates.
    Solves for implied household baseline units (Total Units - PC Units) and reports
    any remaining variance transparently without claiming to derive exact FAC from a
    single total bill amount alone.
    """
    units = max(0.0, total_billed_units_kwh)
    actual_inr = max(0.0, total_bill_amount_inr)
    pc_units = max(0.0, min(units, pc_measured_kwh))
    implied_baseline = round(max(0.0, units - pc_units), 2)

    base_calc = calculate_meter_bill(
        total_kwh=units,
        solar_kwh=0.0,
        profile=profile,
        include_fixed=True,
        prorate_fixed_days=1.0,
    )
    expected_inr = base_calc.total_bill_inr
    if printed_fac_inr is not None and printed_fac_inr > 0.0:
        # Add printed FAC plus 16% electricity duty on FAC when FAC wasn't in slabs
        fac_with_duty = printed_fac_inr * (1.0 + profile.electricity_duty_pct / 100.0)
        expected_inr = round(expected_inr + fac_with_duty, 2)

    variance = round(actual_inr - expected_inr, 2)

    if printed_fac_inr is not None:
        explanation = (
            f"Implied non-PC household baseline is {implied_baseline:.1f} kWh. "
            f"With your entered FAC line item (₹{printed_fac_inr:.2f} + duty), remaining "
            f"variance is ₹{variance:+.2f} (from ToD rebates, arrears, or rounding)."
        )
    else:
        explanation = (
            f"Implied non-PC household baseline is {implied_baseline:.1f} kWh. "
            f"Remaining variance of ₹{variance:+.2f} reflects unentered Fuel Adjustment "
            f"Charge (FAC), ToD solar credits, or prior bill adjustments—enter the FAC line "
            f"item from your bill for closer alignment."
        )

    return BillReconciliationResult(
        total_billed_units_kwh=round(units, 2),
        total_bill_amount_inr=round(actual_inr, 2),
        pc_measured_kwh=round(pc_units, 2),
        implied_household_baseline_kwh=implied_baseline,
        expected_bill_from_tariff_inr=expected_inr,
        unexplained_variance_inr=variance,
        explanation=explanation,
    )