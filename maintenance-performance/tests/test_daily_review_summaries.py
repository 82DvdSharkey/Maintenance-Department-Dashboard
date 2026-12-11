from datetime import date, datetime
from io import BytesIO
import json
from types import SimpleNamespace

import pandas as pd
import pytest
from pypdf import PdfReader
from sqlalchemy import select

from database.database import create_db_engine, get_app_settings, init_db
from database.daily_repository import load_change_reviews, load_daily_review_orders, load_failure_orders, save_change_review
from database.daily_repository import load_failure_reviews
from database.ftf_repository import load_daily_ftf_scope
from database.models import (
    DailyChangeReviewHistory, DailySourceImport, DailyWorkOrder, FTFIncident, FTFIncidentSource,
    FTFRelationshipReview,
)
from kpi.daily_change_analysis import classify_work_orders
from kpi.recurring_failures import build_recurring_watchlist
from pages.daily_dashboard import _process_change_table
from reporting.daily_dashboard_pdf import DailyDashboardPdf, build_daily_dashboard_pdf


def test_classification_combines_labor_rows_and_never_approves():
    rows = pd.DataFrame([
        {"wo": "1", "wo_type": "Reactive", "tl": "001", "parent_asset": "A", "status": "Open",
         "task_description": "Robot position adjusted", "completion_notes": ""},
        {"wo": "1", "wo_type": "Reactive-ENG", "tl": "001", "parent_asset": "A", "status": "Open",
         "task_description": "Routine PM inspect tooling", "completion_notes": "PLC logic bypass"},
    ])
    result = classify_work_orders(rows).iloc[0]
    assert all(value in result["Classifications"] for value in
               ("Breakdown", "Routine maintenance", "Process adjustment (suspected)", "Potential deviation"))
    assert "Robot position" in result["Potential change areas"]
    assert "PLC logic" in result["Potential change areas"]
    assert "approved" not in result["Classifications"].lower()


def test_classification_filters_types_before_grouping_or_reading_notes():
    types = ["Reactive", "rEaCtIvE-controls", "xReactive-y", "Reactive-ENG", "Reactive-O.E.",
             "Reactive-Process Checks", None, "PM", "Repair"]
    rows = [{"wo": str(i), "wo_type": kind, "tl": "001", "parent_asset": "A", "status": "Open",
             "task_description": "PLC logic changed", "completion_notes": ""} for i, kind in enumerate(types)]
    rows.append({"wo": "0", "wo_type": "PM", "tl": "001", "parent_asset": "A", "status": "Open",
                 "task_description": "Weld settings changed", "completion_notes": "Unapproved deviation"})
    result = classify_work_orders(pd.DataFrame(rows))
    assert set(result["WO"]) == {str(i) for i in range(6)}
    assert result["WO"].nunique() == len(result)
    row = result.set_index("WO").loc["0"]
    assert "PLC logic" in row["Potential change areas"]
    assert "Weld" not in row["Supporting evidence"]
    assert "Potential deviation" not in row["Classifications"]


def test_open_work_and_audited_review_validation():
    engine = create_db_engine(":memory:")
    init_db(engine)
    with engine.begin() as conn:
        import_id = conn.execute(DailySourceImport.__table__.insert().values(
            department="FA", source="fiix", filename="test.csv", full_path="test.csv", file_hash="hash",
            imported_at=datetime(2026, 12, 1), status="success")).inserted_primary_key[0]
        for wo, created, completed in (("open", datetime(2026, 1, 1), None),
                                       ("completed", datetime(2026, 11, 1), datetime(2026, 12, 1)),
                                       ("old", datetime(2026, 1, 1), datetime(2026, 1, 2)),
                                       ("closed-undated", datetime(2026, 1, 1), None)):
            conn.execute(DailyWorkOrder.__table__.insert().values(
                import_id=import_id, department="FA", wo=wo, row_fingerprint=wo, row_identity=wo,
                date_created=created, date_completed=completed, wo_type="Reactive",
                status="Closed" if wo == "closed-undated" else None))
        conn.execute(DailyWorkOrder.__table__.insert().values(
            import_id=import_id, department="FA", wo="completed", row_fingerprint="stale", row_identity="stale",
            date_created=datetime(2026, 11, 1), status="Open"))
    orders = load_daily_review_orders(engine, "FA", date(2026, 11, 10), date(2026, 12, 10))
    assert set(orders.wo) == {"open", "completed"}
    assert len(orders) == 2
    fields = {"decision": "Approved deviation", "validation_status": "Pending", "evidence": "Reviewed source",
              "described_change": "Position adjusted",
              "source_fingerprint": "prior-source"}
    with pytest.raises(ValueError, match="approval reference"):
        save_change_review(engine, "FA", "open", fields, "Reviewer", "Review")
    fields["approval_reference"] = "DEV-12"
    save_change_review(engine, "FA", "open", fields, "Reviewer", "Review")
    fields["validation_status"] = "Validated"
    save_change_review(engine, "FA", "open", fields, "Reviewer", "Validation")
    assert load_change_reviews(engine, "FA").iloc[0]["approval_reference"] == "DEV-12"
    stale = _process_change_table(orders, load_change_reviews(engine, "FA"))
    assert "Outdated review" in stale.loc[stale["WO"] == "open", "Reviewer decision"].iloc[0]
    with engine.connect() as conn:
        assert len(conn.execute(select(DailyChangeReviewHistory)).all()) == 2


def test_order_loaders_filter_reactive_before_resolving_open_work():
    engine = create_db_engine(":memory:")
    init_db(engine)
    with engine.begin() as conn:
        import_id = conn.execute(DailySourceImport.__table__.insert().values(
            department="FA", source="fiix", filename="test.csv", full_path="test.csv",
            imported_at=datetime(2026, 12, 1), status="success")).inserted_primary_key[0]
        for index, (wo, kind, completed) in enumerate((
                ("A", "pre-rEaCtIvE-controls", None),
                ("A", "PM", datetime(2026, 12, 5)),
                ("B", "Reactive-ENG", datetime(2026, 12, 5)),
                ("C", None, None),
                ("D", "PM", None))):
            conn.execute(DailyWorkOrder.__table__.insert().values(
                import_id=import_id, department="FA", wo=wo, wo_type=kind,
                date_created=datetime(2026, 12, 1), date_completed=completed,
                task_description="PLC logic changed", row_fingerprint=str(index), row_identity=str(index)))
    args = (engine, "FA", date(2026, 11, 11), date(2026, 12, 10))
    for rows in (load_daily_review_orders(*args), load_failure_orders(*args)):
        assert set(rows["wo"]) == {"A", "B"}
        assert len(rows) == 2
        assert rows.set_index("wo").loc["A", "wo_type"] == "pre-rEaCtIvE-controls"


def test_recurrence_counts_distinct_incidents_not_source_links_and_separates_suspicions():
    def incident(ident, day, tl="TL-1"):
        return {"incident_id": ident, "asset_tl": tl, "component": "Gripper", "failure_mode": "Jam",
                "intervention_start": datetime(2026, 12, day), "reviewed_at": datetime(2026, 12, day),
                "outcome": None}
    incidents = pd.DataFrame([incident("a", 1), incident("b", 6), incident("c", 8), incident("other", 9, "TL-2")])
    sources = pd.DataFrame([
        {"incident_id": "a", "source": "fiix", "source_key": "1"},
        {"incident_id": "a", "source": "fiix", "source_key": "2"},
        {"incident_id": "a", "source": "ignition", "source_key": "3"},
        {"incident_id": "c", "source": "fiix", "source_key": "4"},
        {"incident_id": "other", "source": "fiix", "source_key": "5"},
    ])
    rels = pd.DataFrame([
        {"anchor_incident_id": "a", "related_incident_id": "b", "decision": "Confirmed related repeat",
         "event_source": "fiix", "event_key": "2"},
        {"anchor_incident_id": "a", "related_incident_id": "b", "decision": "Confirmed related repeat",
         "event_source": "fiix", "event_key": "2"},
    ])
    orders = pd.DataFrame([{"wo": str(n), "tl": "TL-1" if n != 5 else "TL-2", "parent_asset": "Line A",
                            "wo_type": "Reactive"}
                           for n in (1, 2, 4, 5)])
    result = build_recurring_watchlist(incidents, sources, rels, orders, pd.DataFrame(), date(2026, 12, 10), 1, 2)
    row = result[result["Equipment TL#"] == "TL-1"].iloc[0]
    assert row["Confirmed 7 days"] == 1
    assert row["Confirmed 30 days"] == 1
    assert row["Suspected 7 days"] == 1
    assert row["Alert"] == "Threshold reached"


def test_recurrence_collapses_same_intervention_and_excludes_independent_review():
    incidents = pd.DataFrame([
        {"incident_id": name, "asset_tl": "01", "component": "Valve", "failure_mode": "Leak",
         "intervention_start": datetime(2026, 12, day), "reviewed_at": datetime(2026, 12, day), "outcome": None}
        for name, day in (("a", 1), ("b", 6), ("c", 6), ("d", 8))
    ])
    sources = pd.DataFrame([{"incident_id": i, "source": "fiix", "source_key": i} for i in ("a", "b", "c", "d")])
    relationships = pd.DataFrame([
        {"anchor_incident_id": anchor, "related_incident_id": related, "decision": decision,
         "event_source": "fiix", "event_key": related}
        for anchor, related, decision in (("a", "b", "Confirmed related repeat"),
                                          ("a", "c", "Confirmed related repeat"),
                                          ("b", "c", "Same initial intervention"),
                                          ("a", "d", "Independent failure"),
                                          ("b", "d", "Independent failure"),
                                          ("c", "d", "Independent failure"))
    ])
    orders = pd.DataFrame([{"wo": name, "tl": "01", "parent_asset": "A", "wo_type": "Reactive"}
                           for name in ("a", "b", "c", "d")])
    row = build_recurring_watchlist(incidents, sources, relationships, orders, pd.DataFrame(),
                                   date(2026, 12, 10), 1, 3).iloc[0]
    assert row["Confirmed 7 days"] == 1
    assert row["Suspected 7 days"] == 0


def test_department_scope_follows_linked_repeats_but_not_independent_failures():
    incidents = pd.DataFrame([
        {"incident_id": name, "asset_tl": "01", "component": "Valve", "failure_mode": "Leak",
         "intervention_start": datetime(2026, 12, day), "reviewed_at": datetime(2026, 12, day), "outcome": None}
        for name, day in (("a", 1), ("b", 5), ("c", 7), ("other", 8))
    ])
    sources = pd.DataFrame([{"incident_id": name, "source": "fiix", "source_key": name.upper()}
                            for name in ("a", "b", "c")])
    relationships = pd.DataFrame([
        {"anchor_incident_id": anchor, "related_incident_id": related, "decision": decision,
         "event_source": "fiix", "event_key": related.upper()}
        for anchor, related, decision in (("b", "c", "Confirmed related repeat"),
                                          ("a", "b", "Confirmed related repeat"),
                                          ("a", "other", "Independent failure"))
    ])
    orders = pd.DataFrame([{"wo": name, "tl": "01", "parent_asset": "A", "wo_type": "Reactive"}
                           for name in ("A", "B", "C")])
    row = build_recurring_watchlist(incidents, sources, relationships, orders, pd.DataFrame(),
                                   date(2026, 12, 10), 2, 3).iloc[0]
    assert row["Confirmed 7 days"] == 2
    assert row["Suspected 7 days"] == 0


def test_recurrence_requires_reactive_work_orders_and_deduplicates_wo_numbers():
    incidents = pd.DataFrame([
        {"incident_id": name, "asset_tl": "01", "component": "Valve", "failure_mode": "Leak",
         "intervention_start": datetime(2026, 12, day), "reviewed_at": datetime(2026, 12, day), "outcome": None}
        for name, day in (("a", 1), ("b", 6), ("duplicate", 7), ("nonreactive", 8),
                          ("missing", 8), ("ignition_only", 9))
    ])
    sources = pd.DataFrame([
        {"incident_id": "a", "source": "fiix", "source_key": "A"},
        {"incident_id": "a", "source": "fiix", "source_key": "B"},
        {"incident_id": "duplicate", "source": "fiix", "source_key": "B"},
        {"incident_id": "a", "source": "fiix", "source_key": "C"},
        {"incident_id": "missing", "source": "fiix", "source_key": "D"},
        {"incident_id": "a", "source": "ignition", "source_key": "I"},
    ])
    relationships = pd.DataFrame([
        {"anchor_incident_id": "a", "related_incident_id": related, "decision": "Confirmed related repeat",
         "event_source": source, "event_key": key}
        for related, source, key in (("b", "fiix", "B"), ("duplicate", "fiix", "B"),
                                     ("nonreactive", "fiix", "C"), ("ignition_only", "ignition", "I"))
    ])
    orders = pd.DataFrame([
        {"wo": wo, "tl": "01", "parent_asset": "A", "wo_type": kind}
        for wo, kind in (("A", "Reactive"), ("B", "pre-rEaCtIvE-controls"), ("B", "Reactive"),
                         ("C", "PM"), ("D", None))
    ])
    result = build_recurring_watchlist(incidents, sources, relationships, orders, pd.DataFrame(),
                                      date(2026, 12, 10), 1, 2)
    assert len(result) == 1
    row = result.iloc[0]
    assert row["Confirmed 7 days"] == 1
    assert row["Suspected 7 days"] == 0
    assert row["Fiix work orders (including suspected)"] == "A, B"
    assert row["Ignition calls (including suspected)"] == ""
    assert row["Most recent failure"] == "2026-12-07"


def test_daily_ftf_query_loads_department_links_and_transitive_relationships():
    engine = create_db_engine(":memory:")
    init_db(engine)
    now = datetime(2026, 12, 10)
    with engine.begin() as conn:
        import_id = conn.execute(DailySourceImport.__table__.insert().values(
            department="FA", source="fiix", filename="test.csv", full_path="test.csv",
            imported_at=now, status="success")).inserted_primary_key[0]
        conn.execute(DailyWorkOrder.__table__.insert().values(
            import_id=import_id, department="FA", wo="A", tl="1", wo_type="pre-rEaCtIvE-controls",
            row_fingerprint="A", row_identity="A"))
        conn.execute(DailyWorkOrder.__table__.insert().values(
            import_id=import_id, department="FA", wo="UNRELATED", tl="1", wo_type="PM",
            row_fingerprint="X", row_identity="X"))
        for incident_id in ("a", "b", "c", "independent", "unrelated"):
            conn.execute(FTFIncident.__table__.insert().values(
                incident_id=incident_id, asset_tl="1", created_at=now, updated_at=now))
            conn.execute(FTFIncidentSource.__table__.insert().values(
                incident_id=incident_id, source="fiix", source_key=incident_id.upper(), linked_at=now))
        for anchor, related, decision in (("a", "b", "Confirmed related repeat"),
                                          ("c", "b", "Confirmed related repeat"),
                                          ("a", "independent", "Independent failure")):
            conn.execute(FTFRelationshipReview.__table__.insert().values(
                anchor_incident_id=anchor, related_incident_id=related, event_source="fiix",
                event_key=related, decision=decision, reason="Review", reviewer="Reviewer", reviewed_at=now))
    incidents, sources = load_daily_ftf_scope(engine, "FA")
    assert set(incidents["incident_id"]) == {"a", "b", "c"}
    assert set(sources["incident_id"]) == {"a", "b", "c"}
    assert load_daily_ftf_scope(engine, "SMT")[0].empty

def test_daily_dashboard_renders_both_summaries_with_empty_database(tmp_path):
    from streamlit.testing.v1 import AppTest

    engine = create_db_engine(tmp_path / "test.db")
    init_db(engine)
    app = AppTest.from_string(
        "import streamlit as st\nfrom pages.daily_dashboard import render\nrender(st.session_state['ctx'])",
        default_timeout=30)
    app.session_state["ctx"] = SimpleNamespace(engine=engine)
    app.run()
    assert not app.exception
    labels = [element.value for element in app.subheader]
    assert "Recurring Failure Summary" in labels
    assert "Process Change & Deviation Summary" in labels


def test_process_review_form_saves_local_review(tmp_path):
    from streamlit.testing.v1 import AppTest

    engine = create_db_engine(tmp_path / "test.db")
    init_db(engine)
    with engine.begin() as conn:
        import_id = conn.execute(DailySourceImport.__table__.insert().values(
            department="FA", source="fiix", filename="test.csv", full_path="test.csv",
            imported_at=datetime.now(), status="success")).inserted_primary_key[0]
        conn.execute(DailyWorkOrder.__table__.insert().values(
            import_id=import_id, department="FA", wo="W1", wo_type="Reactive", tl="TL-1",
            parent_asset="Line A", task_description="Adjusted robot position", status="Open",
            date_created=datetime.now(), row_fingerprint="a", row_identity="a"))
    app = AppTest.from_string(
        "import streamlit as st\nfrom pages.daily_dashboard import render\nrender(st.session_state['ctx'])",
        default_timeout=30)
    app.session_state["ctx"] = SimpleNamespace(engine=engine)
    app.run()
    assert not app.exception
    next(widget for widget in app.selectbox if widget.label == "Reviewer decision").select("Confirmed change")
    next(widget for widget in app.text_area if widget.label == "Described change").set_value("Position adjusted")
    next(widget for widget in app.text_area if widget.label == "Supporting review evidence").set_value("Source reviewed")
    next(widget for widget in app.text_input if widget.label == "Reviewer name").set_value("Reviewer")
    next(widget for widget in app.text_input if widget.label == "Reason for review or correction").set_value("Review")
    next(widget for widget in app.button if widget.label == "Save process-change review").click().run()
    assert not app.exception
    assert load_change_reviews(engine, "FA").iloc[0]["decision"] == "Confirmed change"


def test_failure_category_review_form_saves_audited_correction(tmp_path):
    from streamlit.testing.v1 import AppTest

    engine = create_db_engine(tmp_path / "test.db")
    init_db(engine)
    with engine.begin() as conn:
        import_id = conn.execute(DailySourceImport.__table__.insert().values(
            department="FA", source="fiix", filename="test.csv", full_path="test.csv",
            imported_at=datetime.now(), status="success")).inserted_primary_key[0]
        conn.execute(DailyWorkOrder.__table__.insert().values(
            import_id=import_id, department="FA", wo="W1", wo_type="Reactive", tl="TL-1",
            parent_asset="Line A", task_description="motor jammed", status="Open",
            date_created=datetime.now(), row_fingerprint="a", row_identity="a"))
    app = AppTest.from_string(
        "import streamlit as st\nfrom pages.daily_dashboard import render\nrender(st.session_state['ctx'])",
        default_timeout=30)
    app.session_state["ctx"] = SimpleNamespace(engine=engine, is_admin=True)
    app.run()
    assert not app.exception
    next(widget for widget in app.selectbox if widget.label == "Corrected failure category").select("Leak")
    next(widget for widget in app.text_input if widget.label == "Failure reviewer").set_value("Supervisor")
    next(widget for widget in app.text_input if widget.label == "Reason for category review").set_value("Reviewed")
    next(widget for widget in app.button if widget.label == "Save failure category").click().run()
    assert not app.exception
    assert load_failure_reviews(engine, "FA").iloc[0]["category"] == "Leak"


def test_failure_rules_form_saves_department_rules(tmp_path):
    from streamlit.testing.v1 import AppTest

    engine = create_db_engine(tmp_path / "test.db")
    init_db(engine)
    app = AppTest.from_string(
        "import streamlit as st\nfrom pages.daily_dashboard import render\nrender(st.session_state['ctx'])",
        default_timeout=30)
    app.session_state["ctx"] = SimpleNamespace(engine=engine, is_admin=True)
    app.run()
    rules = {"categories": {"Drive fault": ["trip"]},
             "equipment_terms": {"drive": ["servo"]}, "similarity_threshold": 0.6}
    next(widget for widget in app.text_area if widget.label == "Classification rules (JSON)").set_value(json.dumps(rules))
    next(widget for widget in app.text_input if widget.label == "Rules reviewer").set_value("Supervisor")
    next(widget for widget in app.text_input if widget.label == "Reason for rules change").set_value("Update rules")
    next(widget for widget in app.button if widget.label == "Save classification rules").click().run()
    assert not app.exception
    assert get_app_settings(engine)["daily_failure_rules_FA"] == rules


def test_daily_pdf_contains_all_summary_rows():
    data = DailyDashboardPdf(
        department="FA", report_day=date(2026, 12, 10), shift="All shifts", parent="All parent assets",
        availability={}, target=80, green_target=90, status_colors={}, shift_counts=pd.DataFrame(),
        category_colors={}, lines=pd.DataFrame(columns=["parent_asset", "availability_pct", "unplanned_downtime_hours"]),
        reactive=pd.DataFrame(columns=["parent_asset", "sub_asset", "wo"]), top_assets=[],
        recurring_failures=pd.DataFrame({"TL": [f"TL-{n}" for n in range(35)]}),
        process_changes=pd.DataFrame({"WO": ["WO-review"], "Reviewer decision": ["Suspected"]}),
        failure_intelligence=pd.DataFrame({"TL": ["001"], "Signal": ["Potential repeat - Needs review"]}),
        failure_unmapped=pd.DataFrame({"WO": ["WO-unmapped"]}))
    text = "\n".join(page.extract_text() for page in PdfReader(BytesIO(build_daily_dashboard_pdf(data))).pages)
    assert "Recurring Failure Summary" in text
    assert "TL-34" in text
    assert "Process Change & Deviation Summary" in text
    assert "WO-review" in text
    assert "Reactive Failure Intelligence" in text
    assert "WO-unmapped" in text
