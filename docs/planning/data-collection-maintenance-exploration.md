# Data Collection maintenance - exploratory design

## Status and scope

Exploratory thinking, deferred and not approved for implementation. This is not
a specification, an active Slice 4 plan or a requirement for concurrent report
reads. The imperative wording, candidate decisions, implementation sequence and
assessment below describe the explored alternative, not current obligations.

Revisit this proposal only when a concrete need emerges for independently
scheduled maintenance, such as a physical-deletion deadline that must hold even
when refresh never runs again. That requirement does not currently exist.
Reassess the recorded choices against that future use case rather than treating
them as permanent policy.

The active, narrower
[intermediate Slice 4](../specs/odcr-capacity-planning.md#intermediate-slice-4-projection-concurrent-reads)
keeps refresh-driven cleanup, adds a retirement grace period and removes
exclusive projection reader leases. It does not add a maintenance operation,
dispatcher settings or a Maintenance table. Acquisition readers remain unchanged.

The explored framework's initial candidate adopters were Cost Details
acquisition and projection; other collectors would opt in only as needed.
This document owns no implemented API, storage or UI contract.
Related contracts:
[Data Collection](../specs/data-collection.md),
[acquisition](../specs/cost-details-collection.md) and
[projection/report](../specs/odcr-capacity-planning.md).

Cost Details datasets and resumable checkpoints are local-only. Recollection
and rebuilding are acceptable: no migration, legacy cursor translation or
backward-compatible Cost Details file reader is required. This does not permit
discarding unrelated collectors' data, scheduler configuration or billing-source
settings. No cleanup, recollection, schedule changes or Azure access is
authorized by retaining this exploration.

## Explored design, not an active requirement

### Three actions, one execution slot

- Refresh acquires/builds, validates and publishes; it records retired objects
  but does not wait for physical reclamation.
- Flush is manual and disruptive: unpublish immediately, fence stale writers
  and start bounded physical deletion without grace periods or reader pins.
  Readers interrupted by flush may fail through their ordinary error path.
  Flush completes only when its selected deletion work is complete, not merely
  when the dataset is hidden. It must not depend on a future maintenance run.
- Maintenance applies lifecycle policy and reclaims eligible data in its own
  observable, resumable run using bounded activities. Its failure cannot change a successful
  refresh outcome or make published data appear unsuccessfully collected.

All three actions use the existing per-pipeline exclusive execution slot.
Both Cost Details pipelines additionally reserve the existing atomic
`cost_details` shared gate for the full operation, including Durable pauses and
continuations. Thus acquisition maintenance cannot overlap a projection build.
Unrelated collectors do not enter a new application-wide maintenance gate.
No new concurrent maintenance lane, reader slots or distributed reader registry.

Preserve acquisition/projection independence: no downstream triggering, schedule
coupling, cascading flush or expansion of existing Usage collectors.

### Generic dispatcher capability

Extend the code-defined registry with an optional maintenance orchestrator,
not duplicate pipeline IDs or behavior callbacks.
Keep lifecycle implementation in each pipeline's services/stores.

Reuse the existing dispatcher timer, common start path, Admin facade, claim
reconciliation, run recording and progress normalization. Add the `maintenance`
action; reject unsupported actions explicitly. Claim before launch, preserve
ownership on ambiguous launches and retain stale-writer/publication fencing.

Maintenance is always automatically scheduled once per day for supporting
pipelines; there is no enable/disable control or configurable maintenance
cadence/anchor. Maintain separate refresh and maintenance dispatch timestamps
and outcome summaries, without adding maintenance settings/revisions to the
scheduler configuration store. Neither maintenance nor flush should
shift the refresh due grid. Maintenance failure/completion must not overwrite
the last refresh result. History already records action; retain one pipeline
identity and one row per root run, with action-aware summaries/history views.

Scheduled maintenance that encounters a busy gate remains due for a later tick.
Use a fixed daily UTC grid anchored at 00:00 UTC, with launch on the first
available dispatcher tick. Missed days do not accumulate catch-up runs. A
manual maintenance dispatch counts as that UTC day's attempt; failures may be
retried manually, otherwise the next scheduled attempt is the next UTC day.
Busy admission does not advance the dispatch marker.
Use fair admission so a frequent refresh does not starve due maintenance.
Once admitted, maintenance holds its claims/shared gate until all work eligible
at its captured run-start cutoff is finished, or the operation fails. There is
no overall time budget or automatic early yield to a writer. Bound individual
activities, checkpoint successful batches and use Durable continuations without
releasing ownership. Large backlogs may delay refresh/flush for that data family;
unrelated collectors and lease-free readers remain independent. Do not advance
the eligibility cutoff continuously and chase newly aged work within one run.
Reuse existing scheduled contention rules for refresh; maintenance does not
consume Cost Management API admission or make billing acquisition calls.

Automatic maintenance is independent of refresh enablement and feature demand.
Feature disablement must not prevent reclamation of retained obsolete data.
Manual maintenance remains available to Admins through Run maintenance.

Proposed HTTP additions:

- `POST /api/data-collection/{pipeline}/maintenance` starts a supported action.
- No maintenance configuration endpoint.
- Add an optional maintenance envelope to list/status; preserve existing
  refresh fields for non-adopters and make the active action explicit.
- Add optional action filtering to root history without changing pipeline IDs.

### Immutable data, lease-free readers and deferred deletion

Keep the current immutable Parquet and manifest model and conditional atomic
publication. Remove exclusive read leases from both Cost Details read paths.
Readers select a coherent published snapshot through their existing public
interfaces and never inspect maintenance status, retired-object catalogs,
physical paths, cleanup cursors or scheduler ownership.

Record factual observation/coverage dates, publication time, retirement time
and format/transform versions. Maintenance evaluates current references and
current policy, with an internal retirement grace period before ordinary
physical reclamation. Age alone never authorizes deleting a referenced object.
Preserve contributions shared by current or still-retained generations.
Apply the same protection when expiring abandoned staging/checkpoints: never
classify reused live contributions as abandoned merely by directory age.

Because publication/build and maintenance are mutually exclusive, no dynamic
build-reference registry is needed for the initial projection builder. Its
captured acquisition inputs are protected for the whole build by the shared
gate. Ordinary non-writer reads rely on immutable storage and retirement grace,
not the writer gate. Reader lifetime limits and grace must be documented;
unbounded successful reads across arbitrary worker suspensions are not promised.

Generation selection races can be retried before yielding data. Once consumption
starts, a read interrupted by physical retirement or flush fails through the
normal error path; discard incomplete results. Do not automatically restart the
whole report, replay a partially consumed stream, silently skip missing shards
or mix generations. No GC-specific recovery or UI message is required.
Corrupt/missing current data remains an explicit error, not an available empty
generation. The 24-hour grace supports ordinary reads, not arbitrary suspended
reader lifetimes; no new reader deadline protocol is introduced.

### Retention policy versus physical lifetime

Use the currently configured retention policy, not expiry dates frozen at file
creation. Retain the existing acquisition calendar policy: current UTC month
plus the configured previous full months; do not introduce a new arbitrary
day-based billing retention policy.

Readers/capture and maintenance use one shared policy calculation, evaluated
with a captured UTC as-of value for each read/run. Logical retention is enforced
behind the reader contract even if maintenance is delayed or failing. Refresh
still uses retention to decide what to acquire; it no longer physically expires
retained history as a side effect of collection.

Maintenance first removes expired coverage from the published catalog through
an atomic update, then retires the removed references. An actual changed served
dataset has a new immutable generation identity. Deleting only obsolete staging
must not change served generation/freshness or imply a refresh occurred.
Newly retired files receive the normal reader grace even if their observations
are old. Grace is based on retirement time, not observation/file-creation age.

Shortening retention changes logical availability without awaiting deletion;
increasing it cannot restore physically deleted history. Existing acquisition
backfill/source-enablement limits remain. Acquisition and projection apply
policy within their own read/lifecycle boundaries; acquisition maintenance does
not trigger projection. Retained metadata and coverage must describe the data
actually eligible to be served, not discarded observations.

Do not delete a mixed-date object containing retained observations. Keep and
filter it, or use already aligned source/month contributions; adding compaction
or a generic storage rewrite engine is out of scope.

### Format compatibility and reset-based upgrades

Use explicit storage/cursor/transform versions. A reader accepts supported
versions or returns a recognizable `refresh_required` reason through its normal
service error/unavailable contract. Ordinary absent data, committed empty data,
incompatible data and corruption remain distinct; incompatibility must not
masquerade as a successful empty report.

The User-scoped Plan adapter and existing error surface need only map this
reason; consumers must not inspect physical schemas or start pipelines.
Projection-only changes require rebuilding projection, not reacquiring valid
inputs. Incompatible acquisition evidence requires recollection followed by a
separately requested projection refresh.

For this local transition, use an explicit operator-controlled reset of both
Cost Details datasets/checkpoints. Preserve configuration/source selections and
unrelated data. Do not resume old incompatible Durable checkpoints; stop or
resolve owned old runs before reset. Document recollection cost and source
history availability. No automatic flush on deployment or silent deletion.

### Settings and operational UX

Keep the existing collection table for refresh schedule/result and Refresh/Flush.
Add a separate Maintenance table, containing only supporting datasets, with
schedule, last run/result, next due, active progress and Run maintenance action.
Show the fixed daily schedule as read-only; reuse the history drawer with action
context. No maintenance schedule editor or enable/disable toggle.
Show when either operation is blocked by the shared gate and label the blocker
by action. Do not make a maintenance failure look like a collection failure.
Notifications and completion reconciliation must preserve the same distinction.

Keep grace/staging ages and deletion batch limits internal. Retention remains a
dataset policy, not schedule config. Reset-defaults continues to reset existing
collection overrides only; there are no maintenance overrides to reset.

The choices below were made while exploring this larger alternative and are
retained for possible reuse, not approved for implementation as a maintenance
framework. A grace period cannot guarantee that arbitrarily suspended readers
always complete. Retaining this document must not enable scheduled deletion.

### Choices recorded during exploration

1. Maintenance is always enabled for supporting pipelines and automatically
   scheduled once per day. Neither enablement nor timing is user-configurable.
   No maintenance configuration API, scheduler configuration fields/revisions
   or schedule editor. Refresh enablement remains independent. Runtime
   scheduling markers/results and the manual Run maintenance action remain
   necessary.
2. Normal retirement grace is 24 hours from retirement for both Cost Details
   datasets, fixed internally rather than exposed as a setting. Daily
   maintenance reclaims eligible data at the first admitted run after grace;
   this is not a physical-deletion deadline. Live/protected references remain
   protected regardless of age. Admin flush bypasses the grace period.
3. Reads interrupted by ordinary physical retirement fail normally, as do
   flush-interrupted reads. Incomplete results are never returned as success.
   No automatic whole-report restart, midstream replay, GC-specific message or
   reader deadline protocol. Preserve bounded pre-consumption generation
   selection retries where applicable.
4. Maintenance is due once per UTC calendar day, anchored at 00:00 UTC and
   admitted on the first available dispatcher tick. No missed-day catch-up
   runs. Manual dispatch counts toward that day's attempt; a failed run retries
   only manually or on the next UTC day. Busy admission stays due without
   advancing its marker.
5. Maintenance runs until all currently eligible work is complete, with no
   overall 5-/15-minute budget. Capture eligibility/policy time at run start.
   Bounded activities, durable checkpoints and continuations retain the same
   operation ownership. A large backlog may delay refresh/flush sharing the
   gate; measure real duration before adding a time cap or increasing frequency.

## Potential implementation sequence, not scheduled

| Step | Work / completion boundary | Depends on |
| --- | --- | --- |
| 1. Lifecycle and action contracts | Apply the recorded decisions; specify error/compatibility shapes, fixed daily maintenance dispatch and per-action runtime/outcome fields, retention as-of semantics and independent collection/maintenance progress. Record reset procedure and ownership rules. | None |
| 2. Dispatcher and facade | Optional registry capability, action validation, independent daily maintenance due state/results without configuration-store changes, common exclusive claims/shared gate, action-aware history/notifications and fair scheduled admission. Non-adopters remain unchanged. | 1 |
| 3. Cost Details lifecycle | Implement retirement metadata, current-policy filtering, bounded restartable maintenance and immediate resumable flush in acquisition and projection. Remove post-publication reclamation from refresh. Preserve shared-contribution/reference safety and independent pipelines. | 1, 2 |
| 4. Readers and format invalidation | Remove pins/renewals without weakening immutable validation, streaming bounds or generation consistency; align capture/coverage with retention; reject incompatible formats explicitly; support only the new local Cost Details format. Retain pre-consumption generation-selection retries, but fail interrupted reads without replay or automatic whole-report restart. | 1, 3 |
| 5. Settings and report error integration | Separate read-only-schedule maintenance table/history context, independent refresh results, shared-gate busy state and normal refresh-required presentation. No new Plan calculations or collection-triggering controls. | 2, 4 |
| 6. Verification and transition instructions | Run owning-layer and directly affected regressions, isolated real-storage concurrency/lifecycle checks, synthetic browser checks and a measured report rerun. Document actual results and remaining hosted gaps. Provide reset/recollection/rebuild instructions without executing them implicitly. | 3, 4, 5 |

## Potential acceptance and verification work

- Concurrent readers of the same acquisition snapshot/projection generation
  succeed across independent clients/workers without acquiring reader leases.
- Maintenance conflicts atomically with refresh/flush for its pipeline and with
  either Cost Details pipeline through the shared gate, including paused builds,
  launch races, failure recovery and continuations. Unrelated collectors retain
  current admission behavior.
- Maintenance/flush do not shift refresh cadence or overwrite refresh success.
  Disabled refresh/unused features do not implicitly disable maintenance.
  Busy scheduled maintenance retries admission later without starvation.
- Maintenance spans as many bounded activities/continuations as necessary to
  finish its captured eligible work, retaining claims/shared gate throughout.
  No time-budget exit leaves eligible work pending as an otherwise complete
  daily run. A failed operation retains restartable progress and releases claims
  only through the normal confirmed completion/reconciliation path.
- Refresh publication succeeds independently of a later failed maintenance run.
  Incomplete physical deletion checkpoints resume idempotently; eligible backlog
  is distinct from failure. Published metadata always matches its served data.
- Fake-clock tests cover current-policy changes, month rollover, grace measured
  from retirement, configuration changes during a captured read/run, disabled
  sources, empty snapshots and references shared across multiple generations.
- A normal read can finish on a retained old generation while maintenance runs.
  An exceptional expired read never produces a mixed/partial-success report.
  Current-data corruption remains an error; no accumulator replay/double count.
- Source/full acquisition flush and output-only projection flush immediately
  unpublish and delete selected data without grace or reader coordination.
  Interrupted reads may fail normally; flush remains gated, resumable and scoped.
- Format mismatch produces refresh-required, not empty success. Rebuilding
  projection from valid acquisition data needs no billing recollection. Old
  local cursor/checkpoint compatibility is not an acceptance requirement.
- Settings browser checks cover both tables, fixed daily maintenance without
  toggle/editor, independent outcomes, action-labelled busy state, manual
  maintenance with refresh disabled, history pagination and keyboard/loading/
  error behavior. Existing collection config/revision behavior remains unchanged.
- Update the large report concurrency fixture: the previously documented busy
  502 is no longer an expected concurrent-read outcome. Measure actual API and
  through-table loads; do not claim that removing leases fixes scan latency.
- Use in-memory fixtures first, then isolated loopback Azurite namespaces for
  conditional publication/deletion and independent-worker tests. Do not use
  connected customer data, restart shared services or flush real local datasets
  without explicit authorization. Azure-hosted certification remains deferred.

## Assessment of the larger explored alternative

Overall: medium-high, cross-cutting infrastructure change, not a two-reader patch.
No new external service/database is needed; exclusive maintenance avoids the
harder concurrent-publisher/GC and dynamic reader-registration protocols.

| Area | Complexity / impact |
| --- | --- |
| Registry, dispatcher, facade | Medium-high: third action, independent cadence/outcomes and fair admission through existing claims/gates. Shared behavior requires non-adopter regressions. |
| Scheduler state/history | Medium: action-specific summaries/dispatch markers and fixed daily admission. Reuse action-labelled root history; scheduler configuration storage is unchanged and no new execution lane is introduced. |
| Acquisition/projection services and stores | High: separate publication from reclamation, metadata-only retention publication, shared references, stale-writer fences, bounded deletion and disruptive flush. This is the main correctness risk. |
| Acquisition/projection readers | Medium: remove exclusive pins while retaining streaming/accounting/provenance validation, capture-time policy and format errors. Interrupted reads fail normally; no whole-report restart or reader deadline protocol. |
| Data Collection UI and notifications | Medium: second table with fixed read-only schedule and action-aware status/history. No new settings editor; notification consumers must not confuse maintenance with refreshed data. |
| Plan service/API/error rendering | Low: reader integration/error mapping without whole-attempt recovery. No change to matching, measures or drawer contract. |
| Tests, benchmark and transition docs | Substantial: concurrent clients, writer exclusion, fake-clock retention, deletion interruption, incompatible formats, UI and unrelated collector regression coverage. |

Only the two Cost Details pipelines adopt new lifecycle behavior initially.
The shared scheduler/API/UI changes affect infrastructure used by every
collector and therefore require broader regression coverage. Activity Log,
CR/VM Usage, reference collectors and demo behavior must not be migrated as a
side effect. Existing scheduler history pruning stays scheduler housekeeping.

The local reset decision removes dataset migrations, old cursor/checkpoint
translation and dual-format readers from the implementation. It does not remove
the need for explicit new format checks, retained user settings, or safe
post-upgrade publication/deletion.

## Implementation status

This maintenance framework is not implemented or scheduled. It is not the
solution required to close the concurrent-read pre-push blocker. The narrower
active Slice 4 is specified separately; Slice 3 measurements remain historical
evidence, not validation of either proposed lifecycle change. No runtime
configuration, data reset, recollection, commit, push or deployment is implied.
