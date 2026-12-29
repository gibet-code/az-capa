"""Read-only billing discovery using the application's function identity."""
from __future__ import annotations

import hashlib
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from itertools import chain

from core.identity import decode_jwt_claims, function_identity
from ._http import TRANSIENT_STATUS_CODES, retry_after_seconds

API_VERSION = "2024-04-01"
DISCOVERY_API_VERSION = "2022-10-01-privatepreview"
ARM = "https://management.azure.com"
_SCOPE = re.compile(
    r"/providers/microsoft\.billing/billingaccounts/([^/?#\s]+)"
    r"(?:/billingprofiles/([^/?#\s]+))?", re.IGNORECASE
)


def canonical_source(scope: str, agreement_type: str, **metadata) -> dict:
    scope = str(scope).strip().rstrip("/")
    display_id = str(metadata.get("displayId") or scope.rsplit("/", 1)[-1])
    match = _SCOPE.fullmatch(scope)
    if not match or "%" in scope or "\\" in scope:
        raise ValueError("A canonical EA billing account or MCA billing profile scope is required.")
    if not re.fullmatch(r"[a-z0-9_.:-]{1,256}", match[1], re.IGNORECASE) or match[1] in (".", "..") or (
        match[2] is not None and not re.fullmatch(r"[a-z0-9_-]{1,128}", match[2], re.IGNORECASE)
    ):
        raise ValueError("Invalid billing account/profile API identifier.")
    if (agreement_type == "EnterpriseAgreement" and match[2]) or (
        agreement_type == "MicrosoftCustomerAgreement" and not match[2]
    ) or agreement_type not in ("EnterpriseAgreement", "MicrosoftCustomerAgreement"):
        raise ValueError("The billing scope does not match its supported agreement type.")
    if display_id.lower() != (match[2] or match[1]).lower():
        raise ValueError("The display ID does not match the canonical billing scope.")
    scope = f"/providers/Microsoft.Billing/billingAccounts/{match[1]}"
    if match[2] is not None:
        scope += f"/billingProfiles/{match[2]}"
    return {
        "sourceId": hashlib.sha256(scope.lower().encode()).hexdigest()[:24],
        "scope": scope,
        "displayId": display_id,
        "agreementType": agreement_type,
        "accountName": str(metadata.get("accountName") or match[1]),
        "displayName": str(metadata.get("displayName") or match[2] or match[1]),
    }


class BillingRequestError(Exception):
    def __init__(self, status: int | None = None, retry_after: int | None = None):
        self.status = status
        self.retry_after = retry_after
        super().__init__("Azure billing discovery is unavailable.")


class BillingClient:
    def __init__(self, identity=None, opener=None):
        self._identity = identity
        self._opener = opener or urllib.request.urlopen
        self._token = None

    def identity(self) -> dict:
        if self._token is None:
            who = self._identity or function_identity()
            self._token = who.get_token()
        claims = decode_jwt_claims(self._token)
        return {"objectId": claims.get("oid"), "tenantId": claims.get("tid")}

    def _get(self, url: str) -> dict:
        if not isinstance(url, str):
            raise BillingRequestError()
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme != "https" or parsed.netloc.lower() != "management.azure.com":
            raise BillingRequestError()
        self.identity()
        request = urllib.request.Request(url, headers={
            "Authorization": f"Bearer {self._token}", "Accept": "application/json",
        })
        try:
            with self._opener(request, timeout=60) as response:
                body = json.loads(response.read().decode("utf-8"))
            if not isinstance(body, dict):
                raise ValueError("Expected billing object")
            return body
        except urllib.error.HTTPError as exc:
            # Never include response bodies/URLs in the public settings response.
            delay = retry_after_seconds(exc.headers) if exc.code in TRANSIENT_STATUS_CODES else None
            raise BillingRequestError(exc.code, delay) from exc
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            raise BillingRequestError() from exc

    def _items(self, scope: str, resource: str, query: dict | None = None):
        url = f"{ARM}{scope}/{resource}?" + urllib.parse.urlencode({
            "api-version": API_VERSION, **(query or {}),
        })
        seen = set()
        while url:
            if url in seen:
                raise BillingRequestError()
            seen.add(url)
            body = self._get(url)
            if not isinstance(body.get("value"), list):
                raise BillingRequestError()
            for item in body["value"]:
                if not isinstance(item, dict):
                    raise BillingRequestError()
                yield item
            url = body.get("nextLink")
            if url:
                if not isinstance(url, str):
                    raise BillingRequestError()
                url = urllib.parse.urljoin(ARM, url)

    @staticmethod
    def _properties(item: dict) -> dict:
        properties = item.get("properties")
        if properties is None:
            return {}
        if not isinstance(properties, dict):
            raise BillingRequestError()
        return properties

    @staticmethod
    def _access(properties: dict) -> dict:
        flag = properties.get("hasReadAccess")
        return {"status": "readable" if flag is True else "denied" if flag is False else "unverified",
                "roles": []}

    def _roles(self, scope: str, principal: str | None, tenant: str | None) -> list[dict]:
        if not principal:
            return []
        assignments = list(self._items(
            scope, "billingRoleAssignments", {"filter": f"assignedTo('{principal}')"}
        ))
        if not assignments:
            return []
        definitions = {
            str(item.get("id", "")).lower(): self._properties(item).get("roleName")
            for item in self._items(scope, "billingRoleDefinitions")
        }
        roles = []
        groups = {str(value).lower() for value in decode_jwt_claims(self._token).get("groups", [])}
        for item in assignments:
            props = self._properties(item)
            assigned_tenant = str(props.get("principalTenantId") or "")
            if assigned_tenant and tenant and assigned_tenant.lower() != tenant.lower():
                continue
            assigned = str(props.get("principalId") or "").lower()
            if assigned != principal.lower():
                # Do not infer group membership from a group-shaped assignment
                # or silently trust an ignored/unsupported server filter.
                if props.get("principalType") != "Group" or assigned not in groups:
                    continue
            name = definitions.get(str(props.get("roleDefinitionId", "")).lower())
            if isinstance(name, str) and name:
                origin = str(props.get("scope") or scope).rstrip("/").lower()
                target = scope.rstrip("/").lower()
                if target != origin and not target.startswith(origin + "/"):
                    continue
                roles.append({"name": name, "scope": origin, "inherited": target != origin})
        return roles

    def discover(self) -> dict:
        issues, sources = [], []
        account_role_cache, profile_role_cache = {}, {}
        identity = self.identity()
        if not identity["objectId"] or not identity["tenantId"]:
            issues.append({"code": "identity_unverified",
                           "message": "The backend principal or tenant ID could not be determined."})
        accounts_read = False
        try:
            for account in self._items(
                "/providers/Microsoft.Billing", "billingAccounts",
                {"api-version": DISCOVERY_API_VERSION, "$expand": "billingProfiles"},
            ):
                accounts_read = True
                props = self._properties(account)
                agreement = props.get("agreementType")
                if agreement not in ("EnterpriseAgreement", "MicrosoftCustomerAgreement"):
                    continue
                scope = str(account.get("id") or "")
                account_name = props.get("displayName") or account.get("name")
                if agreement == "EnterpriseAgreement":
                    try:
                        source = canonical_source(scope, agreement, accountName=account_name,
                                                  displayName=account_name)
                    except ValueError:
                        issues.append({"code": "invalid_source", "message": "Invalid EA billing scope."})
                        continue
                    source["access"] = self._access(props)
                    sources.append(source)
                    continue
                account_roles = []
                account_key = scope.lower()
                if account_key not in account_role_cache:
                    try:
                        account_role_cache[account_key] = self._roles(
                            scope, identity["objectId"], identity["tenantId"]
                        )
                    except BillingRequestError:
                        account_role_cache[account_key] = []
                account_roles = account_role_cache[account_key]
                expanded = props.get("billingProfiles")
                # Only trust an explicitly complete expansion; otherwise enumerate
                # the dedicated endpoint, whose continuation tokens are authoritative.
                expanded_values = expanded.get("value") if isinstance(expanded, dict) else None
                complete = (
                    isinstance(expanded_values, list) and expanded.get("hasMoreResults") is False
                    and not expanded.get("nextLink")
                    and expanded.get("totalCount", len(expanded_values)) == len(expanded_values)
                )
                profiles = expanded_values if complete else chain(
                    expanded_values if isinstance(expanded_values, list) else [],
                    self._items(scope, "billingProfiles"),
                )
                try:
                    for profile in profiles:
                        if not isinstance(profile, dict):
                            raise BillingRequestError()
                        profile_props = self._properties(profile)
                        profile_name = profile_props.get("systemId") or profile.get("name")
                        if not profile_name:
                            issues.append({"code": "invalid_source", "scope": scope,
                                           "message": "MCA profile has no API scope identifier."})
                            continue
                        profile_scope = f"{scope}/billingProfiles/{profile_name}"
                        try:
                            source = canonical_source(
                                profile_scope, agreement, accountName=account_name,
                                displayName=profile_props.get("displayName") or profile_name,
                            )
                        except ValueError:
                            issues.append({"code": "invalid_source", "scope": scope,
                                           "message": "Invalid MCA billing profile scope."})
                            continue
                        source["access"] = self._access(profile_props)
                        roles = [{**role, "inherited": True} for role in account_roles]
                        profile_key = profile_scope.lower()
                        if profile_key not in profile_role_cache:
                            try:
                                profile_role_cache[profile_key] = self._roles(
                                    profile_scope, identity["objectId"], identity["tenantId"]
                                )
                            except BillingRequestError:
                                profile_role_cache[profile_key] = []
                        roles.extend(profile_role_cache[profile_key])
                        source["access"]["roles"] = [dict(role) for role in {
                            (role["name"], role["scope"], role["inherited"]): role
                            for role in roles
                        }.values()]
                        sources.append(source)
                except BillingRequestError:
                    issues.append({"code": "profiles_unavailable", "scope": scope,
                                   "message": "Billing profiles could not be fully discovered."})
        except BillingRequestError:
            if not accounts_read:
                raise
            issues.append({"code": "accounts_unavailable",
                           "message": "Billing accounts could not be fully discovered."})
        sources = list({source["sourceId"]: source for source in sources}.values())
        for source in sources:
            if source["access"]["status"] == "unverified":
                issues.append({"code": "access_unverified", "sourceId": source["sourceId"],
                               "message": "Azure did not return a source read-access indicator."})
        return {"identity": identity, "sources": sources,
                "discovery": {"status": "partial" if issues else "complete", "issues": issues}}

    def check_access(self, source: dict) -> tuple[dict, dict | None]:
        try:
            props = self._properties(self._get(f"{ARM}{source['scope']}?api-version={API_VERSION}"))
            access = self._access(props)
            issue = None if access["status"] != "unverified" else {
                "code": "access_unverified", "message": "Azure did not return a source read-access indicator.",
                "sourceId": source["sourceId"],
            }
            return access, issue
        except BillingRequestError as exc:
            if exc.status == 403:
                return {"status": "denied", "roles": []}, None
            return {"status": "unverified", "roles": []}, {
                "code": "access_unverified", "sourceId": source["sourceId"],
                "message": "Billing source access could not be verified.",
            }
