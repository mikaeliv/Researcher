"""Refresh a v2rayA subscription and recover the OpenAI route on demand."""

import argparse
import json
import logging
import os
import signal
import subprocess
import threading
import time
from contextlib import contextmanager
from uuid import uuid4

import redis

from researcher.config import settings
from researcher.proxy_control import PREFIX, RECOVERY_DEMAND_SECONDS, _connection
from researcher.proxy_nodes import candidate_proxy, probe_openai
from researcher.v2raya import Panel, PanelError, fingerprint

log = logging.getLogger(__name__)
REFRESH_AFTER = 180
REFRESH_COOLDOWN = 1800
STATUS = PREFIX + "status:openai"
FAILURE = PREFIX + "failure:openai"
WANTED = PREFIX + "wanted:openai"
DOWN_SINCE = PREFIX + "down_since"
OWNER = PREFIX + "owner"
ALIVE = PREFIX + "alive"
PAUSED = PREFIX + "paused"
INFLIGHT = PREFIX + "inflight"

HEARTBEAT = """
if redis.call('GET', KEYS[1]) ~= ARGV[1] then return 0 end
redis.call('EXPIRE', KEYS[1], 120)
redis.call('SET', KEYS[2], ARGV[1], 'EX', 10)
if redis.call('GET', KEYS[3]) == ARGV[1] then redis.call('EXPIRE', KEYS[3], 120) end
return 1
"""

ACQUIRE_PAUSE = """
if redis.call('GET', KEYS[1]) ~= ARGV[1] then return 0 end
if redis.call('SET', KEYS[2], ARGV[1], 'NX', 'EX', 120) then return 1 end
return 0
"""

RELEASE = """
for _, key in ipairs(KEYS) do
    if redis.call('GET', key) == ARGV[1] then redis.call('DEL', key) end
end
return 1
"""

STORE_READY = """
if redis.call('GET', KEYS[1]) ~= ARGV[1] then return 0 end
redis.call('SET', KEYS[2], ARGV[2], 'EX', 120)
redis.call('DEL', KEYS[3], KEYS[4], KEYS[5])
return 1
"""


class Controller:
    def __init__(self, client, panel, proxy, core):
        self.client = client
        self.panel = panel
        self.proxy = proxy
        self.core = core
        self.owner = uuid4().hex
        self.stop = threading.Event()
        self.source_hash = client.get(PREFIX + "subscription")
        self.failures = 0
        self.retry_at = 0.0
        self.cursor = 0

    def heartbeat(self):
        try:
            while not self.stop.is_set():
                if not self.client.eval(HEARTBEAT, 3, OWNER, ALIVE, PAUSED, self.owner):
                    break
                self.stop.wait(2)
        except redis.RedisError:
            log.error("proxy_controller_redis_unavailable")
        finally:
            self.stop.set()

    def wanted(self):
        return self.client.exists(WANTED) or next(self.client.scan_iter(PREFIX + "demand:*"), None)

    def healthy(self):
        status = json.dumps({"ok": True, "checked": time.time(), "proxy": fingerprint(self.proxy)})
        written = self.client.eval(STORE_READY, 5, OWNER, STATUS, FAILURE, WANTED, DOWN_SINCE,
                                   self.owner, status)
        self.failures = 0
        return bool(written)

    def holding_pause(self):
        return not self.stop.is_set() and self.client.mget([OWNER, PAUSED]) == [self.owner] * 2

    @contextmanager
    def pause(self):
        if self.stop.is_set() or not self.client.eval(ACQUIRE_PAUSE, 2, OWNER, PAUSED, self.owner):
            yield False
            return
        try:
            deadline = time.monotonic() + 80
            while self.holding_pause():
                self.client.zremrangebyscore(INFLIGHT, "-inf", time.time())
                if not self.client.zcard(INFLIGHT):
                    yield self.holding_pause()
                    return
                if time.monotonic() >= deadline:
                    break
                self.stop.wait(0.2)
            yield False
        finally:
            self.client.eval(RELEASE, 1, PAUSED, self.owner)

    def refresh(self, down_since):
        cooldown = PREFIX + "refresh:" + self.source_hash
        if time.time() - down_since < REFRESH_AFTER or self.client.exists(cooldown):
            return False
        with self.pause() as paused:
            if not paused or not self.wanted():
                return False
            if not self.client.set(cooldown, "1", nx=True, ex=REFRESH_COOLDOWN):
                return False
            self.client.delete(STATUS)
            try:
                self.panel.refresh(self.source_hash)
                log.info("proxy_subscription_refreshed")
            except (PanelError, KeyError, TypeError, ValueError):
                log.warning("proxy_subscription_refresh_failed")
            self.cursor = 0
            return True

    def switch(self, identity):
        with self.pause() as paused:
            if not paused or not self.wanted():
                return False
            # Refresh or manual edits may have renumbered the subscription.
            _, nodes, previous = self.panel.inventory(self.source_hash)
            match = next((node for node in nodes if fingerprint(self.panel.link(node)) == identity), None)
            if match is None or not self.holding_pause():
                return False
            self.client.delete(STATUS)
            try:
                result = self.panel.replace_group([match])
                if self.holding_pause():
                    self.panel.start_core_if_stopped(result)
                _, _, active = self.panel.inventory(self.source_hash)
                if active == [match] and probe_openai(self.proxy)[0] and self.healthy():
                    log.info("proxy_switched")
                    return True
            except (PanelError, KeyError, TypeError, ValueError):
                log.warning("proxy_switch_failed")
            if self.holding_pause():
                try:
                    self.panel.replace_group(previous)
                except (PanelError, KeyError, TypeError, ValueError):
                    log.error("proxy_previous_group_restore_failed")
            log.warning("proxy_switch_not_verified")
            return False

    def recover(self, nodes):
        deadline = time.monotonic() + 45
        unreachable = set()
        for _ in range(len(nodes)):
            if self.stop.is_set() or not self.wanted() or time.monotonic() >= deadline:
                return
            node = nodes[self.cursor % len(nodes)]
            self.cursor = (self.cursor + 1) % len(nodes)
            try:
                link = self.panel.link(node)
                with candidate_proxy(link, self.core, unreachable) as proxy:
                    verified = all(probe_openai(proxy)[0] for _ in range(2))
                if verified and self.switch(fingerprint(link)):
                    return
            except (OSError, KeyError, TypeError, ValueError, subprocess.TimeoutExpired):
                log.info("proxy_candidate_unavailable")
        log.info("proxy_no_verified_candidate")

    def tick(self):
        if not self.wanted():
            self.failures = 0
            self.retry_at = 0
            self.client.delete(DOWN_SINCE)
            return
        if time.monotonic() < self.retry_at:
            return

        ok, reason = probe_openai(self.proxy)
        if ok:
            self.healthy()
            self.retry_at = time.monotonic() + 10
            return

        self.client.delete(STATUS)
        log.info("proxy_probe_failed reason=%s", reason)
        if reason == "probe_http_403":
            self.client.delete(DOWN_SINCE)
            self.failures = 0
            self.retry_at = time.monotonic() + 30
            return

        now = time.time()
        self.client.set(DOWN_SINCE, now, nx=True, ex=RECOVERY_DEMAND_SECONDS)
        self.client.expire(DOWN_SINCE, RECOVERY_DEMAND_SECONDS)
        self.failures += 1
        if self.failures < 2:
            self.retry_at = time.monotonic() + 5
            return

        source_hash, nodes, _ = self.panel.inventory(self.source_hash)
        if not self.source_hash:
            self.source_hash = source_hash
            self.client.set(PREFIX + "subscription", source_hash)
        down_since = float(self.client.get(DOWN_SINCE) or now)
        if self.refresh(down_since):
            _, nodes, _ = self.panel.inventory(self.source_hash)
        self.recover(nodes)
        self.retry_at = time.monotonic() + (10 if not self.failures else 30)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="request a route check in Redis")
    mode.add_argument("--status", action="store_true", help="read the current readiness from Redis")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        with _connection() as client:
            if args.status:
                status = json.loads(client.get(STATUS) or "{}")
                alive = bool(client.exists(ALIVE))
                ready = (
                    alive and status.get("ok")
                    and status.get("proxy") == fingerprint(settings.openai_proxy_url)
                    and time.time() - status["checked"] <= 15
                    and not client.exists(PAUSED, FAILURE)
                )
                print(json.dumps({"controller_alive": alive, "route_ready": bool(ready),
                                  "checked": status.get("checked")}))
                return
            if args.check:
                if not client.exists(ALIVE):
                    raise SystemExit("proxy_controller_not_running")
                client.set(WANTED, "1", ex=RECOVERY_DEMAND_SECONDS)
                print("proxy_check_requested")
                return
            run(client)
    except (PanelError, redis.RedisError):
        raise SystemExit("proxy_controller_unavailable; check v2rayA credentials and Redis") from None


def run(client):
    if not settings.openai_proxy_url:
        raise SystemExit("OPENAI_PROXY_URL is required for proxy control")
    panel = Panel(os.getenv("V2RAYA_API_URL", "http://127.0.0.1:2017/api/"),
                  os.getenv("V2RAYA_CREDENTIALS_FILE", "/run/secrets/v2raya_credentials"))
    try:
        controller = Controller(client, panel, settings.openai_proxy_url,
                                os.getenv("V2RAYA_CORE", "/usr/local/bin/v2raya_core"))
        if not client.set(OWNER, controller.owner, nx=True, ex=120):
            raise SystemExit("proxy_controller_already_running")
        thread = threading.Thread(target=controller.heartbeat, daemon=True)
        thread.start()
        previous_handler = signal.signal(signal.SIGTERM, lambda *_: controller.stop.set())
        try:
            while not controller.stop.is_set():
                try:
                    controller.tick()
                except (PanelError, KeyError, TypeError, ValueError):
                    client.delete(STATUS)
                    log.warning("proxy_controller_panel_error")
                    controller.stop.wait(10)
                controller.stop.wait(1)
        except KeyboardInterrupt:
            pass
        finally:
            signal.signal(signal.SIGTERM, previous_handler)
            controller.stop.set()
            thread.join(timeout=3)
            client.eval(RELEASE, 3, OWNER, ALIVE, PAUSED, controller.owner)
    finally:
        panel.close()


if __name__ == "__main__":
    main()
