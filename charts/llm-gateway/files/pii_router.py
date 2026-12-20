"""LiteLLM pre-call hook: requests that carry personal data stay on the local model.

Runs inside the LiteLLM proxy before any provider is called. If a request asks for a model
that leaves the cluster and its messages contain a structured identifier (email, phone number,
payment card, UK National Insurance number, IBAN, Brazilian CPF), the hook rewrites the model
to the local one. The request is still answered; it just never reaches the hosted provider.

It fails closed: content it cannot inspect (an image part, an unexpected shape) or an error
while inspecting also routes to the local model. A detector that crashes must not let data out.

Limits, on purpose: regexes catch structured identifiers, not names, addresses or free-text
health details. That needs an NER model (Presidio or similar) and is left out of this test setup.
"""

import os
import re

try:  # Inside the proxy. The pure functions below also import without LiteLLM, for tests.
    from litellm.integrations.custom_logger import CustomLogger
except ImportError:  # pragma: no cover
    CustomLogger = object

LOCAL_MODEL = os.environ.get("PII_ROUTER_LOCAL_MODEL", "local-small")
LOCAL_MODELS = {m.strip() for m in os.environ.get("PII_ROUTER_LOCAL_MODELS", LOCAL_MODEL).split(",") if m.strip()}

EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
PHONE = re.compile(r"(?<![\w+])(?:\+\d{1,3}[\s-]?\(?\d{1,4}\)?(?:[\s-]?\d{2,4}){2,4}|0\d{2,4}[\s-]?\d{3,4}[\s-]?\d{3,4})(?!\w)")
CARD = re.compile(r"(?<!\d)(?:\d[ -]?){12,18}\d(?!\d)")
UK_NINO = re.compile(r"\b(?!BG|GB|KN|NK|NT|TN|ZZ)[A-CEGHJ-PR-TW-Z][A-CEGHJ-NPR-TW-Z]\s?\d{2}\s?\d{2}\s?\d{2}\s?[A-D]\b", re.I)
IBAN = re.compile(r"\b[A-Z]{2}\d{2}(?:\s?[A-Z0-9]{4}){2,7}(?:\s?[A-Z0-9]{1,4})?\b")
CPF = re.compile(r"(?<!\d)\d{3}\.?\d{3}\.?\d{3}-?\d{2}(?!\d)")


def _digits(text):
    return [int(c) for c in text if c.isdigit()]


def luhn_ok(number):
    digits = _digits(number)
    if not 13 <= len(digits) <= 19:
        return False
    total = 0
    for i, d in enumerate(reversed(digits)):
        if i % 2:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
    return total % 10 == 0


def iban_ok(value):
    s = value.replace(" ", "").upper()
    if not 15 <= len(s) <= 34:
        return False
    rearranged = s[4:] + s[:4]
    return int("".join(str(int(c, 36)) for c in rearranged)) % 97 == 1


def cpf_ok(value):
    d = _digits(value)
    if len(d) != 11 or len(set(d)) == 1:
        return False
    for n in (9, 10):
        check = sum(d[i] * (n + 1 - i) for i in range(n)) * 10 % 11 % 10
        if check != d[n]:
            return False
    return True


def find_pii(text):
    """Return the kinds of personal data found in text (never the values)."""
    kinds = set()
    if EMAIL.search(text):
        kinds.add("email")
    if any(luhn_ok(m.group()) for m in CARD.finditer(text)):
        kinds.add("card")
    if any(cpf_ok(m.group()) for m in CPF.finditer(text)):
        kinds.add("cpf")
    if UK_NINO.search(text):
        kinds.add("uk_nino")
    if any(iban_ok(m.group()) for m in IBAN.finditer(text)):
        kinds.add("iban")
    for m in PHONE.finditer(text):
        if 9 <= len(_digits(m.group())) <= 15 and not luhn_ok(m.group()):
            kinds.add("phone")
            break
    return kinds


def inspect_messages(messages):
    """Kinds of personal data in a chat request. Uninspectable content counts as sensitive."""
    kinds = set()
    if not isinstance(messages, list):
        return {"uninspectable"}
    for message in messages:
        content = message.get("content") if isinstance(message, dict) else None
        if content is None:
            continue
        if isinstance(content, str):
            kinds |= find_pii(content)
            continue
        if not isinstance(content, list):
            kinds.add("uninspectable")
            continue
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
                kinds |= find_pii(part["text"])
            else:
                kinds.add("uninspectable")
    return kinds


def route(data):
    """Rewrite data["model"] to the local model when needed. Returns the reasons (empty if unchanged)."""
    if "messages" not in data or data.get("model") in LOCAL_MODELS:
        return set()
    try:
        kinds = inspect_messages(data["messages"])
    except Exception:  # fail closed
        kinds = {"inspection_error"}
    if kinds:
        requested = data.get("model")
        data["model"] = LOCAL_MODEL
        metadata = data.setdefault("metadata", {})
        if isinstance(metadata, dict):
            metadata["pii_routing"] = {"requested_model": requested, "routed_to": LOCAL_MODEL, "reasons": sorted(kinds)}
    return kinds


class PIIRouter(CustomLogger):
    async def async_pre_call_hook(self, user_api_key_dict, cache, data, call_type):
        route(data)
        return data


proxy_handler_instance = PIIRouter()
