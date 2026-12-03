#!/usr/bin/env python3
"""
meta-ads-sentinel-mcp — Model Context Protocol (MCP) Server for Meta Marketing API.
Enables Claude Desktop & Claude Code to inspect campaigns, monitor adset CPL/frequency,
and autonomously pause fatigued ads or adjust daily budgets.
"""

import json
import logging
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, Optional, Tuple

# Configure logging
logger = logging.getLogger("meta-ads-sentinel")
logger.setLevel(logging.INFO)
if not logger.handlers:
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("[%(levelname)s] %(name)s: %(message)s"))
    logger.addHandler(handler)



class ConfigError(Exception):
    """Raised when environment config is invalid."""
    pass

try:
    from mcp.server.mcpserver import MCPServer
    app: Any = MCPServer("meta-ads-sentinel-mcp")
except ImportError:
    class DummyMCPServer:
        """Fallback lightweight mock when mcp package is not installed."""
        def __init__(self, name: str = ""):
            self.name = name

        def tool(self):
            def decorator(fn):
                return fn
            return decorator

        def run(self, **kwargs):
            raise RuntimeError("mcp package is not installed. Install with 'pip install mcp'.")

    app = DummyMCPServer("meta-ads-sentinel-mcp")

__version__ = "1.2.0"


VALID_INSIGHT_LEVELS = {"account", "campaign", "adset", "ad"}


def get_meta_config() -> Tuple[str, str, str]:
    """Load Meta API credentials from environment. Raises ConfigError if invalid."""
    access_token = os.environ.get("META_ACCESS_TOKEN", "")
    ad_account_id = os.environ.get("META_AD_ACCOUNT_ID", "")
    api_version = os.environ.get("META_API_VERSION", "v21.0")
    if not access_token or not ad_account_id:
        raise ConfigError("Missing META_ACCESS_TOKEN or META_AD_ACCOUNT_ID environment variables.")
    if not ad_account_id.startswith("act_"):
        ad_account_id = f"act_{ad_account_id}"
    logger.debug(f"Loaded config: api_version={api_version}, account_id={ad_account_id}")
    return access_token, ad_account_id, api_version


def _parse_http_error(exc: urllib.error.HTTPError) -> str:
    """Parse HTTP error response and extract Meta error details."""
    raw = exc.read().decode("utf-8", errors="ignore")
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict) and "error" in parsed:
            err_obj = parsed["error"]
            if isinstance(err_obj, dict):
                msg = err_obj.get("message") or raw
                code = err_obj.get("code")
                return f"HTTP {exc.code} (Meta code {code}): {msg}" if code else f"HTTP {exc.code}: {msg}"
        return f"HTTP {exc.code}: {raw}"
    except Exception:
        return f"HTTP {exc.code}: {raw or exc.reason}"


RETRYABLE_STATUS = {429, 500, 502, 503, 504}


def _retry_delay(exc: urllib.error.HTTPError, attempt: int, backoff_factor: float = 1.5) -> float:
    """Prefer Meta/HTTP Retry-After header, else exponential backoff."""
    header = exc.headers.get("Retry-After") if exc.headers else None
    if header:
        try:
            return max(0.0, float(header))
        except ValueError:
            pass
    return backoff_factor ** (attempt - 1)


def meta_api_request(endpoint: str, params: Optional[Dict[str, Any]] = None, method: str = "GET", max_retries: int = 3) -> Dict[str, Any]:
    """Execute a Meta Graph API request, retrying transient 429/5xx failures.

    Honours Retry-After when Meta sends it. Returns {error: str} on failure.
    """
    access_token, _, api_version = get_meta_config()
    query_params = dict(params or {})
    query_params["access_token"] = access_token
    query_str = urllib.parse.urlencode(query_params)

    url = f"https://graph.facebook.com/{api_version}/{endpoint}?{query_str}"
    req = urllib.request.Request(url, headers={"User-Agent": "Claude-Meta-Sentinel"}, method=method)
    logger.debug(f"Meta API {method} {endpoint}")
    start = time.perf_counter()
    for attempt in range(1, max_retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                result = json.loads(resp.read().decode("utf-8"))
                elapsed = time.perf_counter() - start
                logger.debug(f"Meta API {endpoint} completed in {elapsed:.2f}s")
                return result
        except urllib.error.HTTPError as e:
            error_msg = _parse_http_error(e)
            if e.code not in RETRYABLE_STATUS or attempt == max_retries:
                logger.error(f"Meta API {endpoint} failed: {error_msg}")
                return {"error": error_msg}
            wait_time = _retry_delay(e, attempt)
            logger.warning(f"Transient HTTP {e.code}, retry {attempt}/{max_retries} in {wait_time}s")
            time.sleep(wait_time)
        except Exception as e:
            error_msg = f"Network/JSON error: {str(e)}"
            logger.error(f"Meta API {endpoint} failed: {error_msg}")
            return {"error": error_msg}
    return {"error": "Exhausted retries"}


def _validate_adset_id(adset_id: str) -> Optional[str]:
    """Validate and clean adset ID. Returns None if invalid."""
    cleaned = (adset_id or "").strip()
    if not cleaned or not cleaned.isdigit():
        logger.warning(f"Invalid adset_id: {adset_id}")
        return None
    return cleaned


def _update_adset(adset_id: str, fields: Dict[str, Any], success_msg: str, action_label: str) -> str:
    """Update adset status/budget fields. Returns success/error message."""
    cleaned_id = _validate_adset_id(adset_id)
    if not cleaned_id:
        return f"Failed to {action_label}: adset_id must be a non-empty numeric ID."

    token, _, api_version = get_meta_config()
    url = f"https://graph.facebook.com/{api_version}/{cleaned_id}"
    payload_dict = dict(fields)
    payload_dict["access_token"] = token
    payload = urllib.parse.urlencode(payload_dict).encode("utf-8")
    req = urllib.request.Request(url, data=payload, headers={"User-Agent": "Claude-Meta-Sentinel"}, method="POST")
    try:
        start = time.perf_counter()
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            elapsed = time.perf_counter() - start
            if "success" in data and data["success"]:
                logger.info(f"Adset {cleaned_id} {action_label} succeeded in {elapsed:.2f}s")
                return success_msg
            else:
                error = data.get("error", "Unknown error")
                logger.error(f"Adset {cleaned_id} {action_label} returned false: {error}")
                return f"Failed to {action_label}: Meta API returned false."
    except urllib.error.HTTPError as e:
        error_msg = _parse_http_error(e)
        logger.error(f"Adset {cleaned_id} {action_label} HTTP error: {error_msg}")
        return f"Failed to {action_label}: {error_msg}."
    except Exception as e:
        error_msg = f"Network/JSON error: {str(e)}"
        logger.error(f"Adset {cleaned_id} {action_label} failed: {error_msg}")
        return f"Failed to {action_label}: {error_msg}."

@app.tool()
def get_campaign_insights(date_preset: str = "last_7d", level: str = "campaign") -> str:
    """
    Fetch aggregate spend, impressions, clicks, leads, and CPA across active campaigns.

    Args:
        date_preset: Time window (e.g. 'today', 'yesterday', 'last_7d', 'last_30d').
        level: Aggregation level ('account', 'campaign', 'adset', 'ad'). Defaults to 'campaign'.
    """
    if level not in VALID_INSIGHT_LEVELS:
        return f"Invalid insight level '{level}'. Must be one of: {sorted(VALID_INSIGHT_LEVELS)}."
    _, ad_account_id, _ = get_meta_config()
    fields = "campaign_name,spend,impressions,clicks,cpc,cpm,actions,cost_per_action_type"
    res = meta_api_request(
        f"{ad_account_id}/insights",
        {"fields": fields, "date_preset": date_preset, "level": level},
    )
    if "error" in res:
        return f"Meta API Error: {res['error']}"
    data = res.get("data", [])
    if not data:
        return f"No ad activity recorded for preset '{date_preset}'."
    return json.dumps(data, indent=2)


@app.tool()
def list_adsets_health() -> str:
    """
    Inspect active adsets for frequency fatigue (>3.5x) or high cost-per-lead (CPL).
    """
    _, ad_account_id, _ = get_meta_config()
    fields = "id,name,status,daily_budget,insights{frequency,spend,actions,cost_per_action_type}"
    res = meta_api_request(f"{ad_account_id}/adsets", {"fields": fields, "effective_status": "['ACTIVE']"})
    if "error" in res:
        return f"Meta API Error: {res['error']}"
    return json.dumps(res.get("data", []), indent=2)


@app.tool()
def pause_adset(adset_id: str) -> str:
    """
    Emergency pause an underperforming or fatigued Meta Adset.

    Args:
        adset_id: The numeric ID of the adset to pause.
    """
    return _update_adset(
        adset_id,
        {"status": "PAUSED"},
        f"Successfully PAUSED adset ID: {(adset_id or '').strip()}.",
        "pause adset",
    )


@app.tool()
def activate_adset(adset_id: str) -> str:
    """
    Activate or resume a paused Meta Adset.

    Args:
        adset_id: The numeric ID of the adset to resume.
    """
    return _update_adset(
        adset_id,
        {"status": "ACTIVE"},
        f"Successfully ACTIVATED adset ID: {(adset_id or '').strip()}.",
        "activate adset",
    )


@app.tool()
def update_adset_budget(adset_id: str, daily_budget_cents: int) -> str:
    """
    Adjust the daily budget for a Meta Adset.

    Args:
        adset_id: The numeric ID of the adset to update.
        daily_budget_cents: New daily budget in account currency subunits (e.g. cents, or IDR).
    """
    if daily_budget_cents <= 0:
        return "Failed to update adset budget: daily_budget_cents must be a positive integer."

    return _update_adset(
        adset_id,
        {"daily_budget": daily_budget_cents},
        f"Successfully updated daily budget for adset ID {(adset_id or '').strip()} to {daily_budget_cents}.",
        "update adset budget",
    )


@app.tool()
def check_ad_account_status() -> str:
    """
    Check Meta Ad Account status, currency, and API token validity.
    """
    _, ad_account_id, _ = get_meta_config()
    fields = "name,account_status,currency,timezone_name,amount_spent"
    res = meta_api_request(f"{ad_account_id}", {"fields": fields})
    if "error" in res:
        return f"Meta API Error: {res['error']}"

    status_map = {1: "ACTIVE", 2: "DISABLED", 3: "UNSETTLED", 7: "PENDING_RISK_REVIEW"}
    raw_status = res.get("account_status", 0)
    status_label = status_map.get(raw_status, f"CODE_{raw_status}")

    return (
        f"Ad Account {ad_account_id} ({res.get('name', 'unnamed')}): Status={status_label}, "
        f"Currency={res.get('currency', 'USD')}, Timezone={res.get('timezone_name', 'UTC')}."
    )


def main() -> None:
    import argparse
    import sys
    parser = argparse.ArgumentParser(description="meta-ads-sentinel-mcp MCP Server & Diagnostic CLI")
    parser.add_argument("--version", action="version", version=f"meta-ads-sentinel-mcp {__version__}")
    parser.add_argument("--check", action="store_true", help="Verify Meta API credentials and ad account status")
    parser.add_argument("--insights", action="store_true", help="Fetch performance summary for the requested level and date preset")
    parser.add_argument("--level", choices=sorted(VALID_INSIGHT_LEVELS), default="campaign", help="Insights aggregation level (default: campaign)")
    parser.add_argument("--date-preset", default="last_7d", help="Meta date preset, e.g. today, yesterday, last_7d, last_30d (default: last_7d)")
    parser.add_argument("--list-adsets", action="store_true", help="Fetch active adsets health status")
    parser.add_argument("--json", action="store_true", help="Output machine-readable JSON format")
    args = parser.parse_args()

    if args.check:
        res = check_ad_account_status()
        ok = not res.startswith("Meta API Error")
        if args.json:
            print(json.dumps({"ok": ok, "detail": res}, indent=2))
        else:
            print("[*] Checking Meta Ad Account connection...")
            print(res)
        sys.exit(0 if ok else 1)

    if args.insights:
        res = get_campaign_insights(date_preset=args.date_preset, level=args.level)
        print(res)
        sys.exit(0)

    if args.list_adsets:
        res = list_adsets_health()
        print(res)
        sys.exit(0)

    app.run(transport="stdio")


if __name__ == "__main__":
    import sys

    try:
        main()
    except ConfigError as exc:
        print(f"[-] Configuration error: {exc}", file=sys.stderr)
        print("    Set META_ACCESS_TOKEN and META_AD_ACCOUNT_ID, then retry.", file=sys.stderr)
        sys.exit(2)

