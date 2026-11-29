"""Lifespan init/teardown — wires up store, backend, registry, and background tasks."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI
from robotsix_http import RetryClient

from ..._http import wrap_retry_client
from ...caretaker.scheduler import CaretakerScheduler
from ...caretaker.volume_audit.scheduler import VolumeAuditScheduler
from ...registry.chat_agent_audit_store import ChatAgentAuditStore
from ...registry.config_store import ComponentConfigStore
from ...registry.config_yaml_store import ConfigYamlStore
from ...registry.constants import PROXY_NETWORK
from ...registry.deploy_history_store import DeployHistoryStore
from ...registry.env_store import EnvStore
from ...registry.loader import ComponentRegistry
from ...registry.models import ComponentConfig
from ...registry.secret_key import SecretKeyManager
from ...registry_check import RegistryChecker
from ..backends import (
    DockerBackend,
    DockerSdkBackend,
    ExecutionBackend,
    MultiHostBackend,
    NoopBackend,
)
from ..config import LangfuseProjectCreds, LifecycleConfig, VirtualComponentEntry
from ..models import ExecutionBackendType, ServiceRecord, StoreBackend
from ..store import FileStore, InMemoryStore, ServiceStore
from ..token_store import TokenStore
from ._auto_update_migration import migrate_legacy_auto_update_settings
from .background import _claude_auth_refresh_loop, _registry_check_loop
from .jobs import JobRegistry

logger = logging.getLogger(__name__)

#: Module-level state set during lifespan initialisation.
_config: LifecycleConfig | None = None
_store: ServiceStore | None = None
_backend: ExecutionBackend | None = None
_http_client: RetryClient | None = None
_raw_http_client: httpx.AsyncClient | None = None
_volume_audit_scheduler: VolumeAuditScheduler | None = None


# ---------------------------------------------------------------------------
# Store & backend factory helpers
# ---------------------------------------------------------------------------


def _build_store(cfg: LifecycleConfig) -> ServiceStore:
    if cfg.store_backend == StoreBackend.FILE:
        return FileStore(cfg.effective_store_path)
    return InMemoryStore()


def _log_ghcr_credential_posture(
    cfg: LifecycleConfig, pre_overlay_pull_token: str
) -> None:
    """Record which ghcr.io credentials are in play, and where they came from.

    ``system_settings.json`` silently overrides ``config.json`` for every
    ``SETTINGS_DEFAULTS`` key.  A ``ghcr_pull_token`` stored there is invisible
    in the config file, so a revoked one can sit shadowing a working GitHub App
    credential indefinitely — which is exactly what blocked fleet pulls on
    2026-08-24.  Naming the source at startup makes that state greppable.
    """
    token = cfg.ghcr_pull_token.get_secret_value()
    # The installation_id is optional: when empty the installation is
    # resolved per repository at mint time, so an App is "configured" with
    # just the app id and private key.
    app_configured = bool(
        cfg.github_app_id.get_secret_value()
        and cfg.github_app_private_key.get_secret_value()
    )

    if token and not pre_overlay_pull_token:
        logger.warning(
            "ghcr.io: ghcr_pull_token comes from system_settings.json and "
            "overrides config.json%s. If pulls fail with 403 'denied', suspect "
            "this token before the GitHub App.",
            " (a GitHub App is also configured and will be tried as a fallback)"
            if app_configured
            else "",
        )
    elif token:
        logger.info("ghcr.io: authenticating with the configured ghcr_pull_token")
    elif app_configured:
        logger.info("ghcr.io: authenticating with the GitHub App installation")
    else:
        logger.info("ghcr.io: no credential configured — public packages only")


def _ensure_traefik_dynamic_mountpoints(cfg: LifecycleConfig) -> None:
    """Create the fleet/ and host/ mountpoint dirs inside the shared
    traefik-dynamic volume.

    The volume is mounted read-only at the top of Traefik's watched
    directory, with the fleet/ and host/ binds overlaid inside it — Docker
    cannot create those mountpoint dirs through the ro mount, so on a
    fresh install (empty volume) Traefik fails to start until they exist
    (bitten 2026-09-04: the edge went down on the mount-layout rollout).
    central-deploy mounts the same volume read-write and creates them
    here; Traefik's restart policy then brings the edge up.
    """
    base = Path(cfg.traefik_dynamic_dir)
    if not base.is_dir():
        return  # volume not mounted (dev / tests) — nothing to prepare
    for sub in ("fleet", "host"):
        try:
            (base / sub).mkdir(exist_ok=True)
        except OSError:
            logger.exception(
                "cannot create traefik mountpoint dir %s — a fresh install's "
                "Traefik container will fail to start until it exists",
                base / sub,
            )


def _build_backend(cfg: LifecycleConfig) -> ExecutionBackend:
    _ensure_traefik_dynamic_mountpoints(cfg)
    if cfg.execution_backend == ExecutionBackendType.DOCKER_SDK:

        def _make_sdk(socket_url: str, remote_bind_ip: str = "") -> DockerSdkBackend:
            return DockerSdkBackend(
                socket_url=socket_url,
                timeout=cfg.docker_sdk_timeout,
                github_app_id=cfg.github_app_id.get_secret_value(),
                github_app_private_key=cfg.github_app_private_key.get_secret_value(),
                installation_id=cfg.installation_id.get_secret_value(),
                ghcr_pull_token=cfg.ghcr_pull_token.get_secret_value(),
                # Remote backends get no base domain: routing labels are
                # meaningless on a daemon the local edge cannot see, and an
                # empty domain suppresses them.
                gateway_base_domain="" if remote_bind_ip else cfg.gateway_base_domain,
                remote_bind_ip=remote_bind_ip,
            )

        local = _make_sdk(cfg.docker_socket_url)
        if not cfg.remote_hosts:
            return local
        return MultiHostBackend(
            local,
            cfg.remote_hosts,
            _make_sdk,
            gateway_base_domain=cfg.gateway_base_domain,
            traefik_dynamic_dir=cfg.traefik_dynamic_dir,
        )
    if cfg.execution_backend == ExecutionBackendType.DOCKER:
        return DockerBackend()
    return NoopBackend()


# ---------------------------------------------------------------------------
# Lifespan — wire up store & backend from config
# ---------------------------------------------------------------------------


def _parse_self_contract_settings(config: LifecycleConfig) -> SystemSettings | None:  # type: ignore[name-defined]  # noqa: F821
    """Parse central-deploy's own deploy contract and extract system settings.

    Reads the YAML file at ``config.self_contract_path``, looks for the
    primary service (or the first service), and extracts labels with the
    ``robotsix.deploy.settings.`` prefix.  Each label key suffix maps to
    a ``SystemSettings`` field.

    Returns ``None`` when the contract file does not exist or cannot be
    parsed — the caller should fall back to env-var defaults.
    """
    import json
    from pathlib import Path

    import yaml

    from ...registry.settings_store import SystemSettings

    contract_path = Path(config.self_contract_path)
    if not contract_path.exists():
        return None

    try:
        raw = yaml.safe_load(contract_path.read_bytes())
    except (yaml.YAMLError, OSError) as exc:
        logger.warning("Self-contract %s: YAML parse failed — %s", contract_path, exc)
        return None

    if not isinstance(raw, dict):
        logger.warning(
            "Self-contract %s: expected a mapping, got %s",
            contract_path,
            type(raw).__name__,
        )
        return None

    services = raw.get("services")
    if not isinstance(services, dict) or not services:
        logger.warning("Self-contract %s: no services defined", contract_path)
        return None

    # Pick the primary service (robotsix.deploy.primary label) or fall
    # back to the first service.
    primary_name: str | None = None
    for svc_name, svc_def in services.items():
        if isinstance(svc_def, dict):
            svc_labels = svc_def.get("labels") or {}
            if (
                isinstance(svc_labels, dict)
                and svc_labels.get("robotsix.deploy.primary") == "true"
            ):
                primary_name = svc_name
                break
    if primary_name is None:
        primary_name = next(iter(services))

    svc_def = services[primary_name]
    if not isinstance(svc_def, dict):
        logger.warning(
            "Self-contract %s: service %s is not a mapping", contract_path, primary_name
        )
        return None

    labels = svc_def.get("labels") or {}
    if not isinstance(labels, dict):
        labels = {}

    PREFIX = "robotsix.deploy.settings."
    settings_kwargs: dict[str, object] = {}
    for label_key, label_value in labels.items():
        if not isinstance(label_key, str) or not label_key.startswith(PREFIX):
            continue
        field_name = label_key[len(PREFIX) :].replace("-", "_")
        str_value = (
            str(label_value) if not isinstance(label_value, str) else label_value
        )

        # Map the string value to the expected type for each known field.
        if field_name in (
            "log_level",
            "gateway_base_domain",
            "mill_component_id",
        ):
            settings_kwargs[field_name] = str_value
        elif field_name in (
            "registry_check_interval",
            "caretaker_interval_hours",
            "claude_auth_refresh_interval",
            "rate_limit_api_per_hour",
            "volume_audit_interval_seconds",
            "volume_audit_min_delta_bytes",
        ):
            try:
                settings_kwargs[field_name] = int(str_value)
            except ValueError:
                logger.warning(
                    "Self-contract %s: label %s value %r is not an integer — skipped",
                    contract_path,
                    label_key,
                    str_value,
                )
        elif field_name in ("disk_warn_pct", "volume_audit_growth_threshold_pct"):
            try:
                settings_kwargs[field_name] = float(str_value)
            except ValueError:
                logger.warning(
                    "Self-contract %s: label %s value %r is not a float — skipped",
                    contract_path,
                    label_key,
                    str_value,
                )
        elif field_name in (
            "caretaker_enabled",
            "image_auto_prune",
            "volume_audit_enabled",
            "chat_agent_registration_enabled",
        ):
            settings_kwargs[field_name] = str_value.lower() in ("true", "1", "yes")
        elif field_name == "llmio_tier_config":
            try:
                settings_kwargs[field_name] = json.loads(str_value)
            except json.JSONDecodeError:
                logger.warning(
                    "Self-contract %s: label %s value is not valid JSON — skipped",
                    contract_path,
                    label_key,
                )
        else:
            logger.debug(
                "Self-contract %s: unknown settings label %s — skipped",
                contract_path,
                label_key,
            )

    if not settings_kwargs:
        return None

    try:
        return SystemSettings(**settings_kwargs)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "Self-contract %s: failed to build SystemSettings — %s", contract_path, exc
        )
        return None


async def _init_config(app: FastAPI) -> None:
    """Load config from environment and construct core stores.

    Attaches ``config``, ``store``, ``key_manager``, ``env_store``,
    ``config_yaml_store``, and ``deploy_history_store`` to ``app.state``.
    Sets the module-level ``_config`` and ``_store`` globals.
    """
    global _config, _store
    import robotsix_config

    _config = robotsix_config.load_config(LifecycleConfig)
    _store = _build_store(_config)
    _key_manager = SecretKeyManager(Path(_config.secret_key_path.get_secret_value()))
    _env_store = EnvStore(Path(_config.env_store_path), _key_manager)
    _config_yaml_store = ConfigYamlStore(Path(_config.config_yaml_store_path))
    _deploy_history_store = DeployHistoryStore(
        _config.effective_deploy_history_store_path
    )
    _chat_agent_audit_store = ChatAgentAuditStore(
        _config.effective_chat_agent_audit_store_path
    )
    app.state.config = _config
    app.state.store = _store
    app.state.key_manager = _key_manager
    app.state.env_store = _env_store
    app.state.config_yaml_store = _config_yaml_store
    app.state.deploy_history_store = _deploy_history_store
    app.state.chat_agent_audit_store = _chat_agent_audit_store
    app.state.chat_agent_rate_limits = {}

    # -- Mobile token store --------------------------------------------------
    _token_revocation_path = Path(
        _config.mobile_token_revocation_path.get_secret_value()
    )
    _token_store = TokenStore(
        key_manager=_key_manager,
        revocation_path=_token_revocation_path,
        ttl_days=_config.mobile_token_ttl_days,
    )
    await _token_store.start()
    app.state.token_store = _token_store


async def _init_settings(app: FastAPI) -> None:
    """Read self-contract settings, persist to store, overlay onto config,
    and construct the execution backend.

    Attaches ``settings_store``, ``backend``, and ``job_registry`` to
    ``app.state``.  Applies the (possibly overlaid)
    log level to the root logger.  Updates the module-level ``_config``
    and ``_backend`` globals.
    """
    global _config, _backend
    assert _config is not None
    from ...registry.settings_store import SystemSettings, SystemSettingsStore
    from .._settings_defaults import SETTINGS_DEFAULTS

    settings_store = SystemSettingsStore(_config.effective_system_settings_path)
    app.state.settings_store = settings_store

    # 1. Parse self-contract (deploy/docker-compose.yml) to extract system
    #    settings from labels (robotsix.deploy.settings.*).
    contract_settings = _parse_self_contract_settings(_config)

    # 2. Seed the store: on first boot, write settings from the self-contract
    #    (or fall back to env-var defaults when no contract file exists).
    if not settings_store._path.exists():
        if contract_settings is not None:
            # Merge contract settings with env-var overrides — contract
            # provides the base, env-var LifecycleConfig values override.
            contract_dict = contract_settings.model_dump()
            for key, default_val in SETTINGS_DEFAULTS.items():
                env_val = getattr(_config, key, default_val)
                # SecretStr fields need their value extracted for comparison
                # and for passing to SystemSettings (which uses plain str).
                if hasattr(env_val, "get_secret_value"):
                    env_val = env_val.get_secret_value()
                if env_val != default_val:
                    contract_dict[key] = env_val
            await settings_store.put(SystemSettings(**contract_dict))
            logger.info(
                "Seeded system settings from self-contract (%s)",
                _config.self_contract_path,
            )
        else:
            await settings_store.put(
                SystemSettings(
                    disk_warn_pct=_config.disk_warn_pct,
                    registry_check_interval=_config.registry_check_interval,
                    log_level=_config.log_level,
                    gateway_base_domain=_config.gateway_base_domain,
                    caretaker_enabled=_config.caretaker_enabled,
                    caretaker_interval_hours=_config.caretaker_interval_hours,
                    claude_auth_refresh_interval=_config.claude_auth_refresh_interval,
                    ghcr_pull_token=_config.ghcr_pull_token.get_secret_value(),
                )
            )
            logger.info(
                "Seeded system settings from env-var defaults "
                "(self-contract %s not found)",
                _config.self_contract_path,
            )

    # 3. Overlay persisted settings onto LifecycleConfig.
    _pre_overlay_pull_token = _config.ghcr_pull_token.get_secret_value()
    _config = settings_store.overlay(
        _config
    )  # returns new LifecycleConfig (or same if no file)
    app.state.config = _config  # replace with overlaid version

    _log_ghcr_credential_posture(_config, _pre_overlay_pull_token)

    # -- Backend (constructed from overlaid config) ----------------------
    _backend = _build_backend(_config)
    app.state.backend = _backend

    app.state.job_registry = JobRegistry()

    # -- Rate limiter (in-memory, no I/O) -------------------------------
    from ..rate_limiter import RateLimitStore

    app.state.rate_limit_store = RateLimitStore()

    # Apply log_level from (possibly overlaid) config
    logging.getLogger().setLevel(_config.log_level)


async def _init_background_tasks(app: FastAPI) -> None:
    """Create shared HTTP client and registry checker; start the registry-
    check background loop when configured.

    Attaches ``registry_checker``, ``http_client``, and ``_bg_task`` to
    ``app.state``.  Sets the module-level ``_http_client`` global.
    """
    global _http_client, _raw_http_client
    assert _config is not None
    assert _store is not None
    assert _backend is not None

    # -- Self network-alias heal -----------------------------------------
    # A watchtower self-update recreate re-attaches networks without the
    # compose service alias, leaving the server unreachable by name for
    # components (chat lost the deploy API for four days, 2026-08-03).
    # Repair the proxy-network attachment before serving.
    try:
        healed = await _backend.heal_self_network_alias(PROXY_NETWORK)
        if healed:
            logger.warning(
                "startup: repaired own %r alias on %r", healed, PROXY_NETWORK
            )
    except Exception:
        logger.exception("startup: self network-alias heal failed")

    # -- Registry checker ------------------------------------------------
    raw_http_client = httpx.AsyncClient(timeout=10.0)
    http_client = wrap_retry_client(raw_http_client)
    registry_checker = RegistryChecker(
        http_client,
        ttl_seconds=_config.registry_check_ttl,
        # Share the pull path's credential so private GHCR packages resolve a
        # digest instead of reporting "unknown" forever.
        ghcr_credentials=getattr(_backend, "ghcr_credentials", None),
    )
    app.state.registry_checker = registry_checker
    _http_client = http_client
    _raw_http_client = raw_http_client
    app.state.http_client = http_client

    bg_task = None
    if _config.registry_check_interval > 0:
        bg_task = asyncio.create_task(
            _registry_check_loop(
                _store,
                registry_checker,
                _backend,
                _config.registry_check_interval,
            )
        )
    app.state._bg_task = bg_task

    # -- Claude auth credential refresh ----------------------------------
    claude_auth_task = None
    if _config.claude_auth_refresh_interval > 0:
        claude_auth_task = asyncio.create_task(
            _claude_auth_refresh_loop(
                _backend,
                _config.claude_auth_refresh_interval,
            )
        )
    app.state._claude_auth_task = claude_auth_task

    logger.info(
        "lifecycle server starting — store=%s backend=%s",
        type(_store).__name__,
        type(_backend).__name__,
    )


async def _seed_component_registry(
    store: ServiceStore,
    component_config_store: ComponentConfigStore,
    registry: ComponentRegistry,
    virtual_components: list[VirtualComponentEntry],
) -> None:
    """Merge persisted component configs into the in-memory registry and
    ServiceStore, then seed any virtual (non-Docker) components not yet
    registered.

    Virtual components are never Docker containers, so they must never get
    a ``ServiceRecord`` — that would surface them as permanently
    "unknown"-status rows in the dashboard. Any ``ServiceRecord`` that
    already exists for one (e.g. leaked in by a previous restart before
    this guard existed) is deleted here so the fix self-heals. Configs
    persisted before ``is_virtual`` existed are backfilled by matching
    against the current ``virtual_components`` ids.
    """
    virtual_ids = {ventry.id for ventry in virtual_components}
    for dyn_config in component_config_store.all():
        if dyn_config.id in virtual_ids and not dyn_config.is_virtual:
            dyn_config = dyn_config.model_copy(update={"is_virtual": True})
            component_config_store.register(dyn_config)
        registry.register(dyn_config)
        if dyn_config.is_virtual:
            await store.delete(dyn_config.id)
            continue
        existing = await store.get(dyn_config.id)
        if existing is None:
            await store.put(
                ServiceRecord(
                    name=dyn_config.id,
                    container_name=dyn_config.container_name,
                    image=dyn_config.image,
                )
            )
        elif dyn_config.image and existing.image != dyn_config.image:
            # The component config is the source of truth for the tracked
            # image; a stale record (e.g. ``:latest`` after the publish
            # pipeline moved to ``:main``) would otherwise win forever.
            logger.info(
                "Syncing image for '%s' from component config: %s -> %s",
                dyn_config.id,
                existing.image,
                dyn_config.image,
            )
            existing.image = dyn_config.image
            await store.put(existing)
        # Seed sibling records
        for sib in dyn_config.siblings:
            sib_name = f"{dyn_config.id}-{sib.service_key}"
            existing_sib = await store.get(sib_name)
            if existing_sib is None:
                await store.put(
                    ServiceRecord(
                        name=sib_name,
                        container_name=sib.container_name,
                        image=sib.image,
                        component_id=dyn_config.id,
                    )
                )
        logger.info("Loaded dynamic component config for '%s'", dyn_config.id)

    # -- Seed virtual (non-Docker) components from config --------------------
    for ventry in virtual_components:
        if component_config_store.get(ventry.id) is not None:
            continue  # already registered; don't overwrite
        virtual_cfg = ComponentConfig(
            id=ventry.id,
            image="",
            container_name=ventry.id,
            is_virtual=True,
            allow_chat_access=True,
            chat_base_url=ventry.chat_base_url or None,
            chat_skill_endpoint=ventry.chat_skill_endpoint,
            chat_skill=ventry.chat_skill,
            auth_type=ventry.auth_type,
            auth_header_name=ventry.auth_header_name,
        )
        component_config_store.register(virtual_cfg)
        registry.register(virtual_cfg)
        logger.info("Seeded virtual component '%s'", ventry.id)

    if virtual_components:
        logger.info(
            "Virtual components seeded into the chat-agent roster. "
            "The chat agent must be restarted to pick up the "
            "updated roster (POST /chat/services/chat/restart)."
        )


# ---------------------------------------------------------------------------
# Central-deploy own config schema seeding
# ---------------------------------------------------------------------------


_CENTRAL_DEPLOY_CONFIG_SCHEMA: dict[str, object] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "langfuse_projects": {
            "type": "object",
            "description": (
                "Per-project Langfuse credentials.  Maps a project name to its "
                "Langfuse public and secret keys.  Operator-configured entries "
                "override auto-discovered credentials from onboarded services."
            ),
            "additionalProperties": {
                "type": "object",
                "properties": {
                    "public_key": {
                        "type": "string",
                        "description": "Langfuse public key for the project.",
                    },
                    "secret_key": {
                        "type": "string",
                        "format": "password",
                        "writeOnly": True,
                        "description": "Langfuse secret key for the project.",
                    },
                },
                "required": ["public_key", "secret_key"],
                "additionalProperties": False,
            },
        },
    },
}


async def _seed_central_deploy_config_schema(
    config_yaml_store: ConfigYamlStore,
    auto_langfuse: dict[str, LangfuseProjectCreds],
    config: LifecycleConfig,
) -> None:
    """Seed central-deploy's own config schema.

    Only the schema is stored. The values behind it are derived from this
    process's own settings plus what auto-discovery found, so
    ``GET /services/central-deploy/config`` computes them on request via
    :func:`build_central_deploy_langfuse_config` rather than reading a
    persisted copy — which also keeps the secret values out of the store
    file on disk.
    """
    # Seed template once (idempotent — doesn't overwrite operator edits).
    existing_template = await config_yaml_store.get_template("central-deploy")
    if existing_template is None:
        await config_yaml_store.save_template(
            "central-deploy", dict(_CENTRAL_DEPLOY_CONFIG_SCHEMA)
        )
        logger.info("Seeded central-deploy config schema (langfuse_projects)")


async def _init_component_registry(app: FastAPI) -> None:
    """Load persisted component configs into the in-memory registry, seed
    sibling service records, and start the volume-audit and caretaker
    subsystems.

    Attaches ``registry``, ``component_config_store``,
    ``volume_audit_scheduler``, ``caretaker_scheduler``, and the
    background-task handles (``_caretaker_task``, ``_volume_audit_task``)
    to ``app.state``.  Sets the module-level ``_volume_audit_scheduler``
    global.
    """
    global _volume_audit_scheduler
    assert _config is not None
    assert _store is not None
    assert _backend is not None
    assert _http_client is not None

    # -- Component registry (in-memory, populated from persisted store) ------
    registry = ComponentRegistry([])
    app.state.registry = registry

    # -- Dynamic component config store ------------------------------------
    store_path: Path = _config.effective_component_config_store_path
    component_config_store = ComponentConfigStore(store_path)
    app.state.component_config_store = component_config_store
    # Multi-host routing needs the store to resolve each component's host;
    # until now the backend routed everything to the local daemon.
    if isinstance(app.state.backend, MultiHostBackend):
        app.state.backend.bind_store(component_config_store)

    # -- Retire the legacy caretaker auto-update settings --------------------
    # Map any persisted caretaker_auto_update / caretaker_self_update_enabled
    # values onto the unified per-component auto_update_enabled flag and scrub
    # the legacy keys from the persisted files, so they are never silently
    # ignored. The returned operator value (caretaker_self_update_enabled) is
    # applied to the central-deploy component below — the plane's own self-update
    # is governed exactly like any other component.
    try:
        import robotsix_config

        _resolved = robotsix_config.resolve_config_path()
        config_path: Path | None = _resolved if isinstance(_resolved, Path) else None
    except Exception:
        logger.warning(
            "auto-update migration: could not resolve config.json path - "
            "legacy caretaker_self_update_enabled in config.json will not be "
            "migrated (relying on the settings store only)",
            exc_info=True,
        )
        config_path = None
    legacy_self_update = migrate_legacy_auto_update_settings(
        store_path,
        _config.effective_system_settings_path,
        config_path,
    )

    await _seed_component_registry(
        _store, component_config_store, registry, _config.virtual_components
    )

    # -- Auto-discovered Langfuse project aliases ----------------------------
    # Reconcile Langfuse credentials from services with allow_chat_access or
    # chat_agent_mutatable enabled.  This runs once at startup; subsequent
    # toggles trigger reconciliation at the toggle site.
    from .._langfuse_config import _reconcile_auto_langfuse_projects

    try:
        auto_langfuse = await _reconcile_auto_langfuse_projects(
            component_config_store, app.state.backend
        )
    except Exception:
        logger.warning(
            "Startup Langfuse auto-discovery failed — "
            "auto-projects will be empty until the next toggle",
            exc_info=True,
        )
        auto_langfuse = {}
    app.state.auto_langfuse_projects = auto_langfuse
    if auto_langfuse:
        logger.info(
            "Auto-discovered %d Langfuse project(s) from chat-accessible services: %s",
            len(auto_langfuse),
            ", ".join(sorted(auto_langfuse)),
        )
    else:
        logger.debug("No auto-discovered Langfuse projects on startup")

    # -- Deploy-credential provisioning ---------------------------------------
    # Removed: the deploy-plane API key was the component-level auth
    # credential, deleted along with component-level auth.  The fleet edge
    # (Traefik + tinyauth) is the only auth gate, and any existing
    # ``central_deploy.api_token`` values in component configs are inert.

    # -- Seed central-deploy's own config schema -----------------------------
    # So GET /services/central-deploy/config returns the langfuse_projects
    # field that was previously an unmanaged side store.  Auto-discovered
    # and operator-configured projects are merged into the current values.
    await _seed_central_deploy_config_schema(
        app.state.config_yaml_store, auto_langfuse, _config
    )

    # -- Self-managed central-deploy service ---------------------------------
    # Register central-deploy itself so it appears in GET /services and the
    # chat agent can restart/update it through the allowlisted chat endpoints.
    # The legacy caretaker_self_update_enabled operator value (if any) is
    # applied to the central-deploy component's auto_update_enabled so an
    # operator who disabled self-update stays disabled after the migration.
    central_deploy_cfg = component_config_store.get("central-deploy")
    if central_deploy_cfg is None:
        try:
            self_info = await _backend.inspect_self()
        except NotImplementedError:
            self_info = None
        if self_info is not None:
            central_deploy_cfg = ComponentConfig(
                id="central-deploy",
                image=self_info.image_ref,
                container_name=self_info.container_name,
                chat_agent_mutatable=True,
                is_virtual=False,
                allow_chat_access=False,
                auto_update_enabled=(
                    legacy_self_update if legacy_self_update is not None else True
                ),
            )
            component_config_store.register(central_deploy_cfg)
            registry.register(central_deploy_cfg)
            existing = await _store.get("central-deploy")
            if existing is None:
                await _store.put(
                    ServiceRecord(
                        name="central-deploy",
                        container_name=self_info.container_name,
                        image=self_info.image_ref,
                    )
                )
            logger.info("Registered self-managed 'central-deploy' service")
    elif legacy_self_update is not None and (
        central_deploy_cfg.auto_update_enabled != legacy_self_update
    ):
        component_config_store.register(
            central_deploy_cfg.model_copy(
                update={"auto_update_enabled": legacy_self_update}
            )
        )
        logger.info(
            "central-deploy auto_update_enabled set to %s from migrated "
            "caretaker_self_update_enabled",
            legacy_self_update,
        )

    # --- Volume audit subsystem ---
    # Sweep helper containers orphaned by the previous server process (a
    # self-update replaces the container while its du helpers run; their
    # finally-remove dies with the process) BEFORE new scans start.
    try:
        await _backend.remove_stale_helpers()
    except Exception as exc:  # noqa: BLE001
        logger.warning("stale-helper sweep at startup failed: %s", exc)

    _volume_audit_task: asyncio.Task[Any] | None = None
    if _config.volume_audit_enabled:
        _volume_audit_scheduler = VolumeAuditScheduler(
            _config, _backend, component_config_store
        )
        app.state.volume_audit_scheduler = _volume_audit_scheduler
        _volume_audit_task = asyncio.create_task(
            _volume_audit_scheduler.loop(_config.volume_audit_interval_seconds)
        )
    else:
        _volume_audit_scheduler = None
        app.state.volume_audit_scheduler = None
    app.state._volume_audit_task = _volume_audit_task

    # --- Caretaker subsystem ---
    caretaker_scheduler = CaretakerScheduler(
        config=_config,
        backend=_backend,
        registry=registry,
        service_store=_store,
        component_config_store=component_config_store,
        volume_audit_scheduler=_volume_audit_scheduler,
        settings_store=app.state.settings_store,
        http_client=_http_client,
        deploy_history_store=app.state.deploy_history_store,
        env_store=app.state.env_store,
    )
    app.state.caretaker_scheduler = caretaker_scheduler

    initial_settings = await app.state.settings_store.get()
    _caretaker_task = asyncio.create_task(caretaker_scheduler.loop())
    app.state._caretaker_task = _caretaker_task

    if not initial_settings.caretaker_enabled:  # noqa: SIM102
        # Caretaker disabled at startup: start the standalone volume audit
        # loop if configured. When caretaker is hot-enabled later the
        # volume-audit loop continues — double-scan on phase_volumes is
        # acceptable for this ticket.
        if _config.volume_audit_enabled and _volume_audit_task is None:
            assert _volume_audit_scheduler is not None
            _volume_audit_task = asyncio.create_task(
                _volume_audit_scheduler.loop(_config.volume_audit_interval_seconds)
            )
            app.state._volume_audit_task = _volume_audit_task


async def _teardown(app: FastAPI) -> None:
    """Cancel background tasks and close the shared HTTP client.

    Reads task references from ``app.state`` (``_caretaker_task``,
    ``_volume_audit_task``, ``_bg_task``) that were stored during
    initialisation.
    """
    assert _http_client is not None
    _caretaker_task: asyncio.Task[Any] = app.state._caretaker_task
    _caretaker_task.cancel()
    with suppress(asyncio.CancelledError):
        _ = await _caretaker_task

    _volume_audit_task: asyncio.Task[Any] | None = app.state._volume_audit_task
    if _volume_audit_task and not _volume_audit_task.done():
        _volume_audit_task.cancel()
        with suppress(asyncio.CancelledError):
            _ = await _volume_audit_task

    bg_task: asyncio.Task[Any] | None = app.state._bg_task
    if bg_task:
        bg_task.cancel()
        await asyncio.gather(bg_task, return_exceptions=True)

    claude_auth_task: asyncio.Task[Any] | None = getattr(
        app.state, "_claude_auth_task", None
    )
    if claude_auth_task:
        claude_auth_task.cancel()
        await asyncio.gather(claude_auth_task, return_exceptions=True)

    assert _raw_http_client is not None
    await _raw_http_client.aclose()


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """FastAPI lifespan hook: run startup initialization (config, settings, component registry, background tasks) in sequence, then tear down cleanly on shutdown."""
    await _init_config(app)
    await _init_settings(app)
    await _init_background_tasks(app)
    await _init_component_registry(app)
    yield
    await _teardown(app)
