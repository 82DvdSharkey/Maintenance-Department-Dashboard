"""Database reads for the daily maintenance dashboard."""
from __future__ import annotations

from datetime import date

import pandas as pd
from sqlalchemy.engine import Engine

from database.database import read_df


def load_daily_fld(engine: Engine, department: str, start: date, end: date) -> tuple[pd.DataFrame, pd.DataFrame]:
    params = {"department": department, "start": start.isoformat(), "end": end.isoformat()}
    metrics = read_df(
        engine,
        """SELECT * FROM daily_fld_metrics
           WHERE department=:department AND report_date BETWEEN :start AND :end""",
        params,
        parse_dates=["report_date"],
    )
    downtime = read_df(
        engine,
        """SELECT * FROM daily_fld_downtime
           WHERE department=:department AND report_date BETWEEN :start AND :end""",
        params,
        parse_dates=["report_date"],
    )
    return metrics, downtime


def load_daily_work_orders(engine: Engine, department: str, start: date, end: date) -> pd.DataFrame:
    return read_df(
        engine,
        """SELECT * FROM daily_work_orders
           WHERE department=:department
             AND date_completed >= :start AND date_completed < date(:end, '+1 day')""",
        {"department": department, "start": start.isoformat(), "end": end.isoformat()},
        parse_dates=["date_created", "date_completed"],
    )


def load_daily_calls(engine: Engine, department: str, start: date, end: date) -> pd.DataFrame:
    return read_df(
        engine,
        """SELECT * FROM daily_ignition_calls
           WHERE department=:department
             AND call_time >= :start AND call_time < date(:end, '+1 day')""",
        {"department": department, "start": start.isoformat(), "end": end.isoformat()},
        parse_dates=["call_time"],
    )


def load_daily_mappings(engine: Engine, department: str) -> pd.DataFrame:
    return read_df(
        engine,
        """SELECT * FROM daily_asset_mappings
           WHERE department=:department ORDER BY fld_line_name, parent_asset""",
        {"department": department},
    )


def load_daily_actions(engine: Engine, department: str, start: date, end: date) -> pd.DataFrame:
    return read_df(
        engine,
        """SELECT * FROM daily_actions
           WHERE department=:department AND report_date BETWEEN :start AND :end
           ORDER BY report_date DESC, parent_asset, action_id""",
        {"department": department, "start": start.isoformat(), "end": end.isoformat()},
        parse_dates=["report_date", "due_date", "created_at", "updated_at"],
    )


def load_manual_shift_availability(engine: Engine, department: str, start: date, end: date) -> pd.DataFrame:
    return read_df(
        engine,
        """SELECT * FROM daily_manual_shift_availability
           WHERE department=:department AND report_date BETWEEN :start AND :end
           ORDER BY report_date, shift""",
        {"department": department, "start": start.isoformat(), "end": end.isoformat()},
        parse_dates=["report_date"],
    )


def load_daily_import_history(engine: Engine, department: str | None = None) -> pd.DataFrame:
    condition = "WHERE department=:department" if department else ""
    params = {"department": department} if department else {}
    return read_df(
        engine,
        f"""SELECT * FROM daily_source_imports {condition}
            ORDER BY imported_at DESC, import_id DESC""",
        params,
        parse_dates=["file_modified", "imported_at", "report_date", "period_start", "period_end"],
    )
