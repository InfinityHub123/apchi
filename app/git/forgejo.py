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

    async def _get(self, path: str, **params: Any) -> Any | None:
        response = await self._http.get(f"{self._repo}{path}", params=params)
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.json()

    async def _send(self, method: str, path: str, body: dict[str, Any]) -> Any:
        response = await self._http.request(method, f"{self._repo}{path}", json=body)
        response.raise_for_status()
        return response.json() if response.content else None

    async def files(self, ref: str) -> dict[str, tuple[str, str]]:
        tree = await self._get(f"/git/trees/{ref}", recursive="true", per_page=10000)
        files: dict[str, tuple[str, str]] = {}
        for entry in (tree or {}).get("tree", []):
            if entry["type"] == "blob":
                response = await self._http.get(f"{self._repo}/git/blobs/{entry['sha']}")
                response.raise_for_status()
                content = base64.b64decode(response.json()["content"]).decode()
                files[entry["path"]] = (content, entry["sha"])
        return files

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
            head=found["head"]["sha"],
            url=found["html_url"],
        )

    async def open_merge_request(self, branch: str, target: str, title: str) -> MergeRequest:
        found = await self._send("POST", "/pulls", {"head": branch, "base": target, "title": title})
        return self._request(found)

    async def merge_request(self, branch: str) -> MergeRequest | None:
        for found in await self._get("/pulls", state="open", limit=50) or []:
            # Just after a merge, a merged request can still be listed as open.
            if found["head"]["ref"] == branch and not found.get("merged"):
                return self._request(found)
        return None

    async def merge(self, request: MergeRequest, message: str) -> None:
        # Forgejo checks a new request's mergeability in the background, and refuses to merge
        # it (404 or 405) until it has; and it updates the target branch in the background too.
        deadline = time.monotonic() + SETTLE_SECONDS
        body = {"Do": "merge", "MergeTitleField": message, "head_commit_id": request.head}
        while True:
            response = await self._http.post(
                f"{self._repo}/pulls/{request.number}/merge", json=body
            )
            if response.status_code not in (404, 405) or time.monotonic() > deadline:
                response.raise_for_status()
                break
            await asyncio.sleep(1)
        while not (await self._get(f"/pulls/{request.number}") or {}).get("merged"):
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

    async def history(self, branch: str, limit: int) -> list[Commit]:
        found = await self._get("/commits", sha=branch, limit=limit, stat="false") or []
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
