"""GitLab, through `/api/v4`."""

import asyncio
import base64
import ssl
import time
from typing import Any
from urllib.parse import quote

import httpx

from app.git import SETTLE_SECONDS, Commit, Conflict, MergeRequest, State, Status

#: A pipeline in any other state is still to finish.
_FINISHED: dict[str, State] = {
    "success": "success",
    "failed": "failure",
    "canceled": "failure",
    "skipped": "failure",
}


class GitLab:
    def __init__(
        self, url: str, repository: str, token: str, verify: ssl.SSLContext | bool = True
    ) -> None:
        self._project = f"/projects/{quote(repository, safe='')}"
        self._http = httpx.AsyncClient(
            base_url=f"{url.rstrip('/')}/api/v4",
            headers={"PRIVATE-TOKEN": token},
            verify=verify,
            timeout=30,
        )

    async def _get(self, path: str, /, **params: Any) -> Any | None:
        response = await self._http.get(f"{self._project}{path}", params=params)
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.json()

    async def _send(self, method: str, path: str, body: dict[str, Any]) -> Any:
        response = await self._http.request(method, f"{self._project}{path}", json=body)
        response.raise_for_status()
        return response.json() if response.content else None

    async def read(self, ref: str, path: str) -> tuple[str, str] | None:
        found = await self._get(f"/repository/files/{quote(path, safe='')}", ref=ref)
        if found is None:
            return None
        return base64.b64decode(found["content"]).decode(), found["blob_id"]

    async def head(self, branch: str) -> str | None:
        found = await self._get(f"/repository/branches/{quote(branch, safe='')}")
        return None if found is None else str(found["commit"]["id"])

    async def commit(
        self,
        branch: str,
        files: dict[str, tuple[str | None, str | None]],
        message: str,
        author: str,
        start: str | None = None,
    ) -> str:
        # GitLab checks a file's last commit rather than its blob, so the blob id is compared
        # here, just before the write. Between the two a write can still slip in; GitLab gives
        # no blob precondition to close that.
        # GitLab checks a file's last commit rather than its blob, so the blob is compared here,
        # just before the write.
        actions = []
        for path, (content, blob) in sorted(files.items()):
            current = await self.read(start or branch, path)
            if (current[1] if current else None) != blob:
                raise Conflict(f"{path} changed on {branch}")
            if content is None:
                actions.append({"action": "delete", "file_path": path})
            else:
                action = "update" if blob else "create"
                actions.append({"action": action, "file_path": path, "content": content})
        body: dict[str, Any] = {
            "branch": branch,
            "commit_message": message,
            "author_name": author,
            "author_email": f"{author}@apchi.invalid",
            "actions": actions,
        }
        if start:
            body["start_branch"] = start
        response = await self._http.post(f"{self._project}/repository/commits", json=body)
        if response.status_code == 400:
            raise Conflict(response.text)
        response.raise_for_status()
        return str(response.json()["id"])

    async def branches(self, prefix: str) -> list[str]:
        found = await self._get("/repository/branches", search=f"^{prefix}", per_page=100) or []
        return [str(branch["name"]) for branch in found]

    async def ahead(self, base: str, branch: str) -> int:
        found = await self._get("/repository/compare", **{"from": base, "to": branch}) or {}
        return len(found.get("commits") or [])

    async def delete_branch(self, branch: str) -> None:
        response = await self._http.delete(
            f"{self._project}/repository/branches/{quote(branch, safe='')}"
        )
        if response.status_code != 404:
            response.raise_for_status()

    def _request(self, found: dict[str, Any]) -> MergeRequest:
        return MergeRequest(
            number=found["iid"],
            branch=found["source_branch"],
            target=found["target_branch"],
            head=found["sha"],
            url=found["web_url"],
            opened=found["created_at"],
        )

    async def open_merge_request(self, branch: str, target: str, title: str) -> MergeRequest:
        found = await self._send(
            "POST",
            "/merge_requests",
            {
                "source_branch": branch,
                "target_branch": target,
                "title": title,
                "remove_source_branch": True,
            },
        )
        return self._request(found)

    async def merge_requests(self) -> list[MergeRequest]:
        found = await self._get("/merge_requests", state="opened", per_page=100) or []
        return [self._request(request) for request in found]

    async def auto_merge(self, request: MergeRequest, message: str) -> None:
        # GitLab checks a new request's mergeability in the background, and refuses to merge it
        # until it has.
        deadline = time.monotonic() + SETTLE_SECONDS
        path = f"/merge_requests/{request.number}"
        while (await self._get(path) or {}).get("merge_status") in ("unchecked", "checking"):
            if time.monotonic() > deadline:
                raise TimeoutError(f"GitLab did not finish checking merge request {request.number}")
            await asyncio.sleep(1)
        await self._send(
            "PUT",
            f"{path}/merge",
            {
                "merge_commit_message": message,
                "sha": request.head,
                "merge_when_pipeline_succeeds": True,
                "should_remove_source_branch": True,
            },
        )

    async def close(self, request: MergeRequest) -> None:
        await self._send("PUT", f"/merge_requests/{request.number}", {"state_event": "close"})

    async def checks(self, request: MergeRequest) -> Status | None:
        found = await self._get(f"/merge_requests/{request.number}") or {}
        pipeline = found.get("head_pipeline")
        if not pipeline or pipeline.get("sha") != request.head:
            return None
        return Status(
            state=_FINISHED.get(pipeline["status"], "pending"),
            description=f"Pipeline {pipeline['status']}",
            url=pipeline.get("web_url") or "",
        )

    async def history(self, branch: str, limit: int, path: str | None = None) -> list[Commit]:
        return await self._commits(
            ref_name=branch, per_page=limit, **({"path": path} if path else {})
        )

    async def mainline(self, branch: str, limit: int, path: str) -> list[Commit]:
        return await self._commits(ref_name=branch, per_page=limit, first_parent="true", path=path)

    async def _commits(self, **params: Any) -> list[Commit]:
        found = await self._get("/repository/commits", **params) or []
        return [
            Commit(
                sha=item["id"],
                message=item["message"].strip(),
                author=item["author_name"],
                date=item["authored_date"],
                parents=tuple(item.get("parent_ids") or ()),
            )
            for item in found
        ]

    async def aclose(self) -> None:
        await self._http.aclose()
