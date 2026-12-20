"""Check that requests sent through the gateway show up in Langfuse, standard library only.

Run it after smoke_test.py against a fresh cluster. Langfuse ingests asynchronously (web ->
queue -> worker -> ClickHouse), so the script polls until the expected number of traces
appears or the deadline passes, then reports what one generation recorded.

Langfuse v4 removed the old /api/public/traces read route; this uses the v2 observations
API and counts distinct trace ids among the generations.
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
    parser.add_argument("--deadline", type=int, default=240, help="seconds to wait for ingestion")
    parser.add_argument("--report", default="trace-report.json")
    args = parser.parse_args()

    window_start = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 1800))
    started = time.monotonic()
    rows, generations, trace_ids, last_error = [], [], set(), None
    while time.monotonic() - started < args.deadline:
        query = urllib.parse.urlencode({
            "fromStartTime": window_start,
            "toStartTime": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 300)),
            "fields": "core,basic,usage,metrics,model",
            "limit": 1000,
        })
        try:
            rows = get(args.base_url, f"/api/public/v2/observations?{query}", args.public_key, args.secret_key).get("data", [])
            generations = [r for r in rows if r.get("type") == "GENERATION"]
            trace_ids = {r.get("traceId") for r in generations}
            if len(trace_ids) >= args.expected:
                break
        except urllib.error.HTTPError as err:
            last_error = f"HTTP {err.code}: {err.read()[:300].decode(errors='replace')}"
        except (urllib.error.URLError, ConnectionError, TimeoutError, ValueError) as err:
            last_error = str(err)
        time.sleep(5)
    waited = round(time.monotonic() - started, 1)
    traces = sorted(trace_ids)

    sample = generations[0] if generations else {}
    report = {
        "expected_traces": args.expected,
        "traces_found": len(traces),
        "generations_found": len(generations),
        "observations_found": len(rows),
        "observation_types": sorted({r.get("type") for r in rows if r.get("type")}),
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
            fh.write("| expected | traces | generations | visible after (s) | sample model | sample usage |\n")
            fh.write("|---|---|---|---|---|---|\n")
            fh.write(f"| {args.expected} | {len(traces)} | {len(generations)} | {waited} | "
                     f"{report['sample_generation']['model']} | {report['sample_generation']['usage']} |\n")

    if len(traces) < args.expected:
        sys.exit(f"expected {args.expected} traces, found {len(traces)} after {waited}s (last error: {last_error})")


if __name__ == "__main__":
    main()
