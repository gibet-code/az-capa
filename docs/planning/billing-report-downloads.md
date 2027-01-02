# Billing report downloads

**Status:** Draft. Nothing below is implemented.

**Issues:** [#17](https://github.com/gibet-code/az-capa/issues/17) (lose less when a download
fails) and [#18](https://github.com/gibet-code/az-capa/issues/18) (run the stages at the same time)

## Need

[Cost Details](../specs/cost-details-collection.md) and
[price sheets](../specs/price-sheet-collection.md) can take a long time to collect:

- a failure repeats work that was already done, in the same run and in the next one;
- each report is prepared, downloaded and converted before the next one starts.

A report is one month of one source for Cost Details, and one source for price sheets. Everything
below applies to both collectors.

## Why one design

Running the stages at the same time depends on what makes a failure cheaper:

| #18 needs | Because | Given by #17 |
| --- | --- | --- |
| A download that uses less memory | A download step uses about 600 MB, and an instance has 2 GB for everything | Smaller ranges |
| Links that can be renewed | A prepared report can wait for the download of another one, and its link can expire | Link renewal |
| The position of each report in storage | One job follows several reports at once, and must stay simple | Saved progress |

So #17 comes first, in two steps, then #18. Each step is useful alone.

## What Azure does

Tested in January 2027 with one EA and one MCA account, and a few requests each. Sizes and durations
are rounded, and will differ elsewhere.

| | Price sheet | Cost Details |
| --- | --- | --- |
| Validity of a link | 12 hours | 12 hours |
| Expiry date in the answer, `validTill` | EA: wrong, hours before the real one. MCA: not found | Same as the link |
| Asking for the result of the same report again, after about a minute | New link of 12 hours, same file | New link of 12 hours, same file |
| Making the same request again | New file, prepared again in the same time | Same file, in about 30 s |
| Preparation | 2 to 5 minutes | 1 to 3 minutes for a day, more than 6 minutes for a month |
| Size | 100 to 250 MB, one file | 200 to 300 MB for a day, 5 to 10 GB for a month, one file |

- At 10 Mbit/s, such a month takes one to more than two hours to download.
- On EA, a price sheet and a month of Cost Details requested at the same time were both accepted,
  without any limit.

## Step 1. Keep what was received

Today a step downloads 8 ranges of 64 MiB at once, and keeps nothing unless all succeed. In
[billing_transfer.py](../../services/billing_transfer.py), a step becomes:

- Ranges of **8 MiB**, still 8 at once. Each one is stored as soon as it is received.
- No new range after **45 seconds**, as for conversion. The step then returns its position.
- After a failed range, the step keeps everything before it. The next step continues from there.
- The position and the ETag are saved with the report after each step, not only in the job.

The step adapts to the connection by its duration, so the speed doesn't have to be measured.
Progress moves about once a minute, or less often below about 20 Mbit/s.

Measured with the synthetic benchmark of this repository, on a local connection:

| Ranges | Speed | Peak memory |
| --- | --- | --- |
| 8 x 64 MiB (today) | 1,160 MiB/s | 601 MiB |
| 8 x 16 MiB | 1,045 MiB/s | 217 MiB |
| **8 x 8 MiB** | 1,059 MiB/s | 153 MiB |

To check in Azure, where each range has a longer delay: use 16 MiB if 8 MiB is clearly slower.

This step also adds the duration of each stage to the result of each report. It shows what #18
can gain, see [Expected gain](#expected-gain).

## Step 2. Continue after a failed run

Every file of a report is already under one folder, and each finished step is already saved there.
The next run only has to use the **same folder**, instead of a new one.

### Unfinished reports

`current.json` gets a list, `unfinished`: the folder, source, dates and start of each report.

- A run adds its reports when it starts, in the write it already makes. An app that stops suddenly
  therefore loses nothing.
- Publishing a report removes it, in the same write.
- The next run continues a report only when all of this is true:
  - same source, scope and dates, so never the current month of Cost Details on another day;
  - same storage format;
  - started less than **48 hours** ago, which is today's cleanup delay.
- Otherwise, the report gets a new folder and starts from the beginning.

A published report is never reused: a refresh after a success requests everything again, as today.

### What is kept

| The report stopped because | Next run |
| --- | --- |
| The app stopped, or Azure stopped answering | Continues where it stopped, without preparing it again |
| Another month of the source failed | Publishes it without downloading or converting it again |
| Its conversion or checks failed | Converts the same download again, **once**. If it fails again, the following run starts from the beginning |
| Azure refused it or never prepared it, or returned an older price sheet | Starts from the beginning |

### Renewing a link

The address used to check a report gives a new link to the same file, so it is kept with the report.
Cost Details forgets it today once the report is ready.

When Azure refuses a range with HTTP 403, 404 or 412:

1. Ask for the result of the same report again. If this gives no working link, request a new report.
2. Continue if the size and the ETag are the same. Otherwise, start this report again in a new
   folder.
3. Fail the report if a renewed link is refused before anything new is received.

This is the same code in a run and after a failed one. The expiry date isn't needed, which avoids the
wrong or missing one of price sheets.

### Finalization

A month of Cost Details becomes final according to its publication date. With reuse, data requested
on day 4 could be published on day 5 and become final too early. The **start of the report** must be
used instead.

### Cleanup

One rule for both collectors: delete every file that is not used by published data, by data waiting
for deletion, or by an unfinished report.

- Cost Details no longer needs its own 48-hour rule.
- Downloads, links and checkpoints are deleted as soon as the report is converted and checked, not
  after its publication.
- A flush also forgets the unfinished reports it covers.

### Continue or start over

There is no new action. Continuing is what `refresh` does by default, manual or scheduled, and its body
gets one option:

| Body of `POST /api/data-collection/{pipeline}/refresh` | Collector that keeps unfinished work | Other collector |
| --- | --- | --- |
| None, or `{}` | Continues it if there is some, otherwise a normal refresh | Normal refresh |
| `{"unfinished": "continue"}` | Same | HTTP 400, `unfinished_unsupported` |
| `{"unfinished": "discard"}` | Forgets it, then starts from the beginning | HTTP 400, `unfinished_unsupported` |
| Anything else | HTTP 400 | HTTP 400 |

Today the body of `refresh` is ignored, so a mistake would go unnoticed.

**Any collector can use it.** The shared code doesn't know billing reports:

- The registry gets `supports_unfinished_work`, false by default. Cost Details and price sheets are the
  first to set it.
- Such a collector receives the option in its job, and tells how much unfinished work it has. What it
  keeps, where and for how long stays its own decision.
- The list of pipelines gets `unfinished`: null when not supported, otherwise
  `{"count": 2, "since": "<date>"}`.
- The page only reads this field, never the name of the collector. When `count` is above 0, **Refresh**
  asks: **Continue** (default) or **Start over**.

Published data stays in use in all cases. No other collector changes now: each must first be able to
continue its own work.

## Remove the contention group

`cr_usage`, `cost_details` and `price_sheet` can't be started together by the schedule. This group
was made for Cost Management **queries**, which Azure limits strictly. Cost Details and price sheets
now download reports instead, so a long Cost Details run delays the price sheets for no reason.

- Remove both from the group. `cr_usage` is then alone in it, so the group and its code can go too.
- Do it **after step 1**: two downloads at once would use about 1.2 GB today.
- Each collector keeps its operation gate.
- The [usage refactoring plan](odcr-usage-refactoring.md) says to keep this group: update it.

## Step 3. Run the stages at the same time

```text
Report 1   prepare -> download -> convert -> publish
Report 2              prepare  -> download -> convert -> publish
Report 3                          prepare  -> download -> convert -> publish
```

- **At most one report in each stage.** Publication is a fourth stage, so it never delays the others.
- **At most one report waits between two stages.** A stage doesn't start its next report while the
  previous one still waits. So at most two reports have their download in storage, and one link waits.
- The whole report goes through a stage, with all its parts.
- Publication doesn't change: all months of a Cost Details source together, each price sheet alone.
- A failed report leaves its stage free. The other months of its source continue, because the next
  run can reuse them.
- Each collector still asks Azure to prepare one report at a time.

### One job for both collectors

Both collectors use one new module, `functions/_report_stages.py`. Each one only provides its
activities and its publication rule.

- The job keeps, for each report, its stage and its progress. Everything else is in storage.
- **Each step is a child job**, which makes its own retries. To wait, the next child starts with the
  wait, so that the page can show its reason.
- The history of the job restarts after a fixed number of steps, once the running steps have ended.

**Checked** with a small test app on a local Functions host and Azurite, with the versions used by
this project: 5 reports, one failure tried again, one permanent failure and restarts of the history.

| Pattern | Result |
| --- | --- |
| The job calls activities with retries and waits by itself | Fails: `Non-Deterministic workflow detected` |
| Each step is a child job | 4 runs of 4 correct, no step repeated, never two reports in one stage |

Not tried in Azure.

### Progress

**Percentage.** The average of all planned reports, each counting equally with the
[steps of today](../specs/data-collection.md#progress). Work kept from a failed run counts from the
start, so a run can begin at 40%. Azure gives no percentage for its preparation, so a report stays at
0% until it is ready, then goes to 10%. The percentage only goes back when a report must start again.

**Summary**, in the list, the notifications and the run history:

```text
2 of 6 reports done: 1 converting, 1 downloading, 1 preparing, 1 waiting
```

**Every planned report**, in the details of the collector:

| Report | Stage | Progress |
| --- | --- | --- |
| Contoso, October 2026 | Done | 12,345,678 rows |
| Contoso, November 2026 | Converting | 70 MB of 560 MB |
| Contoso, December 2026 | Downloading | 64 MB of 500 MB |
| Fabrikam, October 2026 | Preparing | Azure is limiting requests, next try in 60 s |
| Fabrikam, November 2026 | Waiting | Already downloaded by the previous run |
| Fabrikam, December 2026 | Failed | The reason |

- The summary replaces the current text, also with one report, whose details are then in the table.
- The API adds `reports` to `progress`. Other collectors don't have it.
- Durable limits this status to 16 KB. Beyond 40 reports, the table shows the running and failed ones
  first, then the number of the others.

### Expected gain

Calculated for 6 equal reports, without slowdown between stages. Not measured.

| Minutes to prepare / download / convert | Today | With stages |
| --- | --- | --- |
| 5 / 5 / 5 | 90 | 40 |
| 5 / 20 / 5, slow connection | 180 | 130 |
| 5 / 1 / 1, small reports | 42 | 32 |

- The slowest stage sets the duration. When it is the preparation, only preparing several reports at
  once would help more. The limit of each stage is a constant, so this can be tried later.
- Download and conversion share the processor of an instance, so each can become slower.
- **Look at the durations of step 1 before starting step 3.**

## What can go wrong

| Case | Result |
| --- | --- |
| A late step of a stopped run writes in a folder now used by another run | Each write first checks the owner of the run. In the short time left, it writes the same content: same file, same position |
| A file of an unfinished report is missing | This step, or the report, is done again |
| The app is updated during a collection | The running job fails at step 3, as its code changed. The next run starts these reports again |
| The app goes back to an older version | It ignores `unfinished` and starts from the beginning |
| One stage waits for a limit of Azure | The other stages continue |

No stored data has to be collected again after the update.

## Code changes

| Where | Step | Change |
| --- | --- | --- |
| [billing_transfer.py](../../services/billing_transfer.py), [billing_reports.py](../../clients/billing_reports.py) | 1 | Small ranges, 45 seconds, partial result |
| [cost_details.py](../../services/cost_details.py), [price_sheet.py](../../services/price_sheet.py) | 1, 2 | Saved position; unfinished reports, link renewal, finalization date |
| [cost_details_store.py](../../storage/cost_details_store.py), [price_sheet_store.py](../../storage/price_sheet_store.py) | 1, 2 | Ranges stored in any order; cleanup rule |
| [registry.py](../../services/data_collection/registry.py), [dispatcher.py](../../services/data_collection/dispatcher.py) | After 1 | No contention group |
| [registry.py](../../services/data_collection/registry.py), [dispatcher.py](../../services/data_collection/dispatcher.py), [data_collection_bp.py](../../functions/data_collection_bp.py), [data-collection.js](../../web/js/features/data-collection.js) | 2 | `supports_unfinished_work`, the option of `refresh` and its errors, the choice on the page |
| `functions/_report_stages.py` | 3 | New: the job shared by both collectors |
| [cost_details_bp.py](../../functions/cost_details_bp.py), [price_sheet_bp.py](../../functions/price_sheet_bp.py), [_report_progress.py](../../functions/_report_progress.py) | 3 | Use it; summary and list of reports |
| [dispatcher.py](../../services/data_collection/dispatcher.py), [data-collection.js](../../web/js/features/data-collection.js), [index.html](../../web/index.html) | 3 | Table of the reports |
| Specifications | All | Cost Details, price sheets and Data Collection |

### Tests

- **Step 1:** a failed range in the middle keeps those before it; the file is complete whatever the
  order; a changed ETag stops the download.
- **Step 2:** for each row of [What is kept](#what-is-kept), the requests made by the next run; 48
  hours; other dates; starting over; flush; a link renewed with the same file and with another one;
  data requested before the finalization day is not final; each row of the
  [refresh option](#continue-or-start-over), with a collector that supports it and another one.
- **Step 3:** for each stage, a failure, a stop and a restart of the history while the two other
  stages are running; never two reports in one stage; the limit of waiting reports; the percentage
  with kept work; the size of the status with many reports.
- Local Functions host: a run stopped during a download, then a second run that only requests the
  missing ranges.

## Other options

| Option | Why not |
| --- | --- |
| Measure the speed and adapt the ranges | More code for the same result as a limit in time |
| Share finished reports between runs in a separate cache | Two copies to keep consistent. The folder already has everything |
| One job per report, all at once | No limit on memory, storage and requests to Azure |
| A separate `continue` action | Two ways to start the same job. The schedule needs the same behavior, and uses `refresh` |
| A manual refresh always starts over | Loses the work when an administrator tries again just after a failure |
| Step 3 first | Needs about 600 MB for each download next to a conversion, and can't handle an expired link |

## Later

Faster conversion is not part of these issues. One conversion can't simply be split by bytes, because
a CSV record can contain line breaks. To measure first: reading the next block during the conversion
of the current one, several writers for one reader, or several conversions at once.

## To check in Azure

None of these blocks the start of the work.

- Does asking for the same report again still work after its first 12 hours? If not, a price sheet
  starts from the beginning the next day, and Cost Details probably too.
- Speed with ranges of 8 MiB.
- Memory of an instance during a download and a conversion.
