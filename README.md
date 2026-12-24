# Immich Tag Suggester

Suggests photos for your existing Immich tags. It uses the CLIP embeddings
Immich already computed for smart search. You review the suggestions in a
web UI, and accepted ones get the real tag in Immich.

- **Where it runs:** on the Immich Docker host, as its own compose project
  attached to Immich's network. It is not part of Immich's compose file.
- **Reads:** Immich's Postgres through a read-only role, plus Immich's
  thumbs folder, mounted read-only. The library (originals) is never mounted.
- **Writes:** only through the Immich API, only tags, only for the tag
  owner's photos, and only once `DRY_RUN=false`.
- **State:** SQLite in the `tagger-data` volume (`/data/tagger.db`).

Full design: [spec.md](spec.md).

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
| `asset.read`, `asset.view` | asset details, thumbnail fallback |
| `user.read` | `/api/users/me`, to identify the tag owner |
| `job.read` | check that smart search has finished |

Permission names change between Immich versions, so check them against your
server's `/api/spec.json`.

### 3. Configure

```bash
git clone https://github.com/nkrabben/immich-tag-suggest.git && cd immich-tag-suggest
cp example.env .env    # then edit .env
```

You must set:

| Variable | Meaning |
|---|---|
| `IMMICH_THUMB_LOCATION` | host path of Immich's thumbs folder: your `THUMB_LOCATION` if thumbs are mounted separately, else `<UPLOAD_LOCATION>/thumbs` (mounted read-only) |
| `IMMICH_NETWORK` | Immich's Docker network, usually `immich_default` (`docker network ls`) |
| `IMMICH_API_KEY` | the tag owner's API key |
| `IMMICH_PUBLIC_URL` | the address you open Immich at, for "open in Immich" links |
| `IMMICH_MEDIA_PREFIX` | the path prefix Immich stores in its DB, before `/thumbs/...`: `/usr/src/app/upload` on older installs, `/data` on newer ones. Check one row with `SELECT path FROM asset_file LIMIT 1;` |
| `DB_PASSWORD` | password of the `tag_suggester` role |
| `APP_PASSWORD` or `AUTH_PROXY_HEADER` | UI login (see Auth) |

Optional settings (defaults in brackets): `IMMICH_URL` [`http://immich-server:2283`],
`DB_HOST` [`database`], `DB_PORT` [`5432`], `DB_NAME` [`immich`],
`DB_USER` [`tag_suggester`], `TAGGER_PORT` [`8080`], `DRY_RUN` [`true`],
`TZ` [UTC]. `DB_HOST` and `IMMICH_URL` use Immich's compose service names.
They work because this container joins Immich's network.

### 4. Start

```bash
docker compose up -d --build
docker compose logs -f
```

Then open `http://<host>:8080`. If the schema check fails at startup, the UI
shows a banner and the log says what doesn't match.

To update: `git pull && docker compose up -d --build`.

## Auth

Set exactly one:
- `APP_PASSWORD`: one shared password, which gives a signed cookie valid for 30 days.
- `AUTH_PROXY_HEADER`: trust a header set by your reverse proxy (for
  example `Remote-User` from Authelia). **The proxy must strip that header
  from client requests**, or anyone can send it. Don't publish the port
  directly if you use this.
- `AUTH_DISABLED=true`: no login. Use it only on a trusted network.

If none of these is set, the API refuses every request, so a missing
variable never leaves the app open.

## Sidecars and `/suggested` tags

Pending suggestions can be mirrored into Immich as `{Tag}/suggested` tags
(Settings → "Show pending suggestions in Immich", off by default). If your Immich writes tags to XMP
sidecars or embedded metadata, those temporary tags would end up in sidecars
and exports. Check before you turn the mirror on: add a test tag to one photo
and look at its `.xmp`. If the tag shows up there, keep the mirror off.

## Go-live checklist

The app starts with `DRY_RUN=true`. In that mode nothing is written to
Immich: accepts and rejects are recorded, and their Immich changes queue up
under Settings → Queued changes.

1. Confirm the API key permissions. Confirm the role is read-only: as
   `tag_suggester`, `CREATE TABLE t (x int);` must fail.
2. Check sidecar behaviour (above) and set the `/suggested` mirror on or off.
3. Run once on a tag and review the suggestions.
4. Set `DRY_RUN=false` in `.env`, then `docker compose up -d`. That only
   unlocks the Dry run switch in Settings; turn it off there.
5. When asked, Apply or Discard the queued changes.
6. Accept one suggestion and confirm within a few seconds that the photo has
   the real tag in Immich.

## First checks against a real Immich

This was built and tested against a synthetic Immich schema and a mocked
API. On first deploy, check:
- the startup schema check passes on your Immich version
- thumbnails load from disk. If `IMMICH_MEDIA_PREFIX` or `IMMICH_THUMB_LOCATION`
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
DRY_RUN=true AUTH_DISABLED=true DATA_DIR=./data uv run tagger
```

## Limitations

- Only suggests tags that already exist and have example photos. It doesn't
  invent new tags.
- One tag owner per install. Other users' photos are never tagged.
- Depends on Immich's DB schema, which changes between releases. The startup
  check catches mismatches but doesn't fix them.
- Needs smart search (CLIP) to have run in Immich. Photos with no embedding
  are skipped until they have one.
