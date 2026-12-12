"""Apchi's own liveness, through the HTTP API."""

from httpx import AsyncClient


async def test_health_answers_without_reaching_anything(client: AsyncClient) -> None:
    response = await client.get("/api/v1/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
