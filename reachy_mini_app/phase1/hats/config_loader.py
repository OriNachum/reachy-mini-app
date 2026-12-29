"""NFC hat -> active config loader (T10).

An NFC hat selects the active configuration: conversation instructions,
voice profile, decision-model / VLA adapters, behavioral preferences and
permitted capabilities. Permissions only ever NARROW what the base
config allows — a hat can never widen them (design §6):

- ``BASE_CAPABILITIES`` is the frozen safety ceiling (module constant).
  A hat's capabilities must be a SUBSET of it; anything outside is
  rejected with a named ``hat_permissions_widen_rejected`` error —
  never silently applied, never granted.
- Adapters resolve BY NAME against an injectable registry whose default
  is EMPTY: jev-factory's first product model is not yet trained
  (design §6), so an unregistered adapter name resolves to ``None``
  with a named ``adapter_unregistered`` note recorded. A model is never
  fabricated.
- Hat swap = ``load()`` again with the new tag; no global mutable state.

Errors follow the ``spool_unconfigured`` style: a named message prefix
on a ``HatConfigError`` (a ``ValueError``).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping

from reachy_mini_app.phase1.config import Phase1Config

#: Frozen safety ceiling. The fixed permitted-capability set that hats
#: may only NARROW (design §6: "permitted capabilities within fixed
#: safety limits; a hat can narrow what a policy may do, never widen
#: it"). The bounded motion surface is the SDK's: head pose, antennas,
#: body yaw (design §5).
BASE_CAPABILITIES = frozenset(
    {
        "speech",
        "gaze_track",
        "head_gesture",
        "antenna_expression",
        "body_yaw",
    }
)

#: Required keys of a hat definition JSON file.
REQUIRED_KEYS = ("tag", "instructions", "voice", "adapters", "permissions", "preferences")

#: Adapter slots a hat may name (design §6: decision-model adapter, VLA adapter).
ADAPTER_SLOTS = ("decision", "vla")

#: Optional hat keys (allowed but not required). ``decider`` names the decider
#: domain the hat targets — the §10 R-LORA seam: the hat loader returns an
#: explicit decider domain, threaded into GatewayProposer.
OPTIONAL_KEYS = ("decider",)

#: Default decider domain when a hat does not name one (§10 R-LORA: default
#: ``general`` — the domain already served on the decider host).
DEFAULT_DECIDER_DOMAIN = "general"


class HatConfigError(ValueError):
    """Raised when a hat cannot be configured or loaded.

    The message carries a named prefix (``hat_dir_unconfigured``,
    ``hat_not_found``, ``hat_definition_invalid``,
    ``hat_permissions_widen_rejected``) — errors are named, never
    silent.
    """


class HatConfigLoader:
    """Resolve an NFC hat tag to an active config; permissions only narrow.

    ``adapter_registry`` maps adapter names to objects; it defaults to
    an EMPTY registry (the first product model is not trained).
    ``base_capabilities`` is injectable for tests but defaults to the
    frozen ``BASE_CAPABILITIES`` ceiling.
    """

    def __init__(
        self,
        cfg: Phase1Config,
        adapter_registry: Mapping[str, Any] | None = None,
        base_capabilities: frozenset[str] | None = None,
    ) -> None:
        # PRESENCE discipline: only hat_dir=None (unset) is "unconfigured".
        if cfg.hat_dir is None:
            raise HatConfigError("hat_dir_unconfigured: PHASE1_HAT_DIR is not set")
        self._hat_dir = Path(cfg.hat_dir)
        self._registry: dict[str, Any] = dict(adapter_registry or {})
        self._base = frozenset(
            BASE_CAPABILITIES if base_capabilities is None else base_capabilities
        )

    def load(self, hat_tag: str) -> dict[str, Any]:
        """Load the hat definition for ``hat_tag`` and resolve it.

        Returns the active config dict: ``tag``, ``instructions``,
        ``voice``, resolved ``adapters``, the explicit ``decider_domain``
        (the hat's decider, default ``general``), granted ``permissions``
        (the intersection with the base ceiling) and ``preferences``.
        ``notes`` carries named notes (e.g. ``adapter_unregistered``).
        """
        definition = self._load_definition(hat_tag)
        instructions = definition["instructions"]
        voice = definition["voice"]
        preferences = definition["preferences"]

        capabilities = self._check_permissions(hat_tag, definition["permissions"])
        adapters, notes = self._resolve_adapters(hat_tag, definition["adapters"])
        decider_domain = self._resolve_decider_domain(hat_tag, definition)

        return {
            "tag": hat_tag,
            "instructions": instructions,
            "voice": voice,
            "adapters": adapters,
            "decider_domain": decider_domain,
            "permissions": {"capabilities": capabilities},
            "preferences": preferences,
            "notes": notes,
        }

    def _load_definition(self, hat_tag: str) -> dict[str, Any]:
        path = self._hat_dir / f"{hat_tag}.json"
        if not path.is_file():
            raise HatConfigError(
                f"hat_not_found: no definition '{path}' in hat_dir '{self._hat_dir}'"
            )
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise HatConfigError(
                f"hat_definition_invalid: '{path.name}' is not valid JSON ({exc})"
            ) from exc
        if not isinstance(raw, dict):
            raise HatConfigError(f"hat_definition_invalid: '{path.name}' must be a JSON object")
        self._check_keys(path.name, raw)
        if raw["tag"] != hat_tag:
            raise HatConfigError(
                f"hat_definition_invalid: '{path.name}' tag is "
                f"'{raw['tag']}', expected '{hat_tag}'"
            )
        return raw

    @staticmethod
    def _check_keys(filename: str, raw: Mapping[str, Any]) -> None:
        for key in REQUIRED_KEYS:
            if key not in raw:
                raise HatConfigError(
                    f"hat_definition_invalid: '{filename}' missing required key '{key}'"
                )
        for key in raw:
            if key not in REQUIRED_KEYS and key not in OPTIONAL_KEYS:
                raise HatConfigError(f"hat_definition_invalid: '{filename}' unknown key '{key}'")

    def _check_permissions(self, hat_tag: str, permissions: Any) -> list[str]:
        """Narrowing-only validation: hat capabilities must be a SUBSET.

        Anything outside the ceiling raises a named
        ``hat_permissions_widen_rejected`` error — never silent, never
        applied. Granted permissions are the intersection (deterministic
        sorted order).
        """
        if not isinstance(permissions, dict):
            raise HatConfigError(
                f"hat_definition_invalid: hat '{hat_tag}' 'permissions' must be an object"
            )
        requested = permissions.get("capabilities")
        if not isinstance(requested, list):
            raise HatConfigError(
                f"hat_definition_invalid: hat '{hat_tag}' "
                "'permissions.capabilities' must be a list"
            )
        outside = [cap for cap in requested if cap not in self._base]
        if outside:
            raise HatConfigError(
                f"hat_permissions_widen_rejected: hat '{hat_tag}' requests "
                f"capability outside the base ceiling: {outside}; hats only narrow"
            )
        granted = {cap for cap in requested if cap in self._base}
        return sorted(granted)

    def _resolve_adapters(self, hat_tag: str, adapters: Any) -> tuple[dict[str, Any], list[str]]:
        if not isinstance(adapters, dict):
            raise HatConfigError(
                f"hat_definition_invalid: hat '{hat_tag}' 'adapters' must be an object"
            )
        resolved: dict[str, Any] = {}
        notes: list[str] = []
        for slot in ADAPTER_SLOTS:
            name = adapters.get(slot)
            if name is None:
                resolved[slot] = None
                continue
            if not isinstance(name, str):
                raise HatConfigError(
                    f"hat_definition_invalid: hat '{hat_tag}' "
                    f"'adapters.{slot}' must be a name string or null"
                )
            if name not in self._registry:
                resolved[slot] = None
                notes.append(f"adapter_unregistered: {slot} '{name}' -> None (no trained model)")
                continue
            resolved[slot] = self._registry[name]
        return resolved, notes

    @staticmethod
    def _resolve_decider_domain(hat_tag: str, definition: Mapping[str, Any]) -> str:
        """Return the hat's explicit decider domain (the §10 R-LORA seam).

        A hat may name a decider domain via the optional ``decider`` key; when
        absent the domain falls back to ``general`` (the default served domain).
        A present-but-invalid value is a named error, never silent — the domain
        is threaded into GatewayProposer, so a bad value must not pass through.
        """
        raw = definition.get("decider")
        if raw is None:
            return DEFAULT_DECIDER_DOMAIN
        if not isinstance(raw, str) or not raw.strip():
            raise HatConfigError(
                f"hat_definition_invalid: hat '{hat_tag}' 'decider' must be a "
                "non-empty string naming the decider domain"
            )
        return raw
