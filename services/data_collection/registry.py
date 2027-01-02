"""Static, code-defined registry of data pipelines and maintenance tasks.

The registry is the single source of truth the dispatcher and facade iterate.
It carries only scheduling and orchestration metadata — no behavior. Progress
normalization lives with each pipeline's own ``status()`` (see the design doc
§2.4), so this module deliberately holds no callables and imports no pipeline
services, keeping it a pure, cheaply-importable data table.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from services import feature_activation

_ID_PATTERN = re.compile(r"^[a-z][a-z0-9_]{1,31}$")

# Contention groups (pipelines sharing one must not run concurrently).
_COST_MANAGEMENT = "cost_management"

COLLECTION = "collection"
MAINTENANCE = "maintenance"


@dataclass(frozen=True)
class PipelineDescriptor:
    id: str
    label: str
    refresh_orchestrator: str
    flush_orchestrator: str | None
    scope: str
    contention_group: str | None
    priority: int
    default_frequency_seconds: int
    default_anchor_seconds: int
    default_enabled: bool
    supports_flush: bool
    can_disable: bool
    required_by_features: tuple[str, ...] | None = None
    operation_gate_key: str | None = None
    # ID of the pipeline whose end starts this one. The schedule of this one is then a backup.
    depends_on: str | None = None
    # Collects from the enabled billing sources. Its top-level flush targets are source IDs.
    uses_billing_sources: bool = False
    # Flush accepts a selection of the targets listed by the pipeline, instead of everything.
    supports_flush_targets: bool = False
    kind: str = COLLECTION
    description: str = ""

    def __post_init__(self) -> None:
        if not _ID_PATTERN.match(self.id):
            raise ValueError(f"Invalid pipeline id {self.id!r}")
        if self.operation_gate_key is not None and not _ID_PATTERN.fullmatch(self.operation_gate_key):
            raise ValueError(f"Invalid operation gate key {self.operation_gate_key!r}")
        if self.supports_flush and not self.flush_orchestrator:
            raise ValueError(f"Pipeline {self.id!r} supports flush but has no flush orchestrator")
        if self.supports_flush_targets and not self.supports_flush:
            raise ValueError(f"Pipeline {self.id!r} has flush targets but does not support flush")
        unknown_features = set(self.required_by_features or ()).difference(feature_activation.ids())
        if unknown_features:
            raise ValueError(
                f"Pipeline {self.id!r} requires unknown features {sorted(unknown_features)!r}"
            )


def _maintenance(
    id: str, label: str, description: str, *, priority: int, frequency_seconds: int, anchor_seconds: int = 0,
) -> PipelineDescriptor:
    """A task of ``services.maintenance``: always on, one shared orchestrator, no data of its own."""
    return PipelineDescriptor(
        id=id,
        label=label,
        refresh_orchestrator="maintenance_orchestrator",
        flush_orchestrator=None,
        scope=id,
        contention_group=None,
        priority=priority,
        default_frequency_seconds=frequency_seconds,
        default_anchor_seconds=anchor_seconds,
        default_enabled=True,
        supports_flush=False,
        can_disable=False,
        kind=MAINTENANCE,
        description=description,
    )


# Priority orders dispatch within a tick (lower runs first). Subscription
# Reference is lowest so its App Scope snapshot warms before scope-dependent
# pipelines.
_DESCRIPTORS: tuple[PipelineDescriptor, ...] = (
    PipelineDescriptor(
        id="subscription_reference",
        label="Subscription reference",
        refresh_orchestrator="subscription_reference_refresh_orchestrator",
        flush_orchestrator=None,
        scope="subscription_reference",
        contention_group=None,
        priority=10,
        default_frequency_seconds=900,
        default_anchor_seconds=0,
        default_enabled=True,
        supports_flush=False,
        can_disable=False,
    ),
    PipelineDescriptor(
        id="location_reference",
        label="Location reference",
        refresh_orchestrator="location_reference_refresh_orchestrator",
        flush_orchestrator=None,
        scope="location_reference",
        contention_group=None,
        priority=20,
        default_frequency_seconds=86400,
        default_anchor_seconds=18900,  # 05:15 UTC
        default_enabled=True,
        supports_flush=False,
        can_disable=True,
    ),
    PipelineDescriptor(
        id="compute_skus",
        label="Compute SKUs",
        refresh_orchestrator="compute_skus_refresh_orchestrator",
        flush_orchestrator="compute_skus_flush_orchestrator",
        scope="compute_skus",
        contention_group=None,
        priority=30,
        default_frequency_seconds=86400,
        default_anchor_seconds=19800,  # 05:30 UTC
        default_enabled=True,
        supports_flush=True,
        can_disable=True,
    ),
    PipelineDescriptor(
        id="subscription_context",
        label="Business context",
        refresh_orchestrator="subscription_context_refresh_orchestrator",
        flush_orchestrator="subscription_context_flush_orchestrator",
        scope="subscription_context",
        contention_group=None,
        priority=40,
        default_frequency_seconds=900,
        default_anchor_seconds=0,
        default_enabled=True,
        supports_flush=True,
        can_disable=True,
    ),
    PipelineDescriptor(
        id="cr_usage",
        label="CR usage",
        refresh_orchestrator="cr_usage_refresh_orchestrator",
        flush_orchestrator="cr_usage_flush_orchestrator",
        scope="cr_usage",
        contention_group=_COST_MANAGEMENT,
        priority=50,
        default_frequency_seconds=86400,
        default_anchor_seconds=23400,  # 06:30 UTC
        default_enabled=True,
        supports_flush=True,
        can_disable=True,
    ),
    PipelineDescriptor(
        id="cost_details",
        label="Cost details",
        refresh_orchestrator="cost_details_refresh_orchestrator",
        flush_orchestrator="cost_details_flush_orchestrator",
        scope="cost_details",
        contention_group=_COST_MANAGEMENT,
        priority=57,
        default_frequency_seconds=86400,
        default_anchor_seconds=25200,  # 07:00 UTC
        default_enabled=True,
        supports_flush=True,
        can_disable=True,
        operation_gate_key="cost_details",
        uses_billing_sources=True,
        supports_flush_targets=True,
    ),
    PipelineDescriptor(
        id="cost_details_projection",
        label="Cost details projection",
        refresh_orchestrator="cost_details_projection_refresh_orchestrator",
        flush_orchestrator="cost_details_projection_flush_orchestrator",
        scope="cost_details_projection",
        contention_group=None,
        priority=58,
        default_frequency_seconds=3600,
        default_anchor_seconds=0,
        default_enabled=True,
        supports_flush=True,
        can_disable=True,
        operation_gate_key="cost_details",
        depends_on="cost_details",
    ),
    PipelineDescriptor(
        id="price_sheet",
        label="Price sheet",
        refresh_orchestrator="price_sheet_refresh_orchestrator",
        flush_orchestrator="price_sheet_flush_orchestrator",
        scope="price_sheet",
        contention_group=_COST_MANAGEMENT,
        priority=59,
        default_frequency_seconds=86400,
        default_anchor_seconds=27000,  # 07:30 UTC
        default_enabled=True,
        supports_flush=True,
        can_disable=True,
        operation_gate_key="price_sheet",
        uses_billing_sources=True,
        supports_flush_targets=True,
        description="Checked daily, downloaded once a month.",
    ),
    PipelineDescriptor(
        id="price_sheet_projection",
        label="Price sheet projection",
        refresh_orchestrator="price_sheet_projection_refresh_orchestrator",
        flush_orchestrator="price_sheet_projection_flush_orchestrator",
        scope="price_sheet_projection",
        contention_group=None,
        priority=61,
        default_frequency_seconds=3600,
        default_anchor_seconds=0,
        default_enabled=True,
        supports_flush=True,
        can_disable=True,
        operation_gate_key="price_sheet",
        depends_on="price_sheet",
    ),
    PipelineDescriptor(
        id="vm_meters",
        label="VM meters",
        refresh_orchestrator="vm_meters_refresh_orchestrator",
        flush_orchestrator="vm_meters_flush_orchestrator",
        scope="vm_meters",
        contention_group=None,
        priority=62,
        default_frequency_seconds=86400,
        default_anchor_seconds=28800,  # 08:00 UTC
        default_enabled=True,
        supports_flush=True,
        can_disable=True,
        description="Checked daily, read again after a week.",
    ),
    PipelineDescriptor(
        id="activity_log",
        label="Activity log",
        refresh_orchestrator="activity_log_refresh_orchestrator",
        flush_orchestrator="activity_log_flush_orchestrator",
        scope="activity_log",
        contention_group=None,
        priority=60,
        default_frequency_seconds=3600,
        default_anchor_seconds=0,
        default_enabled=True,
        supports_flush=True,
        can_disable=True,
        required_by_features=(feature_activation.ALLOCATION_EVENTS,),
    ),
    PipelineDescriptor(
        id="zone_mapping",
        label="Zone mapping",
        refresh_orchestrator="zone_mapping_refresh_orchestrator",
        flush_orchestrator="zone_mapping_flush_orchestrator",
        scope="zone_mapping",
        contention_group=None,
        priority=90,
        default_frequency_seconds=86400,
        default_anchor_seconds=20700,  # 05:45 UTC
        default_enabled=True,
        supports_flush=True,
        can_disable=True,
    ),
    _maintenance(
        "expired_plans", "Expired capacity plans", "Deletes capacity reservation plans older than 24 hours.",
        priority=200, frequency_seconds=3600,
    ),
    _maintenance(
        "run_history", "Old run history", "Deletes the history of old runs and their background jobs.",
        priority=210, frequency_seconds=86400, anchor_seconds=10800,  # 03:00 UTC
    ),
)


def _index(descriptors: tuple[PipelineDescriptor, ...]) -> dict[str, PipelineDescriptor]:
    by_id = {descriptor.id: descriptor for descriptor in descriptors}
    for descriptor in descriptors:
        if descriptor.depends_on is None:
            continue
        parent = by_id.get(descriptor.depends_on)
        if parent is None:
            raise ValueError(f"Pipeline {descriptor.id!r} depends on unknown pipeline {descriptor.depends_on!r}")
        # One level only, which also makes loops impossible.
        if parent.depends_on is not None:
            raise ValueError(f"Pipeline {descriptor.id!r} depends on {parent.id!r}, which is a dependent itself")
    return by_id


_BY_ID: dict[str, PipelineDescriptor] = _index(_DESCRIPTORS)


def all_descriptors() -> tuple[PipelineDescriptor, ...]:
    """Every registered pipeline, in dispatch priority order (lowest first)."""
    return tuple(sorted(_DESCRIPTORS, key=lambda descriptor: descriptor.priority))


def try_get(pipeline_id: str) -> PipelineDescriptor | None:
    return _BY_ID.get(pipeline_id)


def get(pipeline_id: str) -> PipelineDescriptor:
    """Return the descriptor for ``pipeline_id`` or raise ``KeyError`` if unknown."""
    try:
        return _BY_ID[pipeline_id]
    except KeyError:
        raise KeyError(f"Unknown pipeline {pipeline_id!r}") from None


def ids() -> tuple[str, ...]:
    return tuple(descriptor.id for descriptor in all_descriptors())
