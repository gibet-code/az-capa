# Data Collection

## Purpose

One scheduler starts every data pipeline, records its runs and gives administrators
the same controls for all of them. Each pipeline owns what it collects, how it
publishes and how it deletes data. The scheduler also runs
[maintenance tasks](#maintenance-tasks).

| Part | Owner |
| --- | --- |
| Pipeline list and defaults | [registry.py](../../services/data_collection/registry.py) |
| Starting, claims, history and progress | [dispatcher.py](../../services/data_collection/dispatcher.py) |
| Due time | [cadence.py](../../services/data_collection/cadence.py) |
| HTTP routes and timer | [data_collection_bp.py](../../functions/data_collection_bp.py) |
| End-of-run recording | [_durable.py](../../functions/_durable.py) |
| Maintenance tasks | [maintenance.py](../../services/maintenance.py), [maintenance_bp.py](../../functions/maintenance_bp.py) |
| Persistence | [state](../../storage/scheduler_state_store.py), [history](../../storage/scheduler_history_store.py), [configuration](../../storage/scheduler_config_store.py) |

## Pipelines

| Pipeline | Default schedule | Notes |
| --- | --- | --- |
| `subscription_reference` | 15 minutes | First to run; can't be disabled |
| `location_reference` | Daily, 05:15 UTC | |
| `compute_skus` | Daily, 05:30 UTC | |
| `subscription_context` | 15 minutes | |
| `cr_usage` | Daily, 06:30 UTC | |
| `cost_details` | Daily, 07:00 UTC | [Specification](cost-details-collection.md) |
| `cost_details_projection` | After `cost_details`, or hourly | [Specification](cost-details-projection.md) |
| `price_sheet` | Daily, 07:30 UTC | Downloads once a month. [Specification](price-sheet-collection.md) |
| `price_sheet_projection` | After `price_sheet`, or hourly | [Specification](vm-prices.md) |
| `vm_meters` | Daily, 08:00 UTC | Reads each region once a week. [Specification](vm-prices.md) |
| `activity_log` | Hourly | Needs the Allocation Events feature |
| `zone_mapping` | Daily, 05:45 UTC | |

All are enabled by default. A pipeline is also described by:

- **Priority:** lower numbers start first.
- **Features:** `required_by_features` is None when no feature is needed, empty when
  nothing uses the pipeline, and otherwise lists features of which one must be
  enabled. A pipeline that is not needed can't be refreshed, even manually. Its
  status, history and flush remain available.
- **Contention group:** scheduled pipelines sharing an external limit don't run
  together. `cr_usage`, `cost_details` and `price_sheet` share `cost_management`.
- **Operation gate:** a stricter lock that also applies to manual runs and flush.
  `cost_details` and `cost_details_projection` share one; so do `price_sheet` and
  `price_sheet_projection`.
- **Dependency:** `depends_on` names the pipeline, its parent, that starts this one when it
  ends. See [Dependencies](#dependencies).

Disabling a pipeline stops its scheduled runs and those started by its parent. Manual refresh
still works, and a running one is not cancelled.

## Maintenance tasks

A maintenance task regularly deletes data nobody needs any more. **Settings > Data
Collection** lists them in a second table, with their frequency, last run, history and a
**Run** button.

| Task | Default schedule | Deletes |
| --- | --- | --- |
| `expired_plans` | Hourly | [Capacity reservation plans](odcr-capacity-reservation-plans.md#storage) older than 24 hours |
| `run_history` | Daily, 03:00 UTC | Run history and finished Durable jobs older than `DATA_COLLECTION_HISTORY_RETENTION_DAYS` |

A task is a pipeline of the kind `maintenance`. It uses the same schedule, claims,
history and API, with one action, `refresh`, shown as **Run**. It has no data of its own,
no flush, and can't be disabled.

One Durable job runs any task as a series of short steps. To add a task, write its
function in `maintenance.py` and add one entry to the registry.

- A step returns how much it deleted and where the next one starts, or that the task is
  finished. A failed task keeps what it already deleted and runs again at its next slot.
- `run_history` deletes Durable jobs only through the Durable API, which also removes
  their activities and large messages. Sub-orchestrations are separate jobs and are
  deleted too. Running jobs are kept. Each step deletes at most 100 jobs, so its duration
  does not depend on how much history has built up.
- Discarding all notifications deletes only the run history. This task deletes the Durable
  jobs later.

## Schedule

One timer, `DATA_COLLECTION_DISPATCH_SCHEDULE`, runs every 5 minutes and at startup.
Each time, it:

1. closes runs that ended without reporting;
2. starts the due or [waiting](#dependencies) pipelines in priority order, maintenance tasks
   last, up to `DATA_COLLECTION_MAX_DISPATCH_PER_TICK` (0 means no limit);
3. records that it ran.

A failure in one pipeline does not stop the others. The timer never flushes data.

Due times follow a fixed UTC grid:

```text
slot = floor((now - anchor) / frequency) * frequency + anchor
due = lastDispatchedAt is absent or lastDispatchedAt < slot
```

A frequency of zero means manual only. Any start counts, manual or flush included,
so a late or failed run waits for the next slot instead of being retried at once.
`nextDueAt` is the first slot after the last start.

## Dependencies

A pipeline that only transforms the result of another one starts as soon as a run of its parent
ends. Dependencies are defined in the registry. A parent can have several dependents, but can't be
a dependent itself.

```text
waiting = parent.lastCompletedAt > dependent.lastDispatchedAt
```

Any end of the parent counts, whatever its result, flush included: a failed run can have published
data, and the dependent finds what changed by itself. Without changes, it returns `no_work`.

Waiting dependents are started:

1. at the end of every run, by the activity that records it, once the claim and the gate are
   released. All waiting dependents are checked, because the run can have held the gate of another
   one;
2. by the timer, for a run that ended without reporting, a busy gate or a failed launch.

Both make the same checks as a scheduled start: enabled, needed by a feature, contention group and
gate. When the launch of a waiting dependent fails, even a manual one, its previous
`lastDispatchedAt` is put back, so that the timer tries again. It never changes the result of the
parent.

The schedule of a dependent is a backup, for what doesn't come from its parent: a change of billing
sources, new rules after an update, or its own failure. With a frequency of zero, it only runs after
its parent.

## Starting and recovery

The timer and the HTTP routes start runs in the same way:

1. Check the pipeline, its features and, for a scheduled run, that it is enabled.
2. Create the run's ID and claim the gate, if any, then the pipeline with that ID.
   Claims are atomic, so only one caller wins.
3. Start the Durable job with the same ID and add a history row. A refresh is told whether
   it is scheduled or manual; one started by its parent is told `scheduled`.

A scheduled run that loses the claim is skipped; a manual one gets HTTP 409. A start
that fails releases its claims.

The claim always holds the run's ID, so an interrupted start needs no manual repair:

- If the job started, it owns its claim and closes it when it ends.
- If the job never appears within 5 minutes, the claim is released.
- If the job ends without reporting, the next check closes it from its Durable
  status.

A gate stays claimed until cleanup ends. Runs check that they still own it before
writing, and pipelines protect publication with their own conditional writes.

Contention groups are weaker: they are checked before a scheduled start, and manual
runs ignore them.

## HTTP API

All routes require the Admin role.

| Route | Purpose |
| --- | --- |
| `GET /api/data-collection` | All pipelines with their schedule, last run and progress |
| `GET /api/data-collection/{pipeline}/status` | The same for one pipeline, plus its own `detail` |
| `GET /api/data-collection/{pipeline}/run-history?limit=50&after=<row-key>` | Runs, newest first; `limit` is 1-200 |
| `POST /api/data-collection/{pipeline}/refresh` | Start a refresh |
| `POST /api/data-collection/{pipeline}/flush` | Delete the pipeline's data, or a [selection](#flushing-a-selection); the schedule is kept |
| `GET /api/data-collection/{pipeline}/flush-targets` | What can be flushed separately |
| `PATCH /api/data-collection/{pipeline}/config` | Change the schedule |
| `POST /api/data-collection/reset-defaults` | Restore every default schedule; data and billing sources are kept |

An action returns HTTP 202 with `{"status":"started","instanceId":"<id>"}`. An
unknown pipeline returns 404 and an unsupported flush 405. The status of `cost_details`
returns 409 when its data was stored in another format and must be flushed.

`dependsOn` is the ID of the parent, or null. On the page, a dependent is shown below its parent, and
its frequency and run history name it. In the history, its trigger is `dependency`.

A pipeline that collects from [billing sources](billing-sources.md) has `billingSourceCount`
in the list, so that the page can say when none is enabled.

The schedule accepts `enabled`, `frequencySeconds`, `anchorSeconds` and
`expectedRevision`:

- the frequency is 0, or between `DATA_COLLECTION_MIN_FREQUENCY_SECONDS` (300) and
  `DATA_COLLECTION_MAX_FREQUENCY_SECONDS` (30 days);
- the anchor is 0-86399 seconds after midnight UTC;
- an outdated revision, or disabling a pipeline that must run, returns 409.

Changes apply without a restart.

### Flushing a selection

A pipeline with `supports_flush_targets` lists what it holds as targets, which can have
children. Names and sizes are for display; IDs mean something to the pipeline only.

```json
{
  "targets": [
    {
      "id": "<target>", "label": "<source-name>", "description": "<account-id>", "bytes": 50000000,
      "warning": "Collection is off for this source: this data won't be collected again.",
      "children": [{"id": "<target>/2026-11", "label": "November 2026", "bytes": 50000000}]
    }
  ]
}
```

`warning` is present when the data will not come back: the source is off, or the app can no
longer read it. That check never prevents a flush.

The flush accepts `{}` for everything or `{"targets": ["<id>", "<id>"]}`. Flushing a target
includes its children. A selection is one run, with one claim and one history row. An
invalid body returns 400 and an unknown target 404: a selection never becomes a full flush.
Listing the targets of another pipeline returns 405.

On the page, **Flush** opens a panel with a checkbox for everything, each target and each
child, and the size selected. It sends only the targets listed, even when all are selected,
because data can be collected while the panel is open. When the targets can't be listed, it only offers to flush
everything, or nothing when it was opened for one target. Other pipelines keep a simple confirmation.

### Progress

```json
{"complete": 0.84, "label": "8/10 subscriptions completed"}
```

`complete` is between 0 and 1, or null when it can't be measured. No percentage is
made up. Each pipeline decides what its progress measures.

Cost Details and Price sheet download billing reports, and share their steps and texts
through [_report_progress.py](../../functions/_report_progress.py):

| Step | Reached | Text after the source, and the month for Cost Details |
| --- | --- | --- |
| Report | 0% | `requesting the report`, `waiting for Azure to prepare the report`, `Azure is limiting requests, next try in 60 s` or, after a timeout or a server error, `no usable answer from Azure, next try in 30 s` |
| Download | 10% | `downloading 64 MB of 500 MB` |
| Conversion | 55% | `converting file 2 of 8, 70 MB of 560 MB` |
| Checks, publication, cleanup | 95% | `checking`, `publishing`, `cleaning up` |

Each report counts equally. When a report comes in several parts, each part is downloaded
then converted. A failed report keeps its progress, and 100% is shown only when everything
succeeded. The result of each report gives its number of rows, or the reason of the failure
followed by `The previous data stays in use.`

## Storage

| Table | Content |
| --- | --- |
| `SchedulerConfig` | Schedule changes and who made them; a missing row means defaults |
| `SchedulerRunState` | Per pipeline, the current run and the last start and result; also gates and the last timer run |
| `SchedulerRunHistory` | One row per run: action, trigger, dates, result and summary |

History is kept `DATA_COLLECTION_HISTORY_RETENTION_DAYS` (30). Deleting history never
deletes collected data, and a running row can't be deleted.

Notifications show running and recent runs from this history. Automatic runs that found nothing
to do (`no_work`) and scheduled maintenance tasks that didn't fail are left out, because they would
hide the others; they remain in the run history.

## App Scope on first start

Pipelines limited to the App Scope normally read it from the Subscription Reference.
Until that exists, Activity Log, Compute SKUs, Usage, Zone Mapping and Location
Reference query Azure directly, with the same filters. Collection is therefore
correct whatever the order of the first runs.
