"""
What scent.py and fan.py share: checking messages from the ESP32 nodes, the
MQTT link to them (or a stub that only logs), and resending commands so a
node's 15 s fail-safe never trips while the Pi is alive.
"""

import json
import logging
import math
import os
import threading
import time

log = logging.getLogger("xrpod.nodes")

CMD_REFRESH_S = 5  # the nodes give up after 15 s without a command


# --------------------------------------------------------------------------
# Message validation (never trust the network)
# --------------------------------------------------------------------------
def parse_json(payload):
    try:
        return json.loads(payload)
    except (ValueError, UnicodeDecodeError):
        return None


def number(value):
    """A finite float, or None. Rejects bools, strings, NaN and inf."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        value = float(value)
    except OverflowError:
        return None
    return value if math.isfinite(value) else None


def short_str(value, limit=40):
    return value[:limit] if isinstance(value, str) else None


# --------------------------------------------------------------------------
# Links
# --------------------------------------------------------------------------
class StubLink:
    """Logs what it would send. Used when there's no broker."""

    is_stub = True

    def __init__(self, name="node"):
        self.name = name
        log.info("%s: STUB link (set %s_HARDWARE=mqtt on the Pi)", name, name.upper())

    def publish(self, topic, payload, retain=False):
        log.debug("%s: would publish %s %s", self.name, topic, payload)
        return True

    def close(self):
        pass


def make_link(name, topics, on_message):
    """An MQTT link when <NAME>_HARDWARE=mqtt, otherwise a stub."""
    if os.environ.get(f"{name.upper()}_HARDWARE", "").lower() != "mqtt":
        return StubLink(name)
    from mqtt import MqttClient

    client = MqttClient(
        os.environ.get("MQTT_HOST", "127.0.0.1"),
        int(os.environ.get("MQTT_PORT", "1883")),
        client_id=f"xrpod-pi-{name}-" + os.urandom(3).hex(),
        username=os.environ.get("MQTT_USER"),
        password=os.environ.get("MQTT_PASSWORD"),
        subscriptions=topics,
        on_message=on_message,
    )
    client.is_stub = False
    client.start()
    return client


# --------------------------------------------------------------------------
# Controller
# --------------------------------------------------------------------------
class NodeController:
    """The part of a node's controller that doesn't depend on what the node
    does. Subclasses set the class attributes and add their own commands."""

    name = "node"
    topic_cmd = topic_state = topic_node = topic_error = None
    extra_topics = ()

    def __init__(self, link=None, clock=time.monotonic):
        self.clock = clock
        self._lock = threading.Lock()
        self.node = "unknown"  # "online" / "offline" from the node's last will
        self.node_state, self._state_at = None, None
        self.last_error = None
        self._last_cmd, self._last_sent = None, None
        topics = [self.topic_state, self.topic_node, self.topic_error, *self.extra_topics]
        self.link = link if link is not None else make_link(self.name, topics, self.on_message)

    @property
    def is_stub(self):
        return getattr(self.link, "is_stub", False)

    def _send(self, cmd):
        """Send `cmd` if it changed or it's time to repeat it. A command that
        couldn't be sent is tried again on the next control loop."""
        now = self.clock()
        if cmd == self._last_cmd and now - self._last_sent < CMD_REFRESH_S:
            return
        if self.link.publish(self.topic_cmd, json.dumps(cmd)) is not False:
            self._last_cmd, self._last_sent = dict(cmd), now

    # ---- messages from the node (called on the MQTT thread) ----------------
    def parse_state(self, payload):
        """The node's state message, or None if it isn't a valid one."""
        raise NotImplementedError

    def on_message(self, topic, payload):
        if topic == self.topic_state:
            state = self.parse_state(payload)
            if state is None:
                log.warning("%s: ignoring bad state message", self.name)
                return
            with self._lock:
                self.node_state, self._state_at = state, self.clock()
        elif topic == self.topic_node:
            text = payload.decode("utf-8", "replace").strip() if isinstance(payload, bytes) else str(payload)
            if text in ("online", "offline") and text != self.node:
                log.info("%s: node is %s", self.name, text)
                self.node = text
        elif topic == self.topic_error:
            data = parse_json(payload)
            error = short_str(data.get("error")) if isinstance(data, dict) else None
            self.last_error = error or "unreadable error message"
            log.warning("%s: node reported %s", self.name, self.last_error)

    def fresh_state(self, max_age_s):
        """The node's last state, or None if the node is offline or quiet (it
        turns itself off when it loses us)."""
        with self._lock:
            state, at = self.node_state, self._state_at
        if self.node == "offline" or state is None or self.clock() - at > max_age_s:
            return None
        return state
