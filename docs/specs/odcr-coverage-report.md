# ODCR Coverage Report

## Status and boundaries

Current report behavior using API response schema version 5 for virtual machines
(VMs), Uniform Virtual Machine Scale Sets (VMSS), and standard VMSS-backed Azure
Kubernetes Service (AKS) pools. Each resource counts once, even when a scale set
or pool has no current instances.
Checks to do by hand are in
[Coverage browser checks](../operations/coverage-browser-checks.md).

ODCR means On-demand Capacity Reservation; CRG means Capacity Reservation Group.
A backing VMSS is a scale set assigned to an AKS pool under the ownership rules
in the resource contract. It is evidence for that pool, not a separate report row.

This specification owns presentation, populations, interactions, drawer and
export. The [resource contract](odcr-coverage-resource-types.md) owns retrieval,
assessment, response fields and the nine prerequisites;
[frontend reporting architecture](../architecture/frontend-reporting.md) owns
shared state/rendering mechanics. The historical stack decision remains
[ADR 0001](../decisions/0001-interactive-reporting-stack.md).
Decision persistence, prerequisite rules, Business Context resolution and
Usage/Allocation Events domain calculations are not redesigned here.

## Independent concepts

| Concept | Source |
| --- | --- |
| Required, Not required or Unmarked; manual priority/note/audit | `odcrCoverage` |
| Supported, Unsupported or Unknown prerequisites | `odcrSupportabilityStatus`, `odcrRequirements` |
| CRG configured, No CRG configured or Unknown configuration | `configuredAssociation.status` |
| Fully backed, Partially backed, Not backed, Unknown or No current instances | `protection.status` |

Configured association follows VM configuration, Uniform model configuration or
AKS pool configuration, never a substituted reference from its backing VMSS.
Capacity backing estimates how many current instances have matching reserved
capacity after accounting for other associated instances. It uses the backend
assessment, not prerequisites, current
allocation, friendly-name availability or a frontend recalculation.
Backing does not certify SLA eligibility or restart success.

## Controls and populations

One Group by control above the tiles offers None (initial), Subscription,
Location and enabled Business Context fields in supplied display order.
Dimension-aware titles append **by [Dimension]** and use that label for their
first column. Long titles truncate with the full text in browser tooltips.
Grouping changes clear report selections, not page filters/search.

**Clear report filters** is hidden without selections. Otherwise one control
shows selected facet types in selection order, using the active dimension's
label. It clears report selections, the active editing context defined below,
and checked rows, not local filters, search, sort or Unmarked ownership.
Recomputing the report returns the table to
page 1. **Reset resource filters** separately resets local filters and search.

The **reference population** is the loaded resource rows after global scope,
local filters, and search. A **facet** is one report filter: Dimension
(the selected Group by field), Coverage category, Decision recorded,
Configured association, Capacity backing, Prerequisite status and Prerequisite
issue. Values within a facet are ORed; facets are ANDed before pagination.
The **focus population** is the rows matching all these report filters;
the resource table shows those rows.

Normally, changing a filter makes its chart or table the **active visual**.
It ignores that filter when calculating its own displayed counts, so alternative
values remain available. Every other visual applies all report filters.
For example, after selecting a backing status in Coverage Details, that tile
still shows the other statuses while the resource table and other tiles apply
the selection. Changing a filter in another tile moves this exception there.
This is the **active editing context** referred to by the reporting architecture.
Each visual derives its rows from the reference population, never from another
visual's totals. Counts, sorting, and chart geometry use each visual's own
population. Clearing report filters restores the reference population.
Every selection change clears checked rows, returns to page 1 and retains sort.

### Coverage categories and Unmarked

ODCR Required displays Required - High, Medium and Low; ODCR not Required displays
Not required. Unmarked appears in exactly one block, initially ODCR Required.
The choice of block is called **Unmarked ownership**.
Malformed Required priority remains visible as Required - Undefined only when
present. Categories are facet buttons, not decision-editing controls.

- No category selection means all categories are available, none highlighted.
- Plain click replaces the category selection; clicking the sole selected
  category clears it. Ctrl/Command adds/removes values.
- Counts apply all filters except the category facet itself. Each block projects
  selected categories onto those it displays; the unframed decision-status tile
  and resource table include resources matching any selected category across
  both blocks.
- Inline **Move Unmarked here** appears only in the block not displaying
  Unmarked. It moves Unmarked to that block in one update, preserving its
  selected state and other facets.
  It never edits resource decisions.
- Ownership survives refresh, resets, navigation and reload through
  [version-1 preferences](frontend-preferences.md). Local filters, category
  selections, grouping, sorting and pagination are transient.

### Dimension selections

Dimension rows share one facet across Association, Unassociation, Prerequisites
and Coverage decision status. Plain-clicking an unselected row replaces the
dimension selection. Plain-clicking a selected row restarts report filtering:
clear all facets, select that dimension alone and make its visual active.
Ctrl/Command toggles values; removing a selected value preserves other facets
and active context. An absent row does not silently clear an existing selection.

## Layout and tiles

Desktop uses a two-row, three-column grid:

| | Column 1 | Column 2 | Column 3 |
| --- | --- | --- | --- |
| Row 1 | ODCR Association | ODCR Prerequisites | ODCR Unassociation |
| Row 2 | ODCR Coverage Details | ODCR Prerequisite Issues | Coverage decision status |

Columns 1/2 share the ODCR Required block; Unassociation has the ODCR not
Required block. Decision status is unframed, matching the surrounding surface.
The right-column row boundary aligns with the Required block's divider.
On narrow screens the order is Association, Coverage Details, Prerequisites,
Prerequisite Issues, Unassociation, Decision status.

### Coverage decision status

Grouped mode shows Dimension and Decision recorded: percentage of explicit
Required/Not required decisions, followed by muted `recorded / total`.
Unmarked remains in the denominator. Default sort is percentage descending,
then label ascending. Both columns sort; dimension rows select the shared facet.

None mode shows Decision recorded / No decision with recorded percentage in
the pie center. Grouped mode adds the same compact overall pie beside the table.
Segment/legend selection uses the decision-recorded facet, not category editing.

### Association and Unassociation

Both use configured/not-configured/unknown keys independently of backing.
Grouped columns are Dimension and **Configured** (Association) or **Not
configured** (Unassociation), with full percentage-label tooltips.
Neither mode shows Review or an extra resource-count column.

Center/grouped percentages divide the configured or not-configured count by
**all** resources in that tile's visual population, including Unknown.
Grouped muted ratios, pie geometry and tooltip percentages use that same
population. An all-Unknown nonempty population has 0% configured and 0% not
configured; an empty population has an unavailable percentage, not zero.

Default sort is the relevant percentage descending, then its count descending,
then label ascending. Both columns sort. Dimension rows select Dimension;
segments/legends select the shared Association facet. None mode uses the same
pie/categories without the grouped table.

Unknown configuration legends appear only for positive occurrences in that
tile's own visual population, in either grouping mode. Known categories remain
available at zero. Association colors are configured green, not configured gray,
Unknown amber. Unassociation intentionally uses not configured green,
configured red and Unknown amber.

### Coverage Details

Always shows the five backend backing categories present in its visual
population. All resources, including Unknown and No current instances, are in
the denominator; there is no success percentage limited to resources with a
known backing status.

A compact pie sits beside a semantic **Capacity backing / Resources** table.
Both use matching status markers. No center percentage; sufficiently large
slices show percentages. Default sort is count descending, then label ascending;
both columns sort. Segment/table selection uses stable backing keys. Group by
does not alter this tile. Its active editing context excludes only its backing
facet.

### Prerequisites and Prerequisite Issues

Prerequisites groups by Dimension with **Unsup. or unkn. resources** (full
title: Unsupported or unknown resources). It counts summary Unsupported plus
Unknown once per resource, not failed checks or instances. Default sort is that
combined count descending, then label ascending; both columns sort.
Grouped and None modes share a Supported versus Unsupported or unknown pie,
Supported center percentage, and compound Unsupported/Unknown selection.
No additional Unknown column, total footer or Hide fully supported toggle.

Prerequisite Issues always shows Prerequisite and **Unsup. or unkn. resources**.
One row counts distinct resources with Failed/Unknown for that check. Zero rows
are omitted; default sort is count descending, then prerequisite label ascending.
Both columns sort. Rows select prerequisite keys; multiple selected issues OR
together. There is no percentage or grand total because resources may occur in
several issue rows. Group by does not change this tile.

The drawer, report, filters, and export share the same interpretation of
prerequisite results and their applicability. Each API row has nine results:
eight checks apply to VMs and seven to VMSS or AKS pool rows.
Not applicable is hidden/excluded from check counts, not counted as Passed.
Supported badges open Passed expanded; otherwise Failed opens when present,
or Unknown opens when there are no failures. When a check passes because an
omitted setting is assumed to have its documented default, retain that
explanation. Missing/invalid results are errors, never assumed passes.

## Shared rendering and accessibility

Use vendored ECharts with canvas and model-derived complete options.
Legend actions filter rather than use ECharts' default visibility toggle.
HTML controls expose keyboard selection and `aria-pressed`; canvas alone is not
the accessible interaction surface. Enter/Space selects; platform modifiers
support additive selection.

Before redraw, clear temporary hover/highlight state without losing selected
report filters.
Selection/emphasis transitions are immediate while data animations remain
enabled: toggling a slice off must restore actual geometry, including interrupted
selected-offset animations, not merely clear its selection flag.

Pies use bounded, wrapping hover tooltips. Grouped compact pies are 108px with
vertical legends beneath; None mode puts pie left and legend right. At widths
1180px and below, compact grouped pies and the Details pie are hidden so tables
use tile width. Long tables/legends scroll locally, never through hover-induced
whole-tile scrollbars.

Tables use sticky headers, aligned numeric columns, reserved sort-indicator
space, truncated labels and full-text browser tooltips. Selection stays distinct from
focus/hover. Percentages use `0%` only for absolute zero, `<1%` below one and
rounded whole percentages otherwise; sorting uses unrounded values.
No denominator displays an unavailable percentage as zero.

Sortable report column headers use `scope="col"` and bind `aria-sort` to the
existing sort state: `ascending` or `descending` on the active column, `none`
on the other column. Row headers use `scope="row"`. Decorative sort arrows are
hidden from assistive technology; the header button retains its text label.
Required accessibility also includes accessible textual chart summaries and
keyboard/pointer parity.
Report tables also require whole-row hover/focus from row
labels, whole-column hover/focus from headers, and combined row/column emphasis
from data cells, with a stronger intersection. These treatments are not supplied
by highlighting only the focused button.
The six two-column report tables implement this emphasis with CSS hover/focus
selectors, including `:has()` for column propagation. Numeric data cells retain
native table semantics and use `tabindex="0"` with a visible focus outline.
Temporary emphasis follows the current DOM hover/focus target rather than stored
feature state, so redraws cannot retain detached targets or overwrite selections.
Tests that only check HTML, CSS, or JavaScript source strings do not validate
behavior with assistive technology.

Backing colors are green Fully backed, amber Partially backed/Unknown, red
Not backed and gray No current instances. Individual prerequisite badges use
Supported green, Unsupported red and Unknown amber; the combined
Unsupported-or-unknown category
retains its combined red presentation. Keep decision/priority meanings separate.

Loading reserves stable report dimensions with the
[shared skeleton convention](frontend-loading-states.md).
Empty reference copy is **No resources in scope**; filtered-empty tiles use
their visual populations. Zero is not empty/unavailable. API/contract failures
use the existing explicit report error path rather than synthetic empty success.

## Coverage resource table and local filters

Use one mixed-resource table with a type icon and name, AKS cluster / pool
identity, cluster resource group for pools, and no name expander/inline type text.
Resource-name portal links and adjacent copy menus follow
[shared resource actions](../architecture/frontend-reporting.md#shared-resource-actions).
Subscription names are plain text with name/ID copy menus, not portal links.
Ellipsized resource, subscription and CRG names retain full-name tooltips;
CRGs have an icon. Coverage column widths adapt independently of Usage/Events.

Populated and loading columns keep this order:
**ODCR coverage -> Prerequisite status -> Capacity Reservation Group ->
Capacity backing**. There are no main-table reservation/allocation/associated
consumer, desired-instance or power-state columns. Reservation evidence is in
the drawer. The decision-focused editor retains its existing fields, not a new
resource-details section.

The AKS CRG-warning tooltip contains only a configuration-difference/unavailable
summary followed by **Click to see details.**, not repeated IDs/names.
Pointer or keyboard activation opens Capacity backing details without selecting
the row or following the separate CRG link. Preserve focus restoration.
Agreement is not a warning; missing evidence is not inferred absence.

Coverage decision badges expose note, latest update time and editor display
name by hover/focus. Unmarked without audit says no decision has been recorded;
cleared records retain audit. The viewport-level tooltip remains visible near
table edges and does not replace editing or toggle row selection.

Resource type is a local multi-select after Deployment, defaulting to all three
types. It affects tiles/table over loaded resource rows, OR within and AND with
other filters. Clear report filters preserves it; Reset resource filters resets
it. Flexible Yes/No selects only VM rows; VMSS and AKS pool rows display Not applicable.

Capacity backing is client-only before pagination. Filter/ascending sort order:
Not backed, Partially backed, Fully backed, Unknown, No current instances;
descending reverses it. Fractions/reasons/allocation do not affect status sort,
including ties. Filtering and sorting use the loaded response without a server
request.
Filtering never removes demand from other associated instances in the backing
assessment.

Deployment displays Regional, Unresolved, or compact **Log Zone 1, 2, 3** /
**Phy Zone 1, 2, 3**, sorted numerically on copied values. No logical fallback
for unresolved physical mappings. A selected zone matches any configured zone;
search accepts compact and individual zone labels. CSV uses the active mode.
Usage/Events retain their existing single-zone helpers.

## Capacity backing details

One shared read-only drawer serves all three types from the loaded response:

- Title, drawer-local Log/Phy and close share a row. Resource name/icon lead,
  immediately followed by backend backing status and, for VMSS or pools with
  known backed and nonzero current counts, separate **At least P/N**: P is the
  backed-instance count and N the current-instance count.
  No fraction for VMs, Unknown or No current instances.
  Fractions describe conservative backing, not allocated instances.
- Start drawer zone mode from the report on opening. Toggling it changes only
  drawer display, never report filters/selections, assessment or requests.
- Use CRG/reservation hierarchy, compact reservation name/size/region/zone/
  provisioning headers, portal links and shared copy menus. Raw IDs are fallback
  labels for unnamed records, not prominent duplicates for named resources.
- Four centered borderless metrics show own, other and total associated
  instances plus reported reserved capacity. Own means assigned to this resource;
  other means assigned elsewhere. Totals cover all associated-instance evidence,
  not just the visible rows or instances counted in the backing fraction.
  Do not show complete own/other counts when ownership is unresolved.
  Unavailable/incomplete/invalid is never zero.
- One uncollapsed associated list per reservation shows all owned instances
  first, badged This resource, then ten others. Local Show all/Show less appears
  above ten others; reopening restores the initial collapsed list. Rows align
  instance, its VMSS or AKS pool when ownership is known, and allocation state.
- Associated consumers absent from app inventory use names derived from their
  resource IDs (VMSS name / instance ID for scale-set instances), including in
  name-copy actions, and a keyboard-focusable inline warning icon. The ownership
  column stays blank for standalone VM IDs; scale-set instances with unresolved
  ownership show Unknown. Hover text and an accessible label explain the missing
  inventory details without claiming the consumer is outside app scope.
  Do not show a reservation-level warning for this optional metadata gap.
- Matched rows do not repeat placement/CRG or an Instance details expander.
  Unmatched/other-current lists use Instance, Size, Region and Deployment type,
  initially ten rows with independent Show all/Show less. Unmatched rows omit
  redundant VMSS/pool name and menu. Other diagnostics retain local pagination.
- VMSS/pool menus use each AKS instance's specific backing-VMSS reference,
  never the first pool model. Omit unknown actions, not evidence or IDs.
- Show one compact pool/model configuration comparison and genuine instance/
  model differences, not expected agreement or repeated mismatch blocks.
  Absent/unavailable CRG and distinct diagnostics use consistent amber warning
  panels. Do not diagnose unsupported configuration or pending operations.
- Preserve unavailable reported capacity, the explanation when it is assessed
  as zero, failed-operation context, unresolved references and distinct contradictions.
  Provisioning-state messages name the Azure state and, when available, the
  reported reserved units used to assess capacity backing, without calculation
  symbols such as Q. Direct users to the reservation in Azure for operation
  details; do not guess which operation failed or claim unavailable capacity.
  Suppress ordinary unrelated reservations, duplicate counts, redundant
  allocation-unavailable prose and per-reservation backing-contribution prose.
  Consumer allocation labels replace duplicate allocated lists; additional
  allocated IDs absent from associated lists remain diagnostic evidence.
  Quantity-difference warnings show both configured quantity and Azure-reported
  current capacity, identifying reported capacity as the assessment input.
  Do not repeat capacity context in a Technical details section. Keep distinct
  allocation evidence and additional allocated consumers directly under the list.
- No generic disclaimer/Assessment details section or repeated resource list.
  Prerequisites remain in their separate checklist drawer.

### Steps toward full backing

This is a bounded read-only checklist, not comprehensive remediation. It appears
only for Not backed/Partially backed when existing evidence supports an action.
Decorative check marks are not inputs; no step queries Azure or executes changes.

Summarize failed prerequisites in one line and suggest clear configuration
alignment/CRG placement. A matching reservation's advisory capacity target uses
the backend's current-instance count for that reservation plus its count of
other associated instances, including instances outside the report filters.
If configured capacity already meets that target, suggest checking provisioning/
reported capacity instead of another increase.
Creation guidance groups confirmed unmatched instances by CRG, size, region and
zone, only with known compatible placement; regional advice omits zone wording.
The implementation conservatively omits cross-subscription creation targets.
Missing runtime capacity, ambiguous matching/ownership or incomplete membership
must not produce guessed quantities. No speculative scale-out advice or second
assessment calculation.

Drawer focus starts on Close and is trapped/restored. Copy menus support
arrow/Home/End, Escape first, Tab, pointer focus, outside-click and scroll
dismissal. A subsequent Escape closes the drawer. Maintain responsive containment
at 390px, long-list access and touch-visible menu triggers.

## Resource-summary CSV

Export one row per focus resource, not current page or one row per reservation.
Retain identity/type/cluster, subscription, Business Context, group, region,
Deployment, size, decision, prerequisite, configured CRG name and Flexible fields.
Use **Capacity backing status**, **Capacity backing reason**, **Current instances**
and **Backed instances** separately; counts include VMs, unknown is blank and
known zero stays `0`. Labels contain neither internal API status keys nor fractions.

**Matching reservation names** and **Matching reservation IDs** are aligned
semicolon-separated lists ordered/deduplicated by normalized ID. Missing names
leave aligned blank entries rather than dropping known IDs.
The CSV excludes desired-instance counts, power state, and reservation-wide
allocation/association totals. Do not sum shared reservation metrics as resource
totals. No second consumer/reservation export is included.
