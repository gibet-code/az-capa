# Static ODCR demo

The demo reuses the production Coverage and Usage UI with deterministic synthetic
data. It has no application backend, Azure connection, credentials, or login.
Settings, Allocation Events, notifications, and role switching are unavailable.
Publishing uses locally generated files on a dedicated `gh-pages` branch, with
no custom GitHub Actions publishing workflow. CI tests and builds the demo on
pull requests targeting `main` and on pushes to `main`; it does not publish it.

**[Open the live demo](https://gibet-code.github.io/az-capa/).**

## Build and preview

Prerequisites: Node.js 22 or newer and PowerShell 7 or newer. No npm install,
Python environment, Azure Functions tools, Azurite, or Docker is required.

From the repository root:

```powershell
.\start-demo.ps1
```

Open `http://127.0.0.1:4173/az-capa/`. The command rebuilds the demo, then serves
only the generated site on loopback. Keep that terminal open; Ctrl+C stops it.
On Windows, if the port is occupied, the script shows the process name and PID
and asks before stopping it. Enter `y` or `yes` to stop it and continue; pressing
Enter or declining cancels startup without rebuilding. Only confirm if it is safe
to stop that process. Use `.\start-demo.ps1 -Port 4174` to leave it running.

To generate static files without starting a server:

```powershell
.\build-demo.ps1
```

Output: `artifacts\demo\az-capa`. To preview an already built site without rebuilding:

```powershell
node .\demo\serve.js 4173
```

Do not open the HTML using `file://`: the demo fetches bundled JSON and needs a
static HTTP server. The `/az-capa/` prefix intentionally exercises project-site
hosting rather than assuming assets are served at the domain root.

Only the contents of the generated site directory are suitable for static
publication. Never publish the repository root or a Function deployment ZIP.

## Manual GitHub Pages publishing

With Git installed and push access to the repository's `origin` remote:

```powershell
.\publish-demo.ps1
```

The command runs the demo tests, rebuilds the site with `.nojekyll`, and commits
only the generated files to `gh-pages` using an isolated temporary Git repository.
It preserves the source branch, index, and uncommitted changes. It never force
pushes; if another publisher updates the branch concurrently, rerun the command.
An identical generated site does not produce a new commit.

The command publishes the current working-tree version, not necessarily the
latest source commit. Review changes first; commit the source separately for
reproducible releases. `.\publish-demo.ps1 -WhatIf` validates and builds without
pushing. Generated branch contents are replaced on each publication; do not
manually maintain files on `gh-pages`.

One-time repository setup, after the branch exists: **Settings > Pages > Deploy
from a branch**, select **gh-pages** and **/ (root)**. GitHub internally runs its
Pages deployment, but there is no workflow YAML to maintain. Check that deployment
completes before verifying the public site. Subsequent updates require rerunning
the publish command; pushes to `main` do not automatically update the demo.

## Demo behavior

- 54 canonical resources across three fictional subscriptions and two regions:
  42 VMs, six standalone Uniform VM scale sets, and six AKS node pools.
- Schema-5 Capacity backing for every type: Fully backed, Partially backed,
  Not backed, Unknown, and No current instances. Aggregate fractions say
  `At least P/N`; they are conservative backing, not allocated-instance counts.
- Zonal/regional and multi-model pools, independent zone/reservation buckets,
  cross-subscription physical-zone matching, missing mapping, confirmed empty
  VMSS/pool inventories, unresolved backing at desired zero, and genuine incomplete
  instance discovery. Configured-count differences do not veto nonempty discovery;
  no configured model counts are serialized.
- Configured association is independent of backing. A pool without a desired
  CRG can be Fully backed through its effective instance references, with a
  configuration warning. The CRG column always uses the pool's desired reference.
- Shared reservation pressure includes consumers outside visible scope, even
  without optional friendly metadata. Missing/incomplete memberships stay
  explicit; readable absent capacity contributes zero without claiming Azure
  reported zero, and valid positive capacity remains usable during a failed
  reservation operation. Invalid capacity gives Unknown.
- Coverage rows/details contain neither desired-instance counts nor power state.
  Usage histories and the independent Allocation Events contract are unchanged.
- Six reservation groups and 24 reservations, including six deleted reservations.
- Representative prerequisite and reservation states, Business Context values,
  and 30 daily synthetic usage values with rolling 1/7/30-day totals.
- Distinct usage histories: almost fully utilized reservations, persistently high
  waste, sharp reductions after cleanup, waste beginning mid-month, intermittent
  spikes, and gradually increasing waste. Timing and amounts differ between
  reservations, including different deletion dates.
- Existing charts, filters, grouping, zone switching, pagination, and CSV export.
- Coverage and Usage reuse shared resource copy menus, including expanded Usage
  child reservations. Subscription names stay plain text with name/ID copy
  actions; fictional resource portal destinations remain disabled.
- Single/bulk coverage decisions with local priority, note, and audit updates.

The yellow **Demo** bullet beside the app name identifies the synthetic
environment. Hover or focus it (or tap it on touch devices) to see details, the
session's reference time, and **Reset demo**. Press Escape or click outside to
dismiss the details. Fixture dates shift together to stay current; durations and
metric totals do not change. The reference clock is not evidence of live Azure data.

Edits persist in localStorage in this browser, not in Azure or another visitor's
session. Preferences and decisions use a versioned, site-path-specific
`az-capacity.demo.v1.*` namespace. **Reset demo** clears only this site's demo
keys, restores the baseline data and selections, and opens Coverage. It does not
clear other projects' storage on the same origin. Storage failures are reported;
if the browser blocks storage, enable it for this local origin.

All unknown hashes redirect to Coverage. Unsupported adapter requests fail
explicitly and never fall back to real APIs. Documentation links may open
Microsoft Learn; the demo has no links that operate on fictional Azure resources.

## Validation

Run the backend-independent tests from the repository root:

```powershell
node --test .\demo\tests\demo.test.js
```

On Linux, use:

```sh
node --test demo/tests/demo.test.js
pwsh -NoProfile -File ./build-demo.ps1
```

The Windows-only occupied-port startup test is skipped on Linux.

These exercise the real report models with synthetic records, scoped counts,
decision validation and persistence, reset isolation, cancellation, failure
handling, routing, production transport behavior, packaging, and static serving.
The packaging test regenerates `artifacts\demo\az-capa`.

With the project's existing Python development environment, also run:

```powershell
.\.venv\Scripts\python.exe -m pytest tests\integration\test_demo_contracts.py tests\integration\test_report_model.py tests\integration\test_web_assets.py -q
```

Backend contract tests check prerequisite metadata, mixed-resource projection,
valid decision payloads, rolling usage metrics, the five shared evidence maps,
reference closure, removed fields and independent N/Q/O/P arithmetic. They do
not contact Azure.

Browser smoke checklist:

1. Load both ODCR deep links and refresh. Check charts, table rows, console
   errors, missing assets, and absence of outgoing API/authentication requests.
2. Filter by subscription, location, and Business Context; compare scope across
   reports and verify it survives reload.
3. Use report facets, grouping, search, zone switching, pagination, and CSV export.
   Filter Resource type to see six VMSS or six AKS pools; inspect zero counts,
   the decision-focused editor, all five Capacity backing categories, and AKS
   CRG warnings. Open Capacity backing details for a multi-model pool and a
   partial result; check this resource versus other consumers, unmatched
   instances, complete/unavailable/incomplete evidence, and separate fractions.
   Opening the drawer must not make an Azure request.
4. Save single/bulk decisions and clear one; reload and verify persistence.
5. In Usage, switch groups/reservations and hours/cost; include deleted records.
   Exercise copy menus on resources, subscriptions and expanded reservations:
   keyboard/Tab/Escape, focus restoration and clipboard failures. Check five
   loading rows with the shared stagger in both reports.
6. Visit Settings, Allocation Events, and an unknown hash directly; expect Coverage.
7. Check the header indicator with hover, keyboard focus, and a narrow viewport.
   Open its details to Reset demo. Leave the preview in its reset state.

## Maintaining the demo

- [generate-fixtures.js](generate-fixtures.js) is the authoritative deterministic
  fixture source. Packaging emits API-ready `demo/fixtures.json`; do not edit the
  generated JSON. Keep IDs, VM/reservation relationships, counts, and usage totals
  coherent. No captured customer payloads or actual configuration belong here.
- Coverage's `protectionDetails` has exactly `resources`, `models`, `instances`,
  `capacityReservationGroups`, and `capacityReservations` maps keyed by
  normalized IDs. `EvidenceIds` uses explicit `state`/`ids`, and diagnostics use
  `code`/`field`/`message`/`relatedIds`. Shared reservations appear once and reuse
  Usage IDs/names. The generator alone derives assessment results from current
  inventory, capacity and membership (`P = min(N, max(0, Q - O))`); renderers
  consume those results without recalculation.
- [transport.js](transport.js) handles only the requests
  [listed below](#supported-requests). Packaging selects it: no query parameter,
  browser setting or feature flag can switch production to synthetic data. Keep
  response schemas aligned with backend projections; unknown routes intentionally fail.
  Filtered Coverage responses retain the shared evidence block unchanged, so
  hiding rows cannot reduce associated demand or change backing results.
- [bootstrap.js](bootstrap.js) wraps the shared root only in the demo package,
  limits navigation, and injects demo-local preferences/reset.
- [package.js](package.js) copies shared assets and licenses, replaces the
  transport in generated output, and inserts the bootstrap at one explicit HTML
  marker. It refuses missing/duplicate markers, unexpected assets, and linked
  output directories. It never rewrites production source files.
  Validation also rejects schema/status/count defects, missing shared references
  and retired Coverage fields; outside consumer IDs need not have metadata.

UI-only report changes normally flow through unchanged. New fields, API calls,
or interactions need fixture/adapter updates and focused tests. Re-run the local
browser checklist after report changes; automated model tests alone do not prove
the rendered experience. See [Coverage browser checks](../docs/operations/coverage-browser-checks.md)
for the detailed list, and for checks needing a synthetic Allocation Events harness
rather than this demo.

The Function packager copies explicit application directories, not this demo
source directory. Its validation rejects demo directories and verifies the
production transport and HTML selection. Demo packaging has no effect on
production authorization or Azure configuration.

### Supported requests

| Request | Demo behavior |
| --- | --- |
| `GET /api/me` | Fictional visitor with report access only: no administrator access or role switching |
| `GET /api/features` | ODCR enabled, Allocation Events disabled |
| `GET /api/global-filters/catalogue` | Catalogue derived from the synthetic inventory |
| `POST /api/odcr/coverage` | Scoped coverage records and metadata, with the visitor's local decisions |
| `POST /api/odcr_usage/list` | Scoped reservations and groups, counts and usage metadata |
| `PUT /api/odcr/coverage/decisions` | Validates the input, updates local decisions and returns the usual response |
