"""Check that requests sent through the gateway show up in Langfuse, standard library only.

Run it after smoke_test.py against a fresh cluster. Langfuse ingests asynchronously (web ->
queue -> worker -> ClickHouse), so the script polls until the expected number of traces
appears or the deadline passes, then reports what one generation recorded.
"""

import argparse
import base64
import json
import os
import sys
import time
import urllib.error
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

    started = time.monotonic()
    traces, last_error = [], None
    while time.monotonic() - started < args.deadline:
        try:
            traces = get(args.base_url, "/api/public/traces?limit=100", args.public_key, args.secret_key).get("data", [])
            if len(traces) >= args.expected:
                break
        except (urllib.error.URLError, ConnectionError, TimeoutError, ValueError) as err:
            last_error = str(err)
        time.sleep(5)
    waited = round(time.monotonic() - started, 1)

    generations = []
    try:
        generations = get(args.base_url, "/api/public/observations?type=GENERATION&limit=100",
                          args.public_key, args.secret_key).get("data", [])
    except (urllib.error.URLError, ConnectionError, TimeoutError, ValueError) as err:
        last_error = str(err)

    sample = generations[0] if generations else {}
    report = {
        "expected_traces": args.expected,
        "traces_found": len(traces),
        "generations_found": len(generations),
        "seconds_until_visible": waited,
        "sample_generation": {
            "model": sample.get("model"),
            "usage": sample.get("usageDetails") or sample.get("usage"),
            "latency_s": sample.get("latency"),
            "cost": sample.get("calculatedTotalCost", sample.get("costDetails")),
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
