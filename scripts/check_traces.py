"""Check that requests sent through the gateway show up in Langfuse, standard library only.

Run it after smoke_test.py against a fresh cluster. Langfuse ingests asynchronously (web ->
queue -> worker -> ClickHouse), so the script polls until the expected number of traces
appears or the deadline passes, then reports what one generation recorded.

Langfuse v4 removed the old /api/public/traces read route; this uses the v2 observations
API. Successful requests and rejected ones are counted apart, by the observation's level:

- every successful request must become exactly one trace, no more and no fewer;
- the request the smoke test sends without a key must show up as an ERROR trace. LiteLLM
  before BerriAI/litellm#47124 logged a rejected request twice (its async and sync failure
  handlers both reached the OpenTelemetry logger), so one rejected request gave two error
  traces. The check asks for at least one, so it holds on either side of that fix.
"""

import argparse
import base64
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request


def get(base, path, public_key, secret_key, timeout=30):
    token = base64.b64encode(f"{public_key}:{secret_key}".encode()).decode()
    req = urllib.request.Request(base + path, headers={"Authorization": f"Basic {token}"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read() or b"{}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default=os.environ.get("LANGFUSE_URL", "http://127.0.0.1:3000"))
    parser.add_argument("--public-key", default=os.environ.get("LANGFUSE_PUBLIC_KEY", "pk-lf-local-dev-only"))
    parser.add_argument("--secret-key", default=os.environ.get("LANGFUSE_SECRET_KEY", "sk-lf-local-dev-only"))
    parser.add_argument("--expected", type=int, default=10, help="successful requests sent by the smoke test")
    parser.add_argument("--min-errors", type=int, default=1, help="error traces expected from the rejected request")
    parser.add_argument("--settle", type=int, default=15, help="seconds to wait for stragglers once the counts are met")
    parser.add_argument("--deadline", type=int, default=240, help="seconds to wait for ingestion")
    parser.add_argument("--report", default="trace-report.json")
    args = parser.parse_args()

    window_start = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 1800))

    def fetch():
        query = urllib.parse.urlencode({
            "fromStartTime": window_start,
            "toStartTime": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 300)),
            "fields": "core,basic,usage,metrics,model",
            "limit": 1000,
        })
        return get(args.base_url, f"/api/public/v2/observations?{query}", args.public_key, args.secret_key).get("data", [])

    def split(rows):
        errors = {r.get("traceId") for r in rows if r.get("level") == "ERROR"}
        ok = {r.get("traceId") for r in rows if r.get("type") == "GENERATION"} - errors
        return ok, errors

    started = time.monotonic()
    rows, ok_traces, error_traces, last_error, met = [], set(), set(), None, False
    while time.monotonic() - started < args.deadline:
        try:
            rows = fetch()
            ok_traces, error_traces = split(rows)
            if len(ok_traces) >= args.expected and len(error_traces) >= args.min_errors:
                met = True
                break
        except urllib.error.HTTPError as err:
            last_error = f"HTTP {err.code}: {err.read()[:300].decode(errors='replace')}"
        except (urllib.error.URLError, ConnectionError, TimeoutError, ValueError) as err:
            last_error = str(err)
        time.sleep(5)
    waited = round(time.monotonic() - started, 1)
    if met:
        # Counts are met; wait a little and read again, so extra traces arriving late are caught.
        time.sleep(args.settle)
        rows = fetch()
        ok_traces, error_traces = split(rows)
    generations = [r for r in rows if r.get("type") == "GENERATION" and r.get("traceId") in ok_traces]
    has_level = any("level" in r for r in rows)

    sample = generations[0] if generations else {}
    report = {
        "expected_traces": args.expected,
        "traces_found": len(ok_traces),
        "error_traces_found": len(error_traces),
        "min_error_traces": args.min_errors,
        "error_observation_names": sorted({r.get("name") for r in rows if r.get("level") == "ERROR"}),
        "generations_found": len(generations),
        "observations_found": len(rows),
        "observation_types": sorted({r.get("type") for r in rows if r.get("type")}),
        "observation_names": sorted({r.get("name") for r in rows if r.get("name")}),
        "seconds_until_visible": waited,
        "sample_generation": {
            "model": sample.get("model"),
            "usage": sample.get("usageDetails"),
            "latency": sample.get("latency"),
            "time_to_first_token": sample.get("timeToFirstToken"),
            "total_cost": sample.get("totalCost"),
        },
        "last_error": last_error,
    }
    with open(args.report, "w") as fh:
        json.dump(report, fh, indent=2)
    print(json.dumps(report, indent=2))

    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as fh:
            fh.write("### Langfuse traces\n\n")
            fh.write("| expected | traces | error traces | visible after (s) | sample model | sample usage |\n")
            fh.write("|---|---|---|---|---|---|\n")
            fh.write(f"| {args.expected} | {len(ok_traces)} | {len(error_traces)} | {waited} | "
                     f"{report['sample_generation']['model']} | {report['sample_generation']['usage']} |\n")

    problems = []
    if not has_level:
        problems.append("observations carry no level field, so errors cannot be told apart")
    if len(ok_traces) != args.expected:
        problems.append(f"expected exactly {args.expected} successful traces, found {len(ok_traces)}")
    if len(error_traces) < args.min_errors:
        problems.append(f"expected at least {args.min_errors} error trace(s) for the rejected request, found {len(error_traces)}")
    if problems:
        sys.exit(f"trace check failed after {waited}s: " + "; ".join(problems) + f" (last error: {last_error})")


if __name__ == "__main__":
    main()
