"""Small HTTP helpers shared by the routing and load tests, standard library only."""

import json
import time
import urllib.error
import urllib.request


def chat(base, key, body, timeout=120):
    """POST a chat completion. Returns a dict with status, headers, latency, ttft and the parsed reply."""
    req = urllib.request.Request(
        base + "/v1/chat/completions", data=json.dumps(body).encode(), method="POST",
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"})
    started = time.perf_counter()
    result = {"status": None, "headers": {}, "latency": None, "ttft": None, "text": "", "usage": None}
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            result["status"] = resp.status
            result["headers"] = {k.lower(): v for k, v in resp.headers.items()}
            if body.get("stream"):
                for raw in resp:
                    line = raw.decode().strip()
                    if not line.startswith("data:") or line == "data: [DONE]":
                        continue
                    chunk = json.loads(line[5:])
                    for choice in chunk.get("choices") or []:
                        piece = (choice.get("delta") or {}).get("content")
                        if piece:
                            if result["ttft"] is None:
                                result["ttft"] = time.perf_counter() - started
                            result["text"] += piece
                    if chunk.get("usage"):
                        result["usage"] = chunk["usage"]
            else:
                payload = json.loads(resp.read() or b"{}")
                result["text"] = ((payload.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
                result["usage"] = payload.get("usage")
    except urllib.error.HTTPError as err:
        result["status"] = err.code
        result["headers"] = {k.lower(): v for k, v in err.headers.items()}
    except (urllib.error.URLError, ConnectionError, TimeoutError) as err:
        result["error"] = str(err)
    result["latency"] = time.perf_counter() - started
    return result


def served_by(result, hosted_host):
    """Which backend answered, from the api base LiteLLM reports (the body's "model" echoes the request)."""
    api_base = result["headers"].get("x-litellm-model-api-base", "")
    if not api_base:
        return "unknown"
    return "hosted" if hosted_host in api_base else "local"


def cost(result):
    try:
        return float(result["headers"].get("x-litellm-response-cost", 0) or 0)
    except ValueError:
        return 0.0


def percentile(values, q):
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, min(len(ordered) - 1, round(q * (len(ordered) - 1))))]


def wait_ready(base, deadline_s=300):
    start = time.monotonic()
    while time.monotonic() - start < deadline_s:
        try:
            with urllib.request.urlopen(base + "/health/readiness", timeout=5) as resp:
                if resp.status == 200:
                    return
        except (urllib.error.URLError, ConnectionError, TimeoutError):
            pass
        time.sleep(3)
    raise SystemExit(f"gateway not ready after {deadline_s}s")
