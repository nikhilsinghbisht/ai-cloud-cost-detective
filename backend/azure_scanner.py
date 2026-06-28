"""Azure CLI integration layer.

This module wraps the Azure CLI (`az`) using Python's ``subprocess`` module to
list resource groups and enumerate the resources within a given group. It
normalizes the raw Azure CLI JSON into a compact, frontend-friendly shape and
converts common failure modes (CLI missing, not logged in, invalid group) into
structured exceptions.

This covers step (3) of the request flow: the backend shelling out to the
Azure CLI to gather live resource data.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from typing import Any


# Azure CLI is `az` on PATH (a batch shim `az.cmd` on Windows).
AZ_COMMAND = "az"

# Hard ceiling so a hanging CLI call can't block a request indefinitely.
DEFAULT_TIMEOUT_SECONDS = 120


class AzureCLIError(Exception):
    """Base class for all Azure CLI related failures.

    Attributes:
        message: Human readable description of what went wrong.
        status_code: Suggested HTTP status code for the API layer to surface.
    """

    status_code = 500

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class AzureCLINotInstalledError(AzureCLIError):
    """Raised when the `az` executable cannot be found on PATH."""

    status_code = 503


class AzureNotLoggedInError(AzureCLIError):
    """Raised when the CLI is installed but there is no active login session."""

    status_code = 401


class ResourceGroupNotFoundError(AzureCLIError):
    """Raised when the requested resource group does not exist."""

    status_code = 404


def _resolve_az() -> str:
    """Return the full path to the Azure CLI executable.

    Using the fully-resolved path (rather than the bare name ``az``) is required
    on Windows, where ``az`` is a ``az.cmd`` batch shim: ``subprocess`` with
    ``shell=False`` calls ``CreateProcess``, which does not consult ``PATHEXT``
    and therefore cannot launch a bare ``az``. ``shutil.which`` honors
    ``PATHEXT`` and returns the actual ``az.cmd`` path.

    Raises:
        AzureCLINotInstalledError: If the CLI cannot be found on PATH.
    """
    resolved = shutil.which(AZ_COMMAND)
    if resolved is None:
        raise AzureCLINotInstalledError(
            "Azure CLI ('az') was not found on this system. Install it from "
            "https://learn.microsoft.com/cli/azure/install-azure-cli and ensure "
            "it is available on your PATH."
        )
    return resolved


def _run_az(args: list[str]) -> str:
    """Run an Azure CLI command and return its stdout as text.

    Args:
        args: CLI arguments following the `az` executable, e.g. ``["group", "list"]``.

    Returns:
        The raw stdout produced by the command.

    Raises:
        AzureCLINotInstalledError: If `az` is not installed.
        AzureNotLoggedInError: If the CLI reports an authentication problem.
        ResourceGroupNotFoundError: If the CLI reports a missing resource group.
        AzureCLIError: For timeouts and any other CLI failure.
    """
    az_path = _resolve_az()

    try:
        completed = subprocess.run(
            [az_path, *args],
            capture_output=True,
            text=True,
            timeout=DEFAULT_TIMEOUT_SECONDS,
            shell=False,
        )
    except FileNotFoundError as exc:  # PATH changed between check and exec.
        raise AzureCLINotInstalledError(
            "Azure CLI ('az') could not be executed. Verify your installation."
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise AzureCLIError(
            f"Azure CLI command timed out after {DEFAULT_TIMEOUT_SECONDS}s: "
            f"az {' '.join(args)}"
        ) from exc

    if completed.returncode != 0:
        _raise_for_cli_error(args, completed.stderr or completed.stdout)

    return completed.stdout


def _raise_for_cli_error(args: list[str], stderr: str) -> None:
    """Translate a non-zero CLI exit into a specific exception type."""
    message = (stderr or "").strip()
    lowered = message.lower()

    auth_markers = (
        "az login",
        "please run 'az login'",
        "no subscription found",
        "not logged in",
        "authentication failed",
        "credentials have expired",
    )
    if any(marker in lowered for marker in auth_markers):
        raise AzureNotLoggedInError(
            "Not logged in to Azure. Run 'az login' (and 'az account set "
            "--subscription <id>' if needed) before analyzing resources."
        )

    not_found_markers = (
        "could not be found",
        "resourcegroupnotfound",
        "was not found",
        "does not exist",
    )
    if any(marker in lowered for marker in not_found_markers):
        raise ResourceGroupNotFoundError(
            message or "The requested resource group could not be found."
        )

    raise AzureCLIError(
        message or f"Azure CLI command failed: az {' '.join(args)}"
    )


def _parse_json(payload: str) -> Any:
    """Parse Azure CLI JSON output, raising a clear error on malformed data."""
    try:
        return json.loads(payload or "[]")
    except json.JSONDecodeError as exc:
        raise AzureCLIError(
            "Failed to parse JSON returned by the Azure CLI."
        ) from exc


def _extract_sku(resource: dict[str, Any]) -> str | None:
    """Best-effort extraction of a human readable SKU from a resource record.

    Azure represents SKU inconsistently across resource types: sometimes as an
    object with ``name``/``tier``, sometimes only present on the nested
    ``properties``. This normalizes those shapes into a single string.
    """
    sku = resource.get("sku")
    if isinstance(sku, dict):
        name = sku.get("name")
        tier = sku.get("tier")
        if name and tier and tier.lower() not in name.lower():
            return f"{name} ({tier})"
        if name:
            return name
        if tier:
            return tier
    elif isinstance(sku, str) and sku:
        return sku

    properties = resource.get("properties")
    if isinstance(properties, dict):
        nested = properties.get("sku")
        if isinstance(nested, dict) and nested.get("name"):
            return nested["name"]

    return None


def list_resource_groups() -> list[dict[str, Any]]:
    """Return all Azure resource groups for the active subscription.

    Returns:
        A list of dicts with ``name``, ``location``, and ``tags`` keys.
    """
    output = _run_az(["group", "list", "-o", "json"])
    groups = _parse_json(output)

    result: list[dict[str, Any]] = []
    for group in groups:
        if not isinstance(group, dict):
            continue
        result.append(
            {
                "name": group.get("name"),
                "location": group.get("location"),
                "tags": group.get("tags") or {},
            }
        )

    result.sort(key=lambda g: (g["name"] or "").lower())
    return result


def list_resources(resource_group: str) -> list[dict[str, Any]]:
    """Return all resources inside the given resource group.

    Args:
        resource_group: Name of the resource group to scan.

    Returns:
        A list of normalized resource dicts containing ``name``, ``type``,
        ``location``, ``sku``, and ``tags``.

    Raises:
        ResourceGroupNotFoundError: If the group does not exist.
        AzureNotLoggedInError / AzureCLINotInstalledError / AzureCLIError:
            For the corresponding CLI failure conditions.
    """
    output = _run_az(
        ["resource", "list", "--resource-group", resource_group, "-o", "json"]
    )
    resources = _parse_json(output)

    normalized: list[dict[str, Any]] = []
    for resource in resources:
        if not isinstance(resource, dict):
            continue
        normalized.append(
            {
                "name": resource.get("name"),
                "type": resource.get("type"),
                "location": resource.get("location"),
                "sku": _extract_sku(resource),
                "size_gb": None,  # filled by enrichment for disks.
                "used_capacity_gb": None,  # filled by enrichment for storage.
                "access_tier": None,  # filled by enrichment for storage.
                "redis_family": None,  # filled by enrichment for redis.
                "redis_capacity": None,  # filled by enrichment for redis.
                "cpu_avg_pct": None,  # filled by enrichment for VMs (14-day avg).
                "cpu_max_pct": None,  # filled by enrichment for VMs (14-day max).
                "power_state": None,  # filled by enrichment for VMs.
                "attached": None,  # filled by enrichment for disks.
                "tags": resource.get("tags") or {},
            }
        )

    # `az resource list` omits per-resource detail (disk size, public IP SKU,
    # storage usage, firewall/gateway/redis tier) needed for accurate pricing,
    # plus the live usage signals (VM CPU, power state, disk attachment) needed
    # for evidence-based idle / right-sizing decisions.
    _enrich_disks(resource_group, normalized)
    _enrich_public_ips(resource_group, normalized)
    _enrich_storage(resource_group, normalized)
    _enrich_firewalls(resource_group, normalized)
    _enrich_app_gateways(resource_group, normalized)
    _enrich_redis(resource_group, normalized)
    _enrich_vms(resource_group, normalized)

    normalized.sort(key=lambda r: ((r["type"] or "").lower(), (r["name"] or "").lower()))
    return normalized


def _enrich_disks(resource_group: str, resources: list[dict[str, Any]]) -> None:
    """Fill in disk size (GB) and exact SKU for managed disks.

    Best-effort: any failure leaves the disks unenriched rather than aborting
    the whole scan.
    """
    has_disks = any(
        (r.get("type") or "").lower() == "microsoft.compute/disks"
        for r in resources
    )
    if not has_disks:
        return

    try:
        output = _run_az(
            ["disk", "list", "--resource-group", resource_group, "-o", "json"]
        )
        disks = _parse_json(output)
    except AzureCLIError:
        return

    by_name = {d.get("name"): d for d in disks if isinstance(d, dict)}
    for resource in resources:
        if (resource.get("type") or "").lower() != "microsoft.compute/disks":
            continue
        detail = by_name.get(resource.get("name"))
        if not detail:
            continue
        resource["size_gb"] = detail.get("diskSizeGb") or detail.get("diskSizeGB")
        sku = detail.get("sku")
        if isinstance(sku, dict) and sku.get("name"):
            resource["sku"] = sku["name"]
        # `managedBy` holds the owning VM id when attached; null/empty => orphan.
        # `diskState` (Unattached/Attached/Reserved) is the authoritative signal
        # when present and is preferred over managedBy.
        disk_state = (detail.get("diskState") or "").lower()
        if disk_state:
            resource["attached"] = disk_state not in ("unattached", "reserved")
        else:
            resource["attached"] = bool(detail.get("managedBy"))


def _enrich_public_ips(resource_group: str, resources: list[dict[str, Any]]) -> None:
    """Fill in the SKU (Standard/Basic) for public IP addresses (best-effort)."""
    has_ips = any(
        (r.get("type") or "").lower() == "microsoft.network/publicipaddresses"
        for r in resources
    )
    if not has_ips:
        return

    try:
        output = _run_az(
            [
                "network",
                "public-ip",
                "list",
                "--resource-group",
                resource_group,
                "-o",
                "json",
            ]
        )
        ips = _parse_json(output)
    except AzureCLIError:
        return

    by_name = {ip.get("name"): ip for ip in ips if isinstance(ip, dict)}
    for resource in resources:
        if (
            resource.get("type") or ""
        ).lower() != "microsoft.network/publicipaddresses":
            continue
        detail = by_name.get(resource.get("name"))
        if not detail:
            continue
        sku = detail.get("sku")
        if isinstance(sku, dict) and sku.get("name"):
            resource["sku"] = sku["name"]


def _storage_used_gb(resource_group: str, account: str) -> float | None:
    """Return a storage account's used capacity in GB via Azure Monitor.

    ``UsedCapacity`` is emitted roughly once per day, so we query a 2-day window
    and take the most recent data point. Best-effort: returns None on any error
    or when no metric data exists yet (new/empty account).
    """
    start = (datetime.now(timezone.utc) - timedelta(days=2)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    try:
        output = _run_az(
            [
                "monitor", "metrics", "list",
                "--resource", account,
                "--resource-group", resource_group,
                "--resource-type", "Microsoft.Storage/storageAccounts",
                "--metric", "UsedCapacity",
                "--aggregation", "Average",
                "--interval", "PT1H",
                "--start-time", start,
                "-o", "json",
            ]
        )
        data = _parse_json(output)
    except AzureCLIError:
        return None

    if not isinstance(data, dict):
        return None
    series = (data.get("value") or [{}])[0].get("timeseries") or [{}]
    points = series[0].get("data") if series else None
    if not points:
        return None
    latest = None
    for point in points:
        if isinstance(point, dict) and point.get("average") is not None:
            latest = point["average"]
    if latest is None:
        return None
    return round(float(latest) / (1024 ** 3), 2)


def _enrich_storage(resource_group: str, resources: list[dict[str, Any]]) -> None:
    """Fill in used capacity (GB) and access tier for storage accounts.

    Storage is usage-based, so its cost can't come from metadata alone; we pull
    the real stored capacity from Azure Monitor. Best-effort per account.
    """
    accounts = [
        r
        for r in resources
        if (r.get("type") or "").lower() == "microsoft.storage/storageaccounts"
    ]
    if not accounts:
        return

    # Access tier (Hot/Cool) affects the per-GB rate; fetch it in one call.
    tier_by_name: dict[str, str] = {}
    try:
        output = _run_az(
            [
                "storage", "account", "list",
                "--resource-group", resource_group,
                "-o", "json",
            ]
        )
        for acct in _parse_json(output):
            if isinstance(acct, dict) and acct.get("name"):
                tier_by_name[acct["name"]] = acct.get("accessTier") or "Hot"
    except AzureCLIError:
        pass

    for resource in accounts:
        name = resource.get("name")
        if not name:
            continue
        resource["access_tier"] = tier_by_name.get(name, "Hot")
        resource["used_capacity_gb"] = _storage_used_gb(resource_group, name)


def _enrich_by_list(
    resource_group: str,
    resources: list[dict[str, Any]],
    type_lower: str,
    az_args: list[str],
    apply: Any,
) -> None:
    """Shared helper: run an ``az ... list`` and apply detail to matching rows.

    ``apply(resource, detail)`` mutates the normalized resource with fields from
    the detailed record. Best-effort: any CLI failure is ignored.
    """
    if not any((r.get("type") or "").lower() == type_lower for r in resources):
        return
    try:
        output = _run_az([*az_args, "--resource-group", resource_group, "-o", "json"])
        details = _parse_json(output)
    except AzureCLIError:
        return
    by_name = {d.get("name"): d for d in details if isinstance(d, dict)}
    for resource in resources:
        if (resource.get("type") or "").lower() != type_lower:
            continue
        detail = by_name.get(resource.get("name"))
        if detail:
            apply(resource, detail)


def _enrich_firewalls(resource_group: str, resources: list[dict[str, Any]]) -> None:
    """Capture the tier (Basic/Standard/Premium) for Azure Firewalls."""

    def apply(resource: dict[str, Any], detail: dict[str, Any]) -> None:
        sku = detail.get("sku")
        if isinstance(sku, dict) and sku.get("tier"):
            resource["sku"] = sku["tier"]

    _enrich_by_list(
        resource_group,
        resources,
        "microsoft.network/azurefirewalls",
        ["network", "firewall", "list"],
        apply,
    )


def _enrich_app_gateways(
    resource_group: str, resources: list[dict[str, Any]]
) -> None:
    """Capture the SKU tier (Standard_v2/WAF_v2/Basic_v2) for App Gateways."""

    def apply(resource: dict[str, Any], detail: dict[str, Any]) -> None:
        sku = detail.get("sku")
        if isinstance(sku, dict):
            resource["sku"] = sku.get("name") or sku.get("tier") or resource.get("sku")

    _enrich_by_list(
        resource_group,
        resources,
        "microsoft.network/applicationgateways",
        ["network", "application-gateway", "list"],
        apply,
    )


def _enrich_redis(resource_group: str, resources: list[dict[str, Any]]) -> None:
    """Capture tier + family + capacity for Azure Cache for Redis instances."""

    def apply(resource: dict[str, Any], detail: dict[str, Any]) -> None:
        sku = detail.get("sku")
        if isinstance(sku, dict):
            resource["sku"] = sku.get("name") or resource.get("sku")
            resource["redis_family"] = sku.get("family")
            resource["redis_capacity"] = sku.get("capacity")

    _enrich_by_list(
        resource_group,
        resources,
        "microsoft.cache/redis",
        ["redis", "list"],
        apply,
    )


def _vm_cpu(resource_id: str) -> tuple[float | None, float | None]:
    """Return (avg, max) "Percentage CPU" over the last 14 days for a VM.

    The average is the mean of hourly averages and the max is the peak hourly
    maximum, giving a robust idle / right-sizing signal. Best-effort: returns
    (None, None) when metrics are unavailable.
    """
    start = (datetime.now(timezone.utc) - timedelta(days=14)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    try:
        output = _run_az(
            [
                "monitor", "metrics", "list",
                "--resource", resource_id,
                "--metric", "Percentage CPU",
                "--aggregation", "Average", "Maximum",
                "--interval", "PT1H",
                "--start-time", start,
                "-o", "json",
            ]
        )
        data = _parse_json(output)
    except AzureCLIError:
        return None, None

    if not isinstance(data, dict):
        return None, None
    series = (data.get("value") or [{}])[0].get("timeseries") or [{}]
    points = (series[0].get("data") if series else None) or []

    avgs = [p["average"] for p in points if isinstance(p, dict) and p.get("average") is not None]
    maxs = [p["maximum"] for p in points if isinstance(p, dict) and p.get("maximum") is not None]
    avg = round(sum(avgs) / len(avgs), 1) if avgs else None
    mx = round(max(maxs), 1) if maxs else None
    return avg, mx


def _enrich_vms(resource_group: str, resources: list[dict[str, Any]]) -> None:
    """Fill in power state + 14-day CPU utilization for virtual machines.

    Power state and the VM resource id come from a single ``az vm list -d``
    call; CPU then needs one metrics call per VM. Best-effort throughout.
    """
    vms = [
        r
        for r in resources
        if (r.get("type") or "").lower() == "microsoft.compute/virtualmachines"
    ]
    if not vms:
        return

    id_by_name: dict[str, str] = {}
    try:
        output = _run_az(
            ["vm", "list", "-d", "--resource-group", resource_group, "-o", "json"]
        )
        for vm in _parse_json(output):
            if not isinstance(vm, dict) or not vm.get("name"):
                continue
            name = vm["name"]
            if vm.get("id"):
                id_by_name[name] = vm["id"]
            for resource in vms:
                if resource.get("name") == name:
                    # e.g. "VM running", "VM deallocated", "VM stopped".
                    resource["power_state"] = vm.get("powerState")
    except AzureCLIError:
        pass

    for resource in vms:
        vm_id = id_by_name.get(resource.get("name"))
        if not vm_id:
            continue
        avg, mx = _vm_cpu(vm_id)
        resource["cpu_avg_pct"] = avg
        resource["cpu_max_pct"] = mx


def _name_from_id(resource_id: str) -> str | None:
    """Extract the trailing resource name from an ARM resource id."""
    if not resource_id:
        return None
    return resource_id.rstrip("/").rsplit("/", 1)[-1] or None


def list_advisor_cost_recommendations(resource_group: str) -> list[dict[str, Any]]:
    """Return Azure Advisor *cost* recommendations scoped to a resource group.

    Advisor produces Microsoft's own optimization guidance (often with an
    official savings amount and a target SKU), giving an authoritative
    ground-truth signal alongside the AI analysis. Best-effort: returns an
    empty list if Advisor has no data or the CLI call fails.
    """
    try:
        output = _run_az(
            ["advisor", "recommendation", "list", "--category", "Cost", "-o", "json"]
        )
        recs = _parse_json(output)
    except AzureCLIError:
        return []

    if not isinstance(recs, list):
        return []

    rg_marker = f"/resourcegroups/{resource_group.lower()}/"
    results: list[dict[str, Any]] = []
    for rec in recs:
        if not isinstance(rec, dict):
            continue
        resource_id = str(
            (rec.get("resourceMetadata") or {}).get("resourceId")
            or rec.get("id")
            or ""
        )
        if rg_marker not in resource_id.lower():
            continue

        short = rec.get("shortDescription") or {}
        ext = rec.get("extendedProperties") or {}

        # Advisor exposes savings under several keys depending on the rec type;
        # prefer the monthly figure, otherwise derive it from the annual one.
        savings: float | None = None
        for key in ("savingsAmount", "monthlySavingsAmount"):
            if ext.get(key) not in (None, ""):
                try:
                    savings = round(float(ext[key]), 2)
                    break
                except (ValueError, TypeError):
                    pass
        if savings is None and ext.get("annualSavingsAmount") not in (None, ""):
            try:
                savings = round(float(ext["annualSavingsAmount"]) / 12.0, 2)
            except (ValueError, TypeError):
                savings = None

        results.append(
            {
                "resource_name": rec.get("impactedValue")
                or _name_from_id(resource_id)
                or "N/A",
                "impacted_field": rec.get("impactedField"),
                "problem": short.get("problem") or "",
                "solution": short.get("solution") or "",
                "recommended_sku": str(
                    ext.get("targetSku") or ext.get("recommendedSku") or ""
                ).strip(),
                "savings_usd": savings,
                "currency": str(ext.get("savingsCurrency") or "USD"),
                "impact": str(rec.get("impact") or "").lower() or "medium",
            }
        )

    return results
