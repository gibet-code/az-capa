# Billing report downloads

**Status:** Draft. Nothing below is implemented.

**Issues:** [#17](https://github.com/gibet-code/az-capa/issues/17) (part 1) and [#18](https://github.com/gibet-code/az-capa/issues/18) (part 2)

## Need

[Cost Details](../specs/cost-details-collection.md) and
[price sheets](../specs/price-sheet-collection.md) can take a long time to collect. Each
report is prepared, downloaded and converted before the next one starts, and a failure
repeats work that was already done. This matters most on slow connections.

Both collectors share their download step,
[billing_transfer.py](../../services/billing_transfer.py). A run already continues from its
last finished step after an app restart.

## 1. Lose less when a download fails

### Inside a run

A step downloads up to 8 ranges of 64 MiB at once and keeps nothing unless all succeed. On a
slow connection, one timeout repeats the whole step, and progress doesn't move for several
minutes.

- Keep the ranges received before the first failed one, and continue from there.
- Use fewer or smaller ranges when the connection is slow, so that progress moves more
  often. Keep the current size on fast connections, such as in Azure.

### After a failed run

A new run uses its own folder and requests, downloads and converts every report again,
including the ones that the failed run had completed. For Cost Details, this includes the
months not published because another month of the source failed.

- Let the next run reuse the finished downloads and converted files of the failed one.
- Reuse them only for the same source, period and format, and only while they are recent:
  the current month changes every day.
- Continue a partial download only while its signed link works and its ETag is the same.
  Otherwise request the report again.
- Cleanup must keep the files that can be reused. Price sheet deletes them at the end of
  each run, and Cost Details after 48 hours.
- A manual refresh must still be able to start from the beginning.

## 2. Overlap preparation, download and conversion

A report is one month of one source for Cost Details, and one source for price sheets.
Preparation is mostly waiting for Azure, so the next report can start while the current one
is downloaded or converted.

```text
Report 1   prepare -> download -> convert
Report 2              prepare  -> download -> convert
Report 3                          prepare  -> download -> convert
```

- At most one report in each stage. A stage starts its next report as soon as it is free.
- The 8 parallel ranges inside a download don't change.
- Limit how many downloaded files wait for conversion, because they use storage.
- A signed link can expire while its report waits for the download stage. Request it again
  when that happens.
- Publication doesn't change: all months of a Cost Details source are still published
  together, and each price sheet alone.
- Progress must show several reports at once.
- Restart, cancellation and failure must be tested for each combination of stages.

Judge the result by the total duration of a run. Stages running together also compete for
memory and storage, so each one can become slower.

### Faster conversion

One conversion can't simply be split by bytes: a CSV record can contain line breaks, so each
block needs the end of the previous one. Options, to measure first:

| Option | Limit |
| --- | --- |
| Read the next block while converting the current one | Small gain if reading isn't the slow part |
| One reader, several writers | More memory |
| Convert several reports at once | More memory and storage traffic |

## Open questions

- Which part first? Overlapping helps every run; reuse helps only after a failure.
- How does Azure limit several reports requested at the same time?
