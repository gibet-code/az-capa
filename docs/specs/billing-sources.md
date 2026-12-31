# Billing sources

## Purpose

Billing sources are the Enterprise Agreement (EA) accounts and Microsoft Customer
Agreement (MCA) billing profiles the app may read. Administrators choose them once, for
every collector that reads billing data. When each collector runs is set in
[Data Collection](data-collection.md).

These are [Cost Details](cost-details-collection.md) and
[price sheets](price-sheet-collection.md).

| Part | Owner |
| --- | --- |
| Discovery and access | [billing.py](../../clients/billing.py) |
| Listing and enabling | [billing_sources.py](../../services/billing_sources.py) |
| Storage | [billing_sources_store.py](../../storage/billing_sources_store.py) |
| API | [billing_sources_bp.py](../../functions/billing_sources_bp.py) |
| Page | [billing-sources.js](../../web/js/features/billing-sources.js) |

## Discovery and access

Discovery uses the backend identity: the managed identity in Azure, the configured
credential locally. It needs billing roles, which are separate from Azure RBAC and
from the application Admin role; see
[installation](../operations/installation.md#4a-grant-billing-scope-access).

- EA access comes from the account's `hasReadAccess`, MCA access from the profile's
  own flag. `true` is `readable`, `false` is `denied`, missing is `unverified`.
- MCA role names are shown only when their assignment and definition were read.
  Failing to read them does not prevent enabling a source.
- A source that is enabled, or for which a collector still holds data, stays listed when
  discovery no longer returns it, after a direct access check. Only HTTP 403 means denied.
- Discovery that partly fails returns its issues. A complete failure is an error,
  not an empty list.

A source's scope uses fixed path casing and keeps the identifier's own casing. An
MCA profile uses `systemId`, or `name` without one. `sourceId` is the first 24
hexadecimal characters of the SHA-256 of the lowercased scope.

## Enabling a source

- Any discovered source can be enabled unless access is denied. Sources whose scopes
  overlap can't be enabled together.
- Disabling a source needs no billing access. It keeps its data, which still expires
  normally.
- A change applies to the next run of each collector. It does not start or cancel one.
- The list has its own revision. Resetting schedule defaults keeps it.

## Data held by collectors

Each collector reports, by source ID, the periods, size and date of the data it holds. The
service never reads a collector's storage. To add a collector, add it to `COLLECTORS` and
set `uses_billing_sources` in the pipeline registry.

## HTTP API

All routes require the Admin role. They never return credentials, signed URLs or billing
rows.

### GET /api/billing-sources

```json
{
  "revision": 4,
  "identity": {"objectId": "<backend-principal-id>", "tenantId": "<tenant-id>"},
  "discovery": {"status": "complete", "issues": []},
  "sources": [
    {
      "sourceId": "<source-id>",
      "scope": "/providers/Microsoft.Billing/billingAccounts/<account-id>",
      "displayId": "<account-id>",
      "agreementType": "EnterpriseAgreement",
      "accountName": "<account-name>",
      "displayName": "<source-name>",
      "enabled": true,
      "access": {"status": "readable", "roles": []},
      "data": {
        "costDetails": {
          "coverage": [{"start": "<date>", "end": "<date>", "bytes": 50000000}],
          "lastUpdated": "<UTC-timestamp>",
          "bytes": 150000000
        },
        "priceSheet": {"month": "2026-12", "lastUpdated": "<UTC-timestamp>", "bytes": 50000000}
      }
    }
  ]
}
```

An MCA source has the type `MicrosoftCustomerAgreement` and a scope ending with
`/billingProfiles/<profile-id>`. `discovery.status` is `complete` or `partial`. `data` has
one entry per collector, null without data. `coverage` lists the months held with their
size, so that gaps are visible.

### PATCH /api/billing-sources/{sourceId}

```json
{"enabled": false, "expectedRevision": 4}
```

Returns the source ID, its state, the new revision and the update time.

| Status | Meaning |
| --- | --- |
| 400 | Invalid body or overlapping sources |
| 403 | Not an application administrator |
| 404 | Unknown source |
| 409 | Outdated revision, or access denied when enabling |
| 503 | Azure billing or storage unavailable |

## Page

**Settings > Billing Sources** shows one card per source:

- The heading has the agreement type, name and identifier. For MCA, a tooltip gives the
  billing account.
- **App identity role** shows the verified role names, read access, denial or Unknown,
  with the next step when access is denied or unverified.
- One section per collector lists the months held with their size, or `No data`. A price
  sheet of an earlier month is flagged while its source is collected.
- One switch turns collection on or off for all collectors. After turning a source on, a
  message says that collection starts at the next scheduled run, with a link to start it now.
- The actions menu opens the [flush panel](data-collection.md#flushing-a-selection) of a
  collector, limited to this source.
- Below the cards, a link leads to Data Collection for schedules, runs and history.
- A failed reload keeps the previous list.
