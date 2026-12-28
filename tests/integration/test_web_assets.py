from __future__ import annotations

import re
import unittest

import azure.functions as func

from functions.web_bp import WEB_DIR, zzz_spa_fallback


class WebAssetTests(unittest.TestCase):
    def test_coverage_report_values_are_keyboard_focusable(self):
        index = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        tables = re.findall(r'<table class="report-table\b[^"]*"[^>]*>([\s\S]*?)</table>', index)
        self.assertEqual(6, len(tables))
        for table in tables:
            cells = re.findall(r"<td\b([^>]*)>", table)
            self.assertEqual(1, len(cells))
            self.assertIn('tabindex="0"', cells[0])

    def test_coverage_report_headers_expose_sort_state_and_header_scopes(self):
        index = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        tables = re.findall(r'<table class="report-table\b[^"]*"[^>]*>([\s\S]*?)</table>', index)
        self.assertEqual(6, len(tables))
        for table in tables:
            head = re.search(r"<thead>([\s\S]*?)</thead>", table).group(1)
            for attributes, content in re.findall(r"<th\b([^>]*)>([\s\S]*?)</th>", head):
                visual, key = re.search(r"cycleCoverageReportSort\('([^']+)', '([^']+)'\)", content).groups()
                with self.subTest(visual=visual, key=key):
                    self.assertIn('scope="col"', attributes)
                    sort = f"coverageReportSorts.{visual}"
                    self.assertIn(
                        f':aria-sort="{sort}.key === \'{key}\' ? '
                        f'({sort}.direction === \'asc\' ? \'ascending\' : \'descending\') : \'none\'"',
                        attributes,
                    )
                    self.assertIn('class="report-sort-indicator" aria-hidden="true"', content)
            body = re.search(r"<tbody>([\s\S]*?)</tbody>", table).group(1)
            for attributes in re.findall(r"<th\b([^>]*)>", body):
                self.assertIn('scope="row"', attributes)

    def test_odcr_table_loading_placeholders_show_five_rows(self):
        index = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        for table_class in ("coverage-table", "odcr-usage-table", "allocation-events-table"):
            with self.subTest(table=table_class):
                table = re.search(
                    rf'<table class="vm-table {table_class} skeleton-table"[\s\S]*?</table>',
                    index,
                )
                self.assertIsNotNone(table)
                rows = re.search(r'x-for="row in \[([^\]]+)\]"', table.group(0))
                self.assertIsNotNone(rows)
                self.assertEqual(5, len(rows.group(1).split(",")))

    def test_capacity_backing_drawer_and_coverage_columns_keep_allocation_events_independent(self):
        index = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        coverage = index.split('aria-label="Loading resources"', 1)[1].split('<!--', 1)[0]
        self.assertIn("Capacity backing", coverage)
        self.assertNotIn("Desired instances", coverage)
        self.assertNotIn("Power state", coverage)
        self.assertNotIn(">Associated VMs<", coverage)
        self.assertNotIn("matchingCapacityReservationName", coverage)
        self.assertIn("cycleAllocationVmSort('powerState')", index)
        drawer = re.search(
            r'<aside class="details-drawer backing-drawer"[\s\S]*?</aside>', index,
        )
        self.assertIsNotNone(drawer)
        for token in (
            'role="dialog"', 'aria-modal="true"', 'backingDrawerKeydown($event)',
            'x-ref="backingClose"', "backingLooseInstanceLists()",
            "backingReservationConsumers(reservation)", "Additional allocated consumers", "backingConsumersPage(",
        ):
            self.assertIn(token, drawer.group(0))
        self.assertIn('openBackingDetails(vm, $event.currentTarget)', index)
        feature = (WEB_DIR / "js" / "features" / "vm-coverage.js").read_text(encoding="utf-8")
        drawer_actions = feature.split("openBackingDetails(vm,", 1)[1].split("vmFlexibleText(", 1)[0]
        self.assertNotIn("requestJson", drawer_actions)
        self.assertNotIn("fetch(", drawer_actions)

    def test_backing_drawer_refinement_keeps_diagnostics_and_local_zone_controls(self):
        index = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        drawer = re.search(
            r'<aside class="details-drawer backing-drawer"[\s\S]*?</aside>', index,
        ).group(0)
        self.assertIn("backingZoneDisplayMode =", drawer)
        self.assertNotIn("toggleZoneDisplay()", drawer)
        self.assertNotIn("<details open", drawer)
        self.assertNotIn(':open="list.key', drawer)
        self.assertNotIn("This resource: associated instances", drawer)
        self.assertIn('class="backing-own-badge"', drawer)
        self.assertIn('x-show="reservation.other.length > 10"', drawer)
        self.assertIn("'Show less' : 'Show all'", drawer)
        self.assertIn('class="backing-title-row"', drawer)
        self.assertIn('class="backing-resource-row"', drawer)
        self.assertIn("backingAssociatedCount(reservation, 'total')", drawer)
        self.assertNotIn("This resource demand:", drawer)
        self.assertNotIn("Instance details", drawer)
        self.assertNotIn("Model identity", drawer)
        self.assertNotIn('x-text="backingDetailsVm.id"', drawer)
        self.assertNotIn('x-text="reservation.id"', drawer)
        self.assertIn('x-show="reservation.additionalAllocatedIds.length"', drawer)
        self.assertIn("Allocation evidence: ", drawer)
        self.assertNotIn("'Observed allocated consumers ('", drawer)
        self.assertNotIn("Assessment details", drawer)
        self.assertNotIn("Conservative backing contribution", drawer)
        self.assertNotIn("Conservative snapshot backing", drawer)
        self.assertNotIn('x-text="backingDetailsVm.protection.reason"', drawer)
        self.assertNotIn("Other or unresolved reservation references", drawer)
        self.assertNotIn("'Source: '", drawer)
        self.assertNotIn("Backing model configuration", drawer)
        self.assertIn("Steps toward full backing", drawer)
        self.assertIn('class="backing-next-steps-icon"', drawer)
        comparison = drawer.split('<table class="backing-configuration-comparison"', 1)[1].split("</table>", 1)[0]
        self.assertIn('<th scope="col">Resource</th>', comparison)
        self.assertIn('<th scope="col">Configured CRG</th>', comparison)
        self.assertIn("coverageResourceName(backingDetailsVm)", comparison)
        self.assertIn("(backing VMSS)", comparison)
        self.assertIn("resourceTypeIcon(record.configurationLabel", comparison)
        self.assertEqual(2, comparison.count('src="icons/capacity-reservation-groups.svg"'))
        self.assertEqual(2, comparison.count('@click="openBackingCopyMenu(protectionDetails.capacityReservationGroups['))
        self.assertIn('class="backing-step-check" aria-hidden="true"', drawer)
        self.assertIn('<p class="backing-card backing-unmatched"', drawer)
        instance_table = drawer.split('<table class="backing-instance-table"', 1)[1].split("</table>", 1)[0]
        for heading in ("Instance", "Size", "Region", "Deployment type"):
            self.assertIn(f'<th scope="col">{heading}</th>', instance_table)
        self.assertIn(':title="backingConsumer(id).name"', instance_table)
        self.assertIn('x-show="list.key !== \'unmatched\' && backingConsumer(id).parent"', instance_table)
        self.assertIn("backingVisibleConsumers(list.evidence.ids, list.key)", instance_table)
        self.assertIn('x-show="list.evidence.ids.length > 10"', drawer)
        self.assertIn('toggleBackingConsumers(list.key)', drawer)
        self.assertNotIn("Previous instances", drawer)
        self.assertNotIn('type="checkbox"', drawer)
        self.assertLess(drawer.index('backing-summary-status'), drawer.index('openBackingCopyMenu(backingDetailsVm'))
        self.assertNotIn("Reservation capacity context", drawer)
        self.assertNotIn("Associated consumers (reservation-wide)", drawer)
        self.assertNotIn("Allocated consumers (reservation-wide)", drawer)
        self.assertNotIn("Technical details", drawer)
        self.assertNotIn("assessed confirmed quantity", drawer)
        self.assertNotIn("showCapacityContext", drawer)
        for token in (
            'class="resource-more"', "openBackingCopyMenu(", 'aria-haspopup="menu"',
            "backing-parent",
            "backingConsumer(id).model",
            "backingLocationDisplay(reservation)", "reservation.provisioningState",
            "reservation.showAllocationContext", "backingConfigurationDifferences()",
            "backingResourceIssues()", "backingReservationIssues(reservation)",
            "backingUnresolvedReservations(group)", "backing-next-steps",
        ):
            self.assertIn(token, drawer)
        for token in ('role="menu"', 'role="menuitem"', 'copyMenuItem(item)',
                      '@scroll.window.capture="copyMenuScrolled()"'):
            self.assertIn(token, index)
        self.assertEqual(1, index.count('id="resource-copy-menu"'))
        styles = (WEB_DIR / "styles" / "drawers.css").read_text(encoding="utf-8")
        self.assertIn(".backing-drawer { width: min(820px, 100vw); }", styles)
        controls = (WEB_DIR / "styles" / "controls.css").read_text(encoding="utf-8")
        self.assertIn(".resource-more:focus-visible", controls)

    def test_prerequisite_column_follows_coverage_in_table_skeleton_and_export(self):
        index = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        self.assertRegex(
            index,
            r'<th class="coverage-decision-column">ODCR coverage</th>\s*'
            r'<th class="coverage-prerequisite-column">Prerequisite status</th>\s*'
            r'<th class="coverage-crg-column">Capacity Reservation Group</th>\s*'
            r'<th class="reservation-status-column">Capacity backing</th>',
        )
        self.assertRegex(
            index,
            r"cycleVmSort\('odcrCoverage'\)[\s\S]*?</th>\s*"
            r"<th[^>]*>[\s\S]*?cycleVmSort\('odcrSupportabilityStatus'\)[\s\S]*?</th>\s*"
            r"<th[^>]*>[\s\S]*?cycleVmSort\('capacityReservationGroupName'\)[\s\S]*?</th>\s*"
            r"<th[^>]*>[\s\S]*?cycleVmSort\('protection'\)",
        )
        self.assertRegex(
            index,
            r'openCoverageEditor\(vm\)[\s\S]*?</td>\s*<td class="coverage-prerequisite-column">\s*<button[^>]*'
            r'openOdcrDetails\(vm\)[\s\S]*?</td>\s*<td class="coverage-crg-column">[\s\S]*?</td>\s*<td class="reservation-status-column">',
        )
        coverage = (WEB_DIR / "js" / "features" / "vm-coverage.js").read_text(encoding="utf-8")
        self.assertRegex(
            coverage,
            r'\["ODCR coverage",[^\n]+\n\s*\["Prerequisite status",[^\n]+\n\s*'
            r'\["Capacity reservation group",[^\n]+\n\s*\["Capacity backing status",',
        )

    def test_prerequisite_badge_keyboard_activation_does_not_toggle_resource_selection(self):
        index = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        badge = re.search(
            r'<button\b[^>]*@click\.stop="openOdcrDetails\(vm\)"[^>]*>',
            index,
        )
        self.assertIsNotNone(badge)
        self.assertIn("@keydown.enter.stop", badge.group(0))
        self.assertIn("@keydown.space.stop", badge.group(0))
        self.assertNotIn("@keydown.stop", badge.group(0))
        self.assertNotIn("@keydown.enter.prevent", badge.group(0))
        self.assertIn('x-show="requirement.observedValue != null"', index)

    def test_shared_resource_icons_are_served_as_svg(self):
        resources = (WEB_DIR / "js" / "shared" / "resources.js").read_text(encoding="utf-8")
        for asset in set(re.findall(r'"(icons/[^"]+\.svg)"', resources)):
            with self.subTest(asset=asset):
                response = zzz_spa_fallback(func.HttpRequest(
                    method="GET",
                    url=f"http://localhost/{asset}",
                    body=b"",
                    route_params={"path": asset},
                ))
                self.assertEqual(200, response.status_code)
                self.assertEqual("image/svg+xml", response.mimetype)
                self.assertEqual((WEB_DIR / asset).read_bytes(), response.get_body())

    def test_production_entry_loads_real_transport_before_http_helpers(self):
        index = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        transport = (WEB_DIR / "js" / "shared" / "transport.js").read_text(encoding="utf-8")
        self.assertLess(index.index('src="js/shared/transport.js"'), index.index('src="js/shared/http.js"'))
        self.assertIn("const response = await fetch(url, options);", transport)
        self.assertNotIn("createDemoTransport", transport)
        self.assertNotIn('src="demo/', index)
        response = zzz_spa_fallback(func.HttpRequest(
            method="GET",
            url="http://localhost/js/shared/transport.js",
            body=b"",
            route_params={"path": "js/shared/transport.js"},
        ))
        self.assertEqual(200, response.status_code)
        self.assertEqual(transport.encode("utf-8"), response.get_body().replace(b"\r\n", b"\n"))

    def test_alpine_root_uses_automatic_init_only(self):
        index = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        root_tag = re.search(r'<div class="layout"[^>]*>', index)

        self.assertIsNotNone(root_tag)
        self.assertIn('x-data="app()"', root_tag.group(0))
        self.assertNotIn("x-init", root_tag.group(0))

    def test_app_scope_tab_is_wired(self):
        index = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        administration = (WEB_DIR / "js" / "features" / "administration.js").read_text(encoding="utf-8")
        app_js = (WEB_DIR / "app.js").read_text(encoding="utf-8")

        self.assertIn("selectTab('app-scope')", index)
        self.assertIn("tab === 'app-scope'", index)
        self.assertIn("appScopeHealth", index)
        self.assertIn("appScope.modeLabel", index)
        self.assertIn("Administrator guidance", index)
        self.assertIn("get appScopeHealth()", administration)
        self.assertIn("get appScopeResolvedSummary()", administration)
        self.assertIn("async loadAppScope()", administration)
        self.assertIn('requestJson("/api/app_scope")', administration)
        self.assertIn('if (tab === "app-scope") this.loadAppScope();', app_js)

    def test_app_scope_tab_has_loading_and_refresh(self):
        index = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        administration = (WEB_DIR / "js" / "features" / "administration.js").read_text(encoding="utf-8")

        self.assertIn("appScopeLoading: false", administration)
        self.assertIn('@click="loadAppScope()"', index)
        self.assertIn('spinning: appScopeLoading', index)
        self.assertIn('x-show="appScopeLoading"', index)

    def test_role_aware_startup_uses_only_normalized_identity_api(self):
        index = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        app_js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
        notifications = (WEB_DIR / "js" / "features" / "notifications.js").read_text(encoding="utf-8")

        self.assertIn('await this._preferenceInitialization;', app_js)
        self.assertIn('requestJson("/api/me"', app_js)
        self.assertNotIn('/.auth/me', app_js)
        self.assertIn('if (this.user.capabilities.administer)', app_js)
        self.assertIn('if (!this.user.capabilities.administer) return;', notifications)
        self.assertIn('x-show="user.capabilities.administer"', index)
        self.assertIn("switchLocalRole(role)", index)
        self.assertIn("['Admin', 'User', 'None']", index)

    def test_feature_activation_is_loaded_once_and_gates_navigation(self):
        index = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        app_js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
        feature = (
            WEB_DIR / "js" / "features" / "feature-activation.js"
        ).read_text(encoding="utf-8")
        web_bp = (WEB_DIR.parent / "functions" / "web_bp.py").read_text(encoding="utf-8")

        self.assertIn('src="js/features/feature-activation.js"', index)
        self.assertIn("selectTab('features')", index)
        self.assertIn("At least one feature must remain enabled.", index)
        self.assertIn("Allocation Events", index)
        self.assertIn("featureEnabled('odcr')", index)
        self.assertIn("featureEnabled('allocation_events')", index)
        self.assertIn("await this.loadFeatureSnapshot()", app_js)
        self.assertIn('requestJson("/api/features"', feature)
        self.assertNotIn("setInterval", feature)
        self.assertIn("this.adminFeatures = this.adminFeatures.map", feature)
        self.assertNotIn("this.featureSnapshot =", feature.split("async setFeatureEnabled", 1)[1])
        self.assertIn('"js/features/feature-activation.js"', web_bp)

    def test_allocation_events_vm_inventory_is_wired_to_shared_table_architecture(self):
        index = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        app_js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
        scope_js = (WEB_DIR / "js" / "features" / "scope.js").read_text(encoding="utf-8")
        feature = (WEB_DIR / "js" / "features" / "allocation-events.js").read_text(encoding="utf-8")
        web_bp = (WEB_DIR.parent / "functions" / "web_bp.py").read_text(encoding="utf-8")

        self.assertIn('go(\'allocation-events\')', index)
        self.assertIn('page === \'allocation-events\'', index)
        self.assertIn('src="js/features/allocation-events.js"', index)
        self.assertIn('hash === "allocation-events"', app_js)
        self.assertIn("createAllocationEventsFeature()", app_js)
        self.assertIn('this.page === "allocation-events"', scope_js)
        self.assertIn("loadAllocationEventVms(true)", scope_js)
        self.assertIn('requestJson("/api/allocation-events/vms"', feature)
        self.assertIn("seedResourceTableFilterOptions(", feature)
        self.assertIn("filterTableRows(", feature)
        self.assertIn("searchTableRows(", feature)
        self.assertIn("sortTableRows(", feature)
        self.assertIn("paginateTableRows(", feature)
        self.assertIn('"js/features/allocation-events.js"', web_bp)
        self.assertIn(
            '<th class="tooltip-header" :aria-sort="allocationVmSort.key === \'deploymentType\'',
            index,
        )
        self.assertEqual(index.count('class="vm-table allocation-events-table'), 2)
        self.assertIn('class="odcr-usage-controls allocation-events-controls"', index)
        self.assertIn('aria-label="Allocation success period"', index)
        self.assertIn("<span>Allocation failures only</span>", index)
        self.assertIn("<span>VMs with failures only</span>", index)
        self.assertIn("cycleAllocationVmSort('allocationSuccess')", index)
        self.assertIn('class="allocation-success-cell"', index)
        self.assertIn("allocationVmLastAllocationText(vm)", index)
        self.assertIn("allocationVmLastFailureText(vm)", index)
        self.assertIn("openAllocationTimeline(vm, $event.currentTarget)", index)
        self.assertIn('id="allocation-timeline-title"', index)
        self.assertIn("allocationTimelineGroups", index)
        self.assertIn("allocationTimelineDetailEntries(event)", index)
        self.assertIn("allocationTimelineZoneDisplay(event)", index)
        self.assertIn("allocationTimelineErrorJson(event)", index)
        self.assertIn("event.error.hasAllocationFailure", index)
        self.assertIn("View details JSON", index)
        self.assertIn("Deployment zones", index)
        self.assertIn("event.recipe === 'current-state'", index)
        self.assertIn('requestJson("/api/allocation-events/timeline"', feature)
        self.assertIn("_allocationTimelineRequests.cancel()", feature)
        self.assertIn('allocationVmPeriod: "30d"', feature)
        self.assertIn("allocationVmConfirmedFailuresOnly: true", feature)
        self.assertIn("allocationVmFailuresOnly: false", feature)
        self.assertIn("toggleAllocationVmFailuresOnly()", feature)
        self.assertIn("confirmedAllocationFailures", feature)
        self.assertIn("formatDateTimeWithTimeZone", feature)
        self.assertIn("Intl.DateTimeFormat().resolvedOptions().timeZone", app_js)

        vm_styles = (WEB_DIR / "styles" / "vm-coverage.css").read_text(encoding="utf-8")
        self.assertRegex(
            vm_styles,
            r"\.allocation-events-table th:first-child,\s*"
            r"\.allocation-events-table td:first-child \{[^}]*"
            r"width: 230px;[^}]*min-width: 230px;[^}]*max-width: 230px;",
        )
        self.assertRegex(
            vm_styles,
            r"\.allocation-events-table th:nth-child\(2\),\s*"
            r"\.allocation-events-table td:nth-child\(2\) \{[^}]*left: 230px;",
        )
        self.assertIn(".allocation-period-switch", vm_styles)
        self.assertIn(".allocation-success-counts", vm_styles)
        self.assertIn(".allocation-success-rate", vm_styles)

        drawer_styles = (WEB_DIR / "styles" / "drawers.css").read_text(encoding="utf-8")
        self.assertIn(".allocation-timeline-drawer", drawer_styles)
        self.assertIn(".allocation-timeline-rail::after", drawer_styles)
        self.assertIn(".allocation-timeline-gap", drawer_styles)

    def test_global_filter_scroll_ownership_is_bounded(self):
        base_styles = (WEB_DIR / "styles" / "base.css").read_text(encoding="utf-8")

        self.assertRegex(base_styles, r"\.scope-menu \{[^}]*overflow: clip;")
        self.assertRegex(
            base_styles,
            r"\.scope-options \{[^}]*max-height: 240px;[^}]*overflow-y: auto;",
        )

    def test_coverage_name_is_a_portal_link_with_accessible_resource_type_icon(self):
        index = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        name_cell = re.search(
            r'<tr class="vm-selectable-row"[\s\S]*?<td>\s*<span class="resource-name resource-cell-name">([\s\S]*?)</td>',
            index,
        )
        self.assertIsNotNone(name_cell)
        self.assertNotIn("<details", name_cell.group(1))
        self.assertIn('<a x-bind="tableResourceLink(vm.id)" :title="coverageResourceName(vm)" x-text="coverageResourceName(vm)"></a>', name_cell.group(1))
        self.assertIn(':alt="coverageResourceTypeLabel(vm)"', name_cell.group(1))

    def test_coverage_editor_keeps_decision_controls_without_resource_details(self):
        index = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        drawer = re.search(
            r'<aside class="details-drawer coverage-editor"[\s\S]*?</aside>',
            index,
        )
        self.assertIsNotNone(drawer)
        markup = drawer.group(0)
        self.assertIn(':alt="coverageResourceTypeLabel(coverageEditorVm)"', markup)
        self.assertIn('coverageResourceName(coverageEditorVm)', markup)
        self.assertNotIn("<dl", markup)
        self.assertNotIn("coverageIdentityDetails", markup)
        self.assertNotIn("Resource ID", markup)
        self.assertNotIn("typeDetails", markup)
        self.assertIn('id="coverage-decision-label"', markup)
        self.assertIn('id="coverage-priority-label"', markup)
        self.assertIn('id="coverage-note"', markup)

    def test_coverage_crg_warning_is_an_accessible_drawer_action(self):
        index = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        styles = (WEB_DIR / "styles" / "vm-coverage.css").read_text(encoding="utf-8")
        warning = re.search(
            r'<button type="button" x-show="coverageCrgWarning\(vm\)"[\s\S]*?</button>', index,
        )
        self.assertIsNotNone(warning)
        markup = warning.group(0)
        self.assertIn('class="coverage-crg-warning"', markup)
        self.assertIn("&#x26A0;&#xFE0F;", markup)
        self.assertIn(':aria-label="coverageCrgWarning(vm)"', markup)
        self.assertIn('@focus="showCoverageCrgTooltip(vm, $el)"', markup)
        self.assertIn('@keydown.escape.stop="hideCoverageCrgTooltip()"', markup)
        self.assertIn('@click.stop="hideCoverageCrgTooltip(); openBackingDetails(vm, $event.currentTarget)"', markup)
        self.assertIn('@keydown.enter.stop @keydown.space.stop', markup)
        self.assertIn('>Capacity Reservation Group <span', index)
        self.assertRegex(styles, r"\.coverage-crg-popover \{[^}]*white-space: pre-line;")

    def test_coverage_table_name_and_crg_have_tooltips_and_shared_copy_actions(self):
        index = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        table = index.split('<table class="vm-table coverage-table">', 1)[1].split("</table>", 1)[0]
        self.assertIn(':title="coverageResourceName(vm)"', table)
        self.assertIn(':title="vm.capacityReservationGroupName || \'Unavailable name\'"', table)
        self.assertIn('src="icons/capacity-reservation-groups.svg"', table)
        self.assertIn('copyMenuTrigger(backingCopyItems(vm), coverageResourceName(vm))', table)
        self.assertIn('openBackingCopyMenu({id: vm.capacityReservationGroupId, name: vm.capacityReservationGroupName}', table)
        for column in ("coverage-decision-column", "coverage-prerequisite-column", "coverage-crg-column"):
            self.assertIn(f'<td class="{column}">', table)
            self.assertIn(f'<th class="{column}"', table)

    def test_odcr_tables_share_subscription_and_resource_actions(self):
        index = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        for table_class, record in (
            ("coverage-table", "vm"), ("odcr-usage-table", "detail.row"),
            ("allocation-events-table", "vm"),
        ):
            with self.subTest(table=table_class):
                table = re.search(
                    rf'<table class="vm-table {table_class}"[\s\S]*?</table>', index,
                )
                self.assertIsNotNone(table)
                self.assertIn(f'tableResourceLink({record}.id)', table.group(0))
                self.assertNotIn("tableSubscriptionLink", table.group(0))
                self.assertIn(
                    f'<span class="resource-label" :title="{record}.subscriptionName || {record}.subscriptionId"',
                    table.group(0),
                )
                self.assertIn(
                    f'x-text="{record}.subscriptionName || {record}.subscriptionId"></span>',
                    table.group(0),
                )
                self.assertIn(f'copyMenuTrigger(tableSubscriptionCopyItems({record})', table.group(0))
        self.assertEqual(1, index.count('id="resource-copy-menu"'))
        self.assertIn('@keydown="copyMenuKeydown($event)"', index)
        for anchor in re.findall(r"<a\b[^>]+>", index):
            if 'href="https://' in anchor or ':href="resourcePortalUrl(' in anchor:
                with self.subTest(anchor=anchor):
                    self.assertIn('target="_blank"', anchor)
                    self.assertIn('rel="noopener noreferrer"', anchor)

    def test_coverage_compact_reports_keep_semantic_tables_and_responsive_charts(self):
        index = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        coverage_styles = (WEB_DIR / "styles" / "vm-coverage.css").read_text(encoding="utf-8")
        responsive_styles = (WEB_DIR / "styles" / "responsive.css").read_text(encoding="utf-8")

        self.assertIn("coverage-legend-table", index)
        self.assertIn('class="coverage-legend-bullet"', index)
        self.assertIn('x-ref="coverageMarkingGroupedChart"', index)
        self.assertIn('x-ref="coveragePrerequisitesGroupedChart"', index)
        self.assertIn('x-ref="coverageAssociationGroupedChart"', index)
        self.assertIn('x-ref="coverageAssociationChart"', index)
        self.assertIn('x-ref="coverageUnassociationGroupedChart"', index)
        self.assertIn('x-ref="coverageUnassociationChart"', index)
        self.assertIn('class="coverage-report-block coverage-required-block"', index)
        self.assertIn('class="coverage-report-block coverage-not-required-block"', index)
        self.assertIn("ODCR Required", index)
        self.assertIn("ODCR not Required", index)
        self.assertIn("coverage-category-facets", index)
        self.assertIn('role="group" aria-label="ODCR Required coverage categories"', index)
        self.assertIn("coverageCategoryCount('required:undefined') > 0", index)
        self.assertIn("Required - Undefined", index)
        self.assertIn("setCoverageFacet('categories', 'coverageCategory', 'required:high', $event)", index)
        self.assertIn("setCoverageFacet('categories', 'coverageCategory', 'not_required', $event)", index)
        self.assertIn("moveCoverageUnmarked('required')", index)
        self.assertIn("moveCoverageUnmarked('not_required')", index)
        self.assertIn('aria-label="Move Unmarked to ODCR Required"', index)
        self.assertIn('aria-label="Move Unmarked to ODCR not Required"', index)
        self.assertNotIn("localStorage", (WEB_DIR / "js" / "features" / "vm-coverage.js").read_text(encoding="utf-8"))
        self.assertNotIn('type="checkbox" class="coverage-category', index)
        self.assertIn('class="coverage-compact-legend"', index)
        self.assertIn('class="coverage-none-visual"', index)
        self.assertIn('class="report-table coverage-association-table"', index)
        self.assertIn("coverageReportTitle('ODCR Association')", index)
        self.assertNotIn("coverage-review-indicator", index)
        self.assertNotIn("coverage-association-summary", index)
        unknown_controls = re.findall(r"[^\n]+Unknown configuration</span></button>", index)
        self.assertEqual(4, len(unknown_controls))
        for control in unknown_controls:
            tile = "unassociation" if "setCoverageFacet('unassociation'" in control else "coverage"
            self.assertIn(
                f'x-show="coverageReportView?.{tile}?.total?.notEvaluatedReferenceCount > 0"',
                control,
            )
        unassociation_controls = re.findall(
            r"[^\n]+setCoverageFacet\('unassociation', 'association', '(?:not_configured|configured)'[^\n]+",
            index,
        )
        self.assertEqual(4, len(unassociation_controls))
        for control in unassociation_controls:
            color = "good" if "'not_configured'" in control else "bad"
            self.assertIn(f'class="coverage-legend-bullet {color}"', control)
        self.assertIn('class="report-table coverage-unassociation-table"', index)
        self.assertNotIn("ODCR Coverage Decision Alignment", index)
        self.assertIn("setCoverageFacet('coverage', 'dimension', row.key, $event)", index)
        self.assertIn("setCoverageFacet('marking', 'dimension', row.key, $event)", index)
        self.assertIn("setCoverageFacet('prerequisites', 'dimension', row.key, $event)", index)
        controls = re.search(r'<div class="coverage-report-controls">([\s\S]*?)</div>', index)
        self.assertIsNotNone(controls)
        self.assertLess(controls.group(1).find("coverage-clear"), controls.group(1).find("coverage-matrix-group-by"))
        self.assertIn('x-show="hasCoverageReportSelections"', controls.group(1))
        self.assertIn("Clear report filters.", controls.group(1))
        self.assertIn("coverageActiveFiltersText", controls.group(1))
        self.assertIn("&#8630;", controls.group(1))
        association_header = re.search(
            r'<table class="report-table coverage-association-table"[\s\S]*?<thead><tr>([\s\S]*?)</tr></thead>',
            index,
        )
        self.assertIsNotNone(association_header)
        self.assertNotIn(">VMs<", association_header.group(1))
        self.assertNotIn(">Review<", association_header.group(1))
        self.assertEqual(2, len(re.findall(r"<th\b", association_header.group(1))))
        self.assertLess(association_header.group(1).find("coverageReportGroupLabel"), association_header.group(1).find(">Configured<"))
        unassociation_header = re.search(
            r'<table class="report-table coverage-unassociation-table"[\s\S]*?<thead><tr>([\s\S]*?)</tr></thead>',
            index,
        )
        self.assertIsNotNone(unassociation_header)
        self.assertNotIn(">VMs<", unassociation_header.group(1))
        self.assertNotIn(">Review<", unassociation_header.group(1))
        self.assertIn(">Not configured<", unassociation_header.group(1))
        self.assertIn("row.assignedReferenceCount + ' / ' + row.referenceCount", index)
        self.assertIn("row.unassociatedReferenceCount + ' / ' + row.referenceCount", index)
        self.assertNotIn("coverage-mini-pie-label", index)
        self.assertIn("Capacity backing", index)
        self.assertIn("report-table-two-column", index)
        self.assertIn('class="report-sort-label"', index)
        self.assertIn('title="Unsupported or unknown resources"', index)
        self.assertIn("Unsup. or unkn. resources", index)
        self.assertNotIn("Hide fully supported rows", index)
        self.assertIn("Coverage decision status", index)
        self.assertIn("Decision recorded", index)
        self.assertIn(".coverage-compact-report", coverage_styles)
        self.assertIn("grid-template-columns: 108px minmax(0, 1fr)", coverage_styles)
        self.assertIn(".coverage-none-visual", coverage_styles)
        self.assertIn(".coverage-association-table", coverage_styles)
        self.assertIn("grid-template-columns: repeat(3, minmax(0, 1fr))", coverage_styles)
        self.assertIn('"required required not-required"', coverage_styles)
        self.assertIn('"required required marking"', coverage_styles)
        self.assertIn(".coverage-marking-tile { grid-area: marking; background: var(--surface); }", coverage_styles)
        self.assertIn("grid-template-rows: calc((100% + 34px) / 2) calc((100% - 34px) / 2)", coverage_styles)
        self.assertIn(".coverage-marking-tile .report-table thead th { background: var(--surface); }", coverage_styles)
        self.assertNotIn(".coverage-marking-grouped .report-table { font-size: 10px; }", coverage_styles)
        self.assertRegex(
            coverage_styles,
            r"\.coverage-none-visual \{[^}]*align-items: center;",
        )
        self.assertIn(".coverage-report-tile > .report-table-scroll { max-height: calc(100% - 31px); }", coverage_styles)
        self.assertIn('formatter: "{d}%"', (WEB_DIR / "js" / "features" / "vm-coverage-charts.js").read_text(encoding="utf-8"))
        self.assertIn(".report-table-two-column thead th:last-child .report-sort-header", coverage_styles)
        self.assertRegex(
            responsive_styles,
            r"@media \(max-width: 640px\)[\s\S]*?\.coverage-clear \{ flex: 1 0 100%; \}",
        )
        self.assertRegex(
            responsive_styles,
            r"@media \(max-width: 1180px\)[\s\S]*?\.coverage-compact-chart, \.coverage-compact-visual \{ display: none; \}",
        )

    def test_all_local_stylesheets_are_served_as_css(self):
        index = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        stylesheets = re.findall(
            r'<link\b[^>]*\brel="stylesheet"[^>]*\bhref="([^"]+)"',
            index,
        )

        self.assertEqual(
            [
                "styles/base.css",
                "styles/controls.css",
                "styles/vm-coverage.css",
                "styles/drawers.css",
                "styles/odcr-plan.css",
                "styles/odcr-simulation.css",
                "styles/responsive.css",
            ],
            stylesheets,
        )

        for stylesheet in stylesheets:
            with self.subTest(stylesheet=stylesheet):
                request = func.HttpRequest(
                    method="GET",
                    url=f"http://localhost/{stylesheet}",
                    headers={},
                    params={},
                    route_params={"path": stylesheet},
                    body=b"",
                )
                response = zzz_spa_fallback(request)

                self.assertEqual(200, response.status_code)
                self.assertEqual("text/css", response.mimetype)
                self.assertNotIn(b"<!DOCTYPE html>", response.get_body())

    def test_all_local_scripts_are_served_as_javascript(self):
        index = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        scripts = re.findall(r'<script(?:\s+defer)?\s+src="([^"]+)"', index)

        self.assertIn("app.js", scripts)
        self.assertIn("js/features/administration.js", scripts)
        self.assertIn("js/features/data-collection.js", scripts)
        self.assertIn("js/features/coverage-editor.js", scripts)
        self.assertIn("js/features/coverage-report-model.js", scripts)
        self.assertIn("js/features/notifications.js", scripts)
        self.assertIn("js/features/odcr-usage-model.js", scripts)
        self.assertIn("js/features/odcr-usage.js", scripts)
        self.assertIn("js/features/odcr-plan.js", scripts)
        self.assertIn("js/features/odcr-simulation.js", scripts)
        self.assertIn("js/features/scope.js", scripts)
        self.assertIn("js/features/vm-coverage.js", scripts)
        self.assertIn("js/features/vm-coverage-charts.js", scripts)
        self.assertIn("js/shared/resources.js", scripts)
        self.assertIn("js/shared/http.js", scripts)
        self.assertIn("js/shared/echarts-adapter.js", scripts)
        self.assertIn("js/shared/csv.js", scripts)
        self.assertIn("js/shared/preference-store.js", scripts)
        self.assertIn("js/shared/report-model.js", scripts)
        self.assertIn("js/shared/tables.js", scripts)

        for script in scripts:
            with self.subTest(script=script):
                request = func.HttpRequest(
                    method="GET",
                    url=f"http://localhost/{script}",
                    headers={},
                    params={},
                    route_params={"path": script},
                    body=b"",
                )
                response = zzz_spa_fallback(request)

                self.assertEqual(200, response.status_code)
                self.assertEqual("application/javascript", response.mimetype)
                self.assertNotIn(b"<!DOCTYPE html>", response.get_body())

    def test_unknown_frontend_path_falls_back_to_index(self):
        request = func.HttpRequest(
            method="GET",
            url="http://localhost/odcr/usage",
            headers={},
            params={},
            route_params={"path": "odcr/usage"},
            body=b"",
        )

        response = zzz_spa_fallback(request)

        self.assertEqual(200, response.status_code)
        self.assertEqual("text/html", response.mimetype)
        self.assertIn(b'<div class="layout" x-data="app()"', response.get_body())


if __name__ == "__main__":
    unittest.main()
