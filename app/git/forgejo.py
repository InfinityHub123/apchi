"""Forgejo and Gitea, through their shared `/api/v1`."""

import asyncio
import base64
import ssl
import time
from typing import Any

import httpx

from app.git import SETTLE_SECONDS, STATUS_CONTEXT, Commit, Conflict, MergeRequest, State, Status


class Forgejo:
    def __init__(
        self, url: str, repository: str, token: str, verify: ssl.SSLContext | bool = True
    ) -> None:
        self._repo = f"/repos/{repository}"
        self._http = httpx.AsyncClient(
            base_url=f"{url.rstrip('/')}/api/v1",
            headers={"Authorization": f"token {token}"},
            verify=verify,
            timeout=30,
        )

    async def _get(self, path: str, /, **params: Any) -> Any | None:
        response = await self._http.get(f"{self._repo}{path}", params=params)
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.json()

    async def _send(self, method: str, path: str, body: dict[str, Any]) -> Any:
        response = await self._http.request(method, f"{self._repo}{path}", json=body)
        response.raise_for_status()
        return response.json() if response.content else None

    async def read(self, ref: str, path: str) -> tuple[str, str] | None:
        found = await self._get(f"/contents/{path}", ref=ref)
        if found is None:
            return None
        return base64.b64decode(found["content"]).decode(), found["sha"]

    async def head(self, branch: str) -> str | None:
        found = await self._get(f"/branches/{branch}")
        return None if found is None else str(found["commit"]["id"])

    async def commit(
        self,
        branch: str,
        files: dict[str, tuple[str | None, str | None]],
        message: str,
        author: str,
        start: str | None = None,
    ) -> str:
        changes = []
        for path, (content, blob) in sorted(files.items()):
            change: dict[str, Any] = {"path": path}
            if content is None:
                change |= {"operation": "delete", "sha": blob}
            else:
                encoded = base64.b64encode(content.encode()).decode()
                change |= {"operation": "update" if blob else "create", "content": encoded}
                if blob:
                    change["sha"] = blob
            changes.append(change)
        body: dict[str, Any] = {
            "message": message,
            "author": {"name": author, "email": f"{author}@apchi.invalid"},
            "files": changes,
        }
        body |= {"branch": start, "new_branch": branch} if start else {"branch": branch}
        response = await self._http.post(f"{self._repo}/contents", json=body)
        # A blob id that no longer matches, or a file created twice.
        if response.status_code in (409, 422):
            raise Conflict(response.text)
        response.raise_for_status()
        return str(response.json()["commit"]["sha"])

    async def delete_branch(self, branch: str) -> None:
        response = await self._http.delete(f"{self._repo}/branches/{branch}")
        if response.status_code != 404:
            response.raise_for_status()

    def _request(self, found: dict[str, Any]) -> MergeRequest:
        return MergeRequest(
            number=found["number"],
            branch=found["head"]["ref"],
            target=found["base"]["ref"],
            head=found["head"]["sha"],
            url=found["html_url"],
        )

    async def open_merge_request(self, branch: str, target: str, title: str) -> MergeRequest:
        found = await self._send("POST", "/pulls", {"head": branch, "base": target, "title": title})
        return self._request(found)

    async def merge_requests(self) -> list[MergeRequest]:
        found = await self._get("/pulls", state="open", limit=50) or []
        # Just after a merge, a merged request can still be listed as open.
        return [self._request(pull) for pull in found if not pull.get("merged")]

    async def merge(self, request: MergeRequest, message: str) -> None:
        # Forgejo checks a new request's mergeability in the background, and refuses to merge
        # it (404 or 405) until it has; and it updates the target branch in the background too.
        deadline = time.monotonic() + SETTLE_SECONDS
        before = await self.head(request.target)
        body = {"Do": "merge", "MergeTitleField": message, "head_commit_id": request.head}
        while True:
            response = await self._http.post(
                f"{self._repo}/pulls/{request.number}/merge", json=body
            )
            if response.status_code not in (404, 405) or time.monotonic() > deadline:
                response.raise_for_status()
                break
            await asyncio.sleep(1)
        while await self.head(request.target) == before:
            if time.monotonic() > deadline:
                raise TimeoutError(f"Forgejo did not finish merging request {request.number}")
            await asyncio.sleep(1)

    async def close(self, request: MergeRequest) -> None:
        await self._send("PATCH", f"/pulls/{request.number}", {"state": "closed"})

    async def set_status(self, sha: str, state: State, description: str) -> None:
        await self._send(
            "POST",
            f"/statuses/{sha}",
            {"state": state, "context": STATUS_CONTEXT, "description": description[:255]},
        )

    async def status(self, sha: str) -> Status | None:
        found = await self._get(f"/commits/{sha}/status")
        for posted in (found or {}).get("statuses") or []:
            if posted["context"] == STATUS_CONTEXT:
                state = posted["status"]
                return Status(
                    state="failure" if state in ("failure", "error") else state,
                    description=posted["description"],
                )
        return None

    async def history(self, branch: str, limit: int, path: str | None = None) -> list[Commit]:
        return await self._commits(sha=branch, limit=limit, **({"path": path} if path else {}))

    async def mainline(self, branch: str, limit: int) -> list[Commit]:
        # Forgejo's API cannot follow only first parents, so walk them through the history.
        found: dict[str, Commit] = {}
        line: list[Commit] = []
        sha, page = await self.head(branch), 1
        while sha is not None and len(line) < limit:
            if sha in found:
                line.append(found[sha])
                sha = found[sha].parents[0] if found[sha].parents else None
                continue
            more = await self._commits(sha=branch, limit=50, page=page)
            if not more:
                break
            found |= {commit.sha: commit for commit in more}
            page += 1
        return line

    async def _commits(self, **params: Any) -> list[Commit]:
        found = await self._get("/commits", stat="false", files="false", **params) or []
        return [
            Commit(
                sha=item["sha"],
                message=item["commit"]["message"].strip(),
                author=item["commit"]["author"]["name"],
                date=item["commit"]["author"]["date"],
                parents=tuple(parent["sha"] for parent in item["parents"]),
            )
            for item in found
        ]

    async def aclose(self) -> None:
        await self._http.aclose()
