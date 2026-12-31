# Demo automation

## Status

Proposed. The [demo](../../demo/README.md) is built and published by hand with
[publish-demo.ps1](../../publish-demo.ps1). Nothing below is implemented.

## Publish through GitHub Actions

Today, the local publisher pushes generated files and `.nojekyll` to `gh-pages`, and Pages
serves the root of that branch.

Add one Pages workflow with:

- Manual dispatch and relevant changes pushed to `main`.
- Pull-request validation for the same paths, without deployment privileges.
- Path filters covering the shared frontend, demo source, packaging scripts,
  relevant contract tests, and the workflow itself.
- A standard GitHub-hosted Ubuntu runner and a pinned supported Node runtime.
- Packaging and focused tests before uploading the generated Pages directory. A failed
  check stops the publication.
- Official configure/upload/deploy Pages actions pinned according to repository
  policy; short artifact retention and no unnecessary caches.
- A separate deploy job, restricted to trusted `main` pushes or manual runs on
  `main`, with `pages: write`, `id-token: write`, and the `github-pages` environment.
- Read-only permissions for validation, deployment concurrency control, and no
  `pull_request_target` execution of contributor code.

One-time repository setup: enable Pages with GitHub Actions as the publishing
source and confirm environment deployment rules. No Azure credentials or paid
runner are required. Standard hosted runner compute is free for this public
repository; storage allowances and Pages usage limits still apply.

## Automated browser checks

The browser checks of the [demo guide](../../demo/README.md#validation) are done by hand. To
run them in CI, add only the minimal browser-test tooling for these journeys:

- Serve the generated site beneath `/az-capa/` and exercise both reports, chart
  interactions, filtering, CSV contents, edits, reload, and reset.
- Assert no uncaught errors, missing assets, API or authentication requests, or
  unexpected external requests. Include a narrow viewport.
- Check that Settings, Allocation Events, role switching, and sign-out are unavailable,
  including direct hash navigation.
- After a publication, check that the site loads over HTTPS and that both report links
  survive a refresh.
