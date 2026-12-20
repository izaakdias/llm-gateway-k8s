"""Load test through the gateway, standard library only.

Sends a mix of clean requests and requests with personal data to the "hosted" model, from a
few concurrent workers, in two passes:

- non-streamed: latency per backend and cost from LiteLLM's x-litellm-response-cost header;
- streamed: time to first token (TTFT) per backend.

The backend is read from x-litellm-model-api-base. Read the numbers for what they are: in CI
the hosted provider is a stub that answers instantly, so its latency is the gateway's own
overhead, and the local model is a 0.5B Q4 model on a shared CPU runner. Cost uses the example
prices in deploy/routing-values.yaml. It proves the measurements work; it is not a benchmark.
"""

import argparse
import json
import os
import random
import statistics
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

from gateway_client import chat, cost, percentile, served_by, wait_ready

CLEAN = [
    "In one sentence, what is a Kubernetes pod?",
    "Name one benefit of a service mesh.",
    "What does p95 latency mean? One sentence.",
    "Give a one-line definition of a vector database.",
    "Explain rate limiting in one sentence.",
]
PII = [
    "Draft a reply to jane.doe@example.co.uk about her refund.",
    "Customer card 4111 1111 1111 1111 was charged twice, summarise.",
    "Call the customer back on +44 7700 900123 about the delay.",
    "Check the record for NI number AB 12 34 56 C.",
]


def stats(values):
    values = [v for v in values if v is not None]
    if not values:
        return None
    return {"p50": round(statistics.median(values), 3), "p95": round(percentile(values, 0.95), 3),
            "max": round(max(values), 3)}


def run_pass(args, stream, n, rng):
    prompts = [(rng.random() < args.pii_share) for _ in range(n)]
    lock, results = threading.Lock(), []

    def one(is_pii):
        text = rng.choice(PII) if is_pii else rng.choice(CLEAN)
        body = {"model": "hosted", "messages": [{"role": "user", "content": text}], "max_tokens": 16, "temperature": 0}
        if stream:
            body["stream"] = True
            body["stream_options"] = {"include_usage": True}
        r = chat(args.base_url, args.key, body)
        r["pii"], r["route"] = is_pii, served_by(r, args.hosted_host)
        with lock:
            results.append(r)

    with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
        list(pool.map(one, prompts))
    return results


def summarise(results, stream):
    out = {"requests": len(results)}
    errors = [r for r in results if r["status"] != 200 or not r["text"].strip()]
    out["errors"] = len(errors)
    leaked = [r for r in results if r["pii"] and r["route"] == "hosted"]
    out["pii_sent_to_hosted"] = len(leaked)
    for route in ("hosted", "local"):
        rs = [r for r in results if r["route"] == route and r["status"] == 200]
        entry = {"requests": len(rs), "latency_s": stats([r["latency"] for r in rs])}
        if stream:
            entry["ttft_s"] = stats([r["ttft"] for r in rs])
        out[route] = entry
    if not stream:
        total = sum(cost(r) for r in results)
        hosted = [r for r in results if r["route"] == "hosted"]
        out["cost_usd"] = {
            "total": round(total, 8),
            "per_1k_requests_mix": round(total / len(results) * 1000, 6) if results else None,
            "per_1k_requests_if_all_hosted": round(sum(cost(r) for r in hosted) / len(hosted) * 1000, 6) if hosted else None,
        }
    return out


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default=os.environ.get("GATEWAY_URL", "http://127.0.0.1:4000"))
    parser.add_argument("--key", default=os.environ.get("LITELLM_MASTER_KEY", "sk-local-dev-only"))
    parser.add_argument("--hosted-host", default="stub-provider")
    parser.add_argument("--requests", type=int, default=200, help="non-streamed requests")
    parser.add_argument("--stream-requests", type=int, default=60)
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--pii-share", type=float, default=0.2)
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--report", default="load-report.json")
    args = parser.parse_args()

    wait_ready(args.base_url)
    rng = random.Random(args.seed)
    report = {
        "concurrency": args.concurrency, "pii_share": args.pii_share,
        "non_streamed": summarise(run_pass(args, False, args.requests, rng), stream=False),
        "streamed": summarise(run_pass(args, True, args.stream_requests, rng), stream=True),
        "note": "CI runner; hosted is an instant stub (latency = gateway overhead); example prices. Not a benchmark.",
    }
    with open(args.report, "w") as fh:
        json.dump(report, fh, indent=2)
    print(json.dumps(report, indent=2))

    ns, st = report["non_streamed"], report["streamed"]
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as fh:
            fh.write(f"### Load test ({args.concurrency} workers, {int(args.pii_share * 100)}% with personal data)\n\n")
            fh.write("| backend | requests | latency p50 / p95 (s) | TTFT p50 / p95 (s) |\n|---|---|---|---|\n")
            for route in ("hosted", "local"):
                lat, ttft = ns[route]["latency_s"] or {}, st[route].get("ttft_s") or {}
                fh.write(f"| {route} | {ns[route]['requests']} + {st[route]['requests']} streamed | "
                         f"{lat.get('p50')} / {lat.get('p95')} | {ttft.get('p50')} / {ttft.get('p95')} |\n")
            fh.write(f"\nErrors: {ns['errors'] + st['errors']}. Requests with personal data sent to hosted: "
                     f"{ns['pii_sent_to_hosted'] + st['pii_sent_to_hosted']}. Cost per 1k requests (mix, example prices): "
                     f"${ns['cost_usd']['per_1k_requests_mix']}.\n\n_{report['note']}_\n")

    problems = []
    if ns["errors"] or st["errors"]:
        problems.append(f"{ns['errors'] + st['errors']} failed requests")
    if ns["pii_sent_to_hosted"] or st["pii_sent_to_hosted"]:
        problems.append("a request with personal data reached the hosted provider")
    if problems:
        sys.exit("load test failed: " + "; ".join(problems))


if __name__ == "__main__":
    main()
