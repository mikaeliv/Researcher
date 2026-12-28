"""Authenticated client for the local v2rayA panel."""

import hashlib
import json
from pathlib import Path

import httpx


def fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


class PanelError(OSError):
    def __init__(self):
        super().__init__("v2rayA panel or configuration is unavailable")


class Panel:
    def __init__(self, url: str, credentials_file: str):
        self.http = httpx.Client(base_url=url, trust_env=False, timeout=10)
        try:
            self.credentials = json.loads(Path(credentials_file).read_text())
            token = self.credentials.get("token") or self.login()
            if not isinstance(token, str) or not token.strip():
                raise ValueError
            self.http.headers["Authorization"] = token
        except (OSError, ValueError, AttributeError, TypeError):
            self.http.close()
            raise PanelError() from None

    def close(self):
        self.http.close()

    def login(self):
        username, password = self.credentials.get("username"), self.credentials.get("password")
        if not all(isinstance(value, str) and value for value in (username, password)):
            raise PanelError()
        token = self.call("POST", "login", json={"username": username, "password": password}).get(
            "token"
        )
        if not isinstance(token, str) or not token.strip():
            raise PanelError()
        return token

    def call(self, method, path, **kwargs):
        try:
            response = self.http.request(method, path, **kwargs)
            if response.status_code == 401 and path != "login":
                self.http.headers["Authorization"] = self.login()
                response = self.http.request(method, path, **kwargs)
            if not response.is_success or len(response.content) > 2_000_000:
                raise ValueError
            envelope = response.json()
            data = envelope.get("data")
            if envelope.get("code") != "SUCCESS" or (data is not None and not isinstance(data, dict)):
                raise ValueError
            return data or {}
        except (httpx.HTTPError, ValueError, AttributeError):
            raise PanelError() from None

    def link(self, node):
        link = self.call("GET", "sharingAddress", params={"touch": json.dumps(node)})["sharingAddress"]
        if not isinstance(link, str) or len(link) > 16384:
            raise PanelError()
        return link

    def _subscription(self, touch, source_hash):
        selector = self.credentials.get("subscription")
        subscriptions = touch["subscriptions"]
        if source_hash:
            matches = [sub for sub in subscriptions if fingerprint(sub["address"]) == source_hash]
        elif selector:
            matches = [sub for sub in subscriptions if selector in (sub.get("remarks"), sub.get("host"))]
        else:
            matches = subscriptions
        if len(matches) != 1:
            raise PanelError()
        return matches[0]

    def inventory(self, source_hash=None):
        touch = self.call("GET", "touch")["touch"]
        source = self._subscription(touch, source_hash)
        nodes = [
            {"_type": "subscriptionServer", "sub": source["id"] - 1, "id": node["id"]}
            for node in source["servers"]
        ]
        active = [
            {"_type": node["_type"], "sub": node.get("sub", 0), "id": node["id"]}
            for node in touch.get("connectedServer") or []
            if (node.get("outbound") or "proxy") == "proxy"
        ]
        return fingerprint(source["address"]), nodes, active

    def refresh(self, source_hash):
        source = self._subscription(self.call("GET", "touch")["touch"], source_hash)
        self.call("PUT", "subscription", json={"_type": "subscription", "id": source["id"]},
                  timeout=60)

    def replace_group(self, nodes):
        if "proxy" not in self.call("GET", "outbounds")["outbounds"]:
            self.call("POST", "outbound", json={"outbound": "proxy"})
        return self.call("PUT", "outboundConnections", json={"outbound": "proxy", "touches": nodes})

    def start_core_if_stopped(self, group_result):
        if group_result.get("running") is False and not group_result.get("networkPaused"):
            self.call("POST", "v2ray")
