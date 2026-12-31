# Coverage browser checks

Checks to do by hand after a change to ODCR Coverage, because automated tests don't show the
rendered page. The [demo guide](../../demo/README.md#validation) has a shorter list for the
whole demo.

Use only a newly built [demo](../../demo/README.md) or repository fixtures, never an app
connected to Azure. Allocation Events needs a synthetic harness, because the demo turns that
page off.

## Checklist

1. Verify all resource types/backing categories, independent prerequisites and
   association, one resource per pool/model aggregate, and no VM/Unknown/empty
   fraction. Exercise type/zone/Flexible filters, grouping, CSV and checked-row
   clearing against full filtered populations.
2. In grouped and None modes, filter/clear facets and toggle the same pie slice
   twice with animations enabled. Verify actual slice translation and emphasis
   reset. Unknown legends must depend on their own tile; Association has no
   Review; Unassociation colors are green absent/red configured/amber unknown.
3. Hover every grouped pie segment near the desktop breakpoint; tooltips wrap
   and long legends/tables scroll locally without whole-tile scrollbars.
4. Open VM/VMSS/pool backing drawers by badge and AKS warning, with keyboard and
   pointer. Verify title hierarchy, complete/unavailable/incomplete/invalid
   evidence, consistent warning panels, compact comparison, unresolved references
   and preserved contradictions, without requests on open.
5. Test 0/9/10/11/60 other consumers and more than 25 owned consumers: all owned
   rows remain visible, only others are capped, and local disclosure resets.
   Test unmatched/other-current lists at 0/10/11/61 rows independently; full counts
   remain unchanged. Preserve additional allocated-but-not-associated IDs.
6. Exercise bounded next steps: prerequisite/configuration guidance, regional/
   zonal placement, known unmatched reservation creation, shared-pressure target,
   and sufficient-configured/insufficient-reported advice. Missing or ambiguous
   evidence must not produce guessed quantities; no step mutates assessment.
7. Test long names, name/ID copy actions and clipboard failures across Coverage,
   both Usage views/expanded child reservations, and synthetic Allocation Events.
   Resource links open safely without selecting/expanding rows; subscription
   names never link. The demo disables fictional portal destinations.
8. Check menu arrow/Home/End, pointer focus, Escape first, Tab/Shift+Tab,
   outside-click/scroll dismissal, drawer ownership/trapping and return focus.
   Drawer Log/Phy must not alter report mode, filters or selections.
9. At desktop and 390px, check table headers/fractions with varying Business
   Context columns, drawer containment, touch-visible copy triggers, five loading
   rows with shared stagger, reduced motion, empty/error states and console errors.
   Audit chart summaries and sort announcements with assistive technology.

## Speed

After a change to how Coverage prepares or filters its data, measure it with many rows:

1. Copy synthetic rows with new IDs, and prepare them with `prepareCoveragePrerequisites`.
2. Time three local rebuilds and three filter actions. Clear the filter and wait between them.
3. Measure the handler and the next Alpine tick separately, and count chart updates.

Compare with the [tested size](../decisions/0001-interactive-reporting-stack.md#revisit-triggers).

## Never checked

Announcements of screen readers, clipboard permissions of the browser, and real touch
devices.
