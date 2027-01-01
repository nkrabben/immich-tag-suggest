"""In-memory stand-in for the Immich REST API, via httpx.MockTransport.

Records every request so tests can assert exactly which writes were sent.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field

import httpx

WRITE_METHODS = {"POST", "PUT", "DELETE", "PATCH"}


@dataclass
class MockImmich:
    owner_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    version: tuple[int, int, int] = (2, 3, 1)
    smart_search_active: bool = False
    admin: bool = True  # only an admin's key may look at the job queues
    tags: dict[str, dict] = field(default_factory=dict)  # id -> {id, name, value, parentId}
    tag_assets: dict[str, set[str]] = field(default_factory=dict)  # tag id -> asset ids
    locked_assets: set[str] = field(default_factory=set)  # tag writes -> no_permission
    fail_status: int | None = None  # force every write to return this status
    requests: list[httpx.Request] = field(default_factory=list)
    after_write: Callable[[], None] | None = None  # e.g. to copy the new state to Postgres

    @property
    def writes(self) -> list[tuple[str, str, list[str]]]:
        out = []
        for r in self.requests:
            if r.method in WRITE_METHODS:
                body = json.loads(r.content) if r.content else {}
                out.append((r.method, r.url.path, body.get("ids", [])))
        return out

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.serve), base_url="http://immich")

    def serve(self, req: httpx.Request) -> httpx.Response:
        r = self.handle(req)
        if req.method in WRITE_METHODS and self.after_write:
            self.after_write()
        return r

    def handle(self, req: httpx.Request) -> httpx.Response:
        self.requests.append(req)
        if req.headers.get("x-api-key") != "test-key":
            return httpx.Response(401, json={"message": "Invalid API key"})
        p, m = req.url.path, req.method
        if m in WRITE_METHODS and self.fail_status:
            return httpx.Response(self.fail_status)
        if p == "/api/users/me":
            return httpx.Response(200, json={"id": self.owner_id, "name": "Owner", "email": "o@x"})
        if p == "/api/server/version":
            a, b, c = self.version
            return httpx.Response(200, json={"major": a, "minor": b, "patch": c})
        if p == "/api/jobs" and not self.admin:
            return httpx.Response(403, json={"message": "Forbidden"})
        if p == "/api/jobs":
            return httpx.Response(200, json={"smartSearch": {
                "jobCounts": {"active": int(self.smart_search_active), "waiting": 0},
                "queueStatus": {"isActive": self.smart_search_active}}})
        if p == "/api/tags" and m == "GET":
            return httpx.Response(200, json=list(self.tags.values()))
        if p == "/api/tags" and m == "POST":
            body = json.loads(req.content)
            tid = str(uuid.uuid4())
            parent = self.tags.get(body.get("parentId") or "")
            value = f"{parent['value']}/{body['name']}" if parent else body["name"]
            self.tags[tid] = {"id": tid, "name": body["name"], "value": value, "parentId": body.get("parentId"),
                              "color": body.get("color")}
            return httpx.Response(201, json=self.tags[tid])
        if p == "/api/tags/assets" and m == "PUT":
            body = json.loads(req.content)
            for t in body["tagIds"]:
                self.tag_assets.setdefault(t, set()).update(a for a in body["assetIds"] if a not in self.locked_assets)
            return httpx.Response(200, json={"count": len(body["assetIds"])})
        mt = re.fullmatch(r"/api/tags/([^/]+)", p)
        if mt and mt.group(1) in self.tags:
            tag = self.tags[mt.group(1)]
            if m == "PATCH":
                old, tag["name"] = tag["value"], json.loads(req.content)["name"]
                new = "/".join([*old.split("/")[:-1], tag["name"]])
                for t in self.tags.values():
                    if t["value"] == old or t["value"].startswith(old + "/"):
                        t["value"] = new + t["value"][len(old):]
                return httpx.Response(200, json=tag)
            if m == "DELETE":
                for i in [i for i, t in self.tags.items() if (t["value"] + "/").startswith(tag["value"] + "/")]:
                    del self.tags[i]
                    self.tag_assets.pop(i, None)
                return httpx.Response(204)
        mt = re.fullmatch(r"/api/tags/([^/]+)/assets", p)
        if mt and m in ("PUT", "DELETE"):
            tid = mt.group(1)
            if tid not in self.tags:
                return httpx.Response(400, json={"message": "Tag not found"})
            have = self.tag_assets.setdefault(tid, set())
            res = []
            for a in json.loads(req.content)["ids"]:
                if a in self.locked_assets:
                    res.append({"id": a, "success": False, "error": "no_permission"})
                elif m == "PUT" and a in have:
                    res.append({"id": a, "success": False, "error": "duplicate"})
                elif m == "DELETE" and a not in have:
                    res.append({"id": a, "success": False, "error": "not_found"})
                else:
                    (have.add if m == "PUT" else have.discard)(a)
                    res.append({"id": a, "success": True})
            return httpx.Response(200, json=res)
        mt = re.fullmatch(r"/api/assets/([^/]+)/thumbnail", p)
        if mt:
            return httpx.Response(200, content=b"\xff\xd8api-thumb", headers={"content-type": "image/jpeg"})
        return httpx.Response(404, json={"message": f"mock: no route {m} {p}"})

    def add_tag(self, value: str, parent_id: str | None = None) -> str:
        tid = str(uuid.uuid4())
        self.tags[tid] = {"id": tid, "name": value.rsplit("/", 1)[-1], "value": value, "parentId": parent_id}
        return tid
