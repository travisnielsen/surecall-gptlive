"""Read-only, conservative Event Grid IncomingCall route inventory."""

import argparse
import re
import sys
from urllib.parse import urlsplit

from tools.teams_phone_preflight import PreflightError, az_json, guid

API_VERSION = "2025-02-15"
MANAGEMENT = "https://management.azure.com"
INCOMING_CALL = "microsoft.communication.incomingcall"


def pages(url: str) -> list[dict[str, object]]:
    initial = urlsplit(url)
    seen: set[str] = set()
    items: list[dict[str, object]] = []
    while url:
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https"
            or parsed.netloc.lower() != "management.azure.com"
            or parsed.path.lower() != initial.path.lower()
            or parsed.fragment
            or url in seen
            or len(seen) >= 1000
        ):
            raise PreflightError("Event Grid pagination returned an unsafe or repeated URL.")
        seen.add(url)
        response = az_json("rest", "--method", "get", "--url", url)
        value = response.get("value")
        if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
            raise PreflightError("Event Grid returned an invalid list response.")
        items.extend(value)
        next_link = response.get("nextLink")
        if next_link is not None and not isinstance(next_link, str):
            raise PreflightError("Event Grid returned an invalid pagination link.")
        url = next_link or ""
    return items


def might_include_incoming_call(subscription: dict[str, object]) -> bool:
    properties = subscription.get("properties")
    if not isinstance(properties, dict):
        raise PreflightError("Event subscription has invalid properties.")
    event_filter = properties.get("filter")
    if event_filter is None:
        return True
    if not isinstance(event_filter, dict):
        raise PreflightError("Event subscription has an invalid filter.")
    event_types = event_filter.get("includedEventTypes")
    if event_types is None or event_types == []:
        return True
    if not isinstance(event_types, list) or not all(isinstance(item, str) for item in event_types):
        raise PreflightError("Event subscription has invalid event types.")
    return bool({INCOMING_CALL, "all"} & {item.lower() for item in event_types})


def check_routes(tenant_id: str, subscription_id: str, acs_id: str) -> int:
    tenant_id = guid(tenant_id, "Azure tenant ID")
    subscription_id = guid(subscription_id, "Azure subscription ID")
    prefix = f"/subscriptions/{subscription_id}"
    resource_pattern = (
        rf"{re.escape(prefix)}/resourceGroups/[-a-zA-Z0-9._()]+"
        r"/providers/Microsoft\.Communication/communicationServices/[a-zA-Z0-9-]+"
    )
    if not re.fullmatch(resource_pattern, acs_id, re.IGNORECASE):
        raise PreflightError("ACS must be an ARM resource ID in the selected subscription.")
    context = az_json("account", "show")
    if str(context.get("tenantId", "")).lower() != tenant_id:
        raise PreflightError("Azure CLI tenant does not match the requested tenant.")
    if str(context.get("id", "")).lower() != subscription_id:
        raise PreflightError("Azure CLI subscription does not match the requested subscription.")
    resource = az_json("resource", "show", "--ids", acs_id, "--api-version", "2023-03-31")
    if str(resource.get("id", "")).lower() != acs_id.lower():
        raise PreflightError("ACS resource identity does not match the requested resource.")

    direct_url = f"{MANAGEMENT}{acs_id}/providers/Microsoft.EventGrid/eventSubscriptions"
    topics_url = f"{MANAGEMENT}{prefix}/providers/Microsoft.EventGrid/systemTopics"
    subscriptions = [
        (f"{acs_id}/providers/Microsoft.EventGrid/eventSubscriptions", item)
        for item in pages(f"{direct_url}?api-version={API_VERSION}")
    ]
    topics = pages(f"{topics_url}?api-version={API_VERSION}")
    topic_pattern = (
        rf"{re.escape(prefix)}/resourceGroups/[-a-zA-Z0-9._()]+"
        r"/providers/Microsoft\.EventGrid/systemTopics/[-a-zA-Z0-9._]+"
    )
    matched_topics = 0
    for topic in topics:
        properties = topic.get("properties")
        if not isinstance(properties, dict) or not isinstance(properties.get("source"), str):
            raise PreflightError("Event Grid returned a system topic without a valid source.")
        if properties["source"].lower() != acs_id.lower():
            continue
        topic_id = topic.get("id")
        if not isinstance(topic_id, str) or not re.fullmatch(
            topic_pattern, topic_id, re.IGNORECASE
        ):
            raise PreflightError("Event Grid returned an invalid system topic ID.")
        matched_topics += 1
        scope = f"{topic_id}/eventSubscriptions"
        subscriptions.extend(
            (scope, item) for item in pages(f"{MANAGEMENT}{scope}?api-version={API_VERSION}")
        )

    candidates: dict[str, str] = {}
    for scope, subscription in subscriptions:
        subscription_id_value = subscription.get("id")
        expected = rf"{re.escape(scope)}/[-a-zA-Z0-9._]+"
        if not isinstance(subscription_id_value, str) or not re.fullmatch(
            expected, subscription_id_value, re.IGNORECASE
        ):
            raise PreflightError("Event Grid returned an event subscription with an invalid ID.")
        if might_include_incoming_call(subscription):
            candidates[subscription_id_value.lower()] = subscription_id_value
    print(f"Checked ACS resource scope and {matched_topics} matching system topic(s).")
    print(f"Possible IncomingCall subscriptions: {len(candidates)}.")
    if candidates:
        for resource_id in sorted(candidates.values(), key=str.lower):
            print(f"Candidate resource ID: {resource_id}")
        print("Review existing routes and filters before adding a binding; overlap is possible.")
    else:
        print("No candidates in examined scopes; this does not prove delivery is conflict-free.")
    return len(candidates)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--azure-tenant-id", required=True)
    parser.add_argument("--subscription-id", required=True)
    parser.add_argument("--acs-resource-id", required=True)
    args = parser.parse_args()
    try:
        return (
            2
            if check_routes(args.azure_tenant_id, args.subscription_id, args.acs_resource_id)
            else 0
        )
    except PreflightError as exc:
        print(f"Route check failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
