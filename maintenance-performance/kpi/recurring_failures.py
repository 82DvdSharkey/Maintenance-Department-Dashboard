"""Recurring-failure watchlist based only on reviewed incident relationships."""
from __future__ import annotations

from datetime import date, timedelta

import pandas as pd

from kpi.first_time_fix import reactive_wo_mask
from kpi.ftf_incidents import normalize_tl, potential_repeat


def build_recurring_watchlist(incidents: pd.DataFrame, sources: pd.DataFrame, relationships: pd.DataFrame,
                              daily_orders: pd.DataFrame, actions: pd.DataFrame, report_day: date,
                              threshold_7: int, threshold_30: int) -> pd.DataFrame:
    columns = ["Equipment TL#", "Parent asset", "Component", "Failure mode", "Confirmed 7 days",
               "Confirmed 30 days", "Suspected 7 days", "Suspected 30 days", "Most recent failure",
               "Fiix work orders (including suspected)", "Ignition calls (including suspected)",
               "Stored FTF outcome", "Incident corrective action / owner",
               "Open parent actions / owners", "Alert"]
    if incidents.empty or sources.empty or daily_orders.empty:
        return pd.DataFrame(columns=columns)
    daily_orders = daily_orders.loc[reactive_wo_mask(daily_orders["wo_type"])]
    work = {}
    for row in daily_orders.to_dict("records"):
        key = (str(row["wo"]), normalize_tl(row["tl"]))
        parent = row.get("parent_asset")
        work.setdefault(key, set())
        if pd.notna(parent) and str(parent).strip():
            work[key].add(str(parent).strip())
    by_id = {str(r["incident_id"]): r for r in incidents.to_dict("records")}
    rels = relationships.to_dict("records") if not relationships.empty else []
    related_events = {}
    for rel in rels:
        if rel["decision"] != "Independent failure" and pd.notna(rel.get("related_incident_id")):
            key = (str(rel["anchor_incident_id"]), str(rel.get("event_source")), str(rel.get("event_key")))
            related_events.setdefault(key, set()).add(str(rel["related_incident_id"]))
    parents = {}
    work_by_id = {}
    source_by_id = {}
    for row in sources.to_dict("records"):
        owner = str(row["incident_id"])
        targets = related_events.get((owner, str(row["source"]), str(row["source_key"])), {owner})
        for incident_id in targets:
            incident = by_id.get(incident_id)
            if not incident:
                continue
            if row["source"] == "fiix":
                key = (str(row["source_key"]), normalize_tl(incident.get("asset_tl")))
                if key not in work or not key[1]:
                    continue
                parents.setdefault(incident_id, set()).update(work[key])
                work_by_id.setdefault(incident_id, set()).add(key[0])
            source_by_id.setdefault(incident_id, []).append(row)
    roots = {incident_id: incident_id for incident_id in parents}
    def root(incident_id):
        while roots[incident_id] != incident_id:
            roots[incident_id] = roots[roots[incident_id]]
            incident_id = roots[incident_id]
        return incident_id
    qualified_relationships = []
    for rel in rels:
        a, b = str(rel["anchor_incident_id"]), str(rel["related_incident_id"])
        if (a not in roots or b not in roots
                or normalize_tl(by_id[a].get("asset_tl")) != normalize_tl(by_id[b].get("asset_tl"))):
            continue
        if rel.get("event_source") == "fiix":
            if str(rel.get("event_key")) not in work_by_id[b]:
                continue
        elif rel.get("event_source") != "ignition":
            continue
        qualified_relationships.append(rel)
        if rel["decision"] == "Same initial intervention":
            roots[root(b)] = root(a)
    work_owners = {}
    for incident_id, work_orders in work_by_id.items():
        for wo in work_orders:
            key = (wo, normalize_tl(by_id[incident_id].get("asset_tl")))
            if key in work_owners:
                roots[root(incident_id)] = root(work_owners[key])
            else:
                work_owners[key] = incident_id
    groups = {}
    for incident_id in parents:
        row = by_id[incident_id]
        if pd.isna(row.get("reviewed_at")) or not normalize_tl(row.get("failure_mode")):
            continue
        key = (normalize_tl(row.get("asset_tl")), normalize_tl(row.get("component")),
               normalize_tl(row.get("failure_mode")))
        groups.setdefault(key, []).append(incident_id)
    def day(incident_id):
        value = pd.to_datetime(by_id[incident_id].get("intervention_start"), errors="coerce")
        return value.date() if pd.notna(value) else None
    candidates_by_tl = {}
    for incident_id in parents:
        event_day = day(incident_id)
        if event_day and report_day - timedelta(days=29) <= event_day <= report_day:
            candidates_by_tl.setdefault(normalize_tl(by_id[incident_id].get("asset_tl")), []).append(incident_id)
    result = []
    for ids in groups.values():
        ids_set = set(ids)
        confirmed, suspected = set(), set()
        reviewed_pairs = {}
        for rel in qualified_relationships:
            a, b = str(rel["anchor_incident_id"]), str(rel["related_incident_id"])
            reviewed_pairs[frozenset((a, b))] = rel["decision"]
            if a in ids_set and b in roots and root(b) != root(a):
                if rel["decision"] in {"Confirmed related repeat", "Recurrence outside verification window"}:
                    confirmed.add(b)
                elif rel["decision"] == "Unresolved":
                    suspected.add(b)
        for a in ids:
            for b in candidates_by_tl.get(normalize_tl(by_id[a].get("asset_tl")), []):
                if root(a) == root(b) or not day(b) or not day(a) or day(b) < day(a):
                    continue
                if frozenset((a, b)) not in reviewed_pairs and potential_repeat(by_id[a], by_id[b])[0]:
                    suspected.add(b)
        suspected -= confirmed
        def in_window(values, days):
            return {root(i) for i in values if day(i) and report_day - timedelta(days=days - 1) <= day(i) <= report_day}
        c7, c30 = in_window(confirmed, 7), in_window(confirmed, 30)
        s7, s30 = in_window(suspected, 7), in_window(suspected, 30)
        s7 -= c7
        s30 -= c30
        events = [i for i in ids_set | confirmed if day(i) and day(i) <= report_day]
        if not events or (not c30 and not s30 and max(day(i) for i in events) < report_day - timedelta(days=29)):
            continue
        latest = max(events, key=day)
        current = by_id[latest]
        linked_rows = [row for i in ids_set | confirmed | suspected for row in source_by_id.get(i, [])]
        linked = pd.DataFrame(linked_rows) if linked_rows else sources.iloc[0:0]
        def source_keys(kind):
            return ", ".join(sorted(set(linked.loc[linked["source"] == kind, "source_key"].astype(str))))
        asset_names = sorted(set().union(*(parents.get(i, set()) for i in ids)))
        open_actions = []
        if not actions.empty:
            for action in actions.to_dict("records"):
                if str(action.get("parent_asset") or "").strip().casefold() in {v.casefold() for v in asset_names} \
                        and str(action.get("status") or "").strip().casefold() not in {"complete", "completed", "closed", "done"}:
                    open_actions.append(f"{action.get('action') or 'Action not specified'} (owner: {action.get('owner') or 'unassigned'})")
        outcomes = sorted({str(by_id[i].get("outcome")) for i in ids if pd.notna(by_id[i].get("outcome"))})
        corrective = []
        for i in ids:
            record = by_id[i]
            action = record.get("corrective_action")
            if pd.notna(action) and str(action).strip():
                owner = record.get("technician_name")
                if pd.isna(owner) or not str(owner).strip():
                    owner = record.get("repair_team")
                if pd.isna(owner) or not str(owner).strip():
                    owner = "unassigned"
                corrective.append(f"{action} (repair owner: {owner}; action status not recorded)")
        result.append({"Equipment TL#": current.get("asset_tl"), "Parent asset": "; ".join(asset_names) or "Unknown",
                       "Component": current.get("component") or "Not classified",
                       "Failure mode": current.get("failure_mode"), "Confirmed 7 days": len(c7),
                       "Confirmed 30 days": len(c30), "Suspected 7 days": len(s7), "Suspected 30 days": len(s30),
                       "Most recent failure": day(latest).isoformat(),
                       "Fiix work orders (including suspected)": source_keys("fiix"),
                       "Ignition calls (including suspected)": source_keys("ignition"),
                       "Stored FTF outcome": "; ".join(outcomes) or "Not assessed",
                       "Incident corrective action / owner": "; ".join(dict.fromkeys(corrective)) or "None recorded",
                       "Open parent actions / owners": "; ".join(open_actions) or "None recorded",
                       "Alert": "Threshold reached" if len(c7) >= threshold_7 or len(c30) >= threshold_30 else ""})
    return pd.DataFrame(result, columns=columns)
