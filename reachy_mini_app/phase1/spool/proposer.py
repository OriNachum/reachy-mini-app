"""Gateway decider proposer — the spool's only writer (D4).

Design contract (D4): the decider host is orin; the proposer targets the
GATEWAY POST /v1/systemone with header X-Lobes-Model: decider:general
(the gateway forwards a decider-host domain once to the verified mesh
member announcing it). The answer is a structured decision, not prose;
on success the proposer writes the proposal into the spool (proposer-
only writer, D5). Error handling: 404 model_not_found / role_infeasible
and 503 backend_unavailable with Retry-After -> backoff + named drop,
never a silent retry storm.

Wire shape (lobes-cli/docs/decider.md): the body carries no routable
``model``; the gateway forwards it byte-identical. ``questions`` is a dict
keyed by question name; each question has ``type`` ("choice"|"noul"),
``instructions`` (str) and, for choice, a ``criteria`` dict of option name
-> option description (decider.md worked example: "gear" choice, "urgent"
noul). The response shape is ``answers.<name>``: {``type``: "choice",
``choice``, ``confidence``, ``probabilities``} or {``type``: "noul",
``noul``}. Errors: ``404 model_not_found`` (never a fall-back to general),
``404 role_infeasible``, ``503 backend_unavailable`` with ``Retry-After``.

The transport is injectable (a callable); unit tests inject mocks and
never touch the network. The default transport lazily imports ``requests``.
The Bearer key is passed to the transport in-process only and is never
logged, printed, or written into any drop record.
"""

from __future__ import annotations

import json
import logging
import os
import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit, urlunsplit

from reachy_mini_app.phase1.config import Phase1Config

LOG = logging.getLogger(__name__)

# Source marker stamped into every proposal; the consumer validates it.
PROPOSAL_SOURCE = "gateway-proposer"

SYSTEMONE_PATH = "/v1/systemone"

#: Default decider domain (§10 R-LORA: the hat→proposer seam defaults to
#: ``general`` — the domain already served on the decider host).
DEFAULT_DECIDER_DOMAIN = "general"

#: Default model header (X-Lobes-Model): the general decider domain. A hat's
#: explicit decider_domain overrides this; the wire body stays byte-identical.
MODEL_HEADER = f"decider:{DEFAULT_DECIDER_DOMAIN}"

# Bounded retry discipline: never a silent retry storm.
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_BACKOFF_BASE_SECONDS = 0.5
DEFAULT_MAX_BACKOFF_SECONDS = 30.0
DEFAULT_TIMEOUT_SECONDS = 30.0


class ProposerError(RuntimeError):
    """Raised when the proposer cannot even be configured (no gateway URL,
    no spool dir)."""


@dataclass
class NamedDrop:
    """A named, logged drop record — drops are never silent."""

    name: str
    detail: str = ""
    attempts: int = 0


class ProposerDropError(RuntimeError):
    """Carries the NamedDrop record; request_decision never fails silently."""

    def __init__(self, drop: NamedDrop) -> None:
        super().__init__(f"{drop.name}: {drop.detail}".strip(": "))
        self.drop = drop


def derive_gateway_url(realtime_url: str | None) -> str | None:
    """Derive the gateway HTTP origin from the realtime URL (same gateway
    serves /v1/realtime and /v1/systemone). ws->http, wss->https; the path
    is dropped so the caller appends /v1/systemone. Returns None when no
    realtime URL is configured."""
    if not realtime_url:
        return None
    parts = urlsplit(realtime_url)
    scheme = {"ws": "http", "wss": "https"}.get(parts.scheme, parts.scheme)
    return urlunsplit((scheme, parts.netloc, "", "", ""))


class GatewayProposer:
    """Ask the gateway for a decision (D4) and write proposals into the spool.

    ``transport`` is an injectable callable
    ``transport(method, url, headers, body, timeout) -> response`` where the
    response exposes ``status_code``, ``headers`` and ``json()``. Tests
    inject a mock; the default transport POSTs via ``requests``.
    ``sleep`` is injectable so bounded-backoff tests stay instant.
    """

    def __init__(
        self,
        cfg: Phase1Config,
        decider_domain: str = DEFAULT_DECIDER_DOMAIN,
        gateway_url: str | None = None,
        api_key: str | None = None,
        transport: Callable[..., Any] | None = None,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        backoff_base_seconds: float = DEFAULT_BACKOFF_BASE_SECONDS,
        max_backoff_seconds: float = DEFAULT_MAX_BACKOFF_SECONDS,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.cfg = cfg
        self._decider_domain = decider_domain
        self._explicit_url = gateway_url
        self._api_key = api_key if api_key is not None else cfg.realtime_api_key
        self._transport = transport
        self.max_attempts = max(1, int(max_attempts))
        self.backoff_base_seconds = float(backoff_base_seconds)
        self.max_backoff_seconds = float(max_backoff_seconds)
        self.timeout_seconds = float(timeout_seconds)
        self._sleep = sleep
        self.named_drops: list[NamedDrop] = []

    # -- gateway URL resolution ------------------------------------------

    def _resolve_url(self) -> str:
        url = self._explicit_url or derive_gateway_url(self.cfg.realtime_url)
        if not url:
            raise ProposerError(
                "gateway_unconfigured: no gateway_url and no "
                "REACHY_REALTIME_URL to derive one from"
            )
        return url.rstrip("/") + SYSTEMONE_PATH

    def _get_transport(self) -> Callable[..., Any]:
        if self._transport is None:
            self._transport = _requests_transport
        return self._transport

    # -- decision path ----------------------------------------------------

    def request_decision(self, state: str, questions: list[dict[str, Any]]) -> dict[str, Any]:
        """POST /v1/systemone (X-Lobes-Model: decider:<domain>, default
        decider:general) and return the structured decision body. Bounded
        attempts only; every failure ends in a NAMED drop (recorded + raised
        as ProposerDropError), never a silent retry storm and never a
        fall-back to general."""
        url = self._resolve_url()
        headers = {
            "Content-Type": "application/json",
            "X-Lobes-Model": f"decider:{self._decider_domain}",
        }
        if self._api_key is not None:
            headers["Authorization"] = f"Bearer {self._api_key}"
        # Body carries no routable model (decider.md); forwarded byte-identical.
        body = json.dumps({"state": state, "questions": questions}).encode("utf-8")

        transport = self._get_transport()
        last_drop: NamedDrop | None = None
        for attempt in range(1, self.max_attempts + 1):
            try:
                response = transport("POST", url, headers, body, self.timeout_seconds)
            except Exception as exc:  # transport-level failure: transient
                last_drop = NamedDrop(
                    "backend_unavailable", f"transport error: {type(exc).__name__}: {exc}", attempt
                )
                self._backoff(attempt)
                continue
            status = int(getattr(response, "status_code", 0))
            if 200 <= status < 300:
                decision = response.json()
                if not isinstance(decision, dict):
                    last_drop = NamedDrop(
                        "malformed_decision",
                        f"expected a JSON object, got {type(decision).__name__}",
                        attempt,
                    )
                    continue
                return decision
            if status == 503:
                # backend_unavailable with Retry-After -> bounded backoff, retry.
                retry_after = _retry_after_seconds(response.headers)
                last_drop = NamedDrop(
                    "backend_unavailable", f"HTTP 503 (Retry-After={retry_after})", attempt
                )
                self._backoff(attempt, retry_after=retry_after)
                continue
            if status == 404:
                code = _error_code(response)
                if code not in ("model_not_found", "role_infeasible"):
                    code = f"http_404_{code or 'unknown'}"
                # Permanent: never retried, never a fall-back to general.
                drop = NamedDrop(code, f"HTTP 404 {code}", attempt)
                self._record_drop(drop)
                raise ProposerDropError(drop)
            last_drop = NamedDrop(f"http_{status}", f"HTTP {status}", attempt)
            self._backoff(attempt)

        drop = last_drop or NamedDrop("backend_unavailable", "no attempt made", 0)
        drop.attempts = self.max_attempts
        self._record_drop(drop)
        raise ProposerDropError(drop)

    def _backoff(self, attempt: int, retry_after: float | None = None) -> None:
        delay = self.backoff_base_seconds * (2 ** (attempt - 1))
        if retry_after is not None:
            delay = max(delay, retry_after)
        self._sleep(min(delay, self.max_backoff_seconds))

    def _record_drop(self, drop: NamedDrop) -> None:
        self.named_drops.append(drop)
        LOG.warning(
            "proposer named drop: %s (attempts=%d) %s", drop.name, drop.attempts, drop.detail
        )

    # -- spool write path (proposer-only writer, D5) ----------------------

    def write_proposal(self, decision: dict[str, Any]) -> str:
        """Write a proposal file into cfg.spool_dir atomically (write temp +
        os.replace — the rename-on-write convention the consumer reads).
        Stamps proposal id + timestamp + source marker. Returns the path."""
        if not self.cfg.spool_dir:
            raise ProposerError("spool_unconfigured: PHASE1_SPOOL_DIR is not set")
        spool = self.cfg.spool_dir
        os.makedirs(spool, exist_ok=True)
        proposal = {
            "id": uuid.uuid4().hex,
            "timestamp": time.time(),
            "source": PROPOSAL_SOURCE,
            "decision": decision,
        }
        final = os.path.join(spool, f"proposal-{proposal['id']}.json")
        tmp = final + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(proposal, fh)
        os.replace(tmp, final)  # atomic rename-on-write
        return final


def proposer_for_hat(
    cfg: Phase1Config,
    hat_config: Mapping[str, Any],
    **proposer_kwargs: Any,
) -> GatewayProposer:
    """The hat→proposer seam (§10 R-LORA): build a GatewayProposer targeting
    the active hat's explicit decider domain.

    ``hat_config`` is a ``HatConfigLoader.load()`` result; its
    ``decider_domain`` is threaded into the proposer's ``X-Lobes-Model``
    header. The ``/v1/systemone`` wire body is unchanged. Any extra
    ``proposer_kwargs`` (transport, api_key, gateway_url, ...) are forwarded —
    unit tests inject a mock transport; nothing here touches the network.
    """
    return GatewayProposer(cfg, decider_domain=hat_config["decider_domain"], **proposer_kwargs)


def _retry_after_seconds(headers: Mapping[str, str] | Any) -> float | None:
    try:
        raw = headers.get("Retry-After") if headers is not None else None
        return float(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


def _error_code(response: Any) -> str | None:
    """Best-effort extraction of the documented error code from a 404 body."""
    try:
        body = response.json()
    except Exception:
        return None
    if isinstance(body, dict):
        for key in ("code", "error", "type"):
            value = body.get(key)
            if isinstance(value, str):
                return value
            if isinstance(value, dict) and isinstance(value.get("code"), str):
                return value["code"]
    return None


class _RequestsResponse:
    """Adapter so the injectable transport contract (status_code/headers/json)
    matches requests.Response without leaking requests into unit tests."""

    def __init__(self, response: Any) -> None:
        self._response = response

    @property
    def status_code(self) -> int:
        return int(self._response.status_code)

    @property
    def headers(self) -> Mapping[str, str]:
        return self._response.headers

    def json(self) -> Any:
        return self._response.json()


def _requests_transport(
    method: str, url: str, headers: Mapping[str, str], body: bytes | None, timeout: float
) -> _RequestsResponse:
    import requests  # lazy: importing this module must not require requests

    response = requests.request(method, url, headers=dict(headers), data=body, timeout=timeout)
    return _RequestsResponse(response)
