from unittest.mock import MagicMock, Mock

import pytest

from researcher import proxy_control, tasks
from researcher.models import Stage
from researcher.proxy_control import ProxyUnavailable, openai_operation


@pytest.mark.parametrize("admitted", [False, True])
def test_openai_registration_cleans_up_and_requests_recovery_on_timeout(monkeypatch, admitted):
    monkeypatch.setattr(proxy_control.settings, "proxy_control_enabled", True)
    monkeypatch.setattr(proxy_control.settings, "openai_proxy_url", "socks5://proxy:20170")
    monkeypatch.setattr(proxy_control, "WAIT_SECONDS", 0)
    client = MagicMock()
    client.__enter__.return_value = client
    client.eval.return_value = admitted
    monkeypatch.setattr(proxy_control, "_connection", Mock(return_value=client))

    if admitted:
        with openai_operation() as lease:
            assert lease is client
    else:
        with pytest.raises(ProxyUnavailable), openai_operation():
            pytest.fail("request admitted on an unavailable route")
        client.set.assert_any_call(proxy_control.PREFIX + "wanted:openai", "1", ex=300)

    demand_key = client.set.call_args_list[0].args[0]
    assert demand_key.startswith(proxy_control.PREFIX + "demand:")
    client.zrem.assert_called_once_with(proxy_control.PREFIX + "inflight", demand_key.rsplit(":", 1)[1])
    client.delete.assert_called_once_with(demand_key)


def test_worker_leaves_publication_new_when_proxy_unavailable(monkeypatch):
    db = MagicMock()
    db.__enter__.return_value = db
    publication = Mock(stage=Stage.NEW, retry_count=2)
    db.scalar.return_value = publication
    monkeypatch.setattr(tasks, "SessionLocal", Mock(return_value=db))
    monkeypatch.setattr(tasks, "process", Mock(side_effect=ProxyUnavailable))

    tasks.process_one.run(42)

    db.rollback.assert_called_once()
    db.commit.assert_not_called()
    assert publication.stage == Stage.NEW
    assert publication.retry_count == 2
