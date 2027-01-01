# Function Package Build and Deployment

## Status

Current operational runbook. Last verified on 2026-09-15.

Installing a published release does not require a local build. For a normal
installation, follow [Install Azure Capacity in Azure](installation.md), download
the ZIP from the GitHub release in a browser, and use the deployment
steps below. The build sections on this page are for release maintainers only.

The local build runs the complete test suite in a Linux container, installs only
runtime dependencies into the Azure Functions package layout, and exports a
ready-to-run ZIP. Tests and development dependencies are not included in the
artifact.

## Prerequisites

- On Linux, Docker Engine with a running Linux-container daemon accessible to
  the current user. On Windows, either standalone Docker Engine in a WSL2
  distribution or Docker Desktop configured to use Linux containers.
- Docker Buildx installed alongside the selected engine (included with current
  Docker Desktop releases).
- PowerShell 7 on Linux; PowerShell 7 or Windows PowerShell 5.1 on Windows.
- Network access from Docker to the configured container registry, Debian
  package repositories, and the configured Python package feed.

By default, the build uses public PyPI. The package index is selected in this
order:

1. The `-PackageIndexUrl` command parameter.
2. The existing `PIP_INDEX_URL` environment variable.
3. `https://pypi.org/simple`.

Python, Node.js, pytest, Azure CLI, and Azure Functions Core Tools do not need to
be installed on the laptop to build the package.

If an HTTPS-inspecting proxy is used, configure the selected Docker environment
to use the proxy and trust its root certificate before building. Never pass package-feed tokens
as Docker build arguments; use BuildKit secrets when private-feed credentials
are introduced.

## Build

From the repository root on Windows:

```powershell
.\build-function-package.ps1
```

From the repository root on Linux, including inside WSL:

```sh
pwsh -NoProfile -File ./build-function-package.ps1
```

From another directory, provide the path to the script. Linux uses its local
Docker CLI and configured daemon; it does not invoke Windows `wsl.exe` or
`docker.exe`.

For a stable release, check out the exact commit tagged for publication, with
no local changes. If an existing release tag is missing locally, fetch tags with
`git fetch --tags origin` before checking it out. Run the appropriate command
above, for example on Linux:

```sh
pwsh -NoProfile -File ./build-function-package.ps1
```

The builder stamps a stable `vMAJOR.MINOR.PATCH` (or `MAJOR.MINOR.PATCH`) tag
only when it points to the exact commit being built and the checkout is clean.
If several stable tags point to that commit, use `-ReleaseVersion` to select
one of them. Upload the ZIP and its checksum to the GitHub release with the
same tag shown in the build output.

An untagged checkout produces a `development+<commit>` build, which cannot
be compared to releases. The build refuses an exact release tag with
uncommitted changes rather than overwriting a release ZIP with a local build.
A source tree without Git metadata produces an unversioned `development`
build. Existing ZIPs built before version stamping must be replaced with a
versioned release package before the application can display their release
version.

The `-Engine` option accepts `Auto` (default), `WSL`, `DockerDesktop`, or
`Linux`. On Windows, `Auto` checks installed WSL distributions for a running
standalone Linux Docker engine with Buildx first, then falls back to the Windows
Docker CLI. Docker Desktop's internal WSL distributions are excluded. On Linux,
`Auto` uses the Linux Docker CLI, equivalent to `-Engine Linux`. `WSL` and
`DockerDesktop` are Windows-only selections; `Linux` is Linux-only. Explicit
engine selection fails if that engine is unavailable; a failed build never
retries on another engine.

```powershell
.\build-function-package.ps1 -Engine WSL
.\build-function-package.ps1 -Engine DockerDesktop
```

The WSL route runs `/usr/bin/docker` as the distribution's `root` user against
its local Unix socket, using the default Buildx builder. The Docker service must
already be running (for example, enabled at distribution startup). Repository
and temporary export paths are translated with `wslpath`; ZIP validation and
checksum generation still run in Windows PowerShell.

Force a build without Docker layer cache or choose another output directory:

```powershell
.\build-function-package.ps1 -NoCache
.\build-function-package.ps1 -OutputDirectory C:\release\az-capacity
```

To use any other PEP 503-compatible package index:

```powershell
.\build-function-package.ps1 `
  -PackageIndexUrl https://approved-feed.example/pypi/simple
```

The build uses Python 3.12 on Linux AMD64 and includes Node.js so the frontend
model tests cannot be skipped merely because Node is absent. Packaging starts
only after `python -m pytest -q` succeeds. A failed test or validation command
stops the Docker build and exports no package.

The generated `artifacts/az-capacity-<commit>.zip` contains only:

```text
function_app.py
host.json
requirements.txt
clients/
core/
functions/
services/
storage/
web/
.python_packages/lib/site-packages/
```

The script validates the ZIP manifest, size, and checksum after export. The
container also compiles the staged Python files and performs Functions discovery
before creating the ZIP.

## Build and release with GitHub Actions

These workflows are available after their files have been merged into the
repository's default branch and GitHub Actions is enabled. They do not deploy
the package to Azure.

### Build without publishing a release

1. In the target repository, open **Actions** and select **Build Functions
   package**.
2. Select **Run workflow**, choose the source branch, and start the run.
3. When it succeeds, download **functions-package** from the run's artifacts.
   The download contains the Functions ZIP and its `.zip.sha256` checksum.
   The Actions artifact is retained for seven days; this does not create a
   GitHub release.

The workflow builds the selected checkout using the same Docker-based builder,
tests, package validation, and versioning rules described above. An untagged
commit produces a development version, not a stable release.

### Publish a GitHub release

Before the first release, a repository administrator must configure the
`release` environment under **Settings > Environments**. Add required reviewers
and restrict deployment branches to `main` where available. Review whether
administrators can bypass the rules, and restrict who can create or move
release tags. Naming an environment in the workflow does not itself configure
approval; protection features depend on the repository and GitHub plan. Do not
run the release workflow until the intended approval gate has been verified.

After explicit approval to publish:

1. Ensure an existing stable tag such as `v1.2.3` points to a commit on
   `main`'s history. The workflow does not create the tag.
2. Under **Actions**, select **Publish GitHub release**, choose `main` in
   **Run workflow**, and enter the exact tag.
3. The workflow builds a fresh ZIP and checksum from that tagged commit. Once
   the build succeeds, an authorized reviewer must approve the `release`
   environment if its protection rules require it.
4. The publication job verifies the checksum and checks that the tag still
   points to the built commit, then creates the release with generated notes
   and attaches the ZIP and checksum. Approval allows publication to proceed;
   there is no separate confirmation in the workflow.

The intermediate **release-package** Actions artifact is retained for seven
days. The workflow creates a new release rather than replacing an existing one.
It does not publish the static demo; see the [demo guide](../../demo/README.md)
for the separate manual `gh-pages` process.

## Deploy

Use the ZIP produced by the build or manually downloaded from the GitHub
release. Do not extract or modify it.

### Azure portal (Cloud Shell, public profile only)

1. In the Azure portal, select the **Cloud Shell** button and choose PowerShell.
2. In the Cloud Shell toolbar, select **Manage files** → **Upload**, then upload
  the local `az-capacity-<version-or-commit>.zip` file.
3. Run the command below, using the uploaded file's path:

```powershell
az functionapp deployment source config-zip `
  --resource-group <resource-group> `
  --name <function-app-name> `
  --src $HOME/az-capacity-<version-or-commit>.zip `
  --build-remote false
```

The Azure portal does not currently provide a documented Deployment Center
button for uploading a local ZIP to a Flex Consumption app. Cloud Shell keeps
the public-profile workflow in the portal while using the supported One Deploy
command. Wait for it to report success and do not browse to the app until Easy
Auth has also been configured.

### Azure CLI fallback

```powershell
az functionapp deployment source config-zip `
  --resource-group <resource-group> `
  --name <function-app-name> `
  --src C:\Downloads\az-capacity-<version-or-commit>.zip `
  --build-remote false
```

Wait for the command to succeed. Then restart the Function App from its
**Overview** page and continue with the verification in the installation guide.

For the `Private` connectivity profile, run the command from a workstation or
self-hosted agent with network access to the private endpoint and private DNS
resolution for both the app and SCM hostnames. Azure Cloud Shell does not run in
your VNet and cannot normally reach that private SCM endpoint.

The target Function subnet does not need access to PyPI or Oryx for this
artifact. Application runtime and Functions extension bundle network
requirements still apply.