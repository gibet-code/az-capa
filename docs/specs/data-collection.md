# Data Collection Scheduler

## Status and ownership

Implemented: one scheduling dispatcher, Admin HTTP facade, runtime configuration,
run-state/history stores and Settings controls. Pipelines own collection,
checkpoints, publication, lifecycle and their detailed freshness/status data.

The [Cost Details acquisition](cost-details-collection.md) and
[projection builder](odcr-capacity-planning.md#projection-builder-and-loader)
use independent schedules and a shared exclusive operation gate. Existing Usage
collectors retain their acquisition behavior.

Implementation owners:

- [Registry](../../services/data_collection/registry.py): code-defined pipeline
  descriptors.
- [Dispatcher](../../services/data_collection/dispatcher.py): admission, claims,
  configuration, live progress normalization, history and reconciliation.
- [Cadence](../../services/data_collection/cadence.py): fixed-grid due calculation.
- [Facade](../../functions/data_collection_bp.py): Admin authorization, HTTP
  adapters and the dispatch timer.
- [Run recording](../../functions/_durable.py): shared Durable completion wrapper.
- [State](../../storage/scheduler_state_store.py),
  [history](../../storage/scheduler_history_store.py) and
  [configuration](../../storage/scheduler_config_store.py): Table persistence.

Shared dependency rules belong in [backend architecture](../architecture/backend.md);
feature-specific acquisition/projection contracts remain in their specifications.

## Registry and admission

Each descriptor defines ID/label, refresh/flush orchestrators, scope, contention
group, priority, default cadence/anchor/enablement, flush support, disablement
policy, feature requirements and optional operation-gate key.

- IDs match `^[a-z][a-z0-9_]{1,31}$`.
- Lower priority numbers dispatch first. Subscription Reference has priority 10,
  a 15-minute default and `canDisable=false`.
- `required_by_features=None` means no feature-activation dependency; an empty
  tuple means no current consumer; a nonempty tuple requires any listed feature
  to be enabled. Unknown feature IDs are invalid registry configuration.
- An unneeded collector is excluded before cadence/busy checks and cannot be
  manually refreshed. Status, history and flush remain available.
- Schedule disablement blocks scheduled starts only; Admin manual refresh
  remains allowed when feature requirements are met. Feature changes do not
  rewrite cadence or cancel a running orchestration.
- `contention_group` controls scheduled admission against shared external limits.
  VM Usage, CR Usage and Cost Details acquisition use `cost_management`.
  This is distinct from an atomic shared operation gate.

Cost Details defaults:

| Pipeline | Default cadence | Enabled | Feature dependency | Shared gate |
| --- | --- | --- | --- | --- |
| `cost_details` | Daily at 07:00 UTC | No | None | `cost_details` |
| `cost_details_projection` | Every five minutes | No | None | `cost_details` |

Acquisition, source selections and builder enablement are independent.
Acquisition never triggers projection. Neither disabling a schedule nor flushing
one dataset cascades to the other.

## Dispatch and cadence

There is one timer: `%DATA_COLLECTION_DISPATCH_SCHEDULE%`, default
`0 */5 * * * *`, with `run_on_startup=True`. It executes an ordinary tick on
cold start; no separate startup workflow exists.

Each tick:

1. Reconciles pipeline and shared-gate owners through point Durable status reads.
2. Visits descriptors in priority order, checking feature requirements,
   enablement, due state, pipeline ownership and scheduled contention groups.
3. Starts admitted refreshes through `DataCollectionDispatcher.start()`.
4. Prunes history at most once per day and records a `LastTickAt` heartbeat.

Reconcile/dispatch failures are logged per pipeline and do not abort the others.
The dispatcher never starts flush. `DATA_COLLECTION_MAX_DISPATCH_PER_TICK`
limits the start burst; zero means unlimited.

The due rule uses a fixed UTC/Unix-epoch grid:

```text
slot = floor((now - anchor) / frequency) * frequency + anchor
due = lastDispatchedAt is absent or lastDispatchedAt < slot
```

Frequency zero means manual-only and is never automatically due. A positive
frequency is evaluated on timer ticks; a custom frequency need not imply a
daily fixed wall-clock time unless its grid aligns with a day.
Manual and scheduled starts, including flush, update `LastDispatchedAt`.
Delayed/failed starts do not shift the grid or trigger immediate retry storms:
the next scheduled attempt waits for a new due slot. Completion time/outcome
does not drive cadence. List/status `nextDueAt` is the first anchored grid slot
strictly after `LastDispatchedAt`, not dispatch time plus one frequency. It stays
null without a previous dispatch or for disabled, unneeded or manual-only
pipelines. An overdue timestamp is retained; actual launch still depends on a
healthy timer, admission and available capacity.

On empty state, only required, enabled, positive-frequency pipelines are
eligible. Priority starts Subscription Reference first but does not wait for
its publication. Scope-dependent collectors can use the live App Scope fallback.
Atomic claims prevent two workers from launching the same pipeline; scheduled
contention groups have the narrower guarantee documented below.

## Start, concurrency and recovery

Timer and facade share the same service start path:

1. Validate pipeline/action and any supported operation input.
2. Reject an unneeded refresh; enforce enablement for scheduled refresh.
3. Reconcile/check pipeline and optional shared gate.
4. Atomically claim the optional shared gate, then the pipeline, before launch.
5. Start the Durable root, bind claims to its instance ID and open root history.

Per-pipeline claims use insert-if-absent or ETag-conditional updates. A
`pending:` placeholder is busy, not an expired lease. Gates use point reads, not
task-hub instance scans or sub-orchestrator enumeration.

`cost_details` and `cost_details_projection` additionally share the atomic
`cost_details` operation gate for **manual and scheduled refresh/flush**.
The claim spans cleanup and `continue_as_new`. Activities assert both current
claims before mutation; dataset generation fences and conditional publication
remain necessary because ownership checks are point-in-time observations.

A scheduled contender skips; a manual contender receives HTTP 409. Confirmed
launch failure releases claims. If Durable launched but recording/binding failed,
ownership is retained rather than admitting another writer. Terminal reconciliation
releases matching owners. Missing Durable instances are reconciled as failed.

### Operator recovery

- Inspect detailed status, root run history and the owning Durable instance.
  Distinguish build failure from published-data-ready with pending cleanup.
- Allow normal terminal reconciliation to release a confirmed completed owner.
- An ambiguous unbound pending launch requires operator intervention: stop the
  affected writer, verify Durable instances and repair only a confirmed orphaned
  claim. There is no timeout that breaks ambiguity or admits concurrent writers.
- Disable a schedule separately if data must stay empty, then flush when idle.
  Flush does not disable scheduling or sources. Later refresh can recollect or
  rebuild enabled inputs.
- Treat pipeline reader leases separately from scheduler gates. Pipeline stores
  own reader-safe physical deletion and deferred cleanup.

## HTTP surface

All facade routes enforce Admin authorization and shared error conventions.
Unknown pipeline/action is HTTP 404; unsupported flush is HTTP 405. A successful
action returns HTTP 202:

```json
{"status":"started","instanceId":"<durable-instance-id>"}
```

| Method and route | Contract |
| --- | --- |
| `GET /api/data-collection` | All registry pipelines, configuration/run summaries and bounded live point reads for active instances; does not call pipeline `status()` |
| `GET /api/data-collection/{pipeline}/status` | Scheduler envelope, normalized live progress and pipeline `detail`; freshness fields are also exposed at top level for the details UI |
| `GET /api/data-collection/{pipeline}/run-history?limit=50&after=<row-key>` | Root runs, newest first; live enrichment for running rows, stored summary for terminal rows |
| `POST /api/data-collection/{pipeline}/refresh` | Manual refresh through the common start path |
| `POST /api/data-collection/{pipeline}/flush` | Manual flush through the same path; preserves enablement |
| `PATCH /api/data-collection/{pipeline}/config` | Cadence/enablement update with optimistic revision |
| `POST /api/data-collection/reset-defaults` | Clear cadence/enablement overrides; preserve data and Cost Details source settings |
| `GET/PATCH /api/data-collection/cost_details/settings` | Billing discovery/access and source toggles under an independent revision; see the acquisition contract |

Run-history `limit` defaults to 50 and is clamped to 1-200. `after` is the
previous row key; the response returns `pipeline`, `runs` and
`nextContinuation`. Each row includes start/action/trigger/status/instance ID
and row key, plus terminal completion/summary or live runtime status/progress.
Cost Details pipelines also expose recorded terminal progress when present.

The list/status scheduler fields include `id`, `name`, `enabled`, `canDisable`,
`required`, `requiredByFeatures`, `supportsFlush`, `frequencySeconds`,
`anchorSeconds`, `revision`, last dispatch/trigger/outcome/completion,
`running`, `nextDueAt` and `progress`.

Only acquisition flush accepts `{"sourceId":"<source-id>"}`; an empty body or
`{}` means full flush. Projection flush is output-only. Billing-source toggles
do not launch work or cancel an existing run. Source/full flush and uncommitted
block cleanup are defined in the
[acquisition lifecycle](cost-details-collection.md#reader-safety-and-cleanup).

### Progress

The dispatcher normalizes raw Durable custom status for list, detailed status
and run-history enrichment:

```json
{"complete":0.84,"label":"8/10 subscriptions completed"}
```

`complete` is clamped to `[0,1]` or null; `label` is a string or null. Both an
already-normalized shape and the existing per-subscription
`percentCompleted`/counts shape are recognized. Unknown/absent custom status
gives null progress, not a fabricated percentage. The UI shows In Progress,
optionally its percentage and tooltip label.

Pipelines own what their progress measures. Acquisition uses equal-weight
source/month jobs with 10% preparation, 45% completed download bytes,
40% consumed conversion bytes and 5% validation/publication/cleanup.
Projection uses reconciled contribution progress, then publication/cleanup
boundaries. Both preserve achieved failure progress and distinguish data
readiness from pending/failed cleanup. No-work has no completion percentage.

## Runtime configuration and stores

`SchedulerConfig` holds per-pipeline Enabled, FrequencySeconds, AnchorSeconds,
Revision and update audit fields. Missing rows use registry defaults. PATCH
accepts `enabled`, `frequencySeconds`, `anchorSeconds` and `expectedRevision`:

- Frequency is zero for manual-only, otherwise within
  `DATA_COLLECTION_MIN_FREQUENCY_SECONDS` (default 300) and
  `DATA_COLLECTION_MAX_FREQUENCY_SECONDS` (default 2592000).
- Anchor is 0-86399 seconds.
- A stale revision or disabling `canDisable=false` returns HTTP 409.
- Changes take effect without restart; they do not cancel active work.

Settings > Data Collection shows state/cadence, last/next timing, outcome,
progress, details/history and supported actions; administrators edit schedule
controls. Scope and data-semantics settings remain distinct from runtime cadence.

`SchedulerRunState` has one pipeline row with scope, active instance/action,
last dispatch/trigger/outcome/completion; shared operation claims and dispatcher
markers also live in that store. Claims, not a UI `running` flag, determine
admission.

`SchedulerRunHistory` has one row per dispatched root, partitioned by pipeline
and ordered by inverted start ticks. It records action, trigger, start,
instance, status, completion and summary. No sub-orchestrator history is added.
The final `record_run_outcome` activity closes history/state on handled success
or failure; Durable continuation does not close the logical run.

Dispatcher and gate reconciliation are the backstop when a root terminates or
cannot self-report. They close app-owned rows from Durable runtime/output and
conditionally release the shared owner. This is eventual recovery while the
dispatcher/storage are healthy, not a hard completion-time guarantee.

Notifications read app-owned running/recent history with bounded point reads,
not task-hub scans. Terminal-row deletion does not delete collected data or
require purging Durable history. Running rows are protected. History older
than `DATA_COLLECTION_HISTORY_RETENTION_DAYS` (default 30) is pruned at most
daily; Durable storage hygiene is separate.

## App Scope on cold start

`resolve_app_scope(..., allow_live_fallback=False)` stays snapshot-first.
Scope-dependent collectors opt in to a live inventory query only when the
Subscription snapshot is absent and backend identity is available. The live
query applies the same normalization and management-group filtering without
publishing or changing the enforced boundary.

Activity Log, Compute SKUs, Usage refresh (CR/VM), Zone Mapping and Location
Reference use the fallback. Diagnostics remain strict/snapshot-only. A present
snapshot always wins. This removes publication ordering as a collection
correctness dependency; priority still reduces redundant cold-start reads.

## Scheduling limitations

Contention groups serialize scheduled admission within one tick and observe
active peers. They are not atomic cross-pipeline claims, and manual starts do
not enforce them. Strict global Cost Management exclusion across workers and
manual actions is not part of this contract.

The acquisition/projection `cost_details` operation gate provides atomic
exclusion for its two members, including manual actions. Its stronger guarantee
does not extend to other collectors. This distinction is an existing scheduling
limitation, not a missing projection feature or an approved locking expansion.

## Validation

Tests cover registry defaults/feature requirements, claim-first starts,
shared-gate contention/recovery, facade authorization/input errors, config
revisions, fixed-grid dispatch, fault isolation, history/pruning, progress,
continuations, blueprint discovery and live App Scope fallback.

Consolidated local results for acquisition/projection and their shared integration:

| Check | Result |
| --- | --- |
| Windows backend suite | 1,281 passed, 447 subtests passed; 10 opt-in skips |
| Frontend / demo Node suites | 31 / 21 passed |
| Separate opt-in Blob, real local Durable and benchmark run | All 10 passed; none skipped |
| Linux AMD64 / Python 3.12 package build | 1,269 passed, 22 skipped; 99 Functions discovered |
| Whitespace / changed Python diagnostics | Passed; no production errors, only an existing unused-parameter hint |

The package was built through `build-function-package.ps1 -Engine WSL`, without
deployment. These counts describe the validated implementation, not permanent
test-count requirements. Local integration uses isolated containers, Tables,
queues, task hubs and a separate temporary host.

Benchmark fixtures, budgets and measurements belong in
[acquisition validation](cost-details-collection.md#validation-and-operational-limits)
and [projection validation](odcr-capacity-planning.md#validation-and-supporting-evidence).
Hosted multi-worker/platform behavior remains unvalidated; local concurrency
tests are not Azure certification.

## Deferred work

- Broader atomic cross-pipeline exclusion is an option only if required by
  measured external limits; current contention-group scope is documented under
  [scheduling limitations](#scheduling-limitations).
- Acquisition-triggered projection, longer fallback polling, dependency UI and
  other pipeline performance options are grouped in
  [ODCR deferred work](odcr-capacity-planning.md#deferred-work).
- A generic dependency framework, randomized dispatch jitter and replacement of
  existing Usage collectors are not required by the current scheduler contract.
- Azure-hosted latency, retries and multi-worker resource-limit validation remain
  a separate deferred validation gate, not evidence supplied by local tests.
