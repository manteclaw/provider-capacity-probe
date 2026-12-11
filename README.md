# provider-capacity-probe

**Is the gateway down, or does this one model just have no capacity right now?**

OpenAI-compatible LLM gateways route each model to one or more upstream
providers. When a model starts failing, the error usually says more than
people read into it: a `503 no_capacity` means the gateway is up, your key is
fine, your balance is fine — there is simply no provider serving that model at
its listed price at that moment. Debugging auth or topping up balance will
not fix it.

`capacity-probe.py` settles the question in one run. It fetches the gateway's
catalog (`GET /models`), fires one minimal chat completion (`max_tokens: 5`)
at **every** listed model, and classifies each result.

## Why this exists — a worked example

In December 2026, a gateway this tool's author uses (SurplusLLM) started
returning errors on chat calls. The catalog had also quietly collapsed from
415 listed models to 28. A full probe of all 28 models with 5-token calls
found:

| Result | Count |
|---|---|
| WORKING | 18 |
| `503 no_capacity` | 6 |
| `503 upstream_unavailable` | 2 |
| `502 upstream_error` | 2 |

The gateway was never down. Most of the catalog worked; a specific set of
models — including the one that had been failing in production — had zero
provider capacity behind them. That distinction is the whole tool.

## Error taxonomy

| Classification | Signal | What it means | What to do |
|---|---|---|---|
| `WORKING` | HTTP 200 | The model answered the probe. | Nothing — it's fine. |
| `NO_CAPACITY` | HTTP 503, code `no_capacity` | Gateway is up; no provider is serving this model at its listed price right now. | Wait and retry later, or switch models. Not an auth/balance problem. |
| `UPSTREAM_UNAVAILABLE` | HTTP 503, code `upstream_unavailable` | The gateway's upstream provider for this model is unreachable. | Retry later; it's on the gateway/provider side. |
| `UPSTREAM_ERROR` | HTTP 502, or code `upstream_error` | The upstream provider was reached but returned an error. | Retry later; check the gateway's status if it persists. |
| `OTHER_ERROR` | Anything else (401, 404, 429, network failure, timeout…) | Reported with the raw HTTP status and error code. | Read the code: `401` is your key, `404 model_not_found` is a bad model id, `429` is rate limiting, `network_error` means the gateway itself could not be reached at all. |

Note the last row: if **every** model comes back `network_error`, the gateway
(or your connection to it) really is down. If only some models fail with
capacity codes, it isn't.

## Usage

```bash
export PROVIDER_BASE_URL="https://api.example.com/v1"
export PROVIDER_API_KEY="sk-..."        # env only — never a CLI argument

python3 capacity-probe.py               # table + JSON summary
python3 capacity-probe.py --base-url https://api.example.com/v1
python3 capacity-probe.py --timeout 15  # per-request timeout, seconds (default 30)
python3 capacity-probe.py --json-only   # just the JSON summary
```

The API key is read from `PROVIDER_API_KEY` in the environment only. It is
never accepted as a flag value and never printed.

Example output:

```
MODEL                    STATUS               HTTP   ERROR CODE
mock/working             WORKING              200    -
mock/no-capacity         NO_CAPACITY          503    no_capacity
mock/upstream-error      UPSTREAM_ERROR       502    upstream_error

{
  "base_url": "https://api.example.com/v1",
  "total": 3,
  "working": 1,
  "failing": 2,
  "by_status": {
    "WORKING": 1,
    "NO_CAPACITY": 1,
    "UPSTREAM_UNAVAILABLE": 0,
    "UPSTREAM_ERROR": 1,
    "OTHER_ERROR": 0
  }
}
```

Exit status: `0` when every probed model works, `1` when any model fails,
`2` on configuration errors (missing base URL or API key, catalog
unreachable) — so it drops straight into a cron job or CI check.

## Tests

The test suite runs against a mock gateway (a tiny local HTTP server fixture
serving a fake catalog and canned per-model responses — one 200, one 503
`no_capacity`, one 503 `upstream_unavailable`, one 502), covering both error
body shapes gateways use (flat `{"code": ...}` and nested
`{"error": {"code": ...}}`):

```bash
python3 -m unittest discover -s tests -v
```

## Limits

- **Probe calls are real calls.** Each one costs a few tokens (a one-word
  prompt, `max_tokens: 5`). Probing a 400-model catalog costs 400 tiny
  calls. Most gateways don't charge for failed capacity probes — the
  `no_capacity` error in the worked example explicitly said "you were not
  charged" — but don't assume that everywhere.
- **Results are a snapshot.** Capacity changes minute to minute; a model
  that is `NO_CAPACITY` now may work in ten minutes. The tool tells you what
  is true at run time, not what will be true later.
- **One probe per model.** A single success doesn't prove a model is stable
  under load, and a single failure doesn't prove it is permanently gone.
- The catalog is taken as-is from `GET /models`. If a gateway lists models
  it has never routed, they'll classify as errors — which is also useful
  information.

## Requirements

Python 3.9+, standard library only. No dependencies.

## License

MIT — see [LICENSE](LICENSE).
