"""Real Azure pricing via the public Azure Retail Prices API.

The AI, on its own, *guesses* dollar amounts, so repeated runs produce slightly
different savings. This module grounds the numbers in reality by fetching actual
retail prices from Azure's public pricing API (no auth needed):

    https://prices.azure.com/api/retail/prices

Deterministic monthly costs are computed for the resource types whose cost can
be derived purely from metadata (region + SKU [+ size]):

    * Virtual Machines        -> on-demand hourly rate x 730
    * Managed Disks           -> per-tier flat monthly rate (size -> tier)
    * Public IP Addresses     -> hourly rate x 730
    * Virtual Networks        -> free (0.0)

Usage-based services (Storage accounts, Backups, Monitor alerts, Data
Collection Rules, etc.) cannot be costed from metadata alone -- their price
depends on stored GB, ingestion volume, protected instances, etc. Those are
returned as ``None`` (unpriced) and handled qualitatively by the AI. Use the
Azure Cost Management API for actuals on those.

Results are cached in-memory and deterministic for a given input -> stable
numbers across re-runs.
"""

from __future__ import annotations

import json
import re
import urllib.parse
import urllib.request
from typing import Any

RETAIL_PRICES_URL = "https://prices.azure.com/api/retail/prices"

# Azure bills compute/IP hourly; 730 hours/month is Azure's standard convention.
HOURS_PER_MONTH = 730

_REQUEST_TIMEOUT = 20

# Cache keyed by a tuple describing the lookup -> monthly USD (or None).
_cache: dict[tuple, float | None] = {}

# Managed-disk tier sizes (GiB). A disk is billed at the smallest tier whose
# capacity is >= the provisioned size. Premium SSD = P, Standard SSD = E,
# Standard HDD = S.
_DISK_TIERS: dict[str, list[tuple[str, int]]] = {
    "P": [
        ("P1", 4), ("P2", 8), ("P3", 16), ("P4", 32), ("P6", 64),
        ("P10", 128), ("P15", 256), ("P20", 512), ("P30", 1024),
        ("P40", 2048), ("P50", 4096), ("P60", 8192), ("P70", 16384),
        ("P80", 32767),
    ],
    "E": [
        ("E1", 4), ("E2", 8), ("E3", 16), ("E4", 32), ("E6", 64),
        ("E10", 128), ("E15", 256), ("E20", 512), ("E30", 1024),
        ("E40", 2048), ("E50", 4096), ("E60", 8192), ("E70", 16384),
        ("E80", 32767),
    ],
    "S": [
        ("S4", 32), ("S6", 64), ("S10", 128), ("S15", 256), ("S20", 512),
        ("S30", 1024), ("S40", 2048), ("S50", 4096), ("S60", 8192),
        ("S70", 16384), ("S80", 32767),
    ],
}

# Resource types we know to be free (no charge for the resource itself).
_FREE_TYPES = {
    "microsoft.network/virtualnetworks",
    "microsoft.network/networksecuritygroups",
    "microsoft.network/routetables",
    "microsoft.network/privatednszones",
    "microsoft.network/networkinterfaces",
    "microsoft.managedidentity/userassignedidentities",
    "microsoft.insights/datacollectionrules",
}

# Data-driven registry: ARM resource type -> Azure Retail "serviceName".
# Any SKU-priced (compute-style) service can be added here as a single line and
# the generic engine below will price it -- no bespoke code per type. This is
# what makes pricing dynamic across whatever resources a scan turns up rather
# than hardcoded to a handful.
_SERVICE_MAP: dict[str, str] = {
    "microsoft.dbformysql/flexibleservers": "Azure Database for MySQL",
    "microsoft.dbformysql/servers": "Azure Database for MySQL",
    "microsoft.dbformariadb/servers": "Azure Database for MariaDB",
    "microsoft.web/serverfarms": "Azure App Service",
    "microsoft.apimanagement/service": "API Management",
    "microsoft.network/vpngateways": "VPN Gateway",
    "microsoft.network/virtualnetworkgateways": "VPN Gateway",
}


def _query(filter_str: str) -> dict[str, Any]:
    """Call the Retail Prices API with an OData $filter and return parsed JSON."""
    params = urllib.parse.urlencode(
        {"$filter": filter_str, "currencyCode": "USD"}
    )
    url = f"{RETAIL_PRICES_URL}?{params}"
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=_REQUEST_TIMEOUT) as response:
        return json.loads(response.read().decode("utf-8"))


def get_vm_monthly_cost(region: str, sku: str) -> float | None:
    """Return the on-demand monthly USD cost for a VM size in a region."""
    key = ("vm", region, sku)
    if key in _cache:
        return _cache[key]

    result: float | None = None
    try:
        filter_str = (
            "serviceName eq 'Virtual Machines' "
            f"and armRegionName eq '{region}' "
            f"and armSkuName eq '{sku}' "
            "and priceType eq 'Consumption'"
        )
        data = _query(filter_str)

        best: float | None = None
        for item in data.get("Items", []):
            meter = item.get("meterName") or ""
            product = item.get("productName") or ""
            if "Spot" in meter or "Low Priority" in meter:
                continue
            if "Windows" in product:
                continue
            if item.get("unitOfMeasure") != "1 Hour":
                continue
            price = item.get("retailPrice")
            if isinstance(price, (int, float)) and price > 0:
                if best is None or price < best:
                    best = float(price)

        if best is not None:
            result = round(best * HOURS_PER_MONTH, 2)
    except Exception:  # noqa: BLE001 - pricing is best-effort.
        result = None

    _cache[key] = result
    return result


def _disk_tier_for(disk_sku: str, size_gb: float) -> str | None:
    """Map a disk SKU + size to its Azure tier name (e.g. 'P10')."""
    sku_lower = (disk_sku or "").lower()
    if sku_lower.startswith("premium"):
        family = "P"
    elif sku_lower.startswith("standardssd"):
        family = "E"
    elif sku_lower.startswith("standard"):
        family = "S"
    else:
        return None

    for tier_name, tier_size in _DISK_TIERS[family]:
        if size_gb <= tier_size:
            return tier_name
    return None


def get_disk_monthly_cost(
    region: str, disk_sku: str, size_gb: float | None
) -> float | None:
    """Return the flat monthly USD cost for a managed disk."""
    if not size_gb:
        return None

    tier = _disk_tier_for(disk_sku, float(size_gb))
    if tier is None:
        return None

    redundancy = "ZRS" if "zrs" in (disk_sku or "").lower() else "LRS"
    sku_name = f"{tier} {redundancy}"

    key = ("disk", region, sku_name)
    if key in _cache:
        return _cache[key]

    result: float | None = None
    try:
        filter_str = (
            "serviceName eq 'Storage' "
            f"and armRegionName eq '{region}' "
            f"and skuName eq '{sku_name}' "
            "and priceType eq 'Consumption'"
        )
        data = _query(filter_str)
        for item in data.get("Items", []):
            product = item.get("productName") or ""
            if "Managed Disks" not in product:
                continue
            if item.get("unitOfMeasure") not in ("1/Month", "1 /Month", "1 Month"):
                continue
            price = item.get("retailPrice")
            if isinstance(price, (int, float)) and price > 0:
                result = round(float(price), 2)
                break
    except Exception:  # noqa: BLE001
        result = None

    _cache[key] = result
    return result


def get_public_ip_monthly_cost(region: str, sku: str | None) -> float | None:
    """Return the monthly USD cost for a static public IP address."""
    tier = "Standard" if (sku or "Standard").lower() == "standard" else "Basic"
    key = ("pip", region, tier)
    if key in _cache:
        return _cache[key]

    result: float | None = None
    try:
        filter_str = (
            "serviceName eq 'Virtual Network' "
            f"and armRegionName eq '{region}' "
            "and productName eq 'IP Addresses' "
            "and priceType eq 'Consumption'"
        )
        data = _query(filter_str)
        best: float | None = None
        for item in data.get("Items", []):
            meter = item.get("meterName") or ""
            if tier not in meter or "Static" not in meter or "IPv4" not in meter:
                continue
            if item.get("unitOfMeasure") != "1 Hour":
                continue
            price = item.get("retailPrice")
            if isinstance(price, (int, float)) and price > 0:
                if best is None or price < best:
                    best = float(price)
        if best is not None:
            result = round(best * HOURS_PER_MONTH, 2)
    except Exception:  # noqa: BLE001
        result = None

    _cache[key] = result
    return result


def _parse_pg_sku(sku_string: str) -> tuple[str | None, int, str | None, str]:
    """Parse a PostgreSQL flexible-server SKU string.

    Input looks like ``"Standard_D4ds_v5 (GeneralPurpose)"``. Returns a tuple
    of ``(series_token, vcores, burstable_sku, tier_words)`` used to match the
    Retail Prices API. ``series_token`` is lower-case (e.g. "ddsv5"); for
    burstable sizes it is the literal "burstable" and ``burstable_sku`` carries
    the size (e.g. "b2ms").
    """
    text = sku_string or ""
    tier_words = ""
    if "(" in text and ")" in text:
        tier = text[text.index("(") + 1 : text.index(")")].strip().lower()
        text = text[: text.index("(")].strip()
        if "general" in tier:
            tier_words = "general purpose"
        elif "memory" in tier:
            tier_words = "memory optimized"
        elif "burst" in tier:
            tier_words = "burstable"

    size_token = text.replace("Standard_", "").strip()
    match = re.match(r"^([A-Za-z]+)(\d+)([A-Za-z]*)_?[vV]?(\d+)?$", size_token)
    if not match:
        return None, 0, None, tier_words

    family, num, suffix, version = match.groups()
    vcores = int(num)
    if family.upper().startswith("B"):
        return "burstable", vcores, size_token.lower(), tier_words or "burstable"

    series = f"{family}{suffix}v{version}" if version else f"{family}{suffix}"
    return series.lower(), vcores, None, tier_words


def get_postgresql_monthly_cost(region: str, sku_string: str) -> float | None:
    """Return the monthly USD *compute* cost for a PostgreSQL flexible server.

    Storage/backup are billed separately by usage and are not included here.
    """
    series, vcores, burst_sku, tier_words = _parse_pg_sku(sku_string)
    if series is None:
        return None

    key = ("postgres", region, series, vcores, burst_sku)
    if key in _cache:
        return _cache[key]

    result: float | None = None
    try:
        data = _query(
            "serviceName eq 'Azure Database for PostgreSQL' "
            f"and armRegionName eq '{region}' "
            "and priceType eq 'Consumption'"
        )
        best: float | None = None
        for item in data.get("Items", []):
            product = item.get("productName") or ""
            product_l = product.lower()
            sku = (item.get("skuName") or "").lower()
            meter = (item.get("meterName") or "").lower()
            if item.get("unitOfMeasure") != "1 Hour" or "vcore" not in meter:
                continue
            if "Series Compute" not in product:
                continue
            if tier_words and tier_words not in product_l:
                continue
            if series == "burstable":
                if sku != burst_sku:
                    continue
            else:
                if series not in product_l or sku != f"{vcores} vcore":
                    continue
            price = item.get("retailPrice")
            if isinstance(price, (int, float)) and price > 0:
                if best is None or price < best:
                    best = float(price)
        if best is not None:
            result = round(best * HOURS_PER_MONTH, 2)
    except Exception:  # noqa: BLE001
        result = None

    _cache[key] = result
    return result


def _sku_token(sku: str) -> str:
    """Reduce a SKU string to a comparable size token (e.g. 'Standard_D4s_v3
    (GeneralPurpose)' -> 'd4s_v3')."""
    text = (sku or "").strip()
    if "(" in text:
        text = text[: text.index("(")].strip()
    text = text.replace("Standard_", "").replace("standard_", "")
    return text.split()[0].lower() if text.split() else ""


def get_generic_monthly_cost(
    service_name: str, region: str, sku: str
) -> float | None:
    """Best-effort monthly cost for any SKU-priced service via the Retail API.

    Queries the given Retail ``serviceName`` for the region and finds the
    cheapest consumption meter whose SKU/meter matches the resource's SKU,
    preferring hourly rates (x730) and falling back to monthly meters. Returns
    None when nothing plausible matches.
    """
    token = _sku_token(sku)
    # A specific, reliable SKU contains a digit (D2s_v3, P1v3, C1, ...). A bare
    # tier word like "Standard"/"Premium" matches too many meters and yields a
    # wrong number, so we refuse to guess and let the caller mark it usage-based.
    if not token or not any(ch.isdigit() for ch in token):
        return None

    key = ("generic", service_name, region, token)
    if key in _cache:
        return _cache[key]

    result: float | None = None
    try:
        data = _query(
            f"serviceName eq '{service_name}' "
            f"and armRegionName eq '{region}' "
            "and priceType eq 'Consumption'"
        )
        best_hourly: float | None = None
        best_monthly: float | None = None
        for item in data.get("Items", []):
            arm_sku = (item.get("armSkuName") or "").lower()
            sku_name = (item.get("skuName") or "").lower()
            meter = (item.get("meterName") or "").lower()
            haystack = f"{arm_sku} {sku_name} {meter}"
            if token not in haystack:
                continue
            if "spot" in meter or "low priority" in meter:
                continue
            price = item.get("retailPrice")
            if not isinstance(price, (int, float)) or price <= 0:
                continue
            unit = item.get("unitOfMeasure") or ""
            if unit == "1 Hour":
                best_hourly = price if best_hourly is None else min(best_hourly, price)
            elif "Month" in unit:
                best_monthly = (
                    price if best_monthly is None else min(best_monthly, price)
                )

        if best_hourly is not None:
            result = round(best_hourly * HOURS_PER_MONTH, 2)
        elif best_monthly is not None:
            result = round(best_monthly, 2)
    except Exception:  # noqa: BLE001
        result = None

    _cache[key] = result
    return result


_STORAGE_REDUNDANCY = {
    "lrs": "LRS",
    "zrs": "ZRS",
    "grs": "GRS",
    "ragrs": "RA-GRS",
    "gzrs": "GZRS",
    "ragzrs": "RA-GZRS",
}


def get_storage_monthly_cost(
    region: str,
    sku_string: str,
    used_gb: float | None,
    access_tier: str = "Hot",
) -> float | None:
    """Estimate a storage account's monthly cost from actual used capacity.

    Storage is usage-based, so we need the real stored GB (from Azure Monitor's
    ``UsedCapacity`` metric, supplied via ``used_gb``) and multiply by the
    region's per-GB "Data Stored" retail rate. Returns None when usage is
    unknown (e.g. a brand-new/empty account with no metric data yet).
    """
    if used_gb is None:
        return None
    if used_gb <= 0:
        return 0.0

    raw = (sku_string or "").lower().replace("standard_", "").replace("premium_", "")
    redundancy = _STORAGE_REDUNDANCY.get(raw, "LRS")
    tier = access_tier if access_tier in ("Hot", "Cool", "Cold") else "Hot"
    meter_name = f"{tier} {redundancy} Data Stored"

    key = ("storage", region, meter_name)
    rate = _cache.get(key)
    if rate is None and key not in _cache:
        rate = None
        try:
            data = _query(
                "serviceName eq 'Storage' "
                f"and armRegionName eq '{region}' "
                f"and meterName eq '{meter_name}' "
                "and priceType eq 'Consumption'"
            )
            for item in data.get("Items", []):
                if "General Block Blob v2" not in (item.get("productName") or ""):
                    continue
                if "GB/Month" not in (item.get("unitOfMeasure") or ""):
                    continue
                price = item.get("retailPrice")
                if isinstance(price, (int, float)) and price > 0:
                    rate = float(price)
                    break
        except Exception:  # noqa: BLE001
            rate = None
        _cache[key] = rate

    if rate is None:
        return None
    return round(rate * float(used_gb), 2)


def get_arm_sku_monthly_cost(region: str, sku: str) -> float | None:
    """Generic, map-free pricing by matching the SKU as an ``armSkuName``.

    Many Azure services tag their meters with ``armSkuName`` equal to the
    resource's SKU (VMs, several PaaS compute tiers, ...). Querying that field
    across *all* services lets us price arbitrary resources without a per-type
    mapping. Picks the cheapest on-demand hourly meter (x730), else a monthly
    meter. Returns None when nothing matches (usage-based / not SKU-priced).
    """
    token = (sku or "").strip()
    if "(" in token:
        token = token[: token.index("(")].strip()
    # Require a specific SKU (with a digit); a bare tier word matches too many
    # unrelated meters and produces misleading numbers.
    if not token or not any(ch.isdigit() for ch in token):
        return None

    key = ("armsku", region, token)
    if key in _cache:
        return _cache[key]

    result: float | None = None
    try:
        data = _query(
            f"armRegionName eq '{region}' "
            f"and armSkuName eq '{token}' "
            "and priceType eq 'Consumption'"
        )
        best_hourly: float | None = None
        best_monthly: float | None = None
        for item in data.get("Items", []):
            meter = (item.get("meterName") or "").lower()
            product = (item.get("productName") or "").lower()
            if "spot" in meter or "low priority" in meter or "windows" in product:
                continue
            price = item.get("retailPrice")
            if not isinstance(price, (int, float)) or price <= 0:
                continue
            unit = item.get("unitOfMeasure") or ""
            if unit == "1 Hour":
                best_hourly = price if best_hourly is None else min(best_hourly, price)
            elif "Month" in unit:
                best_monthly = (
                    price if best_monthly is None else min(best_monthly, price)
                )
        if best_hourly is not None:
            result = round(best_hourly * HOURS_PER_MONTH, 2)
        elif best_monthly is not None:
            result = round(best_monthly, 2)
    except Exception:  # noqa: BLE001
        result = None

    _cache[key] = result
    return result


def get_firewall_monthly_cost(region: str, sku: str | None) -> float | None:
    """Fixed monthly deployment cost for an Azure Firewall (data extra)."""
    s = (sku or "Standard").lower()
    tier = "Basic" if "basic" in s else "Premium" if "premium" in s else "Standard"
    key = ("firewall", region, tier)
    if key in _cache:
        return _cache[key]
    result: float | None = None
    try:
        data = _query(
            "serviceName eq 'Azure Firewall' "
            f"and armRegionName eq '{region}' "
            f"and skuName eq '{tier}' "
            f"and meterName eq '{tier} Deployment' "
            "and priceType eq 'Consumption'"
        )
        for item in data.get("Items", []):
            if item.get("unitOfMeasure") != "1 Hour":
                continue
            price = item.get("retailPrice")
            if isinstance(price, (int, float)) and price > 0:
                result = round(price * HOURS_PER_MONTH, 2)
                break
    except Exception:  # noqa: BLE001
        result = None
    _cache[key] = result
    return result


def get_app_gateway_monthly_cost(region: str, sku: str | None) -> float | None:
    """Fixed monthly gateway cost for an Application Gateway v2 (capacity extra)."""
    s = (sku or "").lower()
    if "waf" in s:
        product = "Application Gateway WAF v2"
    elif "basic" in s:
        product = "Application Gateway Basic v2"
    elif "standard" in s or "v2" in s:
        product = "Application Gateway Standard v2"
    else:
        return None
    key = ("appgw", region, product)
    if key in _cache:
        return _cache[key]
    result: float | None = None
    try:
        data = _query(
            "serviceName eq 'Application Gateway' "
            f"and armRegionName eq '{region}' "
            f"and productName eq '{product}' "
            "and priceType eq 'Consumption'"
        )
        for item in data.get("Items", []):
            if "Fixed Cost" not in (item.get("meterName") or ""):
                continue
            price = item.get("retailPrice")
            if isinstance(price, (int, float)) and price > 0:
                result = round(price * HOURS_PER_MONTH, 2)
                break
    except Exception:  # noqa: BLE001
        result = None
    _cache[key] = result
    return result


def get_container_registry_monthly_cost(
    region: str, sku: str | None
) -> float | None:
    """Flat monthly cost for an Azure Container Registry (per-day x ~30.4)."""
    s = (sku or "").lower()
    tier = (
        "Premium" if "premium" in s
        else "Standard" if "standard" in s
        else "Basic" if "basic" in s
        else None
    )
    if tier is None:
        return None
    key = ("acr", region, tier)
    if key in _cache:
        return _cache[key]
    result: float | None = None
    try:
        data = _query(
            "serviceName eq 'Container Registry' "
            f"and armRegionName eq '{region}' "
            f"and skuName eq '{tier}' "
            f"and meterName eq '{tier} Registry Unit' "
            "and priceType eq 'Consumption'"
        )
        for item in data.get("Items", []):
            if "Day" not in (item.get("unitOfMeasure") or ""):
                continue
            price = item.get("retailPrice")
            if isinstance(price, (int, float)) and price > 0:
                result = round(price * HOURS_PER_MONTH / 24, 2)
                break
    except Exception:  # noqa: BLE001
        result = None
    _cache[key] = result
    return result


def get_redis_monthly_cost(
    region: str,
    tier: str | None,
    family: str | None,
    capacity: Any | None,
) -> float | None:
    """Monthly cost for an Azure Cache for Redis instance (Basic/Standard/Premium)."""
    if not family or capacity is None:
        return None
    s = (tier or "").lower()
    tier_name = (
        "Premium" if "premium" in s
        else "Basic" if "basic" in s
        else "Standard"
    )
    sku_token = f"{family}{capacity}"
    product = f"Azure Redis Cache {tier_name}"
    key = ("redis", region, product, sku_token)
    if key in _cache:
        return _cache[key]
    result: float | None = None
    try:
        data = _query(
            "serviceName eq 'Redis Cache' "
            f"and armRegionName eq '{region}' "
            f"and productName eq '{product}' "
            f"and meterName eq '{sku_token} Cache' "
            "and priceType eq 'Consumption'"
        )
        for item in data.get("Items", []):
            if item.get("unitOfMeasure") != "1 Hour":
                continue
            price = item.get("retailPrice")
            if isinstance(price, (int, float)) and price > 0:
                result = round(price * HOURS_PER_MONTH, 2)
                break
    except Exception:  # noqa: BLE001
        result = None
    _cache[key] = result
    return result


def get_resource_monthly_cost(resource: dict[str, Any]) -> float | None:
    """Return the monthly USD cost for a single resource.

    Prices are fetched live from the Azure Retail Prices API at analysis time,
    so whatever resources a scan turns up are costed against current rates --
    specialized handlers for the types that need them, then a data-driven
    generic engine for everything in ``_SERVICE_MAP``. Returns None for
    resources whose cost can't be derived from metadata (usage-based services
    like storage/backup) so the caller treats them as "unpriced".
    """
    rtype = (resource.get("type") or "").lower()
    region = resource.get("location")
    sku = resource.get("sku")

    if rtype in _FREE_TYPES:
        return 0.0

    if not region:
        return None

    region = str(region)

    # Specialized handlers (need bespoke logic the generic engine can't infer).
    if rtype == "microsoft.compute/virtualmachines" and sku:
        return get_vm_monthly_cost(region, str(sku))

    if rtype == "microsoft.compute/disks" and sku:
        return get_disk_monthly_cost(region, str(sku), resource.get("size_gb"))

    if rtype == "microsoft.network/publicipaddresses":
        return get_public_ip_monthly_cost(region, sku)

    if rtype == "microsoft.dbforpostgresql/flexibleservers" and sku:
        return get_postgresql_monthly_cost(region, str(sku))

    if rtype == "microsoft.storage/storageaccounts":
        return get_storage_monthly_cost(
            region,
            str(sku or ""),
            resource.get("used_capacity_gb"),
            str(resource.get("access_tier") or "Hot"),
        )

    if rtype == "microsoft.network/azurefirewalls":
        return get_firewall_monthly_cost(region, sku)

    if rtype == "microsoft.network/applicationgateways":
        return get_app_gateway_monthly_cost(region, sku)

    if rtype == "microsoft.containerregistry/registries":
        return get_container_registry_monthly_cost(region, sku)

    if rtype == "microsoft.cache/redis":
        return get_redis_monthly_cost(
            region, sku, resource.get("redis_family"), resource.get("redis_capacity")
        )

    # Data-driven generic pricing for any other SKU-priced service.
    service_name = _SERVICE_MAP.get(rtype)
    if service_name and sku:
        cost = get_generic_monthly_cost(service_name, region, str(sku))
        if cost is not None:
            return cost

    # Last resort: map-free generic match by armSkuName across all services, so
    # arbitrary SKU-priced resources still get a real number with no hardcoding.
    if sku:
        return get_arm_sku_monthly_cost(region, str(sku))

    return None


def recommended_cost(
    resource: dict[str, Any], recommended_sku: str
) -> float | None:
    """Price a resource as if it used ``recommended_sku`` (the resize target).

    Lets the caller compute savings as ``current_cost - recommended_cost`` for
    any priceable type, not just VMs.
    """
    if not recommended_sku:
        return None

    rtype = (resource.get("type") or "").lower()
    new_sku = recommended_sku.strip()

    # PostgreSQL prices depend on the tier, which the AI's bare size often omits;
    # carry the current tier over so the lookup still matches.
    if rtype == "microsoft.dbforpostgresql/flexibleservers" and "(" not in new_sku:
        current = resource.get("sku") or ""
        if "(" in current:
            new_sku = f"{new_sku} {current[current.index('('):]}"

    clone = dict(resource)
    clone["sku"] = new_sku
    return get_resource_monthly_cost(clone)


def price_resources(resources: list[dict[str, Any]]) -> dict[str, float]:
    """Return {resource_name: real monthly USD} for all priceable resources.

    Resources that can't be priced from metadata are omitted.
    """
    prices: dict[str, float] = {}
    for resource in resources:
        name = resource.get("name")
        if not name:
            continue
        cost = get_resource_monthly_cost(resource)
        if cost is not None:
            prices[str(name)] = cost
    return prices
