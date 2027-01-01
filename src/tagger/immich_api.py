"""Immich REST API client. Every change to Immich data goes through here.

This class performs real HTTP. Whether a write happens at all (dry run vs
live) is decided one level up, in writes.py; nothing else should call the
tag/untag methods directly.

Endpoint names follow Immich's OpenAPI spec as of v1.13x/v2; verify against
/api/spec.json on the target instance.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Any

import httpx

log = logging.getLogger(__name__)

WRITES_PER_SECOND = 20
RETRIES = 3


class ImmichError(RuntimeError):
    pass


class ImmichAuthError(ImmichError):
    """401/403: retrying won't help (bad key, missing scope, locked asset)."""


@dataclass
class WriteResult:
    asset_id: str
    ok: bool
    error: str | None = None
    noop: bool = False  # already in the requested state; we changed nothing


class _RateLimiter:
    def __init__(self, per_second: float):
        self.interval = 1.0 / per_second
        self.next_at = 0.0
        self.lock = threading.Lock()

    def wait(self) -> None:
        with self.lock:
            now = time.monotonic()
            delay = self.next_at - now
            self.next_at = max(now, self.next_at) + self.interval
        if delay > 0:
            time.sleep(delay)


class ImmichAPI:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        client: httpx.Client | None = None,
        writes_per_second: float = WRITES_PER_SECOND,
        backoff_base: float = 0.5,
        retries: int = RETRIES,
    ):
        self.client = client or httpx.Client(timeout=30)
        self.retries = retries
        self.configure(base_url, api_key)
        self.limiter = _RateLimiter(writes_per_second)
        self.backoff_base = backoff_base

    def configure(self, base_url: str, api_key: str) -> None:
        """Point at another address or key (Settings → Connection)."""
        self.base = base_url.rstrip("/")
        # Kept off the instance's repr and never returned by any route.
        self._headers = {"x-api-key": api_key, "Accept": "application/json"}

    def __repr__(self) -> str:
        return f"ImmichAPI({self.base!r})"

    # ---- plumbing -------------------------------------------------------------

    def _request(self, method: str, path: str, *, write: bool = False, **kw: Any) -> httpx.Response:
        url = f"{self.base}{path}"
        last: Exception | None = None
        for attempt in range(self.retries):
            if write:
                self.limiter.wait()
            try:
                r = self.client.request(method, url, headers=self._headers, **kw)
            except httpx.TransportError as e:
                last = e
            else:
                if r.status_code in (401, 403):
                    raise ImmichAuthError(f"{method} {path}: HTTP {r.status_code} {r.text[:200]}")
                if r.status_code == 429 or r.status_code >= 500:
                    last = ImmichError(f"{method} {path}: HTTP {r.status_code}")
                else:
                    if r.status_code >= 400:
                        raise ImmichError(f"{method} {path}: HTTP {r.status_code} {r.text[:200]}")
                    return r
            if attempt + 1 < self.retries:
                time.sleep(self.backoff_base * 2**attempt)
        raise ImmichError(f"{method} {path} failed after {self.retries} tries: {last}")

    def _get(self, path: str, **kw: Any) -> Any:
        return self._request("GET", path, **kw).json()

    # ---- reads ----------------------------------------------------------------

    def me(self) -> dict:
        return self._get("/api/users/me")

    def server_version(self) -> str:
        v = self._get("/api/server/version")
        return f"{v.get('major')}.{v.get('minor')}.{v.get('patch')}"

    def smart_search_running(self) -> bool | None:
        """True if Immich's smart-search (CLIP) queue has active or waiting jobs.
        None: can't tell, as only an admin's key may look at the queues."""
        try:
            try:
                data = self._get("/api/jobs")
            except ImmichError as e:
                if "HTTP 404" not in str(e):
                    raise
                data = self._get("/api/queues")  # newer Immich renamed jobs → queues
        except ImmichAuthError as e:
            log.warning("can't see whether smart search is running, going on without: %s", e)
            return None
        q: Any = None
        if isinstance(data, dict):
            q = data.get("smartSearch")
        elif isinstance(data, list):
            q = next((x for x in data if x.get("name") == "smartSearch"), None)
        if not q:
            return False
        counts = q.get("jobCounts") or q.get("statistics") or {}
        status = q.get("queueStatus") or {}
        return bool(counts.get("active") or counts.get("waiting") or status.get("isActive"))

    def list_tags(self) -> list[dict]:
        return self._get("/api/tags")

    def thumbnail(self, asset_id: str, size: str) -> tuple[bytes, str]:
        r = self._request("GET", f"/api/assets/{asset_id}/thumbnail", params={"size": size})
        return r.content, r.headers.get("content-type", "image/jpeg")

    # ---- writes (call only from writes.py) ------------------------------------

    def rename_tag(self, tag_id: str, name: str) -> dict:
        """Immich 4 can do this; older ones refuse it, or ignore the name. Compare the reply."""
        log.info("immich write: rename tag=%s to name=%s", tag_id, name)
        path = f"/api/tags/{tag_id}"
        try:
            return self._request("PATCH", path, write=True, json={"name": name}).json()
        except ImmichError as e:
            if "HTTP 404" not in str(e):
                raise
            return self._request("PUT", path, write=True, json={"name": name}).json()  # before PATCH existed

    def delete_tag(self, tag_id: str) -> None:
        """Takes the tags inside it along."""
        log.info("immich write: delete tag=%s", tag_id)
        self._request("DELETE", f"/api/tags/{tag_id}", write=True)

    def create_tag(self, name: str, parent_id: str | None = None, color: str | None = None) -> dict:
        body: dict[str, Any] = {"name": name}
        if parent_id:
            body["parentId"] = parent_id
        if color:
            body["color"] = color
        log.info("immich write: create tag name=%s parent=%s", name, parent_id)
        return self._request("POST", "/api/tags", write=True, json=body).json()

    def tag_assets(self, tag_id: str, asset_ids: list[str]) -> list[WriteResult]:
        return self._bulk("PUT", tag_id, asset_ids)

    def untag_assets(self, tag_id: str, asset_ids: list[str]) -> list[WriteResult]:
        return self._bulk("DELETE", tag_id, asset_ids)

    def add_tags(self, tag_ids: list[str], asset_ids: list[str]) -> None:
        """All tags on all photos, as one change to each photo. Immich answers with
        a count only and skips what it may not touch: check what came of it."""
        for a in asset_ids:
            log.info("immich write: tag asset=%s tags=%s", a, ",".join(tag_ids))
        self._request("PUT", "/api/tags/assets", write=True, json={"tagIds": tag_ids, "assetIds": asset_ids})

    def _bulk(self, method: str, tag_id: str, asset_ids: list[str]) -> list[WriteResult]:
        if not asset_ids:
            return []
        verb = "tag" if method == "PUT" else "untag"
        for a in asset_ids:
            log.info("immich write: %s asset=%s tag=%s", verb, a, tag_id)
        try:
            r = self._request(method, f"/api/tags/{tag_id}/assets", write=True, json={"ids": asset_ids})
        except ImmichAuthError as e:
            return [WriteResult(a, False, f"Locked photo or missing permission: tag it in Immich ({e})") for a in asset_ids]
        body = r.json() if r.content else []
        by_id = {x.get("id"): x for x in body} if isinstance(body, list) else {}
        out = []
        for a in asset_ids:
            x = by_id.get(a)
            if x is None:
                # Never assume: a photo counted as tagged here would just turn up again.
                out.append(WriteResult(a, False, "Immich's reply didn't mention this photo"))
            elif x.get("success"):
                out.append(WriteResult(a, True))
            elif x.get("error") == "duplicate" and method == "PUT":
                out.append(WriteResult(a, True, noop=True))  # already tagged
            elif x.get("error") == "not_found" and method == "DELETE":
                out.append(WriteResult(a, True, noop=True))  # already untagged
            elif x.get("error") == "no_permission":
                out.append(WriteResult(a, False, "Locked photo: tag it in Immich"))
            else:
                out.append(WriteResult(a, False, f"Immich error: {x.get('error')}"))
        return out
