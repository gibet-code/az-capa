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
[Report them privately](https://github.com/gibet-code/az-capa/security/advisories/new)
instead. Only the maintainers and you can see the report.

## Where ideas and documentation go

| Stage | Where | What it holds |
| --- | --- | --- |
| Idea | GitHub issue, labeled `enhancement` or `bug` | The problem, who needs it and what is already known, in a few lines |
| Design or exploration started | `docs/planning/<feature>.md`, linked from its issue and marked **Draft** | Options, measurements, decisions and open questions |
| Built | `docs/specs`, `docs/architecture` or `docs/operations` | Current behavior and known limits only |

The pull request that builds a feature deletes its planning document and closes the issue.
Never write the same text in two places. An idea needs a planning document only once there is
design or exploration to record.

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
   - Node.js (required to run Azurite)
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

3. Copy the checked-in settings example to a private profile:

```powershell
Copy-Item local.settings.json.example local.settings.dev.json
```

4. Edit `local.settings.dev.json`:

   - Set `AZ_CAPACITY_AZURITE_CONTEXT` to a unique profile context, such as `dev`.
     Use 1-63 letters, digits, `_` or `-`, starting with a letter or digit.
   - Reserve six distinct unused ports in the two storage connection strings:
     three for `AzureWebJobsStorage` and three for `AzureDurableFunctionStorage`.
     The example uses `15000/15001/15002` and `16000/16001/16002`.
     Each additional profile needs its own context and different ports.
   - Keep `AZ_CAPACITY_LOCAL_DEVELOPMENT=true` and
     `AZ_CAPACITY_START_STANDALONE_AZURITE=true`.
   - Set the intended Azure scope and other application settings using the
     [configuration reference](docs/operations/environment-variables.md).
   - Leave `AzureWebJobs.data_collection_dispatch.Disabled=true` until you
     intend to run scheduled collection. Manual collection remains available.

5. Run:

```powershell
.\start-local.ps1 dev
```

The launcher starts or validates the profile's two Azurite instances, then
replaces `local.settings.json`, activates `.venv`, and runs `func start`.
Storage persists under `.azurite-standalone\<context>\app` and
`.azurite-standalone\<context>\durable`. A port/context conflict stops startup
without replacing the active settings.

Stop the Functions host before switching profiles; only one profile should run
per checkout because `local.settings.json` is shared. Stopping Functions does not
stop Azurite or delete its data. A profile/context does not change your Azure CLI
login. Running `func start` directly bypasses emulator startup and validation.

Keep local settings private and never commit real credentials or tenant-specific
identifiers. `local.settings*.json` files are ignored by Git.

Run the relevant JavaScript tests for frontend changes as well:

```powershell
node --test (Get-ChildItem tests\web\*.test.js).FullName
node --test demo\tests\demo.test.js
```

See the demo guide for preview and packaging instructions.

### GitHub Actions

Pull requests targeting `main` and pushes to `main` run Python and JavaScript
tests, build the static demo, and compile the Bicep templates. The Bicep job
also checks that the deployment UI outputs match the main template parameters.
These jobs do not deploy to Azure or publish the demo.

The manually dispatched **Build Functions package** workflow builds the
Functions ZIP and SHA-256 checksum using the existing containerized package
builder. It retains them as a GitHub Actions artifact for seven days; it does
not create a release. The **Publish GitHub release** workflow is separately
dispatched from `main` with an existing stable version tag. It builds from that
tag only if the tagged commit is an ancestor of `main`, and publishes the ZIP
and checksum after the release job's environment gate.

Before using the release workflow, a repository administrator must configure
the `release` environment with the available required-reviewer and branch
protection rules. Merely naming an environment in the workflow does not enable
an approval gate. Confirm those protections and tag permissions in repository
settings before dispatching; environment protection availability depends on
the repository and GitHub plan. The workflow never deploys to Azure. Demo
publication remains the separate manual `gh-pages` process in the demo guide.
See the [package build guide](docs/operations/function-package-deployment.md#build-and-release-with-github-actions)
for workflow operation and release prerequisites.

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
