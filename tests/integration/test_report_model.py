from __future__ import annotations

import json
import shutil
import subprocess
import unittest

from functions.web_bp import WEB_DIR


@unittest.skipUnless(shutil.which("node"), "Node.js is required for frontend model tests")
class ReportModelTests(unittest.TestCase):
    def test_shared_resource_actions_support_subscriptions_and_keyboard_without_coverage(self):
        result = self.run_model_scenario("""
const assert = require("node:assert/strict");
const actions = createResourceActionsFeature();
const subscription = {subscriptionName:"Synthetic subscription",subscriptionId:"synthetic-sub"};
assert.deepEqual(tableSubscriptionCopyItems(subscription), [
  {label:"subscription name",value:"Synthetic subscription"},
  {label:"subscription ID",value:"synthetic-sub"},
]);
assert.deepEqual(tableSubscriptionCopyItems({subscriptionId:"id-only"}), [
  {label:"subscription ID",value:"id-only"},
]);
assert.equal(tableResourceLink("/synthetic/resource").target, "_blank");
assert.equal(tableResourceLink("/synthetic/resource").rel, "noopener noreferrer");
let focused;
const control = (name, inMenu = false) => ({
  isConnected:true, focus:()=>{focused=name;}, getClientRects:()=>[{}],
  closest:selector=>inMenu && selector === ".resource-copy-menu" ? {} : null,
});
const first=control("first",true), last=control("last",true);
const trigger=control("trigger");
trigger.getBoundingClientRect=()=>({left:80,right:104,top:80,bottom:104});
const before=control("before"), after=control("after");
actions.$root={querySelectorAll:()=>[before,trigger,after]};
actions.$refs={copyMenu:{querySelector:()=>first,querySelectorAll:()=>[first,last]}};
actions.$nextTick=fn=>fn();
global.window={innerWidth:390,innerHeight:844};
const items=tableSubscriptionCopyItems(subscription);
const binding=actions.copyMenuTrigger(items,subscription.subscriptionName);
binding["@click.stop"].call(actions,{currentTarget:trigger});
assert.equal(focused,"first");
assert.deepEqual(actions.copyMenu.items,items);
const key=(value,target=first,shiftKey=false)=>{
  const event={key:value,target,shiftKey,preventDefault(){this.prevented=true;},stopPropagation(){this.stopped=true;}};
  assert.equal(actions.copyMenuKeydown(event),true);
  assert.ok(event.prevented);
  return event;
};
key("ArrowUp"); assert.equal(focused,"last");
key("Home",last); assert.equal(focused,"first");
key("End"); assert.equal(focused,"last");
key("Tab",last); assert.equal(focused,"after"); assert.equal(actions.copyMenu,null);
actions.openCopyMenu(items,trigger);
key("Tab",first,true); assert.equal(focused,"before");
actions.openCopyMenu(items,trigger);
assert.ok(key("Escape").stopped); assert.equal(focused,"trigger");
assert.equal(actions.copyMenu,null);
let available=false;
const live=actions.actionMenuTrigger(()=>[{label:"Flush",disabled:!available,action(){}}],"Synthetic");
available=true;
live["@click.stop"].call(actions,{currentTarget:trigger});
assert.equal(actions.copyMenu.items[0].disabled,false);
actions.closeCopyMenu();
assert.throws(()=>actions.openCopyMenu([{label:"invalid",value:undefined}],trigger),/nonempty text/);
assert.throws(()=>actions.openCopyMenu([{label:"",value:"synthetic"}],trigger),/nonempty text/);
console.log(JSON.stringify({checked:true}));
""", scripts=["js/shared/resources.js", "js/shared/tables.js"])
        self.assertTrue(result["checked"])

    def test_observed_backend_inventory_drives_existing_drawer_and_checklist(self):
        from services.odcr_coverage import apply_odcr_eligibility, project_vm_list_row, vm_list_metadata
        from services.odcr_protection import assess_protection
        from tests.services.test_odcr_coverage import model, children

        row = model(count=1, modelConfiguration={"virtualMachineProfile": {}})
        details = assess_protection([row], [], children(4, configuration={}))
        apply_odcr_eligibility([row])
        payload = {
            "count": 1, "metadata": vm_list_metadata(),
            "value": [project_vm_list_row(row)], "protectionDetails": details,
        }
        result = self.run_model_scenario("const data = " + json.dumps(payload) + """;
const assert = require("node:assert/strict");
validateCoverageProtection(data);
const prepared = prepareCoveragePrerequisites(data.value, data.metadata);
const feature = testVmCoverageFeature();
feature.vms = prepared.rows;
feature.vmMetadata = prepared.metadata;
feature.protectionDetails = data.protectionDetails;
global.requestJson = () => { throw new Error("Drawer must not request Azure"); };
const original = JSON.stringify(data);
const row = feature.vms[0];
feature.openBackingDetails(row);
assert.equal(feature.vms.length, 1);
assert.equal(feature.backingLabel(row), "Not backed");
assert.equal(feature.backingFraction(row), "At least 0/4");
assert.equal(feature.backingLooseInstanceLists()[0].evidence.state, "complete");
assert.equal(feature.backingLooseInstanceLists()[0].evidence.ids.length, 4);
assert.ok(feature.backingNextSteps().some(step => step.text.startsWith("Assign this resource to a regional CRG")));
assert.equal(JSON.stringify(data), original);
feature.closeBackingDetails();
console.log(JSON.stringify({checked:true}));
""", scripts=["js/shared/http.js", "js/features/coverage-report-model.js", "js/features/vm-coverage.js"])
        self.assertTrue(result["checked"])

    def test_schema_five_details_references_counts_and_retired_fields_are_strict(self):
        result = self.run_model_scenario("""
const assert = require("node:assert/strict");
const source = require(require("path").join(process.cwd(), "demo", "generate-fixtures.js")).generateFixtures().coverage;
validateCoverageProtection(source);
const mutations = [
  (data) => data.metadata.schemaVersion = 4,
  (data) => delete data.protectionDetails,
  (data) => delete data.protectionDetails.resources[data.value[0].id],
  (data) => data.value[0].protection.status = "successful",
  (data) => data.value[0].protection.currentInstanceCount = -1,
  (data) => data.value[0].protection.backedInstanceCount = 99,
  (data) => data.value[0].protection.backedInstanceCount = undefined,
  (data) => data.value[0].configuredAssociation = {status:"unknown"},
  (data) => data.value[0].reservationStatus = "Allocated, within capacity",
  (data) => data.value[0].powerState = "VM running",
  (data) => data.value[0].typeDetails.desiredInstanceCount = 0,
  (data) => data.protectionDetails.resources[data.value[0].id].instanceIds.ids = ["/subscriptions/no-instance"],
  (data) => Object.values(data.protectionDetails.capacityReservations)[0].associatedInstanceIds.state = "successful",
  (data) => Object.values(data.protectionDetails.capacityReservations)[0].currentCapacity = true,
  (data) => Object.values(data.protectionDetails.capacityReservations)[0].powerState = "VM running",
  (data) => { data.value.push(structuredClone(data.value[0])); data.count++; },
  (data) => delete data.protectionDetails.resources[data.value[0].id].id,
  (data) => data.protectionDetails.extra = {},
  (data) => data.value[0].context = { powerState: "VM running" },
  (data) => Object.values(data.protectionDetails.resources)[0].issues.push({
    code: "synthetic", field: null, message: "Synthetic", relatedIds: [], extra: true,
  }),
  (data) => Object.values(Object.values(data.protectionDetails.resources)
    .find((record) => Object.keys(record.contributions).length).contributions)[0].extra = true,
  (data) => Object.assign(Object.values(Object.values(data.protectionDetails.resources)
    .find((record) => Object.keys(record.contributions).length).contributions)[0],
    { currentInstanceCount: 1, backedInstanceCount: 2 }),
  (data) => {
    const record = Object.values(data.protectionDetails.resources)[0];
    record.unmatchedInstanceIds.ids = [Object.keys(data.protectionDetails.instances)
      .find((id) => !record.instanceIds.ids.includes(id))];
  },
  (data) => {
    const record = Object.values(data.protectionDetails.resources).find((record) => record.modelIds.ids.length);
    data.protectionDetails.models[record.modelIds.ids[0]].ownerResourceId =
      Object.keys(data.protectionDetails.resources).find((id) => id !== record.id);
  },
  (data) => {
    const model = Object.values(data.protectionDetails.models).find((model) => model.instanceIds.ids.length);
    data.protectionDetails.instances[model.instanceIds.ids[0]].modelId = null;
  },
  (data) => delete Object.values(data.protectionDetails.instances)[0].latestModelApplied,
  (data) => data.protectionDetails.instances[Object.keys(data.protectionDetails.instances)[0]] = null,
];
for (const mutate of mutations) {
  const data = structuredClone(source);
  mutate(data);
  assert.throws(() => validateCoverageProtection(data), /ODCR protection contract error/);
}
console.log(JSON.stringify({ cases: mutations.length }));
""", scripts=["js/features/coverage-report-model.js"])
        self.assertEqual(27, result["cases"])

    def test_backing_drawer_csv_and_filter_use_shared_assessment_without_requests(self):
        result = self.run_model_scenario("""
const assert = require("node:assert/strict");
const fixture = require(require("path").join(process.cwd(), "demo", "generate-fixtures.js")).generateFixtures().coverage;
validateCoverageProtection(fixture);
const feature = testVmCoverageFeature();
const prepared = prepareCoveragePrerequisites(fixture.value, fixture.metadata);
feature.vms = prepared.rows;
feature.vmMetadata = prepared.metadata;
feature.protectionDetails = fixture.protectionDetails;
feature.scheduleCoverageReportCharts = () => {};
global.requestJson = () => { throw new Error("Opening/filtering must not request Azure"); };
feature.syncVmBusinessContextFilters();
feature.seedVmFilterOptions(feature.vms);
feature.rebuildVmView();
let restoredFocus = false;
const aggregate = feature.vms.find(row => row.protection.status === "partially_protected");
assert.ok(aggregate);
feature.openBackingDetails(aggregate, {focus() { restoredFocus = true; }});
assert.match(feature.backingFraction(aggregate), /^At least \\d+\\/\\d+$/);
assert.ok(feature.backingDrawerGroups.length);
assert.equal(feature.backingLabel(aggregate), "Partially backed");
const names = feature.matchingReservations(aggregate);
assert.deepEqual(names.map(record=>record.id), [...names.map(record=>record.id)].sort());
feature.closeBackingDetails();
assert.ok(restoredFocus);
const filter = feature.vmFilters.find(item=>item.key === "protection");
filter.selected = ["not_protected", "partially_protected"];
feature.rebuildVmView();
assert.ok(feature.filteredVms.every(row=>filter.selected.includes(row.protection.status)));
feature.cycleVmSort("protection");
const ranks = feature.filteredVms.map(row=>COVERAGE_BACKING_STATUSES.findIndex(item=>item.value === row.protection.status));
assert.deepEqual(ranks, [...ranks].sort((a,b)=>a-b));
feature.resetLocalVmFilters();
let exported;
global.downloadCsv = (_name, columns, rows) => exported = rows.map(row=>
  Object.fromEntries(columns.map(([key,get])=>[key,get(row)])));
feature.exportVmsCsv();
assert.equal(exported.length, fixture.value.length);
for (const [index,row] of exported.entries()) {
  assert.equal(row["Capacity backing status"], feature.backingLabel(feature.filteredVms[index]));
  assert.ok(!("Power state" in row));
  assert.ok(!("Desired instances" in row));
  assert.ok(!("Allocation" in row));
  assert.equal(row["Current instances"], feature.filteredVms[index].protection.currentInstanceCount);
}
const unknown = feature.vms.find(row=>row.protection.status === "unknown");
assert.equal(feature.backingFraction(unknown), "");
const zero = feature.vms.find(row=>row.protection.status === "no_current_instances");
assert.equal(feature.backingFraction(zero), "");
assert.equal(feature.evidenceCount({state:"complete", ids:[]}), "0");
assert.equal(feature.evidenceCount({state:"unavailable", ids:[]}), "Unavailable");
assert.equal(feature.evidenceCount({state:"incomplete", ids:["known"]}), "Incomplete (1 known)");
assert.deepEqual(feature.backingConsumersPage(Array.from({length:60},(_,i)=>i), "test"), Array.from({length:25},(_,i)=>i));
feature.changeBackingConsumersPage("test", 1, 60);
assert.equal(feature.backingConsumersPage(Array.from({length:60},(_,i)=>i), "test")[0], 25);
console.log(JSON.stringify({checked:true}));
""", scripts=["js/shared/http.js", "js/shared/tables.js", "js/shared/business-context.js",
              "js/shared/report-model.js", "js/features/coverage-report-model.js", "js/features/vm-coverage.js"])
        self.assertTrue(result["checked"])

    def test_backing_drawer_presentation_preserves_evidence_identity_and_report_state(self):
        result = self.run_model_scenario("""
const assert = require("node:assert/strict");
const fixture = require(require("path").join(process.cwd(), "demo", "generate-fixtures.js")).generateFixtures().coverage;
const feature = testVmCoverageFeature();
feature.vms = fixture.value;
feature.protectionDetails = fixture.protectionDetails;
global.requestJson = () => { throw new Error("Drawer must not request Azure"); };
const originalEvidence = JSON.stringify(feature.protectionDetails);
feature.zoneDisplayMode = "physical";
feature.selectedVmIds = {synthetic:true};
feature.vmFilters[0].selected = ["synthetic"];
const originalFilters = JSON.stringify(feature.vmFilters);
let aggregateParents = 0;
for (const row of feature.vms) {
  feature.openBackingDetails(row);
  assert.equal(feature.backingZoneDisplayMode, "physical");
  feature.backingZoneDisplayMode = "logical";
  assert.equal(feature.zoneDisplayMode, "physical");
  const resource = fixture.protectionDetails.resources[row.id];
  const own = feature.backingDrawerGroups.flatMap(group => group.reservations.flatMap(record => record.own));
  for (const group of feature.backingDrawerGroups) for (const reservation of group.reservations) {
    assert.deepEqual(reservation.contribution, resource.contributions[reservation.id]);
  }
  const loose = feature.backingLooseInstanceLists().flatMap(list => list.evidence.ids);
  assert.equal(new Set(loose).size, loose.length);
  assert.ok(loose.every(id => !own.includes(id)));
  assert.deepEqual([...new Set([...own, ...loose])].sort(), [...resource.instanceIds.ids].sort());
  for (const id of resource.instanceIds.ids) {
    const consumer = feature.backingConsumer(id);
    if (row.resourceType === COVERAGE_RESOURCE_TYPES[0].value) assert.equal(consumer.parent, undefined);
    else { assert.equal(consumer.parent.id, row.id); aggregateParents++; }
  }
  feature.closeBackingDetails();
  assert.deepEqual(feature.backingLooseInstanceLists(), []);
}
assert.ok(aggregateParents);
assert.equal(JSON.stringify(feature.vmFilters), originalFilters);
assert.deepEqual(feature.selectedVmIds, {synthetic:true});
assert.equal(JSON.stringify(feature.protectionDetails), originalEvidence);
const zonal = {logicalZones:["1"], physicalZones:null};
feature.backingZoneDisplayMode = "physical";
assert.equal(feature.backingDeploymentDisplay(zonal), "Unresolved");
assert.equal(feature.backingDeploymentDisplay({...zonal,physicalZones:[]}), "Unresolved");
assert.equal(feature.backingDeploymentDisplay({...zonal,physicalZones:[null]}), "Unresolved");
assert.equal(feature.backingDeploymentDisplay({...zonal,physicalZones:["physical-zone-a"]}), "Phy Zone physical-zone-a");
feature.backingZoneDisplayMode = "logical";
assert.equal(feature.backingDeploymentDisplay(zonal), "Log Zone 1");
assert.equal(feature.backingDeploymentDisplay({logicalZones:[],physicalZones:[]}), "Regional");
const namedRegion = feature.vms.find(row => row.locationDisplayName && row.locationDisplayName !== row.location);
assert.ok(namedRegion);
assert.equal(feature.backingLocationDisplay({location:namedRegion.location}), namedRegion.locationDisplayName);
const missingId = "/subscriptions/synthetic/resourcegroups/external/providers/microsoft.compute/virtualmachines/unknown";
const reservation = {allocatedInstanceIds:{state:"unavailable",ids:[]}};
assert.equal(feature.backingConsumer(missingId, reservation).name, "unknown");
assert.equal(feature.backingConsumer(missingId, reservation).ownershipUnknown, false);
assert.match(feature.backingConsumer(missingId, reservation).inventoryWarning, /not in the collected app inventory/);
assert.doesNotMatch(feature.backingConsumer(missingId, reservation).inventoryWarning, /outside.*scope/i);
const missingChildId = "/subscriptions/synthetic/resourcegroups/external/providers/microsoft.compute/virtualmachinescalesets/external-vmss/virtualmachines/7";
const missingChild = feature.backingConsumer(missingChildId);
assert.equal(missingChild.name, "external-vmss / 7");
assert.equal(missingChild.parent, undefined);
assert.equal(missingChild.model, undefined);
assert.equal(missingChild.ownershipUnknown, true);
assert.ok(missingChild.inventoryWarning);
const knownId = Object.keys(feature.protectionDetails.instances)[0];
assert.equal(feature.backingConsumer(knownId).name, feature.protectionDetails.instances[knownId].name);
assert.equal(feature.backingConsumer(knownId).inventoryWarning, "");
assert.deepEqual(feature.backingCopyItems(missingChild), [
  {label:"resource name",value:"external-vmss / 7"},
  {label:"resource ID",value:missingChildId},
]);
assert.equal(feature.backingConsumer(missingId, reservation).allocation, "Allocation unavailable");
reservation.allocatedInstanceIds = {state:"complete",ids:[missingId]};
assert.equal(feature.backingConsumer(missingId, reservation).allocation, "Allocated");
let copied;
Object.defineProperty(globalThis, "navigator", {configurable:true,value:{clipboard:{writeText:async text => {copied=text;}}}});
const messages = [];
feature.notify = (...args) => messages.push(args);
(async () => {
  await feature.copyText("synthetic-vm");
  assert.equal(copied, "synthetic-vm");
  assert.deepEqual(messages.pop(), ["Resource name copied.", "ok"]);
  await feature.copyMenuItem({label:"resource ID",value:missingId});
  assert.equal(copied, missingId);
  navigator.clipboard.writeText = async () => {throw new Error("Synthetic clipboard denial");};
  await feature.copyText("synthetic-vm");
  assert.match(messages.pop()[0], /Failed to copy resource name: Synthetic clipboard denial/);
  console.log(JSON.stringify({checked:true}));
})().catch(error => {console.error(error);process.exitCode=1;});
""", scripts=["js/shared/http.js", "js/features/vm-coverage.js"])
        self.assertTrue(result["checked"])

    def test_backing_copy_menus_use_specific_instance_model_without_guessing(self):
        result = self.run_model_scenario("""
const assert = require("node:assert/strict");
const fixture = require(require("path").join(process.cwd(), "demo", "generate-fixtures.js")).generateFixtures().coverage;
const feature = testVmCoverageFeature();
feature.vms = fixture.value;
feature.protectionDetails = fixture.protectionDetails;
const pool = fixture.value.find(row => row.resourceType === COVERAGE_RESOURCE_TYPES[2].value
  && fixture.protectionDetails.resources[row.id].modelIds.ids.length > 1);
assert.ok(pool);
const resource = fixture.protectionDetails.resources[pool.id];
const models = new Set();
for (const id of resource.instanceIds.ids) {
  const consumer = feature.backingConsumer(id);
  assert.equal(consumer.parent.id, pool.id);
  const model = fixture.protectionDetails.models[fixture.protectionDetails.instances[id].modelId];
  assert.equal(consumer.model, model);
  const options = feature.backingCopyItems(consumer.parent, consumer.model);
  assert.deepEqual(options, [
    {label:"pool name",value:pool.name}, {label:"pool resource ID",value:pool.id},
    {label:"VMSS name",value:model.name}, {label:"VMSS resource ID",value:model.id},
  ]);
  models.add(model.id);
}
assert.ok(models.size > 1);
assert.equal(feature.backingCopyItems(pool).length, 2);
assert.deepEqual(feature.backingCopyItems({id:"synthetic-unknown"}), [
  {label:"resource ID",value:"synthetic-unknown"},
]);
assert.deepEqual(feature.backingCopyItems(pool, {id:"unnamed-model"}).at(-1),
  {label:"VMSS resource ID",value:"unnamed-model"});
let focused = 0;
let anchorTop = 790;
const trigger = {isConnected:true,getBoundingClientRect:()=>({left:364,right:388,top:anchorTop,bottom:anchorTop+24}),focus:()=>focused++};
global.window = {innerWidth:390,innerHeight:844};
feature.$nextTick = fn => fn();
feature.$refs = {copyMenu:{querySelector:()=>({focus:()=>focused++})}};
feature.openBackingCopyMenu(pool, trigger);
assert.equal(feature.backingDetailsVm, null);
assert.equal(focused, 1);
assert.ok(feature.copyMenu.left >= 8 && feature.copyMenu.left + 248 <= 382);
assert.ok(feature.copyMenu.top < 790);
feature.openBackingCopyMenu(pool, trigger);
assert.equal(feature.copyMenu, null);
assert.equal(focused, 2);
feature.openBackingCopyMenu(pool, trigger);
feature.copyMenuScrolled();
assert.ok(feature.copyMenu);
anchorTop -= 20;
feature.copyMenuScrolled();
assert.equal(feature.copyMenu, null);
feature.openBackingCopyMenu(pool, trigger);
feature.changeBackingConsumersPage("synthetic", 1, 60);
assert.equal(feature.copyMenu, null);
feature.openBackingCopyMenu(pool, trigger);
feature.closeBackingDetails();
assert.equal(feature.copyMenu, null);
console.log(JSON.stringify({checked:true}));
""", scripts=["js/shared/http.js", "js/features/vm-coverage.js"])
        self.assertTrue(result["checked"])

    def test_loose_instance_disclosure_is_local_and_preserves_full_evidence(self):
        result = self.run_model_scenario("""
const assert = require("node:assert/strict");
const fixture = require(require("path").join(process.cwd(), "demo", "generate-fixtures.js")).generateFixtures().coverage;
const feature = testVmCoverageFeature();
feature.protectionDetails = fixture.protectionDetails;
const row = fixture.value[0];
global.requestJson = () => { throw new Error("Disclosure must not request Azure"); };
feature.openBackingDetails(row);
for (const count of [0,10,11,61]) {
  const ids = Array.from({length:count}, (_,i)=>`synthetic-instance-${i}`);
  const evidence = {state:"incomplete", ids};
  const original = JSON.stringify(evidence);
  assert.deepEqual(feature.backingVisibleConsumers(ids, "unmatched"), ids.slice(0,10));
  feature.toggleBackingConsumers("unmatched");
  assert.deepEqual(feature.backingVisibleConsumers(ids, "unmatched"), ids);
  assert.deepEqual(feature.backingVisibleConsumers(ids, "current"), ids.slice(0,10));
  assert.equal(feature.evidenceCount(evidence), `Incomplete (${count} known)`);
  assert.equal(JSON.stringify(evidence), original);
  feature.toggleBackingConsumers("unmatched");
  assert.deepEqual(feature.backingVisibleConsumers(ids, "unmatched"), ids.slice(0,10));
}
feature.toggleBackingConsumers("unmatched");
feature.closeBackingDetails();
feature.openBackingDetails(row);
assert.equal(feature.backingVisibleConsumers(Array(11).fill("synthetic"), "unmatched").length, 10);
console.log(JSON.stringify({checked:true}));
""", scripts=["js/shared/http.js", "js/features/vm-coverage.js"])
        self.assertTrue(result["checked"])

    def test_backing_drawer_only_lists_allocations_missing_from_associated_rows(self):
        result = self.run_model_scenario("""
const assert = require("node:assert/strict");
const fixture = require(require("path").join(process.cwd(), "demo", "generate-fixtures.js")).generateFixtures().coverage;
const feature = testVmCoverageFeature();
feature.vms = fixture.value;
feature.protectionDetails = fixture.protectionDetails;
const row = fixture.value.find(row => row.resourceType === COVERAGE_RESOURCE_TYPES[0].value
  && fixture.protectionDetails.resources[row.id].matchingReservationIds.ids.length);
const reservationId = fixture.protectionDetails.resources[row.id].matchingReservationIds.ids[0];
const reservation = fixture.protectionDetails.capacityReservations[reservationId];
const prepared = () => {
  feature.openBackingDetails(row);
  return feature.backingDrawerGroups.flatMap(group => group.reservations).find(record => record.id === reservationId);
};
reservation.associatedInstanceIds = {state:"complete",ids:[row.id]};
reservation.allocatedInstanceIds = {state:"complete",ids:[row.id]};
assert.deepEqual(prepared().additionalAllocatedIds, []);
const extras = Array.from({length:31}, (_,index) => row.id + "-external-" + String(index).padStart(2,"0"));
reservation.allocatedInstanceIds = {state:"complete",ids:[row.id,...extras].sort()};
const original = JSON.stringify(reservation);
assert.deepEqual(prepared().additionalAllocatedIds, extras);
assert.equal(JSON.stringify(reservation), original);
const withExtras = prepared();
const extraRows = feature.backingConsumersPage(withExtras.additionalAllocatedIds, "additional");
assert.equal(extraRows.length, 25);
assert.ok(extraRows.every(id => !withExtras.own.includes(id) && !withExtras.other.includes(id)));
reservation.associatedInstanceIds = {state:"incomplete",ids:[row.id]};
assert.deepEqual(prepared().additionalAllocatedIds, extras);
reservation.allocatedInstanceIds = {state:"unavailable",ids:[]};
assert.deepEqual(prepared().additionalAllocatedIds, []);
assert.equal(prepared().allocatedInstanceIds.state, "unavailable");
assert.equal(prepared().showAllocationContext, false);
reservation.issues = [
  {code:"unavailable_collection",field:"allocatedInstanceIds",message:"allocatedInstanceIds is unavailable.",relatedIds:[]},
  {code:"duplicate_collection_conflict",field:"allocatedInstanceIds",message:"Conflicting allocation records.",relatedIds:[]},
];
assert.deepEqual(feature.backingReservationIssues(prepared()).map(issue=>issue.code), ["duplicate_collection_conflict"]);
reservation.associatedInstanceIds = {state:"complete",ids:[]};
assert.equal(prepared().showAllocationContext, true);
reservation.allocatedInstanceIds = {state:"incomplete",ids:[]};
assert.equal(prepared().showAllocationContext, true);
reservation.allocatedInstanceIds = {state:"invalid",ids:[]};
assert.equal(prepared().showAllocationContext, true);
feature.closeBackingDetails();
console.log(JSON.stringify({checked:true}));
""", scripts=["js/shared/http.js", "js/features/vm-coverage.js"])
        self.assertTrue(result["checked"])

    def test_backing_configuration_compacts_model_agreement_and_keeps_real_differences(self):
        result = self.run_model_scenario("""
const assert = require("node:assert/strict");
const fixture = require(require("path").join(process.cwd(), "demo", "generate-fixtures.js")).generateFixtures().coverage;
const feature = testVmCoverageFeature();
feature.vms=fixture.value;
feature.protectionDetails=fixture.protectionDetails;
const pool=feature.vms.find(row=>row.resourceType===COVERAGE_RESOURCE_TYPES[2].value
  && fixture.protectionDetails.resources[row.id].modelIds.ids.length===2);
const resource=feature.protectionDetails.resources[pool.id];
const models=resource.modelIds.ids.map(id=>fixture.protectionDetails.models[id]);
const instances=resource.instanceIds.ids.map(id=>fixture.protectionDetails.instances[id]);
pool.capacityReservationGroupId=null;
pool.configuredAssociation={status:"not_configured"};
for(const instance of instances) {
  const model=fixture.protectionDetails.models[instance.modelId];
  instance.capacityReservationGroupId=model.capacityReservationGroupId;
  instance.configuredAssociation={status:"configured"};
}
resource.issues=[
  ...models.map(model=>({code:"model_configuration_difference",field:"modelIds",message:"Model differs.",relatedIds:[model.id]})),
  ...instances.map(instance=>({code:"configuration_difference",field:"instanceIds",message:"Instance differs from pool.",relatedIds:[instance.id,instance.capacityReservationGroupId]})),
  {code:"inventory_conflict",field:"instanceIds",message:"Retain this contradiction.",relatedIds:[]},
];
feature.openBackingDetails(pool);
const before=JSON.stringify(fixture);
assert.deepEqual(feature.backingConfigurationDifferences().map(record=>record.id).sort(), models.map(record=>record.id).sort());
assert.equal(feature.backingConfigurationHeading(), "Node pool and backing VMSS configurations differ");
assert.deepEqual(feature.backingResourceIssues().map(issue=>issue.code), ["inventory_conflict"]);
assert.deepEqual(feature.backingModelDiagnostics(), []);
assert.equal(JSON.stringify(fixture), before);
const instance=instances[0];
instance.capacityReservationGroupId=null;
instance.configuredAssociation={status:"not_configured"};
assert.ok(feature.backingConfigurationDifferences().some(record=>record.id===instance.id));
instance.configuredAssociation={status:"unknown",reason:"Synthetic unavailable effective configuration."};
assert.ok(feature.backingConfigurationDifferences().some(record=>record.id===instance.id));
assert.match(feature.backingConfigurationHeading(), /unavailable/);
models[0].issues.push({code:"duplicate_conflict",field:null,message:"Model source conflict.",relatedIds:[]});
assert.equal(feature.backingModelDiagnostics()[0].id, models[0].id);
const group=feature.backingDrawerGroups.find(group=>group.reservations.length);
const unmatchedId=group.reservationIds.ids.find(id=>!group.reservations.some(record=>record.id===id));
assert.ok(unmatchedId);
const unmatched=fixture.protectionDetails.capacityReservations[unmatchedId];
unmatched.sourceState="available";
unmatched.issues=[];
assert.ok(!feature.backingUnresolvedReservations(group).some(record=>record.id===unmatchedId));
unmatched.sourceState="unavailable";
assert.ok(feature.backingUnresolvedReservations(group).some(record=>record.id===unmatchedId));
unmatched.sourceState="available";
resource.issues.push({code:"competing_reservations",field:"matchingReservationIds",message:"Ambiguous match.",relatedIds:[unmatchedId]});
assert.ok(feature.backingUnresolvedReservations(group).some(record=>record.id===unmatchedId));
resource.issues.pop();
resource.issues.push({code:"matching_unavailable",field:"matchingReservationIds",message:"Placement unresolved.",relatedIds:[instance.id]});
unmatched.issues=[{code:"invalid_zones",field:"logicalZones",message:"Zones unavailable.",relatedIds:[]}];
assert.ok(feature.backingUnresolvedReservations(group).some(record=>record.id===unmatchedId));
feature.closeBackingDetails();
assert.deepEqual(feature.backingConfigurationDifferences(), []);
assert.deepEqual(feature.backingResourceIssues(), []);
assert.deepEqual(feature.backingModelDiagnostics(), []);
assert.deepEqual(feature.backingUnresolvedReservations(group), []);
console.log(JSON.stringify({checked:true}));
""", scripts=["js/shared/http.js", "js/features/vm-coverage.js"])
        self.assertTrue(result["checked"])

    def test_backing_next_steps_use_known_shared_demand_without_reassessing_backing(self):
        result = self.run_model_scenario("""
const assert = require("node:assert/strict");
const fixture = require(require("path").join(process.cwd(), "demo", "generate-fixtures.js")).generateFixtures().coverage;
const feature=testVmCoverageFeature();
feature.vms=fixture.value;
feature.vmMetadata=fixture.metadata;
feature.protectionDetails=fixture.protectionDetails;
global.requestJson=()=>{throw new Error("Next steps must not request Azure");};
const row=feature.vms.find(row=>row.resourceType===COVERAGE_RESOURCE_TYPES[0].value
  && fixture.protectionDetails.resources[row.id].matchingReservationIds.ids.length===1);
const resource=fixture.protectionDetails.resources[row.id];
const reservation=fixture.protectionDetails.capacityReservations[resource.matchingReservationIds.ids[0]];
const group=fixture.protectionDetails.capacityReservationGroups[reservation.capacityReservationGroupId];
const instance=fixture.protectionDetails.instances[row.id];
resource.issues=[];
resource.instanceIds={state:"complete",ids:[row.id]};
resource.unmatchedInstanceIds={state:"complete",ids:[]};
resource.contributions[reservation.id]={currentInstanceCount:1,otherAssociatedInstanceCount:3,backedInstanceCount:0};
row.protection={status:"not_protected",reason:"Synthetic shared pressure.",currentInstanceCount:1,backedInstanceCount:0};
row.capacityReservationGroupId=group.id;
row.configuredAssociation={status:"configured"};
instance.capacityReservationGroupId=group.id;
instance.configuredAssociation={status:"configured"};
Object.assign(reservation,{sourceState:"available",currentCapacity:2,currentCapacityState:"available",assessedCapacity:2,configuredCapacity:2,
  associatedInstanceIds:{state:"complete",ids:[row.id,...[0,1,2].map(i=>row.id+"-external-"+i)].sort()},
  allocatedInstanceIds:{state:"unavailable",ids:[]}});
feature.openBackingDetails(row);
const before=JSON.stringify(fixture);
let steps=feature.backingNextSteps();
assert.equal(steps.length,1);
assert.equal(steps[0].record.id,reservation.id);
assert.equal(steps[0].text,"Increase configured capacity on");
assert.equal(steps[0].detail,"from 2 to 4 instances.");
assert.equal(JSON.stringify(fixture),before);
reservation.currentCapacity=reservation.assessedCapacity=reservation.configuredCapacity=0;
reservation.allocatedInstanceIds={state:"complete",ids:[row.id+"-contradictory-consumer"]};
feature.openBackingDetails(row);
assert.deepEqual(feature.backingNextSteps(),[]);
reservation.currentCapacity=reservation.assessedCapacity=2;
reservation.allocatedInstanceIds={state:"unavailable",ids:[]};
reservation.configuredCapacity=4;
feature.openBackingDetails(row);
steps=feature.backingNextSteps();
assert.equal(steps[0].text,"Check provisioning and reported capacity for");
assert.match(steps[0].detail,/4 needed; 2 reported/);
for(const state of ["unavailable","incomplete","invalid"]) {
  reservation.associatedInstanceIds.state=state;
  feature.openBackingDetails(row);
  assert.deepEqual(feature.backingNextSteps(),[]);
}
reservation.associatedInstanceIds.state="complete";
reservation.currentCapacityState="unavailable";
feature.openBackingDetails(row);
assert.deepEqual(feature.backingNextSteps(),[]);
reservation.currentCapacityState="available";
resource.contributions[reservation.id].otherAssociatedInstanceCount=null;
feature.openBackingDetails(row);
assert.deepEqual(feature.backingNextSteps(),[]);
resource.contributions[reservation.id].otherAssociatedInstanceCount=3;
resource.instanceIds.state="incomplete";
feature.openBackingDetails(row);
assert.deepEqual(feature.backingNextSteps(),[]);
resource.instanceIds.state="complete";
for(const status of ["protected","unknown","no_current_instances"]) {
  row.protection.status=status;
  feature.openBackingDetails(row);
  assert.deepEqual(feature.backingNextSteps(),[]);
}
row.protection.status="not_protected";
row.configuredAssociation={status:"not_configured"};
row.capacityReservationGroupId=null;
instance.configuredAssociation={status:"not_configured"};
instance.capacityReservationGroupId=null;
instance.location=row.location;
instance.subscriptionId=row.subscriptionId;
instance.logicalZones=[];
instance.physicalZones=[];
resource.matchingReservationIds={state:"complete",ids:[]};
resource.unmatchedInstanceIds={state:"complete",ids:[instance.id]};
feature.openBackingDetails(row);
assert.match(feature.backingNextSteps()[0].text,/Assign this resource to a regional CRG in/);
instance.logicalZones=["1"];
instance.physicalZones=["synthetic-zone-a"];
feature.backingZoneDisplayMode="logical";
assert.match(feature.backingNextSteps()[0].text,/zonal CRG.*Log Zone 1/);
feature.backingZoneDisplayMode="physical";
assert.match(feature.backingNextSteps()[0].text,/Phy Zone synthetic-zone-a/);
instance.physicalZones=null;
assert.deepEqual(feature.backingNextSteps(),[]);
feature.backingZoneDisplayMode="logical";
instance.capacityReservationGroupId=group.id;
instance.configuredAssociation={status:"configured"};
row.capacityReservationGroupId=group.id;
row.configuredAssociation={status:"configured"};
group.logicalZones=["1"];
group.location=instance.location;
group.subscriptionId=instance.subscriptionId;
group.reservationIds={state:"complete",ids:[]};
feature.openBackingDetails(row);
steps=feature.backingNextSteps();
assert.equal(steps.length,1);
assert.match(steps[0].text,/Create a capacity reservation for 1 instance of .*Log Zone 1/);
assert.equal(steps[0].record.id,group.id);
instance.logicalZones=[];
instance.physicalZones=[];
group.logicalZones=[];
assert.doesNotMatch(feature.backingNextSteps()[0].text,/Zone|Regional/);
group.logicalZones=null;
assert.deepEqual(feature.backingNextSteps(),[]);
row.odcrRequirements=row.odcrRequirements.map(result=>result.key==="regularPriority"?{...result,status:"Failed"}:result);
row.odcrSupportabilityStatus="Unsupported";
steps=feature.backingNextSteps();
assert.equal(steps.length,1);
assert.match(steps[0].text,/^Fix prerequisite gaps: Not an Azure Spot instance/);
feature.closeBackingDetails();
assert.deepEqual(feature.backingNextSteps(),[]);
console.log(JSON.stringify({checked:true}));
""", scripts=["js/shared/http.js", "js/features/coverage-report-model.js", "js/features/vm-coverage.js"])
        self.assertTrue(result["checked"])

    def test_backing_combined_list_keeps_all_owned_instances_and_limits_only_others(self):
        result = self.run_model_scenario("""
const assert = require("node:assert/strict");
const feature = testVmCoverageFeature();
const own = Array.from({length:37}, (_,index) => "own-" + index);
for (const count of [0,9,10,11,60]) {
  const other = Array.from({length:count}, (_,index) => "other-" + index);
  const reservation = {id:"reservation-" + count,own,other};
  const original = JSON.stringify(reservation);
  const initial = feature.backingReservationConsumers(reservation);
  assert.deepEqual(initial.slice(0,37), own.map(id=>({id,isOwn:true})));
  assert.deepEqual(initial.slice(37), other.slice(0,10).map(id=>({id,isOwn:false})));
  feature.toggleBackingConsumers(reservation.id);
  assert.deepEqual(feature.backingReservationConsumers(reservation).map(row=>row.id), [...own,...other]);
  feature.toggleBackingConsumers(reservation.id);
  assert.deepEqual(feature.backingReservationConsumers(reservation), initial);
  assert.equal(JSON.stringify(reservation), original);
}
const second = {id:"second",own:[],other:Array.from({length:12},(_,i)=>"outside-" + i)};
feature.toggleBackingConsumers(second.id);
assert.equal(feature.backingReservationConsumers(second).length, 12);
assert.equal(feature.backingReservationConsumers({id:"unexpanded",own:[],other:second.other}).length, 10);
const reservation = {own:["a","b"],other:["c"],instanceInventoryState:"complete",
  associatedInstanceIds:{state:"complete",ids:["a","b","c"]},
  contribution:{currentInstanceCount:99,otherAssociatedInstanceCount:77}};
assert.equal(feature.backingAssociatedCount(reservation,"own"), "2");
assert.equal(feature.backingAssociatedCount(reservation,"other"), "1");
assert.equal(feature.backingAssociatedCount(reservation,"total"), "3");
reservation.associatedInstanceIds.state = "incomplete";
assert.equal(feature.backingAssociatedCount(reservation,"own"), "Incomplete (2 known)");
assert.equal(feature.backingAssociatedCount(reservation,"total"), "Incomplete (3 known)");
reservation.associatedInstanceIds = {state:"unavailable",ids:[]};
assert.equal(feature.backingAssociatedCount(reservation,"total"), "Unavailable");
reservation.associatedInstanceIds = {state:"complete",ids:[]};
assert.equal(feature.backingAssociatedCount(reservation,"total"), "0");
reservation.instanceInventoryState = "incomplete";
assert.equal(feature.backingAssociatedCount(reservation,"own"), "Unavailable");
assert.equal(feature.backingAssociatedCount(reservation,"other"), "Unavailable");
reservation.instanceInventoryState = "invalid";
assert.equal(feature.backingAssociatedCount(reservation,"own"), "Invalid");
const fixture = require(require("path").join(process.cwd(), "demo", "generate-fixtures.js")).generateFixtures().coverage;
feature.vms=fixture.value;
feature.protectionDetails=fixture.protectionDetails;
feature.openBackingDetails(fixture.value[0]);
assert.deepEqual(feature.backingConsumersExpanded, {});
console.log(JSON.stringify({checked:true}));
""", scripts=["js/shared/http.js", "js/features/vm-coverage.js"])
        self.assertTrue(result["checked"])

    def test_prepared_prerequisites_are_immutable_and_invalidate_changed_sources(self):
        result = self.run_model_scenario("""
const assert = require("node:assert/strict");
const source = { ...testPrerequisites("Supported"), ...testBacking() };
let definitionReads = 0;
const metadata = structuredClone(testMetadata);
const originalDefinitions = metadata.odcrRequirements.definitions;
Object.defineProperty(metadata.odcrRequirements, "definitions", {
  enumerable: true, get() { definitionReads++; return originalDefinitions; },
});
const prepared = prepareCoveragePrerequisites([source], metadata);
const row = prepared.rows[0];
const resolved = coverageReportPrerequisites(row, prepared.metadata);
for (let index = 0; index < 20; index++) {
  assert.equal(coverageReportPrerequisites(row, prepared.metadata), resolved);
  assert.equal(coverageReportRequirementStatus(row, "regularPriority", prepared.metadata), "Passed");
  buildCoverageReportViewModel({ referenceRows: [row], metadata: prepared.metadata, groupBy: "none" });
}
assert.equal(definitionReads, 1);
assert.ok(Object.isFrozen(prepared.metadata.odcrRequirements.definitions[0].applicableResourceTypes));
assert.ok(Object.isFrozen(row.odcrRequirements[0]));
assert.ok(Object.isFrozen(resolved.requirements[0]));
const decisionCopy = { ...row, odcrCoverage: {decision:"required", priority:"high"} };
assert.equal(coverageReportPrerequisites(decisionCopy, prepared.metadata), resolved);
source.odcrRequirements[0].status = "Failed";
assert.equal(coverageReportPrerequisites(row, prepared.metadata).status, "Supported");
assert.throws(() => prepareCoveragePrerequisites([source], metadata), /inconsistent/);
row.odcrRequirements = [];
assert.throws(() => coverageReportPrerequisites(row, prepared.metadata), /nine explicit/);
const changedMetadata = structuredClone(testMetadata);
changedMetadata.odcrRequirements.definitions.reverse();
assert.throws(() => coverageReportPrerequisites(prepared.rows[0], changedMetadata), /definition order/);
const replacement = prepareCoveragePrerequisites([testPrerequisites("Unknown")], testMetadata);
assert.equal(coverageReportPrerequisites(replacement.rows[0], replacement.metadata).status, "Unknown");
console.log(JSON.stringify({ validated: true }));
""", scripts=["js/features/coverage-report-model.js"])
        self.assertTrue(result["validated"])

    def run_model_scenario(self, scenario: str, scripts: list[str] | None = None) -> dict:
        script_paths = scripts or ["js/shared/report-model.js"]
        if "app.js" in script_paths:
            script_paths = [
                "version.js", "js/features/version.js",
                "js/features/odcr-plan.js",
                *script_paths,
            ]
        if any(path in script_paths for path in (
            "js/features/vm-coverage.js", "js/features/odcr-usage.js",
            "js/features/allocation-events.js", "app.js",
        )) and "js/shared/resources.js" not in script_paths:
            script_paths = ["js/shared/resources.js", *script_paths]
        if "js/shared/http.js" in script_paths:
            script_paths = ["js/shared/transport.js", *script_paths]
        if "js/features/odcr-usage.js" in script_paths and "js/shared/preference-store.js" not in script_paths:
            script_paths = ["js/shared/preference-store.js", *script_paths]
        script_loaders = "\n".join(
            f'vm.runInThisContext(fs.readFileSync({json.dumps(str(WEB_DIR / path))}, "utf8"));'
            for path in script_paths
        )
        script = f"""
const fs = require("fs");
const vm = require("vm");
{script_loaders}
const testMetadata = require(require("path").join(process.cwd(), "demo", "generate-fixtures.js"))
  .generateFixtures().coverage.metadata;
function testVmCoverageFeature() {{
  return Object.defineProperties(createResourceActionsFeature(), Object.getOwnPropertyDescriptors(createVmCoverageFeature()));
}}
function testOdcrUsageFeature() {{
  const feature = Object.defineProperties(createPreferenceStoreFeature(), Object.getOwnPropertyDescriptors(createResourceActionsFeature()));
  return Object.defineProperties(feature, Object.getOwnPropertyDescriptors(createOdcrUsageFeature()));
}}
function testAllocationEventsFeature() {{
  return Object.defineProperties(createResourceActionsFeature(), Object.getOwnPropertyDescriptors(createAllocationEventsFeature()));
}}
function testBacking(status = "not_protected", association = "not_configured") {{
  return {{
    configuredAssociation: {{ status: association, ...(association === "unknown" ? {{reason:"Unavailable configuration"}} : {{}}) }},
    protection: {{ status, reason: "Synthetic backing assessment",
      currentInstanceCount: status === "no_current_instances" ? 0 : 1,
      backedInstanceCount: status === "unknown" ? null : status === "protected" ? 1 : 0 }},
  }};
}}
function testPrerequisites(status, overrides = {{}}) {{
  const resourceType = "microsoft.compute/virtualmachines";
  const odcrRequirements = testMetadata.odcrRequirements.definitions.map((definition) => ({{
    key: definition.key,
    status: definition.applicableResourceTypes.includes(resourceType) ? "Passed" : "Not applicable",
    ...overrides[definition.key],
  }}));
  if (status !== "Supported" && !Object.keys(overrides).length) {{
    odcrRequirements[0].status = status === "Unsupported" ? "Failed" : "Unknown";
  }}
  return {{ resourceType, odcrSupportabilityStatus: status, odcrRequirements }};
}}
{scenario}
"""
        result = subprocess.run(
            ["node", "-e", script],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(0, result.returncode, result.stderr)
        return json.loads(result.stdout)

    def test_explicit_prerequisite_contract_rejects_defects_in_every_consumer(self):
        result = self.run_model_scenario("""
const assert = require("node:assert/strict");
const valid = testPrerequisites("Supported");
const defects = [
  (row) => row.odcrRequirements.pop(),
  (row) => row.odcrRequirements.splice(0),
  (row) => row.odcrRequirements.push({ key: "extra", status: "Passed" }),
  (row) => row.odcrRequirements[1].key = row.odcrRequirements[0].key,
  (row) => row.odcrRequirements[1].key = "unexpected",
  (row) => row.odcrRequirements[0].status = "To be implemented",
  (row) => row.odcrRequirements[0].status = "Not applicable",
  (row) => row.odcrRequirements[6].status = "Passed",
  (row) => row.odcrRequirements.reverse(),
  (row) => row.odcrRequirements = null,
  (row) => row.odcrSupportabilityStatus = null,
  (row) => row.odcrSupportabilityStatus = "Unsupported",
  (row) => delete row.odcrRequirements,
  (row) => row.resourceType = "unexpected",
  (row) => delete row.resourceType,
  (_row, metadata) => delete metadata.odcrRequirements.definitions[0].applicableResourceTypes,
  (_row, metadata) => metadata.odcrRequirements.definitions[2].applicableResourceTypes.push(
    "microsoft.compute/virtualmachinescalesets"),
  (_row, metadata) => metadata.odcrRequirements.definitions[1].applicableResourceTypes[1] =
    "microsoft.compute/virtualmachines",
  (_row, metadata) => metadata.odcrRequirements.defaultStatus = "Passed",
  (_row, metadata) => metadata.odcrRequirements.defaultStatusByResourceType = {},
];
let assertions = 0;
for (const mutate of defects) {
  const row = structuredClone(valid);
  const metadata = structuredClone(testMetadata);
  mutate(row, metadata);
  const feature = testVmCoverageFeature();
  feature.vmMetadata = metadata;
  feature.filteredVms = [row];
  const match = createCoverageReportFacetMatchers({ groupDescriptor: () => ({}), metadata });
  for (const consume of [
    () => coverageReportPrerequisites(row, metadata),
    () => buildCoverageReportViewModel({ referenceRows: [row], metadata, groupBy: "none" }),
    () => match.prerequisiteStatus(row, "Supported"),
    () => match.prerequisiteIssue(row, "regularPriority"),
    () => feature.openOdcrDetails(row),
    () => feature.exportVmsCsv(),
  ]) {
    assert.throws(consume, /ODCR prerequisite contract error/);
    assertions++;
  }
}
const unevaluated = { resourceType: COVERAGE_PREREQUISITE_RESOURCE_TYPES[0],
  odcrRequirements: null, odcrSupportabilityStatus: null };
assert.deepEqual(coverageReportPrerequisites(unevaluated, null), { status: null, requirements: null });
console.log(JSON.stringify({ defects: defects.length, assertions }));
""", scripts=["js/shared/http.js", "js/features/coverage-report-model.js", "js/features/vm-coverage.js"])
        self.assertEqual(20, result["defects"])
        self.assertEqual(120, result["assertions"])

    def test_prerequisite_drawers_hide_not_applicable_and_preserve_assumed_passes(self):
        result = self.run_model_scenario("""
const fixture = require(require("path").join(process.cwd(), "demo", "generate-fixtures.js")).generateFixtures();
const feature = testVmCoverageFeature();
feature.vmMetadata = fixture.coverage.metadata;
const before = JSON.stringify(fixture);
const checks = [];
for (const type of COVERAGE_RESOURCE_TYPES) {
  for (const status of ["Supported", "Unsupported", "Unknown"]) {
    const row = fixture.coverage.value.find((row) =>
      row.resourceType === type.value && row.odcrSupportabilityStatus === status);
    feature.openOdcrDetails(row);
    const groups = feature.odcrRequirementGroups();
    const passed = groups.find((group) => group.key === "passed");
    const assumed = passed.items.find((item) => item.reason && item.status === "Passed");
    checks.push({
      type: type.value, status, clickable: feature.hasOdcrDetails(row),
      open: feature.odcrGroupOpen, labels: groups.map((group) => group.label),
      count: groups.flatMap((group) => group.items).length,
      notApplicable: groups.flatMap((group) => group.items).some((item) => item.status === "Not applicable"),
      green: passed.items.every((item) => feature.odcrRequirementClass(item.status) === "ok"),
      assumedVisible: assumed ? feature.showOdcrRequirementReason(assumed) : false,
    });
    feature.closeOdcrDetails();
  }
}
const nullRow = { resourceType: COVERAGE_PREREQUISITE_RESOURCE_TYPES[0],
  odcrRequirements: null, odcrSupportabilityStatus: null };
console.log(JSON.stringify({ checks, nullClickable: feature.hasOdcrDetails(nullRow),
  unchanged: before === JSON.stringify(fixture) }));
""", scripts=["js/shared/http.js", "js/features/coverage-report-model.js", "js/features/vm-coverage.js"])
        self.assertTrue(result["unchanged"])
        self.assertFalse(result["nullClickable"])
        for check in result["checks"]:
            with self.subTest(resource_type=check["type"], status=check["status"]):
                count = 8 if check["type"].endswith("/virtualmachines") else 7
                self.assertEqual(count, check["count"])
                self.assertTrue(check["clickable"])
                self.assertFalse(check["notApplicable"])
                self.assertTrue(check["green"])
                opened = {"Supported": "passed", "Unsupported": "failed", "Unknown": "unknown"}[check["status"]]
                self.assertTrue(check["open"][opened])
                self.assertEqual(1, sum(check["open"].values()))
                if check["status"] == "Supported":
                    self.assertEqual(f"Passed ({count}/{count})", check["labels"][0])
                    self.assertTrue(check["assumedVisible"])

    def test_prerequisite_contract_failure_uses_load_error_path_without_stale_success(self):
        result = self.run_model_scenario("""
(async () => {
  const feature = testVmCoverageFeature();
  feature.globalScopeRequest = () => ({});
  feature.filteredVms = [testPrerequisites("Supported")];
  feature.paginatedVms = feature.filteredVms;
  feature.coverageReportView = { previous: true };
  feature.vmsLoaded = true;
  const errors = [];
  feature.notify = (message) => errors.push(message);
  global.requestJson = async () => ({ metadata: testMetadata, value: [
    { ...testPrerequisites("Supported"), odcrRequirements: [] },
  ] });
  await feature.loadVms();
  console.log(JSON.stringify({ errors, vms: feature.vms, table: feature.filteredVms,
    page: feature.paginatedVms, report: feature.coverageReportView,
    loaded: feature.vmsLoaded, loading: feature.vmsLoading }));
})().catch((error) => { console.error(error); process.exitCode = 1; });
""", scripts=["js/shared/http.js", "js/features/coverage-report-model.js", "js/features/vm-coverage.js"])
        self.assertIn("Failed to load resources: ODCR prerequisite contract error", result["errors"][0])
        self.assertEqual([], result["vms"])
        self.assertEqual([], result["table"])
        self.assertEqual([], result["page"])
        self.assertIsNone(result["report"])
        self.assertFalse(result["loaded"])
        self.assertFalse(result["loading"])

    def test_inventory_reload_dismisses_copy_menu_and_stale_drawer_focus_before_await(self):
        result = self.run_model_scenario("""
(async () => {
  const assert = require("node:assert/strict");
  const feature = testVmCoverageFeature();
  feature.globalScopeRequest = () => ({});
  feature.notify = () => {};
  const trigger = { isConnected: true, focus: () => { throw new Error("Do not restore stale focus"); } };
  feature.copyMenu = { trigger, items: [{ label: "resource ID", value: "old" }] };
  feature._backingReturnFocus = trigger;
  feature.backingDetailsVm = { id: "old" };
  feature.backingDrawerGroups = [{ id: "old" }];
  Object.defineProperty(feature, "protectionDetails", {
    set() { assert.equal(feature.backingDetailsVm, null, "Tear down the drawer before invalidating evidence"); },
  });
  let rejectRequest;
  global.requestJson = () => new Promise((resolve, reject) => { rejectRequest = reject; });
  const pending = feature.loadVms();
  assert.equal(feature.copyMenu, null);
  assert.equal(feature.backingDetailsVm, null);
  assert.equal(feature._backingReturnFocus, null);
  assert.deepEqual(feature.backingDrawerGroups, []);
  rejectRequest(new Error("Synthetic retrieval failure"));
  await pending;
  assert.equal(feature.copyMenu, null);
  assert.equal(feature.vmsLoaded, false);
  console.log(JSON.stringify({ checked: true }));
})().catch((error) => { console.error(error); process.exitCode = 1; });
""", scripts=["js/shared/http.js", "js/features/vm-coverage.js"])
        self.assertTrue(result["checked"])

    def test_coverage_domains_remain_independent_and_unknown_association_is_explicit(self):
        result = self.run_model_scenario("""
const rows = [
  { id: 1, ...testBacking(), ...testPrerequisites("Supported") },
  { id: 2, resourceType: "microsoft.compute/virtualmachinescalesets",
    ...testBacking("unknown", "unknown"), odcrSupportabilityStatus: null, odcrRequirements: null },
  { id: 3, resourceType: "microsoft.compute/virtualmachines",
    ...testBacking("protected", "configured"), odcrSupportabilityStatus: null, odcrRequirements: null },
  { id: 4, ...testBacking("unknown", "unknown"), ...testPrerequisites("Unsupported") },
];
const metadata = testMetadata;
const view = buildCoverageReportViewModel({ referenceRows: rows, metadata, groupBy: "none" });
const match = createCoverageReportFacetMatchers({ groupDescriptor: () => ({}), metadata });
console.log(JSON.stringify({
  association: rows.map(coverageReportAssociation),
  requirements: rows.map((row) => coverageReportRequirementStatus(row, "regularPriority", metadata)),
  coverage: view.coverage.total, prerequisites: view.prerequisites.total,
  details: view.coverageDetails.rows, issues: view.prerequisiteIssues.rows,
  notAssociated: rows.filter((row) => match.association(row, "not_configured")).map((row) => row.id),
  supported: rows.filter((row) => match.prerequisiteStatus(row, "Supported")).map((row) => row.id),
  backingUnknown: rows.filter((row) => match.protection(row, "unknown")).map((row) => row.id),
  prerequisiteNotEvaluated: rows.filter((row) => match.prerequisiteStatus(row, "not_evaluated")).map((row) => row.id),
}));
""", scripts=["js/features/coverage-report-model.js"])
        self.assertEqual(["not_configured", "unknown", "configured", "unknown"], result["association"])
        self.assertEqual(["Passed", None, None, "Failed"], result["requirements"])
        self.assertEqual(2, result["coverage"]["evaluatedReferenceCount"])
        self.assertEqual(2, result["coverage"]["notEvaluatedReferenceCount"])
        self.assertEqual(25, result["coverage"]["assignedPercent"])
        self.assertEqual(2, result["prerequisites"]["evaluatedReferenceCount"])
        self.assertFalse(result["prerequisites"]["fullySupported"])
        self.assertEqual(50, result["prerequisites"]["statuses"]["Supported"]["percent"])
        self.assertEqual([1], result["notAssociated"])
        self.assertEqual([1], result["supported"])
        self.assertEqual(1, result["issues"][0]["referenceCount"])
        unavailable = next(row for row in result["details"] if row["key"] == "unknown")
        self.assertEqual(2, unavailable["referenceCount"])
        self.assertEqual("Unknown", unavailable["label"])
        self.assertEqual([2, 4], result["backingUnknown"])
        self.assertEqual([2, 3], result["prerequisiteNotEvaluated"])

    def test_coverage_pie_selection_tracks_report_facets_and_clears(self):
        result = self.run_model_scenario("""
const echarts = require(require("path").join(process.cwd(), "web", "echarts.min.js"));
const ODCR_CHART_PALETTE = ["#3fb950", "#8b949e"];
const rows = [
  { ...testBacking("protected", "configured"), ...testPrerequisites("Supported"),
    odcrCoverage: { decision: "required", priority: "high" } },
  { ...testBacking(), ...testPrerequisites("Unsupported"),
    odcrCoverage: { decision: "not_required" } },
  { resourceType: "microsoft.compute/virtualmachinescalesets",
    ...testBacking("unknown", "unknown"), odcrSupportabilityStatus: null, odcrRequirements: null },
];
const feature = createVmCoverageChartsFeature();
feature.odcrTab = "coverage";
const rendered = {};
feature.coverageChartAdapter = (name) => ({
  render: (_, option) => { rendered[name] = option; }, clear: () => {},
});
let active = null;
feature.coverageFacetSelected = (facet, value) => active?.[0] === facet && active?.[1] === value;
const checks = [];
for (const mode of ["none", "subscription"]) {
  feature.coverageReportGroupBy = mode;
  feature.coverageReportView = buildCoverageReportViewModel({
    referenceRows: rows, groupBy: mode, metadata: testMetadata,
    groupDescriptor: () => ({ key: "s", label: "Subscription", missing: false }),
  });
  for (const [name, facet, key] of [
    ["coverage", "association", "configured"],
    ["coverage", "association", "unknown"],
    ["unassociation", "association", "unknown"],
    ["prerequisites", "prerequisiteStatus", "Supported"],
    ["marking", "marking", "marked"],
    ["details", "protection", "unknown"],
  ]) {
    const chartName = mode !== "none" && name !== "details" ? name + "Grouped" : name;
    const chart = echarts.init(null, null, { renderer: "svg", ssr: true, width: 240, height: 240 });
    try {
      active = [facet, key];
      feature.renderCoverageReportCharts();
      const option = rendered[chartName];
      const index = option.series[0].data.findIndex((item) => item.key === key);
      if (index < 0) throw new Error("Missing selectable slice");
      chart.setOption({ ...option, animation: false }, { notMerge: true });
      const selected = chart.getModel().getSeriesByIndex(0).isSelected(index);
      active = null;
      feature.renderCoverageReportCharts();
      chart.setOption({ ...rendered[chartName], animation: false }, { notMerge: true });
      const cleared = !chart.getModel().getSeriesByIndex(0).isSelected(index);
      checks.push({ mode, name, key, selected, cleared,
        colors: Object.fromEntries(option.series[0].data.map((item) => [item.key, item.itemStyle.color])),
      });
    } finally {
      chart.dispose();
    }
  }
}
console.log(JSON.stringify(checks));
""", scripts=["js/shared/resources.js", "js/features/coverage-report-model.js",
              "js/features/vm-coverage-charts.js"])
        self.assertEqual(12, len(result))
        for check in result:
            with self.subTest(mode=check["mode"], chart=check["name"], key=check["key"]):
                self.assertTrue(check["selected"])
                self.assertTrue(check["cleared"])
                if check["name"] in ("coverage", "unassociation"):
                    self.assertEqual({
                        "configured": "#3fb950" if check["name"] == "coverage" else "#f85149",
                        "not_configured": "#8b949e" if check["name"] == "coverage" else "#3fb950",
                        "unknown": "#d29922",
                    }, check["colors"])

    def test_chart_redraw_clears_transient_highlights_without_losing_model_selection(self):
        result = self.run_model_scenario("""
const engine = require(require("path").join(process.cwd(), "web", "echarts.min.js"));
const echarts = {init: () => engine.init(null, null, {renderer:"svg",ssr:true,width:240,height:240})};
global.window = {addEventListener:()=>{},removeEventListener:()=>{}};
const adapter = createEchartsAdapter();
const container = {};
const option = selected => ({animation:false,series:[{type:"pie",selectedMode:"multiple",data:[
  {name:"First",value:1,selected},{name:"Second",value:2,selected:false},
]}]});
try {
  adapter.render(container, option(true));
  adapter.instance.dispatchAction({type:"highlight",seriesIndex:0,dataIndex:0});
  adapter.render(container, option(false));
  const series = adapter.instance.getModel().getSeriesByIndex(0);
  const cleared = !series.isSelected(0)
    && !series.getData().getItemGraphicEl(0).currentStates.includes("emphasis");
  adapter.render(container, option(true));
  const selected = adapter.instance.getModel().getSeriesByIndex(0).isSelected(0);
  console.log(JSON.stringify({cleared,selected}));
} finally {
  adapter.dispose();
}
""", scripts=["js/shared/echarts-adapter.js"])
        self.assertTrue(result["cleared"])
        self.assertTrue(result["selected"])

    def test_animated_coverage_pie_toggle_restores_unselected_slice_positions(self):
        result = self.run_model_scenario("""
const engine = require(require("path").join(process.cwd(), "web", "echarts.min.js"));
const echarts = {init: () => engine.init(null, null, {renderer:"svg",ssr:true,width:240,height:240})};
const ODCR_CHART_PALETTE = ["#3fb950", "#8b949e"];
global.window = {addEventListener:()=>{},removeEventListener:()=>{}};
const feature = createVmCoverageChartsFeature();
const adapter = createEchartsAdapter();
const container = {};
const option = selected => feature.coveragePieOption([
  {name:"First",value:1,selected},{name:"Second",value:2,selected:false},
], "", 17, true);
const position = () => {
  const series = adapter.instance.getModel().getSeriesByIndex(0);
  const element = series.getData().getItemGraphicEl(0);
  return {selected:!!series.isSelected(0),x:element.x,y:element.y};
};
const cycles = [];
try {
  adapter.render(container, option(false));
  const baseline = position();
  for (let i=0;i<3;i++) {
    adapter.instance.dispatchAction({type:"toggleSelect",seriesIndex:0,dataIndex:0});
    adapter.render(container, option(true));
    const active = position();
    adapter.instance.dispatchAction({type:"toggleSelect",seriesIndex:0,dataIndex:0});
    adapter.render(container, option(false));
    const cleared = position();
    cycles.push({active,cleared,delta:Math.hypot(cleared.x-baseline.x,cleared.y-baseline.y)});
  }
  console.log(JSON.stringify(cycles));
} finally {
  adapter.dispose();
}
""", scripts=["js/shared/echarts-adapter.js", "js/features/vm-coverage-charts.js"])
        for index, cycle in enumerate(result):
            with self.subTest(cycle=index):
                self.assertTrue(cycle["active"]["selected"])
                self.assertGreater(abs(cycle["active"]["x"]) + abs(cycle["active"]["y"]), 0)
                self.assertFalse(cycle["cleared"]["selected"])
                self.assertAlmostEqual(0, cycle["delta"])

    def test_aks_crg_warning_requires_comparison_evidence_and_compares_ids_not_names(self):
        result = self.run_model_scenario("""
const cases = [["a", "a"], [null, null], [null, "b"], ["a", "b"], ["a", null]];
const warnings = cases.map(([pool, backing]) => coverageCrgWarning({
  id: "pool", resourceType: COVERAGE_RESOURCE_TYPES[2].value,
  capacityReservationGroupId: pool, configuredAssociation: {status:pool ? "configured" : "not_configured"},
}, { resources: { pool: { modelIds: { ids: ["one", "two"] }, instanceIds: { ids: [] } } },
  models: { one: { sourceState:"available", name: "model-one", capacityReservationGroupId: pool, configuredAssociation: {status:"configured"} },
    two: { sourceState:"available", name: "model-two", capacityReservationGroupId: backing, configuredAssociation: {status:"configured"} } },
  instances: {} }));
warnings.push(coverageCrgWarning({ capacityReservationGroupId: "A", typeDetails: {} }));
console.log(JSON.stringify(warnings));
""", scripts=["js/features/vm-coverage.js"])
        self.assertEqual([False, False, True, True, True, False], [bool(item) for item in result])
        for warning in result[2:5]:
            self.assertEqual("Node pool and backing VMSS configurations differ. Click to see details.", warning)

    def test_mixed_coverage_type_zone_flexible_search_export_and_bulk_edit(self):
        result = self.run_model_scenario("""
(async () => {
const feature = Object.assign(testVmCoverageFeature(), createCoverageEditorFeature());
feature.scheduleCoverageReportCharts = () => {};
feature.notify = () => {};
feature.vmMetadata = { ...testMetadata, businessContext: { fields: {} } };
const base = { subscriptionId: "s", resourceGroup: "rg", location: "region", vmSize: "size",
  logicalZones: ["1", "3"], physicalZones: ["az3", "az1"], odcrCoverage: null };
feature.vms = [
  { ...base, id: "vm", name: "vm", resourceType: COVERAGE_RESOURCE_TYPES[0].value,
    typeDetails: { isVmssFlexible: false }, ...testBacking(),
    ...testPrerequisites("Supported") },
  { ...base, id: "vmss", name: "scale-set", resourceType: COVERAGE_RESOURCE_TYPES[1].value,
    typeDetails: {}, ...testBacking("no_current_instances"), odcrRequirements: null,
    odcrSupportabilityStatus: null },
  { ...base, id: "pool", name: "system", resourceType: COVERAGE_RESOURCE_TYPES[2].value,
    typeDetails: { clusterName: "cluster" }, ...testBacking("no_current_instances"),
    odcrRequirements: null, odcrSupportabilityStatus: null },
];
feature.protectionDetails = { resources: Object.fromEntries(feature.vms.map(row =>
  [row.id, { matchingReservationIds: { state: "complete", ids: [] } }])), capacityReservations: {} };
feature.seedVmFilterOptions(feature.vms);
feature.rebuildVmView();
const all = { ids: feature.filteredVms.map((row) => row.id),
  population: feature.coverageReportView.referenceCount };
const types = feature.vmFilters.find((filter) => filter.key === "resourceType");
types.selected = [COVERAGE_RESOURCE_TYPES[2].value];
feature.rebuildVmView();
const pools = { ids: feature.filteredVms.map((row) => row.id), count: feature.coverageReportView.referenceCount };
feature.clearCoverageReportSelections();
const typesRetained = [...types.selected];
feature.resetLocalVmFilters();
const zones = feature.vmFilters.find((filter) => filter.key === "deploymentType");
zones.selected = ["Zone 3"];
feature.rebuildVmView();
const anyZone = feature.filteredVms.length;
feature.resetLocalVmFilters();
feature.vmFilters.find((filter) => filter.key === "vmssFlexible").selected = [false];
feature.rebuildVmView();
const nonFlexible = feature.filteredVms.map((row) => row.id);
feature.resetLocalVmFilters();
feature.onVmSearchInput("cluster / system");
const searched = feature.filteredVms.map((row) => row.id);
feature.resetLocalVmFilters();
feature.onVmSearchInput("Log Zone 3");
const searchedZone = feature.filteredVms.map((row) => row.id);
feature.resetLocalVmFilters();
feature.onVmSearchInput("Log Zone 1, 3");
const searchedZoneList = feature.filteredVms.map((row) => row.id);
feature.resetLocalVmFilters();
let exported;
global.downloadCsv = (name, columns, rows) => { exported = { name, rows: rows.map((row) =>
  Object.fromEntries(columns.map(([key, value]) => [key, value(row)]))) }; };
feature.exportVmsCsv();
global.requestJson = async (_url, options) => {
  const body = JSON.parse(options.body);
  return { value: body.resourceIds.map((resourceId) => ({ resourceId, odcrCoverage: {
    decision: body.decision, priority: body.priority, updatedBy: { displayName: "Editor" },
    updatedAt: "2026-12-07T10:00:00Z",
  } })) };
};
feature.openCoverageEditorForVms(feature.vms);
feature.selectCoverageDecision("required");
await feature.saveCoverageDecision();
console.log(JSON.stringify({ all, pools, typesRetained, anyZone, nonFlexible, searched, searchedZone, searchedZoneList, exported,
  filterOrder: feature.vmFilters.map((filter) => filter.key),
  decisions: feature.vms.map((row) => row.odcrCoverage),
  flexible: feature.vms.map((row) => feature.vmFlexibleText(row)),
  fraction: feature.backingFraction(feature.vms[1]),
}));
})().catch((error) => { console.error(error); process.exitCode = 1; });
""", scripts=[
            "js/shared/http.js", "js/shared/tables.js", "js/shared/resources.js",
            "js/shared/business-context.js", "js/shared/report-model.js",
            "js/features/coverage-report-model.js", "js/features/vm-coverage.js",
            "js/features/coverage-editor.js",
        ])
        self.assertEqual(3, result["all"]["population"])
        self.assertEqual(
            result["filterOrder"].index("deploymentType") + 1,
            result["filterOrder"].index("resourceType"),
        )
        self.assertEqual({"ids": ["pool"], "count": 1}, result["pools"])
        self.assertEqual(["microsoft.containerservice/managedclusters/agentpools"], result["typesRetained"])
        self.assertEqual(3, result["anyZone"])
        self.assertEqual(["vm"], result["nonFlexible"])
        self.assertEqual(["pool"], result["searched"])
        self.assertEqual(["vm", "vmss", "pool"], result["searchedZone"])
        self.assertEqual(["vm", "vmss", "pool"], result["searchedZoneList"])
        self.assertEqual(["No", "Not applicable", "Not applicable"], result["flexible"])
        self.assertEqual("", result["fraction"])
        self.assertEqual("", result["exported"]["rows"][0]["Matching reservation names"])
        self.assertEqual("Log Zone 1, 3", result["exported"]["rows"][0]["Deployment"])
        self.assertEqual("cluster / system", result["exported"]["rows"][2]["Name"])
        self.assertTrue(all(item["updatedBy"]["displayName"] == "Editor" for item in result["decisions"]))

    def test_coverage_warning_tooltip_fits_viewport_and_follows_focus_scrolling(self):
        result = self.run_model_scenario("""
global.window = { innerWidth: 390, innerHeight: 300 };
const feature = testVmCoverageFeature();
const pending = [];
feature.$nextTick = (callback) => pending.push(callback);
let height = 250;
feature.$refs = { coverageCrgTooltip: { getBoundingClientRect: () => ({ height }) } };
const rect = { left: 360, right: 378, top: 240, bottom: 258 };
const anchor = { getBoundingClientRect: () => rect };
feature.protectionDetails = { resources: {pool: { modelIds:{ids:["model"]},instanceIds:{ids:[]} }},
  models: {model: {id:"model", sourceState:"available", capacityReservationGroupId:"/backing", configuredAssociation:{status:"configured"}}} };
feature.showCoverageCrgTooltip({ id: "pool", resourceType:COVERAGE_RESOURCE_TYPES[2].value,
  capacityReservationGroupId: null, configuredAssociation:{status:"not_configured"} }, anchor);
pending.shift()();
const first = { left: feature.coverageCrgTooltip.left,
  top: feature.coverageCrgTooltip.top - height,
  bottom: feature.coverageCrgTooltip.top };
rect.top = 60;
rect.bottom = 78;
height = 100;
feature.positionCoverageCrgTooltip();
const moved = { top: feature.coverageCrgTooltip.top, above: feature.coverageCrgTooltip.showAbove };
feature.hideCoverageCrgTooltip();
pending.forEach((callback) => callback());
const dismissed = feature.coverageCrgTooltip === null;
feature.showCoverageCrgTooltip({ id: "unresolved", typeDetails: {} }, anchor);
console.log(JSON.stringify({ first, moved, dismissed, noWarning: feature.coverageCrgTooltip === null }));
""", scripts=["js/shared/http.js", "js/features/vm-coverage.js"])
        self.assertGreaterEqual(result["first"]["left"], 12)
        self.assertGreaterEqual(result["first"]["top"], 12)
        self.assertLessEqual(result["first"]["bottom"], 288)
        self.assertEqual({"top": 86, "above": False}, result["moved"])
        self.assertTrue(result["dismissed"])
        self.assertTrue(result["noWarning"])

    def test_business_context_fields_unwrap_generation_metadata(self):
        result = self.run_model_scenario("""
console.log(JSON.stringify(businessContextFields({ businessContext: {
  generation: "context-1",
  publishedAt: "2026-08-28T19:00:12.211Z",
  fields: { environment: "Environment", costCenter: "Cost Center" },
}})));
""", scripts=["js/shared/business-context.js"])

        self.assertEqual(
            [
                {"key": "environment", "name": "Environment"},
                {"key": "costCenter", "name": "Cost Center"},
            ],
            result,
        )

    def test_feature_composition_rejects_duplicate_properties(self):
        result = self.run_model_scenario("""
let message = "";
try {
  applyFeatures({ shared: 1 }, { distinct: 2 }, { shared: 3 });
} catch (error) {
  message = error.message;
}
console.log(JSON.stringify({ message }));
""", scripts=["app.js"])

        self.assertEqual("Duplicate Alpine feature property: shared", result["message"])

    def test_business_context_fields_support_legacy_flat_metadata(self):
        result = self.run_model_scenario("""
console.log(JSON.stringify(businessContextFields({ businessContext: {
  environment: "Environment",
}})));
""", scripts=["js/shared/business-context.js"])

        self.assertEqual([{"key": "environment", "name": "Environment"}], result)

    def test_location_options_use_display_labels_and_canonical_values(self):
        result = self.run_model_scenario("""
console.log(JSON.stringify(locationTableOptions([
  { location: "westus", locationDisplayName: "West US" },
  { location: "northeurope", locationDisplayName: "North Europe" },
])));
""", scripts=["js/shared/resources.js"])

        self.assertEqual(
            [
                {"value": "northeurope", "label": "North Europe"},
                {"value": "westus", "label": "West US"},
            ],
            result,
        )

    def test_allocation_events_vm_list_uses_shared_filters_sorting_and_pagination(self):
        result = self.run_model_scenario("""
const feature = testAllocationEventsFeature();
feature.zoneDisplayMode = "logical";
Object.defineProperty(feature, "zoneDisplayPrefix", {
  get() { return this.zoneDisplayMode === "physical" ? "Phy" : "Log"; },
});
feature.allocationVmMetadata = { businessContext: { fields: { service: "Service" } } };
feature.allocationVms = [
  { id: "3", name: "vm-c", subscriptionId: "sub-b", subscriptionName: "B", resourceGroup: "rg-2",
    location: "eastus", locationDisplayName: "East US", logicalZone: "1", physicalZone: "3", vmSize: "Standard_D4s_v5",
    powerState: "VM deallocated", businessContext: { service: "Payments" } },
  { id: "1", name: "vm-a", subscriptionId: "sub-a", subscriptionName: "A", resourceGroup: "rg-1",
    location: "westeurope", locationDisplayName: "West Europe", logicalZone: null, vmSize: "Standard_D2s_v5",
    powerState: "VM running", businessContext: { service: "Core" } },
  { id: "2", name: "vm-b", subscriptionId: "sub-a", subscriptionName: "A", resourceGroup: "rg-1",
    location: "eastus", locationDisplayName: "East US", logicalZone: "2", physicalZone: "1", vmSize: "Standard_D2s_v5",
    powerState: "VM running", businessContext: { service: "Payments" } },
];
feature.syncAllocationVmBusinessContextFilters();
feature.seedAllocationVmFilterOptions();
feature.rebuildAllocationVmView();
const initial = feature.allocationVmRows.map((row) => row.name);
const deploymentFilter = feature.allocationVmFilters.find((item) => item.key === "deploymentType");
const logicalOptionLabels = deploymentFilter.options.map((option) => option.label);
deploymentFilter.selected = ["Zone 1"];
feature.zoneDisplayMode = "physical";
feature.seedAllocationVmDeploymentFilterOptions();
feature.rebuildAllocationVmView();
const physicalOptionLabels = deploymentFilter.options.map((option) => option.label);
const physicalSelectionReset = [...deploymentFilter.selected];
const physicalDeployments = feature.allocationVmRows.map((row) => feature.allocationVmDeploymentDisplay(row));
feature.zoneDisplayMode = "logical";
feature.seedAllocationVmDeploymentFilterOptions();
feature.rebuildAllocationVmView();
feature.allocationVmSearch = "payments";
feature.rebuildAllocationVmView();
const searched = feature.allocationVmRows.map((row) => row.name);
feature.allocationVmSearch = "";
const power = feature.allocationVmFilters.find((item) => item.key === "powerState");
power.selected = ["VM running"];
feature.rebuildAllocationVmView();
const filtered = feature.allocationVmRows.map((row) => row.name);
feature.allocationVmPageSize = 1;
feature.rebuildAllocationVmView();
feature.setAllocationVmPage(2);
console.log(JSON.stringify({
  initial,
  logicalOptionLabels,
  physicalOptionLabels,
  physicalSelectionReset,
  physicalDeployments,
  searched,
  filtered,
  pageCount: feature.allocationVmPageCount,
  secondPage: feature.paginatedAllocationVms.map((row) => row.name),
}));
""", scripts=[
            "js/shared/http.js",
            "js/shared/tables.js",
            "js/shared/resources.js",
            "js/shared/business-context.js",
            "js/features/allocation-events.js",
        ])

        self.assertEqual(["vm-a", "vm-b", "vm-c"], result["initial"])
        self.assertEqual(["Regional", "Log Zone 1", "Log Zone 2"], result["logicalOptionLabels"])
        self.assertEqual(["Regional", "Phy Zone 1", "Phy Zone 3"], result["physicalOptionLabels"])
        self.assertEqual(
            ["Regional", "Zone 1", "Zone 3"],
            result["physicalSelectionReset"],
        )
        self.assertEqual(["Regional", "Phy Zone 1", "Phy Zone 3"], result["physicalDeployments"])
        self.assertEqual(["vm-b", "vm-c"], result["searched"])
        self.assertEqual(["vm-a", "vm-b"], result["filtered"])
        self.assertEqual(2, result["pageCount"])
        self.assertEqual(["vm-b"], result["secondPage"])

    def test_allocation_events_metrics_follow_period_and_failure_scope(self):
        result = self.run_model_scenario("""
const feature = testAllocationEventsFeature();
feature.relativeTimeText = () => "2 hours ago";
feature.formatDateTimeWithTimeZone = (value) => `LOCAL(${new Date(value).toISOString()}) (Europe/Paris)`;
feature.allocationVmMetadata = {
  activityLog: {
    coverageEnd: "2026-09-23T14:40:00Z",
  },
};
feature.allocationVms = [
  {
    id: "a", name: "vm-a",
    allocation: {
      periods: {
        "7d": { succeeded: 3, failed: 1, confirmedAllocationFailures: 1, complete: true },
        "30d": {
          succeeded: 39, failed: 3, confirmedAllocationFailures: 1, complete: true,
          start: "2026-08-24T14:40:00Z", end: "2026-09-23T14:40:00Z",
        },
      },
      lastAllocation: { timestamp: "2026-09-23T12:40:00Z", outcome: "succeeded", action: "restart" },
      lastFailure: {
        timestamp: "2026-09-20T12:40:00Z", action: "start",
        errorCode: "ZonalAllocationFailed", errorMessage: "No zonal capacity.",
      },
    },
  },
  {
    id: "b", name: "vm-b",
    allocation: {
      periods: {
        "7d": { succeeded: 1, failed: 0, confirmedAllocationFailures: 0, complete: true },
        "30d": { succeeded: 1, failed: 0, confirmedAllocationFailures: 0, complete: true },
      },
      lastAllocation: null, lastFailure: null,
    },
  },
  {
    id: "c", name: "vm-c",
    allocation: {
      periods: {
        "7d": { succeeded: 0, failed: 0, confirmedAllocationFailures: 0, complete: false },
        "30d": { succeeded: 0, failed: 0, confirmedAllocationFailures: 0, complete: false },
      },
    },
  },
  {
    id: "d", name: "vm-d",
    allocation: {
      periods: {
        "7d": { succeeded: 0, failed: 2, confirmedAllocationFailures: 0, complete: true },
        "30d": { succeeded: 0, failed: 2, confirmedAllocationFailures: 0, complete: true },
      },
    },
  },
];
const confirmed = {
  counts: feature.allocationVmSuccessCounts(feature.allocationVms[0]),
  rate: feature.allocationVmSuccessRate(feature.allocationVms[0]),
  excludedState: feature.allocationVmSuccessEmptyText(feature.allocationVms[3]),
};
feature.toggleAllocationVmConfirmedFailuresOnly();
const allFailures = {
  counts: feature.allocationVmSuccessCounts(feature.allocationVms[0]),
  rate: feature.allocationVmSuccessRate(feature.allocationVms[0]),
  failedOnlyRate: feature.allocationVmSuccessRate(feature.allocationVms[3]),
};
feature.setAllocationVmPeriod("7d");
const sevenDays = {
  counts: feature.allocationVmSuccessCounts(feature.allocationVms[0]),
  rate: feature.allocationVmSuccessRate(feature.allocationVms[0]),
};
feature.allocationVmPeriod = "30d";
feature.allocationVmSort = { key: "allocationSuccess", direction: "desc" };
const sorted = feature.sortAllocationVmsBySuccess([...feature.allocationVms]).map((row) => row.name);
feature.allocationVmSort = { key: "name", direction: "asc" };
feature.toggleAllocationVmFailuresOnly();
const allFailureVmNames = feature.allocationVmRows.map((row) => row.name);
feature.toggleAllocationVmConfirmedFailuresOnly();
const confirmedFailureVmNames = feature.allocationVmRows.map((row) => row.name);
console.log(JSON.stringify({
  confirmed,
  allFailures,
  sevenDays,
  sorted,
  allFailureVmNames,
  confirmedFailureVmNames,
  periodTooltip: feature.allocationVmPeriodTooltip(),
  successTooltip: feature.allocationVmSuccessTooltip(feature.allocationVms[0]),
  lastAllocation: feature.allocationVmLastAllocationText(feature.allocationVms[0]),
  lastAllocationTitle: feature.allocationVmLastAllocationTitle(feature.allocationVms[0]),
  lastFailure: feature.allocationVmLastFailureText(feature.allocationVms[0]),
}));
""", scripts=[
            "js/shared/http.js",
            "js/shared/tables.js",
            "js/shared/resources.js",
            "js/shared/business-context.js",
            "js/features/allocation-events.js",
        ])

        self.assertTrue(result["confirmed"]["counts"].startswith("39 ok"))
        self.assertIn("1 failed", result["confirmed"]["counts"])
        self.assertEqual("97.5%", result["confirmed"]["rate"])
        self.assertEqual("No matching events", result["confirmed"]["excludedState"])
        self.assertTrue(result["allFailures"]["counts"].startswith("39 ok"))
        self.assertIn("3 failed", result["allFailures"]["counts"])
        self.assertEqual("92.9%", result["allFailures"]["rate"])
        self.assertEqual("0%", result["allFailures"]["failedOnlyRate"])
        self.assertTrue(result["sevenDays"]["counts"].startswith("3 ok"))
        self.assertIn("1 failed", result["sevenDays"]["counts"])
        self.assertEqual("75%", result["sevenDays"]["rate"])
        self.assertEqual(["vm-b", "vm-a", "vm-d", "vm-c"], result["sorted"])
        self.assertEqual(["vm-a", "vm-d"], result["allFailureVmNames"])
        self.assertEqual(["vm-a"], result["confirmedFailureVmNames"])
        self.assertIn("LOCAL(2026-08-24T14:40:00.000Z) (Europe/Paris)", result["periodTooltip"])
        self.assertIn("LOCAL(2026-09-23T14:40:00.000Z) (Europe/Paris)", result["periodTooltip"])
        self.assertIn("latest complete UTC day", result["periodTooltip"])
        self.assertIn("VM create operations", result["periodTooltip"])
        self.assertIn("Only AllocationFailed and ZonalAllocationFailed", result["successTooltip"])
        self.assertIn("LOCAL(2026-08-24T14:40:00.000Z) (Europe/Paris)", result["successTooltip"])
        self.assertTrue(result["lastAllocation"].startswith("Succeeded"))
        self.assertTrue(result["lastAllocation"].endswith("2 hours ago"))
        self.assertIn("LOCAL(2026-09-23T12:40:00.000Z) (Europe/Paris)", result["lastAllocationTitle"])
        self.assertTrue(result["lastFailure"].startswith("ZonalAllocationFailed"))
        self.assertTrue(result["lastFailure"].endswith("2 hours ago"))

    def test_allocation_csv_leaves_incomplete_period_counts_blank(self):
        result = self.run_model_scenario("""
const feature = testAllocationEventsFeature();
const incomplete = {
  allocation: {
    periods: {
      "30d": {
        complete: false,
        succeeded: 4,
        failed: 2,
        confirmedAllocationFailures: 1,
      },
    },
  },
};
const complete = {
  allocation: {
    periods: {
      "30d": {
        complete: true,
        succeeded: 4,
        failed: 2,
        confirmedAllocationFailures: 1,
      },
    },
  },
};
console.log(JSON.stringify({
  incompleteSuccess: feature.allocationVmCsvMetricValue(incomplete, "succeeded"),
  incompleteFailure: feature.allocationVmCsvPeriodValue(incomplete, "failed"),
  completeSuccess: feature.allocationVmCsvMetricValue(complete, "succeeded"),
  completeFailure: feature.allocationVmCsvPeriodValue(complete, "failed"),
}));
""", scripts=[
            "js/shared/http.js",
            "js/shared/tables.js",
            "js/shared/resources.js",
            "js/shared/business-context.js",
            "js/features/allocation-events.js",
        ])

        self.assertEqual("", result["incompleteSuccess"])
        self.assertEqual("", result["incompleteFailure"])
        self.assertEqual(4, result["completeSuccess"])
        self.assertEqual(2, result["completeFailure"])

    def test_allocation_refresh_failure_does_not_present_empty_success_state(self):
        result = self.run_model_scenario("""
requestJson = async () => { throw new Error("graph unavailable"); };
(async () => {
  const feature = testAllocationEventsFeature();
  feature.allocationVmsLoaded = true;
  feature.allocationVms = [{ id: "old" }];
  feature.globalScopeRequest = () => ({});
  feature.notify = (message) => { feature.notification = message; };
  await feature.loadAllocationEventVms();
  console.log(JSON.stringify({
    loaded: feature.allocationVmsLoaded,
    loading: feature.allocationVmsLoading,
    rows: feature.allocationVms.length,
    notification: feature.notification,
  }));
})();
""", scripts=[
            "js/shared/http.js",
            "js/shared/tables.js",
            "js/shared/resources.js",
            "js/shared/business-context.js",
            "js/features/allocation-events.js",
        ])

        self.assertFalse(result["loaded"])
        self.assertFalse(result["loading"])
        self.assertEqual(0, result["rows"])
        self.assertIn("graph unavailable", result["notification"])

    def test_allocation_timeline_groups_events_and_projects_details(self):
        result = self.run_model_scenario("""
const feature = testAllocationEventsFeature();
feature.humanDuration = (seconds) => `${seconds}s`;
feature.formatDateTimeWithTimeZone = (value) => `local:${value}`;
feature.relativeTimeText = () => "relative";
feature.allocationTimelineData = {
  metadata: { schemaVersion: 1 },
  coverage: {
    start: "2026-08-24T12:00:00Z",
    end: "2026-09-23T12:00:00Z",
    complete: true,
    stale: false,
  },
  events: [
    {
      id: "newest", recipe: "vm-lifecycle", type: "lifecycle", action: "Start",
      timestamp: "2026-09-23T12:00:00Z", outcome: "failed",
      details: {},
      error: {
        code: "ResourceOperationFailure",
        message: "The operation failed.",
        detailCount: 2,
        details: [
          { code: "OtherFailure", message: "Other detail." },
          { code: "AllocationFailed", message: "No capacity." },
        ],
        codes: ["ResourceOperationFailure", "OtherFailure", "AllocationFailed"],
        hasAllocationFailure: true,
      },
    },
    {
      id: "config", recipe: "vm-configuration", type: "configuration", action: "Write",
      timestamp: "2026-09-23T10:30:00Z", outcome: "succeeded",
      details: {
        vmSize: "Standard_D4s_v5", zones: ["1"], physicalZones: ["2"],
        location: "eastus", locationDisplayName: "East US",
        provisioningState: "Updating", errorCode: null,
      },
    },
    {
      id: "oldest", recipe: "vm-lifecycle", type: "lifecycle", action: "Deallocate",
      timestamp: "2026-09-21T10:30:00Z", outcome: "succeeded", details: {},
    },
  ],
};
const groups = feature.allocationTimelineGroups;
console.log(JSON.stringify({
  coverage: feature.allocationTimelineCoverageText(),
  coverageState: feature.allocationTimelineCoverageState(),
  groupKeys: groups.map((group) => group.key),
  eventIds: groups.flatMap((group) => group.events.map((event) => event.id)),
  gaps: groups.flatMap((group) => group.events.map((event) => event.gapText)),
  lastFlags: groups.flatMap((group) => group.events.map((event) => event.isLast)),
  lifecycleTitle: feature.allocationTimelineEventTitle(groups[0].events[0]),
  configTitle: feature.allocationTimelineEventTitle(groups[0].events[1]),
  createTitle: feature.allocationTimelineEventTitle({
    recipe: "vm-configuration", action: "Write", details: { provisioningState: "Creating" },
  }),
  currentTitle: feature.allocationTimelineEventTitle({ recipe: "current-state" }),
  outcomeClass: feature.allocationTimelineOutcomeClass("failed"),
  details: feature.allocationTimelineDetailEntries(groups[0].events[1]),
  createDetails: feature.allocationTimelineDetailEntries({
    recipe: "vm-configuration",
    details: {
      location: "eastus", locationDisplayName: "East US", provisioningState: "Creating",
    },
  }),
  logicalZone: feature.allocationTimelineZoneDisplay(groups[0].events[1]),
  physicalZone: (() => {
    feature.zoneDisplayMode = "physical";
    return feature.allocationTimelineZoneDisplay(groups[0].events[1]);
  })(),
  missingZone: feature.allocationTimelineZoneDisplay({ details: {} }),
  regionalCreate: feature.allocationTimelineZoneDisplay({
    recipe: "vm-configuration", details: { provisioningState: "Creating" },
  }),
  regionalZone: feature.allocationTimelineZoneDisplay({ details: { zones: [] } }),
  errorTitle: feature.allocationTimelineErrorDetailTitle(groups[0].events[0].error.details[1], 1),
  errorJson: feature.allocationTimelineErrorJson(groups[0].events[0]),
}));
""", scripts=[
            "js/shared/http.js",
            "js/shared/tables.js",
            "js/shared/resources.js",
            "js/shared/business-context.js",
            "js/features/allocation-events.js",
        ])

        self.assertIn("local:2026-08-24T12:00:00Z", result["coverage"])
        self.assertEqual("complete", result["coverageState"])
        self.assertEqual(["2026-09-23", "2026-09-21"], result["groupKeys"])
        self.assertEqual(["newest", "config", "oldest"], result["eventIds"])
        self.assertEqual(["5400s between events", "172800s between events", ""], result["gaps"])
        self.assertEqual([False, False, True], result["lastFlags"])
        self.assertEqual("Start", result["lifecycleTitle"])
        self.assertEqual("VM configuration updated", result["configTitle"])
        self.assertEqual("VM created", result["createTitle"])
        self.assertEqual("Current configuration", result["currentTitle"])
        self.assertEqual("err", result["outcomeClass"])
        self.assertEqual("Log Zone 1", result["logicalZone"])
        self.assertEqual("Phy Zone 2", result["physicalZone"])
        self.assertEqual("Not provided", result["missingZone"])
        self.assertEqual("Regional", result["regionalCreate"])
        self.assertEqual("Regional", result["regionalZone"])
        self.assertEqual("AllocationFailed", result["errorTitle"])
        self.assertIn('"OtherFailure"', result["errorJson"])
        self.assertIn('"AllocationFailed"', result["errorJson"])
        self.assertEqual(
            [
                {"key": "vmSize", "label": "VM size", "value": "Standard_D4s_v5"},
                {"key": "provisioningState", "label": "Provisioning state", "value": "Updating"},
            ],
            result["details"],
        )
        self.assertEqual(
            [
                {"key": "location", "label": "Location", "value": "East US"},
                {"key": "provisioningState", "label": "Provisioning state", "value": "Creating"},
            ],
            result["createDetails"],
        )

    def test_location_report_groups_display_reference_name_with_canonical_key(self):
        result = self.run_model_scenario("""
const row = { location: "northeurope", locationDisplayName: "North Europe" };
const coverage = testVmCoverageFeature();
coverage.coverageReportGroupBy = "location";
console.log(JSON.stringify({
  coverage: coverage.coverageReportGroupDescriptor(row),
  usage: odcrUsageChartGroup(row, "location"),
}));
""", scripts=[
            "js/shared/resources.js",
            "js/shared/http.js",
            "js/shared/business-context.js",
            "js/features/vm-coverage.js",
            "js/features/odcr-usage-model.js",
        ])

        self.assertEqual(
            {"key": "location:northeurope", "label": "North Europe", "missing": False},
            result["coverage"],
        )
        self.assertEqual(
            {"name": "North Europe", "filterValue": "northeurope"},
            result["usage"],
        )

    def test_odcr_defaults_numeric_sort_and_filtered_summary(self):
        result = self.run_model_scenario("""
const assert = require("node:assert/strict");
const feature = testOdcrUsageFeature();
feature.scheduleOdcrUsageChartRender = () => {};
feature.odcrUsageHideLowUsage = false;
feature.odcrUsageMetadata = {usage: {isAvailable: true, currency: "EUR"}};
const row = (id, cost, hours, deleted = false) => ({
  id, name: id, resourceExists: !deleted,
  last30DaysUnusedCost: cost, last30DaysUnusedHours: hours,
});
feature.odcrUsageRows = [
  row("decimal-high", 9.9, 1),
  row("decimal-low", 9.11, 5),
  row("large", 100, 2),
  row("zero", 0, 0),
  row("deleted", 200, 8, true),
];
feature.odcrUsageReservations = feature.odcrUsageRows;
feature.odcrUsagePageSize = 2;
feature.rebuildOdcrUsageView();
assert.equal(feature.odcrUsageMetric, "cost");
assert.deepEqual(feature.odcrUsageSort, {key: "last30Days", direction: "desc"});
assert.deepEqual(feature.filteredOdcrUsageRows.map(row => row.id), ["large", "decimal-high", "decimal-low", "zero"]);
assert.equal(feature.paginatedOdcrUsageRows.length, 2);
const expected = value => feature.formatOdcrUsageValue(value);
assert.equal(feature.odcrUsageSummary(), `30-day unused: ${expected(119.01)}`);
assert.equal(feature.odcrUsageUnit(), "EUR");
feature.setOdcrUsageMetric("hours");
assert.equal(feature.odcrUsageUnit(), "hours");
assert.deepEqual(feature.filteredOdcrUsageRows.map(row => row.id), ["decimal-low", "large", "decimal-high", "zero"]);
assert.equal(feature.odcrUsageSummary(), "30-day unused: 8 h");
feature.toggleOdcrUsageDeleted();
assert.equal(feature.filteredOdcrUsageRows[0].id, "deleted");
assert.equal(feature.odcrUsageSummary(), "30-day unused: 16 h");
feature.onOdcrUsageSearchInput("decimal");
assert.equal(feature.odcrUsageSummary(), "30-day unused: 6 h");
feature.onOdcrUsageSearchInput("no match");
assert.equal(feature.odcrUsageSummary(), "30-day unused: 0 h");
feature.onOdcrUsageSearchInput("");
feature.odcrUsageRows.push(row("unavailable", null, null));
feature.rebuildOdcrUsageView();
assert.equal(feature.filteredOdcrUsageRows.at(-1).id, "unavailable");
assert.equal(feature.odcrUsageSummary(), "30-day unused: —");
feature.cycleOdcrUsageSort("last30Days");
assert.equal(feature.filteredOdcrUsageRows[0].id, "zero");
assert.equal(feature.filteredOdcrUsageRows.at(-1).id, "unavailable");
feature.odcrUsageGroupRows = [row("empty", 0, 0)];
feature.setOdcrUsageView("group");
assert.deepEqual(feature.odcrUsageSort, {key: "last30Days", direction: "desc"});
assert.equal(feature.odcrUsageSummary(), "30-day unused: 0 h");
console.log(JSON.stringify({checked: true}));
""", scripts=[
            "js/shared/http.js", "js/shared/tables.js", "js/shared/business-context.js",
            "js/features/odcr-usage.js",
        ])
        self.assertTrue(result["checked"])

    def test_odcr_low_usage_filter_uses_thirty_day_hours_and_selected_pricing_models(self):
        result = self.run_model_scenario("""
const assert = require("node:assert/strict");
const feature = testOdcrUsageFeature();
feature.scheduleOdcrUsageChartRender = () => {};
feature.zoneDisplayMode = "logical";
const dates = Array.from({length: 30}, (_, i) => `2026-11-${String(i + 1).padStart(2, "0")}`);
feature.odcrUsageMetadata = {usage: {
  dates, isAvailable: true, currency: "USD",
  pricingModelBreakdown: {isAvailable: true, values: ["OnDemand", "SavingsPlan"]},
}};
const series = value => value === null ? Array(30).fill(null) : [...Array(29).fill(0), value];
const row = (id, hours, cost) => ({
  id, name: id, resourceExists: true, logicalZones: [],
  ...odcrUsageMetrics(series(hours), series(cost)),
  pricingModelUsage: {OnDemand: {unusedHours: series(hours), unusedCost: series(cost)}},
});
const multi = row("multi", 1.2, 10);
multi.pricingModelUsage = {
  OnDemand: {unusedHours: series(0.6), unusedCost: series(10)},
  SavingsPlan: {unusedHours: series(0.6), unusedCost: series(0)},
};
const exact = row("exact", 1, 0);
exact.unusedHours = [1, ...Array(29).fill(0)];
Object.assign(exact, odcrUsageMetrics(exact.unusedHours, exact.unusedCost));
exact.pricingModelUsage.OnDemand.unusedHours = exact.unusedHours;
feature.odcrUsageReservations = [
  row("below", 0.9999, 99), exact, row("above", 1.0001, 2),
  row("zero", 0, 0), row("unknown", null, null), multi,
];
feature.odcrUsageRows = feature.odcrUsageReservations;
const ids = () => feature.filteredOdcrUsageRows.map(row => row.id).sort();
feature.rebuildOdcrUsageView();
assert.equal(feature.odcrUsageHideLowUsage, true);
assert.deepEqual(ids(), ["above", "exact", "multi", "unknown"]);
assert.equal(feature.filteredOdcrUsageRows.find(row => row.id === "exact").lastDayUnusedHours, 0);
feature.setOdcrUsageMetric("hours");
assert.deepEqual(ids(), ["above", "exact", "multi", "unknown"], "Threshold is independent of the metric");
feature.setOdcrUsageMetric("cost");
const pricing = feature.odcrUsageFilters.find(filter => filter.key === "pricingModel");
pricing.options = ["OnDemand", "SavingsPlan"].map(value => ({value, label: value}));
pricing.selected = ["OnDemand"];
feature.onOdcrUsageFilterChange();
assert.deepEqual(ids(), ["above", "exact", "unknown"], "A model selection can take a row below one hour");
let csvIds;
global.downloadCsv = (name, columns, rows) => { csvIds = rows.map(row => row.id).sort(); };
feature.exportOdcrUsageCsv();
assert.deepEqual(csvIds, ids());
const chart = buildOdcrUsageChartData(feature.filteredOdcrUsageRows, dates, "hours", "capacityReservation");
assert.equal(chart.length, 3);
feature.toggleOdcrUsageLowUsage();
assert.deepEqual(ids(), ["above", "below", "exact", "multi", "unknown", "zero"]);
assert.equal(feature.odcrUsagePageStart(), 1);
assert.equal(feature.odcrUsagePageEnd(), 6);
feature.odcrUsageGroupRows = [
  row("group-below", 0.9, 30), row("group-exact", 1, 0), row("group-above", 1.1, 2),
];
feature.odcrUsageGroupRows[2].pricingModelUsage.SavingsPlan = {unusedHours: series(0), unusedCost: series(0)};
feature.setOdcrUsageView("group");
assert.equal(feature.odcrUsageHideLowUsage, false, "View changes preserve the checkbox");
assert.equal(feature.filteredOdcrUsageRows.length, 3);
feature.toggleOdcrUsageLowUsage();
assert.deepEqual(ids(), ["group-above", "group-exact"]);
feature.setOdcrUsageView("reservation");
assert.deepEqual(ids(), ["above", "exact", "unknown"]);
console.log(JSON.stringify({checked: true}));
""", scripts=[
            "js/shared/http.js", "js/shared/tables.js", "js/shared/business-context.js",
            "js/features/odcr-usage-model.js", "js/features/odcr-usage.js",
        ])
        self.assertTrue(result["checked"])

    def test_odcr_pricing_filter_keeps_table_children_chart_and_csv_consistent(self):
        result = self.run_model_scenario("""
const assert = require("node:assert/strict");
const feature = testOdcrUsageFeature();
feature.scheduleOdcrUsageChartRender = () => {};
feature.zoneDisplayMode = "logical";
feature.globalScopeRequest = () => ({});
feature.notify = (message) => { throw new Error(message); };
const dates = Array.from({length: 30}, (_, i) => `2026-11-${String(i + 1).padStart(2, "0")}`);
const series = (value) => [null, ...Array(29).fill(value)];
const group = {id: "g", name: "Group", subscriptionId: "s", resourceGroup: "rg", location: "eastus"};
const metadata = {usage: {
  dates, coverageStart: dates[1], isAvailable: true,
  pricingModelBreakdown: {isAvailable: true, values: ["OnDemand", "SavingsPlan"]},
}};
const makeRow = (id, onDemand, savingsPlan, deleted = false) => ({
  id, name: id, capacityReservationGroupId: "g", resourceExists: !deleted, reservedQuantity: deleted ? null : 4,
  unusedHours: series(onDemand + savingsPlan), unusedCost: series(onDemand * 2 + savingsPlan * 3),
  pricingModelUsage: {
    OnDemand: {unusedHours: series(onDemand), unusedCost: series(onDemand * 2)},
    SavingsPlan: {unusedHours: series(savingsPlan), unusedCost: series(savingsPlan * 3)},
  },
});
const source = [makeRow("a", 2, 8), makeRow("b", 1, 4, true)];
const before = JSON.stringify(source);
let calls = 0;
global.fetch = async () => {
  calls++;
  return {ok: true, json: async () => ({
    capacityReservationGroups: [group], capacityReservations: source, metadata,
  })};
};
let exported;
global.downloadCsv = (name, columns, rows) => {
  exported = rows.map(row => Object.fromEntries(columns.map(([key, get]) => [key, get(row)])));
};
(async () => {
  await feature.loadOdcrUsage();
  assert.equal(feature.odcrUsageLoaded, true, "The default All-model load must not throw");
  assert.equal(feature.filteredOdcrUsageRows[0].lastDayUnusedHours, 10);
  const filter = feature.odcrUsageFilters.find(item => item.key === "pricingModel");
  filter.selected = ["OnDemand"];
  feature.onOdcrUsageFilterChange();
  assert.equal(feature.filteredOdcrUsageRows[0].lastDayUnusedHours, 2);
  assert.equal(feature.filteredOdcrUsageRows[0].last7DaysUnusedHours, 14);
  assert.equal(feature.filteredOdcrUsageRows[0].lastDayUnusedCost, 4);
  assert.equal(feature.filteredOdcrUsageRows[0].last30DaysUnusedHours, null);
  assert.equal(feature.odcrUsageSummary(), "30-day unused: —");
  feature.setOdcrUsageView("group");
  assert.deepEqual(filter.selected, ["OnDemand"]);
  const parent = feature.filteredOdcrUsageRows[0];
  assert.equal(parent.lastDayUnusedHours, 3, "Group usage includes historical children");
  assert.equal(parent.reservationCount, 1);
  assert.equal(parent.totalReservedQuantity, 4, "Billing filters do not change inventory capacity");
  const children = feature.odcrUsageGroupChildren(group);
  assert.equal(children.reduce((sum, row) => sum + row.lastDayUnusedHours, 0), 3);
  const chart = buildOdcrUsageChartData(
    feature.filteredOdcrUsageRows, dates, "hours", "pricingModel", feature.odcrUsageSelectedPricingModels()
  );
  assert.deepEqual(chart.map(item => item.name), ["OnDemand"]);
  assert.equal(chart[0].values.at(-1), parent.lastDayUnusedHours);
  feature.exportOdcrUsageCsv();
  assert.equal(exported[0]["Last day unused hours"], 3);
  assert.equal(exported[0]["Last day unused cost"], 6);
  feature.setOdcrUsageMetric("cost");
  assert.equal(feature.filteredOdcrUsageRows[0].lastDayUnusedCost, 6);
  feature._odcrUsageChartGroups = chart;
  feature.setOdcrUsageChartGroupBy("pricingModel");
  feature.applyOdcrUsageChartGroupFilter("OnDemand");
  assert.deepEqual(filter.selected, ["OnDemand"]);
  feature.setOdcrUsageView("reservation");
  assert.deepEqual(filter.selected, ["OnDemand"]);
  await feature.loadOdcrUsage();
  assert.deepEqual(filter.selected, ["OnDemand"], "Refresh preserves a still-available selection");
  assert.equal(feature.filteredOdcrUsageRows[0].lastDayUnusedHours, 2);
  feature.resetLocalOdcrUsageFilters();
  assert.equal(feature.filteredOdcrUsageRows[0].lastDayUnusedHours, 10);
  feature.odcrUsageMetadata.usage.pricingModelBreakdown.isAvailable = false;
  feature.odcrUsageChartGroupBy = "capacityReservationGroup";
  feature.setOdcrUsageChartGroupBy("pricingModel");
  assert.equal(feature.odcrUsageChartGroupBy, "capacityReservationGroup");
  assert.equal(JSON.stringify(source), before, "Filtering must not overwrite source usage");
  console.log(JSON.stringify({checked: true, requests: calls}));
})();
""", scripts=[
            "js/shared/http.js",
            "js/shared/tables.js",
            "js/shared/business-context.js",
            "js/features/odcr-usage-model.js",
            "js/features/odcr-usage.js",
        ])
        self.assertTrue(result["checked"])
        self.assertEqual(2, result["requests"])

    def test_odcr_pricing_selection_preserves_unknown_models_and_zero_cost_usage(self):
        result = self.run_model_scenario("""
const assert = require("node:assert/strict");
const rows = [{
  unusedHours: [null, 7], unusedCost: [null, 3],
  pricingModelUsage: {
    SavingsPlan: {unusedHours: [null, 5], unusedCost: [null, 0]},
    Unknown: {unusedHours: [null, 2], unusedCost: [null, 3]},
  },
}];
const selected = selectOdcrUsagePricingModels(rows, ["SavingsPlan"]);
assert.deepEqual(selected[0].unusedHours, [null, 5]);
assert.deepEqual(selected[0].unusedCost, [null, 0]);
assert.equal(selected[0].lastDayUnusedHours, 5);
assert.equal(selected[0].lastDayUnusedCost, 0);
assert.equal(selected[0].last7DaysUnusedHours, null);
const noMatch = selectOdcrUsagePricingModels(rows, ["OnDemand"]);
assert.deepEqual(noMatch[0].unusedHours, [null, 0]);
assert.deepEqual(noMatch[0].unusedCost, [null, 0]);
const all = selectOdcrUsagePricingModels(rows, ["SavingsPlan", "Unknown"]);
assert.deepEqual(all[0].unusedHours, rows[0].unusedHours);
assert.deepEqual(all[0].unusedCost, rows[0].unusedCost);
assert.equal(buildOdcrUsageChartData(all, ["a", "b"], "hours", "pricingModel").length, 2);
console.log(JSON.stringify({checked: true}));
""", scripts=["js/features/odcr-usage-model.js"])
        self.assertTrue(result["checked"])

    def test_odcr_chart_group_by_pricing_model_uses_model_usage_arrays(self):
        result = self.run_model_scenario("""
const rows = [
  {
    pricingModelUsage: {
      OnDemand: { unusedHours: [1, 2], unusedCost: [3, 4] },
      SavingsPlan: { unusedHours: [5, 6], unusedCost: [7, 8] },
    },
  },
  {
    pricingModelUsage: {
      OnDemand: { unusedHours: [0.5, 1], unusedCost: [1, 1.5] },
    },
  },
];
const grouped = buildOdcrUsageChartData(rows, ["2026-01-01", "2026-01-02"], "hours", "pricingModel", ["OnDemand", "SavingsPlan"]);
console.log(JSON.stringify(grouped));
""", scripts=[
            "js/features/odcr-usage-model.js",
        ])

        by_name = {group["name"]: group for group in result}
        self.assertEqual([1.5, 3], by_name["OnDemand"]["values"])
        self.assertEqual([5, 6], by_name["SavingsPlan"]["values"])

    def test_deployment_labels_follow_zone_display_mode(self):
        result = self.run_model_scenario("""
const feature = testVmCoverageFeature();
const zonal = { logicalZones: ["1"], physicalZones: ["3"] };
const unresolved = { logicalZones: ["2"], physicalZones: null };
const regional = { logicalZones: [], physicalZones: [] };
const multi = { logicalZones: ["3", "1", "2"], physicalZones: ["2", "3", "1"] };
const numbered = { logicalZones: ["10", "2", "1"], physicalZones: ["2", "10", "1"] };
const rows = [zonal, unresolved, regional, multi, numbered];
const before = JSON.stringify(rows);
const logical = rows.map((row) => ({
  filter: feature.deploymentFilterValue(row),
  display: feature.deploymentDisplay(row),
}));
feature.zoneDisplayMode = "physical";
const physical = rows.map((row) => ({
  filter: feature.deploymentFilterValue(row),
  display: feature.deploymentDisplay(row),
}));
console.log(JSON.stringify({ logical, physical, unchanged: JSON.stringify(rows) === before }));
""", scripts=[
            "js/shared/resources.js",
            "js/shared/http.js",
            "js/features/vm-coverage.js",
        ])

        self.assertEqual(
            [
                {"filter": "Zone 1", "display": "Log Zone 1"},
                {"filter": "Zone 2", "display": "Log Zone 2"},
                {"filter": "Regional", "display": "Regional"},
                {"filter": "Zone 1, Zone 2, Zone 3", "display": "Log Zone 1, 2, 3"},
                {"filter": "Zone 1, Zone 2, Zone 10", "display": "Log Zone 1, 2, 10"},
            ],
            result["logical"],
        )
        self.assertEqual(
            [
                {"filter": "Zone 3", "display": "Phy Zone 3"},
                {"filter": "Unresolved", "display": "Unresolved"},
                {"filter": "Regional", "display": "Regional"},
                {"filter": "Zone 1, Zone 2, Zone 3", "display": "Phy Zone 1, 2, 3"},
                {"filter": "Zone 1, Zone 2, Zone 10", "display": "Phy Zone 1, 2, 10"},
            ],
            result["physical"],
        )
        self.assertTrue(result["unchanged"])

    def test_report_pagination_clamps_pages_and_slices_rows(self):
        result = self.run_model_scenario("""
const coverage = testVmCoverageFeature();
coverage.filteredVms = Array.from({ length: 45 }, (_, index) => ({ id: index + 1 }));
coverage.vmPageCount = 3;
coverage.copyMenu = {trigger:{}};
coverage.setVmPage(9);
const vmState = {
  page: coverage.vmPage,
  ids: coverage.paginatedVms.map((row) => row.id),
  start: coverage.vmPageStart(),
  end: coverage.vmPageEnd(),
};

const usage = testOdcrUsageFeature();
usage.filteredOdcrUsageRows = Array.from({ length: 45 }, (_, index) => ({ id: index + 1 }));
usage.odcrUsagePageCount = 3;
usage.copyMenu = {trigger:{}};
usage.setOdcrUsagePage(2);
const odcr = {
  page: usage.odcrUsagePage,
  ids: usage.paginatedOdcrUsageRows.map((row) => row.id),
  start: usage.odcrUsagePageStart(),
  end: usage.odcrUsagePageEnd(),
};
const allocation = testAllocationEventsFeature();
allocation.copyMenu = {trigger:{}};
allocation.updateAllocationVmPage();
console.log(JSON.stringify({ vm: vmState, odcr,
  menusClosed: [coverage, usage, allocation].every(feature => feature.copyMenu === null),
}));
""", scripts=[
            "js/shared/http.js",
      "js/shared/tables.js",
            "js/features/vm-coverage.js",
            "js/features/odcr-usage.js",
            "js/features/allocation-events.js",
        ])

        self.assertEqual(3, result["vm"]["page"])
        self.assertEqual([41, 42, 43, 44, 45], result["vm"]["ids"])
        self.assertEqual(41, result["vm"]["start"])
        self.assertEqual(45, result["vm"]["end"])
        self.assertEqual(2, result["odcr"]["page"])
        self.assertEqual(list(range(21, 41)), result["odcr"]["ids"])
        self.assertEqual(21, result["odcr"]["start"])
        self.assertEqual(40, result["odcr"]["end"])
        self.assertTrue(result["menusClosed"])

    def test_table_filter_and_search_helpers_share_common_semantics(self):
        result = self.run_model_scenario("""
const rows = [
  { id: 1, location: "westus", name: "Alpha" },
  { id: 2, location: "northeurope", name: "Bravo" },
  { id: 3, location: "westus", name: null },
];
const filters = [{
  key: "location",
  options: [{ value: "westus" }, { value: "northeurope" }],
  selected: ["westus"],
}];
const filtered = filterTableRows(rows, filters, (row, filter) =>
  filter.selected.includes(row[filter.key])
);
const searched = searchTableRows(filtered, "ALP", (row) => [row.name, row.location]);
console.log(JSON.stringify({
  filtered: filtered.map((row) => row.id),
  searched: searched.map((row) => row.id),
  emptyQuerySameReference: searchTableRows(rows, "  ", (row) => [row.name]) === rows,
}));
""", scripts=["js/shared/tables.js"])

        self.assertEqual([1, 3], result["filtered"])
        self.assertEqual([1], result["searched"])
        self.assertTrue(result["emptyQuerySameReference"])

    def test_csv_serialization_quotes_values_and_preserves_rows(self):
        result = self.run_model_scenario("""
const csv = serializeCsv([
  ["Name", (row) => row.name],
  ["Note", (row) => row.note],
  ["Empty", (row) => row.empty],
], [
  { name: "Alpha, Inc.", note: 'A "quoted" value', empty: null },
  { name: "Line break", note: "first\\nsecond", empty: undefined },
]);
console.log(JSON.stringify({ csv }));
""", scripts=["js/shared/csv.js"])

        self.assertEqual(
            '"Name","Note","Empty"\r\n'
            '"Alpha, Inc.","A ""quoted"" value",""\r\n'
            '"Line break","first\nsecond",""',
            result["csv"],
        )

    def test_request_json_normalizes_json_and_text_errors(self):
        result = self.run_model_scenario("""
const responses = [
  new Response(JSON.stringify({ message: "Scope unavailable" }), {
    status: 409,
    headers: { "Content-Type": "application/json" },
  }),
  new Response("Gateway unavailable", { status: 503 }),
  new Response(JSON.stringify({ value: [1, 2] }), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  }),
];
global.fetch = async () => responses.shift();
(async () => {
  const errors = [];
  for (let index = 0; index < 2; index += 1) {
    try { await requestJson("/api/test"); } catch (error) { errors.push(error.message); }
  }
  const data = await requestJson("/api/test");
  console.log(JSON.stringify({ errors, data }));
})();
""", scripts=["js/shared/http.js"])

        self.assertEqual(
            ["Scope unavailable (HTTP 409)", "Gateway unavailable (HTTP 503)"],
            result["errors"],
        )
        self.assertEqual({"value": [1, 2]}, result["data"])

    def test_latest_request_aborts_previous_and_tracks_current(self):
        result = self.run_model_scenario("""
const requests = createLatestRequest();
const first = requests.begin();
const second = requests.begin();
const beforeFinish = {
  firstAborted: first.signal.aborted,
  secondAborted: second.signal.aborted,
  firstCurrent: requests.isCurrent(first.id),
  secondCurrent: requests.isCurrent(second.id),
};
requests.finish(first.id);
const third = requests.begin();
console.log(JSON.stringify({
  beforeFinish,
  secondAbortedAfterThird: second.signal.aborted,
  thirdCurrent: requests.isCurrent(third.id),
}));
""", scripts=["js/shared/http.js"])

        self.assertEqual(
            {
                "firstAborted": True,
                "secondAborted": False,
                "firstCurrent": False,
                "secondCurrent": True,
            },
            result["beforeFinish"],
        )
        self.assertTrue(result["secondAbortedAfterThird"])
        self.assertTrue(result["thirdCurrent"])

    def test_business_context_filter_keeps_identity_when_options_are_reseeded(self):
        result = self.run_model_scenario("""
const existing = {
  key: "businessContext:itOrganization",
  businessContextKey: "itOrganization",
  label: "IT Organization",
  clientOnly: true,
  searchable: true,
  showSelectAll: true,
  options: [
    { value: "IT INFRASTRUCTURE", label: "IT INFRASTRUCTURE" },
    { value: "IT OPERATIONS & FINANCE", label: "IT OPERATIONS & FINANCE" },
  ],
  selected: ["IT INFRASTRUCTURE", "IT OPERATIONS & FINANCE"],
};
const filters = syncBusinessContextFilters(
  [{ key: "subscriptionId", options: [], selected: [] }, existing],
  { businessContext: { fields: { itOrganization: "IT Organization" } } },
);
seedBusinessContextFilterOptions(filters, { businessContext: {
  fields: { itOrganization: "IT Organization" },
}}, [{ businessContext: { itOrganization: "IT INFRASTRUCTURE" } }]);
const current = filters.find((filter) => filter.businessContextKey === "itOrganization");
console.log(JSON.stringify({
  sameObject: current === existing,
  options: current.options.map((option) => option.value),
  selected: current.selected,
}));
""", scripts=["js/shared/tables.js", "js/shared/business-context.js"])

        self.assertEqual(
            {
                "sameObject": True,
                "options": ["IT INFRASTRUCTURE"],
                "selected": ["IT INFRASTRUCTURE"],
            },
            result,
        )

    def test_global_scope_marks_only_corresponding_local_filters(self):
        result = self.run_model_scenario("""
const feature = createScopeFeature();
feature.globalScope = {
  subscriptionIds: null,
  locations: ["westeurope"],
  contextFilters: [{ fieldKey: "itOrganization", values: ["Operations"] }],
};
console.log(JSON.stringify({
  subscription: feature.globalScopeAppliesToFilter({ key: "subscriptionId" }),
  location: feature.globalScopeAppliesToFilter({ key: "location" }),
  itOrganization: feature.globalScopeAppliesToFilter({
    key: "businessContext:itOrganization",
    businessContextKey: "itOrganization",
  }),
  environment: feature.globalScopeAppliesToFilter({
    key: "businessContext:environment",
    businessContextKey: "environment",
  }),
}));
""", scripts=[
      "js/shared/http.js",
      "js/features/scope.js",
    ])

        self.assertEqual(
            {
                "subscription": False,
                "location": True,
                "itOrganization": True,
                "environment": False,
            },
            result,
        )

    def test_frontend_preferences_validate_partition_and_round_trip(self):
        result = self.run_model_scenario("""
const values = new Map();
global.window = { localStorage: {
  getItem: (key) => values.has(key) ? values.get(key) : null,
  setItem: (key, value) => values.set(key, value),
  removeItem: (key) => values.delete(key),
}};

const feature = createPreferenceStoreFeature();
feature.initializePreferences({ local: true });
feature.persistGlobalScope({
  subscriptionIds: ["sub-1"],
  locations: ["westeurope"],
  contextFilters: [{ fieldKey: "environment", values: ["Production", null] }],
});
feature.persistCoverageUnmarkedOwner("not_required");

const restored = createPreferenceStoreFeature();
restored.initializePreferences({ local: true });
const partiallyInvalid = validateFrontendPreferenceRecord({
  schemaVersion: 1,
  globalScope: { subscriptionIds: [], locations: null, contextFilters: [] },
  coverageUnmarkedOwner: "not_required",
});

console.log(JSON.stringify({
  localKey: frontendPreferenceStorageKey({ local: true }),
  productionKey: frontendPreferenceStorageKey({
    local: false, tenantId: "tenant-1", objectId: "object-1",
  }),
  missingIdentityKey: frontendPreferenceStorageKey({ local: false, tenantId: "tenant-1" }),
  restoredScope: restored.globalScope,
  restoredOwner: restored.coverageUnmarkedOwner,
  partiallyInvalid,
  unknownVersion: validateFrontendPreferenceRecord({ schemaVersion: 2 }),
}));
""", scripts=["js/shared/preference-store.js"])

        self.assertEqual("az-capacity.frontend-preferences.v1.local", result["localKey"])
        self.assertEqual(
            "az-capacity.frontend-preferences.v1.tenant-1.object-1",
            result["productionKey"],
        )
        self.assertIsNone(result["missingIdentityKey"])
        self.assertEqual(
            {
                "subscriptionIds": ["sub-1"],
                "locations": ["westeurope"],
                "contextFilters": [
                    {"fieldKey": "environment", "values": ["Production", None]},
                ],
            },
            result["restoredScope"],
        )
        self.assertEqual("not_required", result["restoredOwner"])
        self.assertEqual(
            {"subscriptionIds": None, "locations": None, "contextFilters": []},
            result["partiallyInvalid"]["globalScope"],
        )
        self.assertEqual("not_required", result["partiallyInvalid"]["coverageUnmarkedOwner"])
        self.assertIsNone(result["unknownVersion"])

    def test_odcr_preferences_restore_validate_and_preserve_existing_preferences(self):
        result = self.run_model_scenario("""
const assert = require("node:assert/strict");
const entries = new Map();
global.window = {localStorage: {
  getItem: key => entries.get(key) ?? null,
  setItem: (key, value) => entries.set(key, value),
  removeItem: key => entries.delete(key),
}};
const user = {tenantId: "tenant", objectId: "user"};
const key = frontendPreferenceStorageKey(user);
entries.set(key, JSON.stringify({
  schemaVersion: 1,
  globalScope: {subscriptionIds: ["sub"], locations: null, contextFilters: []},
  coverageUnmarkedOwner: "not_required",
}));
const feature = testOdcrUsageFeature();
feature.scheduleOdcrUsageChartRender = () => {};
feature.initializePreferences(user);
assert.equal(feature.odcrUsageMetric, "cost", "Old preference records acquire the new defaults");
assert.equal(feature.odcrUsageIncludeDeleted, false);
feature.setOdcrUsageMetric("hours");
feature.toggleOdcrUsageDeleted();
feature.persistGlobalScope({subscriptionIds: ["new-sub"], locations: null, contextFilters: []});
feature.persistCoverageUnmarkedOwner("required");
const restored = testOdcrUsageFeature();
restored.initializePreferences(user);
assert.equal(restored.odcrUsageMetric, "hours");
assert.equal(restored.odcrUsageIncludeDeleted, true);
assert.deepEqual(restored.globalScope.subscriptionIds, ["new-sub"]);
assert.equal(restored.coverageUnmarkedOwner, "required");
const differentUser = createPreferenceStoreFeature();
differentUser.initializePreferences({...user, objectId: "other"});
assert.equal(differentUser.odcrUsageMetric, "cost");
assert.equal(differentUser.odcrUsageIncludeDeleted, false);
const invalid = validateFrontendPreferenceRecord({
  schemaVersion: 1, odcrUsageMetric: "money", odcrUsageIncludeDeleted: "true",
});
assert.equal(invalid.odcrUsageMetric, "cost");
assert.equal(invalid.odcrUsageIncludeDeleted, false);
restored.setOdcrUsageMetric("cost");
restored.toggleOdcrUsageDeleted();
const saved = JSON.parse(entries.get(key));
assert.equal(saved.odcrUsageMetric, "cost");
assert.equal(saved.odcrUsageIncludeDeleted, false);
assert.deepEqual(saved.globalScope.subscriptionIds, ["new-sub"]);
global.window.localStorage.getItem = () => { throw new Error("blocked"); };
global.window.localStorage.setItem = () => { throw new Error("blocked"); };
console.warn = () => {};
restored.setOdcrUsageMetric("hours");
restored.toggleOdcrUsageDeleted();
assert.equal(restored.odcrUsageMetric, "hours");
assert.equal(restored.odcrUsageIncludeDeleted, true);
console.log(JSON.stringify({checked: true}));
""", scripts=["js/shared/http.js", "js/shared/tables.js", "js/features/odcr-usage.js"])
        self.assertTrue(result["checked"])

    def test_frontend_preferences_fail_open_when_storage_throws(self):
        result = self.run_model_scenario("""
global.window = { localStorage: {
  getItem: () => { throw new Error("blocked"); },
  setItem: () => { throw new Error("blocked"); },
  removeItem: () => { throw new Error("blocked"); },
}};
console.warn = () => {};
const feature = createPreferenceStoreFeature();
feature.initializePreferences({ local: true });
feature.persistGlobalScope({ subscriptionIds: ["sub-1"], locations: null, contextFilters: [] });
feature.persistCoverageUnmarkedOwner("not_required");
console.log(JSON.stringify({
  initialized: feature.preferenceStoreInitialized,
  scope: feature.globalScope,
  owner: feature.coverageUnmarkedOwner,
}));
""", scripts=["js/shared/preference-store.js"])

        self.assertEqual(
            {
                "initialized": True,
                "scope": {"subscriptionIds": None, "locations": None, "contextFilters": []},
                "owner": "required",
            },
            result,
        )

    def test_initial_report_waits_for_restored_preferences(self):
        result = self.run_model_scenario("""
const stored = JSON.stringify({
  schemaVersion: 1,
  globalScope: { subscriptionIds: ["sub-1"], locations: null, contextFilters: [] },
  coverageUnmarkedOwner: "not_required",
});
global.window = {
  location: { hash: "#/odcr/usage" },
  addEventListener: () => {},
  localStorage: {
    getItem: (key) => key === "az-capacity.frontend-preferences.v1.local" ? stored : null,
    setItem: () => {},
    removeItem: () => {},
  },
};
global.fetch = async (url) => {
  if (url === "/api/me") return {
    ok: true,
    json: async () => ({
      local: true,
      capabilities: { useOdcr: true, administer: false },
    }),
  };
  if (url === "/api/features") return {
    ok: true,
    json: async () => ({ features: [{ id: "odcr", enabled: true }] }),
  };
  throw new Error(`Unexpected fetch: ${url}`);
};
global.setInterval = () => 0;
global.resourceTypeIcon = () => "";
global.useGenericResourceIcon = () => {};
global.createNotificationsFeature = () => ({
  notificationDrawerOpen: false,
  loadNotifications() {},
});
global.createAdministrationFeature = () => ({
  loadSettings() {},
  loadBusinessContextFields() {},
});
global.createBillingSourcesFeature = () => ({});
global.createDataCollectionFeature = () => ({
  statuses: {},
  loadPipelines() {},
});
global.createAllocationEventsFeature = () => ({
  allocationVmsLoaded: false,
  loadAllocationEventVms() {},
});
global.createVmCoverageFeature = () => ({
  vmsLoaded: false,
  coverageUnmarkedOwner: "required",
  loadVms() { this.reportCalls.push({ kind: "coverage", scope: this.globalScopeRequest() }); },
});
global.createVmCoverageChartsFeature = () => ({ resizeCoverageReportCharts() {} });
global.createCoverageEditorFeature = () => ({});
global.createOdcrUsageFeature = () => ({
  odcrUsageLoaded: false,
  loadOdcrUsage() { this.reportCalls.push({ kind: "usage", scope: this.globalScopeRequest() }); },
  scheduleOdcrUsageChartRender() {},
});

const root = app();
root.reportCalls = [];
root.init();
const callsBeforeInitialization = root.reportCalls.length;
root._preferenceInitialization.then(() => {
  console.log(JSON.stringify({
    callsBeforeInitialization,
    calls: root.reportCalls,
    owner: root.coverageUnmarkedOwner,
  }));
});
""", scripts=[
            "js/shared/preference-store.js",
            "js/shared/http.js",
            "js/features/scope.js",
            "js/features/feature-activation.js",
            "app.js",
        ])

        self.assertEqual(0, result["callsBeforeInitialization"])
        self.assertEqual(
            [{"kind": "usage", "scope": {"subscriptionIds": ["sub-1"]}}],
            result["calls"],
        )
        self.assertEqual("not_required", result["owner"])

    def test_initial_report_reconciles_unavailable_context_fields(self):
        result = self.run_model_scenario("""
const writes = [];
const stored = JSON.stringify({
  schemaVersion: 1,
  globalScope: {
    subscriptionIds: ["sub-1"],
    locations: null,
    contextFilters: [
      { fieldKey: "deleted_field", values: ["Old"] },
      { fieldKey: "environment", values: ["Removed value"] },
    ],
  },
  coverageUnmarkedOwner: "required",
});
global.window = {
  location: { hash: "#/odcr/coverage" },
  addEventListener: () => {},
  localStorage: {
    getItem: (key) => key === "az-capacity.frontend-preferences.v1.local" ? stored : null,
    setItem: (key, value) => writes.push(JSON.parse(value)),
    removeItem: () => {},
  },
};
global.fetch = async (url) => {
  if (url === "/api/me") return {
    ok: true,
    json: async () => ({ local: true, capabilities: { useOdcr: true, administer: false } }),
  };
  if (url === "/api/features") return {
    ok: true,
    json: async () => ({ features: [{ id: "odcr", enabled: true }] }),
  };
  if (url === "/api/global-filters/catalogue") return {
    ok: true,
    json: async () => ({
      subscriptions: [], locations: [],
      contextFields: [{ fieldKey: "environment", name: "Environment", values: [] }],
    }),
  };
  throw new Error(`Unexpected fetch: ${url}`);
};
global.setInterval = () => 0;
global.resourceTypeIcon = () => "";
global.useGenericResourceIcon = () => {};
global.createNotificationsFeature = () => ({ notificationDrawerOpen: false, loadNotifications() {} });
global.createAdministrationFeature = () => ({
  loadSettings() {}, loadBusinessContextFields() {},
});
global.createBillingSourcesFeature = () => ({});
global.createDataCollectionFeature = () => ({ statuses: {}, loadPipelines() {} });
global.createAllocationEventsFeature = () => ({
  allocationVmsLoaded: false, loadAllocationEventVms() {},
});
global.createVmCoverageFeature = () => ({
  vmsLoaded: false,
  coverageUnmarkedOwner: "required",
  loadVms() { this.reportCalls.push(this.globalScopeRequest()); },
});
global.createVmCoverageChartsFeature = () => ({ resizeCoverageReportCharts() {} });
global.createCoverageEditorFeature = () => ({});
global.createOdcrUsageFeature = () => ({
  odcrUsageLoaded: false, loadOdcrUsage() {}, scheduleOdcrUsageChartRender() {},
});

const root = app();
root.reportCalls = [];
root.init();
root._preferenceInitialization.then(() => {
  console.log(JSON.stringify({
    reportCalls: root.reportCalls,
    persistedScope: writes[0].globalScope,
    notifications: root.toasts.map((toast) => toast.message),
  }));
});
""", scripts=[
            "js/shared/preference-store.js",
            "js/shared/http.js",
            "js/features/scope.js",
            "js/features/feature-activation.js",
            "app.js",
        ])

        expected_scope = {
            "subscriptionIds": ["sub-1"],
            "locations": None,
            "contextFilters": [
                {"fieldKey": "environment", "values": ["Removed value"]},
            ],
        }
        self.assertEqual([{"subscriptionIds": ["sub-1"], "contextFilters": expected_scope["contextFilters"]}], result["reportCalls"])
        self.assertEqual(expected_scope, result["persistedScope"])
        self.assertEqual(
            ["Removed unavailable global Context filter: deleted_field."],
            result["notifications"],
        )

    def test_catalogue_failure_preserves_restored_context_filters(self):
        result = self.run_model_scenario("""
const stored = JSON.stringify({
  schemaVersion: 1,
  globalScope: {
    subscriptionIds: null, locations: null,
    contextFilters: [{ fieldKey: "deleted_field", values: ["Old"] }],
  },
  coverageUnmarkedOwner: "required",
});
global.window = {
  location: { hash: "#/odcr/coverage" },
  addEventListener: () => {},
  localStorage: {
    getItem: (key) => key === "az-capacity.frontend-preferences.v1.local" ? stored : null,
    setItem: () => { throw new Error("Preference must not be rewritten"); },
    removeItem: () => {},
  },
};
global.fetch = async (url) => {
  if (url === "/api/me") return {
    ok: true,
    json: async () => ({ local: true, capabilities: { useOdcr: true, administer: false } }),
  };
  if (url === "/api/features") return {
    ok: true,
    json: async () => ({ features: [{ id: "odcr", enabled: true }] }),
  };
  if (url === "/api/global-filters/catalogue") throw new Error("Catalogue unavailable");
  throw new Error(`Unexpected fetch: ${url}`);
};
global.setInterval = () => 0;
global.resourceTypeIcon = () => "";
global.useGenericResourceIcon = () => {};
global.createNotificationsFeature = () => ({ notificationDrawerOpen: false, loadNotifications() {} });
global.createAdministrationFeature = () => ({
  loadSettings() {}, loadBusinessContextFields() {},
});
global.createBillingSourcesFeature = () => ({});
global.createDataCollectionFeature = () => ({ statuses: {}, loadPipelines() {} });
global.createAllocationEventsFeature = () => ({
  allocationVmsLoaded: false, loadAllocationEventVms() {},
});
global.createVmCoverageFeature = () => ({
  vmsLoaded: false,
  coverageUnmarkedOwner: "required",
  loadVms() { this.reportCalls.push(this.globalScopeRequest()); },
});
global.createVmCoverageChartsFeature = () => ({ resizeCoverageReportCharts() {} });
global.createCoverageEditorFeature = () => ({});
global.createOdcrUsageFeature = () => ({
  odcrUsageLoaded: false, loadOdcrUsage() {}, scheduleOdcrUsageChartRender() {},
});

const root = app();
root.reportCalls = [];
root.init();
root._preferenceInitialization.then(() => console.log(JSON.stringify({
  reportCalls: root.reportCalls,
  scopeInventoryError: root.scopeInventoryError,
})));
""", scripts=[
            "js/shared/preference-store.js",
            "js/shared/http.js",
            "js/features/scope.js",
            "js/features/feature-activation.js",
            "app.js",
        ])

        self.assertEqual(
            [{"contextFilters": [{"fieldKey": "deleted_field", "values": ["Old"]}]}],
            result["reportCalls"],
        )
        self.assertEqual("Catalogue unavailable", result["scopeInventoryError"])

    def test_remove_all_global_filters_persists_and_reloads_active_report(self):
        result = self.run_model_scenario("""
const feature = createScopeFeature();
feature.globalScope = {
  subscriptionIds: ["sub-1"], locations: ["westeurope"],
  contextFilters: [{ fieldKey: "environment", values: ["Production"] }],
};
feature.globalScopeDraft = JSON.parse(JSON.stringify(feature.globalScope));
feature.scopeMenuOpen = true;
feature.odcrTab = "usage";
feature.vmsLoaded = true;
feature.persisted = [];
feature.persistGlobalScope = (scope) => feature.persisted.push(JSON.parse(JSON.stringify(scope)));
feature.loadOdcrUsage = async (force) => { feature.reloadForce = force; };
feature.removeAllGlobalScope().then(() => console.log(JSON.stringify({
  scope: feature.globalScope,
  draft: feature.globalScopeDraft,
  persisted: feature.persisted,
  scopeMenuOpen: feature.scopeMenuOpen,
  vmsLoaded: feature.vmsLoaded,
  reloadForce: feature.reloadForce,
})));
""", scripts=["js/shared/http.js", "js/features/scope.js"])

        unrestricted = {"subscriptionIds": None, "locations": None, "contextFilters": []}
        self.assertEqual(unrestricted, result["scope"])
        self.assertEqual(unrestricted, result["draft"])
        self.assertEqual([unrestricted], result["persisted"])
        self.assertFalse(result["scopeMenuOpen"])
        self.assertFalse(result["vmsLoaded"])
        self.assertTrue(result["reloadForce"])

    def test_facets_or_within_and_across(self):
        result = self.run_model_scenario("""
const model = createReportModel({ facetMatchers: {
  subscription: (row, value) => row.subscription === value,
  status: (row, value) => row.status === value,
}});
model.setSourceRecords([
  { id: 1, subscription: "A", status: "Supported" },
  { id: 2, subscription: "B", status: "Supported" },
  { id: 3, subscription: "B", status: "Unknown" },
  { id: 4, subscription: "C", status: "Supported" },
]);
model.applySelection({ facet: "subscription", operation: "replace", values: ["A", "B"] });
const snapshot = model.applySelection({ facet: "status", operation: "replace", value: "Supported" });
console.log(JSON.stringify({
  reference: snapshot.referenceRecords.map((row) => row.id),
  focus: snapshot.focusRecords.map((row) => row.id),
  selections: snapshot.selections,
}));
""")

        self.assertEqual([1, 2, 3, 4], result["reference"])
        self.assertEqual([1, 2], result["focus"])
        self.assertEqual(
            {"subscription": ["A", "B"], "status": ["Supported"]},
            result["selections"],
        )

    def test_compound_selection_publishes_one_revision(self):
        result = self.run_model_scenario("""
const model = createReportModel({ facetMatchers: {
  dimension: (row, value) => row.dimension === value,
  category: (row, value) => row.category === value,
}});
model.setSourceRecords([
  { id: 1, dimension: "A", category: "High" },
  { id: 2, dimension: "A", category: "Low" },
  { id: 3, dimension: "B", category: "High" },
]);
const revisions = [];
model.subscribe((snapshot) => revisions.push(snapshot.revision));
const snapshot = model.applySelection([
  { facet: "dimension", operation: "replace", value: "A" },
  { facet: "category", operation: "replace", value: "High" },
]);
console.log(JSON.stringify({
  revisions,
  revision: snapshot.revision,
  focus: snapshot.focusRecords.map((row) => row.id),
}));
""")

        self.assertEqual([2], result["revisions"])
        self.assertEqual(2, result["revision"])
        self.assertEqual([1], result["focus"])

    def test_population_can_exclude_visual_owned_facets(self):
        result = self.run_model_scenario("""
const model = createReportModel({ facetMatchers: {
  subscription: (row, value) => row.subscription === value,
  status: (row, value) => row.status === value,
}});
model.setSourceRecords([
  { id: 1, subscription: "A", status: "Supported" },
  { id: 2, subscription: "A", status: "Unknown" },
  { id: 3, subscription: "B", status: "Supported" },
]);
model.applySelection([
  { facet: "subscription", operation: "replace", value: "A" },
  { facet: "status", operation: "replace", value: "Supported" },
]);
console.log(JSON.stringify({
  all: model.getSnapshot().focusRecords.map((row) => row.id),
  withoutStatus: model.getPopulationExcluding("status").map((row) => row.id),
  withoutSubscription: model.getPopulationExcluding(["subscription"]).map((row) => row.id),
}));
""")

        self.assertEqual([1], result["all"])
        self.assertEqual([1, 2], result["withoutStatus"])
        self.assertEqual([1, 3], result["withoutSubscription"])

    def test_reference_population_is_stable_across_selection_changes(self):
        result = self.run_model_scenario("""
const records = [
  { id: 1, inPageScope: true, status: "Supported" },
  { id: 2, inPageScope: true, status: "Unknown" },
  { id: 3, inPageScope: false, status: "Supported" },
];
const model = createReportModel({ facetMatchers: {
  status: (row, value) => row.status === value,
}});
model.setSourceRecords(records, (row) => row.inPageScope);
const selected = model.applySelection({ facet: "status", operation: "replace", value: "Supported" });
const cleared = model.clearSelections();
console.log(JSON.stringify({
  selectedReference: selected.referenceRecords.map((row) => row.id),
  selectedFocus: selected.focusRecords.map((row) => row.id),
  clearedReference: cleared.referenceRecords.map((row) => row.id),
  clearedFocus: cleared.focusRecords.map((row) => row.id),
  sourceUnchanged: records.map((row) => row.id),
}));
""")

        self.assertEqual([1, 2], result["selectedReference"])
        self.assertEqual([1], result["selectedFocus"])
        self.assertEqual([1, 2], result["clearedReference"])
        self.assertEqual([1, 2], result["clearedFocus"])
        self.assertEqual([1, 2, 3], result["sourceUnchanged"])

    def test_odcr_association_and_explicit_prerequisite_aggregation(self):
        result = self.run_model_scenario("""
const metadata = testMetadata;
const rows = [
  { id: 1, subscriptionId: "A", odcrCoverage: { decision: "required", priority: "high" },
    ...testBacking("protected", "configured"), ...testPrerequisites("Supported") },
  { id: 2, subscriptionId: "A", odcrCoverage: { decision: "not_required" },
    ...testBacking(), ...testPrerequisites("Unsupported", {
      vmSkuSupport: { status: "Failed" }, dedicatedHost: { status: "Unknown" },
    }) },
  { id: 3, subscriptionId: "B", odcrCoverage: null,
    ...testBacking(), ...testPrerequisites("Unknown", {
      vmSkuSupport: { status: "Unknown" },
    }) },
  { id: 4, subscriptionId: "B", odcrCoverage: { decision: "required", priority: "low" },
    ...testBacking("protected", "configured"), ...testPrerequisites("Unsupported", {
      vmSkuSupport: { status: "Failed" },
    }) },
];
const view = buildCoverageReportViewModel({
  referenceRows: rows,
  focusRows: [rows[1]],
  metadata,
  groupBy: "subscription",
  groupDescriptor: (row) => ({ key: row.subscriptionId, label: row.subscriptionId, missing: false }),
});
console.log(JSON.stringify({
  associationTotal: view.coverage.total,
  associationRows: view.coverage.rows,
  unassociationTotal: view.unassociation.total,
  prerequisiteTotal: view.prerequisites.total,
  prerequisiteRows: view.prerequisites.rows,
  issues: view.prerequisiteIssues.rows,
}));
""", scripts=["js/features/coverage-report-model.js"])

        self.assertEqual(4, result["associationTotal"]["referenceCount"])
        self.assertEqual(2, result["associationTotal"]["assignedReferenceCount"])
        self.assertEqual(50, result["associationTotal"]["assignedPercent"])
        self.assertEqual(2, result["unassociationTotal"]["unassociatedReferenceCount"])
        self.assertEqual(50, result["unassociationTotal"]["unassociatedPercent"])
        self.assertEqual(
          [("A", 1, 2), ("B", 1, 2)],
          sorted(
            (row["key"], row["assignedReferenceCount"], row["referenceCount"])
            for row in result["associationRows"]
          ),
        )
        self.assertEqual(2, result["prerequisiteTotal"]["statuses"]["Unsupported"]["referenceCount"])
        self.assertEqual(1, result["prerequisiteTotal"]["statuses"]["Unknown"]["referenceCount"])
        self.assertEqual(
            [1, 2],
            sorted(row["unsupportedOrUnknownCount"] for row in result["prerequisiteRows"]),
        )
        self.assertEqual(
          [("vmSkuSupport", 3), ("dedicatedHost", 1)],
            [
            (row["key"], row["referenceCount"])
                for row in result["issues"]
            ],
        )
        self.assertNotIn("hibernation", [row["key"] for row in result["issues"]])

    def test_association_denominators_include_unknown_and_preserve_empty(self):
        result = self.run_model_scenario("""
const assert = require("node:assert/strict");
const rows = ["configured", "not_configured", "unknown"].map((status) => ({
  configuredAssociation: { status },
}));
const groups = [
  { key: "mixed", rows },
  { key: "unknown", rows: rows.slice(2) },
  { key: "empty", rows: [] },
];
const association = buildCoverageAssociationRows(groups);
const unassociation = buildCoverageUnassociationRows(groups);
for (const [index, expected] of [100 / 3, 0, null].entries()) {
  assert.equal(association[index].assignedPercent, expected);
  assert.equal(unassociation[index].unassociatedPercent, expected);
}
assert.ok(Math.abs(association[0].assignedReferenceCount / association[0].referenceCount * 100
  - association[0].assignedPercent) < 1e-12);
assert.equal(association[0].notEvaluatedReferenceCount, 1);
console.log(JSON.stringify({ checked: true }));
""", scripts=["js/features/coverage-report-model.js"])
        self.assertTrue(result["checked"])

    def test_coverage_tiles_use_independent_cross_filtered_populations(self):
        result = self.run_model_scenario("""
const rows = [
  { id: 1, odcrCoverage: { decision: "required", priority: "high" },
    ...testBacking("protected", "configured"), ...testPrerequisites("Supported") },
  { id: 2, odcrCoverage: { decision: "required", priority: "medium" },
    ...testBacking(), ...testPrerequisites("Unsupported") },
  { id: 3, odcrCoverage: null,
    ...testBacking(), ...testPrerequisites("Unknown") },
];
const view = buildCoverageReportViewModel({
  referenceRows: rows,
  focusRows: [rows[0]],
  metadata: testMetadata,
  visualPopulations: {
    marking: rows.slice(0, 2),
    coverage: rows,
    coverageDetails: [rows[0]],
    prerequisites: rows.slice(0, 2),
    prerequisiteIssues: [rows[1]],
  },
  groupBy: "none",
});
console.log(JSON.stringify({
  focusCount: view.focusedCount,
  markingCount: view.marking.populationCount,
  coverageCount: view.coverage.populationCount,
  detailsCount: view.coverageDetails.populationCount,
  prerequisiteCount: view.prerequisites.populationCount,
  issueCount: view.prerequisiteIssues.populationCount,
  markingTotal: view.marking.total,
  associationTotal: view.coverage.total,
}));
""", scripts=["js/features/coverage-report-model.js"])

        self.assertEqual(1, result["focusCount"])
        self.assertEqual(2, result["markingCount"])
        self.assertEqual(3, result["coverageCount"])
        self.assertEqual(1, result["detailsCount"])
        self.assertEqual(2, result["prerequisiteCount"])
        self.assertEqual(1, result["issueCount"])
        self.assertEqual(2, result["markingTotal"]["markedReferenceCount"])
        self.assertEqual(2, result["markingTotal"]["referenceCount"])
        self.assertEqual(3, result["associationTotal"]["referenceCount"])
        self.assertEqual(1, result["associationTotal"]["assignedReferenceCount"])

    def test_odcr_association_rows_sort_by_percentage(self):
        result = self.run_model_scenario("""
const feature = testVmCoverageFeature();
feature.coverageReportView = { coverage: {
  rows: [
    { key: "a", label: "A", referenceCount: 10, assignedReferenceCount: 8, assignedPercent: 80 },
    { key: "b", label: "B", referenceCount: 5, assignedReferenceCount: 4, assignedPercent: 80 },
    { key: "c", label: "C", referenceCount: 8, assignedReferenceCount: 2, assignedPercent: 25 },
  ],
}, unassociation: {
  rows: [
    { key: "a", label: "A", referenceCount: 10, unassociatedReferenceCount: 2, unassociatedPercent: 20 },
    { key: "b", label: "B", referenceCount: 5, unassociatedReferenceCount: 1, unassociatedPercent: 20 },
    { key: "c", label: "C", referenceCount: 8, unassociatedReferenceCount: 6, unassociatedPercent: 75 },
  ],
} };
const rows = () => feature.coverageSortedRows("coverage").map((row) => row.label);
const percent = rows();
feature.cycleCoverageReportSort("coverage", "label");
const label = rows();
const unassociationPercent = feature.coverageSortedRows("unassociation").map((row) => row.label);
console.log(JSON.stringify({ percent, label, unassociationPercent }));
""", scripts=[
      "js/shared/http.js",
      "js/features/vm-coverage.js",
    ])

        self.assertEqual(["A", "B", "C"], result["percent"])
        self.assertEqual(["C", "B", "A"], result["label"])
        self.assertEqual(["C", "A", "B"], result["unassociationPercent"])

    def test_coverage_progressive_filtering_tracks_latest_visual_context(self):
        result = self.run_model_scenario("""
const feature = testVmCoverageFeature();
feature.coverageReportGroupBy = "location";
feature.vmMetadata = testMetadata;
feature.vmReportBaseRows = [
  { id: 1, location: "A", odcrCoverage: null, ...testBacking("protected", "configured"), ...testPrerequisites("Supported") },
  { id: 2, location: "A", odcrCoverage: null, ...testBacking(), ...testPrerequisites("Unsupported") },
  { id: 3, location: "B", odcrCoverage: null, ...testBacking(), ...testPrerequisites("Unsupported") },
];
feature.rebuildVmView = function() { this.syncCoverageReportModel(); };
feature.syncCoverageReportModel();
const labels = (rows) => rows.map((row) => row.label);

feature.setCoverageFacet("coverage", "dimension", "location:a");
const afterLocation = {
  coverage: labels(feature.coverageReportView.coverage.rows),
  marking: labels(feature.coverageReportView.marking.rows),
  prerequisites: labels(feature.coverageReportView.prerequisites.rows),
};

feature.setCoverageFacet("prerequisites", "prerequisiteStatus", "Unsupported");
const afterPrerequisite = {
  coverage: labels(feature.coverageReportView.coverage.rows),
  marking: labels(feature.coverageReportView.marking.rows),
  prerequisites: labels(feature.coverageReportView.prerequisites.rows),
};

feature.setCoverageFacet("coverage", "dimension", "location:a", { ctrlKey: true });
const afterControlRemove = {
  selections: feature.coverageFacetSelections,
  context: feature.coverageReportEditingContext,
};

feature.setCoverageFacet("coverage", "dimension", "location:b");
feature.setCoverageFacet("prerequisites", "prerequisiteStatus", "Unsupported");
feature.setCoverageFacet("coverage", "dimension", "location:b");
const afterRestart = {
  selections: feature.coverageFacetSelections,
  context: feature.coverageReportEditingContext,
};

console.log(JSON.stringify({ afterLocation, afterPrerequisite, afterControlRemove, afterRestart }));
""", scripts=[
            "js/shared/http.js",
            "js/shared/resources.js",
            "js/shared/report-model.js",
            "js/features/coverage-report-model.js",
            "js/features/vm-coverage.js",
        ])

        self.assertEqual(["A", "B"], result["afterLocation"]["coverage"])
        self.assertEqual(["A"], result["afterLocation"]["marking"])
        self.assertEqual(["A"], result["afterLocation"]["prerequisites"])
        self.assertEqual(["A"], result["afterPrerequisite"]["coverage"])
        self.assertEqual(["A"], result["afterPrerequisite"]["marking"])
        self.assertEqual(["A"], result["afterPrerequisite"]["prerequisites"])
        self.assertEqual([], result["afterControlRemove"]["selections"]["dimension"])
        self.assertEqual(
            ["Unsupported"],
            result["afterControlRemove"]["selections"]["prerequisiteStatus"],
        )
        self.assertEqual(
            {"visual": "prerequisites", "facets": ["prerequisiteStatus"]},
            result["afterControlRemove"]["context"],
        )
        self.assertEqual({"dimension": ["location:b"]}, result["afterRestart"]["selections"])
        self.assertEqual(
            {"visual": "coverage", "facets": ["dimension"]},
            result["afterRestart"]["context"],
        )

    def test_coverage_category_filters_globally_and_prefilters_block_populations(self):
        result = self.run_model_scenario("""
const feature = testVmCoverageFeature();
feature.coverageReportGroupBy = "none";
feature.vmMetadata = testMetadata;
feature.vmReportBaseRows = [
  { id: 1, odcrCoverage: { decision: "required", priority: "high" }, ...testBacking("protected", "configured"), ...testPrerequisites("Supported") },
  { id: 2, odcrCoverage: { decision: "required", priority: "low" }, ...testBacking(), ...testPrerequisites("Unsupported") },
  { id: 3, odcrCoverage: null, ...testBacking(), ...testPrerequisites("Unknown") },
  { id: 4, odcrCoverage: { decision: "not_required" }, ...testBacking("protected", "configured"), ...testPrerequisites("Supported") },
  { id: 5, odcrCoverage: { decision: "required", priority: "unexpected" }, ...testBacking(), ...testPrerequisites("Unknown") },
];
feature.rebuildVmView = function() { this.syncCoverageReportModel(); };
feature.syncCoverageReportModel();
const initial = {
  focus: feature.coverageReportFocusRows.map((row) => row.id),
  required: feature.coverageReportView.coverage.populationCount,
  notRequired: feature.coverageReportView.unassociation.populationCount,
  categories: feature.coverageCategoryCounts,
};
feature.setCoverageFacet("categories", "coverageCategory", "required:high");
const selected = {
  focus: feature.coverageReportFocusRows.map((row) => row.id),
  required: feature.coverageReportView.coverage.populationCount,
  notRequired: feature.coverageReportView.unassociation.populationCount,
  categories: feature.coverageCategoryCounts,
};
console.log(JSON.stringify({ initial, selected }));
""", scripts=[
            "js/shared/http.js",
            "js/shared/report-model.js",
            "js/features/coverage-report-model.js",
            "js/features/vm-coverage.js",
        ])

        self.assertEqual([1, 2, 3, 4, 5], result["initial"]["focus"])
        self.assertEqual(4, result["initial"]["required"])
        self.assertEqual(1, result["initial"]["notRequired"])
        self.assertEqual({"required:high": 1, "required:medium": 0, "required:low": 1, "required:undefined": 1, "unmarked": 1, "not_required": 1}, result["initial"]["categories"])
        self.assertEqual([1], result["selected"]["focus"])
        self.assertEqual(1, result["selected"]["required"])
        self.assertEqual(0, result["selected"]["notRequired"])
        self.assertEqual(result["initial"]["categories"], result["selected"]["categories"])

    def test_coverage_category_interactions_and_transient_unmarked_ownership(self):
        result = self.run_model_scenario("""
const feature = testVmCoverageFeature();
feature.coverageReportGroupBy = "none";
feature.vmMetadata = testMetadata;
feature.vmReportBaseRows = [
  { id: 1, odcrCoverage: { decision: "required", priority: "high" }, ...testBacking("protected", "configured"), ...testPrerequisites("Supported") },
  { id: 2, odcrCoverage: { decision: "required", priority: "low" }, ...testBacking(), ...testPrerequisites("Unsupported") },
  { id: 3, odcrCoverage: null, ...testBacking(), ...testPrerequisites("Unknown") },
  { id: 4, odcrCoverage: { decision: "not_required" }, ...testBacking("protected", "configured"), ...testPrerequisites("Supported") },
];
feature.rebuildVmView = function() { this.syncCoverageReportModel(); };
feature.syncCoverageReportModel();

feature.setCoverageFacet("categories", "coverageCategory", "required:high");
feature.setCoverageFacet("categories", "coverageCategory", "not_required", { ctrlKey: true });
const additive = feature.coverageReportFocusRows.map((row) => row.id);
feature.setCoverageFacet("categories", "coverageCategory", "required:low");
const replaced = feature.coverageReportFocusRows.map((row) => row.id);
feature.setCoverageFacet("categories", "coverageCategory", "required:low");
const cleared = feature.coverageReportFocusRows.map((row) => row.id);

feature.setCoverageFacet("categories", "coverageCategory", "unmarked");
feature.moveCoverageUnmarked("not_required");
const moved = {
  owner: feature.coverageUnmarkedOwner,
  selection: feature.coverageFacetSelections.coverageCategory,
  required: feature.coverageReportView.coverage.populationCount,
  notRequired: feature.coverageReportView.unassociation.populationCount,
};
feature.clearCoverageReportSelections();
const ownerAfterReportReset = feature.coverageUnmarkedOwner;
feature.vmFilters = [];
feature.resetLocalVmFilters();
const ownerAfterLocalReset = feature.coverageUnmarkedOwner;
const freshOwner = testVmCoverageFeature().coverageUnmarkedOwner;

console.log(JSON.stringify({
  additive, replaced, cleared, moved, ownerAfterReportReset, ownerAfterLocalReset, freshOwner,
}));
""", scripts=[
            "js/shared/http.js",
            "js/shared/report-model.js",
            "js/features/coverage-report-model.js",
            "js/features/vm-coverage.js",
        ])

        self.assertEqual([1, 4], result["additive"])
        self.assertEqual([2], result["replaced"])
        self.assertEqual([1, 2, 3, 4], result["cleared"])
        self.assertEqual(
            {
                "owner": "not_required",
                "selection": ["unmarked"],
                "required": 0,
                "notRequired": 1,
            },
            result["moved"],
        )
        self.assertEqual("not_required", result["ownerAfterReportReset"])
        self.assertEqual("not_required", result["ownerAfterLocalReset"])
        self.assertEqual("required", result["freshOwner"])


if __name__ == "__main__":
    unittest.main()