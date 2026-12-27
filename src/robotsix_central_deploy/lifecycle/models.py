"""Service model, state machine, and API schemas for the lifecycle server."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field

# ---------------------------------------------------------------------------
# Shared enumerations
# ---------------------------------------------------------------------------


class ServiceState(str, Enum):
    """The seven lifecycle states a managed service can be in."""

    STOPPED = "stopped"
    STARTING = "starting"
    RUNNING = "running"
    STOPPING = "stopping"
    RESTARTING = "restarting"
    FAILED = "failed"
    UNKNOWN = "unknown"


class HealthStatus(str, Enum):
    """Container health status — mirrors Docker health-check states."""

    HEALTHY = "healthy"
    UNHEALTHY = "unhealthy"
    STARTING = "starting"
    UNKNOWN = "unknown"


class UpdateState(str, Enum):
    """Image-update availability derived from registry polling."""

    UNKNOWN = "unknown"
    UP_TO_DATE = "up-to-date"
    UPDATE_AVAILABLE = "update-available"
    AUTH_ERROR = "auth-error"


class StoreBackend(str, Enum):
    """Persistence backend for the lifecycle service store."""

    MEMORY = "memory"
    FILE = "file"


class ExecutionBackendType(str, Enum):
    """Execution backend for container lifecycle operations."""

    DOCKER_SDK = "docker_sdk"
    DOCKER = "docker"
    NOOP = "noop"


class VolumeEntryType(str, Enum):
    """Filesystem entry type returned by volume directory listing."""

    FILE = "file"
    DIR = "dir"


class ActionType(str, Enum):
    """Action type for start / stop / restart / rollback requests."""

    START = "start"
    STOP = "stop"
    RESTART = "restart"
    ROLLBACK = "rollback"


class DeploySource(str, Enum):
    """Source of a deploy: manual operator action, caretaker auto-update, or rollback."""

    MANUAL = "manual"
    CARETAKER = "caretaker"
    ROLLBACK = "rollback"


class OnboardJobPhase(str, Enum):
    """Phases of a background onboard deploy job."""

    WRITING_CONFIG = "writing_config"
    DEPLOYING_PRIMARY = "deploying_primary"
    WAITING_HEALTH = "waiting_health"
    DEPLOYING_SIBLINGS = "deploying_siblings"
    DONE = "done"
    FAILED = "failed"


class DeployJobPhase(str, Enum):
    """Phases of a background deploy job."""

    DEPLOYING = "deploying"
    WAITING_HEALTH = "waiting_health"
    DEPLOYING_SIBLINGS = "deploying_siblings"
    VERIFYING = "verifying"
    DONE = "done"
    FAILED = "failed"


#: Allowed transitions: state → set of reachable next states.
TRANSITIONS: dict[ServiceState, set[ServiceState]] = {
    ServiceState.STOPPED: {ServiceState.STARTING},
    ServiceState.STARTING: {ServiceState.RUNNING, ServiceState.FAILED},
    ServiceState.RUNNING: {ServiceState.STOPPING, ServiceState.RESTARTING},
    ServiceState.STOPPING: {ServiceState.STOPPED, ServiceState.FAILED},
    ServiceState.RESTARTING: {ServiceState.STOPPING},
    ServiceState.FAILED: {ServiceState.STARTING},
    ServiceState.UNKNOWN: {ServiceState.STARTING, ServiceState.STOPPING},
}


def can_transition(current: ServiceState, target: ServiceState) -> bool:
    """Return *True* if the state machine allows *current → target*."""
    return target in TRANSITIONS.get(current, set())


#: Name of the Docker named volume that holds Claude OAuth credentials.
CLAUDE_AUTH_VOLUME: str = "claude-auth"


# ---------------------------------------------------------------------------
# Domain record (not a Pydantic model — used internally)
# ---------------------------------------------------------------------------


@dataclass
class ComponentInspect:
    """Rich status returned by ``ExecutionBackend.status()``."""

    state: ServiceState
    image_revision: str = ""  # org.opencontainers.image.revision label; empty if absent
    health: str = ""  # HealthStatus value or "" (no health check)
    running_digest: str = (
        ""  # sha256:... from image RepoDigests; empty when unresolvable
    )


@dataclass
class ServiceRecord:
    """Internal representation of a managed service."""

    name: str
    image: str = ""
    state: ServiceState = ServiceState.UNKNOWN
    last_error: str = ""
    updated_at: float = field(default_factory=time.time)
    container_name: str = ""  # Docker container name; if blank, falls back to `name`
    image_revision: str = ""
    health: str = ""
    deployed_image_digest: str = ""  # sha256 digest of the currently running image
    previous_image_digest: str = (
        ""  # sha256 digest of the image before the last deploy (enables rollback)
    )
    update_available: bool = False
    #: Unix seconds when an available update was first deferred by the mill
    #: busy-guard (heavy stages in flight). ``None`` when no update is pending
    #: a busy window. Persisted so a central-deploy restart does not reset the
    #: bounded-defer clock; cleared on deploy or when the update clears.
    update_pending_since: float | None = None
    latest_registry_digest: str = ""
    #: Registry digest of the last auto-update that crash-looped and was rolled
    #: back. While this equals ``latest_registry_digest`` the caretaker will not
    #: re-pull the same known-bad image every pass; it is cleared on the next
    #: successful deploy and effectively reset once the registry publishes a
    #: newer digest (``latest_registry_digest`` no longer matches).
    failed_update_digest: str = ""
    registry_auth_error: bool = (
        False  # True when the last registry check failed due to 401/403
    )
    component_id: str = (
        ""  # non-empty for sibling records; set to primary component name
    )
    repo_id: str = ""

    def to_status(self) -> ServiceStatus:
        if self.registry_auth_error:
            update_state = UpdateState.AUTH_ERROR
        elif not self.deployed_image_digest or not self.latest_registry_digest:
            update_state = UpdateState.UNKNOWN
        elif self.deployed_image_digest == self.latest_registry_digest:
            update_state = UpdateState.UP_TO_DATE
        else:
            update_state = UpdateState.UPDATE_AVAILABLE
        return ServiceStatus(
            name=self.name,
            state=self.state,
            image=self.image,
            last_error=self.last_error or None,
            updated_at=self.updated_at,
            image_revision=self.image_revision,
            health=self.health,
            running_digest=self.deployed_image_digest,
            latest_digest=self.latest_registry_digest,
            update_available=(update_state == UpdateState.UPDATE_AVAILABLE),
            update_state=update_state,
            update_pending_since=self.update_pending_since,
        )

    def to_list_item(self) -> ServiceListItem:
        """Return a compact list-item view of this service record for list/aggregate endpoints.

        Returns:
            The constructed ``ServiceListItem`` carrying name, state, update_available, and
            component_id.
        """
        return ServiceListItem(
            name=self.name,
            state=self.state,
            update_available=self.update_available,
            component_id=self.component_id,
        )


# ---------------------------------------------------------------------------
# API schemas
# ---------------------------------------------------------------------------


class ContainerHealthSummary(BaseModel):
    """Health snapshot for one sibling container."""

    name: str = Field(description='sibling service name (e.g. "mail-ingester")')
    health: str = Field("", description='HealthStatus value or "" (no healthcheck)')
    state: ServiceState = ServiceState.UNKNOWN


class SiblingUpdateSummary(BaseModel):
    """Per-sibling update-state snapshot so the UI can aggregate the group badge."""

    name: str
    update_state: UpdateState = UpdateState.UNKNOWN


class ServiceStatus(BaseModel):
    """Full status returned by ``GET /services/{name}``."""

    name: str
    state: ServiceState
    image: str = ""
    image_revision: str = ""
    health: str = ""
    last_error: str | None = None
    updated_at: float = Field(default_factory=time.time)
    update_available: bool = False
    running_digest: str = Field(
        "", description="deployed_image_digest short-form (full sha256)"
    )
    latest_digest: str = Field("", description="last known registry manifest digest")
    update_state: UpdateState = UpdateState.UNKNOWN
    update_pending_since: float | None = Field(
        None,
        description=(
            "Unix seconds when an available update was first deferred by the "
            "mill busy-guard (heavy stages in flight); null when no update is "
            "waiting on a busy window. Lets chat/monitor see how long a deploy "
            "has been pending without reading caretaker logs."
        ),
    )
    sibling_health: list[ContainerHealthSummary] = []
    sibling_update_states: list[SiblingUpdateSummary] = []
    overall_health: str = Field("", description='rollup: HealthStatus value or ""')


class ServiceListItem(BaseModel):
    """Summary entry returned by ``GET /services``."""

    name: str
    state: ServiceState
    update_available: bool = False
    component_id: str = Field(
        "", description="non-empty for sibling records; equals the primary service name"
    )


class ServiceListResponse(BaseModel):
    """Wrapper for the service list endpoint."""

    services: list[ServiceListItem]


class ActionResponse(BaseModel):
    """Generic response for start / stop / restart requests."""

    name: str
    action: ActionType
    previous_state: ServiceState
    current_state: ServiceState
    detail: str = ""


class ErrorDetail(BaseModel):
    """Structured error response body."""

    error: str
    detail: Any = ""


class ServiceHealthResponse(BaseModel):
    """Response for ``GET /services/{name}/health``."""

    name: str
    health: str = Field(description="HealthStatus value")


# ---------------------------------------------------------------------------
# Deploy / rollback schemas
# ---------------------------------------------------------------------------


@dataclass
class DeployOutcome:
    """Result of a ``deploy()`` call on the execution backend."""

    deployed_digest: str  # sha256 digest of the newly pulled/started image
    previous_digest: str  # sha256 digest of the image that was running before
    state: ServiceState
    warnings: list[str] = field(default_factory=list)


@dataclass
class RollbackOutcome:
    """Result of a ``rollback()`` call on the execution backend."""

    deployed_digest: str  # sha256 digest of the image now running (the prior digest)
    state: ServiceState
    warnings: list[str] = field(default_factory=list)


class DeployHealthError(RuntimeError):
    """A deploy that recreated the container but then failed its health wait.

    The replacement container is already running the *new* image, so the
    record must be updated to reflect what is actually deployed
    (``deployed_digest``) and the image it replaced (``previous_digest``) —
    otherwise a later rollback targets a stale, possibly-pruned digest
    (the 2026-10-12 linkedin incident).
    """

    def __init__(
        self, message: str, *, deployed_digest: str, previous_digest: str
    ) -> None:
        super().__init__(message)
        self.deployed_digest = deployed_digest
        self.previous_digest = previous_digest


class DeployRequest(BaseModel):
    """Optional overrides for a deploy request."""

    image: str | None = Field(
        None, description="override image ref; if None, uses ComponentConfig.image"
    )
    target_disk: str = Field(
        default="",
        description=(
            "Target disk identifier (device path, mount point, or label) "
            "for volume placement. Overrides ComponentConfig.target_disk "
            "for this deploy. Empty means use the stored value."
        ),
    )
    force: bool = Field(
        default=False,
        description=(
            "Deploy even when the target is the mill component and it has "
            "heavy agent stages (implement/ci_fix/refine) in flight. "
            "Without this, such a deploy is refused with 409 because "
            "recreating the mill container aborts hour-scale agent runs."
        ),
    )


class RollbackRequest(BaseModel):
    """Optional body for ``POST /services/{name}/rollback``.

    When *digest* is absent/None the current one-step rollback behaviour
    (swap deployed ↔ previous) is preserved.
    """

    digest: str | None = None


class RollbackResponse(BaseModel):
    """API response for ``POST /services/{name}/rollback``."""

    name: str
    action: ActionType = ActionType.ROLLBACK
    rolled_back_to_digest: str
    current_state: ServiceState
    warnings: list[str] = []


class DeployHistoryEntry(BaseModel):
    """One entry in a component's deploy-history ledger.

    Recorded on every successful deploy (manual, caretaker, or rollback).
    """

    digest: str = Field(description="resolved sha256:... of the deployed image")
    image_ref: str = Field(description="the ref actually deployed (tag or digest pin)")
    timestamp: float = Field(description="unix seconds (time.time())")
    source: DeploySource
    previous_digest: str = Field(
        "", description="sha256 that was running before this deploy"
    )


class DeployHistoryResponse(BaseModel):
    """Response for ``GET /services/{name}/history`` — most-recent-first."""

    name: str
    entries: list[DeployHistoryEntry] = []


# ---------------------------------------------------------------------------
# Disk usage schemas
# ---------------------------------------------------------------------------


class VolumeStat(BaseModel):
    """Size of a single Docker volume (from ``docker system df``)."""

    name: str
    size_bytes: int = 0
    in_use: bool = False


class DockerDfStats(BaseModel):
    """Docker storage breakdown from ``docker system df``.

    ``dangling_images_bytes`` is the total virtual size of ALL untagged
    images including intermediate parent layers.  Only a subset of those
    (leaf dangling images that are not referenced as a parent by any
    other image) are actually prunable — that subset is reported in
    ``dangling_images_reclaimable_bytes``.
    """

    images_size_bytes: int = 0
    dangling_images_bytes: int = 0
    dangling_images_reclaimable_bytes: int = 0
    build_cache_size_bytes: int = 0
    build_cache_reclaimable_bytes: int = 0
    volumes: list[VolumeStat] = []


class PerDiskUsage(BaseModel):
    """Usage for a single mounted data disk."""

    device: str = Field(description='e.g. "/dev/sdb1"')
    mount_point: str = Field(description='e.g. "/mnt/data"')
    fs_type: str = Field("", description='e.g. "ext4"')
    total_bytes: int
    used_bytes: int
    free_bytes: int


class DiskUsageResponse(BaseModel):
    """Host disk usage + Docker storage breakdown.

    ``disks`` lists every mounted data disk individually.
    ``total_bytes`` / ``used_bytes`` / ``free_bytes`` are an aggregate
    across all discovered disks.
    """

    total_bytes: int
    used_bytes: int
    free_bytes: int
    warn_threshold_pct: float
    docker: DockerDfStats
    disks: list[PerDiskUsage] = []


class ReclaimResponse(BaseModel):
    """Result of a build-cache reclaim operation."""

    space_reclaimed_bytes: int


@dataclass
class SelfInspect:
    """What ``ExecutionBackend.inspect_self()`` learns about the server's own container."""

    container_id: str
    container_name: str
    image_ref: str  # e.g. ghcr.io/damien-robotsix/robotsix-central-deploy:main
    running_digest: str = ""  # sha256:... from image RepoDigests; "" when unresolvable
    networks: list[str] = field(default_factory=list)  # attached network names


class SelfUpdateStatus(BaseModel):
    """Response model for ``GET /system/update``."""

    supported: bool
    container_name: str = ""
    image: str = ""
    running_digest: str = ""
    latest_digest: str = ""
    update_available: bool = False


class SelfUpdateTriggered(BaseModel):
    """Response model for ``POST /system/update``."""

    status: str = "update-started"
    updater_container_id: str
