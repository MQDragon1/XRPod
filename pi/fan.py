"""
XRPod fan control: the Pi side of the ESP32 fan node (esp32/fan-node).
Runs inside agent.py, the same way scent.py runs the scent node.

The node owns the fans (Corsair RS120, 4-pin PWM, daisy-chained) and reads
their tach. The Pi tells it what speed to run over MQTT, using the topics in
docs/subsystems.md:

  Pi   --xrpod/fan/cmd---->  node   {"fan_speed_pct": 60}
  Pi  <--xrpod/fan/state---  node   {"fan_speed_pct", "fan_rpm", "uptime_s"} (retained)
  Pi  <--xrpod/fan/node----  node   "online" / "offline" (retained, last will)
  Pi  <--xrpod/fan/error---  node   {"error": "bad_json"} etc.

The node turns the fans off if it hears nothing for 15 s, so the Pi resends
the current speed at least every CMD_REFRESH_S. The resend happens from the
control loop: if the loop hangs, the commands stop and the node fails safe.

By default this uses a stub link that only logs, so the agent runs on any
machine. On the Pi, set FAN_HARDWARE=mqtt (same broker settings as the scent
node: MQTT_HOST / MQTT_PORT, MQTT_USER / MQTT_PASSWORD).

Bench test with the node, without the rest of the agent:
    FAN_HARDWARE=mqtt python3 fan.py 60 20   # 60% for 20 s, then off
"""

import logging
import sys
import time

from node_link import NodeController, number, parse_json
from node_link import CMD_REFRESH_S, StubLink  # noqa: F401 - used through this module by the tests

log = logging.getLogger("xrpod.fan")

# Must match esp32/fan-node/fan-node.ino and docs/subsystems.md.
TOPIC_CMD = "xrpod/fan/cmd"
TOPIC_STATE = "xrpod/fan/state"
TOPIC_NODE = "xrpod/fan/node"
TOPIC_ERROR = "xrpod/fan/error"

STATE_FRESH_S = 15  # the node publishes its state every 2 s
MAX_RPM = 10_000  # far above any 120 mm fan; anything higher is noise


# --------------------------------------------------------------------------
# Message validation (never trust the network)
# --------------------------------------------------------------------------
def parse_state(payload):
    """The node's state message, or None if it isn't a valid one."""
    data = parse_json(payload)
    if not isinstance(data, dict):
        return None
    pct = number(data.get("fan_speed_pct"))
    rpm = number(data.get("fan_rpm"))
    if pct is None or rpm is None or not 0 <= pct <= 100 or not 0 <= rpm <= MAX_RPM:
        return None
    return {"fan_speed_pct": int(pct), "fan_rpm": int(rpm)}


# --------------------------------------------------------------------------
# Controller
# --------------------------------------------------------------------------
class FanController(NodeController):
    """Keeps the fan node running at the speed the settings ask for."""

    name = "fan"
    topic_cmd, topic_state, topic_node, topic_error = TOPIC_CMD, TOPIC_STATE, TOPIC_NODE, TOPIC_ERROR
    parse_state = staticmethod(parse_state)

    def __init__(self, link=None, clock=time.monotonic):
        super().__init__(link, clock)
        self.speed = 0  # what the Pi last asked for
        self.set_speed(0)

    # ---- commands ----------------------------------------------------------
    def set_speed(self, pct):
        """Run the fans at `pct` (0-100). Call it every control loop."""
        pct = max(0, min(100, int(pct)))
        self._send({"fan_speed_pct": pct})
        if pct != self.speed:
            log.info("fan: %s%%", pct)
        self.speed = pct

    def close(self):
        self._last_cmd = None  # force the final "off" out
        self.set_speed(0)
        self.link.close()

    # ---- status for read_sensors() ------------------------------------------
    def status(self, fake_rpm=0):
        """Fields added to each sensor reading. With the stub link, fan_rpm is
        `fake_rpm`; with the node it's the node's own tach reading, and 0 if
        the node is offline or quiet (it turns the fans off when it loses us)."""
        if self.is_stub:
            return {"fan_rpm": fake_rpm, "fan_node": "stub"}
        state = self.fresh_state(STATE_FRESH_S)
        return {"fan_rpm": state["fan_rpm"] if state else 0, "fan_node": self.node}


def _bench_test(argv):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    pct = int(argv[1]) if len(argv) > 1 else 50
    seconds = float(argv[2]) if len(argv) > 2 else 10
    controller = FanController()
    end = time.monotonic() + seconds
    try:
        while time.monotonic() < end:
            controller.set_speed(pct)  # resends, like the control loop
            print(controller.status(), "| node state:", controller.node_state)
            time.sleep(2)
    finally:
        controller.close()


if __name__ == "__main__":
    _bench_test(sys.argv)
