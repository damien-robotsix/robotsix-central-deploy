"""Config merge and hashing utilities.

Extracted from ``lifecycle/deps.py`` and ``lifecycle/routers/services.py``
so the config-merge logic is independently testable.
"""

from __future__ import annotations

import hashlib
import logging
from typing import TYPE_CHECKING, Any

import yaml

if TYPE_CHECKING:
    from ..registry.models import ComponentConfig
    from .backends import ExecutionBackend

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Canonical hash (config drift detection)
# ---------------------------------------------------------------------------


def _canonical_hash(d: dict[str, Any]) -> str:
    """SHA-256 of a canonically serialised YAML dict.

    Serialises via ``yaml.dump`` with ``sort_keys=True`` before hashing so
    key-insertion-order differences and Python-vs-docker-exec YAML
    formatting differences do not cause false drift positives.
    Returns the full 64-char hex digest.
    """
    serialised = yaml.dump(
        d, default_flow_style=False, allow_unicode=True, sort_keys=True
    )
    return hashlib.sha256(serialised.encode()).hexdigest()


# ---------------------------------------------------------------------------
# Config helpers (from deps.py)
# ---------------------------------------------------------------------------


def _is_json_schema(schema: dict[str, Any]) -> bool:
    """Return True when *schema* is a JSON Schema dict (has ``"properties"`` key).

    Legacy flat-dict templates are plain dicts without ``"properties"``.
    """
    return "properties" in schema


def _is_secret_prop(prop_schema: dict[str, Any]) -> bool:
    """Return True when *prop_schema* marks a secret field.

    Secrets are detected via ``"format": "password"`` and
    ``"writeOnly": true`` (pydantic ``SecretStr`` convention).
    """
    return (
        prop_schema.get("format") == "password" and prop_schema.get("writeOnly") is True
    )


# ---------------------------------------------------------------------------
# Shared JSON Schema walker
# ---------------------------------------------------------------------------


class _SchemaWalker:
    """Shared recursive JSON Schema walker.

    Walks a schema's ``properties``, resolving ``$ref`` against the ROOT
    schema (``*$defs`` only exists there — resolving against the current
    sub-schema silently fails for objects nested two or more ``$ref``
    levels deep).  Handles the object-recursion and array-of-objects
    recursion skeleton and dispatches every other leaf type
    (secret / scalar / non-object array) to *visitor*.

    The visitor methods each receive ``(key, resolved, value_dicts,
    walk)`` where *resolved* is the ``$ref``-resolved property schema,
    ``value_dicts`` is the tuple of value dicts for the current schema
    level and ``walk`` is ``_SchemaWalker.walk`` for recursing into object
    / array-of-objects items.  The ``array`` method receives an extra
    *resolved_items* argument (the ``$ref``-resolved ``items`` schema) so
    ``$ref`` resolution never leaks into visitor code.

    A visitor method returns the value to store under *key* (including
    ``None``), or the ``SKIP`` sentinel to omit the key from the result
    entirely (used by ``_strip_secret_values`` to drop secret leaves).

    **Map-typed objects.**  An object whose entry keys are data rather than
    schema — ``{"type": "object", "additionalProperties": {…}}`` with no
    ``properties`` — is walked entry by entry against the
    ``additionalProperties`` sub-schema.  Without this the walk found no
    declared properties and returned ``{}``, so every such field came back
    empty from all three visitors: masked reads showed nothing, and a merge
    wiped the stored value.  ``langfuse.projects.<alias>`` is exactly this
    shape, so the failure mode was a silent credential wipe on write.
    """

    #: sentinel returned by a visitor to omit a key from the result.
    SKIP = object()

    def __init__(self, schema: dict[str, Any], visitor: Any) -> None:
        self._schema = schema
        self._visitor = visitor

    @staticmethod
    def _map_keys(
        value_dicts: tuple[dict[str, Any], ...], visited: set[str]
    ) -> list[str]:
        """Return every map entry key across *value_dicts*, in first-seen order.

        The union matters for merges: an entry present only in ``existing``
        must survive a partial update, and one present only in ``submitted``
        must be created.  Iterating a single dict would drop one or the other.
        """
        keys: list[str] = []
        for d in value_dicts:
            if not isinstance(d, dict):
                continue
            for key in d:
                if key not in visited and key not in keys:
                    keys.append(key)
        return keys

    def _dispatch(
        self,
        key: str,
        resolved: dict[str, Any],
        value_dicts: tuple[dict[str, Any], ...],
    ) -> Any:
        """Route one key to the visitor method matching its resolved type."""
        if _is_secret_prop(resolved):
            return self._visitor.secret(key, resolved, value_dicts, self.walk)
        if resolved.get("type") == "object":
            sub_dicts: list[dict[str, Any]] = []
            for d in value_dicts:
                if isinstance(d, dict):
                    child = d.get(key)
                    sub_dicts.append(child if isinstance(child, dict) else {})
            return self.walk(resolved, *sub_dicts)
        if resolved.get("type") == "array":
            items_schema = resolved.get("items", {})
            resolved_items = (
                _resolve_ref(items_schema, self._schema)
                if isinstance(items_schema, dict)
                else None
            )
            return self._visitor.array(
                key, resolved, resolved_items, value_dicts, self.walk
            )
        return self._visitor.scalar(key, resolved, value_dicts, self.walk)

    def walk(
        self, i_schema: dict[str, Any], *value_dicts: dict[str, Any]
    ) -> dict[str, Any]:
        result: dict[str, Any] = {}
        props = i_schema.get("properties", {})
        visited: set[str] = set()
        for key, prop in props.items():
            visited.add(key)
            resolved = _resolve_ref(prop, self._schema)
            value = self._dispatch(key, resolved, value_dicts)
            if value is not _SchemaWalker.SKIP:
                result[key] = value
        # Map-typed entries: keys carried by the values, described by one
        # shared ``additionalProperties`` sub-schema.  Only engaged for a
        # sub-schema that actually describes something — ``True`` or ``{}``
        # ("any value permitted") carries no type to dispatch on, so those
        # keys fall through to ``unknown`` as before.
        additional = i_schema.get("additionalProperties")
        if isinstance(additional, dict) and additional:
            resolved_additional = _resolve_ref(additional, self._schema)
            for key in self._map_keys(value_dicts, visited):
                visited.add(key)
                value = self._dispatch(key, resolved_additional, value_dicts)
                if value is not _SchemaWalker.SKIP:
                    result[key] = value
        # Dispatch keys present in value dicts but absent from the schema
        # (preserves unrecognized keys for _strip_secret_values; a no-op
        # for visitors that don't implement ``unknown``).
        unknown = getattr(self._visitor, "unknown", None)
        if unknown is not None and value_dicts:
            first = value_dicts[0]
            if isinstance(first, dict):
                for key in first:
                    if key not in visited:
                        value = unknown(key, value_dicts)
                        if value is not _SchemaWalker.SKIP:
                            result[key] = value
        return result


class _SchemaVisitor:
    """Operation-parameterized leaf handler for ``_SchemaWalker``.

    One visitor serves every walk operation in this module; *op* selects
    the operation's leaf bodies (``secret`` / ``scalar`` / ``array`` /
    ``unknown``), so a new walk operation no longer means copy-pasting a
    whole ``_Visitor`` class.  ``prefer_existing_for_unset`` configures the
    merge operations (JSON-schema and legacy flat).

    Value dicts unpack per operation:

    - ``strip`` / ``mask`` — ``(values,)``: a single value dict
    - ``merge`` / ``flat`` — ``(existing, submitted)``
    - ``restore`` — ``(restored, current)``

    The array-of-objects recursion that used to be re-implemented verbatim
    inside every visitor lives here exactly once: ``_walk_object_items``
    maps a single list item-by-item and ``_merge_object_items``
    index-merges a submitted list against the matching existing items
    (shared by merge, flat and restore — replacing ``_merge_config_flat``'s
    hand-rolled ``_recursive`` loop).
    """

    def __init__(self, op: str, *, prefer_existing_for_unset: bool = False) -> None:
        self._op = op
        self._prefer_existing = prefer_existing_for_unset

    @staticmethod
    def _walk_object_items(
        items_schema: dict[str, Any], values: list[Any], walk: Any
    ) -> list[Any]:
        """Map *values* item-by-item through *walk*, keeping non-dicts as-is."""
        return [
            walk(items_schema, item) if isinstance(item, dict) else item
            for item in values
        ]

    @staticmethod
    def _merge_object_items(
        items_schema: dict[str, Any],
        submitted_list: list[Any],
        existing_list: list[Any],
        walk: Any,
    ) -> list[Any]:
        """Index-merge *submitted_list* over *existing_list* item by item.

        Each submitted dict is merged through *walk* against the
        corresponding existing item (``{}`` when the existing list is
        shorter); non-dict submitted entries pass through untouched.
        """
        merged_items: list[Any] = []
        for i, sitem in enumerate(submitted_list):
            if isinstance(sitem, dict):
                eitem = (
                    existing_list[i]
                    if i < len(existing_list) and isinstance(existing_list[i], dict)
                    else {}
                )
                merged_items.append(walk(items_schema, eitem, sitem))
            else:
                merged_items.append(sitem)
        return merged_items

    def secret(
        self,
        key: str,
        resolved: dict[str, Any],
        value_dicts: tuple[dict[str, Any], ...],
        walk: Any,
    ) -> Any:
        """Leaf body for secret-typed properties."""
        if self._op == "strip":
            return _SchemaWalker.SKIP  # drop secret leaves — operator supplies them
        if self._op == "mask":
            (i_current,) = value_dicts
            cval = i_current.get(key)
            if isinstance(cval, str) and cval and cval != "***":
                return "***"
            return ""
        if self._op == "restore":
            (i_restored, i_current) = value_dicts
            if key in i_current:
                return i_current[key]
            if key in i_restored:
                return i_restored[key]
            return _SchemaWalker.SKIP
        # merge / flat — secrets always keep existing when unset: an
        # omitted, blank, or sentinel ("***") value means "keep existing".
        # Only an explicitly supplied non-empty, non-sentinel value
        # overwrites the stored secret.
        (i_existing, i_submitted) = value_dicts
        sub_val = i_submitted.get(key)
        if sub_val and sub_val != "***":
            return str(sub_val)
        if key in i_existing:
            return i_existing[key]
        return ""

    def scalar(
        self,
        key: str,
        resolved: dict[str, Any],
        value_dicts: tuple[dict[str, Any], ...],
        walk: Any,
    ) -> Any:
        """Leaf body for scalar (non-secret, non-object) properties."""
        if self._op == "strip":
            (i_values,) = value_dicts
            return i_values.get(key, _SchemaWalker.SKIP)
        if self._op == "mask":
            (i_current,) = value_dicts
            return i_current.get(key, "")
        if self._op == "restore":
            (i_restored, _i_current) = value_dicts
            if key in i_restored:
                return i_restored[key]
            return _SchemaWalker.SKIP
        (i_existing, i_submitted) = value_dicts
        if self._op == "flat":
            # Legacy flat templates: submitted wins verbatim, then
            # prefer-existing, then the template leaf value (carried in the
            # synthesised schema's ``default``).
            if key in i_submitted:
                return i_submitted[key]
            if self._prefer_existing and key in i_existing:
                return i_existing[key]
            return resolved.get("default", _SchemaWalker.SKIP)
        sub_val = i_submitted.get(key)
        if key in i_submitted and sub_val is None:
            # The form submits null for a field left empty (e.g. a cleared
            # number input on a nullable field).  Treat it like an absent
            # key instead of feeding None to type coercion, which would 422
            # the whole save.
            if self._prefer_existing and key in i_existing:
                return i_existing[key]
            if "default" in resolved:
                return resolved["default"]
            return None
        if key in i_submitted:
            return _coerce_by_schema(resolved, sub_val)
        if self._prefer_existing and key in i_existing:
            return i_existing[key]
        if "default" in resolved:
            return resolved["default"]
        return ""

    def array(
        self,
        key: str,
        resolved: dict[str, Any],
        resolved_items: dict[str, Any] | None,
        value_dicts: tuple[dict[str, Any], ...],
        walk: Any,
    ) -> Any:
        """Leaf body for array-typed properties.

        The array-of-objects branch is the recursion that used to be
        re-implemented in every visitor; it now delegates to the shared
        ``_walk_object_items`` / ``_merge_object_items`` helpers above.
        """
        if self._op in ("strip", "mask"):
            (i_values,) = value_dicts
            val = i_values.get(key)
            if not isinstance(val, list):
                return [] if self._op == "mask" and key not in i_values else val
            if (
                isinstance(resolved_items, dict)
                and resolved_items.get("type") == "object"
            ):
                return self._walk_object_items(resolved_items, val, walk)
            return val
        if self._op == "restore":
            (i_restored, i_current) = value_dicts
            r_list = i_restored.get(key)
            c_list = i_current.get(key)
            if (
                isinstance(resolved_items, dict)
                and resolved_items.get("type") == "object"
                and isinstance(r_list, list)
                and isinstance(c_list, list)
            ):
                n = min(len(r_list), len(c_list))
                merged_items: list[Any] = []
                for i in range(n):
                    if isinstance(r_list[i], dict) and isinstance(c_list[i], dict):
                        merged_items.append(walk(resolved_items, r_list[i], c_list[i]))
                    else:
                        merged_items.append(r_list[i])
                # Preserve extra items from restored that extend beyond
                # current (the original in-place mutation left the tail of
                # r_list untouched).
                merged_items.extend(r_list[n:])
                return merged_items
            if key in i_restored:
                return i_restored[key]
            return _SchemaWalker.SKIP
        # merge / flat
        (i_existing, i_submitted) = value_dicts
        if (
            isinstance(resolved_items, dict)
            and resolved_items.get("type") == "object"
            and isinstance(i_submitted.get(key), list)
        ):
            # Merge array-of-objects: iterate submitted items, merge each
            # against the corresponding existing item.
            submitted_list = i_submitted[key]
            existing_list: list[dict[str, Any]] = (
                i_existing[key] if isinstance(i_existing.get(key), list) else []
            )
            return self._merge_object_items(
                resolved_items, submitted_list, existing_list, walk
            )
        if key in i_submitted:
            return i_submitted[key]
        if self._prefer_existing and key in i_existing:
            return i_existing[key]
        if self._op == "flat":
            return resolved.get("default", [])
        return i_existing.get(key, [])

    def unknown(
        self,
        key: str,
        value_dicts: tuple[dict[str, Any], ...],
    ) -> Any:
        """Leaf body for keys present in the values but absent from the schema."""
        if self._op == "strip":
            # Preserve any key in values that is not recognised by the schema.
            (i_values,) = value_dicts
            return i_values[key]
        return _SchemaWalker.SKIP


def _strip_secret_values(
    schema: dict[str, Any] | None, values: dict[str, Any]
) -> dict[str, Any]:
    """Return a copy of *values* with all secret-typed leaves removed.

    Walks a JSON Schema and drops any value whose property is a secret
    (``format: password`` + ``writeOnly: true``), recursing into object
    properties.  Used to stop example/config-template files from injecting
    secret values during onboard — the operator must always supply secrets,
    so seeded example values must never resurrect a secret field.

    Non-JSON-Schema (flat) templates have no secret concept, so *values* is
    returned unchanged.
    """
    if not schema or not _is_json_schema(schema) or not isinstance(values, dict):
        return values if isinstance(values, dict) else {}

    return _SchemaWalker(schema, _SchemaVisitor("strip")).walk(schema, values)


def _resolve_ref(prop: dict[str, Any], root_schema: dict[str, Any]) -> dict[str, Any]:
    """Resolve a local ``$ref`` (``#/$defs/<Name>``) against *root_schema*.

    Returns the original dict if no ``$ref`` is present.  External URI
    references are not supported.
    """
    ref = prop.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/$defs/"):
        defs = root_schema.get("$defs", {})
        def_name = ref[len("#/$defs/") :]
        resolved = defs.get(def_name)
        if isinstance(resolved, dict):
            return resolved
    return prop


def _coerce_by_schema(prop_schema: dict[str, Any], sval: Any) -> Any:
    """Coerce *sval* to the type declared in JSON Schema ``type`` keyword.

    Raises ``ValueError`` when coercion fails — callers surface the error
    as HTTP 422.
    """
    schema_type = prop_schema.get("type")
    if schema_type == "integer":
        if isinstance(sval, bool):
            raise ValueError(f"expected integer, got bool: {sval!r}")
        if not isinstance(sval, (int, float)):
            try:
                return int(sval)
            except (ValueError, TypeError) as exc:
                raise ValueError(
                    f"expected integer, got {type(sval).__name__}: {sval!r}"
                ) from exc
        return int(sval)
    if schema_type == "number":
        if isinstance(sval, bool):
            raise ValueError(f"expected number, got bool: {sval!r}")
        try:
            return float(sval)
        except (ValueError, TypeError) as exc:
            raise ValueError(
                f"expected number, got {type(sval).__name__}: {sval!r}"
            ) from exc
    if schema_type == "boolean":
        if isinstance(sval, bool):
            return sval
        if isinstance(sval, str):
            low = sval.strip().lower()
            if low in ("true", "1", "yes", "on"):
                return True
            if low in ("false", "0", "no", "off", ""):
                return False
        raise ValueError(f"expected boolean, got {type(sval).__name__}: {sval!r}")
    if schema_type == "string":
        return str(sval)
    return sval


# ---------------------------------------------------------------------------
# canonical hash (config drift detection)
# ---------------------------------------------------------------------------


async def read_component_config(backend: Any, cfg: Any) -> dict[str, Any]:
    """Return a component's own config, read from its config volume.

    The deploy plane keeps no copy of component config values (robotsix-
    standards ``config-ownership.md``), so anything needing one reads the
    component's file directly. A stored copy goes stale silently, and its
    staleness is indistinguishable from a real value.

    Returns an empty dict for a component with no config volume, or when the
    volume cannot be read — a component whose config is unavailable has no
    config, which is what every caller already handles.
    """
    volume = getattr(cfg, "config_volume", None)
    if not volume:
        return {}
    try:
        loaded = await backend.read_config_from_volume(volume)
    except Exception:
        logger.debug(
            "could not read config volume %s for %s",
            volume,
            getattr(cfg, "id", "?"),
            exc_info=True,
        )
        return {}
    return loaded if isinstance(loaded, dict) else {}


# ---------------------------------------------------------------------------
# secret masking
# ---------------------------------------------------------------------------


def _mask_secrets(schema: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    """Return *current* with secret leaf values replaced by ``"***"``.

    Secrets are detected via ``"format": "password"`` + ``"writeOnly": true``
    in the JSON Schema properties.  When *schema* is a legacy flat-dict
    template (no ``"properties"`` key) there are no secret annotations, so
    *current* is returned unchanged.
    """
    if _is_json_schema(schema):
        return _mask_secrets_json_schema(schema, current)
    return current


def _mask_secrets_json_schema(
    schema: dict[str, Any], current: dict[str, Any]
) -> dict[str, Any]:

    return _SchemaWalker(schema, _SchemaVisitor("mask")).walk(schema, current)


def config_document_from_template(template: dict[str, Any]) -> dict[str, Any]:
    """Return the config document to seed into a component's empty config volume.

    The stored "template" is the component's JSON *Schema*, which is not a
    config file: its top-level keys are ``properties``/``title``/``type``.
    Writing it verbatim gives the component a file containing none of the keys
    it reads, so it silently falls back to its built-in defaults — which point
    at in-image paths rather than the volumes its deploy contract mounts. The
    component then reports healthy while writing its data into the container's
    writable layer, where the next redeploy erases it.

    Materialising the schema's defaults yields what onboarding writes for a
    component onboarded the manual way. A legacy flat-dict template is already
    config-shaped and is returned unchanged.
    """
    if _is_json_schema(template):
        return _merge_config(template, {}, {})
    return template


def _merge_config(
    schema: dict[str, Any],
    existing: dict[str, Any],
    submitted: dict[str, Any],
    *,
    prefer_existing_for_unset: bool = False,
) -> dict[str, Any]:
    """Deep-merge *submitted* over *existing*, respecting secret handling.

    * **JSON Schema** (has ``"properties"`` key): iterates properties,
      resolves ``$ref``, coerces by ``type``, detects secrets via
      ``format:password`` + ``writeOnly:true``.
    * **Legacy flat-dict template** (no ``"properties"`` key): iterates
      dict keys directly, recurses into nested dicts.

    *prefer_existing_for_unset*: when True, a key absent from *submitted*
    falls back to ``existing[key]`` (not the template default) whenever the
    operator already has a value for it.
    """
    if _is_json_schema(schema):
        return _merge_config_json_schema(
            schema,
            existing,
            submitted,
            prefer_existing_for_unset=prefer_existing_for_unset,
        )
    return _merge_config_flat(
        schema, existing, submitted, prefer_existing_for_unset=prefer_existing_for_unset
    )


def _merge_config_json_schema(
    schema: dict[str, Any],
    existing: dict[str, Any],
    submitted: dict[str, Any],
    *,
    prefer_existing_for_unset: bool = False,
) -> dict[str, Any]:

    return _SchemaWalker(
        schema,
        _SchemaVisitor("merge", prefer_existing_for_unset=prefer_existing_for_unset),
    ).walk(schema, existing, submitted)


def _flat_template_schema(template: dict[str, Any]) -> dict[str, Any]:
    """Synthesise a JSON-Schema-shaped dict from a legacy flat template.

    Turns a flat template into the shape ``_SchemaWalker`` expects so the
    legacy path can reuse the shared walker and visitor instead of its own
    ``_recursive`` loop: every template leaf becomes a property carrying
    the template value as its ``default``, nested dicts become object
    properties, and lists whose first entry is a dict become
    array-of-objects properties (using the first item as the item schema,
    exactly as the legacy loop did).
    """
    properties: dict[str, Any] = {}
    for key, tval in template.items():
        if isinstance(tval, dict):
            properties[key] = {
                "type": "object",
                "properties": _flat_template_schema(tval)["properties"],
            }
        elif isinstance(tval, list) and tval and isinstance(tval[0], dict):
            properties[key] = {
                "type": "array",
                "default": tval,
                "items": {
                    "type": "object",
                    "properties": _flat_template_schema(tval[0])["properties"],
                },
            }
        else:
            properties[key] = {"default": tval}
    return {"type": "object", "properties": properties}


def _merge_config_flat(
    template: dict[str, Any],
    existing: dict[str, Any],
    submitted: dict[str, Any],
    *,
    prefer_existing_for_unset: bool = False,
) -> dict[str, Any]:
    """Deep-merge for legacy flat-dict templates (no ``"properties"`` key).

    The template is first synthesised into a JSON-Schema-shaped dict
    (``_flat_template_schema``) so it can reuse ``_SchemaWalker`` and the
    shared ``"flat"`` visitor, instead of maintaining a parallel
    ``_recursive`` loop.  No secret-sentinel handling — that heuristic has
    been deleted.
    """
    pseudo_schema = _flat_template_schema(template)
    return _SchemaWalker(
        pseudo_schema,
        _SchemaVisitor("flat", prefer_existing_for_unset=prefer_existing_for_unset),
    ).walk(pseudo_schema, existing, submitted)


# ---------------------------------------------------------------------------
# Secret-key path helpers
# ---------------------------------------------------------------------------


def _is_key_secret(schema: dict[str, Any], dotted_path: str) -> bool:
    """Return True when *dotted_path* resolves to a secret field in *schema*.

    Walks the JSON Schema properties and resolves ``$ref`` references
    against the root *schema*.  Returns ``False`` for legacy flat-dict
    templates (no ``"properties"`` key).
    """
    if not _is_json_schema(schema):
        return False
    parts = dotted_path.split(".")
    current_schema = schema
    for part in parts:
        props = current_schema.get("properties", {})
        prop = props.get(part)
        if prop is None:
            # The path segment may index into an array (e.g. accounts.0.password).
            # Try interpreting the part as an integer index and resolve
            # the parent's items schema instead.
            try:
                int(part)
            except ValueError:
                return False
            # Walk back: find the array property.  For simplicity we
            # resolve the next non-index segment against the current
            # schema's items, but dotted paths do not carry enough
            # structural info to map indexes precisely — we treat any
            # integer segment as "descend into array items" and
            # continue with the next segment.
            continue
        resolved = _resolve_ref(prop, schema)
        if _is_secret_prop(resolved):
            return True
        if resolved.get("type") == "object":
            current_schema = resolved
        elif resolved.get("type") == "array":
            items = resolved.get("items", {})
            if isinstance(items, dict):
                items = _resolve_ref(items, schema)
            if isinstance(items, dict):
                current_schema = items
            else:
                return False
        else:
            return False
    return False


def _restore_secrets_from_current(
    schema: dict[str, Any],
    restored: dict[str, Any],
    current: dict[str, Any],
) -> dict[str, Any]:
    """Copy secret leaf values from *current* into *restored*.

    Walks the JSON Schema properties recursively (including arrays of
    objects) and for every ``writeOnly``/``password`` field copies the
    value from *current* into *restored*.  Non-secret keys already
    present in *restored* are left unchanged.  Returns a new dict; the
    original *restored* is not modified.
    """
    if not _is_json_schema(schema):
        return restored

    return _SchemaWalker(schema, _SchemaVisitor("restore")).walk(
        schema, restored, current
    )


# ---------------------------------------------------------------------------
# llmio tier config writer (shared by services_config, services_deploy)
# ---------------------------------------------------------------------------


def _sanitize_log(s: str) -> str:
    """Replace newlines so user input cannot inject fake log entries."""
    return s.replace("\n", "\\n").replace("\r", "\\r")


async def _write_llmio_tier_config(
    backend: ExecutionBackend,
    component_config: ComponentConfig,
    settings_store: Any,
    component_name: str,
    log_context: str = "config",
) -> None:
    """Write fleet-global llmio tier config into a component's config volume.

    No-op when the component has no ``llmio_tier_level`` or ``config_volume``,
    or the system settings lack ``llmio_tier_config``.  Logs a warning on
    failure but never raises — callers treat this as best-effort.

    *settings_store* may be ``None`` (e.g. when not yet attached to app state
    in early-startup paths).
    """
    if not component_config.llmio_tier_level or not component_config.config_volume:
        return

    try:
        settings = await settings_store.get() if settings_store is not None else None
        if settings and settings.llmio_tier_config:
            await backend.write_llmio_tier_config_to_volume(
                component_config.config_volume, settings.llmio_tier_config
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "%s %s: could not write llmio tier config to volume %s: %s",
            log_context,
            _sanitize_log(component_name),
            _sanitize_log(component_config.config_volume),
            exc,
        )
