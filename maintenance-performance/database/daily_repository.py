"""Database reads for the daily maintenance dashboard."""
from __future__ import annotations

from datetime import date
from datetime import datetime
import json

import pandas as pd
from sqlalchemy import inspect, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Engine

from database.database import bump_data_version, read_df
from database.models import AppSetting, DailyChangeReview, DailyChangeReviewHistory, DailyFailureAudit, DailyFailureReview
from database.page_access import require_operation_access
from kpi.first_time_fix import REACTIVE_KEYWORD
from kpi.reactive_failure_intelligence import DEFAULT_RULES, validate_rules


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


def load_daily_review_orders(engine: Engine, department: str, start: date, end: date) -> pd.DataFrame:
    """Completed in the window plus currently open/undated work as of the selected date."""
    return read_df(
        engine,
        """SELECT * FROM daily_work_orders WHERE department=:department
           AND instr(lower(wo_type), :reactive_keyword)>0 AND
           ((date_completed >= :start AND date_completed < date(:end, '+1 day'))
             OR (date_completed IS NULL AND (date_created IS NULL OR date_created < date(:end, '+1 day'))
                 AND lower(trim(coalesce(status, ''))) NOT IN ('complete', 'completed', 'closed', 'cancelled', 'canceled')
                 AND NOT EXISTS (SELECT 1 FROM daily_work_orders completed
                     WHERE completed.department=daily_work_orders.department AND completed.wo=daily_work_orders.wo
                       AND instr(lower(completed.wo_type), :reactive_keyword)>0
                       AND completed.date_completed IS NOT NULL
                       AND completed.date_completed < date(:end, '+1 day'))))""",
        {"department": department, "start": start.isoformat(), "end": end.isoformat(),
         "reactive_keyword": REACTIVE_KEYWORD},
        parse_dates=["date_created", "date_completed"],
    )


def load_failure_orders(engine: Engine, department: str, start: date, end: date) -> pd.DataFrame:
    return read_df(engine, """SELECT * FROM daily_work_orders WHERE department=:department
        AND instr(lower(wo_type), :reactive_keyword)>0 AND
        ((date_created >= :start AND date_created < date(:end, '+1 day'))
         OR (date_created IS NULL AND (date_completed IS NULL OR
             (date_completed >= :start AND date_completed < date(:end, '+1 day')))))""",
        {"department": department, "start": start.isoformat(), "end": end.isoformat(),
         "reactive_keyword": REACTIVE_KEYWORD},
        parse_dates=["date_created", "date_completed"])


def failure_schema_available(engine: Engine) -> bool:
    inspector = inspect(engine)
    return inspector.has_table("daily_failure_reviews") and inspector.has_table("daily_failure_audit")


def load_failure_reviews(engine: Engine, department: str) -> pd.DataFrame:
    return read_df(engine, "SELECT * FROM daily_failure_reviews WHERE department=:department",
                   {"department": department}, parse_dates=["updated_at"])


def save_failure_rules(engine: Engine, department: str, rules: dict, reviewer: str, reason: str) -> None:
    require_operation_access(engine)
    validate_rules(rules)
    reviewer, reason = reviewer.strip(), reason.strip()
    if department not in {"FA", "SMT"} or not reviewer or not reason:
        raise ValueError("Department, reviewer and reason are required.")
    key = f"daily_failure_rules_{department}"
    value = json.dumps(rules, ensure_ascii=True)
    now = datetime.now()
    with engine.begin() as conn:
        previous = conn.execute(select(AppSetting.value).where(AppSetting.key == key)).scalar()
        conn.execute(sqlite_insert(AppSetting).values(key=key, value=value)
                     .on_conflict_do_update(index_elements=["key"], set_={"value": value}))
        conn.execute(DailyFailureAudit.__table__.insert().values(
            department=department, action="Rules updated", reviewer=reviewer, reason=reason,
            before_json=previous, after_json=value, created_at=now))
    bump_data_version(engine)


def save_failure_review(engine: Engine, department: str, wo: str, category: str, fingerprint: str,
                        reviewer: str, reason: str, rules: dict) -> None:
    require_operation_access(engine)
    validate_rules(rules)
    wo, reviewer, reason, fingerprint = wo.strip(), reviewer.strip(), reason.strip(), fingerprint.strip()
    if department not in {"FA", "SMT"} or not wo or not reviewer or not reason or not fingerprint:
        raise ValueError("Department, work order, source fingerprint, reviewer and reason are required.")
    if category not in rules["categories"] and category != "Not a failure":
        raise ValueError("Select a configured category or Not a failure.")
    now = datetime.now()
    values = {"category": category, "source_fingerprint": fingerprint, "reviewer": reviewer, "updated_at": now}
    with engine.begin() as conn:
        saved_rules = conn.execute(select(AppSetting.value).where(
            AppSetting.key == f"daily_failure_rules_{department}")).scalar()
        if (json.loads(saved_rules) if saved_rules is not None else DEFAULT_RULES) != rules:
            raise ValueError("Classification rules changed; reload before reviewing this work order.")
        previous = conn.execute(select(DailyFailureReview).where(
            DailyFailureReview.department == department, DailyFailureReview.wo == wo)).mappings().first()
        if previous is None:
            conn.execute(DailyFailureReview.__table__.insert().values(department=department, wo=wo, **values))
        else:
            conn.execute(update(DailyFailureReview).where(
                DailyFailureReview.review_id == previous["review_id"]).values(**values))
        conn.execute(DailyFailureAudit.__table__.insert().values(
            department=department, wo=wo, action="Category reviewed", reviewer=reviewer, reason=reason,
            before_json=json.dumps(dict(previous), default=str) if previous else None,
            after_json=json.dumps(values, default=str), created_at=now))
    bump_data_version(engine)


def load_change_reviews(engine: Engine, department: str) -> pd.DataFrame:
    return read_df(engine, "SELECT * FROM daily_change_reviews WHERE department=:department",
                   {"department": department}, parse_dates=["updated_at"])


def save_change_review(engine: Engine, department: str, wo: str, fields: dict, reviewer: str, reason: str) -> None:
    reviewer, reason, wo = reviewer.strip(), reason.strip(), wo.strip()
    if not reviewer or not reason or not wo or department not in {"FA", "SMT"}:
        raise ValueError("Department, work order, reviewer and review reason are required.")
    decisions = {"Suspected", "Confirmed change", "Approved deviation", "Not a change"}
    validations = {"Not assessed", "Pending", "Validated", "Failed"}
    decision = fields.get("decision")
    validation = fields.get("validation_status")
    fingerprint = str(fields.get("source_fingerprint") or "").strip()
    if not fingerprint:
        raise ValueError("Current source evidence is required for a review.")
    if decision not in decisions or validation not in validations:
        raise ValueError("Select a valid decision and validation status.")
    cleaned = {key: str(fields.get(key) or "").strip() or None for key in
               ("described_change", "potential_impact", "evidence", "approval_reference")}
    if decision in {"Confirmed change", "Approved deviation"} and (
            not cleaned["described_change"] or not cleaned["evidence"]):
        raise ValueError("A described change and supporting evidence are required to confirm a change or deviation.")
    if decision == "Approved deviation" and not cleaned["approval_reference"]:
        raise ValueError("An approval reference is required for an approved deviation.")
    values = {**cleaned, "decision": decision, "validation_status": validation,
              "reviewer": reviewer, "source_fingerprint": fingerprint, "updated_at": datetime.now()}
    with engine.begin() as conn:
        old = conn.execute(select(DailyChangeReview).where(
            DailyChangeReview.department == department, DailyChangeReview.wo == wo)).mappings().first()
        if old is None:
            result = conn.execute(DailyChangeReview.__table__.insert().values(
                department=department, wo=wo, **values))
            review_id = result.inserted_primary_key[0]
        else:
            review_id = old["review_id"]
            conn.execute(update(DailyChangeReview).where(DailyChangeReview.review_id == review_id).values(**values))
        conn.execute(DailyChangeReviewHistory.__table__.insert().values(
            review_id=review_id, reviewer=reviewer, reason=reason,
            before_json=json.dumps(dict(old), default=str) if old else None,
            after_json=json.dumps(values, default=str), saved_at=values["updated_at"]))
    bump_data_version(engine)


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
