"""The ``state`` a UI shows for each backend row of /health.

A row already carries the raw signals (``key_present``, ``cli_present``, ``login``).
This turns them into one word and overlays what runtime actually knows: the active
backend's model and credential check, what real traffic through a backend proved,
and a backend that recently hit a usage limit. Nothing here calls a provider or
starts a CLI; the row came from ``describe_catalog``, the verdict from
``model_readiness``, and the evidence from ``nexus.readiness_evidence``.

"A key file exists" is not readiness. A backend whose credential the provider
refused, or whose model is gone, is ``unusable``; one nobody has checked yet is
``unverified``. Neither is a green.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Collection
from datetime import UTC, datetime
from typing import Any

from nexus import readiness_evidence
from nexus.pulse import PulseLog

READY = "ready"
NOT_CONFIGURED = "not_configured"
CLI_MISSING = "cli_missing"
NOT_LOGGED_IN = "not_logged_in"
OUT_OF_QUOTA = "out_of_quota"
UNVERIFIED = "unverified"
UNUSABLE = "unusable"

STATES = (
    READY,
    NOT_CONFIGURED,
    CLI_MISSING,
    NOT_LOGGED_IN,
    OUT_OF_QUOTA,
    UNVERIFIED,
    UNUSABLE,
)


def kind_of(row: dict[str, Any]) -> str:
    return "cli" if row.get("kind") == "cli" else "rest"


def base_state(row: dict[str, Any]) -> str:
    """State from the row's own signals, with no runtime overlay."""
    if kind_of(row) == "cli":
        if not row.get("cli_present") or row.get("login") == "unchecked":
            return CLI_MISSING
        return READY if row.get("login") == "ok" else NOT_LOGGED_IN
    return READY if row.get("key_present") else NOT_CONFIGURED


def _not_checked_hint(label: str) -> str:
    return (
        f"Not verified: nothing has checked {label} yet, so a key on file is all that is "
        "known. It is not counted as ready until a request through it succeeds."
    )


def _unusable_hint(label: str, detail: str) -> str:
    return (
        f"{label} cannot serve: {detail}. Replace that credential, pick a model the "
        "account offers, or take the backend out of the fallback chain."
    )


def _rest_state(
    name: str,
    label: str,
    state: str,
    *,
    active: bool,
    verdict: dict[str, Any] | None,
    evidence: Callable[[str], readiness_evidence.Evidence | None],
    expired: str | None = None,
) -> tuple[str, str | None]:
    """State and hint for a REST row, from cached or last-known evidence only.

    The active backend is checked on every /health (cached for ``_MODEL_TTL``), so its
    own verdict decides, exactly as before: a refused key is ``not_configured`` and a
    model the account cannot reach is ``unusable``. An inconclusive check leaves the
    row alone, because the top-level ``ready: false`` and ``model_ready: null`` already
    say it is unconfirmed and the dashboard shows that.

    A backend that is not being checked has only what it proved before: a request
    that succeeded, or one the provider refused. A credential the key file itself
    shows as expired needs no request at all. Nothing proven is ``unverified``,
    never a green.
    """
    if state != READY:
        return state, None
    if expired:
        return UNUSABLE, (
            f"{label} cannot serve: its saved credential expired ({expired}), and nothing "
            "has renewed it. Add a working credential, or take the backend out of the "
            "fallback chain."
        )
    if active:
        if verdict is not None:
            if verdict.get("upstream_status") in {401, 403}:
                return NOT_CONFIGURED, str(verdict.get("hint") or "") or None
            if verdict.get("ready") is False:
                return UNUSABLE, str(verdict.get("hint") or "") or _unusable_hint(
                    label, "its model is not available to this account"
                )
        found = evidence(name)
        if found is not None and not found.ok:
            # Real traffic through it is newer than a check that said otherwise, and
            # a served request overwrites this, so a recovered backend goes green again.
            return UNUSABLE, _unusable_hint(label, found.detail)
        return state, None
    found = evidence(name)
    if found is None:
        return UNVERIFIED, _not_checked_hint(label)
    if not found.ok:
        return UNUSABLE, _unusable_hint(label, found.detail)
    return state, None


def _expired_credential(name: str) -> str | None:
    """When a saved credential's own ``exp`` has passed, as a date, else None.

    This reads the key file the backend already has; it is not a probe. A token
    that expired cannot serve, and saying so needs no request to the provider.
    """
    if name != "nous":
        return None
    try:
        from nexus.backends.nous import load_nous_key
        from nexus.nous_token import token_expiry

        token = load_nous_key()
        if not token:
            return None
        exp = token_expiry(token)
    except Exception:
        return None
    if exp > time.time():
        return None
    return datetime.fromtimestamp(exp, UTC).strftime("%Y-%m-%d")


def annotate_catalog(
    catalog: dict[str, dict[str, Any]],
    *,
    active: str,
    verdict: dict[str, Any] | None,
    pulse: PulseLog | None,
    cooling: Collection[str] = (),
    evidence: Callable[[str], readiness_evidence.Evidence | None] | None = None,
) -> None:
    """Add ``state`` to every row in place, from the facts runtime actually has.

    ``ready`` and the existing ``hint`` stay what ``describe`` said unless the overlay
    changes the state; the overlay hint is the fix the UI shows verbatim.

    A CLI row already carries a cached probe of its own binary and login, so its
    ``base_state`` is evidence. A REST row's ``key_present`` is not: it says a file
    exists, not that the provider accepts it. That gap is what let a dead credential
    report ready.
    """
    lookup = evidence or readiness_evidence.lookup
    for name, row in catalog.items():
        label = str(row.get("name") or name)
        state = base_state(row)
        if kind_of(row) == "rest":
            state, hint = _rest_state(
                name,
                label,
                state,
                active=name == active,
                verdict=verdict if name == active else None,
                evidence=lookup,
                expired=_expired_credential(name),
            )
            if hint is not None:
                row["hint"] = hint
        if state == READY and (name in cooling or (pulse is not None and pulse.quota_hit(name))):
            state = OUT_OF_QUOTA
            row["hint"] = (
                f"Usage limit reached on {label}. Wait for the window to reset, or switch backend."
            )
        row["state"] = state
