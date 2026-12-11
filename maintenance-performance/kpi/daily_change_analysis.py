"""Local, deliberately conservative work-order text triage."""
from __future__ import annotations

import hashlib
import re

import pandas as pd

from kpi.first_time_fix import reactive_wo_mask


CHANGE_TERMS = {
    "Robot position": r"\brobot(?:ic)?\b.*\b(?:positions?|points?|paths?|program|teach)\b|\b(?:positions?|points?|paths?|teach)\b.*\brobot\b",
    "PLC logic": r"\bplc\b|\bladder logic\b",
    "Equipment recipe": r"\brecip(?:e|es)\b",
    "Torque parameter": r"\btorque\b",
    "Weld setting": r"\bweld(?:ing)?\b",
    "Dispense parameter": r"\bdispens(?:e|ing|er)\b",
    "Tooling": r"\btool(?:ing|s?)\b|\bfixture\b",
    "Inspection limit": r"\binspection\b|\btolerance\b|\bspecification\b",
}
CHANGE_ACTION = re.compile(
    r"\b(?:adjust(?:ed|ment|ing)?|chang(?:e|ed|ing)|modif(?:y|ied|ication)|"
    r"alter(?:ed)?|updat(?:e|ed)|reprogram(?:med)?|set(?:ting)?|reset|teach|taught|"
    r"calibrat(?:e|ed|ion)|deviat(?:ion|e)|override|bypass)\b", re.I)


def _text(value) -> str:
    return "" if value is None or pd.isna(value) else str(value).strip()


def classify_work_orders(orders: pd.DataFrame) -> pd.DataFrame:
    """Return one row per WO; text matches are suggestions, never approvals."""
    columns = ["WO", "Equipment TL#", "Parent asset", "Status", "Classifications",
               "Potential change areas", "Supporting evidence", "Source fingerprint"]
    if orders.empty:
        return pd.DataFrame(columns=columns)
    orders = orders.loc[reactive_wo_mask(orders["wo_type"])]
    rows = []
    for wo, group in orders.groupby("wo", sort=True, dropna=False):
        types = " ".join(_text(v) for v in group["wo_type"])
        evidence = list(dict.fromkeys(
            f"{label}: {_text(value)}" for _, row in group.iterrows()
            for label, value in (("Task", row.get("task_description")), ("Completion", row.get("completion_notes")))
            if _text(value)))
        text = " ".join(evidence)
        areas = [label for label, pattern in CHANGE_TERMS.items() if re.search(pattern, text, re.I)]
        changed = bool(areas and CHANGE_ACTION.search(text))
        classes = []
        if re.search(r"\b(?:reactive|breakdown|repair|failure)\b", types + " " + text, re.I):
            classes.append("Breakdown")
        if re.search(r"\b(?:pm|preventive|preventative|routine)\b", types + " " + text, re.I):
            classes.append("Routine maintenance")
        if changed or re.search(r"\b(?:process adjustment|adjust(?:ed|ment|ing)? (?:the )?process)\b", text, re.I):
            classes.append("Process adjustment (suspected)")
        if re.search(r"\b(?:deviation|deviate|override|bypass|out of spec)\b", text, re.I):
            classes.append("Potential deviation")
        def values(column):
            return "; ".join(dict.fromkeys(_text(v) for v in group[column] if _text(v)))
        fingerprint = hashlib.sha256(repr((sorted(_text(v) for v in group["tl"]),
                                           sorted(_text(v) for v in group["parent_asset"]),
                                           sorted(_text(v) for v in group["wo_type"]),
                                           sorted(evidence))).encode("utf-8")).hexdigest()
        rows.append({"WO": _text(wo), "Equipment TL#": values("tl"), "Parent asset": values("parent_asset"),
                     "Status": values("status") or "Unknown", "Classifications": "; ".join(classes) or "Unclassified",
                     "Potential change areas": "; ".join(areas) if changed else "",
                     "Supporting evidence": "\n".join(evidence), "Source fingerprint": fingerprint})
    return pd.DataFrame(rows, columns=columns)
