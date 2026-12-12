"""Who is acting, carried from the request's sign-in to the commit that records the change."""

from contextvars import ContextVar

from app.auth.identity import Identity

#: What a change made by Apchi itself is attributed to, such as a revert.
SYSTEM = Identity(subject="apchi", role="admin", via="none")

_actor: ContextVar[Identity | None] = ContextVar("actor", default=None)


def acting_as(identity: Identity) -> None:
    _actor.set(identity)


def actor() -> Identity:
    return _actor.get() or SYSTEM
