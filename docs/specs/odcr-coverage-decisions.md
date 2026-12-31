# ODCR coverage decisions

## Status

Current API and persistence contract.

On-demand Capacity Reservation (ODCR) coverage decisions are shared manual
planning inputs attached to a virtual machine (VM), Uniform Virtual Machine
Scale Set (VMSS), or Azure Kubernetes Service (AKS) agent-pool resource ID.
They record whether a resource needs reserved capacity, independently of
automated configuration checks, its configured Capacity Reservation Group
(CRG), or how much reserved capacity currently backs its instances.

## Values

- `required`: ODCR coverage is needed and `priority` must be `low`, `medium`, or `high`.
- `not_required`: ODCR coverage is not needed and `priority` must be null or omitted.
- `null`: clear the current decision. `priority` and `note` must also be null or omitted.

Notes are optional, trimmed, and limited to 500 characters. A resource has no default decision before explicit user input.

## API

`PUT /api/odcr/coverage/decisions` applies one set of values to every resource ID in `resourceIds`. The array accepts 1 to 500 IDs and removes case-insensitive duplicates. The UI supports individual and mixed-resource bulk edits.

Before writing, the API requires every resource ID to:

- match one of the three Azure Resource Manager (ARM) ID shapes in the
  [resource contract](odcr-coverage-resource-types.md#canonical-resources);
- belong to the configured application subscription/location scope; and
- be visible through Azure Resource Graph using the requesting user's access
  token. A pool is validated through its visible cluster and an exact matching
  pool profile. A Uniform VMSS must qualify as an independent report row under
  the report's ownership rules. If represented by an AKS pool, the decision
  belongs to the pool ID instead.

If any resource fails validation or visibility checks, no write is attempted. Table writes use last-write-wins semantics. A transaction is atomic within one subscription partition and up to 100 entities; a request spanning subscriptions can partially succeed if a later Table Storage transaction fails and may be retried safely.

## Storage

The table name is configured by `ODCR_COVERAGE_DECISIONS_TABLE_NAME` and defaults to `OdcrCoverageDecisions`.

- `PartitionKey`: normalized subscription ID.
- `RowKey`: SHA-256 of the normalized full resource ID.
- Current values: resource ID, decision, priority, and note.
- Latest audit: editor tenant ID, object ID, display name, and UTC update time.

Clearing retains a record marked `cleared` rather than deleting it. The resource
is returned as Unmarked, while the identity and time of the clearing action
remain available. This records only the latest editor and update, not a history
of all changes.

`GET /api/odcr/coverage` joins this shared state into each row as `odcrCoverage`. A resource with no stored input has `odcrCoverage: null`; a cleared resource has `odcrCoverage.decision: null` plus its latest audit metadata.

No persisted-format or browser-preference migration is required. Deploy API and
UI together. Decisions never move automatically from a standalone VMSS ID to a
pool ID if ownership is resolved later. Replacing a pool's backing VMSS does not
change its decision key; a differently named pool has a new key. Recreating a
resource with the same ARM resource ID can expose its old
decision. Decisions are never moved or cleaned up automatically.
