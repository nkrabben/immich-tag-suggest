# Immich Tag Suggester — Build Spec (rev 2)

## 1. Overview
A self-hosted companion service for Immich that suggests untagged photos
likely to belong to existing tags, using the CLIP embeddings Immich already
computes. The classifier is trained on one Immich user's tags (the "tag
owner"), then searches every user's photos in the Immich database. Runs on
a schedule and has a web UI styled like Immich, where the user reviews
suggestions. Tags are written back only to the tag owner's own photos;
matches in other users' libraries are shown and recorded in the app, never
written to Immich.

### Goals
- Suggest photos for chosen tags, based on the tag owner's tagged photos
- Search all users' photos, not just the tag owner's
- Learn from accepted and rejected suggestions over time
- Rerun on a schedule, scoring only photos each tag hasn't seen yet
- Find tags newly created in Immich and offer to track them
- Keep a history of every run
- Look and feel like Immich

### Non-goals (v1)
- Computing embeddings itself (Immich does this)
- Face or person recognition
- Writing tags to other users' photos or creating tags for other users
- Training on other users' tags
- Separate reviewers or per-user logins in this app
- Changing Immich's code or database

## 2. Architecture & Stack
- Backend: Python 3.12, FastAPI, APScheduler, psycopg 3 (+ pgvector-python
  adapter), numpy, scikit-learn, httpx
- App state: SQLite (via SQLModel or SQLAlchemy)
- Frontend: SvelteKit + Tailwind + @immich/ui component library
  (fallback: Tailwind styled to match Immich's colors and spacing)
- Packaging: one Docker image (backend serves the built frontend),
  docker-compose service on the same network as Immich

Components:
1. immich_db.py: read-only access to Immich Postgres (ALL SQL lives here)
2. immich_api.py: all writes go through the Immich REST API
3. scorer.py: training and scoring
4. scheduler.py: scheduled and manual runs
5. api/: FastAPI routes for the UI
6. web/: SvelteKit app

## 3. Immich Integration
### Hard rules
- The Immich DB connection is READ-ONLY. Use a dedicated Postgres role
  granted `pg_read_all_data` (not per-table grants, which Immich migrations
  wipe when they recreate tables); also set default_transaction_read_only=on.
- Every change to Immich data goes through the REST API with an API key.
- DRY_RUN=true by default: log intended API writes without performing them
  (see "Dry-run write queue" below).
- One API key, belonging to the tag owner. Resolve that user once per run
  (GET /api/users/me). Training reads use only the tag owner's tags;
  candidate reads cover all users' photos (see "Tag owner and other
  users" below).
- Writes only ever touch assets owned by the tag owner.

### Schema discovery (do this first)
Immich renames tables and columns between versions (e.g. plural → singular
table names; isArchived replaced by a visibility enum). On startup and at
the start of each run:
- Inspect information_schema to find:
  - the embedding table (expected: smart_search with assetId + embedding)
  - the user table (id, name, email; deletedAt)
  - the tag table (with userId and parent info)
  - the tag↔asset join table
  - the tag closure table (ancestor/descendant), if present
  - the asset table: createdAt (upload time), fileCreatedAt, deletedAt,
    visibility (or legacy isArchived), ownerId
- Check that the expected columns exist; if not, refuse to run and show a
  clear error in the UI naming the missing table or column.
- Log the detected Immich version (GET /api/server/version).
- Cosine distance operator: <=>. Embedding dimension depends on the CLIP
  model, so detect it; never hard-code 512.
- Read embeddings via the pgvector adapter or binary COPY, not by parsing
  text; text parsing dominates load time at 200k rows.

### Model fingerprint
Dimension alone can't detect a model change (two CLIP models can both be
512-d). Instead:
- On first run, choose 5 fixed asset IDs that have embeddings and store
  their embeddings (or a hash of them) as the model fingerprint.
- Each run, re-read those 5 embeddings. If any differ, or the dimension
  changed, or a fingerprint asset no longer has an embedding, treat it as
  a model change (section 6). Re-pick fingerprint assets if they were
  deleted.
- If Immich's smart-search job is currently running (GET /api/jobs),
  skip scoring for this run (status=partial, reason "embeddings being
  regenerated") rather than scoring a mixed table.

### Visibility rules
- Include all users' photos regardless of visibility: timeline,
  archive and locked are all eligible as positives, negatives and
  candidates. No visibility filter and no setting for it.
- Still exclude:
  - trashed assets (deletedAt not null)
  - visibility = hidden (live-photo video parts; these duplicate the
    still photo and aren't photos in the library sense)
- Locked-folder caveat: Immich may refuse API tag writes to the tag
  owner's locked assets without an elevated (PIN) session. If a write
  fails with an auth error, mark the pending_write failed with a clear
  message ("Locked photo: tag it in Immich"), keep the decision, and don't
  retry in a loop. Thumbnails are unaffected (read from disk). Verify in
  Phase 0.
- If a pending suggestion's asset is later trashed, mark the suggestion
  expired at the next run.

### Reads (DB)
- Embeddings for a set of asset IDs
- Asset IDs that have a given tag (see "Hierarchical tags")
- Random sample of embeddings for assets (any user) without the tag
- Assets with an embedding that the app hasn't seen yet (for the
  embedded_asset table, section 4)
- The 5 fingerprint embeddings

### Tag owner and other users
- Tag owner = the user the API key belongs to.
- Training: positives come only from the tag owner's tags (plus matches the
  reviewer accepted in this app, from any user's library). Other users'
  tags are never read for training or discovery.
- Candidates: all users' photos in the Immich DB (minus trashed, hidden,
  and photos of deleted users).
- Every suggestion stores the photo's owner_id. Two kinds:
  - Own photo (owner = tag owner): Accept adds the real tag in Immich via
    the API (as today), and the /suggested mirror applies.
  - Other user's photo: view-only. "Match" (same A key) records a positive
    decision in the app DB and marks the suggestion accepted; nothing is
    written to Immich. Reject works the same as for own photos.
- Thumbnails: the tag owner's API key usually can't see other users'
  photos, so thumbnails are read from Immich's thumbnail files on disk,
  mounted read-only into this container. File paths come from the DB
  (asset file table: thumbnail/preview rows). Use disk for all photos
  (one code path); fall back to the API thumbnail endpoint only if a file
  is missing and the photo is the tag owner's.
- "Open in Immich" only for the tag owner's photos (other users' photos
  won't open for the tag owner unless partner-shared). Other users' tiles
  show "Owned by <name>".
- The Review grid shows an owner badge on each tile (can be hidden), and
  has an owner filter (All / Mine / each user).
- Export: "Export matches" per tag as CSV (asset ID, owner, original file
  path, score, decided_at), so matches in other libraries can be acted on
  outside this app.

### Hierarchical tags
- Immich tags are hierarchical ("Animals/Dog").
- Per tracked tag, a setting include_descendants (default: false, the
  user's choice on 2026-12-20: a parent learns only from its own photos):
  if true, positives = assets tagged with the tag or any descendant
  (via closure table); if false, only the tag itself.
- Tags whose name ends in /suggested, and their assets, are ALWAYS excluded
  from positives, from descendants, and from tag discovery. Suggestions must
  never feed back into training.

### Writes (API)
- List and create tags (GET/POST /api/tags; supports "Parent/Child" values)
- Tag and untag assets (PUT/DELETE /api/tags/{id}/assets)
- Thumbnails: GET /api/assets/{id}/thumbnail, PROXIED through the backend
  so the API key never reaches the browser
- Deep link to open a photo in Immich: {IMMICH_PUBLIC_URL}/photos/{assetId}

Confirm exact endpoints and required permissions against the running
Immich's OpenAPI spec (/api/spec.json) before coding.

### Tag naming
- Suggestions: "{Tag}/suggested" (optional, mirrors pending suggestions
  inside Immich itself; can be turned off)
- The /suggested tag is linked to its parent by Immich tag ID, not name,
  so renaming the parent in Immich doesn't orphan it. On rename, rename the
  child to match.
- Before enabling /suggested by default, check whether the running Immich
  writes tags to XMP sidecars / embedded metadata. If it does, /suggested
  tags would leak into sidecars and exports: default the setting to OFF and
  say so in the Settings screen.
- Rejections are stored in the app DB, NOT as Immich tags (keeps Immich
  clean)

### Dry-run write queue
- With DRY_RUN on, accept/reject still records decisions in the app DB, and
  each intended Immich write is stored in pending_write (section 4) and
  logged.
- The UI shows a persistent banner: "Dry run: N changes not applied to
  Immich".
- When DRY_RUN is turned off, the UI asks: "Apply N queued changes to
  Immich / Discard them". Nothing is replayed without that choice.
  Discarding keeps the decisions (for training) but drops the writes.

## 4. Data Model (SQLite)
tracked_tag
- id, immich_tag_id (tag owner's tag), suggested_tag_id (nullable), name,
  enabled,
  method (auto|centroid|logreg), threshold (float, null = auto),
  max_suggestions_per_run (default 200), include_descendants (default false),
  last_scored_seen_at (null = never scored → full pass for this tag),
  created_at, last_trained_at, positive_count, negative_count,
  status (active|missing_in_immich)

embedded_asset
- asset_id (PK), owner_id, first_seen_at (when the app first saw this asset with an
  embedding)
- Rebuilt from scratch on model change
- This replaces a global createdAt watermark: Immich computes embeddings
  in the background after upload, so a photo uploaded just before a run may
  have no embedding yet. It is picked up whenever its embedding appears,
  regardless of createdAt.

discovered_tag
- immich_tag_id (tag owner's tags only), name, photo_count, first_seen_at,
  status (new|tracked|ignored)

suggestion
- id, tracked_tag_id, asset_id, owner_id, writable (owner_id = tag owner),
  score, run_id, status
  (pending|accepted|rejected|expired), created_at, decided_at
- UNIQUE(tracked_tag_id, asset_id)

decision
- tracked_tag_id, asset_id, label (positive|negative), source
  (review|immich_tag), created_at
- Rejected photos are never suggested again for that tag

pending_write
- id, kind (tag_add|tag_remove), immich_tag_id, asset_id (always a tag
  owner's asset), decision_ref, created_at,
  status (queued|applied|discarded|failed), applied_at,
  error_text

action_log (for undo)
- id, created_at, suggestion_ids, decision, writes_performed

run
- id, trigger (schedule|manual), started_at, finished_at, status
  (running|success|failed|partial), assets_scanned, suggestions_created,
  error_text, clip_dim, model_fingerprint, immich_version

run_tag_stat
- run_id, tracked_tag_id, positives, negatives, scored, suggested,
  threshold_used, cv_recall, duration_ms

setting (key/value)
- schedule_cron, model_fingerprint, fingerprint_asset_ids,
  show_suggested_in_immich, auto_track_min_photos, etc.

## 5. Scoring Engine
Per run, load data once and score all tags against it:
- Build one candidate matrix (float32, L2-normalized) of all users'
  eligible assets that are new to at least one enabled tag. Load in
  batches (e.g. 10k rows). 200k × 512 float32 ≈ 400 MB.
- For each tag, select its rows by mask; don't re-query per tag.

For each enabled tracked tag:
1. Positives = embeddings of assets with the tag in Immich (respecting
   include_descendants, never /suggested) + accepted suggestions.
2. Negatives = rejected suggestions (hard negatives) + a random sample of
   all users' assets without the tag (soft negatives, 5× the number of
   positives, max 5,000). Note: soft negatives are unlabeled, so a few are
   true positives; this is acceptable and the cap limits the damage.
3. Method:
   - "centroid" if positives < 20, Rocchio-style so rejections count:
     p = mean(normalized positives); n = mean(normalized hard negatives)
     (or zero if none); q = normalize(p − β·n), β default 0.5;
     score = cosine(q, x).
   - "logreg" if positives ≥ 20: LogisticRegression(class_weight="balanced")
     on normalized embeddings, hard negatives with sample_weight=3;
     score = predicted probability.
   - "auto" picks based on these counts.
4. Candidates = rows in embedded_asset with first_seen_at >
   tag.last_scored_seen_at (all rows if null), minus assets that already
   have the tag, minus assets already suggested or decided for this tag,
   minus excluded visibilities. Full run (manual button, or model change):
   reset last_scored_seen_at to null for every tag.
5. Threshold:
   - If set by the user, use it.
   - Auto: compute out-of-fold scores for the positives, using
     leave-one-out when positives < 20 and 5-fold CV otherwise. Choose
     the threshold that recalls ~80% of positives on those scores. Then
     train the final model on all data. Store threshold_used and cv_recall
     in run_tag_stat.
6. Keep candidates ≥ threshold, ordered by score, capped at
   max_suggestions_per_run. Insert as pending suggestions. Set
   last_scored_seen_at to the max first_seen_at among scored candidates.
7. Retrain from scratch on every run (no saved models), so changing the
   CLIP model in Immich doesn't silently break anything.

Performance:
- Must handle 200k assets on a NAS-class CPU in < 10 minutes for a full run
- Don't use the pgvector ORDER BY <=> shortcut: Immich's vector index is
  approximate and, combined with trash filters, can silently
  drop results. Do the math in numpy.

Minimum: a tag needs ≥ 3 positives to be scored; otherwise show
"needs more examples" in the UI.

## 6. Scheduler, Runs & Tag Tracking
- APScheduler with a cron expression from settings (default: 03:00 daily)
- Only one run at a time (lock); "Run now" button while a run is going
  returns 409 Conflict
- Each run:
  1. Schema check + version check + resolve tag owner (GET /api/users/me)
     + list Immich users (DB, for owner names)
  2. Model fingerprint check; if smart-search job is running, skip scoring
  3. Update embedded_asset with newly embedded assets
  4. Discover tags: compare the tag owner's Immich tags with the app's
     known tags; insert new ones into discovered_tag (status=new). Skip
     tags ending in /suggested.
  5. Check tracked tags still exist: if the tag owner's tag is gone, set
     status=missing_in_immich, disable it, keep its decisions, and show it
     in the Tags screen. If renamed, update name (and the /suggested
     child's name).
  6. Sync decisions (own photos only): if a pending suggestion's asset now
     has the real tag in Immich, mark it accepted (source=immich_tag); if
     the user removed it from {Tag}/suggested in Immich, leave it pending
     (no guessing)
  7. Score each enabled tracked tag (section 5)
  8. Write run + run_tag_stat
- Errors in one tag don't stop the run (status=partial)
- On model change (fingerprint or dimension differs): mark all pending
  suggestions expired, rebuild embedded_asset, force a full run, store the
  new fingerprint, show a banner in the UI
- Option: auto-track new tags with ≥ N photos (default off)

## 7. Backend API (FastAPI, JSON)
GET  /api/status: last run, next run, pending counts, schema health,
     dry-run queue size
POST /api/runs: start a manual run {full: bool}
GET  /api/runs: run history (paged)
GET  /api/runs/{id}: run details + per-tag stats
GET  /api/tags: tracked tags with counts
POST /api/tags: track a tag owner's tag {immich_tag_id}
PATCH /api/tags/{id}: enabled, method, threshold, max_per_run,
     include_descendants
DELETE /api/tags/{id}: stop tracking (keeps decisions)
GET  /api/discovered-tags: new or ignored tags
POST /api/discovered-tags/{id}/track | /ignore
GET  /api/tags/{id}/suggestions?status=pending&cursor=&limit=100
POST /api/suggestions/decide: {ids: [...], decision: accept|reject}
     accept, own photo → add the real tag in Immich via the API (and
     remove it from /suggested)
     accept, other user's photo → record a positive decision only; no
     Immich write
     reject → record a negative decision (and, for own photos, remove it
     from /suggested)
     (in dry run: queue the writes instead)
POST /api/suggestions/undo: undoes the most recent action only, and only
     within 30 seconds of it. Reverts the decisions and the Immich writes
     that action performed (removing a real tag only if this app added it
     in that action). Returns 409 if the window has passed.
POST /api/suggestions/clear {tag_id|null}: pending → expired, no decisions. Moves
     last_scored_seen_at to the newest known photo, or a capped tag would suggest
     the same photos on its next run. Undoable like a decision. 409 during a run.
GET  /api/pending-writes: dry-run queue
POST /api/pending-writes/apply | /discard
GET  /api/thumb/{assetId}?size=thumbnail|preview: served from Immich's
     thumbnail files (read-only mount), path looked up in the DB;
     refuses hidden/trashed assets and any path outside the mount
GET  /api/tags/{id}/matches.csv: export accepted matches (all owners)
GET  /api/settings, PUT /api/settings

Auth: a single shared password or a reverse-proxy header (v1);
the API key is never sent to the browser.

## 8. UI (Immich look and feel)
Overall: Immich-style layout with a left sidebar, a top bar with search,
dark and light mode following the system setting, Immich's colors and
rounded cards, works on mobile.

Sidebar: Dashboard · Review · Tags · Runs · Settings

### Dashboard
- Cards: Last run (time, status, duration), Next run, Pending suggestions
  (total), New tags found
- Per-tag list: name, pending count, accept rate, "Review" button
- "Run now" (incremental) and "Full rescan" buttons
- Banners: schema error, model changed, embeddings being regenerated,
  DRY_RUN active with N queued changes, tracked tag missing in Immich

### Review (most important screen)
- Tag picker at the top; pending suggestions for that tag below
- Owner filter (All / Mine / each user) and owner badge on each tile
- Other users' tiles: "Match" instead of "Accept", no "Open in Immich",
  "Owned by <name>" label
- Immich-style justified photo grid, lazy-loaded thumbnails,
  infinite scroll
- Score badge on each photo (can be hidden), sorted by score (highest first)
- Click to select; shift-click to select a range; select all
- Actions: Accept (A), Reject (R), Undo last action (Ctrl/Cmd+Z, 30 s),
  open in Immich (O)
- Fast mode: one photo at a time, large preview, A/R keys, auto-advance
- Accepting or rejecting updates the grid immediately; the API call
  runs in the background, with an error message if it fails
- Shows "N of M reviewed" progress

### Tags
- Tracked tags: enabled toggle, method, threshold (slider + auto),
  include descendants toggle, positives/negatives, last trained,
  CV recall from last run
- Missing tags (deleted in Immich) shown separately with "Remove"
- "New tags" section: discovered tags with Track / Ignore buttons
- "Add tag": search the tag owner's Immich tags
- Per tag: "Export matches (CSV)"


### Runs
- Table: started, trigger, status, scanned, suggested, duration
- Run detail: per-tag stats, threshold used, CV recall, errors

### Settings
- Schedule (cron, with a plain-language preview, e.g. "Every day at 3 AM")
- Show suggestions in Immich as {Tag}/suggested: on/off (with a note if
  Immich writes tags to sidecars)
- Auto-track new tags with ≥ N photos
- DRY_RUN toggle (also forced on by an environment variable); turning it
  off prompts Apply / Discard for queued changes

## 9. Config, Safety & Deployment
Environment variables:
IMMICH_URL, IMMICH_PUBLIC_URL, IMMICH_API_KEY (tag owner's key),
IMMICH_MEDIA_PATH (where Immich's upload/thumbs folder is mounted in this
  container, read-only) and IMMICH_MEDIA_PREFIX (the path prefix Immich
  stores in the DB, e.g. /usr/src/app/upload or /data, which is mapped to
  IMMICH_MEDIA_PATH),
DB_HOST, DB_PORT, DB_NAME, DB_USER, DB_PASSWORD (read-only role),
APP_PASSWORD, DATA_DIR=/data, DRY_RUN=true, TZ

API key permissions needed (verify names against /api/spec.json):
tag.read, tag.create, tag.update (rename /suggested), tag.asset,
asset.read, asset.view, user.read (for /api/users/me), job.read
(smart-search status)

Read-only Postgres role (for the README):
```sql
CREATE ROLE tag_suggester LOGIN PASSWORD '...';
GRANT pg_read_all_data TO tag_suggester;
ALTER ROLE tag_suggester SET default_transaction_read_only = on;
```

docker-compose: service on Immich's network, a volume for /data
(SQLite), Immich's thumbs folder mounted read-only (:ro), port 8080.

Safety:
- Never write SQL against Immich (enforced by the read-only role)
- Never remove a real (non-/suggested) tag from a photo, except when the
  user undoes their own accept within the undo window, or ticks "Remove"
  for that photo in Review → Mistakes, or changes a tag already set in Sort, or
  ticks "Replace" in Copy tags (only tags the page showed as going), or
  finishes sorting it (the sorted tag only, and only once every new tag was
  added; can be turned off)
- Never write to, or create tags for, any user other than the tag owner
- Never write to Immich's media folder (mounted read-only)
- Never read, score, or display hidden or trashed assets, or photos of
  deleted users
- All Immich writes logged with asset ID + tag
- Rate-limit API writes (e.g. 20/sec), with retries + backoff

## 10. Build Phases & Acceptance Criteria

### Dry run throughout
- Every build phase runs with DRY_RUN forced on (env var DRY_RUN=true,
  and the UI toggle disabled). The agent never performs a write against
  the test Immich instance or any real one.
- The live-write code path (immich_api.py tag/untag, /suggested sync,
  dry-run queue replay) is built and tested only against the mocked
  Immich API.
- Turning DRY_RUN off is a manual go-live step done by the user after the
  build (see "Go-live checklist"), never by the agent.

### Order: get to the GUI fast
The Review screen is how the engine gets judged, so it comes second.
Scheduler, incremental runs and hardening come after it.

### Phase 0: Setup (keep short)
- Test Immich instance in docker-compose (including the ML container) with
  ~500 sample photos and a few tags (5–50 photos each), plus a second
  user with their own photos (some similar to the first user's tags) and
  their own tags, a few locked-folder and archived photos, and one
  hierarchical tag
- Check that tag writes work on the tag owner's locked photos
- Confirm the thumbnail file paths stored in the DB and the mount mapping
- Mocked Immich API + fixture embeddings for pytest
- ✓ The agent can run the full stack locally

### Phase 1: Engine + minimal state (dry run)
- Schema discovery, tag-owner training reads, all-users candidate reads,
  visibility rules, scorer
- SQLite models for tracked_tag, suggestion, decision, run,
  run_tag_stat, pending_write
- Manual full run only (POST /api/runs); no scheduler, no incremental
  logic yet
- ✓ For a test tag, hold out 20% of tagged photos: recall@200 ≥ 70%
  (held-out photos appearing in the top 200 suggestions)
- ✓ Clear error when the schema doesn't match
- ✓ Archived and locked photos are scored and can be suggested
- ✓ Every user's photos are scored and can be suggested
- ✓ Only the tag owner's tags are used as positives; the second user's tags
  are never read
- ✓ Hidden and trashed assets never appear in output and are never used as
  training examples
- ✓ /suggested assets never count as positives
- ✓ Zero requests to Immich write endpoints (asserted in tests)

### Phase 2: GUI (dry run)
- Backend endpoints the UI needs: status, tags, suggestions, decide, undo,
  thumbnails from disk, pending-writes (read-only list), settings (read),
  matches CSV
- Screens in this order: Review (grid + fast mode) → Tags (track/untrack,
  method, threshold) → Dashboard (Run now, banners) → Runs (list)
- Decisions are recorded and queued in pending_write; the DRY_RUN banner
  shows the queue size
- ✓ Review grid stays smooth with 2,000 pending suggestions
- ✓ Keyboard review: 50 decisions in under a minute
- ✓ Rejected photos never reappear after a rerun; accepted ones become
  positives on the next run
- ✓ Undo works for the last action within 30 s and returns 409 after
- ✓ The API key never appears in any response
- ✓ Other users' photos show thumbnails, owner badge and Match; matching
  creates no pending_write
- ✓ Thumbnail endpoint can't be used to read files outside the mount
- ✓ Playwright smoke test for Review

### Phase 3: Scheduler, incremental runs, tag tracking (dry run)
- APScheduler, run lock, embedded_asset tracking, per-tag watermarks,
  tag discovery, missing/renamed tag handling, model fingerprint,
  smart-search-job check
- UI: discovered tags (Track/Ignore), run detail, Settings screen
- ✓ A second run only scores photos new to each tag
- ✓ A photo whose embedding arrives after a run is scored on the next run
- ✓ A newly tracked tag gets a full pass on its first run
- ✓ A new tag created in Immich shows up as "new" after the next run
- ✓ Switching CLIP model (same dimension) is detected and forces a full run
- ✓ A suggestion whose photo is later trashed is expired

### Phase 4: Write path (mocked only) + packaging
- Live-write code: tag/untag, /suggested sync, rate limit + backoff,
  queue Apply/Discard, undo reverting writes
- Tested only against the mocked Immich API; DRY_RUN stays forced on
  against the test instance
- ✓ All endpoints have tests
- ✓ Against the mock: accept adds the real tag and removes /suggested;
  reject removes /suggested; undo reverts only what that action did;
  no write is ever sent for another user's photo;
  queue Apply sends exactly the queued writes, Discard sends none
- ✓ A real (non-/suggested) tag is never removed except by undo, a changed
  mistake, or finishing a photo in Sort
- ✓ docker compose up with only env vars set gives a working app
- ✓ README: setup, read-only Postgres role SQL, API key scopes, sidecar
  note, go-live checklist

### Go-live checklist (user, after the build)
- Confirm API key scopes and the read-only role
- Check whether Immich writes tags to sidecars; set /suggested on/off
- Turn DRY_RUN off; review and Apply or Discard the queued changes
- Accept one suggestion and confirm the photo has the real tag in Immich
  within 2 seconds

Testing: pytest for the engine and API (with a mocked Immich API +
fixture embeddings), Playwright smoke test for Review.

## 11. Build Environment Notes (decided 2026-12-20)
- Repo: its own git repo at ~/projects/tagger (not ~/projects/scripts).
- Build box: Debian 13 LXC, no Docker, no access to the Immich host.
  Node, npm, Postgres 17 + pgvector and Chromium installed via apt for
  building and testing.
- Phase 0 substitute on the build box: a throwaway Postgres cluster
  (initdb per test session) with a synthetic Immich-shaped schema and
  clustered fixture embeddings, plus a mocked Immich API. The real-Immich
  Phase 0 checks (locked-photo tag writes, thumbnail paths and mount
  mapping, endpoint names in /api/spec.json, sidecar tag writes, tag
  rename support) are for the user to do on the Immich host: README, "First
  checks against a real Immich".
- Dockerfile and docker-compose.yml are written here but can only be built
  and run on a host with Docker.
- UI uses SvelteKit 2 (not 3): SvelteKit 3 needs Node >= 22.17 and
  Debian 13's apt Node is 20.19. Revisit when the Docker image picks a
  newer Node.
- Auth: with neither APP_PASSWORD nor AUTH_PROXY_HEADER set, the API
  refuses requests unless AUTH_DISABLED=true (decided 2026-12-20).
- Runs (user's choice, 2026-12-20): by default runs happen only when the
  user starts one, for the tags they tick (or all enabled tags). Each
  tracked tag has a Nightly flag (default off); the scheduled run covers
  only those tags, and does nothing if none are set.
- Re-checking old photos (user's choice, 2026-12-20): runs are incremental,
  but once a tag's positives grow 25% past its last full pass, the next run
  for it re-scores all photos (the model improved; earlier misses may pass
  now). A run that hits max_suggestions_per_run keeps the tag's watermark,
  so the matches over the cap come up in later runs instead of being lost.
- Excluded tags (user's choice, 2026-12-24): one global list in Settings.
  Photos carrying any listed tag, or a child of one, are never suggested for
  any tracked tag. Saving the list expires pending suggestions it covers;
  removing a tag from it re-checks old photos on the next run. Only the tag
  owner's own tags can be listed (never */suggested). Since 2026-12-26 (user's
  request) such photos are skipped in Sort too, as in coverage, gaps and
  mistakes; the tag being sorted never counts as skipped there.
  `skip_locked` does the same for locked-folder photos (off by default).
- Config in the app (user's request, 2026-12-25): connection, timezone and
  login password are editable in Settings; .env gives defaults and only the
  Docker-level values (mounts, network, port) must be there. DRY_RUN locks the
  switch only when explicitly true; unset, the app still starts in dry run.
  Replaces the "env vars only" config of section 9. With no login configured
  the API still refuses requests; the first password needs a setup code from
  the log.
- Other Immich servers (user's request, 2026-12-25): their photos are
  candidates for the main server's tags, view-only like other users' photos.
  Ids are stored as "<server id>:<uuid>". Skipped unless the CLIP model
  matches (shared files, then model names, then the user's confirmation).
- Review on a phone (user's request, 2026-12-25): Accept/Reject are two large
  buttons in a bottom dock; Undo appears as a message after each decision.

## Sort: tags by category (user's request, 2026-12-25)
- Setting `sort` = {tag_id, category_ids, multi_ids, group}. Photos carrying tag_id (or a child of
  it) that the tag owner owns are listed newest first; each needs a tag from
  every category, or "none fits". A category's options are its direct children
  that aren't parents themselves (user's choice, 2026-12-25).
- A parent tag holding two or more unanswered categories (itself included) gets
  "None for all", which answers "none fits" for each. The full tag list opens in
  place, after the first tags (user's requests, 2026-12-25).
- Save never waits for every category: one with nothing picked is saved as "none
  fits", and the button says how many (user's request, 2026-12-25).
- Grid of everything still to sort (user's request, 2026-12-25): GET
  /api/sort/all lists ids and days, POST /api/sort/picked returns the chosen
  photos (max 200) as one item.
- Existing answers stay unless the user taps "Change" (user's request,
  2026-12-28). Save then sends `edit`: category -> the tags shown there. Only
  those can be removed, so a tag added in Immich meanwhile stays. A removal waits
  for the photo's new tags in that category; tags already right aren't written.
  Queued tag_removes count as done when reading a photo's tags. Undo also
  restores a replaced "none fits".
- Categories in multi_ids take several tags per photo (user's request,
  2026-12-25); at most one is preselected. One tag is still enough to count as
  answered. The API refuses several tags for any other category.
- Immich is the truth for which tags a photo has. `sort_answer` adds only "none
  fits", and tags still queued by dry run count as on the photo, so failed, discarded
  or later removed tags are asked again.
- categories.py: ridge classifier per category over tags with 3+ photos (max 300
  each, balanced), exact leave-one-out scores. Preselects when the lead over the
  runner-up reaches the point of 85% held-out precision and the photo is at least
  as typical as the 10th percentile of the tag's own photos.
- Writes go through Writer. Once a photo has every answer the sorted tag itself
  (not its child tags) is removed (user's request, 2026-12-25, replacing "never
  removed"; setting `untag`). In dry run the removal waits for every tag_add on
  that photo: they are chained through decision_ref, and one failure keeps the
  tag. POST /api/sort/untag clears it from photos sorted before. Undo is the
  shared 30 s undo, and puts the tag back.
- API: GET/PUT /api/sort/setup, GET /api/sort, POST /api/sort/save, /api/sort/undo.

## Layout by job, and what came with it (user's request, 2026-12-25)
- Four tabs (Home, Sort, Review, Tags); settings are sub-pages behind the gear.
- Sort groups: own photos in time order join the open group when taken within 10
  minutes of the previous one, cosine to the group's first photo is >= 0.92, and
  they need the same answers. Not yet tuned on real photos.
- New tags: placeholder "@new:<parent id>:<name>" in pending_write and sort_answer
  while queued; created (or found by name) on Apply.
- Coverage: own eligible photos minus excluded tags; per category, any tag
  inside it at any depth or "none fits" counts as covered (user's request,
  2026-12-26). Gaps use the same rule; Sort's own list still asks each category.
- Mistakes: exact leave-one-out scores from the Sort model; flagged when another
  tag leads by the preselect margin and the photo is typical of it. tag_keep
  remembers a tag the user kept. Removing the tag and adding others are separate
  choices, nothing chosen in advance (user's request, 2026-12-30).
- Safety rule widened: a real tag may also be removed here, for the one photo shown.
  With tags to add, the removal refers to them (decision_ref) and is sent only if
  all of them were applied.

## Copy tags (user's request, 2026-12-29)
- Page /tags/copy, linked from Tags: a source photo, then any number of targets
  (max 200 per copy). GET /api/copy lists every own photo with its tags (as
  positions in the tag list); POST /api/copy {asset_ids, tag_ids, remove}.
- Only adds, except in categories Sorting limits to one tag: there a photo keeps
  a different tag unless `remove` (photo -> tags the page showed as going) covers
  it. Removals wait for the added tags through decision_ref.
- Not copied: the tag being sorted, tags to skip, and tags inside either.
- Filter: photos with one tag and without another (user's request, 2026-12-29); tags
  inside either count. Kept in the address as ?tag=&without= (ids).
- Similar shots (user's request, 2026-12-29): GET /api/copy/similar groups own
  photos by Sort's rule (10 min, similarity 0.92, against the group's first
  photo) but regardless of tags and of photos in between, and returns groups
  whose copyable tags differ. Embeddings are loaded only where tags differ
  within a run of shots. "Fine as they are" stores a hash of photos + tags in
  `similar_ok`. Setting `similar` keeps the last count for Home.

## Rename and move tags (user's request, 2026-12-29)
- tagmove.py, POST /api/tag-move/plan (preview), POST /api/tag-move, GET for
  progress. Runs in a thread under the run lock. Never in dry run, nor with
  changes still queued.
- Same parent and a free name: PATCH /api/tags/{id} {name} (Immich 4, checked against
  the v4.0.0 source; v3.0.0 can't), and the reply is compared, as older versions ignore the name.
- Otherwise create the subtree at the new place, reusing tags already there (case
  ignored), then per 50 photos add the new tag and remove the old. All tag_asset
  rows count, so trashed and hidden photos aren't lost. Locked photos are left out:
  Immich refuses them to API keys.
- Deleting old tags is the only place the app deletes a tag: only if ticked for
  that move, innermost first, and only when Immich's database shows no photo and no
  tag inside. The API refuses to combine unless the page had shown it.
- Ids are handed over in: sort, exclude_tags, mistakes, tracked_tag,
  discovered_tag, sort_answer, tag_keep. Earlier actions can't be undone after it.

## Videos (user's request, 2026-12-29)
- asset.type = VIDEO. Immich embeds only the preview image, so a video's tags may
  not match its embedding. Left out of positives, hard and soft negatives, Sort's examples,
  Mistakes and Similar shots; never grouped, nothing preselected in Sort.
- Still candidates for suggestions, still sorted, copied, moved and counted in coverage.
- Setting `without_videos`: tracked tags that had their one full pass after this
  change. `remote_video`: videos on other servers as of the last run, for the mark in Review.

## Lost changes (settle.py, 2026-12-29)
- From reading Immich 4.0.0's source: tag change → SidecarWrite → AssetExtractMetadata →
  replaceAssetTags from the file. A change between reading and unlocking is overwritten.
- Settled = `asset_job_status.metadataExtractedAt` moved on since the change was sent and
  `asset_exif.lockedProperties` has no `tags`. Without these columns nothing is followed up.
- `write_check`: one row per accepted change until it has settled and is seen in the database.
  Gone: sent again, twice at most, then the pending_write becomes failed. Checked for 15 min at most.
- pending_write status `waiting`: a removal held for at most 60 s behind an open check on its photo.
  Dry run turned on meanwhile makes it `queued`.
- Several tags for one photo go through PUT /api/tags/assets. It returns a count only, so the
  database says what came of it; what is missing is sent tag by tag to get the reason.
- Lost tags page: applied tag_adds with no later write for the pair and no link now. `lost_ok` = dismissed.
