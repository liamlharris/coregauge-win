"""Sampler-restart wiring test (agent.py) — RED/GREEN verified 2026-12-12.

The sampler watchdog exists so an unforeseen sampler-thread death (a
BaseException-class event the sampler loop's `except Exception` cannot catch)
never means permanent 503s / frozen data behind a "healthy" process. But the
watchdog is only useful if the RESTARTED sampler is the one HTTP handlers
read. This test drives `agent.main()` in-process with stubs and proves:

  1. when the sampler thread dies, `server.sampler` is swapped to a fresh,
     live instance (handlers read `self.server.sampler` per request — a stale
     reference would serve the dead sampler's frozen/None snapshot forever);
  2. the last good snapshot is carried over, so clients see <=1 tick of
     slightly-old data instead of errors while the fresh sampler collects;
  3. the watchdog's liveness probe follows `server.sampler` (a probe pinned
     to a dead first instance would restart in a storm on every tick);
  4. repeated deaths are handled: death 1 -> restart, death 2 -> restart,
     then quiet (exactly 3 instances for 2 deaths, no storm).

Never touches the real config.json, never binds a port, never prints the
token; agent.log writes are captured, not written.
"""
import os
import sys
import threading
import time
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import agent

PASS = 0
def check(name, cond):
    global PASS
    assert cond, f"FAIL: {name}"
    PASS += 1
    print(f"  ok: {name}")


class StubSampler:
    """Stand-in for agent.Sampler. Instances 1 and 2 'die' 0.3 s after start
    (simulating a BaseException-class thread death); instance 3+ stays alive.
    is_alive() mirrors threading.Thread semantics: True from start() until
    the run body finishes."""
    instances = []

    def __init__(self, config):
        self.config = config
        self.snapshot = None
        self._pc_name = "StubPC"
        self._alive = False
        self._stop = False
        self.thread = None
        StubSampler.instances.append(self)

    def start(self):
        self._alive = True  # Thread.is_alive() is True immediately after start()
        self.thread = threading.Thread(target=self._run, daemon=True,
                                       name=f"stub-sampler-{len(self.instances)}")
        self.thread.start()

    def is_alive(self):
        return self._alive

    def _run(self):
        n = len(self.instances)
        if n == 1:
            self.snapshot = {"v": 1, "tag": "first-good"}
            time.sleep(0.3)
            self._alive = False  # thread death
        elif n == 2:
            time.sleep(0.3)
            self._alive = False  # second death (tests the probe follows server.sampler)
        else:
            while not self._stop:
                time.sleep(0.05)

    def halt(self):
        self._stop = True


class FakeServer:
    """Stand-in for agent.PulseServer: captures itself, runs the test body
    from serve_forever() — no port is ever bound."""
    captured = None

    def __init__(self, addr, handler):
        FakeServer.captured = self
        self.config = None
        self.sampler = None
        self.result = None
        self.error = None

    def serve_forever(self):
        try:
            self.result = _test_body(self)
        except BaseException as e:  # noqa: BLE001 — re-raised outside
            self.error = e


def _wait_for(pred, timeout, desc):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if pred():
            return True
        time.sleep(0.02)
    raise AssertionError(f"timeout waiting for: {desc}")


def _test_body(server):
    stub1 = server.sampler
    assert stub1 is not None, "main() never assigned server.sampler"
    check("main() wires the first sampler into server.sampler",
          stub1 is StubSampler.instances[0])
    _wait_for(lambda: stub1.snapshot is not None, 3.0, "first snapshot collected")
    first_snap = stub1.snapshot

    # stub1 dies ~0.3 s after start; the watchdog must swap server.sampler.
    _wait_for(lambda: not stub1.is_alive(), 3.0, "stub1 thread to die")
    _wait_for(lambda: server.sampler is not stub1, 3.0,
              "server.sampler swap away from the DEAD sampler "
              "(stale reference = handlers serve a frozen snapshot forever)")
    stub2 = server.sampler
    check("restart swaps server.sampler to the fresh instance",
          stub2 is StubSampler.instances[1])
    check("fresh sampler is alive", stub2.is_alive())
    check("last good snapshot carried over (hop 1)", stub2.snapshot == first_snap)

    # stub2 dies too; the probe must follow server.sampler (no restart storm).
    _wait_for(lambda: not stub2.is_alive(), 3.0, "stub2 thread to die")
    _wait_for(lambda: server.sampler is not stub2, 3.0,
              "second restart to land on server.sampler")
    stub3 = server.sampler
    check("second restart also lands on server.sampler",
          stub3 is StubSampler.instances[2])
    check("carried snapshot survives the second hop", stub3.snapshot == first_snap)

    # Give the watchdog several more ticks: exactly 3 instances for 2 deaths.
    time.sleep(1.0)
    check("no restart storm (exactly 3 instances for 2 deaths)",
          len(StubSampler.instances) == 3)
    check("final sampler alive", stub3.is_alive())
    return "OK"


def run():
    StubSampler.instances.clear()
    FakeServer.captured = None
    log_lines = []
    cfg = {"port": 8770, "token": "***", "sampleIntervalSeconds": 1.0}
    # create=True so the RED run (pre-fix agent.py, no such constant) still
    # drives cleanly: the old code just ignores it (watchdog default 15 s ->
    # the body times out on the swap assertion = the bug itself).
    with mock.patch.object(agent, "load_config", return_value=cfg), \
         mock.patch.object(agent, "PulseServer", FakeServer), \
         mock.patch.object(agent, "Sampler", StubSampler), \
         mock.patch.object(agent, "log", log_lines.append), \
         mock.patch.object(agent, "SAMPLER_WATCHDOG_INTERVAL", 0.2, create=True):
        agent.main()
    srv = FakeServer.captured
    assert srv is not None, "FakeServer was never constructed"
    if srv.error is not None:
        raise srv.error
    assert srv.result == "OK", f"test body did not complete: {srv.result!r}"
    for s in StubSampler.instances:
        s.halt()
    print(f"SAMPLER-RESTART WIRING TEST: {PASS}/{PASS} checks passed")


if __name__ == "__main__":
    run()