"""Deferred-mill / recheck state machine for the caretaker scheduler.

Owns the bookkeeping for "is the mill deferred as busy, when did we last
recheck, which digest did we last attempt", the bounded busy→drain→force
probe, the short-cadence recheck deploy between full passes, and the
sliced wait between passes.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from robotsix_http import RetryClient

from ..lifecycle.deploy_lock import get_deploy_lock_info
from .mill_client import MillClient
from .models import CaretakerFinding
from .phases import component_auto_update_enabled, phase_update

if TYPE_CHECKING:
    from ..lifecycle.backends import ExecutionBackend
    from ..lifecycle.models import SelfInspect
    from ..lifecycle.store import ServiceStore
    from ..registry.config_store import ComponentConfigStore
    from ..registry.deploy_history_store import DeployHistoryStore
    from ..registry.env_store import EnvStore
    from ..registry.loader import ComponentRegistry
    from ..registry.settings_store import SystemSettings, SystemSettingsStore

logger = logging.getLogger(__name__)


class MillDeferral:
    """Deferred-mill / recheck state machine extracted from CaretakerScheduler.

    Holds the three state fields (``deferred_since``, ``last_recheck_at``,
    ``attempted_digest``) and the behaviours that act on them: the
    busy-guard marker, the arm-guards for a pending mill update, the
    bounded busy→drain→force probe, the short-cadence recheck deploy, and
    the sliced wait between full passes.

    The collaborator never reaches back into the scheduler: the scheduler
    injects ``resolve_self_identity`` and ``append_local`` as plain
    callables.
    """

    def __init__(
        self,
        *,
        settings_store: SystemSettingsStore,
        store: ServiceStore,
        component_config_store: ComponentConfigStore,
        registry: ComponentRegistry,
        http_client: RetryClient,
        backend: ExecutionBackend,
        deploy_history_store: DeployHistoryStore,
        env_store: EnvStore,
        resolve_self_identity: Callable[
            [], Awaitable[tuple[SelfInspect | None, str, bool]]
        ],
        append_local: Callable[[CaretakerFinding], None],
    ) -> None:
        """Initialise the mill deferral collaborator.

        Args:
            settings_store: System settings (caretaker interval, mill-id, etc.).
            store: Persistent service state store.
            component_config_store: Component configuration store.
            registry: Component registry for service lookups.
            http_client: Shared async HTTP client.
            backend: Execution backend for container actions.
            deploy_history_store: Deployment history store.
            env_store: Environment variable store.
            resolve_self_identity: Scheduler's self-identity resolver, called
                as ``() -> (SelfInspect | None, str, bool)``.
            append_local: Scheduler's local findings appender, called with a
                ``CaretakerFinding``.
        """
        self._settings_store: SystemSettingsStore = settings_store
        self._store: ServiceStore = store
        self._component_config_store: ComponentConfigStore = component_config_store
        self._registry: ComponentRegistry = registry
        self._http_client = http_client
        self._backend: ExecutionBackend = backend
        self._deploy_history_store: DeployHistoryStore = deploy_history_store
        self._env_store: EnvStore = env_store
        self._resolve_self_identity: Callable[
            [], Awaitable[tuple[SelfInspect | None, str, bool]]
        ] = resolve_self_identity
        self._append_local: Callable[[CaretakerFinding], None] = append_local

        #: Wall-clock time (epoch seconds) since which the mill's pending update
        #: has been deferred as busy, or ``None`` when no deferral is
        #: outstanding. While set, the scheduler's loop runs a lightweight
        #: recheck every ``caretaker_mill_recheck_minutes`` so an idle mill
        #: deploys without waiting for the next full pass.
        self.deferred_since: float | None = None
        #: When the last short-cadence mill recheck ran (exposed by get_status).
        self.last_recheck_at: datetime | None = None
        #: Registry digest of the last mill update a pass or recheck tried to
        #: deploy. ``arm_pending_update`` never re-arms for it, so a deploy
        #: that raises (leaving ``update_available`` set) is retried once per
        #: full pass, not every recheck slice.
        self.attempted_digest: str | None = None

    def track_busy(
        self, settings: SystemSettings, busy_components: dict[str, str]
    ) -> None:
        """Start or clear the deferred-mill marker that drives the recheck."""
        mill_id = settings.mill_component_id
        if mill_id and mill_id in busy_components:
            if self.deferred_since is None:
                self.deferred_since = time.time()
        else:
            self.deferred_since = None

    async def note_attempt(self, mill_id: str) -> None:
        """Remember the mill digest a deploy attempt is about to target."""
        record = await self._store.get(mill_id)
        if record is not None and record.update_available:
            self.attempted_digest = record.latest_registry_digest

    async def arm_pending_update(self) -> None:
        """Start a deferral for a mill update that appeared between passes.

        ``track_busy`` only arms the recheck when a full pass saw the mill
        busy. An update the digest-refresh tick flags *after* the pass
        (``record.update_available`` turning true) would otherwise wait for the
        next full pass, so treat it as a deferral that starts now. Skipped
        while a deploy of the mill is already in progress, when the mill has
        auto-update turned off, when the pending digest is one that already
        crash-looped and was rolled back, or when a pass or recheck already
        tried to deploy that digest (a failed deploy retries once per full
        pass, not every recheck slice).
        """
        if self.deferred_since is not None:
            return
        settings = await self._settings_store.get()
        mill_id = settings.mill_component_id
        if not mill_id or not settings.caretaker_enabled:
            return
        record = await self._store.get(mill_id)
        if record is None or not record.update_available:
            return
        config = self._component_config_store.get(mill_id)
        if config is not None and not component_auto_update_enabled(config):
            return
        if (
            self.attempted_digest is not None
            and record.latest_registry_digest == self.attempted_digest
        ):
            return
        if (
            record.failed_update_digest
            and record.latest_registry_digest == record.failed_update_digest
        ):
            return
        if get_deploy_lock_info(mill_id) is not None:
            return
        logger.info(
            "phase_update: mill update pending since last pass — arming recheck"
        )
        self.deferred_since = time.time()

    async def evaluate_busy(self, settings: SystemSettings) -> dict[str, str]:
        """Probe the mill and decide defer / drain / force for its pending update.

        Recreating the mill container mid-implement aborts hour-scale agent
        runs, so a busy mill's update is deferred — but an *indefinite* defer
        never ends when the mill picks a new heavy stage as soon as one
        finishes (#841: the update stalls for hours). This applies a bounded
        wait keyed off the mill record's ``update_pending_since`` (persisted, so
        a central-deploy restart does not reset the clock):

        * mill idle (or unreachable → fail-open): return ``{}`` so phase_update
          deploys now; the pending clock is cleared.
        * pending < ``caretaker_mill_max_defer_hours``: plain defer while heavy
          stages run (mill mapped in the returned busy map).
        * ``max_defer`` .. ``force_deploy``: DRAIN — keep deferring while busy
          but log ``mill drain requested`` so a mill that goes idle deploys at
          the next poll.
        * pending >= ``caretaker_mill_force_deploy_hours``: FORCE — return
          ``{}`` so phase_update deploys over the in-flight stages (the mill's
          implement retry-as-transient recovers them).

        Returns the busy-components map handed to ``phase_update``: the mill id
        maps to a human-readable reason only when its deploy must still wait.
        """
        busy_components: dict[str, str] = {}
        mill_id = settings.mill_component_id
        if not mill_id:
            return busy_components
        mill_url = MillClient.derive_url_from_registry(
            self._registry, self._component_config_store, mill_id
        )
        if mill_url is None:
            return busy_components

        mill_client = MillClient(mill_url, self._http_client)
        busy_reason = await mill_client.active_stage_summary()

        record = await self._store.get(mill_id)
        # Nothing to wait on: no record, or no pending update. Clear a stale
        # clock so the next update starts fresh.
        if record is None or not record.update_available:
            if record is not None and record.update_pending_since is not None:
                record.update_pending_since = None
                await self._store.put(record)
            return busy_components

        if busy_reason is None:
            # Mill idle (or unreachable → fail-open): deploy now, reset clock.
            if record.update_pending_since is not None:
                record.update_pending_since = None
                await self._store.put(record)
            return busy_components

        # Busy with heavy stages AND an update is pending: run the clock.
        now = time.time()
        if record.update_pending_since is None:
            record.update_pending_since = now
            await self._store.put(record)
        pending_hours = (now - record.update_pending_since) / 3600.0

        if pending_hours >= settings.caretaker_mill_force_deploy_hours:
            logger.warning(
                "phase_update: mill force-deploy (pending %.1fh ≥ %dh ceiling) "
                "— %s; deploying over in-flight stages, the mill's "
                "retry-as-transient recovers them",
                pending_hours,
                settings.caretaker_mill_force_deploy_hours,
                busy_reason,
            )
            return busy_components

        if pending_hours >= settings.caretaker_mill_max_defer_hours:
            logger.info(
                "phase_update: mill drain requested (pending %.1fh) — %s",
                pending_hours,
                busy_reason,
            )

        busy_components[mill_id] = busy_reason
        return busy_components

    async def recheck(self) -> list[CaretakerFinding] | None:
        """Re-evaluate a pending mill update outside the full pass.

        Runs while a deferral is outstanding — either set by a full pass that
        found the mill busy, or armed here when the mill record turned
        ``update_available`` after the last pass. Re-probes the mill through
        ``evaluate_busy`` (the bounded max-defer / force-deploy clock is
        unchanged); when it no longer reports the mill busy, runs just the
        mill step of ``phase_update`` (pull + recreate + post-deploy verify).

        Returns the findings of the mill deploy, an empty list when the mill
        is still busy, or ``None`` when no deferral was outstanding.
        """
        await self.arm_pending_update()
        deferred_since = self.deferred_since
        if deferred_since is None:
            return None
        settings = await self._settings_store.get()
        self.last_recheck_at = datetime.now(tz=UTC)
        mill_id = settings.mill_component_id
        if not mill_id or not settings.caretaker_enabled:
            self.deferred_since = None
            return None

        busy_components = await self.evaluate_busy(settings)
        if mill_id in busy_components:
            logger.debug(
                "phase_update: mill still busy on recheck — %s",
                busy_components[mill_id],
            )
            return []

        self.deferred_since = None
        record = await self._store.get(mill_id)
        if record is None or not record.update_available:
            return []
        self.attempted_digest = record.latest_registry_digest

        logger.info(
            "phase_update: mill idle — deploying deferred update (deferred since %s)",
            datetime.fromtimestamp(deferred_since, tz=UTC).isoformat(),
        )
        (
            _self_info,
            self_container_name,
            self_identity_known,
        ) = await self._resolve_self_identity()
        findings = await phase_update(
            self._registry,
            self._store,
            self._backend,
            self._component_config_store,
            self._deploy_history_store,
            self._env_store,
            self_container_name,
            self_identity_known,
            only_components={mill_id},
        )
        for f in findings:
            logger.warning(
                "caretaker finding [%s] %s: %s",
                f.kind.value,
                f.component_id or "host",
                f.title,
            )
            self._append_local(f)
        return findings

    async def sleep_for_next_pass(self, interval: float) -> None:
        """Sleep until the next full pass, rechecking a deferred mill meanwhile.

        Without a configured mill this is a single sleep of *interval*.
        Otherwise the wait is cut into ``caretaker_mill_recheck_minutes``
        slices and ``recheck`` runs after each — it deploys a deferred mill
        that went idle and arms itself for a mill update that appeared after
        the last pass — so an idle mill deploys within one recheck interval
        while the full pass keeps its own cadence.
        """
        deadline = time.monotonic() + interval
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            try:
                settings = await self._settings_store.get()
                if not settings.mill_component_id or not settings.caretaker_enabled:
                    await asyncio.sleep(remaining)
                    return
                recheck_seconds = max(settings.caretaker_mill_recheck_minutes, 1) * 60
            except Exception as exc:  # noqa: BLE001
                logger.error("CaretakerScheduler: failed to read settings: %s", exc)
                recheck_seconds = 60
            await asyncio.sleep(min(remaining, recheck_seconds))
            if time.monotonic() >= deadline:
                return
            try:
                await self.recheck()
            except Exception:
                logger.exception("CaretakerScheduler: mill recheck crashed")
