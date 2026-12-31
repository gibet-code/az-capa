# Networks without internet access

**Status:** Draft. Nothing below is implemented.

**Issue:** [#40](https://github.com/gibet-code/az-capa/issues/40)

## Need

Some organizations forbid outbound internet access from their virtual network. The `Private`
profile makes the app and its storage private, but the app still calls public Azure
addresses. The installation guide doesn't list them.

## Addresses the app calls

| Address | Used for | Without it |
| --- | --- | --- |
| `management.azure.com` | Azure Resource Manager and Resource Graph: almost everything | The app has no data |
| `<region>.metrics.monitor.azure.com` | Metrics for capacity reservation plans | Some quantities stay estimates |
| `prices.azure.com` | VM meters | No VM size has a price |
| Azure storage addresses given by the billing API | Cost Details and price sheets | No plans |

Check this list with a real network trace. Application Insights and sign-in must be checked
too. Users' browsers also call `api.github.com` to find new versions; this is optional.

## Options

Azure Resource Manager has no Private Link for these calls. This is the main open question.

| Option | Limit |
| --- | --- |
| Allow the listed addresses through the organization's firewall or proxy | Needs an exception |
| Use a supported private path, if one exists | To find |
| Turn off the features that need a blocked address, and say why | Resource Manager can't be turned off |

## Steps

1. Document the addresses in the [installation guide](../operations/installation.md).
2. Test the `Private` profile with only these addresses allowed.
3. Decide what the app does and shows when one is blocked.
