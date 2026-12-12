"""Signing in, signing out, and asking who you are."""

import hmac
import logging

from fastapi import APIRouter, Request, Response, status
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, ConfigDict, Field

from app.api.deps import CallerDep, OidcDep, SettingsDep
from app.api.errors import Unauthenticated
from app.auth.identity import Identity
from app.auth.oidc import OidcError
from app.auth.signed import LOGIN_COOKIE, SESSION_COOKIE, PendingLogin, pending, read, sign
from app.config import AuthMode, Settings

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth", tags=["auth"])

SSO_REFUSED = "That SSO login could not be completed."
SSO_UNAVAILABLE = "Apchi cannot reach its identity provider, so nobody can sign in right now."


def _set_cookie(response: Response, name: str, value: str, seconds: int) -> None:
    """Always `secure`: browsers treat `http://localhost` as secure, so a port-forward still
    signs in, and anything else has to be served over TLS."""
    response.set_cookie(name, value, max_age=seconds, httponly=True, samesite="lax", secure=True)


def _start_session(response: Response, identity: Identity, settings: Settings) -> None:
    seconds = int(settings.auth_session_hours * 3600)
    value = sign(settings.auth_session_key or "", identity.model_dump(), seconds)
    _set_cookie(response, SESSION_COOKIE, value, seconds)
    logger.info("signed in", extra={"username": identity.subject, "via": identity.via})


class Credentials(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"examples": [{"username": "admin", "password": "the-password"}]},
    )

    username: str = Field(min_length=1, max_length=256)
    password: str = Field(min_length=1, max_length=1024)


@router.post("/login", response_model=Identity, summary="Sign in with the password")
async def login(credentials: Credentials, response: Response, settings: SettingsDep) -> Identity:
    """One refusal for every reason, so a wrong username and a wrong password look alike."""
    if settings.auth_mode is not AuthMode.PASSWORD:
        raise Unauthenticated(
            f"Apchi is running in {settings.auth_mode.value!r} mode, which has no password."
        )
    right = hmac.compare_digest(
        credentials.username.encode(), settings.auth_username.encode()
    ) & hmac.compare_digest(credentials.password.encode(), (settings.auth_password or "").encode())
    if not right:
        raise Unauthenticated("That username and password do not match.")
    identity = Identity(subject=settings.auth_username, role="admin", via="password")
    _start_session(response, identity, settings)
    return identity


def _sso_only(settings: Settings) -> None:
    if settings.auth_mode is not AuthMode.SSO:
        raise Unauthenticated(
            f"Apchi is running in {settings.auth_mode.value!r} mode, which has no identity "
            "provider."
        )


@router.get(
    "/sso/login",
    status_code=status.HTTP_307_TEMPORARY_REDIRECT,
    response_class=RedirectResponse,
    summary="Start an SSO login",
    responses={307: {"description": "Redirect to the identity provider."}},
)
async def sso_login(provider: OidcDep, settings: SettingsDep) -> RedirectResponse:
    """Sends the browser to the provider, carrying the attempt's state, nonce and PKCE
    verifier in a signed cookie for the callback."""
    _sso_only(settings)
    attempt = pending()
    try:
        url = await provider.authorization_url(attempt)
    except OidcError as failure:
        logger.warning("cannot start an sso login", extra={"reason": str(failure)})
        raise Unauthenticated(SSO_UNAVAILABLE) from failure
    redirect = RedirectResponse(url, status_code=status.HTTP_307_TEMPORARY_REDIRECT)
    seconds = int(settings.oidc_login_seconds)
    value = sign(settings.auth_session_key or "", attempt.model_dump(), seconds)
    _set_cookie(redirect, LOGIN_COOKIE, value, seconds)
    return redirect


@router.get("/sso/callback", response_model=Identity, summary="Finish an SSO login")
async def sso_callback(
    request: Request,
    response: Response,
    provider: OidcDep,
    settings: SettingsDep,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
) -> Identity:
    """Verifies the provider's answer and starts a session. Every refusal is the same 401;
    the reason goes to the log."""
    _sso_only(settings)
    content = read(settings.auth_session_key or "", request.cookies.get(LOGIN_COOKIE, ""))
    response.delete_cookie(LOGIN_COOKIE, httponly=True, samesite="lax", secure=True)
    if error:
        logger.warning("the identity provider refused the login", extra={"oidc_error": error})
        raise Unauthenticated(SSO_REFUSED)
    if content is None:
        logger.warning("sso callback without a live login attempt")
        raise Unauthenticated(SSO_REFUSED)
    attempt = PendingLogin.model_validate(content)
    if not code or not state or not hmac.compare_digest(state.encode(), attempt.state.encode()):
        logger.warning("sso callback with a mismatched state")
        raise Unauthenticated(SSO_REFUSED)
    try:
        id_token = await provider.exchange(code, attempt.code_verifier)
        claims = await provider.claims(id_token, attempt.nonce)
        identity = Identity(
            subject=provider.username_in(claims), role=provider.role_in(claims), via="sso"
        )
    except OidcError as failure:
        logger.warning("sso login failed", extra={"reason": str(failure)})
        raise Unauthenticated(SSO_REFUSED) from failure
    _start_session(response, identity, settings)
    return identity


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT, summary="Sign out")
async def logout(response: Response, identity: CallerDep) -> None:
    """Clears the session cookie. Signed sessions are not stored, so a copy somebody kept
    works until it expires."""
    del identity  # resolving it is what proves there is a session to end.
    response.delete_cookie(SESSION_COOKIE, httponly=True, samesite="lax", secure=True)


@router.get("/me", response_model=Identity, summary="Who Apchi thinks you are")
async def me(identity: CallerDep) -> Identity:
    """Answers in every mode, `none` included, where it reports the anonymous Admin."""
    return identity


class SignIn(BaseModel):
    """How a caller with no credential is meant to get one."""

    model_config = ConfigDict(extra="forbid")

    mode: AuthMode = Field(
        description="The configured sign-in mode. `none`: every caller is already an Admin."
    )


@router.get("/sign-in", response_model=SignIn, summary="How to sign in here")
async def sign_in(settings: SettingsDep) -> SignIn:
    """The one question a caller with no credential may ask. `/auth/me` answers 401 in both
    `password` and `sso` mode, and a UI must not branch on the prose of a refusal. The mode
    is knowable by trying both sign-in routes anyway; nothing more is disclosed."""
    return SignIn(mode=settings.auth_mode)
