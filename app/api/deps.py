"""Shared request dependencies: the store, the caller, and the gates every route passes."""

from typing import Annotated

from fastapi import Depends, Request

from app.adapters.kubernetes import KubernetesAdapter
from app.api.errors import Conflict, Forbidden, Unauthenticated
from app.auth.actor import acting_as
from app.auth.identity import NOBODY, Identity
from app.auth.oidc import OidcProvider
from app.auth.signed import SESSION_COOKIE, read
from app.config import AuthMode, Settings
from app.pipeline.apply import Applier
from app.store import Store


def settings_of(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


SettingsDep = Annotated[Settings, Depends(settings_of)]


def store_of(request: Request) -> Store:
    store: Store = request.app.state.store
    return store


StoreDep = Annotated[Store, Depends(store_of)]


def applier_of(request: Request) -> Applier:
    applier: Applier = request.app.state.applier
    return applier


ApplierDep = Annotated[Applier, Depends(applier_of)]


def kubernetes_of(request: Request) -> KubernetesAdapter:
    kubernetes: KubernetesAdapter = request.app.state.kubernetes
    return kubernetes


KubernetesDep = Annotated[KubernetesAdapter, Depends(kubernetes_of)]


def oidc_of(request: Request) -> OidcProvider:
    provider: OidcProvider = request.app.state.oidc
    return provider


OidcDep = Annotated[OidcProvider, Depends(oidc_of)]


async def caller(request: Request) -> Identity:
    """Who is making this request: the anonymous Admin in `none` mode, otherwise whoever the
    signed session cookie names. Nothing falls back to `none`."""
    settings = settings_of(request)
    if settings.auth_mode is AuthMode.NONE:
        return NOBODY
    content = read(settings.auth_session_key or "", request.cookies.get(SESSION_COOKIE, ""))
    if content is None:
        where = (
            "POST /api/v1/auth/login"
            if settings.auth_mode is AuthMode.PASSWORD
            else ("GET /api/v1/auth/sso/login")
        )
        raise Unauthenticated(f"Sign in at {where}.")
    return Identity.model_validate(content)


CallerDep = Annotated[Identity, Depends(caller)]


async def authenticated(identity: CallerDep) -> Identity:
    """An identity, or 401. The caller is also who the change's commit is named after."""
    acting_as(identity)
    return identity


Authenticated = Depends(authenticated)


async def admin_only(identity: CallerDep) -> Identity:
    acting_as(identity)
    if not identity.is_admin:
        raise Forbidden(f"This is an Admin operation and {identity.subject!r} is an Operator.")
    return identity


AdminOnly = Depends(admin_only)


async def not_applying(identity: CallerDep, applier: ApplierDep) -> None:
    """Edits wait while an Apply runs, so what merges is what was validated."""
    acting_as(identity)
    if applier.running:
        raise Conflict("The Candidate is frozen while an Apply runs. Try again when it finishes.")


OperatorMutationAllowed = Depends(not_applying)


async def admin_mutation_allowed(identity: CallerDep, applier: ApplierDep) -> None:
    await admin_only(identity)
    await not_applying(identity, applier)


AdminMutationAllowed = Depends(admin_mutation_allowed)
