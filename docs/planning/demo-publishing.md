# Publish the demo automatically

**Status:** Draft. Nothing below is implemented.

**Issue:** [#42](https://github.com/gibet-code/az-capa/issues/42)

## Need

The [demo](../../demo/README.md) is published by hand with
[publish-demo.ps1](../../publish-demo.ps1), so it can fall behind the app. The script pushes
generated files and `.nojekyll` to `gh-pages`, and Pages serves the root of that branch.

## Design

Add one GitHub Actions workflow for Pages:

- It runs by hand, or when relevant files change on `main`: the shared frontend, the demo
  source, the packaging scripts, the related tests and the workflow itself.
- Pull requests that change these files are checked too, without permission to publish.
- It builds and tests the demo before uploading it. A failed check stops the publication.
- It uses the official Pages actions, pinned according to the repository's rules, on a
  standard Ubuntu runner with a pinned Node version. Artifacts are kept for a short time,
  without unnecessary caches.
- Publishing is a separate job, only from `main`, with `pages: write`, `id-token: write` and
  the `github-pages` environment. The other jobs are read-only.
- Only one publication runs at a time. `pull_request_target` never runs contributors' code.
- After a publication, it checks that the site opens over HTTPS and that both report links
  work.

Set up once: choose GitHub Actions as the source of Pages, and check the rules of the
environment. No Azure credentials are needed. Standard runners are free for a public
repository; storage and Pages limits still apply.
