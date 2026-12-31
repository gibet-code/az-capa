# Automate setup

**Status:** Draft. Nothing below is implemented.

**Issue:** [#41](https://github.com/gibet-code/az-capa/issues/41)

## Need

The **Deploy to Azure** button creates the Azure resources only. Sign-in and the app package
are separate manual steps of the [installation guide](../operations/installation.md).

## 1. Sign-in

The app registration, admin consent and federated credential are Entra objects. The button
can't create them, so they follow the manual [Easy Auth setup](../operations/easy-auth-setup.md).

They could be created by a script. It must be run by an Entra administrator, who is often not
the person who deploys the app.

## 2. App package

| Option | For | Against |
| --- | --- | --- |
| `onedeploy` extension in the template, with `packageUri` pointing to a released ZIP | One deployment for everything | The guide asks to download and verify the ZIP by hand, and says not to reference it from Bicep |
| Deployment Center (`sourcecontrols`), building from a fork | One click | Every installation needs a fork, and builds the code itself |
| GitHub Actions | Good for later updates | Needs Azure credentials in GitHub |

Role assignments can take time to apply. A `waitForOneMinute` deployment script can make the
template wait before it deploys the package.

## Open questions

- Is it acceptable that the template downloads a released ZIP? If so, how is its checksum
  verified?
- Does the `Private` profile allow it? The deployment endpoint is private.
