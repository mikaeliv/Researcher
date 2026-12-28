"""Check candidate subscription nodes in an isolated proxy core."""

import base64
import ipaddress
import json
import socket
import subprocess
import time
from contextlib import contextmanager
from urllib.parse import parse_qs, unquote, urlsplit
from uuid import UUID

import httpx


def probe_openai(proxy: str) -> tuple[bool, str]:
    """Verify HTTPS access using the API authentication response without a key."""
    try:
        with (
            httpx.Client(proxy=proxy, trust_env=False, timeout=5) as client,
            client.stream("GET", "https://api.openai.com/v1/models") as response,
        ):
            if response.status_code != 401:
                return False, f"probe_http_{response.status_code}"
            body = bytearray()
            deadline = time.monotonic() + 5
            for chunk in response.iter_bytes(chunk_size=8192):
                body.extend(chunk)
                if len(body) > 65536 or time.monotonic() > deadline:
                    return False, "probe_response_limit"
        payload = json.loads(body)
        error = payload.get("error") if isinstance(payload, dict) else None
        valid = (
            isinstance(error, dict)
            and error.get("type") in ("invalid_request_error", "authentication_error")
            and isinstance(error.get("message"), str)
            and bool(error["message"])
            and error.get("code") in (None, "invalid_api_key", "missing_api_key", "missing_authentication")
        )
        return valid, "" if valid else "probe_auth_response"
    except httpx.TimeoutException:
        return False, "probe_timeout"
    except (httpx.HTTPError, ValueError):
        return False, "probe_network_or_response_error"


def node_config(link):
    """Preserve the supported VLESS transport fields, rejecting lossy conversions."""
    try:
        parts = urlsplit(link)
        if (
            parts.scheme != "vless"
            or not parts.hostname
            or not parts.username
            or parts.password is not None
            or not parts.port
            or parts.path not in ("", "/")
        ):
            raise ValueError
        identifier = str(UUID(unquote(parts.username)))
        query = parse_qs(parts.query, keep_blank_values=True)
        allowed = {
            "type",
            "security",
            "encryption",
            "flow",
            "sni",
            "fp",
            "pbk",
            "sid",
            "spx",
            "alpn",
            "host",
            "path",
            "serviceName",
            "multiMode",
            "headerType",
            "allowInsecure",
            "packetEncoding",
        }
        if set(query) - allowed or any(len(value) != 1 for value in query.values()):
            raise ValueError
        q = {key: value[0] for key, value in query.items()}
        if (
            q.get("allowInsecure", "0") not in ("0", "false", "")
            or q.get("encryption", "none") != "none"
            or q.get("headerType", "none") not in ("none", "")
        ):
            raise ValueError
        network = q.get("type", "tcp")
        if network not in ("tcp", "raw", "ws", "grpc"):
            raise ValueError
        security = q.get("security", "none")
        if security not in ("tls", "reality") or (
            security == "reality" and network not in ("tcp", "raw")
        ):
            raise ValueError
        stream = {"network": network, "security": security}
        tls = {"serverName": q.get("sni") or q.get("host") or parts.hostname}
        if q.get("fp"):
            tls["fingerprint"] = q["fp"]
        if security == "reality":
            tls["serverName"] = q.get("sni") or parts.hostname
            key = base64.urlsafe_b64decode(q["pbk"] + "=" * (-len(q["pbk"]) % 4))
            if len(key) != 32:
                raise ValueError
            tls.update(publicKey=q["pbk"], shortId=q.get("sid", ""), spiderX=q.get("spx", ""))
            stream["realitySettings"] = tls
        else:
            if q.get("alpn"):
                tls["alpn"] = [value.strip() for value in q["alpn"].split(",")]
            stream["tlsSettings"] = tls
        if network == "ws":
            stream["wsSettings"] = {
                "path": q.get("path") or "/",
                "headers": {"Host": q.get("host") or parts.hostname},
            }
        if network == "grpc":
            if q.get("multiMode", "false") not in ("true", "false"):
                raise ValueError
            stream["grpcSettings"] = {
                "serviceName": q.get("serviceName") or "GunService",
                "multiMode": q.get("multiMode") == "true",
            }
        user = {"id": identifier, "encryption": "none"}
        if q.get("flow"):
            user["flow"] = q["flow"]
        settings = {"vnext": [{"address": parts.hostname, "port": parts.port, "users": [user]}]}
        if q.get("packetEncoding"):
            settings["packetEncoding"] = q["packetEncoding"]
        return {
            "tag": "candidate",
            "protocol": "vless",
            "settings": settings,
            "streamSettings": stream,
        }
    except (ValueError, KeyError, UnicodeError):
        raise ValueError("unsupported_or_invalid_node_profile") from None


@contextmanager
def candidate_proxy(link, binary, unreachable=None):
    outbound = node_config(link)
    endpoint = outbound["settings"]["vnext"][0]
    addresses = socket.getaddrinfo(endpoint["address"], endpoint["port"], type=socket.SOCK_STREAM)
    if not addresses or any(
        not ipaddress.ip_address(a[4][0]).is_global or ipaddress.ip_address(a[4][0]).is_multicast
        for a in addresses
    ):
        raise ValueError("node_endpoint_not_public")
    # Pin the validated address; the original TLS hostname and WebSocket Host stay intact.
    endpoint["address"] = addresses[0][4][0]
    address = (endpoint["address"], endpoint["port"])
    if unreachable is not None:
        if address in unreachable:
            raise ValueError("node_tcp_unavailable")
        try:
            with socket.create_connection(address, timeout=2):
                pass
        except OSError:
            # Many subscription profiles share one frontend; retry it on the next sweep.
            unreachable.add(address)
            raise ValueError("node_tcp_unavailable") from None
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    config = {
        "log": {"loglevel": "none"},
        "inbounds": [
            {
                "listen": "127.0.0.1",
                "port": port,
                "protocol": "socks",
                "settings": {"auth": "noauth", "udp": False},
            }
        ],
        "outbounds": [outbound],
    }
    encoded = json.dumps(config).encode()
    checked = subprocess.run(
        [binary, "run", "-test", "-config=stdin:", "-format=json"],
        input=encoded,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=5,
        check=False,
    )
    if checked.returncode:
        raise ValueError("node_config_rejected")
    process = subprocess.Popen(
        [binary, "run", "-config=stdin:", "-format=json"],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        process.stdin.write(encoded)
        process.stdin.close()
        deadline = time.monotonic() + 3
        while True:
            if process.poll() is not None or time.monotonic() >= deadline:
                raise ValueError("node_core_start_failed")
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2) as sock:
                    sock.sendall(b"\x05\x01\x00")
                    if sock.recv(2) == b"\x05\x00":
                        break
            except OSError:
                pass
            time.sleep(0.05)
        yield f"socks5://127.0.0.1:{port}"
    finally:
        process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
