"""Routing checks through the gateway, standard library only.

--phase normal: clean requests to "hosted" reach the hosted provider and carry a cost;
requests with personal data are answered by the local model, streamed or not.
--phase outage (run with the hosted provider scaled to zero): clean requests to "hosted"
still succeed, answered by the local model through the fallback; personal data stays local
without even trying the hosted provider.
"""

import argparse
import json
import os
import sys

from gateway_client import chat, cost, served_by, wait_ready

CLEAN = "In one sentence, what is a Kubernetes pod?"
PII_CASES = {
    "email": "Draft a reply to jane.doe@example.co.uk about her refund.",
    "card": "Customer card 4111 1111 1111 1111 was charged twice, summarise the issue.",
    "uk_nino": "Check the record for NI number AB 12 34 56 C.",
    "cpf": "O cliente com CPF 529.982.247-25 pediu estorno, resuma.",
}


def body(text, stream=False):
    b = {"model": "hosted", "messages": [{"role": "user", "content": text}], "max_tokens": 16, "temperature": 0}
    if stream:
        b["stream"] = True
    return b


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default=os.environ.get("GATEWAY_URL", "http://127.0.0.1:4000"))
    parser.add_argument("--key", default=os.environ.get("LITELLM_MASTER_KEY", "sk-local-dev-only"))
    parser.add_argument("--hosted-host", default="stub-provider", help="substring of the hosted provider's api base")
    parser.add_argument("--phase", choices=["normal", "outage"], default="normal")
    parser.add_argument("--report", default=None)
    args = parser.parse_args()
    report_path = args.report or f"route-report-{args.phase}.json"

    wait_ready(args.base_url)
    checks = []

    def check(name, result, want_route, want_fallback=None, want_cost=None):
        route = served_by(result, args.hosted_host)
        fallbacks = int(result["headers"].get("x-litellm-attempted-fallbacks", 0) or 0)
        problems = []
        if result["status"] != 200:
            problems.append(f"status {result['status']}")
        if not result["text"].strip():
            problems.append("empty reply")
        if route != want_route:
            problems.append(f"served by {route}, expected {want_route}")
        if want_fallback is not None and (fallbacks > 0) != want_fallback:
            problems.append(f"attempted fallbacks {fallbacks}")
        if want_cost is True and cost(result) <= 0:
            problems.append("no cost recorded")
        checks.append({"check": name, "served_by": route, "fallbacks": fallbacks, "cost_usd": cost(result),
                       "latency_s": round(result["latency"], 3), "ok": not problems, "problems": problems})

    if args.phase == "normal":
        check("clean request goes to hosted", chat(args.base_url, args.key, body(CLEAN)), "hosted",
              want_fallback=False, want_cost=True)
        check("clean request, streamed, goes to hosted", chat(args.base_url, args.key, body(CLEAN, stream=True)), "hosted")
        for kind, text in PII_CASES.items():
            check(f"{kind} stays local", chat(args.base_url, args.key, body(text)), "local", want_fallback=False)
        check("email, streamed, stays local", chat(args.base_url, args.key, body(PII_CASES["email"], stream=True)), "local")
    else:
        for i in range(3):
            check(f"hosted down: clean request #{i + 1} falls back to local",
                  chat(args.base_url, args.key, body(CLEAN)), "local", want_fallback=True)
        check("hosted down: personal data stays local, no fallback needed",
              chat(args.base_url, args.key, body(PII_CASES["card"])), "local", want_fallback=False)

    failed = [c for c in checks if not c["ok"]]
    report = {"phase": args.phase, "checks": checks, "failed": len(failed)}
    with open(report_path, "w") as fh:
        json.dump(report, fh, indent=2)
    print(json.dumps(report, indent=2))

    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as fh:
            fh.write(f"### Routing checks ({args.phase})\n\n| check | served by | fallbacks | latency (s) | ok |\n|---|---|---|---|---|\n")
            for c in checks:
                fh.write(f"| {c['check']} | {c['served_by']} | {c['fallbacks']} | {c['latency_s']} | "
                         f"{'yes' if c['ok'] else 'NO: ' + '; '.join(c['problems'])} |\n")
            fh.write("\n")
    if failed:
        sys.exit(f"{len(failed)} routing check(s) failed")


if __name__ == "__main__":
    main()
