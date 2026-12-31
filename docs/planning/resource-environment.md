# Environment of each resource

**Status:** Draft. Nothing below is implemented.

**Issue:** [#46](https://github.com/gibet-code/az-capa/issues/46)

## Need

Reports can't tell a production VM from a test one. Business Context can hold an environment, but
only one per subscription, and many subscriptions mix several.

Users need it to filter and group resources, to read tables, and to choose what to protect in
[disaster recovery planning](https://github.com/gibet-code/az-capa/issues/29).

## Proposal

The app finds the environment of each VM, scale set and AKS pool from its tags and names, with
rules set by an administrator. A user can correct the result for one or several resources.

### Business Context or not?

| | Business Context | Environment |
| --- | --- | --- |
| One value per | Subscription | Resource |
| Comes from | One source per field | Several sources, tried in order |
| Corrected by | Administrator, for everything | User, for each resource |

So it is a separate feature, with its own page in Settings. In reports, it looks and works like a
Business Context field: column, filter, group by, search and export.

A Business Context field can be one of its sources. An organization that already has an
"Environment" field keeps using it for resources without a better answer.

### When is it calculated?

To decide during design. In every option, rules and corrections are stored, and a correction is never
replaced.

| | A. When a report loads | B. Upfront, for each resource | C. Upfront for resource groups and subscriptions only |
| --- | --- | --- | --- |
| How | The report reads all tags and names, then applies the rules | A collector stores one value per resource; reports only look it up | A collector stores one answer per resource group and subscription; the report reads the resource's own tag |
| Report queries | Heavier, see below | Unchanged | One more field, no join |
| New resource | Has a value at once | After the next collection | At once |
| Rules change | Applies at once | Needs to classify again | Needs to classify groups again |
| New access for the app's identity | None | VMs, scale sets, AKS clusters and resource groups | Resource groups |

**Limits of report queries**

- Resource Graph allows three joins in a query, and the same table only once on the right side of
  a join. Report queries already join the table that holds both subscriptions and resource groups, to
  get subscription names. Adding resource groups needs another query, or a change to this one.
- Reading tags in every report adds data and work to each page load.

**Limits of doing it upfront**

- The app's identity can't read VMs, scale sets or AKS clusters today: reports read them with the
  user's own access. Options B and C need a larger role.
- A user must only get values for resources they can see.
- With option B, a new resource has no value for a while. Show it as "not classified yet", or
  calculate it when the report loads.

**Classify again.** With options B and C, a rule change classifies everything that was not
corrected. In every option, show how many resources would change before saving a rule.

## Rules

Sources are tried in order. The first one that gives an answer wins.

| Order | Source | On by default |
| --- | --- | --- |
| 1 | Tag of the resource | Yes |
| 2 | Tag of the resource group | Yes |
| 3 | Name of the resource group | Yes |
| 4 | Tag of the subscription | Yes |
| 5 | Name of the subscription | Yes |
| 6 | A Business Context field | No |
| - | Name of the resource | No |

An administrator can change:

- which sources are used, and their order;
- the tag names that hold an environment;
- the list of environments, and the group of each one: production, non-production or disaster
  recovery;
- the words that mean each environment, separately for tags and for names;
- the words to ignore.

### Other sources to consider

None is part of the first version. Weigh them during design: how reliable each one is, and what it
costs to read.

| Source | What it could tell | To weigh |
| --- | --- | --- |
| Dev/Test subscription | Non-production, because Dev/Test offers are not meant for production | Strong. The offer is in the subscription's `quotaId`, or in billing data. How it appears under a Microsoft Customer Agreement must be checked |
| Management group | Many organizations separate production there | Strong when they do. The app already has the management groups of each subscription |
| File or inventory (CMDB) | The organization's own answer, for each resource or resource group | Strong if kept up to date. Needs an import |
| Billing: invoice section, department or account | Sometimes one per environment | Same work as [Business Context from billing data](https://github.com/gibet-code/az-capa/issues/38) |
| Virtual network or subnet name | Networks are often separate for each environment | Medium. Needs another query |
| Running hours | A VM stopped every night and weekend is probably not production | A hint only. The app has this for resources in billing data |
| Backup, disaster recovery or a delete lock | More frequent in production | A hint only. Needs other queries and permissions |
| VM size, availability zones, number of instances | Production is often larger and spread over zones | Weak: too many exceptions |

Two ways to use them:

- **Strong sources** can join the ordered list, turned off by default.
- **Hints** should never decide alone. They can help a user review an unknown resource, or show a
  contradiction, such as a resource tagged production in a Dev/Test subscription.

### What a trial of a first script showed

A script using the same idea was run on made-up names:

| Case | Result | Lesson |
| --- | --- | --- |
| Short words in names: `pr`, `st`, `rec`, `int` | Production, Staging, UAT, Integration, with high confidence | These words often mean something else. Accept them in tags only |
| `rg-recovery-services` | Disaster Recovery | Same |
| Tag with an unknown value, in a production subscription | Production | An unknown tag value must be shown, not skipped |
| Resource group tagged `dev` with `prod` in its name | Production and others | A tag must win over a name |
| `rgappprdweu01`, without separators | Unknown | Needs a rule for the position in the name, or a correction |
| Node resource group of an AKS cluster | Mixes the words of two names | Use the cluster and its resource group |
| Several environments found | "Production (and others)" | Filters need a fixed list of values |

It took less than a second for 3,000 resources. Approximate matching of words adds a dependency and
surprises. Listing the unknown values to the administrator is safer.

### Results

- **An environment**, with the reason: "tag `env` of the resource group: `prd`".
- **To review:** the source that answered gives several environments. Never choose silently.
- **Unknown:** nothing was found.

The reason replaces a confidence score, which was high even for wrong answers.

### Settings page

- A preview on current resources: how many in each environment, to review and unknown.
- The tag values found that match nothing, most frequent first, to add in one click.
- Before saving a change, the number of resources that would change.

## Corrections

- Every user can correct one or several resources they can see, as for coverage decisions. The app
  keeps who and when.
- A corrected value is marked in tables. **Use automatic value** removes the correction.
- A rule change never touches it.
- Corrections are linked to the resource ID, so they have the same limits as
  [coverage decisions](../specs/odcr-coverage-decisions.md) when a resource is renamed or
  recreated.

## In reports

| Report | Where |
| --- | --- |
| Coverage | Column, filter, group by, export |
| Allocation Events | Column, filter, export |
| Usage | To decide: a reservation can serve several environments |
| Plans | To decide: split lines, or only filter resources before planning |

**Global Filters come later.** A Business Context filter chooses subscriptions before resources are
read. An environment belongs to a resource, so it filters rows, not subscriptions. In Coverage, a
filter must also not hide the demand of other resources.

## Technical points

- Read only the chosen tags, not all of them.
- Tags of subscriptions are read for Business Context, but not kept in the subscription list.
- AKS pools have no tags of their own in Azure: use those of the pool profile or the cluster.

## Open questions

- Is disaster recovery an environment, or something else? A recovery VM is often tagged as
  production too, and disaster recovery planning starts from production.
- When is it calculated: option A, B or C?
- Must corrections be possible by tags too, as in
  [this idea](https://github.com/gibet-code/az-capa/issues/32) for decisions?
- Is a rule for the position in the name needed in the first version?
- Which of the [other sources](#other-sources-to-consider) are worth adding? Should a Dev/Test
  subscription win over a tag that says production, or only show a warning?

## First version

Coverage only: the five default sources, the settings page with its preview, corrections, and the
column, filter and group by.
