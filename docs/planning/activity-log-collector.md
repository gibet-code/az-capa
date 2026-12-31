# Activity Log collector rework

**Status:** Draft. Nothing below is implemented.

**Issue:** [#33](https://github.com/gibet-code/az-capa/issues/33)

## Need

The [Activity Log pipeline](../specs/activity-log-history.md) is too slow and does too many
things at once. It must be reworked before new features use its data, such as
[resource histories](activity-log-materializers.md).

## Why it is slow

From reading the code. Nothing was measured yet.

| Cause | Where |
| --- | --- |
| One step downloads a page, extracts its fields, compresses the events, assembles operations and saves them. Pages of a subscription run one after another | [pipeline.py](../../services/activity_log/pipeline.py) |
| Operations of a subscription are spread over 256 partitions. Before saving a page, every partition it touches is read completely, one at a time | [activity_log_store.py](../../storage/activity_log_store.py) |
| After the download, each subscription is searched again for operations to correct. The search doesn't use the partition key, so it goes through the whole table each time | Same |
| Allocation Events reads the same way | Same |

## Direction

Separate the two jobs, as Cost Details does:

```text
Acquisition: download events and store them unchanged
Projection:  build the data that reports read, from the stored events
```

- Acquisition only depends on what Azure returns. A new field or a corrected rule doesn't
  need a new download.
- Each report can have its own small projection.
- A failed projection doesn't stop acquisition, and the previous data stays in use.

## Source of events

| Source | For | Against |
| --- | --- | --- |
| Activity Log API (today) | Nothing to configure | 90 days of history; one request chain per subscription |
| Log Analytics workspace | One query for many subscriptions; can keep more history | Needs diagnostic settings on every subscription, and a workspace the app can read |

Both must give the same event format. Record the dates covered by each source separately, and
never mix them silently.

## What must stay true

- Allocation Events shows the same results.
- Late events, repeated events and events in the wrong order give the same result.
- Dates already covered are not downloaded again.
- A date is covered only when all its events are stored.

## Open questions

- Parquet files, as for billing data, or tables?
- In which storage account, and for how long is source data kept?
- Which fields are removed before storing?
- Is matching by correlation ID, resource and operation enough? It fails when the
  correlation ID is missing, or when one ID covers several operations on a resource.
- Can two versions of a projection exist side by side, to change without interruption?

## Before choosing

- Measure the time spent in download, extraction and storage, with many subscriptions.
- Measure the number of pages and the size of events.
- Test a failure after a page is saved, in the middle of a page and during projection.
