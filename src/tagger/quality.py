"""How good a tag's suggestions are, judged by what the user accepted, and
whether another threshold would have served better."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from .state import RunTagStat, Suggestion, TrackedTag

MONTHS = 12
RECENT = 300  # decisions the advice looks at; older ones were scored by a model that knew less
MIN_DECIDED, MIN_REJECTED = 30, 5
KEEP = 0.95  # a higher threshold must still have let through this share of the accepted ones
WORTH = 0.2  # and have spared the user at least this share of the rejected ones


def by_month(s: Session, tag: TrackedTag) -> list[dict]:
    out: dict[str, dict] = {}
    for status, at in s.execute(select(Suggestion.status, Suggestion.decided_at).where(
            Suggestion.tracked_tag_id == tag.id, Suggestion.status.in_(("accepted", "rejected")), Suggestion.decided_at.is_not(None))):
        m = out.setdefault(at.strftime("%Y-%m"), {"accepted": 0, "rejected": 0})
        m[status] += 1
    if not out:
        return []
    # Months without a decision are listed too, or the chart's time axis would lie.
    year, month = map(int, max(out).split("-"))
    months = [f"{(n := year * 12 + month - 1 - back) // 12}-{n % 12 + 1:02}" for back in range(MONTHS)][::-1]
    return [{"month": m, **out.get(m, {"accepted": 0, "rejected": 0})} for m in months if m >= min(out)]


def advice(s: Session, tag: TrackedTag) -> dict:
    """{"kind": "few" | "fine" | "raise" | "lower", ...}. Only scores of the
    strategy used now count: those of the two strategies aren't comparable."""
    last = s.scalar(select(RunTagStat).where(RunTagStat.tracked_tag_id == tag.id, RunTagStat.threshold_used.is_not(None))
                    .order_by(RunTagStat.id.desc()).limit(1))
    if last is None or tag.method not in ("auto", last.method):
        return {"kind": "few", "decided": 0, "needed": MIN_DECIDED}
    runs = select(RunTagStat.run_id).where(RunTagStat.tracked_tag_id == tag.id, RunTagStat.method == last.method)
    rows = s.execute(select(Suggestion.score, Suggestion.status).where(
        Suggestion.tracked_tag_id == tag.id, Suggestion.status.in_(("accepted", "rejected")), Suggestion.run_id.in_(runs))
        .order_by(Suggestion.decided_at.desc()).limit(RECENT)).all()
    good = sorted(x for x, st in rows if st == "accepted")
    bad = [x for x, st in rows if st == "rejected"]
    now = tag.threshold if tag.threshold is not None else last.threshold_used
    base = {"decided": len(rows), "needed": MIN_DECIDED, "now": now}
    if len(rows) < MIN_DECIDED:
        return {"kind": "few", **base}
    if good and len(bad) >= MIN_REJECTED:
        # The highest threshold that keeps enough of the accepted ones. Rounded down, so the photo it comes from stays in.
        t = int(good[int((1 - KEEP) * len(good))] * 1000) / 1000
        spared = sum(x < t for x in bad)
        if t > now and spared >= WORTH * len(bad):
            return {"kind": "raise", **base, "threshold": t, "spared": spared, "rejected": len(bad),
                    "missed": sum(x < t for x in good), "accepted": len(good)}
    lowest = [st for _, st in sorted((x, st) for x, st in rows)[: max(10, len(rows) // 4)]]
    if lowest.count("accepted") >= 0.9 * len(lowest):
        return {"kind": "lower", **base}
    return {"kind": "fine", **base}
