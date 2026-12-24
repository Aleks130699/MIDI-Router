"""The MIDI helper process (Windows hot-plug fix), exercised on any OS through MR_FAKE_PORTS."""
import json, os, sys, tempfile, time, unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import midi_router as mr   # noqa: E402


def wait(cond, timeout=15):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.path = os.path.join(self.d, "ports.json")
        self.set_ports(["Loop"], ["Loop"])
        os.environ["MR_FAKE_PORTS"] = self.path
        self.addCleanup(os.environ.pop, "MR_FAKE_PORTS", None)
        self.be = mr.ProcBackend(log=lambda s: None, probe_secs=3600, debounce=0.2)
        self.addCleanup(self.be.w.quit)

    def set_ports(self, ins, outs):
        with open(self.path, "w") as f:
            json.dump({"in": ins, "out": outs}, f)

    def test_loopback_through_helper(self):
        got = []
        h_in = self.be.open_in("Loop", got.append)
        h_out = self.be.open_out("Loop")
        h_out.send(bytes([0x90, 36, 100]))
        self.assertTrue(wait(lambda: got == [bytes([0x90, 36, 100])]), got)
        h_in.close(); h_out.close()

    def test_open_missing_port_raises(self):
        with self.assertRaises(OSError):
            self.be.open_in("Nope", lambda d: None)

    def test_new_device_seen_after_change_notification(self):
        self.assertEqual(self.be.ports_in(), ["Loop"])
        self.set_ports(["Loop", "Pad"], ["Loop", "Pad"])        # a device is plugged in; the old helper still has the stale list
        self.assertEqual(self.be.ports_in(), ["Loop"])
        gen = self.be.generation
        self.be.notify_change()
        self.assertTrue(wait(lambda: self.be.generation == gen + 1))
        self.assertEqual(self.be.ports_in(), ["Loop", "Pad"])

    def test_same_list_does_not_swap_unless_forced(self):
        gen = self.be.generation
        self.be.notify_change()
        time.sleep(2.5)
        self.assertEqual(self.be.generation, gen)
        self.be.request_refresh(force_swap=True, immediate=True)
        self.assertTrue(wait(lambda: self.be.generation == gen + 1))

    def test_helper_survives_long_idle(self):
        gen = self.be.generation
        time.sleep(12)                                   # longer than the socket connect timeout
        self.assertTrue(self.be.w.alive)
        self.assertEqual(self.be.generation, gen)
        got = []
        h_in = self.be.open_in("Loop", got.append)
        self.be.open_out("Loop").send(bytes([0x90, 1, 2]))
        self.assertTrue(wait(lambda: got))
        h_in.close()

    def test_helper_crash_is_restarted(self):
        gen = self.be.generation
        self.be.w.proc.kill()
        self.assertTrue(wait(lambda: self.be.generation == gen + 1))
        self.assertEqual(self.be.ports_in(), ["Loop"])

    def test_app_connects_controller_plugged_in_later_and_restores_leds(self):
        app = mr.App(self.be)
        app.set_cfg({"controller": {"in": "Pad", "out": "Pad"},
                     "targets": [{"id": "A", "name": "Prog", "in": "Loop", "out": "Loop"}],
                     "layers": [{"id": "L1", "name": "One", "maps": [
                         {"src": {"type": "note", "num": 36}, "dst": {"target": "A", "type": "note", "num": 60}}]}]}, keep_web=False)
        app.tick()
        self.assertTrue(app.slots["A:in"].connected)
        self.assertFalse(app.slots["c_main:in"].connected)
        # the program reports that its button is lit
        h = self.be.open_out("Loop")
        h.send(bytes([0x90, 60, 127]))
        time.sleep(0.3)
        app.tick()
        self.set_ports(["Loop", "Pad"], ["Loop", "Pad"])
        self.be.notify_change()
        self.assertTrue(wait(lambda: (app.tick() or True) and app.slots["c_main:out"].connected and app.slots["A:in"].connected))
        log = self.path + ".log"

        def lit():
            if not os.path.exists(log):
                return False
            with open(log) as f:
                return "Pad 90247f" in f.read()
        self.assertTrue(wait(lit), "LED state was not restored on the controller")


if __name__ == "__main__":
    unittest.main()
