"""Daily Final Assembly and SMT maintenance performance dashboard."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
import json
import re

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from database import daily_repository, ftf_repository
from database.database import get_app_settings, read_df
from database.page_access import page_operation_access
from ingestion.daily_reports import (
    DEPARTMENTS,
    assign_shift,
    reporting_date,
    save_daily_actions,
)
from reporting.daily_dashboard_pdf import DailyDashboardPdf, build_daily_dashboard_pdf
from kpi.daily_change_analysis import classify_work_orders
from kpi.recurring_failures import build_recurring_watchlist
from kpi.reactive_failure_intelligence import (
    DEFAULT_RULES, classify_reactive_failures, summarize_reactive_failures, validate_rules,
)

NO_MATCH = "No matching maintenance activity found for this period."


def _norm(value) -> str:
    return " ".join(str(value or "").strip().casefold().split())


def _percent_average(rows: pd.DataFrame, column: str) -> tuple[float | None, str]:
    valid = rows[rows[column].notna()]
    if valid.empty:
        return None, "Not available"
    planned = (pd.to_numeric(valid["planned_hours"], errors="coerce") if "planned_hours" in valid
               else pd.Series(index=valid.index, dtype="float64"))
    values = pd.to_numeric(valid[column], errors="coerce")
    if planned.notna().all() and (planned > 0).all():
        return float((values * planned).sum() / planned.sum()), "Weighted by planned operating hours"
    return float(values.mean()), "Simple average; planned operating time unavailable"


def _line_metrics(
    metrics: pd.DataFrame,
    downtime: pd.DataFrame,
    mappings: pd.DataFrame,
    shift: str = "All shifts",
) -> pd.DataFrame:
    columns = ["line_name", "parent_asset", "availability_pct", "planned_hours",
               "unplanned_downtime_hours", "oee_pct", "performance_pct", "fld_ftt_pct", "availability_basis"]
    if metrics.empty:
        return pd.DataFrame(columns=columns)
    selected = metrics.copy()
    if shift != "All shifts":
        if not selected["shift"].fillna("").astype(str).str.strip().ne("").any():
            return pd.DataFrame(columns=columns)
        selected = selected[selected["shift"].fillna("").astype(str).str.strip() == shift]
    included = mappings.copy()
    if not included.empty:
        included = included[included["included"].fillna(False).astype(bool)]
    map_rows = {}
    if not included.empty:
        for line, rows in included.groupby(included["fld_line_name"].map(_norm)):
            map_rows[line] = rows[["parent_asset"]].drop_duplicates()["parent_asset"].tolist()

    downtime_by_line = {}
    selected_downtime = downtime
    if shift != "All shifts":
        if not selected_downtime.empty and selected_downtime["shift"].fillna("").astype(str).str.strip().ne("").any():
            selected_downtime = selected_downtime[
                selected_downtime["shift"].fillna("").astype(str).str.strip() == shift
            ]
        else:
            selected_downtime = selected_downtime.iloc[0:0]
    if not selected_downtime.empty:
        for line, group in selected_downtime.groupby(selected_downtime["line_name"].map(_norm)):
            downtime_by_line[line] = pd.to_numeric(group["duration_hours"], errors="coerce").sum(min_count=1)

    result = []
    for line, group in selected.groupby(selected["line_name"].map(_norm), sort=False):
        display_line = str(group["line_name"].iloc[0])
        availability, basis = _percent_average(group, "availability_pct")
        # Prefer the independent downtime table; use a line-level total only when that table has no row.
        if line in downtime_by_line:
            downtime_value = downtime_by_line[line]
        elif group["unplanned_downtime_hours"].notna().any():
            downtime_value = pd.to_numeric(group["unplanned_downtime_hours"], errors="coerce").sum(min_count=1)
        elif not selected_downtime.empty:
            # The downtime table lists only lines with events, so a line absent from it had none.
            downtime_value = 0.0
        else:
            downtime_value = None
        assets = map_rows.get(line) or [""]
        result.extend({
            "line_name": display_line,
            "parent_asset": parent or f"Unmapped: {display_line}",
            "availability_pct": availability,
            "planned_hours": pd.to_numeric(group["planned_hours"], errors="coerce").sum(min_count=1),
            "unplanned_downtime_hours": downtime_value,
            "oee_pct": _percent_average(group, "oee_pct")[0],
            "performance_pct": _percent_average(group, "performance_pct")[0],
            "fld_ftt_pct": _percent_average(group, "fld_ftt_pct")[0],
            "availability_basis": basis,
        } for parent in assets)
    return pd.DataFrame(result, columns=columns)


def _add_reporting_fields(
    frame: pd.DataFrame,
    timestamp_column: str,
    day_start: str,
    windows: dict,
) -> pd.DataFrame:
    result = frame.copy()
    if result.empty:
        result["report_date"] = pd.Series(dtype="object")
        result["shift"] = pd.Series(dtype="object")
        return result
    timestamps = pd.to_datetime(result[timestamp_column], errors="coerce")
    result["report_date"] = timestamps.map(
        lambda value: reporting_date(value.to_pydatetime(), day_start) if pd.notna(value) else None
    )
    result["shift"] = timestamps.map(
        lambda value: assign_shift(value.to_pydatetime(), windows)
        if pd.notna(value) and value.time() != time(0, 0) else None
    )
    return result


def _mapped_rows(mappings: pd.DataFrame, asset: str) -> pd.DataFrame:
    if mappings.empty:
        return mappings
    return mappings[
        mappings["included"].fillna(False).astype(bool)
        & (mappings["parent_asset"].map(_norm) == _norm(asset))
    ]


def _mapped_aliases(mappings: pd.DataFrame, asset: str) -> set[str]:
    """Normalized FLD line names mapped to a parent asset."""
    return {_norm(row["fld_line_name"]) for _, row in _mapped_rows(mappings, asset).iterrows()}


def _text(value) -> str:
    return "" if value is None or pd.isna(value) else str(value)


def _area_key(value) -> str:
    return "".join(char for char in _text(value).casefold() if char.isalnum())


def _mapped_area_keys(mappings: pd.DataFrame, asset: str) -> set[str]:
    """Ignition AreaName values mapped to a parent asset, from its Aliases field."""
    keys = set()
    for _, row in _mapped_rows(mappings, asset).iterrows():
        keys.update(_area_key(value) for value in _text(row.get("aliases")).replace("\n", ",").split(","))
    keys.discard("")
    return keys


def _asset_activity(
    asset: str,
    mappings: pd.DataFrame,
    work_orders: pd.DataFrame,
    calls: pd.DataFrame,
    downtime: pd.DataFrame,
) -> tuple[str, pd.DataFrame, pd.DataFrame]:
    lines = _mapped_aliases(mappings, asset)
    orders = work_orders[work_orders["parent_asset"].map(_norm) == _norm(asset)].copy()
    ignition = calls[calls["area_name"].map(_area_key).isin(_mapped_area_keys(mappings, asset))].copy()
    pieces = []
    if not orders.empty:
        unique_wo = orders["wo"].nunique()
        pieces.append(f"Fiix records: {unique_wo} unique work order(s)")
        notes = []
        for _, row in orders.iterrows():
            text = " — ".join(str(value).strip() for value in (
                row.get("task_description"), row.get("completion_notes")
            ) if pd.notna(value) and str(value).strip())
            if text and text not in notes:
                notes.append(text)
        if notes:
            pieces.append("Notes: " + "; ".join(notes[:3]))
        elif unique_wo:
            pieces.append("Further review needed: no readable task or completion notes.")
        sub_assets = sorted(set(orders["sub_asset"].dropna().astype(str)) - {""})
        if sub_assets:
            pieces.append("Fiix sub-assets: " + ", ".join(sub_assets[:5]))
        order_status = orders.get("status", pd.Series("", index=orders.index))
        normalized_status = order_status.fillna("").astype(str).str.strip().str.casefold()
        open_orders = orders[normalized_status.ne("") & ~normalized_status.isin(
            {"closed", "complete", "completed", "cancelled", "canceled"})]
        if not open_orders.empty:
            statuses = sorted(set(open_orders["status"].dropna().astype(str)) - {""})
            pieces.append(f"Non-closed Fiix status recorded: {', '.join(statuses) or 'blank'}")
    if not ignition.empty:
        pieces.append(f"Ignition records: {ignition['record_id'].nunique()} matched call(s) by configured asset name")
        descriptions = [str(value).strip() for value in ignition["event_description"].dropna().unique()
                        if str(value).strip()]
        if descriptions:
            pieces.append("Call notes: " + "; ".join(descriptions[:3]))
    if pieces and not downtime.empty:
        mapped_lines = {name for name in lines}
        line_downtime = downtime[downtime["line_name"].map(_norm).isin(mapped_lines)]
        stations = sorted(set(line_downtime["station"].dropna().astype(str)) - {""})
        if stations:
            pieces.append("FLD stations reported: " + ", ".join(stations[:5]))
    if not pieces:
        return NO_MATCH, orders, ignition
    summary = " · ".join(pieces)
    return (summary[:397] + "..." if len(summary) > 400 else summary), orders, ignition


def _work_order_category(value: str, reactive_prefixes: list[str], pm_terms: list[str]) -> str:
    text = str(value or "").casefold().strip()
    if any(text.startswith(prefix.casefold()) for prefix in reactive_prefixes if prefix):
        return "Reactive"
    if any(term.casefold() in text for term in pm_terms if term):
        return "PM"
    return "Other"


def _is_designated(value: str, reactive_prefixes: list[str], pm_terms: list[str]) -> bool:
    return (_work_order_category(value, reactive_prefixes, pm_terms) != "Other"
            or _chart_category(value) != "Other")


def _four_week_table(
    metrics: pd.DataFrame,
    downtime: pd.DataFrame,
    work_orders: pd.DataFrame,
    calls: pd.DataFrame,
    coverage: dict[str, set[date]],
    end_date: date,
) -> tuple[pd.DataFrame, dict[str, tuple[float | None, int]]]:
    start_date = end_date - timedelta(days=27)
    days = [start_date + timedelta(days=index) for index in range(28)]
    measures: dict[str, list[float | None]] = {
        "Availability (%)": [],
        "Unplanned downtime (h)": [],
        "Reactive work orders": [],
        "Completed PM work orders": [],
        "Maintenance calls": [],
        "Reactive technician labor (h)": [],
        "Average acknowledgment (min)": [],
        "Average response (min)": [],
        "Average repair (min)": [],
        "Average call duration (min)": [],
    }
    duration_counts = {
        name: [] for name in (
            "Average acknowledgment (min)",
            "Average response (min)",
            "Average repair (min)",
            "Average call duration (min)",
        )
    }
    for day in days:
        day_metrics = metrics[metrics["report_date"].dt.date == day] if not metrics.empty else metrics
        availability, _ = _percent_average(day_metrics, "availability_pct") if not day_metrics.empty else (None, "")
        measures["Availability (%)"].append(availability)

        day_downtime = downtime[downtime["report_date"].dt.date == day] if not downtime.empty else downtime
        metric_downtime = day_metrics["unplanned_downtime_hours"].dropna() if not day_metrics.empty else pd.Series(dtype=float)
        if not day_downtime.empty:
            downtime_value = pd.to_numeric(day_downtime["duration_hours"], errors="coerce").sum(min_count=1)
        elif not metric_downtime.empty:
            downtime_value = pd.to_numeric(metric_downtime, errors="coerce").sum(min_count=1)
        else:
            downtime_value = None
        measures["Unplanned downtime (h)"].append(float(downtime_value) if pd.notna(downtime_value) else None)

        day_orders = work_orders[work_orders["report_date"] == day] if not work_orders.empty else work_orders
        reactive = day_orders[day_orders["category"] == "Reactive"]
        pm = day_orders[day_orders["category"] == "PM"]
        fiix_covered = day in coverage.get("fiix", set())
        if fiix_covered or not reactive.empty:
            measures["Reactive work orders"].append(int(reactive["wo"].nunique()))
        else:
            measures["Reactive work orders"].append(None)
        if fiix_covered or not pm.empty:
            measures["Completed PM work orders"].append(int(pm["wo"].nunique()))
        else:
            measures["Completed PM work orders"].append(None)
        labor = (
            0.0 if reactive.empty and fiix_covered else
            float(reactive["time_spent_hours"].sum(min_count=1))
            if reactive["time_spent_hours"].notna().any() else None
        )
        measures["Reactive technician labor (h)"].append(labor)

        day_calls = calls[calls["report_date"] == day] if not calls.empty else calls
        ignition_covered = day in coverage.get("ignition", set())
        if ignition_covered or not day_calls.empty:
            measures["Maintenance calls"].append(int(day_calls["record_id"].nunique()))
        else:
            measures["Maintenance calls"].append(None)
        for name, column in (
            ("Average acknowledgment (min)", "ack_duration_min"),
            ("Average response (min)", "response_duration_min"),
            ("Average repair (min)", "repair_duration_min"),
            ("Average call duration (min)", "call_duration_min"),
        ):
            vals = pd.to_numeric(day_calls[column], errors="coerce").dropna() if not day_calls.empty else pd.Series(dtype=float)
            measures[name].append(float(vals.mean()) if not vals.empty else None)
            duration_counts[name].append(len(vals))

    planned_by_day = []
    for day in days:
        day_rows = metrics[metrics["report_date"].dt.date == day] if not metrics.empty else metrics
        valid_rows = day_rows[day_rows["availability_pct"].notna()] if not day_rows.empty else day_rows
        planned = pd.to_numeric(valid_rows["planned_hours"], errors="coerce") if not valid_rows.empty else pd.Series(
            dtype="float64")
        planned_by_day.append(
            float(planned.sum()) if not planned.empty and planned.notna().all() and (planned > 0).all() else None
        )
    table = pd.DataFrame({
        "date": days,
        "availability_planned_hours": planned_by_day,
        **measures,
        **{f"{name} call count": counts for name, counts in duration_counts.items()},
    })
    summary = {}
    for name, values in measures.items():
        valid = [float(value) for value in values if value is not None and pd.notna(value)]
        if not valid:
            summary[name] = (None, 0)
        elif name == "Availability (%)":
            available_rows = table[table[name].notna()]
            planned = pd.to_numeric(available_rows["availability_planned_hours"], errors="coerce")
            if planned.notna().all() and (planned > 0).all():
                summary[name] = (
                    float((available_rows[name] * planned).sum() / planned.sum()), len(valid))
            else:
                summary[name] = (sum(valid) / len(valid), len(valid))
        elif name.startswith("Average "):
            source_column = {
                "Average acknowledgment (min)": "ack_duration_min",
                "Average response (min)": "response_duration_min",
                "Average repair (min)": "repair_duration_min",
                "Average call duration (min)": "call_duration_min",
            }[name]
            duration_values = pd.to_numeric(calls[source_column], errors="coerce").dropna() if not calls.empty else pd.Series(
                dtype="float64")
            duration_days = calls.loc[
                pd.to_numeric(calls[source_column], errors="coerce").notna(), "report_date"
            ].nunique() if not calls.empty else 0
            summary[name] = (
                float(duration_values.mean()) if not duration_values.empty else None,
                int(duration_days),
            )
        else:
            summary[name] = (sum(valid) / len(valid), len(valid))

    week_labels = []
    week_starts = [start_date + timedelta(days=7 * index) for index in range(4)]
    for index, week_start in enumerate(week_starts, start=1):
        week_end = min(week_start + timedelta(days=6), end_date)
        week_labels.append(f"Week {index} · {week_start:%b %d}–{week_end:%b %d}")
    table.attrs["week_starts"] = week_starts
    table.attrs["week_labels"] = week_labels
    table.attrs["measure_names"] = list(measures)
    return table, summary


def _weekly_view(table: pd.DataFrame) -> pd.DataFrame:
    weekly = []
    for index, start in enumerate(table.attrs["week_starts"]):
        rows = table[(table["date"] >= start) & (table["date"] < start + timedelta(days=7))]
        item = {"Week": table.attrs["week_labels"][index]}
        for column in table.attrs["measure_names"]:
            values = pd.to_numeric(rows[column], errors="coerce").dropna()
            if values.empty:
                item[column] = None
            elif column == "Availability (%)":
                available_rows = rows[rows[column].notna()]
                planned = pd.to_numeric(available_rows["availability_planned_hours"], errors="coerce")
                if planned.notna().all() and (planned > 0).all():
                    item[column] = float((available_rows[column] * planned).sum() / planned.sum())
                else:
                    item[column] = float(values.mean())
            elif column.startswith("Average "):
                counts = pd.to_numeric(rows[f"{column} call count"], errors="coerce").fillna(0)
                valid_rows = rows[rows[column].notna() & (counts > 0)]
                weights = pd.to_numeric(valid_rows[f"{column} call count"], errors="coerce")
                item[column] = float((valid_rows[column] * weights).sum() / weights.sum()) \
                    if not valid_rows.empty and weights.sum() > 0 else None
            else:
                item[column] = float(values.sum())
        weekly.append(item)
    return pd.DataFrame(weekly)


def _source_coverage(history: pd.DataFrame, start: date, end: date) -> dict[str, set[date]]:
    coverage = {source: set() for source in ("fld", "fiix", "ignition")}
    if history.empty:
        return coverage
    current = history[history["status"] == "success"]
    for _, row in current.iterrows():
        first = row.get("period_start") if pd.notna(row.get("period_start")) else row.get("report_date")
        last = row.get("period_end") if pd.notna(row.get("period_end")) else row.get("report_date")
        if row["source"] not in coverage or pd.isna(first) or pd.isna(last):
            continue
        day = max(first.date(), start)
        while day <= min(last.date(), end):
            coverage[row["source"]].add(day)
            day += timedelta(days=1)
    return coverage


def _latest_source_rows(history: pd.DataFrame) -> pd.DataFrame:
    if history.empty:
        return pd.DataFrame()
    current = history[history["status"] != "superseded"]
    return current.sort_values("imported_at").groupby("source", as_index=False).tail(1)


IMPACT_WINDOW_DAYS = 14
TREND_WINDOW_DAYS = 28
ASSET_TREND_COLUMNS = [
    "Parent asset", "Availability (%)", "Unplanned downtime (h)", "Reactive work orders",
    "Completed PM work orders", "Reactive labor (h)", "Maintenance calls", "FLD days", "Actions in period",
]
# Trend rule per metric: +1 if higher is better, -1 if lower is better; changes within the tolerance are "no change".
ASSET_TREND_RULES = {
    "Availability (%)": (1, 0.5),
    "Unplanned downtime (h)": (-1, 0.5),
    "Reactive work orders": (-1, 0),
    "Completed PM work orders": (1, 0),
    "Reactive labor (h)": (-1, 0.5),
    "Maintenance calls": (-1, 0),
}
TREND_CELL_STYLES = {
    "green": "background-color: #bbf7d0",
    "yellow": "background-color: #fef08a",
    "red": "background-color: #fecaca",
}


def _filter_shift(frame: pd.DataFrame, shift: str, column: str = "shift") -> pd.DataFrame:
    if shift == "All shifts" or frame.empty:
        return frame
    values = frame[column].fillna("").astype(str).str.strip()
    if not values.ne("").any():
        return frame.iloc[0:0]
    return frame[values == shift]


def _in_window(frame: pd.DataFrame, column: str, start: date, end: date) -> pd.DataFrame:
    if frame.empty:
        return frame
    dates = pd.to_datetime(frame[column], errors="coerce").dt.date
    return frame[dates.map(lambda value: pd.notna(value) and start <= value <= end)].copy()


def _number(value) -> float | None:
    return float(value) if value is not None and pd.notna(value) else None


def _per_day(total: float | None, days: int) -> float | None:
    return total / days if total is not None and days else None


def _change(after: float | None, before: float | None) -> float | None:
    return after - before if after is not None and before is not None else None


def _covered_days(coverage: dict[str, set[date]], source: str, start: date, end: date) -> int:
    return sum(1 for day in coverage.get(source, set()) if start <= day <= end)


def _parent_assets(mappings: pd.DataFrame) -> list[str]:
    if mappings.empty:
        return []
    included = mappings[mappings["included"].fillna(False).astype(bool)]
    return sorted(set(included["parent_asset"].dropna().astype(str)))


def _asset_window_measures(
    asset: str,
    mappings: pd.DataFrame,
    metrics: pd.DataFrame,
    downtime: pd.DataFrame,
    orders: pd.DataFrame,
    calls: pd.DataFrame,
    start: date,
    end: date,
) -> dict:
    """Measures for one parent asset over an inclusive date window, using its mapped FLD lines and aliases."""
    lines = _mapped_aliases(mappings, asset)
    fld = _in_window(metrics[metrics["line_name"].map(_norm).isin(lines)], "report_date", start, end)
    fld_downtime = _in_window(downtime[downtime["line_name"].map(_norm).isin(lines)], "report_date", start, end)
    asset_orders = _in_window(orders[orders["parent_asset"].map(_norm) == _norm(asset)], "report_date", start, end)
    asset_calls = _in_window(
        calls[calls["area_name"].map(_area_key).isin(_mapped_area_keys(mappings, asset))], "report_date", start, end)
    downtime_total = None
    if not fld_downtime.empty:
        downtime_total = _number(pd.to_numeric(fld_downtime["duration_hours"], errors="coerce").sum(min_count=1))
    if downtime_total is None and not fld.empty:
        downtime_total = _number(pd.to_numeric(fld["unplanned_downtime_hours"], errors="coerce").sum(min_count=1))
    reactive = asset_orders[asset_orders["category"] == "Reactive"]
    pm = asset_orders[asset_orders["category"] == "PM"]
    return {
        "availability": _percent_average(fld, "availability_pct")[0] if not fld.empty else None,
        "downtime": downtime_total,
        "usable_days": int(pd.to_datetime(fld["report_date"], errors="coerce").dt.date.nunique()) if not fld.empty else 0,
        "reactive": int(reactive["wo"].nunique()),
        "pm": int(pm["wo"].nunique()),
        "labor": _number(pd.to_numeric(reactive["time_spent_hours"], errors="coerce").sum(min_count=1)),
        "calls": int(asset_calls["record_id"].nunique()),
    }


def _asset_trend_table(
    asset_names: list[str],
    mappings: pd.DataFrame,
    metrics: pd.DataFrame,
    downtime: pd.DataFrame,
    orders: pd.DataFrame,
    calls: pd.DataFrame,
    actions: pd.DataFrame,
    start: date,
    end: date,
) -> pd.DataFrame:
    actions_in_period = _in_window(actions, "report_date", start, end) if not actions.empty else actions
    rows = []
    for asset in asset_names:
        measures = _asset_window_measures(asset, mappings, metrics, downtime, orders, calls, start, end)
        action_count = (int((actions_in_period["parent_asset"].map(_norm) == _norm(asset)).sum())
                        if not actions_in_period.empty else 0)
        rows.append({
            "Parent asset": asset,
            "Availability (%)": measures["availability"],
            "Unplanned downtime (h)": measures["downtime"],
            "Reactive work orders": measures["reactive"],
            "Completed PM work orders": measures["pm"],
            "Reactive labor (h)": measures["labor"],
            "Maintenance calls": measures["calls"],
            "FLD days": measures["usable_days"],
            "Actions in period": action_count,
        })
    return pd.DataFrame(rows, columns=ASSET_TREND_COLUMNS)


def _trend_status(current: float | None, previous: float | None, direction: int, tolerance: float) -> str | None:
    if current is None or previous is None:
        return None
    if abs(current - previous) <= tolerance:
        return "yellow"
    return "green" if (current - previous) * direction > 0 else "red"


def _asset_trend_colors(
    asset_names: list[str],
    mappings: pd.DataFrame,
    metrics: pd.DataFrame,
    downtime: pd.DataFrame,
    orders: pd.DataFrame,
    calls: pd.DataFrame,
    start: date,
    end: date,
) -> pd.DataFrame:
    """Compares each parent asset's window with the same-length window before it. Rows match asset_names order."""
    span = (end - start).days + 1
    previous_start, previous_end = start - timedelta(days=span), start - timedelta(days=1)
    rows = []
    for asset in asset_names:
        current = _asset_window_measures(asset, mappings, metrics, downtime, orders, calls, start, end)
        previous = _asset_window_measures(asset, mappings, metrics, downtime, orders, calls,
                                          previous_start, previous_end)
        has_data = current["usable_days"] > 0 and previous["usable_days"] > 0
        keys = {
            "Availability (%)": "availability",
            "Unplanned downtime (h)": "downtime",
            "Reactive work orders": "reactive",
            "Completed PM work orders": "pm",
            "Reactive labor (h)": "labor",
            "Maintenance calls": "calls",
        }
        row = {}
        for column, key in keys.items():
            direction, tolerance = ASSET_TREND_RULES[column]
            row[column] = _trend_status(current[key], previous[key], direction, tolerance) if has_data else None
        rows.append(row)
    return pd.DataFrame(rows, columns=list(ASSET_TREND_RULES))


def _trend_style_frame(table: pd.DataFrame, colors: pd.DataFrame) -> pd.DataFrame:
    styles = pd.DataFrame("", index=table.index, columns=table.columns)
    for column in colors.columns:
        styles[column] = colors[column].map(lambda status: TREND_CELL_STYLES.get(status, ""))
    return styles


def _action_impact_row(
    asset: str,
    action_date: date,
    report_day: date,
    mappings: pd.DataFrame,
    metrics: pd.DataFrame,
    downtime: pd.DataFrame,
    orders: pd.DataFrame,
    calls: pd.DataFrame,
    coverage: dict[str, set[date]],
) -> dict:
    before_start = action_date - timedelta(days=IMPACT_WINDOW_DAYS)
    before_end = action_date - timedelta(days=1)
    after_end = min(action_date + timedelta(days=IMPACT_WINDOW_DAYS - 1), report_day)
    before = _asset_window_measures(asset, mappings, metrics, downtime, orders, calls, before_start, before_end)
    after = _asset_window_measures(asset, mappings, metrics, downtime, orders, calls, action_date, after_end)
    fiix_before = _covered_days(coverage, "fiix", before_start, before_end)
    fiix_after = _covered_days(coverage, "fiix", action_date, after_end)
    ignition_before = _covered_days(coverage, "ignition", before_start, before_end)
    ignition_after = _covered_days(coverage, "ignition", action_date, after_end)
    downtime_before = _per_day(before["downtime"], before["usable_days"])
    downtime_after = _per_day(after["downtime"], after["usable_days"])
    reactive_before = _per_day(before["reactive"], fiix_before)
    reactive_after = _per_day(after["reactive"], fiix_after)
    calls_before = _per_day(before["calls"], ignition_before)
    calls_after = _per_day(after["calls"], ignition_after)
    return {
        "Availability before (%)": before["availability"],
        "Availability after (%)": after["availability"],
        "Availability change (pts)": _change(after["availability"], before["availability"]),
        "Downtime/day before (h)": downtime_before,
        "Downtime/day after (h)": downtime_after,
        "Downtime/day change (h)": _change(downtime_after, downtime_before),
        "Reactive WO/day before": reactive_before,
        "Reactive WO/day after": reactive_after,
        "Reactive WO/day change": _change(reactive_after, reactive_before),
        "Calls/day before": calls_before,
        "Calls/day after": calls_after,
        "FLD days before": before["usable_days"],
        "FLD days after": after["usable_days"],
    }


def _numeric_config(columns) -> dict:
    return {name: st.column_config.NumberColumn(format="%.1f") for name in columns}


SHIFT_NAMES = ["1st", "2nd", "3rd"]
CHART_CATEGORY_COLORS = {
    "Changeover": "#1f5c7a",
    "Consumables": "#e07b39",
    "Engineering": "#2d6a3e",
    "Preventative (PM)": "#1ba3d6",
    "Reactive": "#9b2c8f",
    "Reactive-Controls": "#6aa84f",
    "Reactive-ENG": "#0b4a6b",
    "Reactive-O.E.": "#b5651d",
    "Reactive-Process Checks": "#14532d",
    "Other": "#9ca3af",
}


def _chart_category(value) -> str:
    text = str(value or "").strip()
    return text if text in CHART_CATEGORY_COLORS else "Other"


def _shift_availability_values(metrics: pd.DataFrame, manual: dict[str, float]) -> dict[str, float | None]:
    values: dict[str, float | None] = {}
    for name in SHIFT_NAMES:
        value = None
        if not metrics.empty and "shift" in metrics:
            rows = metrics[metrics["shift"].fillna("").astype(str).str.strip() == name]
            value = _percent_average(rows, "availability_pct")[0] if not rows.empty else None
        if value is None:
            value = manual.get(name)
        values[name] = value
    return values


def _shift_availability_tiles(
    values: dict[str, float | None],
    target: float,
    green_target: float,
    colors: dict[str, str],
) -> None:
    st.markdown("**Availability by shift**")
    for column, name in zip(st.columns(3), SHIFT_NAMES):
        value = values.get(name)
        if value is None:
            background, text = "#6b7280", "Not available"
        else:
            background = (colors["red"] if value < target
                          else colors["yellow"] if value <= green_target else colors["green"])
            text = f"{value:.1f}%"
        column.markdown(
            f"<div style='background:{background};color:white;border-radius:6px;padding:12px;text-align:center'>"
            f"<div style='font-size:0.85rem'>{name} Shift</div>"
            f"<div style='font-size:1.4rem;font-weight:600'>{text}</div></div>",
            unsafe_allow_html=True,
        )


def _concern_scatter(
    lines: pd.DataFrame,
    target: float,
    green_target: float,
    colors: dict[str, str],
) -> go.Figure | None:
    valid = lines[lines["availability_pct"].notna() & lines["unplanned_downtime_hours"].notna()]
    if valid.empty:
        return None
    availability = valid["availability_pct"]
    groups = [
        (f"High concern (<{target:g}%)", availability < target, colors["red"]),
        (f"Watch ({target:g}%–{green_target:g}%)", (availability >= target) & (availability <= green_target),
         colors["yellow"]),
        (f"Stable (>{green_target:g}%)", availability > green_target, colors["green"]),
    ]
    fig = go.Figure()
    for name, mask, color in groups:
        subset = valid[mask]
        if subset.empty:
            continue
        fig.add_trace(go.Scatter(
            x=subset["availability_pct"],
            y=subset["unplanned_downtime_hours"],
            mode="markers+text",
            text=subset["parent_asset"],
            textposition="top center",
            name=name,
            marker={"color": color, "size": 12},
        ))
    fig.update_layout(
        height=380,
        margin={"l": 10, "r": 10, "t": 30, "b": 10},
        legend={"orientation": "h", "y": -0.2},
        xaxis={"title": "Availability (%)", "ticksuffix": "%"},
        yaxis={"title": "Unplanned downtime (h)", "rangemode": "tozero"},
    )
    return fig


def _shift_category_counts(day_orders: pd.DataFrame) -> pd.DataFrame:
    """Unique completed work orders per shift and chart category; empty when no shift-assigned rows remain."""
    frame = day_orders[day_orders["shift"].isin(SHIFT_NAMES)] if not day_orders.empty else day_orders
    if frame.empty:
        return pd.DataFrame()
    frame = frame.assign(chart_category=frame["wo_type"].map(_chart_category))
    frame = frame[frame["chart_category"] != "Other"]
    if frame.empty:
        return pd.DataFrame()
    return frame.groupby(["shift", "chart_category"])["wo"].nunique().unstack(fill_value=0).reindex(
        SHIFT_NAMES, fill_value=0)


def _shift_category_chart(day_orders: pd.DataFrame) -> go.Figure | None:
    counts = _shift_category_counts(day_orders)
    if counts.empty:
        return None
    fig = go.Figure()
    for category, color in CHART_CATEGORY_COLORS.items():
        if category in counts.columns:
            fig.add_trace(go.Bar(
                x=[f"{name} shift" for name in counts.index],
                y=counts[category],
                name=category,
                marker_color=color,
            ))
    fig.update_layout(
        barmode="stack",
        height=380,
        margin={"l": 10, "r": 10, "t": 30, "b": 10},
        legend={"orientation": "v", "x": 1.02},
        yaxis_title="Completed work orders",
    )
    return fig


def _reactive_asset_chart(reactive: pd.DataFrame, asset: str, rank: int) -> go.Figure:
    rows = reactive[reactive["parent_asset"] == asset]
    counts = (rows.assign(sub_asset=rows["sub_asset"].fillna("Unspecified").astype(str))
              .groupby("sub_asset")["wo"].nunique().sort_values())
    fig = go.Figure(go.Bar(
        x=counts.values,
        y=counts.index,
        orientation="h",
        text=counts.values,
        textposition="auto",
        marker_color="#2563eb",
    ))
    fig.update_layout(
        title=f"#{rank} Reactive Parent Asset: {asset}",
        height=max(240, 90 + 26 * len(counts)),
        margin={"l": 10, "r": 10, "t": 50, "b": 10},
        xaxis={"title": "Reactive WO Count", "dtick": 1},
        yaxis={"title": "Sub-Asset"},
    )
    return fig


def _reactive_ranking(reactive: pd.DataFrame) -> pd.DataFrame:
    """Parent assets ranked by reactive work orders, then reactive labor hours (descending)."""
    if reactive.empty:
        return pd.DataFrame(columns=["parent_asset", "reactive_work_orders", "reactive_labor_hours"])
    return reactive.dropna(subset=["parent_asset"]).groupby("parent_asset").agg(
        reactive_work_orders=("wo", "nunique"),
        reactive_labor_hours=("time_spent_hours", lambda values: values.sum(min_count=1)),
    ).reset_index().sort_values(
        ["reactive_work_orders", "reactive_labor_hours"], ascending=[False, False])


def _render_pdf_export(data: DailyDashboardPdf) -> None:
    """Prepare the PDF on demand and offer it for download; bytes are cached until the data changes."""
    state_key = "daily_dashboard_pdf"
    signature = data.fingerprint()
    cached = st.session_state.get(state_key)
    if cached and cached[0] != signature:
        st.session_state.pop(state_key, None)
        cached = None
    if st.button("Export to PDF", key="daily_dashboard_pdf_prepare",
                 help="Generate a landscape PDF: the call dashboard, then trends and action items."):
        with st.spinner("Generating PDF…"):
            st.session_state[state_key] = (signature, build_daily_dashboard_pdf(data))
        cached = st.session_state[state_key]
    if cached and cached[0] == signature:
        filename = (f"{_file_slug(data.department)}_Daily_Maintenance_Call_Dashboard_"
                    f"{data.report_day:%Y-%m-%d}_{_file_slug(data.shift)}_{_file_slug(data.parent)}.pdf")
        st.download_button("Download PDF", data=cached[1], file_name=filename, mime="application/pdf",
                           key="daily_dashboard_pdf_download")


def _file_slug(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", value).strip("_")


def _process_change_table(orders: pd.DataFrame, reviews: pd.DataFrame) -> pd.DataFrame:
    classified = classify_work_orders(orders)
    if classified.empty:
        return classified
    fields = {"described_change": "Described change", "potential_impact": "Potential impact",
              "evidence": "Review evidence", "decision": "Reviewer decision",
              "approval_reference": "Approval reference", "validation_status": "Validation status",
              "reviewer": "Reviewer", "source_fingerprint": "Reviewed source fingerprint"}
    if not reviews.empty:
        classified = classified.merge(reviews[["wo", *fields]].rename(columns={"wo": "WO", **fields}),
                                      on="WO", how="left")
    else:
        for column in fields.values():
            classified[column] = None
    classified["Reviewer decision"] = classified["Reviewer decision"].fillna("Suspected / not reviewed")
    classified["Validation status"] = classified["Validation status"].fillna("Not assessed")
    stale = classified["Reviewed source fingerprint"].notna() & (
        classified["Reviewed source fingerprint"] != classified["Source fingerprint"])
    classified.loc[stale, "Reviewer decision"] = (
        "Outdated review; previously " + classified.loc[stale, "Reviewer decision"] + " (re-review required)")
    classified.loc[stale, "Validation status"] = "Outdated review"
    return classified


def _render_process_review(engine, department: str, table: pd.DataFrame, reviews: pd.DataFrame) -> None:
    if table.empty:
        return
    with st.expander("Review a work order"):
        wo = st.selectbox("Work order to review", table["WO"].tolist(), key="daily_change_wo")
        selected = table[table["WO"] == wo].iloc[0]
        previous = reviews[reviews["wo"] == wo]
        saved = previous.iloc[0].to_dict() if not previous.empty else {}
        decisions = ["Suspected", "Confirmed change", "Approved deviation", "Not a change"]
        statuses = ["Not assessed", "Pending", "Validated", "Failed"]
        with st.form("daily_change_review"):
            st.caption("Local text matching is a suggestion, not proof of a change, deviation or approval. "
                       "Reviewer names and approval references are self-reported and are not independently verified.")
            st.text_area("Source evidence", _text(selected["Supporting evidence"]), disabled=True)
            described = st.text_area("Described change", _text(saved.get("described_change")))
            impact = st.text_area("Potential impact", _text(saved.get("potential_impact")))
            evidence = st.text_area("Supporting review evidence", _text(saved.get("evidence")))
            decision = st.selectbox("Reviewer decision", decisions,
                                    index=decisions.index(saved.get("decision")) if saved.get("decision") in decisions else 0)
            approval = st.text_input("Approval reference", _text(saved.get("approval_reference")))
            validation = st.selectbox("Validation status", statuses,
                                      index=statuses.index(saved.get("validation_status")) if saved.get("validation_status") in statuses else 0)
            reviewer = st.text_input("Reviewer name", _text(saved.get("reviewer")))
            reason = st.text_input("Reason for review or correction")
            save = st.form_submit_button("Save process-change review")
        if save:
            try:
                daily_repository.save_change_review(engine, department, wo, {
                    "described_change": described, "potential_impact": impact, "evidence": evidence,
                    "decision": decision, "approval_reference": approval, "validation_status": validation,
                    "source_fingerprint": selected["Source fingerprint"],
                }, reviewer, reason)
                st.rerun()
            except ValueError as exc:
                st.error(str(exc))
        history = read_df(engine, """SELECT h.saved_at, h.reviewer, h.reason, h.before_json, h.after_json
            FROM daily_change_review_history h JOIN daily_change_reviews r ON r.review_id=h.review_id
            WHERE r.department=:department AND r.wo=:wo ORDER BY h.history_id DESC""",
                          {"department": department, "wo": wo}, parse_dates=["saved_at"])
        if not history.empty:
            st.markdown("**Review history**")
            st.dataframe(history, hide_index=True, use_container_width=True)


def _render_failure_review(ctx, department: str, classified: pd.DataFrame, rules: dict,
                           schema_ready: bool) -> None:
    if not schema_ready:
        st.warning("Failure review tables are not initialized. Restart the application to initialize them; "
                   "rule editing and category reviews are unavailable until then.")
        return
    if not getattr(ctx, "is_admin", False):
        return
    with st.expander("Edit failure rules and review categories"):
        st.caption("Rules are local to this department. Reviewer names are self-reported; use the protected "
                   "Administration access when a password is configured.")
        with st.form("failure_rules_form"):
            rule_text = st.text_area("Classification rules (JSON)", json.dumps(rules, indent=2), height=220)
            rule_reviewer = st.text_input("Rules reviewer")
            rule_reason = st.text_input("Reason for rules change")
            save_rules = st.form_submit_button("Save classification rules")
        if save_rules:
            try:
                updated = validate_rules(json.loads(rule_text))
                with page_operation_access(ctx.engine, st.session_state, ctx.is_admin):
                    daily_repository.save_failure_rules(ctx.engine, department, updated, rule_reviewer, rule_reason)
                st.rerun()
            except (ValueError, PermissionError) as exc:
                st.error(str(exc))
        if not classified.empty:
            wo = st.selectbox("Failure work order", classified["WO"].tolist(), key="failure_review_wo")
            row = classified[classified["WO"] == wo].iloc[0]
            st.caption(f"Source symptoms: {_text(row['Symptoms']) or 'Not recorded'}")
            categories = [*rules["categories"], "Not a failure"]
            selected = row["Category"] if row["Category"] in categories else categories[0]
            with st.form("failure_category_form"):
                category = st.selectbox("Corrected failure category", categories, index=categories.index(selected))
                reviewer = st.text_input("Failure reviewer")
                reason = st.text_input("Reason for category review")
                save = st.form_submit_button("Save failure category")
            if save:
                try:
                    with page_operation_access(ctx.engine, st.session_state, ctx.is_admin):
                        daily_repository.save_failure_review(
                            ctx.engine, department, wo, category, row["Source fingerprint"], reviewer, reason, rules)
                    st.rerun()
                except (ValueError, PermissionError) as exc:
                    st.error(str(exc))
        history = read_df(ctx.engine, """SELECT wo, action, reviewer, reason, before_json, after_json, created_at
            FROM daily_failure_audit WHERE department=:department ORDER BY audit_id DESC LIMIT 50""",
                          {"department": department}, parse_dates=["created_at"])
        if not history.empty:
            st.markdown("**Recent failure review history**")
            st.dataframe(history, hide_index=True, use_container_width=True)


def _render_action_tracker(
    ctx,
    department: str,
    report_day: date,
    lines: pd.DataFrame,
    mappings: pd.DataFrame,
    orders: pd.DataFrame,
    calls: pd.DataFrame,
    downtime: pd.DataFrame,
    actions: pd.DataFrame,
    target: float,
    top_n: int,
) -> None:
    st.subheader("Daily action tracker")
    mode = st.selectbox(
        "Tracker view",
        ["Low availability and high downtime", "All high-downtime lines", "All tracked actions"],
        key="daily_tracker_mode",
    )
    valid_downtime = lines[lines["unplanned_downtime_hours"].notna()].sort_values(
        "unplanned_downtime_hours", ascending=False)
    high_assets = set(valid_downtime.head(top_n)["parent_asset"])
    low_assets = set(lines.loc[lines["availability_pct"] < target, "parent_asset"])
    if mode == "Low availability and high downtime":
        selected = lines[lines["parent_asset"].isin(high_assets & low_assets)].copy()
    elif mode == "All high-downtime lines":
        selected = lines[lines["parent_asset"].isin(high_assets)].copy()
    else:
        selected = pd.DataFrame()

    summaries = {}
    supporting = {}
    for asset in set(selected.get("parent_asset", [])) | set(actions.get("parent_asset", [])):
        text, wo_rows, call_rows = _asset_activity(asset, mappings, orders, calls, downtime)
        summaries[asset] = text
        supporting[asset] = (wo_rows, call_rows)
    if mode == "All tracked actions":
        view = actions.copy()
        if view.empty:
            st.info("No tracked actions exist for this report date.")
            return
        view["availability_pct"] = view["parent_asset"].map(
            lines.drop_duplicates("parent_asset").set_index("parent_asset")["availability_pct"])
        view["unplanned_downtime_hours"] = view["parent_asset"].map(
            lines.drop_duplicates("parent_asset").set_index("parent_asset")["unplanned_downtime_hours"])
        view["maintenance_summary"] = view["parent_asset"].map(summaries).fillna(NO_MATCH)
    else:
        if selected.empty:
            st.info("No lines meet the selected action-tracker criteria for this period.")
            return
        manual = actions.drop_duplicates("parent_asset").set_index("parent_asset") if not actions.empty else pd.DataFrame()
        view = selected.copy()
        view["action_id"] = view["parent_asset"].map(manual["action_id"]) if not actions.empty else None
        for field in ("action", "owner", "due_date", "status", "follow_up_notes"):
            view[field] = view["parent_asset"].map(manual[field]) if not actions.empty else None
        view["status"] = view["status"].fillna("Open")
        view["maintenance_summary"] = view["parent_asset"].map(summaries)
        view["department"] = department
        view["report_date"] = report_day

    display = view[[
        "action_id", "department", "report_date", "parent_asset", "availability_pct",
        "unplanned_downtime_hours", "maintenance_summary", "action", "owner", "due_date", "status",
        "follow_up_notes",
    ]].copy()
    edited = st.data_editor(
        display,
        hide_index=True,
        num_rows="fixed",
        key=f"daily_actions_{department}_{report_day}_{mode}",
        column_config={
            "action_id": None,
            "department": None,
            "report_date": None,
            "parent_asset": st.column_config.TextColumn("Parent Asset", disabled=True),
            "availability_pct": st.column_config.NumberColumn("Availability", format="%.1f%%", disabled=True),
            "unplanned_downtime_hours": st.column_config.NumberColumn("Unplanned Downtime (h)",
                                                                       format="%.1f", disabled=True),
            "maintenance_summary": st.column_config.TextColumn("Maintenance Activity Summary", disabled=True,
                                                                width="large"),
            "action": st.column_config.TextColumn("Action", width="medium"),
            "owner": st.column_config.TextColumn("Owner"),
            "due_date": st.column_config.DateColumn("Date"),
            "status": st.column_config.SelectboxColumn("Status", options=["Open", "In Progress", "Complete", "On Hold"]),
            "follow_up_notes": st.column_config.TextColumn("Follow-up Notes", width="medium"),
        },
    )
    if st.button("Save action updates", type="primary", key=f"save_daily_actions_{department}_{report_day}_{mode}"):
        try:
            save_daily_actions(ctx.engine, edited.to_dict("records"))
        except ValueError as exc:
            st.error(str(exc))
        else:
            st.success("Manual actions saved. Imported summaries remain separate from follow-up fields.")
            st.rerun()

    for asset, (wo_rows, call_rows) in supporting.items():
        with st.expander(f"Supporting records · {asset}"):
            if not wo_rows.empty:
                st.markdown("**Fiix work orders**")
                st.dataframe(wo_rows[[
                    "wo", "wo_type", "parent_asset", "sub_asset", "task_description", "completion_notes",
                    "technician", "time_spent_hours", "date_completed",
                ]], hide_index=True, use_container_width=True)
            if not call_rows.empty:
                st.markdown("**Ignition calls matched by configured asset name**")
                st.dataframe(call_rows[[
                    "call_id", "line_name", "event_description", "technician", "call_time",
                    "call_duration_min", "ack_duration_min", "response_duration_min", "repair_duration_min",
                ]], hide_index=True, use_container_width=True)
            if wo_rows.empty and call_rows.empty:
                st.caption(NO_MATCH)

    if not actions.empty:
        with st.expander("Manual action edit history"):
            history = read_df(
                ctx.engine,
                """SELECT h.history_id, a.parent_asset, h.saved_at, h.before_json, h.after_json
                   FROM daily_action_history h JOIN daily_actions a ON a.action_id=h.action_id
                   WHERE a.department=:department AND a.report_date=:report_day
                   ORDER BY h.saved_at DESC""",
                {"department": department, "report_day": report_day.isoformat()},
            )
            if history.empty:
                st.caption("No manual action edits have been recorded yet.")
            else:
                st.dataframe(history, hide_index=True, use_container_width=True)


def render(ctx) -> None:
    st.markdown(
        "<style>@media print { @page { size: landscape; margin: 0.4in; } "
        "section[data-testid='stSidebar'], header, footer { display: none !important; } "
        "section.main { width: 100% !important; } }</style>",
        unsafe_allow_html=True,
    )
    st.title("Daily Maintenance Dashboard")
    settings = get_app_settings(ctx.engine)
    department = st.segmented_control("Department", list(DEPARTMENTS), default="FA", key="daily_department")
    if not department:
        department = "FA"
    history = daily_repository.load_daily_import_history(ctx.engine, department)
    metrics_all, downtime_all = daily_repository.load_daily_fld(
        ctx.engine, department, date(2000, 1, 1), date(2100, 12, 31))
    latest_dates = metrics_all["report_date"].dropna() if not metrics_all.empty else pd.Series(dtype="datetime64[ns]")
    default_day = latest_dates.max().date() if not latest_dates.empty else date.today()
    report_day = st.date_input("Report date", value=default_day, key="daily_report_date")
    st.session_state["daily_context"] = {"department": department, "report_date": report_day}
    trend_start = report_day - timedelta(days=27)
    day_start = settings.get("daily_reporting_day_start", {}).get(department, "07:00")
    shift_windows = settings.get("daily_shift_windows", {}).get(department, {})
    target = float(settings.get("daily_availability_target", {}).get(department, 80.0))
    green_target = float(settings.get("daily_availability_green", {}).get(department, 88.5))
    availability_colors = settings.get("daily_availability_colors", {}).get(
        department, {"red": "#dc2626", "yellow": "#f59e0b", "green": "#16a34a"})
    top_n = int(settings.get("daily_downtime_top_n", {}).get(department, 4))
    reactive_prefixes = settings.get("daily_reactive_prefixes") or ["Reactive"]
    pm_terms = settings.get("daily_pm_terms") or ["PM", "Prevent"]

    latest = _latest_source_rows(history)
    source_cols = st.columns(3)
    for column, source, label in zip(source_cols, ("fld", "fiix", "ignition"), ("FLD", "Fiix", "Ignition")):
        row = latest[latest["source"] == source] if not latest.empty else pd.DataFrame()
        successes = history[(history["source"] == source) & (history["status"] == "success")] \
            if not history.empty else pd.DataFrame()
        if row.empty:
            column.metric(f"{label} import", "Not available")
            column.caption("No report has been imported.")
        else:
            last = row.iloc[-1]
            status = str(last["status"]).capitalize()
            column.metric(f"{label} import", status)
            if not successes.empty:
                latest_success = successes.sort_values("imported_at").iloc[-1]
                period = (f"{latest_success['period_start']:%Y-%m-%d}–{latest_success['period_end']:%Y-%m-%d}"
                          if pd.notna(latest_success.get("period_start"))
                          and pd.notna(latest_success.get("period_end")) else "Period unknown")
                column.caption(f"Last successful: {latest_success['filename']} · {period} · "
                               f"{latest_success['imported_at']:%Y-%m-%d %H:%M}")
                period_end = latest_success.get("period_end")
                if pd.notna(period_end) and period_end.date() < report_day:
                    column.warning(f"Last successful report ends on {period_end:%Y-%m-%d}; data is outdated "
                                   "for the selected date.")
            else:
                column.caption("No successful report imported.")
            if status == "Failed":
                column.warning(str(last.get("warnings") or "Import failed; last successful data is retained."))

    with st.expander("Reporting window and source coverage"):
        window_start = report_day - timedelta(days=1)
        st.caption(
            f"Reporting window for {report_day:%Y-%m-%d} is {window_start:%Y-%m-%d} {day_start} through "
            f"{report_day:%Y-%m-%d} {day_start} (end exclusive), so the 3rd shift belongs to the day it ends on."
        )
        coverage = _source_coverage(history, trend_start, report_day)
        st.write({name.upper(): f"{len(days)} dated successful report(s) in the 28-day period"
                  for name, days in coverage.items()})

    shift = st.selectbox("Shift", ["All shifts", "1st", "2nd", "3rd"], key="daily_shift")
    mappings = daily_repository.load_daily_mappings(ctx.engine, department)
    if not metrics_all.empty:
        day_metrics = metrics_all[metrics_all["report_date"].dt.date == report_day]
    else:
        day_metrics = metrics_all
    if not downtime_all.empty:
        day_downtime = downtime_all[downtime_all["report_date"].dt.date == report_day]
    else:
        day_downtime = downtime_all
    manual_shift_rows = daily_repository.load_manual_shift_availability(ctx.engine, department, report_day, report_day)
    manual_by_shift = {row.shift: float(row.availability_pct) for row in manual_shift_rows.itertuples()}
    lines = _line_metrics(day_metrics, day_downtime, mappings, shift)

    parent_options = sorted(lines["parent_asset"].dropna().unique()) if not lines.empty else []
    parent = st.selectbox("Parent asset", ["All parent assets", *parent_options], key="daily_parent_asset")
    if parent != "All parent assets":
        lines = lines[lines["parent_asset"] == parent]

    raw_orders = daily_repository.load_daily_work_orders(
        ctx.engine, department, trend_start - timedelta(days=1), report_day)
    raw_calls = daily_repository.load_daily_calls(ctx.engine, department, trend_start - timedelta(days=1), report_day)
    orders = _add_reporting_fields(raw_orders, "date_completed", day_start, shift_windows)
    calls = _add_reporting_fields(raw_calls, "call_time", day_start, shift_windows)
    orders = orders.loc[orders["report_date"].map(
        lambda value: value is not None and trend_start <= value <= report_day).astype(bool)]
    calls = calls.loc[calls["report_date"].map(
        lambda value: value is not None and trend_start <= value <= report_day).astype(bool)]
    orders["category"] = orders["wo_type"].map(lambda value: _work_order_category(
        value, reactive_prefixes, pm_terms))
    orders = orders.loc[orders["wo_type"].map(
        lambda value: _is_designated(value, reactive_prefixes, pm_terms)).astype(bool)]
    if parent != "All parent assets":
        orders = orders[orders["parent_asset"].map(_norm) == _norm(parent)]
        calls = calls[calls["area_name"].map(_area_key).isin(_mapped_area_keys(mappings, parent))]
    if shift != "All shifts":
        orders = orders[orders["shift"] == shift] if orders["shift"].notna().any() else orders.iloc[0:0]
        calls = calls[calls["shift"] == shift] if calls["shift"].notna().any() else calls.iloc[0:0]

    day_orders = orders[orders["report_date"] == report_day]
    day_calls = calls[calls["report_date"] == report_day]
    fld_shift_available = shift == "All shifts" or (
        not day_metrics.empty and day_metrics["shift"].fillna("").astype(str).str.strip().ne("").any())
    metric_lines = set(lines["line_name"].map(_norm)) if not lines.empty else set()
    total_metrics = day_metrics
    total_downtime = day_downtime
    if shift != "All shifts":
        if fld_shift_available:
            total_metrics = total_metrics[total_metrics["shift"].fillna("").astype(str).str.strip() == shift]
            if not total_downtime.empty and total_downtime["shift"].fillna("").astype(str).str.strip().ne("").any():
                total_downtime = total_downtime[
                    total_downtime["shift"].fillna("").astype(str).str.strip() == shift]
            else:
                total_downtime = total_downtime.iloc[0:0]
        else:
            total_metrics = total_metrics.iloc[0:0]
            total_downtime = total_downtime.iloc[0:0]
    if parent != "All parent assets":
        total_metrics = total_metrics[total_metrics["line_name"].map(_norm).isin(metric_lines)]
        total_downtime = total_downtime[total_downtime["line_name"].map(_norm).isin(metric_lines)]
    fld_availability, availability_basis = (
        _percent_average(total_metrics, "availability_pct") if not total_metrics.empty else (None, ""))
    availability_value = fld_availability if fld_shift_available else None
    manual_shift_value = (manual_by_shift.get(shift)
                          if shift != "All shifts" and parent == "All parent assets" else None)
    availability_is_manual = availability_value is None and manual_shift_value is not None
    if availability_is_manual:
        availability_value = manual_shift_value
    if not total_downtime.empty and total_downtime["duration_hours"].notna().any():
        downtime_value = pd.to_numeric(total_downtime["duration_hours"], errors="coerce").sum(min_count=1)
    elif not total_metrics.empty and total_metrics["unplanned_downtime_hours"].notna().any():
        downtime_value = pd.to_numeric(total_metrics["unplanned_downtime_hours"], errors="coerce").sum(min_count=1)
    else:
        downtime_value = None
    current_source = {
        source: report_day in dates for source, dates in coverage.items()
    }
    reactive_count = int(day_orders.loc[day_orders["category"] == "Reactive", "wo"].nunique())
    pm_completed_count = int(day_orders.loc[day_orders["category"] == "PM", "wo"].nunique())
    reactive_known = current_source["fiix"] or reactive_count > 0
    pm_known = current_source["fiix"] or pm_completed_count > 0
    fiix_count = reactive_count if reactive_known else None
    pm_count = pm_completed_count if pm_known else None
    ignition_known = current_source["ignition"] or not day_calls.empty
    call_count = int(day_calls["record_id"].nunique()) if ignition_known else None
    reactive_orders = day_orders[day_orders["category"] == "Reactive"]
    labor_hours = (
        float(reactive_orders["time_spent_hours"].sum(min_count=1))
        if reactive_orders["time_spent_hours"].notna().any()
        else 0.0 if current_source["fiix"] and reactive_orders.empty
        else None
    )
    duration_measures = []
    for title, column in (
        ("Avg acknowledgment", "ack_duration_min"),
        ("Avg response", "response_duration_min"),
        ("Avg repair", "repair_duration_min"),
        ("Avg call duration", "call_duration_min"),
    ):
        values = pd.to_numeric(day_calls[column], errors="coerce").dropna() if not day_calls.empty else pd.Series(dtype=float)
        duration_measures.append((title, float(values.mean()) if not values.empty else None))
    metrics_cards = [
        ("Availability", availability_value, "%"),
        ("Unplanned downtime", downtime_value, "h"),
        ("Reactive work orders", fiix_count, "count"),
        ("PM work orders completed", pm_count, "count"),
        ("Maintenance calls", call_count, "count"),
        ("Reactive technician labor", labor_hours, "h"),
        *[(title, value, "min") for title, value in duration_measures],
    ]
    st.caption(f"Selected period: {report_day:%A, %B %d, %Y} · {shift} · "
               f"{parent if parent != 'All parent assets' else 'All parent assets'}")
    st.caption("FLD FTT is shown as a production measure; it is not maintenance first-time-fix performance.")
    if availability_is_manual:
        st.info(f"{shift} shift availability is the manual value entered on the Data Entry tab "
                "because FLD has no shift-level availability for this day.")
    elif shift != "All shifts" and not fld_shift_available:
        st.warning("FLD availability is available only as a daily value; shift-level availability is unavailable.")
    card_columns = st.columns(4)
    for index, (label, value, unit) in enumerate(metrics_cards):
        if value is None or pd.isna(value):
            formatted = "Not available"
        elif unit == "%":
            formatted = f"{value:.1f}%"
        elif unit == "h":
            formatted = f"{value:.1f} h"
        elif unit == "min":
            formatted = f"{value:.1f} min"
        else:
            formatted = f"{value:,}"
        card_columns[index % 4].metric(label, formatted)
    if availability_basis:
        st.caption(f"Availability method: {availability_basis}.")
    if not current_source["fiix"]:
        st.warning("Fiix has no dated successful report for this day. No work orders is not treated as zero activity.")
    if not current_source["ignition"]:
        st.warning("Ignition has no dated successful report for this day. No calls is not treated as zero activity.")

    mapped_lines = {_norm(value) for value in mappings.get("fld_line_name", [])}
    unmapped = sorted({
        str(value) for value in metrics_all.get("line_name", [])
        if _norm(value) not in mapped_lines
    })
    alias_assets: dict[str, set[str]] = {}
    if not mappings.empty:
        for _, mapping in mappings[mappings["included"].fillna(False).astype(bool)].iterrows():
            aliases = [mapping["fld_line_name"], mapping["parent_asset"]]
            aliases.extend(str(mapping.get("aliases") or "").replace("\n", ",").split(","))
            for alias in aliases:
                if _norm(alias):
                    alias_assets.setdefault(_norm(alias), set()).add(str(mapping["parent_asset"]))
    ambiguous_aliases = [alias for alias, assets in alias_assets.items() if len(assets) > 1]
    if unmapped:
        st.warning("Unmapped FLD lines: " + ", ".join(unmapped[:30]) + ". Review Administration → Daily Sources & Mapping.")
    if ambiguous_aliases:
        st.warning("Aliases mapped to multiple parent assets need review in Administration → Daily Sources & Mapping.")

    actions = daily_repository.load_daily_actions(ctx.engine, department, report_day, report_day)
    shift_values = _shift_availability_values(day_metrics, manual_by_shift)
    reactive = day_orders[day_orders["category"] == "Reactive"]
    ranking = _reactive_ranking(reactive)
    pdf_notes = []
    if availability_is_manual:
        pdf_notes.append(f"{shift} shift availability is the manual value from the Data Entry tab because FLD has "
                         "no shift-level availability for this day.")
    elif shift != "All shifts" and not fld_shift_available:
        pdf_notes.append("FLD availability is available only as a daily value; shift-level availability is unavailable.")
    if availability_basis:
        pdf_notes.append(f"Availability method: {availability_basis}.")
    if not current_source["fiix"]:
        pdf_notes.append("Fiix has no dated successful report for this day. No work orders is not treated as zero activity.")
    if not current_source["ignition"]:
        pdf_notes.append("Ignition has no dated successful report for this day. No calls is not treated as zero activity.")
    if unmapped:
        pdf_notes.append("Unmapped FLD lines: " + ", ".join(unmapped[:30]) + ".")
    actions_all = daily_repository.load_daily_actions(ctx.engine, department, date(2000, 1, 1), report_day)
    action_dates = [value.date() for value in actions_all["report_date"].dropna()] if not actions_all.empty else []
    history_start = min([trend_start - timedelta(days=TREND_WINDOW_DAYS),
                         *(value - timedelta(days=IMPACT_WINDOW_DAYS) for value in action_dates)])
    hist_metrics, hist_downtime = daily_repository.load_daily_fld(ctx.engine, department, history_start, report_day)
    hist_metrics = _filter_shift(hist_metrics, shift)
    hist_downtime = _filter_shift(hist_downtime, shift)
    hist_orders = _add_reporting_fields(
        daily_repository.load_daily_work_orders(ctx.engine, department, history_start - timedelta(days=1), report_day),
        "date_completed", day_start, shift_windows)
    hist_orders = _filter_shift(_in_window(hist_orders, "report_date", history_start, report_day), shift)
    hist_orders = hist_orders.assign(category=hist_orders["wo_type"].map(
        lambda value: _work_order_category(value, reactive_prefixes, pm_terms)))
    hist_orders = hist_orders.loc[hist_orders["wo_type"].map(
        lambda value: _is_designated(value, reactive_prefixes, pm_terms)).astype(bool)]
    hist_calls = _add_reporting_fields(
        daily_repository.load_daily_calls(ctx.engine, department, history_start - timedelta(days=1), report_day),
        "call_time", day_start, shift_windows)
    hist_calls = _filter_shift(_in_window(hist_calls, "report_date", history_start, report_day), shift)
    coverage_all = _source_coverage(history, history_start, report_day)

    asset_names = _parent_assets(mappings)
    if parent != "All parent assets":
        asset_names = [name for name in asset_names if _norm(name) == _norm(parent)]
    asset_table = _asset_trend_table(
        asset_names, mappings, hist_metrics, hist_downtime, hist_orders, hist_calls, actions_all,
        trend_start, report_day)
    trend_colors = _asset_trend_colors(
        asset_names, mappings, hist_metrics, hist_downtime, hist_orders, hist_calls, trend_start, report_day)

    st.subheader("Recurrence alert thresholds")
    threshold_cols = st.columns(2)
    threshold_7 = threshold_cols[0].number_input("Confirmed repeats in 7 days", min_value=1, value=2, step=1,
                                                key="daily_recurrence_threshold_7")
    threshold_30 = threshold_cols[1].number_input("Confirmed repeats in 30 days", min_value=1, value=3, step=1,
                                                 key="daily_recurrence_threshold_30")
    st.caption("These thresholds also control potential work-order patterns below; those counts are not confirmed incidents.")
    identity_orders = read_df(ctx.engine, "SELECT DISTINCT wo, tl, parent_asset, wo_type FROM daily_work_orders "
                              "WHERE department=:department", {"department": department})
    incidents, incident_sources = ftf_repository.load_daily_ftf_scope(ctx.engine, department)
    recurring = build_recurring_watchlist(
        incidents, incident_sources,
        ftf_repository.load_ftf_relationships(ctx.engine), identity_orders, actions_all, report_day,
        int(threshold_7), int(threshold_30))
    review_orders = daily_repository.load_daily_review_orders(
        ctx.engine, department, report_day - timedelta(days=29), report_day)
    reviews = daily_repository.load_change_reviews(ctx.engine, department)
    process_changes = _process_change_table(review_orders, reviews)
    failure_rules = validate_rules(settings.get(f"daily_failure_rules_{department}", DEFAULT_RULES))
    schema_ready = daily_repository.failure_schema_available(ctx.engine)
    failure_reviews = (daily_repository.load_failure_reviews(ctx.engine, department) if schema_ready
                       else pd.DataFrame())
    failure_orders = daily_repository.load_failure_orders(
        ctx.engine, department, report_day - timedelta(days=29), report_day)
    failure_details = classify_reactive_failures(failure_orders, failure_rules, failure_reviews)
    if parent != "All parent assets":
        recurring = recurring.loc[recurring["Parent asset"].map(
            lambda value: _norm(parent) in {_norm(part) for part in _text(value).split(";")}).astype(bool)]
        process_changes = process_changes.loc[process_changes["Parent asset"].map(
            lambda value: _norm(parent) in {_norm(part) for part in _text(value).split(";")}).astype(bool)]
        parent_work_orders = set(failure_orders.loc[
            failure_orders["parent_asset"].map(lambda value: _norm(value) == _norm(parent)), "wo"].astype(str))
        failure_details = failure_details[failure_details["WO"].isin(parent_work_orders)]
    failure_patterns = summarize_reactive_failures(
        failure_details, report_day, float(failure_rules["similarity_threshold"]),
        int(threshold_7), int(threshold_30))
    unmapped_failures = failure_details[failure_details["TL key"].isna()][
        ["WO", "Symptoms", "Completion notes", "Created", "Review status"]]

    st.header(f"{department} Maintenance Call Dashboard")
    _render_pdf_export(DailyDashboardPdf(
        department=department,
        report_day=report_day,
        shift=shift,
        parent=parent,
        availability=shift_values,
        target=target,
        green_target=green_target,
        status_colors=availability_colors,
        shift_counts=_shift_category_counts(day_orders),
        category_colors=CHART_CATEGORY_COLORS,
        lines=lines,
        reactive=reactive,
        top_assets=list(ranking["parent_asset"].head(4)),
        trend_window=f"Rolling 28 days: {trend_start:%Y-%m-%d} through {report_day:%Y-%m-%d}. Trend colours compare "
                     "with the 28 days before; missing reports are excluded, not counted as zero.",
        trend_table=asset_table,
        trend_colors=trend_colors,
        actions=(actions if parent == "All parent assets" or actions.empty
                 else actions[actions["parent_asset"].map(_norm) == _norm(parent)]),
        notes=pdf_notes,
        recurring_failures=recurring,
        process_changes=process_changes.drop(columns=["Source fingerprint", "Reviewed source fingerprint"], errors="ignore"),
        recurrence_thresholds=(int(threshold_7), int(threshold_30)),
        failure_intelligence=failure_patterns,
        failure_unmapped=unmapped_failures,
    ))
    _shift_availability_tiles(shift_values, target, green_target, availability_colors)

    st.subheader("Recurring Failure Summary")
    st.caption("Only Fiix work orders whose type contains Reactive (case-insensitive) are included. "
               "Calendar-day windows include the selected date. Confirmed counts use distinct linked incidents, "
               "deduplicated by work order; suspected matches require review. Incidents require an exact "
               "individual TL. Parent actions are contextual, not incident-linked. Outcomes and reviews "
               "are the current snapshot, not historical reconstructions. Undated incidents cannot be counted; "
               "zero does not establish complete source coverage. Review unlinked incidents on the First-Time Fix "
               "dashboard. This section is not filtered by shift.")
    st.dataframe(recurring, hide_index=True, use_container_width=True)
    st.subheader("Reactive Failure Intelligence")
    st.caption("Local keyword and text-similarity suggestions use exact individual TLs and work-order creation dates. "
               "Counts are distinct work orders, not confirmed incident counts: separate WOs may represent one event. "
               "All repeat/chronic signals need review; confirmed incident relationships remain in the FTF summary above. "
               "Text and reviews are the current snapshot, not historical reconstructions. "
               "No local model or external AI service is used. This section is not filtered by shift.")
    st.dataframe(failure_patterns, hide_index=True, use_container_width=True)
    with st.expander("Failure classifications and work needing review"):
        st.dataframe(failure_details.drop(columns=["TL key", "Source fingerprint", "Signature"]),
                     hide_index=True, use_container_width=True)
    with st.expander("Unmapped or conflicting TL assets"):
        st.caption("Work orders with a blank or conflicting individual TL are excluded from recurrence grouping.")
        st.dataframe(unmapped_failures, hide_index=True, use_container_width=True)
    _render_failure_review(ctx, department, failure_details, failure_rules, schema_ready)
    st.subheader("Process Change & Deviation Summary")
    st.caption("Only Fiix work orders whose type contains Reactive (case-insensitive) are included, grouped by "
               "work order number. Completed work in the last 30 calendar days and currently open work are shown. Text matches are "
               "local suggestions, not confirmed changes or approvals; missing values are not inferred. "
               "Open status and reviews reflect the current snapshot. This section is not filtered by shift.")
    st.dataframe(process_changes.drop(columns=["Source fingerprint", "Reviewed source fingerprint"], errors="ignore"),
                 hide_index=True, use_container_width=True)
    _render_process_review(ctx.engine, department, process_changes, reviews)

    chart_left, chart_right = st.columns(2)
    with chart_left:
        st.markdown("**Completed work orders by shift**")
        figure = _shift_category_chart(day_orders)
        if figure is None:
            st.info("Completed-work-order shift assignment is unavailable because usable completion times are missing.")
        else:
            st.plotly_chart(figure, use_container_width=True)
        st.caption("Work orders are counted uniquely using completion time. Work orders with an Other "
                   "designation are excluded.")
    with chart_right:
        st.markdown("**Parent asset performance: availability vs unplanned downtime**")
        figure = _concern_scatter(lines, target, green_target, availability_colors)
        if figure is None:
            st.info("FLD performance data is not available for this date and shift.")
        else:
            st.plotly_chart(figure, use_container_width=True)
        if not lines.empty and lines["availability_pct"].notna().any():
            st.caption(f"Availability status thresholds: High concern < {target:g}%; Watch {target:g}%–"
                       f"{green_target:g}%; Stable > {green_target:g}%.")

    st.subheader("Top four reactive parent assets")
    if reactive.empty:
        st.info("No reactive work orders are available for this period.")
    else:
        ranking = ranking.head(4)
        chart_area, table_area = st.columns([3, 2])
        with chart_area:
            grid = st.columns(2)
            for rank, asset in enumerate(ranking["parent_asset"], start=1):
                with grid[(rank - 1) % 2]:
                    st.plotly_chart(_reactive_asset_chart(reactive, asset, rank), use_container_width=True)
        with table_area:
            unplanned = lines.groupby("parent_asset")["unplanned_downtime_hours"].sum(min_count=1)
            manual = (actions.drop_duplicates("parent_asset").set_index("parent_asset") if not actions.empty
                      else pd.DataFrame(columns=["action", "owner", "due_date", "status"]))
            matched = manual.reindex(ranking["parent_asset"].values)
            top_table = pd.DataFrame({
                "Parent Asset": ranking["parent_asset"].values,
                "Unplanned DT (h)": pd.Series(ranking["parent_asset"].values).map(unplanned).values,
                "Action": matched["action"].values,
                "Owner": matched["owner"].values,
                "Date": matched["due_date"].values,
                "Status": matched["status"].values,
            })
            st.dataframe(top_table, hide_index=True, use_container_width=True, column_config={
                "Unplanned DT (h)": st.column_config.NumberColumn(format="%.1f"),
                "Action": st.column_config.TextColumn(width="large"),
            })
            st.caption("Action, owner, date and status come from the Daily action tracker below.")

    with st.expander("Parent asset detail (FLD)"):
        st.dataframe(lines[[
            "parent_asset", "line_name", "availability_pct", "planned_hours", "unplanned_downtime_hours",
            "oee_pct", "performance_pct", "fld_ftt_pct", "availability_basis",
        ]], hide_index=True, use_container_width=True)

    st.subheader("Four-week trends by parent asset")
    st.caption(f"Rolling 28 days: {trend_start:%Y-%m-%d} through {report_day:%Y-%m-%d} (inclusive). "
               "Missing or undated reports are excluded, not counted as zero.")
    st.caption("Trend colours compare this 28-day window with the 28 days before it. Green = positive trend, "
               "red = negative trend, yellow = no change (within 0.5 points or hours for availability, downtime "
               "and labor). Uncoloured = no FLD data in one of the windows.")
    st.dataframe(asset_table.style.apply(lambda _: _trend_style_frame(asset_table, trend_colors), axis=None),
                 hide_index=True, use_container_width=True,
                 column_config=_numeric_config(ASSET_TREND_COLUMNS[1:8]))

    st.markdown(f"**Action impact: {IMPACT_WINDOW_DAYS} days before vs {IMPACT_WINDOW_DAYS} days from each action**")
    st.caption("Downtime per day uses FLD days with data. Reactive work orders and calls per day use days with "
               "imported Fiix or Ignition data in each window. The after window stops at the report date.")
    impact_actions = actions_all[actions_all["parent_asset"].map(_norm).isin({_norm(name) for name in asset_names})] \
        if not actions_all.empty else actions_all
    if impact_actions.empty:
        st.info("No actions are recorded for the selected parent assets. Add actions in the Daily action tracker "
                "below to see their impact.")
    else:
        impact_rows = []
        for _, action in impact_actions.iterrows():
            action_date = action["report_date"].date()
            impact_rows.append({
                "Parent asset": action["parent_asset"],
                "Action date": action_date,
                "Action": action.get("action"),
                "Status": action.get("status"),
                **_action_impact_row(
                    action["parent_asset"], action_date, report_day, mappings,
                    hist_metrics, hist_downtime, hist_orders, hist_calls, coverage_all),
            })
        impact_frame = pd.DataFrame(impact_rows)
        st.dataframe(impact_frame, hide_index=True, use_container_width=True, column_config={
            **_numeric_config(impact_frame.columns[4:]),
            "Action": st.column_config.TextColumn(width="large"),
        })

    if parent == "All parent assets":
        st.info("Select a parent asset above to show its weekly trend charts and daily detail.")
    else:
        line_names = _mapped_aliases(mappings, parent)
        trend_metrics = _in_window(
            hist_metrics[hist_metrics["line_name"].map(_norm).isin(line_names)], "report_date", trend_start, report_day)
        trend_downtime = _in_window(
            hist_downtime[hist_downtime["line_name"].map(_norm).isin(line_names)], "report_date", trend_start, report_day)
        trend_orders = _in_window(
            hist_orders[hist_orders["parent_asset"].map(_norm) == _norm(parent)], "report_date", trend_start, report_day)
        trend_orders = trend_orders[trend_orders["category"].isin(["Reactive", "PM"])]
        trend_calls = _in_window(
            hist_calls[hist_calls["area_name"].map(_area_key).isin(_mapped_area_keys(mappings, parent))],
            "report_date", trend_start, report_day)
        cover = _source_coverage(history, trend_start, report_day)
        trend, averages = _four_week_table(
            trend_metrics, trend_downtime, trend_orders, trend_calls, cover, report_day)
        weekly = _weekly_view(trend)
        current_values = trend[trend["date"] == report_day].iloc[0]
        weekly["Usable days"] = [
            " · ".join(f"{label}: {int(pd.to_numeric(rows[column], errors='coerce').notna().sum())}/7"
                       for label, column in (
                           ("Availability", "Availability (%)"),
                           ("Downtime", "Unplanned downtime (h)"),
                           ("Fiix", "Reactive work orders"),
                           ("Ignition", "Maintenance calls"),
                       ))
            for start in trend.attrs["week_starts"]
            for rows in [trend[(trend["date"] >= start) & (trend["date"] < start + timedelta(days=7))]]
        ]
        summary_rows = []
        for metric, (average, days) in averages.items():
            current_value = current_values[metric]
            unit = "%" if metric == "Availability (%)" else "h" if "(h)" in metric else "min" if "(min)" in metric else "count"
            summary_rows.append({
                "Measure": metric,
                "Selected day": current_value,
                "28-day average / daily average": average,
                "Usable days": days,
                "Unit / aggregation": "Daily average" if unit != "%" and not metric.startswith("Average ") else
                                     "Average duration" if metric.startswith("Average ") else "Percent",
            })
        st.markdown(f"**{parent}: 28-day summary**")
        st.dataframe(pd.DataFrame(summary_rows), hide_index=True, use_container_width=True)
        chart_columns = ["Availability (%)", "Unplanned downtime (h)", "Reactive work orders",
                         "Completed PM work orders", "Maintenance calls"]
        left, right = st.columns(2)
        for column, measure in zip((left, right, left, right, left), chart_columns):
            with column:
                if weekly[measure].notna().any():
                    chart = st.line_chart if measure == "Availability (%)" else st.bar_chart
                    st.markdown(f"**{measure} by week**")
                    chart(weekly.set_index("Week")[[measure]])
        with st.expander("Daily detail and coverage"):
            st.dataframe(trend, hide_index=True, use_container_width=True)
            st.dataframe(weekly, hide_index=True, use_container_width=True)

    _render_action_tracker(
        ctx, department, report_day, lines, mappings, day_orders, day_calls,
        day_downtime, actions, target, top_n)
    st.caption(
        "Maintenance summaries describe matching source records only; they do not attribute an FLD downtime event "
        "to a work order or call. Use Export to PDF above for a landscape copy of the daily call dashboard, trends and action items."
    )
