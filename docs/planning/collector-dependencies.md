# Start a collector when another one ends

**Status:** Draft. Nothing below is implemented.

**Issue:** [#19](https://github.com/gibet-code/az-capa/issues/19)

## Need

Some collectors only transform the result of another one. Today they
[run every 15 minutes](../specs/data-collection.md#pipelines) to look for new data, and an
administrator who wants fresh data must start both by hand, in the right order.

## Proposal

A collector can depend on one other collector, its **parent**. It starts as soon as a run of its
parent ends, whatever the result. It keeps a slower schedule of its own, as a backup.

| Parent | Dependent | Backup schedule |
| --- | --- | --- |
| `cost_details` | `cost_details_projection` | Hourly, instead of 15 minutes |
| `price_sheet` | `price_sheet_projection` | Hourly, instead of 15 minutes |

- A parent can have several dependents. A dependent has one parent.
- A parent can't be a dependent itself: one level is enough today, and it makes loops impossible.
- Dependencies are defined in the registry. An administrator can't change them.

### Answers to the questions of the issue

| Question | Decision | Why |
| --- | --- | --- |
| Keep its own schedule? | Yes, hourly | New data is not the only reason to run, see below |
| Start after a partial success? | Yes | Sources are published one by one, so some data is new |
| Start after a failure? | Yes | A run can fail in its cleanup, after publishing its data |
| Start when nothing is new? | Yes | It tries again what failed before, for one short run a day |
| Start after a flush of the parent? | Yes | Same result as today, without waiting up to 15 minutes |

There is therefore one rule, without exceptions: **the parent ended**. The dependent already knows
how to find what changed, and returns `no_work` when nothing did.

**Why a backup schedule.** Without it, these cases would wait for the next run of the parent, up to
one day later:

- The list of enabled billing sources changed. Plans read it from the Cost Details projection.
- An update of the app changed the rules or the format of a projection. Until it is built again,
  plans can't read Cost Details.
- The dependent failed, or its job never appeared.

These cases can take up to one hour, instead of 15 minutes today. An administrator can still run the
dependent by hand.

## Rule

A dependent is **waiting** when its parent ended after the dependent last started:

```text
waiting = parent.lastCompletedAt > dependent.lastDispatchedAt
due     = waiting or its backup slot is reached
```

Both dates are already stored in `SchedulerRunState`. Nothing new is saved, so a start can't be lost
when the app stops between the two runs, and an update needs no migration.

Waiting dependents are started at two moments:

1. **At the end of every run**, once its claim and gate are released. This is the normal case.
2. **By the timer**, every 5 minutes. It covers a run that ended without reporting, a dependent
   that found the gate busy, and a start that failed.

Each time, all waiting dependents are checked in priority order, not only those of the run that
ended. When two dependents share a gate, the second one thus starts when the first one ends.

**Failed start.** A claim replaces `lastDispatchedAt` before the job is launched. When the launch of
a waiting dependent fails, its previous date is put back with the release of the claim, so that the
timer tries again. Other starts don't change: they wait for their next slot.

### Collectors that can't run together

A dependency adds a reason to start, not a way around the
[existing locks](../specs/data-collection.md#pipelines):

| Lock | At the end of a run |
| --- | --- |
| Claim and operation gate | Checked by every start, so nothing changes |
| Contention group | Checked by the timer only today. The end of a run must make the same check |

No dependent has a contention group today. One that gets a group later keeps waiting while another
member runs, and starts when that run ends.

### What can go wrong

| Case | Result |
| --- | --- |
| The parent starts again before its dependent | The gate is busy. The dependent starts after this new run |
| A parent without a shared gate ends while its dependent runs | The dependent runs once more |
| The end of a run is recorded twice | One start only: the dependent is no longer waiting |
| The timer and the end of a run start the same dependent | The claim lets only one win |
| The launch of the dependent fails | The parent's result doesn't change. The timer tries again within 5 minutes |
| The launch is accepted but the job never appears | Its claim is released after 5 minutes. The dependent waits for its backup slot |
| The dependent is disabled, or no enabled feature needs it | It isn't started |
| The parent is disabled | Nothing changes for the dependent: backup schedule, and after manual runs of the parent |
| The dependent is flushed | It stays empty until its parent ends, its backup slot or a manual run |

`DATA_COLLECTION_MAX_DISPATCH_PER_TICK` limits the starts of the timer only.

## Settings > Data Collection

```text
Pipeline                      Frequency
Cost details                  1 day(s)
  └ Cost details projection   After Cost details, or every 1 hour(s)
Price sheet                   1 day(s)
  └ Price sheet projection    After Price sheet, or every 1 hour(s)
```

- A dependent is shown just below its parent, whatever its priority. Today, the priority of the
  Activity Log is between the price sheet and its projection.
- The indentation is not the only sign: the text in **Frequency** names the parent.
- The schedule panel says "Enabled — runs after Cost details" and calls the frequency "Also check
  every".
- A disabled dependent shows "Manual", as today.
- In the run history, the trigger is "After Cost details".

## API and history

- Each pipeline has `dependsOn`: the ID of its parent, or null.
- `nextDueAt` remains the next slot of the schedule, so the backup one for a dependent.
- A frequency of 0 on a dependent means "only after its parent", instead of manual only.
- The history has a third trigger, `dependency`. As for scheduled runs, `no_work` results stay out
  of the notifications.
- The job itself is told `scheduled`. Collectors only distinguish scheduled from manual runs, and
  some of them treat any other value as manual.

## Code changes

| Where | Change |
| --- | --- |
| [registry.py](../../services/data_collection/registry.py) | `depends_on`, checked when the registry loads; new backup frequencies |
| [dispatcher.py](../../services/data_collection/dispatcher.py) | The rule above and the contention check, in one method used by the timer and by the end of a run; `dependency` trigger |
| [scheduler_state_store.py](../../storage/scheduler_state_store.py) | Releasing a claim can put the previous `lastDispatchedAt` back |
| [data_collection_bp.py](../../functions/data_collection_bp.py) | `record_run_outcome` gets a Durable client, and starts waiting dependents after recording |
| [data-collection.js](../../web/js/features/data-collection.js), [index.html](../../web/index.html) | Order, indentation and texts |
| Specifications | Data Collection, Cost Details projection and VM prices |

- Starting the dependents inside `record_run_outcome`, and not in a new step, matters: a new step
  would break the runs in progress during an update.
- An error when starting a dependent is logged and never fails this activity.
- **Checked:** an activity can start another job. Tried on a local Functions host and Azurite, with
  a small test app and the versions used by this project. Not tried in Azure.

### Tests

- The dependent starts after each result of the parent, and after a flush.
- It starts only after the gate is released, and by the timer when the end was not reported.
- Two dependents sharing a gate run one after the other.
- A dependent with a contention group doesn't start while another member runs.
- After a failed launch, the next timer run starts the dependent. Other collectors still wait for
  their next slot.
- No start when disabled or not needed. An error doesn't change the result of the parent.
- Registry: unknown parent, and parent that is itself a dependent.
- Local Functions host: one refresh of the parent updates the projection.

## Other options

| Option | Why not |
| --- | --- |
| Timer only | Simplest, as only the rule changes. But each step waits up to 5 minutes, even after a manual refresh. A good first step if needed |
| The parent runs the dependent as its last step | One claim, one history row and one failure for both. The dependent could no longer be run or disabled alone |
| No backup schedule | The cases above wait up to one day |
| Backup every 15 minutes | Keeps today's delays after an update, but also the frequent checks that this issue wants to remove |
| No start after a flush of the parent | The last action must be stored too, and the backup schedule empties the projection anyway within the hour |

## Effects to know

- An administrator who already changed the schedule of a projection keeps it. **Reset defaults**
  applies the new one.
- Flushing Cost Details empties its projection at once, so plans lose their usage history until the
  next collection. Today this happens within 15 minutes.
- The [usage projection](odcr-usage-refactoring.md#independence) would become a second dependent of
  `cost_details`. It would no longer need to start 5 minutes after the other one.

## Open questions

None.
