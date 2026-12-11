"""Conservative, local work-order symptom triage; suggestions are not incident confirmations."""
from __future__ import annotations

from datetime import date, timedelta
from difflib import SequenceMatcher
import hashlib
import json
import re

import pandas as pd

from kpi.first_time_fix import reactive_wo_mask
from kpi.ftf_incidents import normalize_tl

DEFAULT_RULES = {
    "categories": {
        "Jammed or stuck": ["jam", "jammed", "jamming", "stuck", "seized", "binding"],
        "Leak": ["leak", "leaking", "leakage"],
        "Overheating": ["overheat", "overheated", "overheating", "over temperature"],
        "No power": ["no power", "power loss", "power failure"],
        "Sensor fault": ["sensor fault", "sensor failure", "sensor failed", "sensor not detecting"],
    },
    "equipment_terms": {
        "sensor": ["sensor", "photo eye", "photoeye", "proximity sensor"],
        "motor": ["motor", "drive motor"],
        "valve": ["valve", "solenoid"],
        "cylinder": ["cylinder", "actuator"],
        "conveyor": ["conveyor", "belt"],
        "robot": ["robot", "robotic"],
    },
    "similarity_threshold": 0.65,
}

_STOPWORDS = {"a", "an", "the", "and", "or", "to", "of", "on", "in", "at", "for", "was", "is", "not",
              "found", "checked", "repair", "repaired", "replaced", "replace", "fixed", "adjusted", "equipment"}


def validate_rules(rules: dict) -> dict:
    if not isinstance(rules, dict) or set(rules) != {"categories", "equipment_terms", "similarity_threshold"}:
        raise ValueError("Rules must contain categories, equipment_terms and similarity_threshold.")
    for key in ("categories", "equipment_terms"):
        mapping = rules[key]
        if not isinstance(mapping, dict) or not mapping:
            raise ValueError(f"{key} must be a non-empty object.")
        for name, terms in mapping.items():
            if not isinstance(name, str) or not name.strip() or not isinstance(terms, list) or not terms:
                raise ValueError(f"Every {key} entry needs a name and a non-empty list of terms.")
            if any(not isinstance(term, str) or not term.strip() for term in terms):
                raise ValueError(f"Every {key} term must be non-empty text.")
    threshold = rules["similarity_threshold"]
    if isinstance(threshold, bool) or not isinstance(threshold, (int, float)) or not 0 <= threshold <= 1:
        raise ValueError("similarity_threshold must be between 0 and 1.")
    return rules


def _text(value) -> str:
    return "" if value is None or pd.isna(value) else str(value).strip()


def _has_term(text: str, term: str) -> bool:
    return bool(re.search(r"(?<!\w)" + re.escape(term.casefold()) + r"(?!\w)", text))


def _positive_term(text: str, term: str) -> bool:
    for match in re.finditer(r"(?<!\w)" + re.escape(term.casefold()) + r"(?!\w)", text):
        prefix = re.split(r"[.;!?\n]", text[:match.start()])[-1]
        if not re.search(r"\b(?:no|not|never|without)\s+(?:\w+\s+){0,2}$", prefix):
            return True
    return False


def _matching(text: str, mapping: dict[str, list[str]], *, positive: bool = False) -> list[str]:
    matcher = _positive_term if positive else _has_term
    return [name for name, terms in mapping.items() if any(matcher(text, term) for term in terms)]


def _signature(text: str, category: str, component: str, rules: dict) -> str:
    for mapping, name, replacement in ((rules["categories"], category, "symptom"),
                                       (rules["equipment_terms"], component, "component")):
        for term in sorted(mapping.get(name, []), key=len, reverse=True):
            text = re.sub(r"(?<!\w)" + re.escape(term.casefold()) + r"(?!\w)", replacement, text)
    tokens = {word for word in re.findall(r"[a-z0-9]+", text) if word not in _STOPWORDS}
    return " ".join(sorted(tokens))


def classify_reactive_failures(orders: pd.DataFrame, rules: dict, reviews: pd.DataFrame) -> pd.DataFrame:
    """Classify each WO once; missing or conflicting TLs and dates remain review-only."""
    validate_rules(rules)
    columns = ["WO", "TL", "TL key", "Category", "Component", "Created", "Symptoms",
               "Completion notes", "Review status", "Source fingerprint", "Signature"]
    if orders.empty:
        return pd.DataFrame(columns=columns)
    orders = orders.loc[reactive_wo_mask(orders["wo_type"])]
    saved = {str(r["wo"]): r for r in reviews.to_dict("records")} if not reviews.empty else {}
    rows = []
    for wo, group in orders.groupby("wo", sort=True, dropna=False):
        tls = {normalize_tl(v) for v in group["tl"] if normalize_tl(v)}
        tl = next((_text(v) for v in group["tl"] if normalize_tl(v)), "") if len(tls) == 1 else ""
        tasks = list(dict.fromkeys(_text(v) for v in group["task_description"] if _text(v)))
        notes = list(dict.fromkeys(_text(v) for v in group["completion_notes"] if _text(v)))
        symptoms, actions = " | ".join(tasks), " | ".join(notes)
        combined = " ".join(tasks + notes).casefold()
        categories = _matching(combined, rules["categories"], positive=True)
        components = _matching(combined, rules["equipment_terms"])
        dates = pd.to_datetime(group["date_created"], errors="coerce").dropna()
        created = dates.min().date() if not dates.empty else None
        fingerprint = hashlib.sha256(json.dumps(
            [sorted(tls), sorted(tasks), sorted(notes), str(created)], ensure_ascii=True).encode()).hexdigest()
        review = saved.get(str(wo))
        stale = bool(review and review.get("source_fingerprint") != fingerprint)
        if review and not stale:
            category = review["category"]
            status = ("Supervisor classified" if category in rules["categories"] else
                      "Not a failure" if category == "Not a failure" else "Needs review")
        else:
            category = categories[0] if len(categories) == 1 else ""
            status = "Needs review" if stale or len(categories) != 1 or len(components) > 1 else "Rule suggestion"
        component = components[0] if len(components) == 1 else ""
        if not tl or not created:
            status = "Needs review"
        task_text = " ".join(tasks).casefold()
        signature_text = task_text
        if category and category not in _matching(task_text, rules["categories"], positive=True):
            signature_text = " ".join(tasks + notes).casefold()
        rows.append({"WO": _text(wo), "TL": tl, "TL key": normalize_tl(tl), "Category": category,
                     "Component": component, "Created": created, "Symptoms": symptoms,
                     "Completion notes": actions, "Review status": status, "Source fingerprint": fingerprint,
                     "Signature": _signature(signature_text, category, component, rules)})
    return pd.DataFrame(rows, columns=columns)


def summarize_reactive_failures(classified: pd.DataFrame, report_day: date, threshold: float,
                                repeat_threshold: int = 2, chronic_threshold: int = 3) -> pd.DataFrame:
    """Identify possible patterns without asserting distinct incidents or FTF outcomes."""
    columns = ["TL", "Failure category", "Equipment term", "Potential WOs 7 days", "Potential WOs 30 days",
               "Signal", "Occurrence dates (WO created)", "Work orders", "Symptoms",
               "Completion notes (possible corrective actions)"]
    if classified.empty:
        return pd.DataFrame(columns=columns)
    eligible = classified[
        classified["TL key"].notna() & classified["Created"].notna() & classified["Category"].ne("") &
        classified["Review status"].isin(["Rule suggestion", "Supervisor classified"]) &
        classified["Created"].map(lambda d: bool(d and report_day - timedelta(days=29) <= d <= report_day))
    ]
    output = []
    for (_tl, category, component), group in eligible.groupby(["TL key", "Category", "Component"], dropna=False):
        clusters: list[list[dict]] = []
        for row in sorted(group.to_dict("records"), key=lambda r: (r["Created"], r["WO"])):
            matched = next((cluster for cluster in clusters if all(
                SequenceMatcher(None, row["Signature"], other["Signature"]).ratio() >= threshold
                for other in cluster)), None)
            if matched is None:
                clusters.append([row])
            else:
                matched.append(row)
        for cluster in clusters:
            recent = [r for r in cluster if r["Created"] >= report_day - timedelta(days=6)]
            if len(recent) < repeat_threshold and len(cluster) < chronic_threshold:
                continue
            unique = lambda key: " | ".join(dict.fromkeys(_text(r[key]) for r in cluster if _text(r[key])))
            output.append({"TL": cluster[0]["TL"], "Failure category": category,
                           "Equipment term": component or "Not identified", "Potential WOs 7 days": len(recent),
                           "Potential WOs 30 days": len(cluster),
                           "Signal": ("Potential chronic - Needs review" if len(cluster) >= chronic_threshold
                                      else "Potential repeat - Needs review"),
                           "Occurrence dates (WO created)": unique("Created"), "Work orders": unique("WO"),
                           "Symptoms": unique("Symptoms"),
                           "Completion notes (possible corrective actions)": unique("Completion notes")})
    return pd.DataFrame(output, columns=columns)
