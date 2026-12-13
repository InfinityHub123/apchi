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
from app.api.client_certificates import router as certificates_router
from app.api.deps import AdminOnly, Authenticated
from app.api.docs import install_docs
from app.api.documents import router as documents_router
from app.api.health import router as health_router
from app.api.permissions import router as permissions_router
from app.api.web import mount_web
from app.auth.oidc import OidcProvider
from app.config import Settings, get_settings
from app.git import GitProvider
from app.git.forgejo import Forgejo
from app.git.gitlab import GitLab
from app.logging import configure_logging
from app.pipeline.apply import Applier
from app.pipeline.validation import SELECTOR
from app.pipeline.watch import Watcher
from app.repo import Repo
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
    if not hasattr(app.state, "repo"):
        app.state.repo = Repo(
            git_provider(settings),
            vault(settings),
            main=settings.git_main_branch,
            prefix=settings.git_candidate_prefix,
            folder=settings.git_folder,
        )
    if not hasattr(app.state, "kubernetes"):
        app.state.kubernetes = RealKubernetes(settings.kubernetes_namespace)
    if not hasattr(app.state, "oidc"):
        app.state.oidc = OidcProvider(settings)
    app.state.watcher = Watcher(app.state.repo, app.state.kubernetes, settings)
    app.state.applier = Applier(app.state.repo, app.state.kubernetes, app.state.watcher, settings)
    if settings.watch_seconds > 0:
        app.state.watcher.start()
    try:
        # A probe left behind by an Apchi that died mid-validation.
        if orphans := await app.state.kubernetes.delete(SELECTOR):
            logger.warning("deleted orphaned validation objects", extra={"objects": orphans})
    except Exception:
        # Apchi still serves; the probes stop themselves at their deadline.
        logger.exception("could not sweep orphaned validation objects")
    logger.info("apchi starting")
    yield
    await app.state.applier.shutdown()
    await app.state.watcher.shutdown()
    await app.state.oidc.close()
    await app.state.repo.git.aclose()
    await app.state.repo.vault.aclose()


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings)

    app = FastAPI(
        title="Apchi",
        version=VERSION,
        summary="Control plane for configuring Trino, kept in Git",
        lifespan=lifespan,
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

    app.include_router(health_router, prefix="/api/v1")
    app.include_router(auth_router, prefix="/api/v1", responses=unauthenticated)
    for router in (
        catalogs_router,
        certificates_router,
        documents_router,
        permissions_router,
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
    # Last: its catch-all GET must not shadow a real route.
    mount_web(app)
    return app


app = create_app()
