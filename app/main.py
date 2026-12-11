"""Application entry point."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI

from app.adapters.kubernetes import RealKubernetes
from app.api import errors
from app.api.admin import router as admin_router
from app.api.auth import router as auth_router
from app.api.candidate import router as candidate_router
from app.api.catalogs import router as catalogs_router
from app.api.certificate_mapping import router as certificate_mapping_router
from app.api.client_certificates import router as certificates_router
from app.api.deps import AdminOnly, Authenticated
from app.api.docs import install_docs
from app.api.health import router as health_router
from app.api.permissions import router as permissions_router
from app.api.resource_groups import router as resource_groups_router
from app.auth.oidc import OidcProvider
from app.changes import Files
from app.config import Settings, get_settings
from app.delivery import VALUES_PATH, dump, render
from app.git import GitProvider
from app.git.forgejo import Forgejo
from app.git.gitlab import GitLab
from app.logging import configure_logging
from app.pipeline.apply import Applier
from app.pipeline.validation import VALIDATION_SELECTOR
from app.pipeline.watch import Watcher
from app.store import Store
from app.trust import verification
from app.vault import Vault
from app.version import VERSION

logger = logging.getLogger(__name__)


def git_provider(settings: Settings) -> GitProvider:
    if not (settings.git_url and settings.git_repository and settings.git_token):
        raise ValueError("git_url, git_repository and git_token are required")
    provider = Forgejo if settings.git_provider == "forgejo" else GitLab
    return provider(
        settings.git_url,
        settings.git_repository,
        settings.git_token,
        verify=verification(settings.ca_file),
    )


def vault(settings: Settings) -> Vault:
    if not settings.vault_url:
        raise ValueError("vault_url is required")
    return Vault(
        settings.vault_url,
        settings.vault_mount,
        settings.vault_prefix,
        token=settings.vault_token,
        role=settings.vault_role,
        verify=verification(settings.ca_file),
    )


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings: Settings = app.state.settings
    if not hasattr(app.state, "store"):
        secrets = vault(settings)

        def deliver(stored: Files) -> tuple[str, str]:
            return VALUES_PATH, dump(render(stored, settings, secrets.placeholder))

        app.state.store = Store(
            git_provider(settings),
            secrets,
            main=settings.git_main_branch,
            branch=settings.git_candidate_branch,
            deliver=deliver,
        )
    if not hasattr(app.state, "kubernetes"):
        app.state.kubernetes = RealKubernetes(namespace=settings.kubernetes_namespace)
    if not hasattr(app.state, "oidc"):
        app.state.oidc = OidcProvider(settings)
    app.state.applier = Applier(app.state.store, app.state.kubernetes, settings)
    app.state.watcher = Watcher(app.state.store, app.state.kubernetes, settings)
    if settings.watch_seconds > 0:
        app.state.watcher.start()
    logger.info("apchi starting")

    # A crash mid-validation leaves a probe behind, and Trino pods are not cheap.
    try:
        orphans = await app.state.kubernetes.delete_pods(VALIDATION_SELECTOR)
        stale = await app.state.kubernetes.delete_secrets(VALIDATION_SELECTOR)
    except Exception:
        logger.exception("could not sweep orphaned validation objects")
    else:
        if orphans or stale:
            logger.warning(
                "deleted orphaned validation objects", extra={"pods": orphans, "secrets": stale}
            )

    yield
    await app.state.applier.shutdown()
    await app.state.watcher.shutdown()
    await app.state.oidc.close()
    await app.state.store.git.aclose()
    await app.state.store.vault.aclose()


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings)

    app = FastAPI(
        title="Apchi",
        version=VERSION,
        summary="Control plane for configuring Trino, kept in Git",
        lifespan=lifespan,
        # Served by install_docs from the image: FastAPI's own pages load their assets from a
        # public CDN and are blank on a network without one.
        docs_url=None,
        redoc_url=None,
    )
    install_docs(app)
    app.state.settings = settings
    errors.install(app)
    unauthenticated: dict[int | str, dict[str, Any]] = {
        401: {"model": errors.ApiError, "description": "No usable credential."}
    }
    forbidden: dict[int | str, dict[str, Any]] = {
        403: {"model": errors.ApiError, "description": "Authenticated, but not an Admin."}
    }

    # /health has no gate: it is the chart's readiness and liveness probe.
    app.include_router(health_router, prefix="/api/v1")
    # Signing in cannot require being signed in.
    app.include_router(auth_router, prefix="/api/v1", responses=unauthenticated)
    for router in (
        catalogs_router,
        certificate_mapping_router,
        certificates_router,
        permissions_router,
        resource_groups_router,
        candidate_router,
    ):
        app.include_router(
            router, prefix="/api/v1", dependencies=[Authenticated], responses=unauthenticated
        )
    app.include_router(
        admin_router,
        prefix="/api/v1",
        dependencies=[AdminOnly],
        responses=unauthenticated | forbidden,
    )
    return app


app = create_app()
