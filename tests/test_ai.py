from contextlib import contextmanager
from unittest.mock import MagicMock, Mock

import httpx
import pytest

from researcher import ai
from researcher.proxy_control import ProxyUnavailable


def test_post_configures_optional_proxy(monkeypatch):
    monkeypatch.setattr(ai.settings, "openai_api_key", "test-key")

    for proxy, expected_kwargs in [
        ("", {"timeout": 60}),
        ("socks5://proxy:1080", {"timeout": 60, "proxy": "socks5://proxy:1080"}),
    ]:
        client = MagicMock()
        client.__enter__.return_value.post.return_value.json.return_value = {"ok": True}
        client_factory = Mock(return_value=client)
        monkeypatch.setattr(ai.settings, "openai_proxy_url", proxy)
        monkeypatch.setattr(ai.httpx, "Client", client_factory)

        assert ai._post("responses", {}) == {"ok": True}
        client_factory.assert_called_once_with(**expected_kwargs)


@pytest.mark.parametrize(
    ("failure", "expected_error", "requests"),
    [
        (httpx.ConnectError("TLS failed"), None, 2),
        (httpx.ReadTimeout("result unknown"), httpx.ReadTimeout, 1),
        (httpx.Response(403, json={"error": {"code": "denied"}}), RuntimeError, 1),
    ],
)
def test_controlled_post_reacquires_admission_only_for_connection_failure(
    monkeypatch, failure, expected_error, requests,
):
    monkeypatch.setattr(ai.settings, "openai_api_key", "test-key")
    monkeypatch.setattr(ai.settings, "openai_proxy_url", "socks5://proxy:1080")
    monkeypatch.setattr(ai.settings, "proxy_control_enabled", True)
    leases = []

    @contextmanager
    def admission():
        leases.append(object())
        yield leases[-1]

    report = Mock()
    monkeypatch.setattr(ai, "openai_operation", admission)
    monkeypatch.setattr(ai, "report_connection_failure", report)
    client = MagicMock()
    post = client.__enter__.return_value.post
    post.side_effect = [failure, httpx.Response(200, json={"ok": True})]
    monkeypatch.setattr(ai.httpx, "Client", Mock(return_value=client))

    if expected_error:
        with pytest.raises(expected_error):
            ai._post("responses", {})
    else:
        assert ai._post("responses", {}) == {"ok": True}
    assert len(leases) == post.call_count == requests
    assert report.call_count == (0 if isinstance(failure, httpx.Response) else 1)


def test_missing_proxy_admission_prevents_api_call(monkeypatch):
    monkeypatch.setattr(ai.settings, "openai_api_key", "test-key")
    monkeypatch.setattr(ai, "openai_operation", Mock(side_effect=ProxyUnavailable))
    client = Mock()
    monkeypatch.setattr(ai.httpx, "Client", client)

    with pytest.raises(ProxyUnavailable):
        ai._post("responses", {})
    client.assert_not_called()


def test_same_problem_uses_structured_output_and_records_usage(monkeypatch):
    db = MagicMock()
    post = Mock(return_value={
        "output": [{"content": [{"type": "output_text", "text": '{"same_problem":true}'}]}],
        "usage": {"input_tokens": 10, "output_tokens": 2},
    })
    usage = Mock()
    monkeypatch.setattr(ai, "budget_available", Mock(return_value=True))
    monkeypatch.setattr(ai, "_post", post)
    monkeypatch.setattr(ai, "record_usage", usage)

    assert ai.same_problem(db, "problem", "audience", "title", "audience", "description")
    payload = post.call_args.args[1]
    assert payload["text"]["format"]["type"] == "json_schema"
    assert payload["text"]["format"]["strict"] is True
    usage.assert_called_once()


@pytest.mark.parametrize(("text", "classification", "product_solvable"), [
    (
        "I manually copy appointments from emails into our family calendar every week",
        ai.Classification.WORKFLOW_PAIN,
        True,
    ),
    (
        "Google Sign-In throws ApiException 10 after installing from Play Store",
        ai.Classification.BUG_REPORT,
        False,
    ),
    (
        "I use three apps to manage messages from customers and regularly miss conversations",
        ai.Classification.WORKFLOW_PAIN,
        True,
    ),
    (
        "Please add automatic scheduling to product X",
        ai.Classification.FEATURE_REQUEST,
        True,
    ),
    (
        "Please add dark mode to product X",
        ai.Classification.FEATURE_REQUEST,
        False,
    ),
    (
        "I had this publishing problem, so I built and released Plume to solve it",
        ai.Classification.SOLVED_PROBLEM,
        True,
    ),
])
def test_analyze_parses_product_classification(
    monkeypatch, text, classification, product_solvable,
):
    response = {
        "contains_pain": True,
        "classification": classification,
        "product_solvable": product_solvable,
        "problem": text,
        "audience": "users",
        "workaround": None,
        "quote": text,
        "frequency": None,
        "loss": None,
        "willingness_to_pay": False,
        "confidence": 0.9,
    }
    post = Mock(return_value={
        "output": [{"content": [{"type": "output_text", "text": ai.Finding(**response).model_dump_json()}]}],
        "usage": {},
    })
    monkeypatch.setattr(ai, "budget_available", Mock(return_value=True))
    monkeypatch.setattr(ai, "_post", post)
    monkeypatch.setattr(ai, "record_usage", Mock())

    result = ai.analyze(MagicMock(), text)

    assert result.classification == classification
    assert result.product_solvable is product_solvable
    output_format = post.call_args.args[1]["text"]["format"]
    assert output_format["type"] == "json_schema"
    assert output_format["strict"] is True
    assert "SOLVED_PROBLEM" in output_format["schema"]["$defs"]["Classification"]["enum"]
    instructions = post.call_args.args[1]["instructions"]
    assert "A workaround alone does not make a problem SOLVED_PROBLEM" in instructions
