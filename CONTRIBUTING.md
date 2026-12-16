# Contributing

Thank you for helping improve Azure Capacity. Contributions can include bug
reports, documentation, tests, and code.

## Community

We adopt the [Contributor Covenant, version 2.1](https://www.contributor-covenant.org/version/2/1/code_of_conduct/).
Be respectful and constructive in issues, reviews, and other project spaces.
The maintainers still need to establish a private reporting channel for
conduct concerns.

## Reporting issues

Search existing issues before opening a new one. For a bug, describe the
expected and actual behavior, steps to reproduce it, and relevant environment
details. For a feature, explain the problem and the proposed outcome. Discuss
substantial changes in an issue before implementing them.

Never include tokens, credentials, tenant or subscription data, customer data,
or other sensitive information in issues, screenshots, logs, or pull requests.
Use synthetic or redacted examples.

**Do not report suspected vulnerabilities in public issues or pull requests.**
A private security reporting channel has not yet been established; the
maintainers need to define one before security reports can be accepted.

## Development setup

Use Python 3.12 and PowerShell 7 for backend development. Some frontend
integration tests require Node.js. See the [package build
guide](docs/operations/function-package-deployment.md) for a containerized
build that runs the Python test suite.

### Run the Function App locally

Use the launcher script as the single entrypoint for local startup.

0. Install local prerequisites:
   - Azure Functions Core Tools v4 (`func`)
   - Azurite (the launcher uses the Azurite VS Code extension)
   - Azure CLI (`az`)
   - Python 3.12 and PowerShell 7

1. Create the local Python environment:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
```

2. Sign in to Azure CLI and select the target subscription:

```powershell
az login
az account show
```

3. Create `local.settings.ENTREPRISE.json` in the repository root (or copy
`local.settings.json.example`). For field-by-field details, see
[Environment variables](docs/operations/environment-variables.md). Fill values
as below:

```json
{
  "IsEncrypted": false,
  "Values": {
    "FUNCTIONS_WORKER_RUNTIME": "python",
    "AzureWebJobsStorage": "<AZURITE_APP_CONNECTION_STRING>",
    "AzureDurableFunctionStorage": "<AZURITE_DURABLE_CONNECTION_STRING>",
    "AZ_CAPACITY_LOCAL_DEVELOPMENT": "true",
    "AZ_CAPACITY_START_STANDALONE_AZURITE": "true",
    "AzureWebJobsSecretStorageType": "files",
    "AzureWebJobsDisableHomepage": "true",
    "SCOPE_SUBSCRIPTION_IDS": "",
    "SCOPE_MANAGEMENT_GROUP_IDS": "",
    "SCOPE_LOCATIONS": "",
    "DATA_COLLECTION_DISPATCH_SCHEDULE": "0 */5 * * * *",
    "COST_MANAGEMENT_METHOD": "per-billing",
    "COST_MANAGEMENT_AGREEMENT_TYPE": "mca",
    "COST_MANAGEMENT_BILLING_ACCOUNT_ID": "",
    "COST_MANAGEMENT_BILLING_PROFILE_ID": "",
    "COST_MANAGEMENT_MAX_CONCURRENCY": "1",
    "COST_MANAGEMENT_TIME_CHUNK_DAYS": "0",
    "COST_FINALIZATION_LAG_DAYS": "2",
    "USAGE_HISTORICAL_DAYS": "30",
    "ACTIVITY_LOG_HISTORICAL_DAYS": "10",
    "ACTIVITY_LOG_INLINE_PAYLOAD_MAX_BYTES": "0",
    "ACTIVITY_LOG_MAX_CONCURRENCY": "20",
    "VM_USAGE_TABLE_NAME": "VmDailyUsage",
    "VM_USAGE_CHECKPOINT_TABLE_NAME": "VmUsageCheckpoints",
    "CR_USAGE_TABLE_NAME": "CrDailyUsage",
    "CR_USAGE_CHECKPOINT_TABLE_NAME": "CrUsageCheckpoints"
  }
}
```

4. Run:

```powershell
.\start-local.ps1 ENTREPRISE
```

The launcher copies `local.settings.ENTREPRISE.json` to `local.settings.json`,
starts Azurite when `AZ_CAPACITY_START_STANDALONE_AZURITE=true`, activates
`.venv`, and runs `func start`.

#### What to fill in `local.settings.ENTREPRISE.json`

- **Required for local startup**
  - `FUNCTIONS_WORKER_RUNTIME`: `python`
  - `AzureWebJobsStorage`: local Azurite connection string (app storage)
  - `AzureDurableFunctionStorage`: local Azurite connection string (Durable storage)
  - `AZ_CAPACITY_LOCAL_DEVELOPMENT`: `true`
  - `AzureWebJobsSecretStorageType`: `files`
  - `AzureWebJobsDisableHomepage`: `true`
- **Scope (choose one boundary style)**
  - `SCOPE_SUBSCRIPTION_IDS`: comma-separated subscription IDs, **or**
  - `SCOPE_MANAGEMENT_GROUP_IDS`: comma-separated management-group IDs
  - `SCOPE_LOCATIONS`: optional comma-separated Azure locations
  - Leave both scope lists empty to discover subscriptions visible to the signed-in user.
- **Cost Management**
  - `COST_MANAGEMENT_METHOD`: `per-sub` or `per-billing`
  - `COST_MANAGEMENT_AGREEMENT_TYPE`: `ea` or `mca`
  - `COST_MANAGEMENT_BILLING_ACCOUNT_ID` and `COST_MANAGEMENT_BILLING_PROFILE_ID`:
    required in practice for `per-billing`; keep empty for `per-sub`
- **Optional tunables**
  - Other values in the example file have code defaults and can stay unchanged.

Keep local settings private and never commit real credentials or tenant-specific
identifiers. `local.settings*.json` files are ignored by Git.

Run the relevant JavaScript tests for frontend changes as well:

```powershell
node --test tests\web\auth-transport.test.js
node --test demo\tests\demo.test.js
```

The demo test command above is for Windows. See the demo guide for preview and
packaging instructions.

### Run the local demo

The local demo does not need Azure login, Functions runtime, or Azurite. From
the repository root:

```powershell
.\start-demo.ps1
```

For details, options, and publishing flow, see [demo/README.md](demo/README.md).

## Pull requests

1. Fork the repository and create a branch from an up-to-date `main`.
2. Keep the change focused, follow existing conventions, and add or update
   tests for changed behavior. Update documentation when behavior or setup
   changes.
3. Run the relevant tests and include results and any untested scenarios in
   the pull request. Never deploy to a shared Azure environment without its
   owner's permission.
4. Push your branch to your fork and open a pull request against the original
   repository's `main`. Describe the problem, the change, and how it was
   validated; link any relevant issue. Include screenshots for visual changes
   when useful, using only synthetic or redacted data.
5. Address review feedback and keep the branch current. Maintainers review
   and decide whether to merge the contribution.

Maintainers with write access may use branches in the original repository.
No DCO sign-off or CLA is currently required.

## License

Contributions to this project are made under the [Apache License 2.0](LICENSE).
Only submit material you have the right to contribute, and preserve applicable
third-party licenses and notices.
