"""Last-known readiness evidence per backend. Nothing here calls a provider.

``/health`` must not report a backend as ready when its credential or model is
known to be unusable, and it must not start a provider probe or a vendor CLI on
every poll (that cost was removed on purpose). So readiness for a backend that
is not being checked right now comes from evidence already observed:

* the active backend's own model and credential check (``status.model_readiness``),
* the outcome of real traffic through that backend (``pulse.PulseLog.record``).

No evidence is not a green. A backend with nothing recorded is ``unverified``,
which is what a fallback nobody has exercised actually is.

State is in memory and per process, like the failover cooldowns and the pulse
ring. A restart forgets it, and the next check or request records it again.
Nothing here stores a prompt, a response, or a credential.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass

# Why the last observation says what it says. Plain codes, never upstream text.
OK = "ok"
CREDENTIAL_REJECTED = "credential_rejected"
MODEL_UNAVAILABLE = "model_unavailable"
UPSTREAM_FAILED = "upstream_failed"

_DETAIL = {
    OK: "ok",
    CREDENTIAL_REJECTED: "the provider refused its credential",
    MODEL_UNAVAILABLE: "its model is retired or not offered to this account",
    UPSTREAM_FAILED: "the last request through it failed upstream",
}


@dataclass(frozen=True, slots=True)
class Evidence:
    """One observation about whether a backend can serve. Never carries a secret."""

    ok: bool
    reason: str
    detail: str
    source: str
    at: float


_lock = threading.Lock()
_by_backend: dict[str, Evidence] = {}


def record(
    backend: object,
    *,
    ok: bool,
    reason: str,
    detail: str = "",
    source: str = "check",
) -> None:
    """Remember the newest observation for ``backend``. Later calls win."""
    name = backend.strip() if isinstance(backend, str) else ""
    if not name:
        return
    text = detail.strip() or _DETAIL.get(reason, "not usable")
    with _lock:
        _by_backend[name] = Evidence(
            ok=bool(ok),
            reason=reason,
            detail=text,
            source=source,
            at=time.monotonic(),
        )


def lookup(backend: object) -> Evidence | None:
    """The newest observation for ``backend``, or None when nothing was seen."""
    name = backend.strip() if isinstance(backend, str) else ""
    if not name:
        return None
    with _lock:
        return _by_backend.get(name)


def clear() -> None:
    """Forget every observation. Tests use this; a restart does the same."""
    with _lock:
        _by_backend.clear()


def record_traffic(backend: object, status: object, error_code: object = None) -> None:
    """Record what one real request through ``backend`` proved.

    A 2xx is proof it can serve. A refused credential is proof it cannot. Nothing
    else is recorded: a 404 or a 5xx can be about the one request (a model id the
    caller typed, a transient upstream fault), and a usage limit is the quota
    overlay's business, not a verdict on the credential.
    """
    if not isinstance(status, int) or isinstance(status, bool):
        return
    if 200 <= status < 300:
        record(backend, ok=True, reason=OK, source="traffic")
        return
    if status in {401, 403}:
        record(
            backend,
            ok=False,
            reason=CREDENTIAL_REJECTED,
            detail=f"the provider refused its credential (HTTP {status})",
            source="traffic",
        )
