from contextlib import nullcontext
from unittest.mock import Mock

import httpx
import pytest

from researcher import proxy_controller, proxy_nodes
from researcher.v2raya import Panel, fingerprint


def controller(monkeypatch):
    client, panel = Mock(), Mock()
    client.get.return_value = None
    client.scan_iter.return_value = iter(())
    client.exists.return_value = True
    client.eval.return_value = True
    control = proxy_controller.Controller(client, panel, "socks5://proxy:20170", "v2raya_core")
    monkeypatch.setattr(control, "pause", lambda: nullcontext(True))
    return control


def test_refresh_after_three_minutes_uses_renumbered_nodes(monkeypatch):
    control = controller(monkeypatch)
    nodes = [{"id": 7}]
    refreshed = [{"id": 2}]
    control.panel.inventory.side_effect = [("subscription", nodes, []), ("subscription", refreshed, [])]
    control.client.get.side_effect = lambda key: (
        "800" if key == proxy_controller.DOWN_SINCE else None
    )
    control.client.exists.side_effect = lambda key: key == proxy_controller.WANTED
    control.failures = 1
    recover = Mock()
    monkeypatch.setattr(control, "recover", recover)
    monkeypatch.setattr(proxy_controller.time, "time", lambda: 1000)
    monkeypatch.setattr(proxy_controller, "probe_openai", lambda _: (False, "probe_timeout"))

    control.tick()

    control.panel.refresh.assert_called_once_with("subscription")
    control.client.set.assert_any_call(proxy_controller.PREFIX + "refresh:subscription", "1",
                                       nx=True, ex=1800)
    recover.assert_called_once_with(refreshed)


def test_provider_denial_does_not_start_recovery(monkeypatch):
    control = controller(monkeypatch)
    control.failures = 5
    monkeypatch.setattr(proxy_controller, "probe_openai", lambda _: (False, "probe_http_403"))

    control.tick()

    control.panel.inventory.assert_not_called()
    control.client.delete.assert_any_call(proxy_controller.STATUS)
    assert control.failures == 0


def test_candidate_needs_two_successes_before_switching(monkeypatch):
    control = controller(monkeypatch)
    control.panel.link.side_effect = ["first-link", "second-link"]
    monkeypatch.setattr(proxy_controller, "candidate_proxy", lambda *args: nullcontext("candidate"))
    monkeypatch.setattr(proxy_controller, "probe_openai", Mock(side_effect=[
        (True, ""), (False, "timeout"), (True, ""), (True, ""),
    ]))
    switch = Mock(return_value=True)
    monkeypatch.setattr(control, "switch", switch)

    control.recover([{"id": 1}, {"id": 2}])

    switch.assert_called_once_with(fingerprint("second-link"))


def test_failed_live_check_restores_previous_proxy_group(monkeypatch):
    control = controller(monkeypatch)
    candidate = {"_type": "subscriptionServer", "sub": 0, "id": 2}
    previous = [{"_type": "subscriptionServer", "sub": 0, "id": 1}]
    control.panel.inventory.side_effect = [
        ("subscription", [candidate], previous), ("subscription", [candidate], [candidate]),
    ]
    control.panel.link.return_value = "candidate-link"
    control.client.mget.return_value = [control.owner, control.owner]
    monkeypatch.setattr(proxy_controller, "probe_openai", lambda _: (False, "probe_timeout"))

    assert not control.switch(fingerprint("candidate-link"))

    assert [call.args[0] for call in control.panel.replace_group.call_args_list] == [
        [candidate], previous,
    ]
    control.client.eval.assert_not_called()


def test_panel_refresh_uses_latest_id_for_original_subscription():
    panel = Panel.__new__(Panel)
    panel.credentials = {"subscription": "test"}
    panel.call = Mock(side_effect=[
        {"touch": {"subscriptions": [{"id": 4, "address": "subscription-address"}]}},
        {},
    ])

    panel.refresh(fingerprint("subscription-address"))

    panel.call.assert_called_with("PUT", "subscription", json={"_type": "subscription", "id": 4},
                                  timeout=60)


@pytest.mark.parametrize(("result", "starts"), [
    ({"running": False}, True),
    ({"running": False, "networkPaused": True}, False),
    ({"running": True}, False),
])
def test_explicit_start_only_when_serving_core_is_stopped(result, starts):
    panel = Panel.__new__(Panel)
    panel.call = Mock()

    panel.start_core_if_stopped(result)

    if starts:
        panel.call.assert_called_once_with("POST", "v2ray")
    else:
        panel.call.assert_not_called()


def test_openai_probe_checks_response_shape_and_uses_no_key(monkeypatch):
    def respond(request):
        assert request.url.path == "/v1/models"
        assert "Authorization" not in request.headers
        return httpx.Response(401, json={"error": {"type": "invalid_request_error",
                                                  "message": "Authentication required"}})

    client = httpx.Client(transport=httpx.MockTransport(respond))
    monkeypatch.setattr(proxy_nodes.httpx, "Client", Mock(return_value=client))

    assert proxy_nodes.probe_openai("socks5://proxy:20170") == (True, "")
