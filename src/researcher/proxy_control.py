"""OpenAI admission protocol for the VC Research v2rayA controller."""

import hashlib
import json
import logging
import threading
import time
from contextlib import contextmanager
from uuid import uuid4

import redis

from researcher.config import settings

log = logging.getLogger(__name__)
PREFIX = "vc:proxy:"
LEASE_SECONDS = 120
WAIT_SECONDS = 12
RECOVERY_DEMAND_SECONDS = 300

# The controller closes admission before modifying v2rayA. Checking admission
# and adding an in-flight lease must be a single Redis operation.
ADMIT = """
if redis.call('EXISTS', KEYS[1]) == 0 or redis.call('EXISTS', KEYS[2]) == 1 then
    return 0
end
local raw = redis.call('GET', KEYS[3])
if not raw or redis.call('EXISTS', KEYS[4]) == 1 then return 0 end
local status = cjson.decode(raw)
if not status.ok or status.proxy ~= ARGV[4] or tonumber(ARGV[1])-status.checked > 15 then
    return 0
end
redis.call('ZADD', KEYS[5], ARGV[2], ARGV[3])
return 1
"""


class ProxyUnavailable(OSError):
    """The proxy rejected admission or the request could not connect."""

    def __init__(self):
        super().__init__("OpenAI proxy unavailable; request not started")


def _connection():
    return redis.Redis.from_url(
        settings.redis_url, decode_responses=True, socket_timeout=2, socket_connect_timeout=2,
    )


def _renew_lease(client, stop, operation_id, demand_key):
    while not stop.wait(10):
        try:
            with client.pipeline() as pipe:
                pipe.expire(demand_key, LEASE_SECONDS)
                pipe.zadd(PREFIX + "inflight", {operation_id: time.time() + LEASE_SECONDS}, xx=True)
                if not pipe.execute()[0]:
                    return
        except redis.RedisError:
            log.warning("Unable to renew OpenAI proxy lease")


@contextmanager
def openai_operation():
    if not settings.proxy_control_enabled:
        yield None
        return
    if not settings.openai_proxy_url:
        raise ProxyUnavailable()

    route = hashlib.sha256(settings.openai_proxy_url.encode()).hexdigest()
    operation_id = uuid4().hex
    demand_key = PREFIX + "demand:" + operation_id
    inflight_key = PREFIX + "inflight"
    keys = [PREFIX + k for k in ("alive", "paused", "status:openai", "failure:openai")]
    keys.append(inflight_key)
    stop = threading.Event()
    heartbeat = None
    with _connection() as client:
        try:
            client.set(demand_key, json.dumps(["openai"]), ex=LEASE_SECONDS)
            deadline = time.monotonic() + WAIT_SECONDS
            while True:
                now = time.time()
                if client.eval(ADMIT, len(keys), *keys, now, now + LEASE_SECONDS, operation_id, route):
                    break
                if time.monotonic() >= deadline:
                    client.set(PREFIX + "wanted:openai", "1", ex=RECOVERY_DEMAND_SECONDS)
                    raise ProxyUnavailable()
                time.sleep(0.2)
            heartbeat = threading.Thread(
                target=_renew_lease, args=(client, stop, operation_id, demand_key), daemon=True,
            )
            heartbeat.start()
            yield client
        except redis.RedisError:
            raise ProxyUnavailable() from None
        finally:
            stop.set()
            if heartbeat:
                heartbeat.join(timeout=3)
            try:
                client.zrem(inflight_key, operation_id)
                client.delete(demand_key)
            except redis.RedisError:
                log.warning("Unable to release OpenAI proxy lease; it will expire")


def report_connection_failure(client):
    if client is None:
        return
    try:
        with client.pipeline() as pipe:
            pipe.set(PREFIX + "failure:openai", "1", ex=LEASE_SECONDS)
            pipe.set(PREFIX + "wanted:openai", "1", ex=RECOVERY_DEMAND_SECONDS)
            pipe.execute()
    except redis.RedisError:
        log.warning("Unable to request OpenAI proxy recovery")
