"""End-to-end smoke test for the gateway, standard library only.

Checks that the proxy is ready, rejects requests without a key, answers a chat
completion through the local model, and reports latency over a few requests.
The latency numbers describe whatever machine runs the test (in CI, a shared
CPU runner with a 0.5B model): they prove the path works, they are not a benchmark.
"""

import argparse
import json
import os
import statistics
import sys
import time
import urllib.error
import urllib.request


def request(base, path, key=None, body=None, timeout=120):
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base + path, data=data, headers=headers, method="POST" if data else "GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as err:
        return err.code, {}


def wait_ready(base, deadline_s):
    start = time.monotonic()
    while time.monotonic() - start < deadline_s:
        try:
            status, _ = request(base, "/health/readiness", timeout=5)
            if status == 200:
                return
        except (urllib.error.URLError, ConnectionError, TimeoutError):
            pass
        time.sleep(3)
    raise SystemExit(f"gateway not ready after {deadline_s}s")


def percentile(values, q):
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, round(q * (len(ordered) - 1))))
    return ordered[index]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default=os.environ.get("GATEWAY_URL", "http://127.0.0.1:4000"))
    parser.add_argument("--key", default=os.environ.get("LITELLM_MASTER_KEY", "sk-local-dev-only"))
    parser.add_argument("--model", default="local-small")
    parser.add_argument("--requests", type=int, default=10)
    parser.add_argument("--report", default="smoke-report.json")
    args = parser.parse_args()

    wait_ready(args.base_url, deadline_s=300)
    failures = []

    status, _ = request(args.base_url, "/v1/chat/completions", key=None,
                        body={"model": args.model, "messages": [{"role": "user", "content": "hi"}]})
    if status not in (401, 403):
        failures.append(f"request without a key returned {status}, expected 401/403")

    body = {
        "model": args.model,
        "messages": [{"role": "user", "content": "Reply with one word: pong"}],
        "max_tokens": 16,
        "temperature": 0,
    }
    latencies, completion_tokens, sample = [], [], None
    for _ in range(args.requests):
        started = time.perf_counter()
        status, payload = request(args.base_url, "/v1/chat/completions", key=args.key, body=body)
        latencies.append(time.perf_counter() - started)
        if status != 200:
            failures.append(f"chat completion returned {status}")
            continue
        text = (payload.get("choices") or [{}])[0].get("message", {}).get("content") or ""
        if not text.strip():
            failures.append("empty completion")
        sample = sample or text.strip()
        completion_tokens.append((payload.get("usage") or {}).get("completion_tokens", 0))

    report = {
        "model": args.model,
        "requests": args.requests,
        "failures": failures,
        "latency_s": {
            "p50": round(statistics.median(latencies), 3),
            "p95": round(percentile(latencies, 0.95), 3),
            "max": round(max(latencies), 3),
        },
        "mean_completion_tokens": round(statistics.mean(completion_tokens), 1) if completion_tokens else 0,
        "sample_reply": sample,
        "note": "Functional smoke test on the machine that ran it; not a benchmark.",
    }
    with open(args.report, "w") as fh:
        json.dump(report, fh, indent=2)
    print(json.dumps(report, indent=2))

    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as fh:
            fh.write("### Gateway smoke test\n\n")
            fh.write("| requests | failures | p50 (s) | p95 (s) | sample reply |\n|---|---|---|---|---|\n")
            fh.write(f"| {args.requests} | {len(failures)} | {report['latency_s']['p50']} | "
                     f"{report['latency_s']['p95']} | {sample!r} |\n\n")
            fh.write("_CI runner, CPU only, 0.5B Q4 model: proves the path works, not a benchmark._\n")

    if failures:
        sys.exit("smoke test failed: " + "; ".join(failures))


if __name__ == "__main__":
    main()
