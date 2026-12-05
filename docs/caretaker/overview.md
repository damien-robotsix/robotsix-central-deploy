# Caretaker

The caretaker subsystem (`src/robotsix_central_deploy/caretaker/`) is the
background maintenance agent that runs daily passes over managed components:
health checks, image-update detection and applying, volume auditing, and disk
monitoring. Orchestrated by `CaretakerScheduler`; the lifecycle server exposes
status via `GET /caretaker/status`.

## Architecture

```
CaretakerScheduler.loop()  (scheduler.py)
  │
  ├─ 1. Read current settings (caretaker_enabled, caretaker_interval_hours)
  ├─ 2. Sleep caretaker_interval_hours (min 1 hour)
  ├─ 3. run_once():
  │      ├─ phase_update()           — deploy updated images for opted-in components
  │      │   └─ auto-prune dangling images (if image_auto_prune == True)
  │      ├─ phase_health()           — probe all container health states
  │      ├─ phase_restart_watchdog() — detect containers (primary and sibling) showing crash-loop signals: RestartCount growth, restarting state, or non-zero exit code (crash-loop safety net)
  │      ├─ phase_auto_rollback()    — roll a crash-looping component back to its previous image (if caretaker_auto_rollback_enabled == True)
  │      ├─ phase_volumes()          — volume growth scan + orphan detection + disk check
  │      ├─ phase_self_update()      — launch detached self-updater if plane image has update (if central-deploy component's auto_update_enabled == True)
  │      └─ Record findings locally (WARNING log + caretaker_findings.jsonl)
  └─ 4. Loop back to step 1; respect CancelledError for graceful shutdown
```

## Key Modules

- **`models.py`** — Pydantic data types: `FindingKind` (enum of finding
  categories), `CaretakerFinding` (single issue with component, severity,
  title, detail), `CaretakerReport` (aggregate pass result with timing and
  phases run).
- **`scheduler.py`** — `CaretakerScheduler`: long-running async orchestrator
  that reads settings each iteration, sleeps the configured interval, and
  invokes all three phases via `run_once()`. Exposes `get_status()` for the
  API endpoint. Delegates the deferred-mill / recheck state machine to
  `mill_defer.py`.
- **`mill_defer.py`** — `MillDeferral`: owns the deferred-mill / recheck
  state machine — the deferred-since / last-recheck / attempted-digest
  fields, the bounded busy→drain→force probe, the short-cadence recheck
  deploy, and the sliced wait between full passes.
- **`phases.py`** — Three independent async phase functions:
  `phase_update()` (deploy updated images, auto-prune), `phase_health()`
  (Docker health probe), `phase_volumes()` (volume audit, orphan detection,
  disk threshold check). Each returns `list[CaretakerFinding]`.
- **`mill_client.py`** — `MillClient`: thin async HTTP wrapper for the mill
  component, used ONLY by the onboarding flow (repo registration and the
  one-time port-collision finding) — the periodic caretaker no longer talks
  to the mill.

## Finding Model

A `CaretakerFinding` describes a single issue discovered during a pass:

| Field | Type | Purpose |
| ------- | ------ | --------- |
| `component_id` | `str \| None` | Affected component (or `None` for system-wide) |
| `repo_id` | `str \| None` | Upstream repository identifier (informational) |
| `kind` | `FindingKind` | Category: `UPDATE_APPLIED`, `UPDATE_FAILED`, `SELF_UPDATE_TRIGGERED`, `HEALTH`, `CRASH_LOOP`, `ROLLBACK_APPLIED`, `ROLLBACK_FAILED`, `VOLUME_GROWTH`, `VOLUME_ORPHAN`, `DISK`. Volume measurement failures are reported as findings with zero delta/growth; failed volumes do not abort the scan. |
| `title` | `str` | Short human-readable summary |
| `detail` | `str` | Full description |
| `severity` | `Literal["warning", "error"]` | Severity level |

## Configuration

These are ordinary `LifecycleConfig` fields, set in `config/config.json`. All
seven are also part of the settings overlay, so they can be changed at runtime
through the dashboard's Settings panel or seeded from the self-contract labels
in `deploy/docker-compose.yml` (prefix `robotsix.deploy.settings.*`) — see
[Configuration](../lifecycle/configuration.md#the-three-layers-in-order).
Self-contract changes take effect on the next server restart.

| Field | Type | Default | Description |
| ---------- | ------ | --------- | ------------- |
| `caretaker_enabled` | `bool` | `False` | Master switch for the caretaker loop |
| `caretaker_interval_hours` | `int` | `24` | Hours between passes (minimum 1) |
| `caretaker_mill_max_defer_hours` | `int` | `3` | Hours the mill busy-guard defers an available update before switching to DRAIN (deploy at the first idle poll). Bounds indefinite defer when the mill continuously picks new heavy stages. |
| `caretaker_mill_force_deploy_hours` | `int` | `8` | Hard ceiling: after this many hours pending, the caretaker force-deploys the mill even while heavy stages are in flight. The mill's `implement` retry-as-transient recovers interrupted stages. Must be ≥ `caretaker_mill_max_defer_hours`. |
| `caretaker_mill_recheck_minutes` | `int` | `10` | Minutes between lightweight rechecks of a pending mill update — one deferred as busy by a full pass, or one flagged `update_available` after the last pass. When the mill goes idle the deferred update (pull + recreate + post-deploy verify of the mill only) deploys within this window instead of at the next full pass. The last recheck time is exposed as `last_mill_recheck_at` in `GET /caretaker/status`. |
| `mill_component_id` | `str` | `"mill"` | Component id of the mill (used by onboarding repo registration) |
| `image_auto_prune` | `bool` | `False` | Whether to prune dangling images after successful updates |
| `caretaker_auto_rollback_enabled` | `bool` | `False` | Whether a verified failed deploy (a crash-looping component) is automatically rolled back to its previous image digest. **Destructive** (recreates the running container with a prior image); OFF by default and must be explicitly enabled |
| `disk_warn_pct` | `float` | `10.0` | Percent free disk space that triggers a `DISK` finding |

Additionally, per-component `auto_update_enabled: bool` (default `True`) in
`ComponentConfig` lets individual services opt out of automatic image updates,
surfaced as the per-component auto-update checkbox in the dashboard. The
plane's own self-update is governed by the same flag on the `central-deploy`
component — central-deploy is just one more component with its own checkbox,
with no separate caretaker self-update setting.

!!! note "Migration from `caretaker_self_update_enabled`"
    The former operator-level `caretaker_self_update_enabled` setting has been
    removed. On first startup of a version that includes this change, any
    persisted value is migrated automatically onto the `central-deploy`
    component's `auto_update_enabled` flag and the legacy key is scrubbed from
    the settings store and `config.json`. No operator action is required; the
    plane's self-update now follows the same per-component checkbox as every
    other component.

## API

| Method | Path | Auth | Description |
|--------|------|------|-------------|
| GET | `/caretaker/status` | Yes | Returns `{enabled, last_run_at, last_report, last_mill_recheck_at, mill_deferred_since}` |

## Reporting

The caretaker never files tickets (operator decision, 2026-09-01: it "just
updates the containers"). Every finding is logged at WARNING level and
appended to a local JSONL file (`caretaker_findings.jsonl`, capped at the
most recent 200 entries), where the operator, the fleet monitor, and the
chat agent can read them.
