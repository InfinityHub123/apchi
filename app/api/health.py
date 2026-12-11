"""Health: whether Apchi itself can serve requests.

It is the chart's readiness and liveness probe, so it depends on nothing outside Apchi: a Git
provider or Vault that is down makes edits fail with their own errors, and must not get the pod
killed.
"""

from fastapi import APIRouter
from pydantic import BaseModel

router = APIRouter(tags=["health"])


class Health(BaseModel):
    status: str


@router.get("/health", response_model=Health, summary="Apchi's own liveness")
async def health() -> Health:
    return Health(status="ok")
