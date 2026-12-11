from datetime import date, datetime

import pandas as pd
import pytest
from sqlalchemy import select

from database.database import create_db_engine, get_app_settings, init_db
from database.daily_repository import (
    load_failure_reviews, save_failure_review, save_failure_rules,
)
from database.models import DailyFailureAudit
from database.page_access import page_operation_access, save_page_password, unlock_pages
from kpi.reactive_failure_intelligence import (
    DEFAULT_RULES,
    classify_reactive_failures,
    summarize_reactive_failures,
    validate_rules,
)


def _wo(wo, tl, description, day, kind="Reactive", notes=""):
    return {"wo": wo, "tl": tl, "wo_type": kind, "task_description": description,
            "completion_notes": notes, "date_created": datetime(2026, 12, day) if day else None}


def test_reactive_patterns_are_scoped_by_tl_symptom_and_component():
    rows = [
        _wo("1", "001", "motor jammed", 5, "REACTIVE-ENG", "replaced bearing"),
        _wo("1", "001", "motor jammed", 5, "REACTIVE-ENG", "replaced bearing"),
        _wo("2", "001", "motor stuck", 7, "pre-reactive-check", "replaced bearing"),
        _wo("3", "002", "motor jammed", 8),
        _wo("4", "001", "motor leaking", 9),
        _wo("5", "001", "valve jammed", 9),
        _wo("6", None, "motor jammed", 9),
        _wo("7", "001", "motor jammed", 9, "PM"),
        _wo("8", "001", "motor jammed", None),
    ]
    classified = classify_reactive_failures(pd.DataFrame(rows), DEFAULT_RULES, pd.DataFrame())
    assert set(classified["WO"]) == {"1", "2", "3", "4", "5", "6", "8"}
    assert classified.set_index("WO").loc["6", "Review status"] == "Needs review"
    assert classified.set_index("WO").loc["8", "Review status"] == "Needs review"
    result = summarize_reactive_failures(classified, date(2026, 12, 10), 0.65)
    assert len(result) == 1
    row = result.iloc[0]
    assert row["TL"] == "001"
    assert row["Work orders"] == "1 | 2"
    assert row["Potential WOs 7 days"] == 2
    assert row["Signal"] == "Potential repeat - Needs review"
    assert "replaced bearing" in row["Completion notes (possible corrective actions)"]


def test_chronic_pattern_and_supervisor_correction_are_source_specific():
    orders = pd.DataFrame([
        _wo("1", "001", "motor jam", 1),
        _wo("2", "001", "motor stuck", 7),
        _wo("3", "001", "motor jammed", 9),
    ])
    initial = classify_reactive_failures(orders, DEFAULT_RULES, pd.DataFrame())
    result = summarize_reactive_failures(initial, date(2026, 12, 10), 0.65)
    assert result.iloc[0]["Signal"] == "Potential chronic - Needs review"
    fingerprint = initial.set_index("WO").loc["3", "Source fingerprint"]
    reviews = pd.DataFrame([{"wo": "3", "category": "Leak", "source_fingerprint": fingerprint}])
    corrected = classify_reactive_failures(orders, DEFAULT_RULES, reviews)
    assert corrected.set_index("WO").loc["3", "Category"] == "Leak"
    assert summarize_reactive_failures(corrected, date(2026, 12, 10), 0.65).empty
    orders.loc[orders["wo"] == "3", "completion_notes"] = "Source text changed"
    stale = classify_reactive_failures(orders, DEFAULT_RULES, reviews).set_index("WO")
    assert stale.loc["3", "Review status"] == "Needs review"


def test_windows_include_exact_seven_and_thirty_day_boundaries():
    rows = pd.DataFrame([_wo("1", "001", "motor jam", 8), _wo("2", "001", "motor stuck", 4),
                         _wo("3", "001", "motor jammed", 1), _wo("4", "001", "motor jam", 1)])
    rows.loc[rows["wo"] == "3", "date_created"] = datetime(2026, 11, 11)
    rows.loc[rows["wo"] == "4", "date_created"] = datetime(2026, 11, 10)
    classified = classify_reactive_failures(rows, DEFAULT_RULES, pd.DataFrame())
    row = summarize_reactive_failures(classified, date(2026, 12, 10), 0.65).iloc[0]
    assert row["Potential WOs 7 days"] == 2
    assert row["Potential WOs 30 days"] == 3
    assert row["Signal"] == "Potential chronic - Needs review"
    assert "4" not in row["Work orders"]


def test_rules_are_editable_and_invalid_rules_fail_explicitly():
    rules = {"categories": {"Drive fault": ["trip", "tripped"]},
             "equipment_terms": {"drive": ["servo"]}, "similarity_threshold": 0.6}
    classified = classify_reactive_failures(
        pd.DataFrame([_wo("1", "01", "servo trip", 9)]), rules, pd.DataFrame())
    assert classified.iloc[0]["Category"] == "Drive fault"
    with pytest.raises(ValueError):
        validate_rules({**rules, "similarity_threshold": 1.5})


def test_generic_tasks_use_completion_notes_to_compare_symptoms():
    rows = pd.DataFrame([
        _wo("1", "001", "equipment fault", 7, notes="motor jammed near inlet"),
        _wo("2", "001", "equipment fault", 8, notes="motor stuck near outlet"),
    ])
    classified = classify_reactive_failures(rows, DEFAULT_RULES, pd.DataFrame())
    assert summarize_reactive_failures(classified, date(2026, 12, 10), 0.95).empty


def test_negated_symptom_and_conflicting_tl_are_never_grouped():
    rows = pd.DataFrame([
        _wo("1", "001", "motor jammed", 7),
        _wo("2", "001", "motor not jammed", 8),
        _wo("3", "001", "motor jammed", 9),
        _wo("3", "002", "motor jammed", 9),
    ])
    classified = classify_reactive_failures(rows, DEFAULT_RULES, pd.DataFrame()).set_index("WO")
    assert classified.loc["2", "Review status"] == "Needs review"
    assert classified.loc["3", "Review status"] == "Needs review"
    assert not classified.loc["3", "TL"]
    assert summarize_reactive_failures(classified.reset_index(), date(2026, 12, 10), 0.65).empty


def test_rules_and_supervisor_corrections_are_audited():
    engine = create_db_engine(":memory:")
    init_db(engine)
    rules = {"categories": {"Drive fault": ["trip", "tripped"]},
             "equipment_terms": {"drive": ["servo"]}, "similarity_threshold": 0.6}
    save_failure_rules(engine, "FA", rules, "Supervisor", "Define terminology")
    assert get_app_settings(engine)["daily_failure_rules_FA"] == rules
    with pytest.raises(ValueError):
        save_failure_review(engine, "FA", "1", "Unknown", "fingerprint", "Supervisor", "Review", rules)
    save_failure_review(engine, "FA", "1", "Drive fault", "fingerprint", "Supervisor", "Review", rules)
    assert load_failure_reviews(engine, "FA").iloc[0]["category"] == "Drive fault"
    with engine.connect() as conn:
        assert len(conn.execute(select(DailyFailureAudit)).all()) == 2


def test_failure_rules_require_existing_protected_access():
    engine = create_db_engine(":memory:")
    init_db(engine)
    session = {}
    save_page_password(engine, session, "secret", "secret", is_admin=True)
    with pytest.raises(PermissionError):
        save_failure_rules(engine, "FA", DEFAULT_RULES, "Supervisor", "Review")
    unlock_pages(engine, session, "secret", is_admin=True)
    with page_operation_access(engine, session, True):
        save_failure_rules(engine, "FA", DEFAULT_RULES, "Supervisor", "Review")
    assert get_app_settings(engine)["daily_failure_rules_FA"] == DEFAULT_RULES
