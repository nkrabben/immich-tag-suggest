# Immich Tag Suggester

Suggests photos for your existing Immich tags. It uses the CLIP embeddings
Immich already computed for smart search. You review the suggestions in a
web UI, and accepted ones get the real tag in Immich.

- **Where it runs:** on the Immich Docker host, as its own compose project
  attached to Immich's network. It is not part of Immich's compose file.
- **Reads:** Immich's Postgres through a read-only role, plus Immich's
  thumbs folder, mounted read-only. The library (originals) is never mounted.
- **Writes:** only through the Immich API, only tags, only for the tag
  owner's photos on the main server, and only once dry run is off.
- **State:** SQLite in the `tagger-data` volume (`/data/tagger.db`), with daily
  snapshots next to it (`/data/backups`).

How it works inside: [docs/design.md](docs/design.md). The original plan: [spec.md](spec.md).

## Setup

### 1. Read-only Postgres role

Run this in Immich's database container, for example
`docker exec -it immich_postgres psql -U postgres -d immich`:

```sql
CREATE ROLE tag_suggester LOGIN PASSWORD 'choose-a-password';
GRANT pg_read_all_data TO tag_suggester;
ALTER ROLE tag_suggester SET default_transaction_read_only = on;
```

The app also opens every connection read-only, so it doesn't rely on the role
setting alone.

### 2. Immich API key

Create the key as the user who owns the tags (Account Settings → API Keys).
It needs these permissions:

| Permission | Why |
|---|---|
| `tag.read`, `tag.create`, `tag.update` | find tags, create and rename `{Tag}/suggested` |
| `tag.asset` | add and remove tags on photos |
| `tag.delete` | optional: delete the old tag after moving it |
| `asset.read`, `asset.view` | asset details, thumbnail fallback |
| `user.read` | `/api/users/me`, to identify the tag owner |
| `job.read` | optional: pause while smart search is being redone. Immich only allows this for an admin's key; without it, runs go ahead |

Permission names change between Immich versions, so check them against your
server's `/api/spec.json`.

### 3. Docker settings

```bash
git clone https://github.com/nkrabben/immich-tag-suggest.git && cd immich-tag-suggest
cp example.env .env    # then edit .env
```

Only what Docker itself needs has to be in `.env`:

| Variable | Meaning |
|---|---|
| `IMMICH_THUMB_LOCATION` | host path of Immich's thumbs folder: your `THUMB_LOCATION` if thumbs are mounted separately, else `<UPLOAD_LOCATION>/thumbs` (mounted read-only) |
| `IMMICH_NETWORK` | Immich's Docker network, usually `immich_default` (`docker network ls`) |
| `TAGGER_PORT` | port for the web UI [`8080`] |

### 4. Start

```bash
docker compose up -d --build
docker compose logs | grep "setup code"
```

Open `http://<host>:8080`, choose a password with the setup code, then fill in
**Settings → Connection**: Immich address, API key, and the database role from
step 1. "Test connection" says what's wrong if something is.

To update: `git pull && docker compose up -d --build`. If the update changes the
app's database, the old one is first copied to `/data/backups/before-step-N.db`.

### Settings in `.env` instead

Every connection setting can also come from `.env`. A value changed in the app
wins over `.env` until you reset it there.

| Variable | Default |
|---|---|
| `IMMICH_URL` | `http://immich-server:2283` (Immich's compose service name; works because this container joins Immich's network) |
| `IMMICH_PUBLIC_URL` | same as `IMMICH_URL`; the address you open Immich at, for "Open in Immich" links |
| `IMMICH_API_KEY` | none |
| `IMMICH_MEDIA_PREFIX` | found automatically: the part before `/thumbs/...` in the paths Immich stores |
| `DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER` | `database`, `5432`, `immich`, `tag_suggester` |
| `DB_PASSWORD` | none |
| `TZ` | `Etc/UTC`; the schedule's timezone can also be set in Settings |
| `DRY_RUN` | unset. `true` locks dry run on, so it can't be turned off in Settings |

Keys and passwords entered in the app are stored unencrypted in
`/data/tagger.db` (readable only by the app's user), so protect backups of that
volume as you would `.env`. They are never sent back to the browser, and
changing an address means entering its key or password again.

## Other Immich servers

Settings → Other Immich servers adds servers whose photos are searched for
matches to your tags. Tags and training stay on the main server.

- **View-only.** You can match or reject their photos in Review and export
  matches as CSV, but nothing is ever written to them.
- **Same CLIP model required**, because scores mean nothing across models. It
  is checked when you save and before every run: first by comparing the
  embeddings of files that are on both servers, then by the model names in
  Immich's settings. If neither can tell, the app asks you to confirm.
- **A server that's offline** is skipped. Its pending suggestions stay, and its
  photos are scored when it's back.

Each one needs:
1. The read-only role from step 1, created on that server's database.
2. Its Postgres reachable from this container. Immich doesn't publish that port
   by default. Publish it on a LAN or VPN address only
   (`ports: ["10.0.0.5:5432:5432"]`), never to the internet.
3. A thumbnail source, or its photos show as blank tiles. Either an API key
   (shows only photos that key's user can see), or its thumbs folder mounted
   here under a name starting with `/immich-media-`, in
   `docker-compose.override.yml`:

   ```yaml
   services:
     tag-suggester:
       volumes:
         - /mnt/cabin/immich/thumbs:/immich-media-cabin/thumbs:ro
   ```

## How tags are matched

Immich turns each photo into a list of numbers (a CLIP embedding); similar
photos get similar numbers. Each tag uses one of two strategies:

| | Average look (`centroid`) | Learned boundary (`logreg`) |
|---|---|---|
| Idea | Average the tag's photos into one "typical photo", push it away from the average rejected one, suggest what's most similar | Learn which traits separate the tag's photos from rejected ones and a random sample of untagged ones |
| Photos needed | 3 | about 20 |
| Good for | Tags with one look: a certain dog, sunsets, receipts | Varied tags, and telling look-alikes apart |
| Weak when | The tag has several looks: the average resembles none of them | There are few examples, or many photos that belong to the tag are still untagged |
| Rejections | Nudge the typical photo away | Count 3× a random photo, so they help more |
| Score | Similarity | Confidence, 0 to 1 |

**Auto** uses average look below 20 photos and learned boundary from 20 up. The
automatic threshold is the score that would have found about 80% of the photos
already tagged. The two scores aren't on the same scale, so changing strategy in
the app sets a hand-picked threshold back to auto.

## The four pages

| Page | What it's for |
|---|---|
| **Home** | What needs doing, with counts |
| **Sort** | Which tags does this photo need? One tag per category, photo by photo |
| **Review** | Is this tag right? *Matches*: photos that may belong to a tracked tag. *Mistakes*: photos whose tag looks wrong |
| **Tags** | How complete is the library? The tag tree, coverage, and each tag's own settings |

Settings (the gear) also holds runs, the dry-run queue, the change history, and
snapshots and export.

### Clearing the review list

**Clear all** on the Review page empties the list, for one tag or for all of
them. It counts as neither yes nor no, so nothing is learned from it and no tags
change. Undo works for 30 seconds. Later runs only look at photos added since.
The cleared photos can come back after a full rescan, or when a tag has grown by
a quarter and all photos are looked at again.

### Sort

Goes through every photo of yours that has one tag, say `Inbox`, and asks for
a tag from each category you chose, in the order you put them. A category is
a parent tag, and offers only the tags directly under it that have no tags of
their own. With `Place/Beach` and `Place/Abroad/Paris`, `Place` offers `Beach`,
and `Place/Abroad` is a separate category offering `Paris`. Choose the tag and
the categories in Settings → Sorting.

- **Recommended** tags are already selected, so a photo with good guesses takes
  one tap. When the app isn't sure it picks nothing and lists the likeliest
  tags first. "None" means nothing in that category fits.
  When several categories sit under one parent tag, "None for all" at the
  parent answers None for each of them. Categories you leave
  unpicked are saved as None; the Save button says how many.
- **How it decides:** it learns from the photos already in the category, and
  compares its tags with each other. It preselects only at a lead where, tested
  on photos it hadn't seen, it was right about 85% of the time. A tag needs 3
  photos to be recommended; any tag can be picked.
- **All photos** shows everything still to sort as a grid, by day. Pick one,
  several (up to 200) or a whole day, and tag them in one go. If only some of
  them have a tag in a category, those keep it. Double-tap views one large.
- **Changing a tag that's already set:** tap "Change" next to it to swap it, take
  it off with "None", or add more where "Several tags" is on. Nothing changes
  until you save, and the page says which tag Save removes. The old tag goes only
  after Immich has taken the new one, and Undo puts it back. Finished photos
  aren't listed, so change those in Immich.
- **If Immich refuses a tag,** the photo stays on screen with the reason, and
  the failure is listed in Settings → Safety. A "missing permission" error on
  every photo means the API key lacks `tag.asset`.
- **Several tags:** tick "Several tags" on a category in Settings → Sorting to
  pick more than one there, say everyone in a photo. A photo that already has a
  tag in the category still counts as done.
- **Similar shots** taken within 10 minutes of each other are one card, saved
  together. Tap a shot to leave it out; it comes up next. Can be turned off.
- **New tags:** open the full list ("12 more…"), type a name, and create it in that category. In dry
  run it's created when the queue is applied. Undo takes the tag off the photo
  but leaves the new tag itself in Immich.
- **No run needed.** These tags don't have to be tracked. Photos are looked at
  when you open the page, and each batch of 40 learns from the last.
- **The starting tag is removed** once every category has a tag or "None", and
  only after Immich has taken all the new tags. Undo puts it back. Only the tag
  itself goes: a photo listed because of a child tag keeps that one. Photos that
  were already sorted keep the tag until you tap "Remove it" on the Sort page.
  Can be turned off in Settings → Sorting.
- Only your own photos on the main server are listed.
- **Skipping photos:** Settings → Sorting → "Photos to skip" takes any number of
  tags (their child tags count too), and the locked folder. Those photos are left
  out of everything: Sort, suggestions, coverage, gaps and mistakes. Skipping
  locked photos makes sense: Immich usually refuses to tag them through its API. If you list the starting tag itself,
  Sort still shows its photos.

### Coverage

Tags shows, for each category, the share of your photos that have a tag
anywhere inside it or were marked "None". A photo tagged `Place/Abroad/Paris`
counts for `Place/Abroad` and for `Place`. A category's page lists the gaps by year; tap one
to sort just those photos.

### Rename, move and combine tags

A tag's page → **Rename or move**. Choose the parent and the name; the page lists
what every tag inside would be called before you confirm. In dry run it only shows
that. One change runs at a time, not during a run, and carries on if you leave.

- **Rename** needs Immich 4 (3.0 can't yet), which does it in place: the tag, its photos and all
  settings stay as they are.
- **Move:** Immich can't, so the app makes the tags again at the new place and moves
  the photos over, trashed ones included. Each photo loses the old tag only after
  getting the new one. Sorting, tracking and skip settings follow. If it stops half
  way, do the same again.
- **Combine:** if a tag with that name is already there, the two become one. That
  can't be taken apart again.
- **Old tags** stay, empty, unless you tick "Delete the old tag"; each is deleted only
  when no photo has it, and needs `tag.delete` on the API key. Locked photos can't be
  changed through the API, so they keep the old tag, and it stays.

There's no Undo button for this: rename or move it back instead.

### Videos

Immich describes a video by its preview image only, while its tags may be about
anything in it. So videos are never used as examples: not for tracked tags, not
in Sort, and your rejections of videos don't count against a tag either. They're also
left out of Mistakes and Similar shots. They still get suggestions and still turn
up in Sort, with nothing preselected, marked ▶. A tag needs 3 photos, videos not
counted, to learn from. Tags tracked before this get one full rescan.

### Lost tags

After a tag change, Immich (2.5 and later) writes the photo's tags to its sidecar file,
reads the file back and replaces the photo's tags with what it read. A second
change made in between can get lost, although Immich accepted it. So the app:

- gives a photo all its new tags in one change, and removes a tag (such as `Inbox`)
  only once that has settled: usually a few seconds, at most a minute
- looks whether each change lasted, and sends it again if not, up to twice. After
  that it is under Settings → Dry run → Failed changes

**Settings → Lost tags** lists tags the app added at any time that are gone from the photo,
to put back or to mark as meant to be gone.

### Copy tags

Tags → **Copy tags between photos** puts one photo's tags on others. All your
photos are listed by day with their tags underneath; filter by tag, or
"Untagged". "Without…" leaves out photos with a second tag: `Place/Beach` without
`People`, say. For both, tags inside count too. A tag's page links to its photos. Tap the photo to copy from, then the ones to copy to, or a whole
day (up to 200 at a time). Each picked photo shows what it would gain before
you copy. Tap a tag at the top to leave it out, or the text under a photo to see
its full tags.

A category set up in Sorting without "Several tags" takes one tag: a photo with
a different one there keeps it, unless you tick "Replace". The old tag then goes
only after Immich has taken the new one. The starting tag, tags to skip and
`/suggested` tags are never copied. Dry run and Undo work as everywhere else.

**Similar shots** lists near-identical photos whose tags differ: taken within 10
minutes of each other and looking alike, as in Sort. Each group shows what they
all have, and what only some have. "Copy from this" picks the others for you;
"Fine as they are" hides the group until its photos or tags change. Home shows
how many there were when the page was last opened.

### Empty tags

Tags → **Empty** lists tags you could delete: on no photo at all, trashed and
hidden ones included, with no tag inside them in use and nothing queued for them.
A tag can show "0 photos" and not be listed, if its photos are in the trash. The
app doesn't delete them; each row opens the tag in Immich.

### Mistakes

Compares each tagged photo with the rest of its category, using a model that
never saw that photo, and lists those that confidently look like another tag.
For each photo you can take the tag off, add the suggested ones or others, both,
or neither. A tag you keep is remembered as right and not asked about again;
**Skip** decides nothing. When a tag is swapped, the old one goes only once Immich
has confirmed the new ones. Expect some of the finds to be fine as they are.

### Change history

**Settings → Change history** lists everything the app did to tags, newest first,
also for one tag or one photo (paste its link from Immich). **Take back** works long
after the 30 seconds of Undo. It leaves alone what has changed again since, and what
is gone. Cleared lists and moved tags can't be taken back here.

### Is the threshold right?

A tracked tag's page shows how many of its suggestions you accepted each month. After
30 reviewed suggestions it also says whether another threshold would have served you
better, with a button to use it. It can only judge what it showed you: if you accept nearly
everything it suggests a lower threshold, but not which.

## Snapshots, restore and export

Once a day the app copies its own database to `/data/backups`, checks the copy, and
writes its SHA-256 next to it. It keeps 14; change that, or write one now, under
**Settings → Snapshots and export**. They are on the same disk as the original, so include the
volume in your own backup. They hold the Immich API key and passwords.

To go back to a snapshot, on the Docker host:

```bash
docker compose stop
docker compose run --rm --no-deps --entrypoint sh tag-suggester -c '
  cd /data/backups && sha256sum --check tagger-2027-01-01.db.sha256 &&
  mkdir -p /data/replaced && mv /data/tagger.db* /data/replaced/ &&
  cp tagger-2027-01-01.db /data/tagger.db'
docker compose up -d
```

This brings back what the app knew that day. Tags in Immich don't change.

The same page exports, as CSV or JSON and without any keys:
- **Tag changes:** every tag put on or taken off a photo by this app, when, by which
  action, and whether Immich did it
- **Decisions:** what Immich doesn't know: suggestions accepted and rejected, "None" answers,
  tags you confirmed as right

## Auth

One shared password, which gives a signed cookie valid for 30 days. On first
start you choose it in the browser with the setup code from the log; change it
under Settings → Login. Or set one of these in `.env`, which wins over the app:
- `APP_PASSWORD`: the password. Also the way back in if you forget the one set in the app.
- `AUTH_PROXY_HEADER`: trust a header set by your reverse proxy (for
  example `Remote-User` from Authelia). **The proxy must strip that header
  from client requests**, or anyone can send it. Don't publish the port
  directly if you use this.
- `AUTH_DISABLED=true`: no login. Use it only on a trusted network.

Until a password or one of these is set, the API refuses every request.

## Sidecars and `/suggested` tags

Pending suggestions can be mirrored into Immich as `{Tag}/suggested` tags
(Settings → "Show pending suggestions in Immich", off by default). If your Immich writes tags to XMP
sidecars or embedded metadata, those temporary tags would end up in sidecars
and exports. Check before you turn the mirror on: add a test tag to one photo
and look at its `.xmp`. If the tag shows up there, keep the mirror off.

## Go-live checklist

The app starts in dry run. In that mode nothing is written to
Immich: accepts and rejects are recorded, and their Immich changes queue up
under Settings → Queued changes.

1. Confirm the API key permissions. Confirm the role is read-only: as
   `tag_suggester`, `CREATE TABLE t (x int);` must fail.
2. Check sidecar behaviour (above) and set the `/suggested` mirror on or off.
3. Run once on a tag and review the suggestions.
4. Turn Dry run off in Settings. If the switch is locked, remove `DRY_RUN=true`
   from `.env` and run `docker compose up -d`.
5. When asked, Apply or Discard the queued changes.
6. Accept one suggestion and confirm within a few seconds that the photo has
   the real tag in Immich.

## First checks against a real Immich

This was built and tested against a synthetic Immich schema and a mocked
API. On first deploy, check:
- the startup schema check passes on your Immich version
- thumbnails load from disk. If `IMMICH_THUMB_LOCATION` (or a media prefix you set)
  is wrong, your own photos still show (fetched from the Immich API instead),
  but other users' photos have no thumbnail. A prefix mismatch is logged;
  a wrong mount is not.
- locked-folder, archived and trashed photos never appear in Review
- the API endpoint names in `/api/spec.json` match (tags, assets, jobs)
- tag rename works (used to keep `{Tag}/suggested` in step)

## Development

The tests need Postgres 17 with pgvector and Chromium installed locally
(`initdb` runs a throwaway cluster per session):

```bash
uv sync
cd web && npm ci && npm run build && cd ..
uv run pytest
uv run ruff check src tests && (cd web && npm run check)
AUTH_DISABLED=true DATA_DIR=./data uv run tagger
```

GitHub runs the same on each push (`.github/workflows/ci.yml`).

## Limitations

- Only suggests tags that already exist and have example photos. It doesn't
  invent new tags.
- One tag owner per install. Other users' photos, and photos on other servers, are never tagged.
- Depends on Immich's DB schema, which changes between releases. The startup
  check catches mismatches but doesn't fix them.
- Needs smart search (CLIP) to have run in Immich. Photos with no embedding
  are skipped until they have one.
