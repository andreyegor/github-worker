"""Read aggregate BB usage without writing thread contents or account details to logs."""
import json
import subprocess
from datetime import datetime, timezone


def query(config, *args):
    raw = subprocess.check_output(["bb", *args, "--json"], stderr=subprocess.DEVNULL,
                                  timeout=config["runtime"]["bb_timeout"])
    return json.loads(raw)


def thread_usage(config, thread):
    events = query(config, "thread", "log", thread, "--all")
    nested = {event["scope"]["turnId"] for event in events
              if event["type"] == "turn/started" and event["data"].get("parentToolCallId")}
    # BB retains cumulative snapshots. Nested agents have independent counters.
    latest = max((event for event in events if event["type"] == "thread/tokenUsage/updated"
                  and event["scope"]["turnId"] not in nested), key=lambda event: event["seq"])
    total = latest["data"]["tokenUsage"]["total"]
    used = total["totalTokens"]
    if type(used) is not int or used < 0:
        raise ValueError
    if not config["budget"]["tokens"]["include_cached_input"]:
        cached = total["cachedInputTokens"]
        if type(cached) is not int or not 0 <= cached <= used:
            raise ValueError
        used -= cached
    return {"used": used}


def account_usage(config):
    data = query(config, "settings", "usage", "--machine", config["bb"]["host_id"], "--refresh")
    provider = data[config["automation"]["provider"]]
    if provider["status"] != "ok":
        raise ValueError
    kind = config["budget"]["subscription"]["window"]
    window, = [item for item in provider["windows"] if item["kind"] == kind]
    used = window["usedPercent"]
    if type(used) not in (int, float) or not 0 <= used <= 100:
        raise ValueError
    reset = window.get("resetsAt")
    if reset is not None and datetime.fromisoformat(reset) <= datetime.now(timezone.utc):
        raise ValueError
    return {"used": used, "window": kind, "resets_at": reset}


def measure(config, limit, read, *args):
    try:
        usage = read(config, *args)
    except (OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError, AttributeError):
        return {"status": "unavailable", "blocked": config["budget"]["on_unavailable"] == "pause"}
    blocked = usage["used"] >= limit
    return {**usage, "limit": limit, "status": "limit" if blocked else "ok", "blocked": blocked}


def subscription(config):
    rule = config["budget"]["subscription"]
    if not rule["enabled"]:
        return {"status": "disabled", "blocked": False}
    return measure(config, rule["max_used_percent"], account_usage)


def tokens(config, thread):
    rule = config["budget"]["tokens"]
    if not rule["enabled"]:
        return {"status": "disabled", "blocked": False}
    if thread is None:
        return {"status": "no_thread", "blocked": False}
    return measure(config, rule["limit"], thread_usage, thread)
