"""Smaller, read-only views of the same suppression-aware Checkup snapshot."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Optional


def _panel_item(item: Dict[str, Any]) -> Dict[str, Any]:
    # Handoffs re-read the complete finding and verify it on the server. Never
    # substitute this presentation copy for the evidence used to make a decision.
    out = {key: value for key, value in item.items() if key not in ("toctou", "dirStats")}
    buckets = item.get("stateBuckets")
    if isinstance(buckets, dict):
        out["stateBuckets"] = {key: value for key, value in buckets.items() if key != "nonCacheSuffixes"}
    provenance = item.get("provenance")
    if isinstance(provenance, dict):
        visible = provenance.get("suffixDistribution") or {}
        marks = [s for s in provenance.get("nonCacheSuffixes") or () if s in visible]
        out["provenance"] = {key: value for key, value in provenance.items() if key != "nonCacheSuffixes"}
        out["provenance"]["visibleNonCacheSuffixes"] = marks
    return out


def checkup_response(data: Dict[str, Any], view: str, home: Optional[Path]) -> Dict[str, Any]:
    """Keep the original API intact and only project a view when requested."""
    if view == "history":
        return {"ok": data["ok"], "regressionReview": data.get("regressionReview")}
    if view not in ("summary", "gaps", "panel"):
        return data
    if view != "panel":
        keys = ("ok", "hasSnapshot", "scannedAt", "ageDays", "overdue", "summary")
        if view == "gaps":
            keys += ("weeklyDelta", "scanFailures")
        out = {k: data[k] for k in keys if k in data}
    else:
        out = data.copy()
        bundle = data.get("lowRiskBundle")
        if bundle is not None:
            out["lowRiskBundle"] = dict(bundle, items=[_panel_item(i) for i in bundle["items"]])
        out["decisionGroups"] = [
            dict(group, items=[_panel_item(i) for i in group["items"]])
            for group in data.get("decisionGroups", ())
        ]
        out["suppressedFindings"] = [_panel_item(i) for i in data.get("suppressedFindings", ())]
    if home is not None and out.get("scanFailures"):
        from .scanners import explain_backup_limit
        out["scanFailures"] = [explain_backup_limit(f, home) for f in out["scanFailures"]]
    return out
