"""One run: sync with Immich, then score every enabled tag (spec §5, §6).

Runs are serialized by a lock; a second start while one is going raises
RunInProgress (the API turns that into 409).
"""

from __future__ import annotations

import hashlib
import logging
import threading
import time
import traceback
from dataclasses import dataclass, field
from datetime import datetime

import numpy as np
from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session, sessionmaker

from . import scorer
from .immich_api import ImmichAPI
from .immich_db import ImmichDB, Provider, SchemaError
from .servers import MultiDB, Servers, drop_embedded, split_key
from .state import (
    Decision,
    DiscoveredTag,
    EmbeddedAsset,
    RemoteVideo,
    Run,
    RunTagStat,
    Server,
    Suggestion,
    TrackedTag,
    get_setting,
    set_setting,
    utcnow,
)
from .writes import Writer, remember_owner

log = logging.getLogger(__name__)

REFRESH_GROWTH = 1.25  # full pass once positives grow 25% past the last full pass
SOFT_NEG_RATIO = 5
SOFT_NEG_MAX = 5000
FINGERPRINT_N = 5


class RunInProgress(RuntimeError):
    pass


@dataclass
class _Ctx:
    run: Run
    owner_id: str
    full: bool
    now: datetime
    eligible: dict[str, str]  # asset_id -> owner_id (eligible + embedded)
    excluded: set[str] = field(default_factory=set)  # photos with an excluded tag
    videos: set[str] = field(default_factory=set)  # never examples: their preview may not show what they're tagged for
    absent: set[int] = field(default_factory=set)  # enabled servers left out of this run


def _hash_vec(v: np.ndarray) -> str:
    return hashlib.sha256(np.asarray(v, dtype=np.float32).tobytes()).hexdigest()


class Runner:
    def __init__(
        self,
        sessions: sessionmaker[Session],
        provider: Provider,
        api: ImmichAPI,
        writer: Writer,
        servers: Servers | None = None,
    ):
        self.servers = servers or Servers()
        self.sessions = sessions
        self.provider = provider
        self.api = api
        self.writer = writer
        self.lock = threading.Lock()
        self.current_run_id: int | None = None

    # ---- entry points ---------------------------------------------------------

    def start_background(self, trigger: str, full: bool, tag_ids: list[int] | None = None) -> int:
        """Start a run in a thread; returns run id. Raises RunInProgress."""
        if not self.lock.acquire(blocking=False):
            raise RunInProgress()
        try:
            run_id = self._create_run(trigger, full, tag_ids)
        except Exception:
            self.lock.release()
            raise
        t = threading.Thread(target=self._run_locked, args=(run_id,), daemon=True, name=f"run-{run_id}")
        t.start()
        return run_id

    def run_now(self, trigger: str = "manual", full: bool = False, tag_ids: list[int] | None = None) -> int:
        """Run synchronously (tests, CLI). Raises RunInProgress."""
        if not self.lock.acquire(blocking=False):
            raise RunInProgress()
        try:
            run_id = self._create_run(trigger, full, tag_ids)
        except Exception:
            self.lock.release()
            raise
        self._run_locked(run_id)
        return run_id

    # ---- the run --------------------------------------------------------------

    def _create_run(self, trigger: str, full: bool, tag_ids: list[int] | None = None) -> int:
        with self.sessions.begin() as s:
            r = Run(trigger=trigger, full=full, tag_ids=sorted(set(tag_ids)) if tag_ids is not None else None,
                    started_at=utcnow(), status="running")
            s.add(r)
            s.flush()
            return r.id

    def _run_locked(self, run_id: int) -> None:
        self.current_run_id = run_id
        try:
            self._run(run_id)
        finally:
            self.current_run_id = None
            self.lock.release()

    def _run(self, run_id: int) -> None:
        with self.sessions() as s:
            run = s.get(Run, run_id)
            assert run is not None
            problems: list[str] = []
            try:
                # 1. Schema, version, tag owner, users
                try:
                    schema = self.provider.refresh_schema()
                except SchemaError as e:
                    set_setting(s, "schema_error", str(e))
                    raise
                set_setting(s, "schema_error", None)
                run.clip_dim = schema.dim
                run.immich_version = self.api.server_version()
                log.info("run %s: Immich %s, CLIP dim %s", run_id, run.immich_version, schema.dim)
                owner_id = self.api.me()["id"]
                remember_owner(s, owner_id)

                with self.provider.db() as db:
                    # Other servers' names are refreshed below, once connected.
                    set_setting(s, "users", [{"id": u.id, "name": u.name} for u in db.users()]
                                + [u for u in get_setting(s, "users") or [] if split_key(u["id"])[0] is not None])
                    s.commit()

                    # 2. Fingerprint + smart-search job
                    # Unknown (None) counts as no: the model check below still catches a changed model.
                    regenerating = bool(self.api.smart_search_running())
                    set_setting(s, "embeddings_regenerating", regenerating)
                    full = run.full
                    if not regenerating:
                        if self._check_model(s, db, run, schema.dim):
                            full = True
                    ctx = _Ctx(run, owner_id, full, utcnow(), {})

                    # 4–5. Tags (cheap, no embeddings needed)
                    self._discover_tags(s, db, owner_id)
                    self._check_tracked_tags(s, db, owner_id)
                    s.commit()

                    if regenerating:
                        problems.append("embeddings being regenerated: scoring skipped")
                    else:
                        with self.servers.attach(s, db) as (multi, skipped):
                            problems += skipped
                            # 3. embedded_asset
                            ctx.eligible = multi.eligible_embedded_assets()
                            self._refresh_server_users(s, multi)
                            ctx.absent = set(s.scalars(select(Server.id).where(Server.enabled))) - set(multi.others)
                            self._update_embedded(s, ctx)
                            s.commit()
                            ctx.videos = multi.videos()
                            self._remember_videos(s, ctx)
                            # 6. sync decisions
                            self._sync_decisions(s, db, ctx)
                            s.commit()
                            # Excluded tags: drop pending suggestions, skip as candidates.
                            ctx.excluded = self.excluded_assets(s, multi, owner_id)
                            self.expire_excluded(s, ctx.excluded)
                            s.commit()
                            # 7. score
                            problems += self._score_all(s, multi, ctx)
                            problems += self._note_dropouts(s, multi)

                run.status = "partial" if problems else "success"
                run.error_text = "\n".join(problems) or None
            except Exception as e:
                s.rollback()
                log.exception("run %s failed", run_id)
                run = s.get(Run, run_id)
                assert run is not None
                run.status = "failed"
                run.error_text = f"{type(e).__name__}: {e}"
                if isinstance(e, SchemaError):
                    # Saved again: the rollback above discarded the first write.
                    set_setting(s, "schema_error", str(e))
                else:
                    run.error_text += "\n" + traceback.format_exc(limit=5)
            run.finished_at = utcnow()
            s.commit()

    # ---- steps ----------------------------------------------------------------

    def _check_model(self, s: Session, db: ImmichDB, run: Run, dim: int) -> bool:
        """Return True if the CLIP model changed (and handle the fallout)."""
        ids: list[str] = get_setting(s, "fingerprint_asset_ids") or []
        stored: dict[str, str] = get_setting(s, "model_fingerprint") or {}
        stored_dim = get_setting(s, "model_dim")
        changed = False

        if ids:
            current = db.raw_embeddings(ids)
            existing = db.owners(ids)  # assets that still exist at all
            for a in ids:
                if a not in existing:
                    continue  # deleted asset: re-pick below, not a model change
                if a not in current or _hash_vec(current[a]) != stored.get(a):
                    changed = True
            if stored_dim is not None and stored_dim != dim:
                changed = True
            if changed:
                log.warning("CLIP model change detected")
                self._handle_model_change(s, run)
                ids, stored = [], {}
            else:
                ids = [a for a in ids if a in existing]
                stored = {a: stored[a] for a in ids}

        if len(ids) < FINGERPRINT_N:
            extra = [a for a in db.pick_fingerprint_assets(FINGERPRINT_N * 3) if a not in ids]
            ids = ids + extra[: FINGERPRINT_N - len(ids)]
            current = db.raw_embeddings(ids)
            ids = [a for a in ids if a in current]
            stored = {a: _hash_vec(current[a]) for a in ids}
            set_setting(s, "fingerprint_asset_ids", ids)
            set_setting(s, "model_fingerprint", stored)
        set_setting(s, "model_dim", dim)
        run.model_fingerprint = hashlib.sha256("".join(stored[a] for a in ids).encode()).hexdigest()[:16]
        s.commit()
        return changed

    def _handle_model_change(self, s: Session, run: Run) -> None:
        pending = list(s.scalars(select(Suggestion).where(Suggestion.status == "pending")))
        self.expire(s, pending)
        s.execute(delete(EmbeddedAsset))
        s.execute(update(TrackedTag).values(last_scored_seen_at=None))
        set_setting(s, "banner_model_changed_at", utcnow().isoformat())
        s.commit()

    def expire(self, s: Session, suggestions: list[Suggestion]) -> None:
        """Mark suggestions expired and remove their /suggested mirrors."""
        by_tag: dict[int, list[str]] = {}
        for sg in suggestions:
            sg.status = "expired"
            if sg.mirrored and sg.writable:
                by_tag.setdefault(sg.tracked_tag_id, []).append(sg.asset_id)
                sg.mirrored = False
        for tag_id, assets in by_tag.items():
            tag = s.get(TrackedTag, tag_id)
            if tag:
                self._remove_mirror(s, tag, assets)

    @staticmethod
    def excluded_assets(s: Session, db: ImmichDB | MultiDB, owner_id: str) -> set[str]:
        """Photos carrying any excluded tag, or a child tag of one, and locked
        ones if those are skipped."""
        out: set[str] = db.locked_assets() if get_setting(s, "skip_locked") else set()
        for t in get_setting(s, "exclude_tags") or []:
            out |= db.tag_asset_ids(owner_id, t["id"], include_descendants=True)
        return out

    def expire_excluded(self, s: Session, excluded: set[str]) -> int:
        if not excluded:
            return 0
        pend = [p for p in s.scalars(select(Suggestion).where(Suggestion.status == "pending"))
                if p.asset_id in excluded]
        self.expire(s, pend)
        return len(pend)

    def _remove_mirror(self, s: Session, tag: TrackedTag, assets: list[str]) -> None:
        # Owner check inside writer also filters assets whose owner changed or
        # that were deleted; skip those quietly rather than failing the run.
        owners = self.writer.owner_lookup(assets)
        owner = get_setting(s, "tag_owner_id")
        assets = [a for a in assets if owners.get(a) == owner]
        if assets:
            self.writer.request(s, "tag_remove", self.writer.suggested_tag_id(s, tag), assets)

    @staticmethod
    def _refresh_server_users(s: Session, multi: MultiDB) -> None:
        fresh = multi.users()
        if fresh:
            keep = [u for u in get_setting(s, "users") or [] if split_key(u["id"])[0] not in fresh]
            set_setting(s, "users", keep + [u for us in fresh.values() for u in us])

    @staticmethod
    def _note_dropouts(s: Session, multi: MultiDB) -> list[str]:
        out = []
        for sid, err in multi.failed.items():
            drop_embedded(s, sid)  # not (all) scored: try again next run
            sv = s.get(Server, sid)
            if sv:
                sv.last_check = {**(sv.last_check or {}), "ok": False, "message": f"Connection lost during the run: {err}"}
                out.append(f"server {sv.name}: connection lost during the run: {err}")
        return out

    def _update_embedded(self, s: Session, ctx: _Ctx) -> None:
        known = dict(s.execute(select(EmbeddedAsset.asset_id, EmbeddedAsset.owner_id)).all())
        new = [(a, o) for a, o in ctx.eligible.items() if a not in known]
        gone = [a for a in known if a not in ctx.eligible]
        if new:
            s.bulk_insert_mappings(  # type: ignore[arg-type]
                EmbeddedAsset, [{"asset_id": a, "owner_id": o, "first_seen_at": ctx.now} for a, o in new]
            )
        for i in range(0, len(gone), 500):
            s.execute(delete(EmbeddedAsset).where(EmbeddedAsset.asset_id.in_(gone[i : i + 500])))
        # Pending suggestions whose photo was trashed/hidden/etc. expire. On a server
        # that's just offline we can't tell, so those stay. (Its embedded_asset rows
        # do go, see servers.drop_embedded.)
        pend = s.scalars(select(Suggestion).where(Suggestion.status == "pending")).all()
        self.expire(s, [p for p in pend if p.asset_id not in ctx.eligible
                        and split_key(p.asset_id)[0] not in ctx.absent])
        log.info("embedded_asset: +%d new, -%d gone", len(new), len(gone))

    def _discover_tags(self, s: Session, db: ImmichDB, owner_id: str) -> None:
        tags = db.owner_tags(owner_id)  # never includes */suggested
        tracked = {t.immich_tag_id for t in s.scalars(select(TrackedTag).where(TrackedTag.status != "untracked"))}
        disc = {d.immich_tag_id: d for d in s.scalars(select(DiscoveredTag))}
        suggested_ids = {t.suggested_tag_id for t in s.scalars(select(TrackedTag)) if t.suggested_tag_id}
        auto_min = get_setting(s, "auto_track_min_photos")
        live_ids = set()
        for t in tags:
            if t.id in suggested_ids:
                continue
            live_ids.add(t.id)
            d = disc.get(t.id)
            if d:
                d.name, d.photo_count = t.value, t.photo_count
            elif t.id not in tracked:
                d = DiscoveredTag(immich_tag_id=t.id, name=t.value, photo_count=t.photo_count, status="new")
                s.add(d)
            if d and d.status == "new" and auto_min and t.photo_count >= int(auto_min) and t.id not in tracked:
                track_tag(s, t.id, t.value)
                tracked.add(t.id)
        for tid, d in disc.items():
            if tid not in live_ids and d.status != "tracked":
                s.delete(d)

    def _check_tracked_tags(self, s: Session, db: ImmichDB, owner_id: str) -> None:
        live = {t.id: t for t in db.owner_tags(owner_id)}
        # Keep excluded tags' names current; a tag deleted in Immich drops out.
        ex = get_setting(s, "exclude_tags") or []
        if ex:
            set_setting(s, "exclude_tags", [{"id": t["id"], "name": live[t["id"]].value} for t in ex if t["id"] in live])
        for tag in s.scalars(select(TrackedTag).where(TrackedTag.status != "untracked")):
            t = live.get(tag.immich_tag_id)
            if t is None:
                if tag.status != "missing_in_immich":
                    log.warning("tracked tag %s (%s) is gone from Immich", tag.name, tag.immich_tag_id)
                tag.status, tag.enabled = "missing_in_immich", False
                continue
            if t.value != tag.name:
                log.info("tag renamed in Immich: %s -> %s", tag.name, t.value)
                tag.name = t.value
                # The /suggested child is linked by parentId; Immich derives its
                # full value from the parent, so nothing to write. The README's
                # first checks include this.

    def _sync_decisions(self, s: Session, db: ImmichDB, ctx: _Ctx) -> None:
        """Own photos only: a pending suggestion that now has the real tag in
        Immich becomes accepted (source=immich_tag)."""
        for tag in s.scalars(select(TrackedTag).where(TrackedTag.status == "active")):
            pend = s.scalars(
                select(Suggestion).where(
                    Suggestion.tracked_tag_id == tag.id, Suggestion.status == "pending", Suggestion.writable
                )
            ).all()
            if not pend:
                continue
            tagged = db.tag_asset_ids(ctx.owner_id, tag.immich_tag_id, tag.include_descendants)
            done = [p for p in pend if p.asset_id in tagged]
            for p in done:
                p.status, p.decided_at = "accepted", ctx.now
                self._upsert_decision(s, tag.id, p.asset_id, "positive", "immich_tag")
            mirrored = [p.asset_id for p in done if p.mirrored]
            for p in done:
                p.mirrored = False
            if mirrored:
                self._remove_mirror(s, tag, mirrored)

    @staticmethod
    def _upsert_decision(s: Session, tag_id: int, asset_id: str, label: str, source: str) -> Decision:
        d = s.scalar(select(Decision).where(Decision.tracked_tag_id == tag_id, Decision.asset_id == asset_id))
        if d:
            d.label, d.source, d.created_at = label, source, utcnow()
        else:
            d = Decision(tracked_tag_id=tag_id, asset_id=asset_id, label=label, source=source)
            s.add(d)
        return d

    @staticmethod
    def _remember_videos(s: Session, ctx: _Ctx) -> None:
        now = {a for a in ctx.videos if split_key(a)[0] is not None}
        old = {v.asset_id: v for v in s.scalars(select(RemoteVideo))}
        for a, v in old.items():
            if a not in now and split_key(a)[0] not in ctx.absent:
                s.delete(v)
        s.add_all(RemoteVideo(asset_id=a) for a in now - old.keys())

    # ---- scoring --------------------------------------------------------------

    def _score_all(self, s: Session, db: MultiDB, ctx: _Ctx) -> list[str]:
        run = ctx.run
        # Chosen tags: the shared steps above always run; scoring is for these only.
        only = ctx.run.tag_ids
        if ctx.full:
            q = update(TrackedTag).values(last_scored_seen_at=None)
            s.execute(q.where(TrackedTag.id.in_(only)) if only is not None else q)
            s.commit()
        q = select(TrackedTag).where(TrackedTag.enabled, TrackedTag.status == "active")
        tags = list(s.scalars(q.where(TrackedTag.id.in_(only)) if only is not None else q))
        if not tags:
            return []

        seen = dict(s.execute(select(EmbeddedAsset.asset_id, EmbeddedAsset.first_seen_at)).all())
        # Sorted so the seeded soft-negative sample is reproducible (DB row order is not).
        eligible_ids = sorted(ctx.eligible)

        # Per-tag candidate lists, then one matrix for their union (spec §5).
        plans: dict[int, dict] = {}
        clean = set(get_setting(s, "without_videos") or [])
        for tag in tags:
            positives = db.tag_asset_ids(ctx.owner_id, tag.immich_tag_id, tag.include_descendants)
            decided = dict(
                s.execute(select(Decision.asset_id, Decision.label).where(Decision.tracked_tag_id == tag.id)).all()
            )
            # Expired suggestions (trashed then restored, model change) may come back.
            suggested = set(s.scalars(select(Suggestion.asset_id).where(
                Suggestion.tracked_tag_id == tag.id, Suggestion.status != "expired")))
            n_pos = len((set(positives) | {a for a, l in decided.items() if l == "positive"}) - ctx.videos)
            if tag.id not in clean and ctx.videos & (set(positives) | decided.keys()):
                tag.last_scored_seen_at = None  # it learned from videos before: look at every photo again
            clean.add(tag.id)
            base = tag.positives_at_full
            if tag.last_scored_seen_at is not None and (base is None or n_pos >= base * REFRESH_GROWTH):
                # Tag has grown enough since its last full pass: re-check old photos.
                # (base None = tag predates this rule; treat as due once.)
                tag.last_scored_seen_at = None
            wm = tag.last_scored_seen_at
            cands = [
                a for a, t in seen.items()
                if (wm is None or t > wm) and a in ctx.eligible
                and a not in positives and a not in decided and a not in suggested
                and a not in ctx.excluded
            ]
            plans[tag.id] = {"positives": positives, "decided": decided, "cands": cands}

        set_setting(s, "without_videos", sorted(clean))
        s.commit()  # loading and training take a while: don't keep SQLite locked
        union = set().union(*(p["cands"] for p in plans.values()))
        t0 = time.monotonic()
        if len(union) > 0.8 * len(ctx.eligible):
            ids, mat = db.embeddings(None)  # full pass: stream everything
        else:
            ids, mat = db.embeddings(union)
        row = {a: i for i, a in enumerate(ids)}
        run.assets_scanned = len(union)
        log.info("loaded %d candidate embeddings in %.1fs", len(ids), time.monotonic() - t0)

        problems: list[str] = []
        rng = np.random.default_rng(run.id)
        for tag in tags:
            t1 = time.monotonic()
            stat = RunTagStat(run_id=run.id, tracked_tag_id=tag.id)
            s.add(stat)
            try:
                n = self._score_tag(s, db, ctx, tag, plans[tag.id], ids, mat, row, eligible_ids, rng, stat, seen)
                run.suggestions_created += n
            except scorer.NotEnoughPositives as e:
                stat.error_text = f"needs more examples ({e})"
            except Exception as e:
                log.exception("tag %s failed", tag.name)
                stat.error_text = f"{type(e).__name__}: {e}"
                problems.append(f"tag {tag.name}: {stat.error_text}")
            stat.duration_ms = int((time.monotonic() - t1) * 1000)
            s.commit()
        return problems

    def _score_tag(
        self, s: Session, db: MultiDB, ctx: _Ctx, tag: TrackedTag, plan: dict,
        ids: list[str], mat: np.ndarray, row: dict[str, int], eligible_ids: list[str],
        rng: np.random.Generator, stat: RunTagStat, seen: dict[str, datetime],
    ) -> int:
        decided = plan["decided"]
        pos_ids = set(plan["positives"]) | {a for a, l in decided.items() if l == "positive"}
        hard_ids = {a for a, l in decided.items() if l == "negative"} - pos_ids

        videos = len(pos_ids & ctx.videos)
        exclude = pos_ids | hard_ids
        pos_ids, hard_ids = pos_ids - ctx.videos, hard_ids - ctx.videos

        # Sorted: set order varies per process (hash seed), and it decides the
        # CV folds, so unsorted the auto threshold differed between restarts.
        pos = self._vectors(db, sorted(pos_ids), mat, row)
        hard = self._vectors(db, sorted(hard_ids), mat, row)
        tag.positive_count, tag.negative_count = len(pos), len(hard)
        stat.positives = len(pos)
        if len(pos) < scorer.MIN_POSITIVES:
            raise scorer.NotEnoughPositives(
                f"{len(pos)} positives" + (f", not counting {videos} video{'s' if videos > 1 else ''}" if videos else ""))

        n_soft = min(SOFT_NEG_RATIO * len(pos), SOFT_NEG_MAX)
        pool = [a for a in eligible_ids if a not in exclude and a not in ctx.videos]
        soft_ids = [pool[i] for i in rng.choice(len(pool), size=min(n_soft, len(pool)), replace=False)] if pool else []
        soft = self._vectors(db, soft_ids, mat, row)
        stat.negatives = len(hard) + len(soft)

        res = scorer.train(pos, hard, soft, method=tag.method, threshold=tag.threshold, seed=ctx.run.id)
        tag.last_trained_at = utcnow()
        stat.method, stat.threshold_used, stat.cv_recall = res.method, res.threshold, res.cv_recall

        cand = [a for a in plan["cands"] if a in row]
        stat.scored = len(cand)
        if not cand:
            return 0
        idx = np.fromiter((row[a] for a in cand), dtype=np.int64, count=len(cand))
        scores = res.model.score(mat[idx])
        keep = np.flatnonzero(scores >= res.threshold)
        capped = len(keep) > tag.max_suggestions_per_run
        keep = keep[np.argsort(-scores[keep], kind="stable")][: tag.max_suggestions_per_run]

        expired = {sg.asset_id: sg for sg in s.scalars(select(Suggestion).where(
            Suggestion.tracked_tag_id == tag.id, Suggestion.status == "expired",
            Suggestion.asset_id.in_([cand[i] for i in keep])))}
        new = []
        for i in keep:
            a = cand[i]
            sg = expired.get(a) or Suggestion(tracked_tag_id=tag.id, asset_id=a)
            sg.owner_id, sg.writable = ctx.eligible[a], ctx.eligible[a] == ctx.owner_id
            sg.score, sg.run_id, sg.status = float(scores[i]), ctx.run.id, "pending"
            sg.created_at, sg.decided_at, sg.mirrored = utcnow(), None, False
            new.append(sg)
        s.add_all(new)
        stat.suggested = len(new)
        full_pass = tag.last_scored_seen_at is None
        if full_pass:
            tag.positives_at_full = len(pos_ids)  # ids, same count as the check in _score_all
        stat.full_pass = full_pass
        if capped:
            # Matches over the cap were dropped: keep the watermark so the next run
            # sees them again (the ones suggested now are excluded then).
            stat.capped = True
        else:
            tag.last_scored_seen_at = max(seen[a] for a in cand)

        if get_setting(s, "show_suggested_in_immich"):
            own = [sg for sg in new if sg.writable]
            if own:
                mirror = self.writer.suggested_tag_id(s, tag)
                for sg in own:
                    sg.mirrored = True
                self.writer.request(s, "tag_add", mirror, [sg.asset_id for sg in own])
        return len(new)

    @staticmethod
    def _vectors(db: MultiDB, asset_ids: list[str], mat: np.ndarray, row: dict[str, int]) -> np.ndarray:
        """Embeddings from the candidate matrix where loaded, else from the DB."""
        have = [row[a] for a in asset_ids if a in row]
        missing = [a for a in asset_ids if a not in row]
        parts = [mat[have]] if have else []
        if missing:
            _, extra = db.embeddings(missing)
            parts.append(extra)
        if not parts:
            return np.zeros((0, mat.shape[1] if mat.ndim == 2 else 0), dtype=np.float32)
        return np.vstack(parts)


def track_tag(s: Session, immich_tag_id: str, name: str) -> TrackedTag:
    """Start tracking a tag owner's tag. A tag tracked before keeps its row
    (and so its decisions); it gets a full pass on the next run."""
    tag = s.scalar(select(TrackedTag).where(TrackedTag.immich_tag_id == immich_tag_id))
    if tag is None:
        tag = TrackedTag(immich_tag_id=immich_tag_id, name=name)
        s.add(tag)
    else:
        tag.name, tag.status, tag.enabled, tag.last_scored_seen_at = name, "active", True, None
    d = s.get(DiscoveredTag, immich_tag_id)
    if d:
        d.status = "tracked"
    s.flush()
    return tag


def untrack_tag(runner: Runner, s: Session, tag: TrackedTag) -> None:
    """Stop tracking: pending suggestions expire, decisions are kept."""
    pend = list(s.scalars(select(Suggestion).where(Suggestion.tracked_tag_id == tag.id, Suggestion.status == "pending")))
    runner.expire(s, pend)
    tag.status, tag.enabled = "untracked", False
    d = s.get(DiscoveredTag, tag.immich_tag_id)
    if d:
        d.status = "new"


def counts_by_status(s: Session) -> dict[int, dict[str, int]]:
    out: dict[int, dict[str, int]] = {}
    for tag_id, status, n in s.execute(
        select(Suggestion.tracked_tag_id, Suggestion.status, func.count()).group_by(
            Suggestion.tracked_tag_id, Suggestion.status
        )
    ):
        out.setdefault(tag_id, {})[status] = n
    return out
