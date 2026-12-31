# Edit App Scope in Settings

**Status:** Draft. Nothing below is implemented.

**Issue:** [#36](https://github.com/gibet-code/az-capa/issues/36)

## Need

[App Scope](../specs/app-scope.md) is set by three environment variables. Changing it needs
access to the Function App and a restart. Administrators should be able to change it in
Settings.

## Design

Move the scope from environment variables to a settings table.

- Add a **Modify** button to the App Scope tab.
- Open a drawer on the right with **Subscriptions** and **Locations** sections.
- Subscriptions: all accessible ones, with their number; selected subscriptions; or selected
  management groups. Explain that the choice is limited by the permissions of the app's
  managed identity.
- Locations: all, or selected ones.
- Save and Cancel, with validation.

## What changes

The current specification says that the app never edits its scope. These points need a
decision:

- **Security:** the scope limits what every user can see. Only administrators can change it,
  and the app must record who changed it and when.
- **Empty scope:** saving a scope without any subscription must be refused.
- **Several app instances:** all must use the new scope quickly, without a restart.
- **Existing data:** say before saving what happens to it. Most collectors adapt at their
  next refresh; see
  [data after a scope change](../specs/app-scope.md#existing-dataset-impact-after-a-scope-change).

## Open questions

- Do environment variables remain as the first value, as a fallback, or not at all?
- How do existing installations move to the table?
- Does a change start the collectors, or wait for their next run?
