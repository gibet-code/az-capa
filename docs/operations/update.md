# Update Azure Capacity

This runbook updates an **existing** instance using a published release ZIP.
It does not automatically deploy a new version.

## 1. Review the release

1. Note the version displayed next to **Azure Capacity** and the resource group,
   Function App name, subscription, deployment parameters and current package.
   Older or unversioned packages cannot display a reliable release version; use
   your deployment record or package checksum instead.
2. Open the banner's link or the
   [GitHub releases page](https://github.com/gibet-code/az-capa/releases).
   Review the release notes for every version being skipped, including required
   infrastructure, configuration, permissions, data migrations, breaking changes
   and rollback restrictions. Do not proceed if those requirements are unclear.
3. Schedule a maintenance window, preserve the current ZIP and checksum, and
   back up persistent data and configuration according to your organization's
   recovery procedures. Confirm that a restore can be performed.
4. If the release requires infrastructure, authentication or permission changes,
   follow that release's instructions and use the **same existing deployment
   parameters**. Review the proposed changes before applying them. Do not
   rerun the new-installation steps blindly: redeployment can change settings.

## 2. Download and deploy

1. Download the approved ZIP and its SHA-256 checksum from the release assets.
   Verify the checksum as described in [installation](installation.md#2-download-the-release-artifact).
   Stop if it does not match.
2. Sign in to Azure CLI and select the correct subscription. Deploy the ZIP to
   the **existing** Function App with the
   [package deployment commands](function-package-deployment.md#deploy),
   keeping `--build-remote false`. For a private profile, run from a machine
   with access to the private app and SCM endpoints and their DNS.
3. Restart the Function App and follow the
   [verification steps](installation.md#7-verify-the-installation). Confirm the
   expected version appears in the header, sign-in works, reports load, and
   collection status is healthy. Do not restart running collections.

If verification fails, investigate before retrying. Redeploy the retained ZIP
only if the release notes confirm that data and configuration changes are
backward compatible; otherwise follow the release's recovery procedure and
restore the appropriate backup.

## How the notification works

On page load, versioned stable builds check the public GitHub latest-release
API from the user's browser. A banner appears only when a newer stable
`MAJOR.MINOR.PATCH` release is found; selecting it opens that release. The
request omits credentials and the referrer, but GitHub receives the browser's
network address. No application data is sent.

Browser connectivity to `api.github.com`, proxy/CSP rules or GitHub rate limits
can prevent the check. The version tooltip then says the check is unavailable;
consult releases manually. Development builds, older ZIPs and releases built
without a version stamp cannot be compared automatically. The notification
does not check infrastructure compatibility or perform the update.
