import importlib.util
import pathlib

import pytest

spec = importlib.util.spec_from_file_location(
    "pii_router", pathlib.Path(__file__).parents[1] / "charts/llm-gateway/files/pii_router.py")
pii = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pii)


@pytest.mark.parametrize("text,kind", [
    ("write to jane.doe@example.co.uk please", "email"),
    ("card 4111 1111 1111 1111 exp 12/29", "card"),
    ("my CPF is 529.982.247-25", "cpf"),
    ("NI number AB 12 34 56 C", "uk_nino"),
    ("pay GB82 WEST 1234 5698 7654 32", "iban"),
    ("call me on +44 7700 900123", "phone"),
    ("ring 020 7946 0958 after six", "phone"),
])
def test_finds_each_kind(text, kind):
    assert kind in pii.find_pii(text)


@pytest.mark.parametrize("text", [
    "Reply with one word: pong",
    "Summarise the 2024 annual report in 3 bullets",
    "order 1234 5678 shipped",          # not Luhn-valid, too short
    "card 4111 1111 1111 1112",         # fails Luhn
    "CPF 111.111.111-11",               # repeated digits are not a valid CPF
    "version 1.83.14 of the proxy",
])
def test_ignores_ordinary_text(text):
    assert pii.find_pii(text) == set()


def test_rewrites_hosted_request_with_pii():
    data = {"model": "hosted", "messages": [{"role": "user", "content": "email me at a@b.io"}]}
    assert pii.route(data) == {"email"}
    assert data["model"] == "local-small"
    assert data["metadata"]["pii_routing"] == {"requested_model": "hosted", "routed_to": "local-small", "reasons": ["email"]}


def test_leaves_clean_request_alone():
    data = {"model": "hosted", "messages": [{"role": "user", "content": "what is a pod?"}]}
    assert pii.route(data) == set()
    assert data["model"] == "hosted"
    assert "metadata" not in data


def test_local_requests_are_not_inspected():
    data = {"model": "local-small", "messages": [{"role": "user", "content": "a@b.io"}]}
    assert pii.route(data) == set()


def test_text_parts_are_inspected():
    data = {"model": "hosted", "messages": [{"role": "user", "content": [{"type": "text", "text": "AB123456C"}]}]}
    assert pii.route(data) == {"uk_nino"}


def test_fails_closed_on_content_it_cannot_read():
    data = {"model": "hosted", "messages": [{"role": "user", "content": [
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]}]}
    assert pii.route(data) == {"uninspectable"}
    assert data["model"] == "local-small"


def test_fails_closed_when_inspection_crashes(monkeypatch):
    def boom(_):
        raise RuntimeError("detector bug")
    monkeypatch.setattr(pii, "inspect_messages", boom)
    data = {"model": "hosted", "messages": [{"role": "user", "content": "hello"}]}
    assert pii.route(data) == {"inspection_error"}
    assert data["model"] == "local-small"


def test_hmrc_specimen_prefix_is_not_a_real_nino():
    # QQ is reserved for specimens and never issued, so it is not treated as personal data.
    assert "uk_nino" not in pii.find_pii("QQ 12 34 56 C")
