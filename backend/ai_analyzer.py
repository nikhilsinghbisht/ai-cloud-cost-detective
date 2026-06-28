"""AI-powered cost analysis for Azure resources.

This module takes the normalized resource list produced by ``azure_scanner`` and
asks a local Ollama model to reason about cost: over-provisioning, idle/unused
resources, misconfigurations, wrong pricing tiers, and general optimization
opportunities. It returns a structured analysis (summary, issues with severity,
estimated savings, and actionable Azure CLI fix commands).

This covers step (5) of the request flow: the backend enriching raw resource
data with an AI-generated cost assessment.

Configuration (via environment / .env):
    OLLAMA_MODEL    Name of the Ollama model to use (default: "llama3.1").
    OLLAMA_HOST     Base URL of the Ollama server
                    (default: "http://localhost:11434"; use "https://ollama.com"
                    for Ollama Cloud).
    OLLAMA_API_KEY  Optional API key. When set, it is sent as a Bearer token,
                    enabling Ollama Cloud (GPU-backed) instead of a local server.

The same key can be supplied via OPENAI_API_KEY for convenience; OLLAMA_API_KEY
takes precedence if both are present.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
from typing import Any

import azure_scanner
import pricing

try:
    import ollama
except ImportError:  # pragma: no cover - surfaced clearly at call time.
    ollama = None  # type: ignore[assignment]


DEFAULT_MODEL = "llama3.1"
DEFAULT_HOST = "http://localhost:11434"
CLOUD_HOST = "https://ollama.com"

# Allowed severities; anything the model returns is coerced into this set.
_VALID_SEVERITIES = {"high", "medium", "low"}

# Guard against unbounded prompts when a group has a huge number of resources.
_MAX_RESOURCES_IN_PROMPT = 200

# In-memory cache of analyses keyed by a fingerprint of the resource group's
# resources. The cloud LLM isn't perfectly deterministic, so without this the
# issues/savings would drift between runs of an *unchanged* resource group.
# Caching guarantees identical results until the resources actually change.
_analysis_cache: dict[str, dict[str, Any]] = {}


def _cpu_bucket(value: Any) -> int | None:
    """Coarsen a CPU percentage into a stable bucket for fingerprinting.

    Raw 14-day CPU averages wobble slightly between runs; bucketing keeps the
    cache (and therefore the result set) stable until utilization meaningfully
    changes, while still busting it when a VM crosses an idle/busy threshold.
    """
    if value is None:
        return None
    try:
        v = float(value)
    except (ValueError, TypeError):
        return None
    if v < 5:
        return 0
    if v < 20:
        return 1
    if v < 50:
        return 2
    return 3


def _fingerprint(resource_group: str, resources: list[dict[str, Any]]) -> str:
    """Stable hash of the resources that affect the analysis result."""
    signature = [
        (
            r.get("name"),
            r.get("type"),
            r.get("sku"),
            r.get("size_gb"),
            r.get("used_capacity_gb"),
            r.get("power_state"),
            r.get("attached"),
            _cpu_bucket(r.get("cpu_avg_pct")),
            _cpu_bucket(r.get("cpu_max_pct")),
        )
        for r in resources
    ]
    signature.sort(key=lambda t: (str(t[0]), str(t[1])))
    payload = json.dumps([resource_group, signature], default=str, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class AIAnalysisError(Exception):
    """Raised when the AI analysis cannot be produced.

    Attributes:
        message: Human readable description of the failure.
        status_code: Suggested HTTP status code for the API layer.
    """

    status_code = 502

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


# Actions the model may recommend. Savings are derived deterministically in
# code from these, NOT from numbers the model invents (which drift run-to-run).
_VALID_ACTIONS = {"delete", "resize", "downgrade", "deallocate", "investigate", "none"}

# Models phrase the same action many ways; map the common variants onto our
# canonical actions so a real recommendation isn't silently downgraded to
# "investigate" (which produces no fix command).
_ACTION_SYNONYMS = {
    "delete": "delete",
    "remove": "delete",
    "deprovision": "delete",
    "decommission": "delete",
    "cleanup": "delete",
    "clean-up": "delete",
    "clean up": "delete",
    "purge": "delete",
    "resize": "resize",
    "rightsize": "downgrade",
    "right-size": "downgrade",
    "right size": "downgrade",
    "resize-down": "downgrade",
    "scale-down": "downgrade",
    "scale down": "downgrade",
    "scaledown": "downgrade",
    "downscale": "downgrade",
    "downsize": "downgrade",
    "reduce": "downgrade",
    "lower-tier": "downgrade",
    "downgrade": "downgrade",
    "deallocate": "deallocate",
    "stop": "deallocate",
    "shutdown": "deallocate",
    "shut-down": "deallocate",
    "power-off": "deallocate",
    "poweroff": "deallocate",
    "investigate": "investigate",
    "review": "investigate",
    "monitor": "investigate",
    "audit": "investigate",
    "none": "none",
    "keep": "none",
}


def _normalize_action(raw: Any) -> str:
    """Map a free-form action string onto a canonical action."""
    value = str(raw or "").strip().lower()
    if value in _ACTION_SYNONYMS:
        return _ACTION_SYNONYMS[value]
    if value in _VALID_ACTIONS:
        return value
    # Best-effort keyword scan (e.g. "resize to a smaller SKU").
    for keyword, action in _ACTION_SYNONYMS.items():
        if keyword in value:
            return action
    return "investigate"

# Deterministic fraction of a resource's real cost assumed to be saved by a
# right-sizing action when no concrete target SKU price is available.
_RESIZE_SAVINGS_FRACTION = 0.40

_SYSTEM_PROMPT = (
    "You are a senior Azure cloud cost optimization expert. You review lists of "
    "Azure resources and identify concrete ways to reduce spend without harming "
    "reliability. You always provide runnable Azure CLI ('az') commands for each "
    "fix. IMPORTANT: do NOT invent or estimate any dollar amounts -- the calling "
    "system computes all savings from authoritative Azure retail prices. Your job "
    "is only to identify issues and recommend an action (and a target SKU when "
    "resizing). You respond ONLY with a single valid JSON object and nothing else."
)


def _get_config() -> tuple[str, str, str | None]:
    """Return the (model, host, api_key) configuration from the environment.

    When an API key is present, the host defaults to Ollama Cloud
    ("https://ollama.com") so the key is actually used for hosted inference.
    """
    model = os.getenv("OLLAMA_MODEL", DEFAULT_MODEL)
    api_key = os.getenv("OLLAMA_API_KEY") or os.getenv("OPENAI_API_KEY") or None
    api_key = api_key.strip() if api_key else None

    default_host = CLOUD_HOST if api_key else DEFAULT_HOST
    host = os.getenv("OLLAMA_HOST") or default_host
    return model, host, api_key


def _build_user_prompt(
    resource_group: str,
    resources: list[dict[str, Any]],
    real_prices: dict[str, float],
) -> str:
    """Assemble the user-facing prompt describing the analysis task."""
    truncated = resources[:_MAX_RESOURCES_IN_PROMPT]
    resources_json = json.dumps(truncated, indent=2, default=str)

    omitted_note = ""
    if len(resources) > _MAX_RESOURCES_IN_PROMPT:
        omitted_note = (
            f"\n\nNote: {len(resources) - _MAX_RESOURCES_IN_PROMPT} additional "
            "resources were omitted for brevity; focus on the ones provided."
        )

    # Ground the model in real Azure retail prices so its savings are based on
    # facts, not guesses. Listed as authoritative current monthly costs.
    pricing_note = ""
    if real_prices:
        lines = "\n".join(
            f"  - {name}: ${cost:.2f}/month (actual Azure retail price)"
            for name, cost in real_prices.items()
        )
        pricing_note = (
            "\n\nAUTHORITATIVE current monthly costs (from the Azure Retail "
            "Prices API). Treat these as ground truth and base every savings "
            "number on them. Do NOT invent costs for these resources:\n"
            f"{lines}\n"
        )

    schema = """{
  "summary": "<2-4 sentence plain-language overview of the cost posture>",
  "issues": [
    {
      "resource_name": "<exact name of the affected resource, or 'N/A'>",
      "resource_type": "<Azure resource type, or 'N/A'>",
      "category": "<one of: over-provisioning, idle, misconfiguration, pricing-tier, other>",
      "severity": "<one of: high, medium, low>",
      "action": "<one of: delete, resize, downgrade, deallocate, investigate, none>",
      "recommended_sku": "<for resize/downgrade: the smaller target SKU (e.g. Standard_B2s); else empty string>",
      "description": "<what is wrong and why it costs money>",
      "recommendation": "<what to do about it>",
      "fix_command": "<a single runnable az CLI command, or empty string>"
    }
  ]
}"""

    return (
        f"Analyze the following Azure resources from resource group "
        f"'{resource_group}' for cost optimization opportunities.\n\n"
        "Look specifically for:\n"
        "  - Over-provisioned resources (oversized VMs, disks, SKUs).\n"
        "  - Idle or unused resources (unattached disks, stopped-but-allocated "
        "VMs, empty App Service plans, orphaned public IPs).\n"
        "  - Misconfigurations that increase cost.\n"
        "  - Wrong / expensive pricing tiers where a cheaper tier would suffice.\n"
        "  - Any other concrete cost optimization opportunities.\n\n"
        "Rules:\n"
        "  - Use the EXACT resource_name from the data so costs can be matched.\n"
        "  - ALWAYS commit to a concrete, fixable 'action': 'delete' for idle/"
        "unused resources, 'downgrade' (or 'resize') for over-provisioned ones, "
        "'deallocate' for stopped-but-allocated VMs. Use 'investigate' ONLY when "
        "no safe corrective action exists -- prefer a real action whenever the "
        "issue is fixable. Use the exact action word; do not invent synonyms.\n"
        "  - For EVERY 'resize'/'downgrade' you MUST set 'recommended_sku' to a "
        "specific smaller SKU (e.g. 'Standard_B2s'), never leave it empty, so a "
        "fix command can be generated.\n"
        "  - USE THE LIVE USAGE EVIDENCE in the data, do not guess:\n"
        "      * 'cpu_avg_pct'/'cpu_max_pct' = a VM's 14-day CPU. If "
        "cpu_max_pct is below 5, the VM is effectively idle (action 'delete' "
        "or 'downgrade'). If cpu_avg_pct is below 20, it is over-provisioned "
        "(action 'downgrade' with a smaller 'recommended_sku').\n"
        "      * 'power_state' containing 'stopped' but NOT 'deallocated' means "
        "the VM is powered off yet still billed for compute -> recommend it be "
        "deallocated (action 'deallocate').\n"
        "      * 'attached' = false on a disk means it is orphaned and billed "
        "for nothing -> action 'delete'.\n"
        "      * When cpu_avg_pct/cpu_max_pct are null there is no metric data "
        "(new VM); rely on SKU sizing instead and say so.\n"
        "  - Do NOT output any dollar amounts; the system computes savings.\n\n"
        "Respond with a single JSON object matching EXACTLY this schema "
        "(no markdown, no commentary):\n\n"
        f"{schema}\n\n"
        "Resources (JSON):\n"
        f"{resources_json}"
        f"{omitted_note}"
        f"{pricing_note}"
    )


def _coerce_issue(raw: Any) -> dict[str, Any] | None:
    """Validate and normalize a single issue object from the model output."""
    if not isinstance(raw, dict):
        return None

    severity = str(raw.get("severity", "")).strip().lower()
    if severity not in _VALID_SEVERITIES:
        severity = "medium"

    action = _normalize_action(raw.get("action"))

    return {
        "resource_name": str(raw.get("resource_name") or "N/A"),
        "resource_type": str(raw.get("resource_type") or "N/A"),
        "category": str(raw.get("category") or "other"),
        "severity": severity,
        "action": action,
        "recommended_sku": str(raw.get("recommended_sku") or "").strip(),
        "description": str(raw.get("description") or "").strip(),
        "recommendation": str(raw.get("recommendation") or "").strip(),
        # Filled deterministically by _apply_savings(); never trusted from AI.
        "estimated_monthly_savings_usd": 0.0,
        "fix_command": str(raw.get("fix_command") or "").strip(),
    }


def _compute_issue_savings(
    issue: dict[str, Any],
    resource_map: dict[str, dict[str, Any]],
    real_prices: dict[str, float],
) -> float:
    """Derive deterministic monthly savings for an issue from real prices.

    The number depends only on the resource's real cost and the recommended
    action, so the same input always yields the same savings (no AI drift).
    """
    name = issue.get("resource_name") or ""
    real_cost = real_prices.get(name)
    action = issue.get("action")

    if action in ("delete", "deallocate"):
        # Deleting an idle resource, or deallocating a stopped-but-allocated VM,
        # eliminates its full monthly compute charge.
        return round(real_cost, 2) if real_cost is not None else 0.0

    if action in ("resize", "downgrade"):
        resource = resource_map.get(name)
        recommended = issue.get("recommended_sku")

        # Price the exact target SKU and save the difference (works for any
        # priceable type: VM, PostgreSQL, disk, ...).
        if real_cost is not None and recommended and resource:
            target = pricing.recommended_cost(resource, recommended)
            if target is not None:
                return round(max(real_cost - target, 0.0), 2)

        # Otherwise assume a fixed fraction of the current cost is recoverable.
        if real_cost is not None:
            return round(real_cost * _RESIZE_SAVINGS_FRACTION, 2)

    return 0.0


def _build_fix_command(
    issue: dict[str, Any],
    resource_map: dict[str, dict[str, Any]],
    resource_group: str,
) -> str:
    """Generate a runnable ``az`` fix command deterministically from the action.

    The AI's own command is unreliable (sometimes missing/varying), so we build
    it in code from the resource type + action so every actionable issue always
    has a correct, consistent command.
    """
    name = issue.get("resource_name") or ""
    resource = resource_map.get(name)
    if not resource or not name:
        return issue.get("fix_command") or ""

    rtype = (resource.get("type") or "").lower()
    action = issue.get("action")
    target = issue.get("recommended_sku") or ""
    rg = resource_group

    if action == "deallocate" and rtype == "microsoft.compute/virtualmachines":
        return f'az vm deallocate -g "{rg}" -n "{name}"'

    if action == "delete":
        deletes = {
            "microsoft.compute/disks": f'az disk delete -g "{rg}" -n "{name}" --yes',
            "microsoft.compute/virtualmachines": f'az vm delete -g "{rg}" -n "{name}" --yes',
            "microsoft.network/publicipaddresses": f'az network public-ip delete -g "{rg}" -n "{name}"',
            "microsoft.network/networkinterfaces": f'az network nic delete -g "{rg}" -n "{name}"',
            "microsoft.storage/storageaccounts": f'az storage account delete -g "{rg}" -n "{name}" --yes',
        }
        if rtype in deletes:
            return deletes[rtype]
        return f'az resource delete -g "{rg}" -n "{name}" --resource-type "{resource.get("type")}"'

    if action in ("resize", "downgrade"):
        if target:
            resizes = {
                "microsoft.compute/virtualmachines": f'az vm resize -g "{rg}" -n "{name}" --size {target}',
                "microsoft.dbforpostgresql/flexibleservers": f'az postgres flexible-server update -g "{rg}" -n "{name}" --sku-name {target}',
                "microsoft.dbformysql/flexibleservers": f'az mysql flexible-server update -g "{rg}" -n "{name}" --sku-name {target}',
                "microsoft.compute/disks": f'az disk update -g "{rg}" -n "{name}" --sku {target}',
                "microsoft.storage/storageaccounts": f'az storage account update -g "{rg}" -n "{name}" --sku {target}',
                "microsoft.cache/redis": f'az redis update -g "{rg}" -n "{name}" --sku {target}',
                "microsoft.web/serverfarms": f'az appservice plan update -g "{rg}" -n "{name}" --sku {target}',
            }
            if rtype in resizes:
                return resizes[rtype]
        # No concrete target SKU: give a command that lists valid smaller sizes
        # so the user can pick one (VMs support this directly).
        if rtype == "microsoft.compute/virtualmachines":
            return f'az vm list-vm-resize-options -g "{rg}" -n "{name}" -o table'

    if issue.get("fix_command"):
        return issue["fix_command"]

    # Last resort so an issue is never left without a runnable command: an
    # inspection command appropriate to the action.
    rtype_orig = resource.get("type") or ""
    if action == "investigate":
        if rtype == "microsoft.compute/virtualmachines":
            return (
                f'az monitor metrics list --resource "{name}" -g "{rg}" '
                f'--resource-type Microsoft.Compute/virtualMachines '
                f'--metric "Percentage CPU" -o table'
            )
        return f'az resource show -g "{rg}" -n "{name}" --resource-type "{rtype_orig}"'

    return ""


def _apply_savings_and_commands(
    issues: list[dict[str, Any]],
    resources: list[dict[str, Any]],
    real_prices: dict[str, float],
    resource_group: str,
) -> float:
    """Set deterministic per-issue savings + fix command in place; return total."""
    resource_map = {
        str(r.get("name")): r for r in resources if r.get("name")
    }
    total = 0.0
    for issue in issues:
        savings = _compute_issue_savings(issue, resource_map, real_prices)
        issue["estimated_monthly_savings_usd"] = savings
        issue["fix_command"] = _build_fix_command(issue, resource_map, resource_group)
        total += savings
    return round(total, 2)


def _augment_with_evidence(
    issues: list[dict[str, Any]], resources: list[dict[str, Any]]
) -> None:
    """Add high-confidence issues from live usage signals the model may miss.

    These are binary / near-binary facts (an unattached disk, a stopped-but-
    allocated VM, a VM idle by 14-day CPU) where guessing is unnecessary. Issues
    are only added for resources the model didn't already flag, so the AI keeps
    ownership of the nuanced cases. Savings/commands are filled afterwards by
    ``_apply_savings_and_commands`` exactly like AI-produced issues.
    """
    flagged = {(i.get("resource_name") or "").lower() for i in issues}

    for resource in resources:
        name = resource.get("name")
        if not name or name.lower() in flagged:
            continue
        rtype = (resource.get("type") or "").lower()

        if rtype == "microsoft.compute/disks" and resource.get("attached") is False:
            issues.append(
                _coerce_issue(
                    {
                        "resource_name": name,
                        "resource_type": resource.get("type"),
                        "category": "idle",
                        "severity": "high",
                        "action": "delete",
                        "description": (
                            "Managed disk is not attached to any VM, so it is "
                            "billed continuously while providing no value."
                        ),
                        "recommendation": (
                            "Delete the orphaned disk (take a snapshot first if "
                            "the data may still be needed)."
                        ),
                    }
                )
            )
            flagged.add(name.lower())
            continue

        if rtype == "microsoft.compute/virtualmachines":
            power = (resource.get("power_state") or "").lower()
            cpu_max = resource.get("cpu_max_pct")

            if "stopped" in power and "dealloc" not in power:
                issues.append(
                    _coerce_issue(
                        {
                            "resource_name": name,
                            "resource_type": resource.get("type"),
                            "category": "idle",
                            "severity": "high",
                            "action": "deallocate",
                            "description": (
                                "VM is stopped but still allocated "
                                f"(power state: {resource.get('power_state')}), "
                                "so it keeps incurring full compute charges."
                            ),
                            "recommendation": (
                                "Deallocate the VM to stop compute billing, or "
                                "delete it if no longer needed."
                            ),
                        }
                    )
                )
                flagged.add(name.lower())
                continue

            if "dealloc" not in power and cpu_max is not None and cpu_max < 5:
                issues.append(
                    _coerce_issue(
                        {
                            "resource_name": name,
                            "resource_type": resource.get("type"),
                            "category": "idle",
                            "severity": "medium",
                            "action": "downgrade",
                            "description": (
                                "VM is effectively idle: peak CPU over the last "
                                f"14 days was only {cpu_max}% "
                                f"(avg {resource.get('cpu_avg_pct')}%)."
                            ),
                            "recommendation": (
                                "Right-size to a smaller SKU, or deallocate/"
                                "delete if the workload is no longer required."
                            ),
                        }
                    )
                )
                flagged.add(name.lower())


def _normalize_analysis(
    parsed: Any,
    resources: list[dict[str, Any]],
    real_prices: dict[str, float],
    resource_group: str,
) -> dict[str, Any]:
    """Coerce the raw parsed model output into the canonical analysis shape."""
    if not isinstance(parsed, dict):
        raise AIAnalysisError("AI returned an unexpected (non-object) response.")

    issues_raw = parsed.get("issues")
    issues: list[dict[str, Any]] = []
    if isinstance(issues_raw, list):
        for item in issues_raw:
            coerced = _coerce_issue(item)
            if coerced is not None:
                issues.append(coerced)

    # Inject high-confidence issues from live usage evidence (unattached disks,
    # stopped/idle VMs) that the model may have overlooked.
    _augment_with_evidence(issues, resources)

    # Savings + fix commands are derived in code -> deterministic across runs.
    total_savings = _apply_savings_and_commands(
        issues, resources, real_prices, resource_group
    )

    severity_order = {"high": 0, "medium": 1, "low": 2}
    issues.sort(key=lambda i: severity_order.get(i["severity"], 1))

    fix_commands = [i["fix_command"] for i in issues if i["fix_command"]]

    return {
        "summary": str(parsed.get("summary") or "").strip()
        or "No summary was produced by the AI.",
        "estimated_monthly_savings_usd": round(total_savings, 2),
        "issues": issues,
        "fix_commands": fix_commands,
    }


def _call_ollama(
    model: str, host: str, api_key: str | None, user_prompt: str
) -> str:
    """Send the chat request to Ollama and return the raw message content."""
    if ollama is None:
        raise AIAnalysisError(
            "The 'ollama' Python package is not installed. Run "
            "'pip install -r requirements.txt'."
        )

    # A Bearer token authenticates against Ollama Cloud (or any gated server).
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else None
    client = ollama.Client(host=host, headers=headers)
    try:
        response = client.chat(
            model=model,
            messages=[
                {"role": "system", "content": _SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
            format="json",
            # Temperature 0 + a fixed seed make the model output as
            # reproducible as possible so repeated analyses of the same
            # resources return a stable set of issues.
            options={"temperature": 0, "seed": 42},
        )
    except ollama.ResponseError as exc:  # type: ignore[union-attr]
        status = getattr(exc, "status_code", None)
        if status == 404:
            raise AIAnalysisError(
                f"Ollama model '{model}' is not available. Pull it first with "
                f"'ollama pull {model}'."
            ) from exc
        raise AIAnalysisError(f"Ollama returned an error: {exc}") from exc
    except (ConnectionError, OSError) as exc:
        raise AIAnalysisError(
            f"Could not connect to Ollama at {host}. For local use, make sure "
            "Ollama is running ('ollama serve'); for cloud, check OLLAMA_API_KEY "
            "and network access."
        ) from exc
    except Exception as exc:  # noqa: BLE001 - normalize any client error.
        raise AIAnalysisError(f"AI request failed: {exc}") from exc

    content = (response.get("message") or {}).get("content", "")
    if not content:
        raise AIAnalysisError("AI returned an empty response.")
    return content


def analyze_resources(
    resource_group: str, resources: list[dict[str, Any]]
) -> dict[str, Any]:
    """Run an AI cost analysis over the given Azure resources.

    Args:
        resource_group: Name of the resource group being analyzed (for context).
        resources: Normalized resources from ``azure_scanner.list_resources``.

    Returns:
        A dict with keys ``summary``, ``estimated_monthly_savings_usd``,
        ``issues`` (each with a severity and optional ``fix_command``), and a
        flat ``fix_commands`` list.

    Raises:
        AIAnalysisError: If the model is unreachable, misconfigured, or returns
            output that cannot be interpreted.
    """
    if not resources:
        return {
            "summary": (
                f"Resource group '{resource_group}' contains no resources, so "
                "there is nothing to optimize."
            ),
            "estimated_monthly_savings_usd": 0.0,
            "real_monthly_cost_usd": 0.0,
            "resource_costs": [],
            "advisor_recommendations": [],
            "issues": [],
            "fix_commands": [],
        }

    # Return a cached result for an unchanged resource group so repeated runs
    # are perfectly consistent (the LLM alone is not reliably deterministic).
    fingerprint = _fingerprint(resource_group, resources)
    cached = _analysis_cache.get(fingerprint)
    if cached is not None:
        return copy.deepcopy(cached)

    # Fetch real Azure retail prices to ground the analysis (best-effort).
    real_prices = pricing.price_resources(resources)
    real_total = round(sum(real_prices.values()), 2)

    # Per-resource cost breakdown (None == usage-based / not priceable here).
    resource_costs = [
        {
            "name": r.get("name"),
            "type": r.get("type"),
            "sku": r.get("sku"),
            "monthly_cost_usd": real_prices.get(str(r.get("name"))),
        }
        for r in resources
    ]

    model, host, api_key = _get_config()
    user_prompt = _build_user_prompt(resource_group, resources, real_prices)
    raw_content = _call_ollama(model, host, api_key, user_prompt)

    try:
        parsed = json.loads(raw_content)
    except json.JSONDecodeError as exc:
        raise AIAnalysisError(
            "AI response was not valid JSON and could not be parsed."
        ) from exc

    analysis = _normalize_analysis(parsed, resources, real_prices, resource_group)
    analysis["real_monthly_cost_usd"] = real_total
    analysis["resource_costs"] = resource_costs

    # Microsoft's own cost recommendations (authoritative, best-effort).
    try:
        analysis["advisor_recommendations"] = (
            azure_scanner.list_advisor_cost_recommendations(resource_group)
        )
    except Exception:  # noqa: BLE001 - Advisor must never fail the analysis.
        analysis["advisor_recommendations"] = []

    _analysis_cache[fingerprint] = copy.deepcopy(analysis)
    return analysis
