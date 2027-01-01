# Design notes

How the app works today where that isn't plain from the code, and who decided
what when. The original plan is [spec.md](../spec.md); this file wins where they
disagree. User documentation is the [README](../README.md).

## Modules

| File | Job |
|---|---|
| `immich_db.py`, `immich_api.py` | all reads from Immich's database; all calls to its API |
| `writes.py` | the only way to change a tag: checks, queue, sending, recovery |
| `settle.py` | follows up whether a change lasted |
| `runner.py`, `scorer.py`, `servers.py` | runs: look for photos that fit a tracked tag |
| `review.py` | accept, reject, clear, and undo for every page |
| `categories.py` | categories and which photos have an answer in them |
| `sorting.py`, `mistakes.py`, `copying.py`, `tagmove.py` | one per page |
| `chooser.py`, `similar.py` | which tag of a category fits best; what counts as the same shot |
| `history.py`, `quality.py` | change history, late undo, export; advice on thresholds |
| `state.py`, `migrate.py`, `backup.py` | the app's own database, its upgrades, its snapshots |

## How a change reaches Immich (2027-01-01)
- Recorded before it is sent: `pending_write` rows are committed as `sending`
  together with the decision and its `action_log` entry, then sent, and each result
  is committed as it comes in. So whatever Immich was told is always on record.
- Nothing holds SQLite's write lock while waiting for Immich. `Writer.exclusive()`, a
  lock in the process, keeps actions in order instead. It is only taken with no
  transaction open, or it could deadlock with SQLite's own lock.
- Rows still `sending` that nobody is sending were interrupted by a restart.
  `Writer.recover()` compares them with Immich's database: applied or failed. Undo
  refuses to touch an action until that is known.
- `Writer.swap()` is the one place for "add these, then remove those": a removal refers
  to the added tags (`decision_ref`) and is sent only if all of them were applied.

## The app's own database (2027-01-01)
- `PRAGMA user_version` counts the steps in `migrate.py`. Before any step, the
  database is copied to `backups/before-step-N.db`. Never change a step that has been released; add one.
- Daily snapshots: an hourly job that does nothing if the day has one (`backup_keep`
  days, 0 = off). `VACUUM INTO`, integrity check, then renamed into place, with a
  `.sha256`. Never downloadable, as they hold the API key and passwords.
- Exports hold no secrets. `changes` is every `pending_write`, `decisions` what Immich can't know.
- A run that was going on when the app stopped is closed as failed at the next start.

## Change history (2027-01-01)
- Every change belongs to an `action_log` entry (`pending_write.action_id`). "Take back"
  works at any age for accept, reject, sort, change, keep, copy, similar, untag and restore.
  Not for clear (runs have moved on since), moves, or an undo itself.
- Left alone when taking back: a tag that changed again later on that photo, a tag or photo
  that is gone, and what was decided about such a photo.
- It closes the 30 s undo, which always concerns the latest action.

## Advice on thresholds (2027-01-01)
- From the last 300 decisions scored by the strategy in use now; 30 are needed.
- Raise: to the highest threshold that keeps 95% of the accepted ones, if that
  spares at least a fifth of the rejected ones. Lower: if nine in ten of the least certain
  quarter were accepted; no number is given, as nothing below the threshold was ever reviewed.

## Decisions after the spec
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
- chooser.py: ridge classifier per category over tags with 3+ photos (max 300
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
  they need the same answers. Not yet tuned on real photos;
  the three numbers are in similar.py.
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
