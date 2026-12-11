#!/usr/bin/env python3
"""provider-capacity-probe — per-model capacity checker for OpenAI-compatible gateways.

Fetches the gateway's model catalog (GET /models), then fires one minimal
chat-completion probe (max_tokens=5) at every listed model and classifies
each result:

    WORKING               HTTP 200 — the model answered
    NO_CAPACITY           HTTP 503, error code "no_capacity"
    UPSTREAM_UNAVAILABLE  HTTP 503, error code "upstream_unavailable"
    UPSTREAM_ERROR        HTTP 502 (or error code "upstream_error")
    OTHER_ERROR           anything else (auth, not-found, rate limit,
                          network failure, timeout, ...) with status + code

The point: a gateway can be perfectly healthy while individual models have
no provider capacity behind them. A 503 "no_capacity" is not an auth problem,
not a balance problem, and not a full outage — this tool tells the difference
so you stop debugging the wrong thing.

Configuration:
    PROVIDER_BASE_URL   gateway base URL, e.g. https://api.example.com/v1
                        (or pass --base-url)
    PROVIDER_API_KEY    API key, read from the environment ONLY. It is never
                        accepted as a flag value and never printed.

Stdlib only (urllib) — runs anywhere Python 3.9+ does.

Exit status: 0 if every probed model is WORKING, 1 if any model failed,
2 on usage/configuration errors (missing base URL or API key, catalog
unreachable).
"""

import argparse
import json
import os
import sys
import urllib.error
import urllib.request

USER_AGENT = "provider-capacity-probe/1.0"

WORKING = "WORKING"
NO_CAPACITY = "NO_CAPACITY"
UPSTREAM_UNAVAILABLE = "UPSTREAM_UNAVAILABLE"
UPSTREAM_ERROR = "UPSTREAM_ERROR"
OTHER_ERROR = "OTHER_ERROR"

ALL_STATUSES = (WORKING, NO_CAPACITY, UPSTREAM_UNAVAILABLE, UPSTREAM_ERROR, OTHER_ERROR)


def _extract_error(body_text):
    """Pull (code, message) out of an error response body.

    Gateways use two shapes:
      flat:   {"code": "no_capacity", "message": "..."}
      nested: {"error": {"code": "no_capacity", "message": "...", "type": ...}}
    Returns (None, None) when nothing parseable is found.
    """
    if not body_text:
        return None, None
    try:
        data = json.loads(body_text)
    except (ValueError, TypeError):
        return None, None
    if not isinstance(data, dict):
        return None, None
    err = data.get("error")
    if isinstance(err, dict):
        code = err.get("code") or err.get("type")
        return code, err.get("message")
    return data.get("code"), data.get("message")


def classify(status, code):
    """Map an HTTP status + provider error code to a probe classification."""
    if status == 200:
        return WORKING
    if status == 503 and code == "no_capacity":
        return NO_CAPACITY
    if status == 503 and code == "upstream_unavailable":
        return UPSTREAM_UNAVAILABLE
    if status == 502 or code == "upstream_error":
        return UPSTREAM_ERROR
    return OTHER_ERROR


def _request(url, api_key, timeout, payload=None):
    """One HTTP request. Returns (status, body_text); status is None on
    transport failure (DNS, connect, timeout), with body_text describing it."""
    data = None
    headers = {
        "Authorization": "Bearer " + api_key,
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
    }
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method="POST" if payload is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        try:
            body = e.read().decode("utf-8", "replace")
        except Exception:
            body = ""
        return e.code, body
    except urllib.error.URLError as e:
        return None, "network_error: %s" % (e.reason,)
    except TimeoutError:
        return None, "network_error: request timed out"
    except OSError as e:
        return None, "network_error: %s" % (e,)


def fetch_models(base_url, api_key, timeout):
    """GET /models -> list of model id strings. Raises RuntimeError on failure."""
    status, body = _request(base_url + "/models", api_key, timeout)
    if status != 200:
        code, message = _extract_error(body)
        raise RuntimeError(
            "GET /models failed (status=%s, code=%s): %s" % (status, code, message or body[:200])
        )
    try:
        data = json.loads(body)
    except ValueError:
        raise RuntimeError("GET /models returned non-JSON body")
    models = []
    for item in data.get("data", []):
        if isinstance(item, dict) and item.get("id"):
            models.append(str(item["id"]))
        elif isinstance(item, str):
            models.append(item)
    return models


def probe_model(base_url, api_key, timeout, model):
    """Fire one minimal chat completion at a model and classify the result."""
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": "ping"}],
        "max_tokens": 5,
    }
    status, body = _request(base_url + "/chat/completions", api_key, timeout, payload=payload)
    if status is None:
        # Transport failure: body carries "network_error: ..." text.
        code = "network_error"
        message = body.split(": ", 1)[1] if ": " in body else body
        return {"model": model, "status": OTHER_ERROR, "http_status": None,
                "error_code": code, "message": message}
    code, message = _extract_error(body)
    return {"model": model, "status": classify(status, code), "http_status": status,
            "error_code": code, "message": message}


def run_probe(base_url, api_key, timeout):
    """Probe every model in the catalog. Returns (results, summary)."""
    models = fetch_models(base_url, api_key, timeout)
    results = [probe_model(base_url, api_key, timeout, m) for m in models]
    counts = {s: 0 for s in ALL_STATUSES}
    for r in results:
        counts[r["status"]] += 1
    summary = {
        "base_url": base_url,
        "total": len(results),
        "working": counts[WORKING],
        "failing": len(results) - counts[WORKING],
        "by_status": counts,
    }
    return results, summary


def print_table(results):
    if not results:
        print("(catalog is empty — no models to probe)")
        return
    width = max(len(r["model"]) for r in results)
    print("%-*s  %-20s %-6s %s" % (width, "MODEL", "STATUS", "HTTP", "ERROR CODE"))
    for r in results:
        http = "-" if r["http_status"] is None else str(r["http_status"])
        print("%-*s  %-20s %-6s %s" % (width, r["model"], r["status"], http, r["error_code"] or "-"))


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Probe every model in an OpenAI-compatible gateway's catalog "
                    "and classify per-model capacity.")
    parser.add_argument("--base-url", default=os.environ.get("PROVIDER_BASE_URL"),
                        help="gateway base URL (default: $PROVIDER_BASE_URL)")
    parser.add_argument("--timeout", type=float, default=30.0,
                        help="per-request timeout in seconds (default: 30)")
    parser.add_argument("--json-only", action="store_true",
                        help="print only the JSON summary, no table")
    args = parser.parse_args(argv)

    api_key = os.environ.get("PROVIDER_API_KEY")
    if not args.base_url:
        print("error: no base URL — pass --base-url or set PROVIDER_BASE_URL", file=sys.stderr)
        return 2
    if not api_key:
        print("error: PROVIDER_API_KEY is not set (the key is read from the environment only)",
              file=sys.stderr)
        return 2

    base_url = args.base_url.rstrip("/")
    try:
        results, summary = run_probe(base_url, api_key, args.timeout)
    except RuntimeError as e:
        print("error: %s" % e, file=sys.stderr)
        return 2

    if not args.json_only:
        print_table(results)
        print()
    print(json.dumps(summary, indent=2))
    return 0 if summary["failing"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
