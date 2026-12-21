import os, sys, time, unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import midi_router as mr   # noqa: E402


def mk(layers, targets=("A", "B"), controls=(), globals_=(), options=None):
    return {"targets": [{"id": t, "name": t} for t in targets], "layers": layers, "controls": list(controls),
            "global_maps": list(globals_), "options": options or {}}


def cc_map(num, target, dnum, ch=None, dch=None, **kw):
    return {"src": {"type": "cc", "ch": ch, "num": num}, "dst": {"target": target, "type": "cc", "ch": dch, "num": dnum}, **kw}


def note_map(num, target, dnum, **kw):
    return {"src": {"type": "note", "num": num}, "dst": {"target": target, "type": "note", "num": dnum}, **kw}


class Rig:
    def __init__(self, cfg):
        self.out, self.logs = [], []
        self.e = mr.Engine(lambda o, d: self.out.append((o, bytes(d))), self.logs.append, clock=self.clock)
        self.t = 100.0
        self.e.apply_cfg(mr.clean_cfg(cfg))
        self.e.set_ctl_connected(True)
        self.out.clear()

    def clock(self):
        return self.t

    def take(self):
        o, self.out[:] = list(self.out), []
        return o


def ctl(e, t, n, v, ch=0):
    e.on_ctl(mr.encode(t, ch, n, v))


class RoutingTests(unittest.TestCase):
    def setUp(self):
        self.cfg = mk([{"id": "L1", "name": "One", "maps": [cc_map(7, "A", 10), note_map(36, "A", 60)]},
                       {"id": "L2", "name": "Two", "maps": [cc_map(7, "B", 20)]}],
                      controls=[{"id": "g1", "type": "note", "num": 1, "action": "goto", "layer": "L1"},
                                {"id": "g2", "type": "note", "num": 2, "action": "goto", "layer": "L2"}])

    def test_layers_route_to_different_programs(self):
        r = Rig(self.cfg)
        ctl(r.e, "cc", 7, 64)
        self.assertEqual(r.take(), [("A", bytes([0xB0, 10, 64]))])
        ctl(r.e, "note", 2, 100)                            # layer button
        r.take()
        ctl(r.e, "cc", 7, 65)
        self.assertEqual(r.take(), [("B", bytes([0xB0, 20, 65]))])

    def test_layer_buttons_light_up(self):
        r = Rig(self.cfg)
        r.e.set_layer("L2", force=True)
        sent = {(o, d) for o, d in r.take() if o == "ctl"}
        self.assertIn(("ctl", bytes([0x90, 1, 0])), sent)          # layer 1 button off (Note On vel 0, which LED controllers accept)
        self.assertIn(("ctl", bytes([0x90, 2, 127])), sent)        # layer 2 button on

    def test_only_active_layer_button_is_lit(self):
        r = Rig(self.cfg)
        for lid, on, off in (("L2", 2, 1), ("L1", 1, 2)):
            r.e.set_layer(lid)
            sent = [d for o, d in r.take() if o == "ctl" and d[0] & 0xF0 in (0x80, 0x90) and d[1] in (1, 2)]
            self.assertEqual(sent[-2:] if len(sent) > 2 else sent, [bytes([0x90, off, 0]), bytes([0x90, on, 127])] if sent[0][1] == off else [bytes([0x90, on, 127]), bytes([0x90, off, 0])])

    def test_note_buttons_and_note_off(self):
        r = Rig(self.cfg)
        ctl(r.e, "note", 36, 100)
        ctl(r.e, "note", 36, 0)
        self.assertEqual(r.take(), [("A", bytes([0x90, 60, 100])), ("A", bytes([0x80, 60, 0]))])

    def test_unmapped_is_dropped(self):
        r = Rig(self.cfg)
        ctl(r.e, "cc", 99, 5)
        self.assertEqual(r.take(), [])


class FeedbackTests(unittest.TestCase):
    def cfg(self, **opt):
        return mk([{"id": "L1", "name": "One", "maps": [note_map(36, "A", 60)]},
                   {"id": "L2", "name": "Two", "maps": [note_map(36, "B", 61), cc_map(7, "B", 20)]}],
                  controls=[{"id": "g1", "type": "note", "num": 1, "action": "goto", "layer": "L1", "led": False},
                            {"id": "g2", "type": "note", "num": 2, "action": "goto", "layer": "L2", "led": False}], options=opt)

    def test_feedback_is_stored_while_layer_inactive_and_replayed(self):
        r = Rig(self.cfg())
        r.e.set_layer("L2")
        r.take()
        r.e.on_target("B", bytes([0x90, 61, 127]))          # program B lights a button while layer 2 is active
        self.assertIn(("ctl", bytes([0x90, 36, 127])), r.take())
        r.e.set_layer("L1")
        out = r.take()
        self.assertIn(("ctl", bytes([0x90, 36, 0])), out)   # layer 1 has no feedback -> LED cleared
        r.e.on_target("A", bytes([0x90, 60, 90]))           # program A lights it while layer 1 is active
        r.take()
        r.e.set_layer("L2")
        self.assertIn(("ctl", bytes([0x90, 36, 127])), r.take())   # stored value of B comes back
        r.e.set_layer("L1")
        self.assertIn(("ctl", bytes([0x90, 36, 90])), r.take())    # and A's value

    def test_feedback_for_inactive_layer_is_not_sent_now(self):
        r = Rig(self.cfg())
        r.e.on_target("B", bytes([0x90, 61, 127]))          # layer 1 active
        self.assertEqual([x for x in r.take() if x[0] == "ctl"], [])
        r.e.set_layer("L2")
        self.assertIn(("ctl", bytes([0x90, 36, 127])), r.take())

    def test_feedback_scaled_back(self):
        c = self.cfg()
        c["layers"][1]["maps"][1]["scale"] = {"out_min": 0, "out_max": 100}
        r = Rig(c)
        r.e.set_layer("L2")
        r.take()
        r.e.on_target("B", bytes([0xB0, 20, 50]))
        self.assertIn(("ctl", bytes([0xB0, 7, 64])), r.take())     # 50 of 100 -> 64 of 127

    def test_clear_unknown_off_keeps_old_leds(self):
        r = Rig(self.cfg(clear_unknown=False))
        r.e.set_layer("L2")
        r.e.on_target("B", bytes([0x90, 61, 127]))
        r.take()
        r.e.set_layer("L1")
        self.assertEqual([x for x in r.take() if x[0] == "ctl"], [])

    def test_echo_remembers_fader_position(self):
        r = Rig(self.cfg())
        r.e.set_layer("L2")
        ctl(r.e, "cc", 7, 90)
        r.e.set_layer("L1")
        r.take()
        r.e.set_layer("L2")
        self.assertIn(("ctl", bytes([0xB0, 7, 90])), r.take())

    def test_faders_unknown_on_new_layer_go_to_zero(self):
        for clear, expect in ((True, [("ctl", bytes([0xB0, 50, 0]))]), (False, [])):
            c = mk([{"id": "L1", "name": "One", "maps": [cc_map(50, "A", 1, echo=False)]}, {"id": "L2", "name": "Two", "maps": []}],
                   options={"clear_faders": clear})
            r = Rig(c)
            ctl(r.e, "cc", 50, 90)                          # the user moves a fader on layer 1
            r.take()
            r.e.set_layer("L2")
            self.assertEqual([x for x in r.take() if x[0] == "ctl"], expect)

    def test_touch_guard_blocks_fight_with_fader(self):
        r = Rig(self.cfg(touch_guard_ms=200))
        r.e.set_layer("L2")
        r.take()
        ctl(r.e, "cc", 7, 90)
        r.take()
        r.e.on_target("B", bytes([0xB0, 20, 10]))           # program answers while the finger is on the fader
        self.assertEqual([x for x in r.take() if x[0] == "ctl"], [])
        r.t += 1.0
        r.e.on_target("B", bytes([0xB0, 20, 11]))
        self.assertIn(("ctl", bytes([0xB0, 7, 11])), r.take())

    def test_controller_reconnect_resends_everything(self):
        r = Rig(self.cfg())
        r.e.on_target("A", bytes([0x90, 60, 127]))
        r.take()
        r.e.set_ctl_connected(False)
        r.e.on_target("A", bytes([0x90, 60, 0]))
        self.assertEqual(r.take(), [])
        r.e.set_ctl_connected(True)
        self.assertIn(("ctl", bytes([0x90, 36, 0])), r.take())     # the program switches it off with Note On vel 0, so do we

    def test_off_is_sent_in_the_form_the_program_uses(self):
        for prog_off, want in ((bytes([0x90, 60, 0]), bytes([0x90, 36, 0])), (bytes([0x80, 60, 0]), bytes([0x80, 36, 0]))):
            r = Rig(self.cfg())
            r.e.on_target("A", bytes([0x90, 60, 127]))
            self.assertIn(("ctl", bytes([0x90, 36, 127])), r.take())
            r.e.on_target("A", prog_off)
            self.assertEqual([x for x in r.take() if x[0] == "ctl"], [("ctl", want)])

    def test_note_off_option_forces_form(self):
        r = Rig(self.cfg(note_off="off"))
        r.e.on_target("A", bytes([0x90, 60, 127]))
        r.e.on_target("A", bytes([0x90, 60, 0]))
        self.assertIn(("ctl", bytes([0x80, 36, 0])), r.take())

    def test_persist_roundtrip(self):
        r = Rig(self.cfg())
        r.e.on_target("A", bytes([0x90, 60, 127]))
        data = r.e.dump()
        r2 = Rig(self.cfg())
        r2.e.apply_cfg(r.e.cfg)
        r2.e.load(data)
        r2.take()
        r2.e.refresh_all()
        self.assertIn(("ctl", bytes([0x90, 36, 127])), r2.take())


class ShiftTests(unittest.TestCase):
    def cfg(self, mode="hold"):
        return mk([{"id": "L1", "name": "One", "maps": [note_map(36, "A", 60), cc_map(7, "A", 10)],
                    "shift_maps": [note_map(36, "B", 70)]},
                   {"id": "L2", "name": "Two", "maps": []}],
                  controls=[{"id": "sh", "type": "note", "num": 8, "action": "shift", "mode": mode},
                            {"id": "hl", "type": "note", "num": 9, "action": "hold_layer", "layer": "L2"},
                            {"id": "nx", "type": "note", "num": 10, "action": "next"},
                            {"id": "pv", "type": "note", "num": 11, "action": "prev"}])

    def test_shift_hold(self):
        r = Rig(self.cfg())
        ctl(r.e, "note", 36, 100)
        ctl(r.e, "note", 8, 127)
        r.take()
        ctl(r.e, "note", 36, 100)                            # shifted: goes to B
        ctl(r.e, "cc", 7, 1)                                 # not in shift maps: falls through to the layer
        ctl(r.e, "note", 8, 0)
        ctl(r.e, "note", 36, 100)
        self.assertEqual([x for x in r.take() if x[0] != "ctl"],
                         [("B", bytes([0x90, 70, 100])), ("A", bytes([0xB0, 10, 1])), ("A", bytes([0x90, 60, 100]))])

    def test_shift_toggle(self):
        r = Rig(self.cfg("toggle"))
        ctl(r.e, "note", 8, 127)
        ctl(r.e, "note", 8, 0)
        self.assertTrue(r.e.shift)
        ctl(r.e, "note", 8, 127)
        ctl(r.e, "note", 8, 0)
        self.assertFalse(r.e.shift)

    def test_hold_layer_returns(self):
        r = Rig(self.cfg())
        ctl(r.e, "note", 9, 127)
        self.assertEqual(r.e.layer, "L2")
        ctl(r.e, "note", 9, 0)
        self.assertEqual(r.e.layer, "L1")

    def test_next_prev_wrap(self):
        r = Rig(self.cfg())
        ctl(r.e, "note", 10, 127)
        ctl(r.e, "note", 10, 0)
        self.assertEqual(r.e.layer, "L2")
        ctl(r.e, "note", 10, 127)
        self.assertEqual(r.e.layer, "L1")
        ctl(r.e, "note", 11, 127)
        self.assertEqual(r.e.layer, "L2")

    def test_shift_led_and_global_maps(self):
        c = self.cfg()
        c["controls"][0]["led"] = True
        c["global_maps"] = [note_map(50, "B", 80)]
        r = Rig(c)
        ctl(r.e, "note", 8, 127)
        self.assertIn(("ctl", bytes([0x90, 8, 127])), r.take())
        ctl(r.e, "note", 50, 90)
        self.assertEqual([x for x in r.take() if x[0] == "B"], [("B", bytes([0x90, 80, 90]))])


class MappingMathTests(unittest.TestCase):
    def test_range_with_offset_and_channel(self):
        c = mk([{"id": "L", "name": "L", "maps": [{"src": {"type": "note", "num": 36, "num_to": 51},
                                                   "dst": {"target": "A", "type": "note", "ch": 3, "num": 0}}]}])
        r = Rig(c)
        ctl(r.e, "note", 40, 99)
        self.assertEqual(r.take(), [("A", bytes([0x92, 4, 99]))])
        ctl(r.e, "note", 52, 99)
        self.assertEqual(r.take(), [])
        r.e.on_target("A", bytes([0x92, 15, 127]))                 # feedback for the last pad of the range
        self.assertIn(("ctl", bytes([0x90, 51, 127])), r.take())

    def test_scale_invert_and_types(self):
        c = mk([{"id": "L", "name": "L", "maps": [
            {"src": {"type": "cc", "num": 1}, "dst": {"target": "A", "type": "cc", "num": 2}, "invert": True},
            {"src": {"type": "cc", "num": 3}, "dst": {"target": "A", "type": "pb"}},
            {"src": {"type": "note", "num": 5}, "dst": {"target": "A", "type": "pc", "num": 9}}]}])
        r = Rig(c)
        ctl(r.e, "cc", 1, 0)
        ctl(r.e, "cc", 3, 127)
        ctl(r.e, "note", 5, 100)
        ctl(r.e, "note", 5, 0)
        self.assertEqual(r.take(), [("A", bytes([0xB0, 2, 127])), ("A", bytes([0xE0, 127, 127])), ("A", bytes([0xC0, 9]))])

    def test_passthrough(self):
        c = mk([{"id": "L", "name": "L", "default_target": "A", "maps": [note_map(1, "B", 1)]}])
        r = Rig(c)
        ctl(r.e, "cc", 55, 12)
        ctl(r.e, "note", 1, 50)
        self.assertEqual(r.take(), [("A", bytes([0xB0, 55, 12])), ("B", bytes([0x90, 1, 50]))])
        r.t += 1.0                                                  # the finger has left the fader
        r.e.on_target("A", bytes([0xB0, 55, 30]))
        self.assertIn(("ctl", bytes([0xB0, 55, 30])), r.take())

    def test_clean_cfg_is_robust(self):
        c = mr.clean_cfg({"layers": "junk", "targets": [None, {"id": "ctl"}], "controls": [5], "artnet": {"rules": [1, {"uni": "x"}]}})
        self.assertEqual(len(c["controllers"][0]["layers"]), 1)
        self.assertNotEqual(c["targets"][0]["id"], "ctl")
        self.assertEqual(c["artnet"]["rules"][0]["uni"], 0)

    def test_learn(self):
        r = Rig(mk([{"id": "L", "name": "L", "maps": []}]))
        r.e.start_learn("controller")
        ctl(r.e, "cc", 21, 5, ch=2)
        self.assertEqual(r.e.learn["msg"], {"t": "cc", "ch": 3, "n": 21, "v": 5, "target": ""})
        self.assertEqual(r.take(), [])


class ArtNetTests(unittest.TestCase):
    def setUp(self):
        self.sent = []
        self.e = mr.Engine(lambda o, d: None, lambda t: None)
        self.a = mr.ArtNet(self.e, lambda o, d: self.sent.append((o, bytes(d))))

    def rules(self, *rs):
        self.a.configure(mr.clean_cfg({"artnet": {"enabled": False, "rules": list(rs)}})["artnet"])

    def test_cc_scaled_and_change_only(self):
        self.rules({"uni": 1, "ch": 10, "count": 2, "dst": {"target": "A", "type": "cc", "ch": 2, "num": 20}})
        self.a.frame(1, bytes(9) + bytes([255, 128]))
        self.assertEqual(self.sent, [("A", bytes([0xB1, 20, 127])), ("A", bytes([0xB1, 21, 64]))])
        self.sent.clear()
        self.a.frame(1, bytes(9) + bytes([255, 128]))
        self.assertEqual(self.sent, [])
        self.a.frame(1, bytes(9) + bytes([0, 128]))
        self.assertEqual(self.sent, [("A", bytes([0xB1, 20, 0]))])

    def test_threshold_note_and_other_universe(self):
        self.rules({"uni": 2, "ch": 1, "mode": "threshold", "threshold": 128, "dst": {"target": "ctl", "type": "note", "ch": 1, "num": 36}})
        self.a.frame(5, bytes([255]))
        self.assertEqual(self.sent, [])
        self.a.frame(2, bytes([0]))                                 # first frame, note stays silent
        self.a.frame(2, bytes([200]))
        self.a.frame(2, bytes([10]))
        self.assertEqual(self.sent, [("c_main", bytes([0x90, 36, 127])), ("c_main", bytes([0x80, 36, 0]))])

    def test_learn_picks_the_moving_channel(self):
        self.e.start_learn("artnet")
        self.a.frame(3, bytes(20))
        self.a.frame(3, bytes(7) + bytes([180]) + bytes(12))
        self.assertEqual(self.e.learn["msg"], {"uni": 3, "ch": 8, "v": 180})


class HotplugTests(unittest.TestCase):
    def setUp(self):
        old = mr.WINDOWS
        mr.WINDOWS = True                       # Windows names carry an index that changes ("loopMIDI To 5")
        self.addCleanup(setattr, mr, "WINDOWS", old)
        self.be = mr.FakeBackend()
        self.app = mr.App(self.be)
        self.app.set_cfg({"controller": {"in": "Launchpad 3", "out": "Launchpad 3"},
                          "targets": [{"id": "A", "name": "Resolume", "in": "loopMIDI From", "out": "loopMIDI To"}],
                          "layers": [{"id": "L1", "name": "One", "maps": [note_map(36, "A", 60)]}]}, keep_web=False)

    def test_connect_without_restart_and_reconnect_restores_leds(self):
        a, be = self.app, self.be
        a.tick()
        self.assertFalse(a.slots["c_main:in"].connected)
        be.ins, be.outs = ["Launchpad 3", "loopMIDI From 4"], ["Launchpad 3", "loopMIDI To 5"]
        a.tick()                                                   # the controller is plugged in while the program runs
        self.assertTrue(a.slots["c_main:in"].connected and a.slots["c_main:out"].connected and a.slots["A:in"].connected)
        be.inject("Launchpad 3", bytes([0x90, 36, 100]))
        self.wait_out("loopMIDI To", bytes([0x90, 60, 100]))
        be.inject("loopMIDI From 4", bytes([0x90, 60, 127]))       # program feedback
        self.wait_out("Launchpad 3", bytes([0x90, 36, 127]))
        be.ins, be.outs = ["loopMIDI From 4"], ["loopMIDI To 5"]   # unplug
        a.tick()
        self.assertFalse(a.slots["c_main:in"].connected)
        be.ins, be.outs = ["Launchpad 4", "loopMIDI From 4"], ["Launchpad 4", "loopMIDI To 5"]   # plug in again, new index
        be.out_log.clear()
        a.tick()
        self.assertTrue(a.slots["c_main:out"].connected)
        self.wait_out("Launchpad 4", bytes([0x90, 36, 127]))       # LED state came back from the store
        kinds = [e["text"] for e in a.mon.since(0)[0]]
        self.assertTrue(any("disconnected" in t for t in kinds))

    def wait_out(self, name, data, timeout=1.0):
        end = __import__("time").time() + timeout
        while __import__("time").time() < end:
            if any(data == d for n, log in self.be.out_log.items() if n.startswith(name.split(" 4")[0]) for d in log):
                return
            __import__("time").sleep(0.01)
        self.fail(f"{data.hex()} not sent to {name}: {self.be.out_log}")

    def test_monitor_records_traffic(self):
        a, be = self.app, self.be
        be.ins, be.outs = ["Launchpad 3"], ["Launchpad 3", "loopMIDI To 5"]
        a.tick()
        be.inject("Launchpad 3", bytes([0x90, 36, 100]))
        self.wait_out("loopMIDI To", bytes([0x90, 60, 100]))
        ev = a.mon.since(0)[0]
        self.assertTrue(any(e["dir"] == "in" and e["port"] == "Controller 1" and "Note On" in e["text"] for e in ev))
        self.assertTrue(any(e["dir"] == "out" and e["port"] == "Resolume" for e in ev))


class MultiControllerTests(unittest.TestCase):
    def cfg(self):
        def ctl(cid, name, tgt, dnum):
            return {"id": cid, "name": name, "in": name, "out": name,
                    "layers": [{"id": cid + "1", "name": "A", "maps": [cc_map(7, tgt, dnum), note_map(36, tgt, 60)]},
                               {"id": cid + "2", "name": "B", "maps": [cc_map(7, "Y" if tgt == "X" else "X", 99)]}],
                    "controls": [{"id": cid + "g", "type": "note", "num": 1, "action": "goto", "layer": cid + "2"},
                                 {"id": cid + "h", "type": "note", "num": 2, "action": "goto", "layer": cid + "1"}]}
        return {"targets": [{"id": "X", "name": "X", "in": "X from", "out": "X to"}, {"id": "Y", "name": "Y", "in": "Y from", "out": "Y to"}],
                "controllers": [ctl("p", "Pad", "X", 10), ctl("q", "Faders", "Y", 20)]}

    def setUp(self):
        self.be = mr.FakeBackend(["Pad", "Faders", "X from", "Y from"], ["Pad", "Faders", "X to", "Y to"])
        self.app = mr.App(self.be)
        self.app.set_cfg(self.cfg(), keep_web=False)
        self.app.tick()

    def out(self, name):
        return self.be.out_log.get(name, [])

    def wait(self, name, data, timeout=1.0):
        end = time.time() + timeout
        while time.time() < end:
            if data in self.out(name):
                return
            time.sleep(0.01)
        self.fail(f"{data.hex()} not sent to {name}: {self.be.out_log}")

    def test_each_controller_has_its_own_mappings(self):
        self.be.inject("Pad", bytes([0xB0, 7, 50]))
        self.be.inject("Faders", bytes([0xB0, 7, 60]))
        self.wait("X to", bytes([0xB0, 10, 50]))
        self.wait("Y to", bytes([0xB0, 20, 60]))

    def test_layer_and_shift_are_per_controller(self):
        self.be.inject("Pad", bytes([0x90, 1, 127]))               # Pad goes to layer B
        end = time.time() + 1
        while self.app.engines["p"].layer != "p2" and time.time() < end:
            time.sleep(0.01)
        self.assertEqual(self.app.engines["p"].layer, "p2")
        self.assertEqual(self.app.engines["q"].layer, "q1")
        self.be.inject("Pad", bytes([0xB0, 7, 33]))                # layer B of the Pad sends to Y with CC 99
        self.be.inject("Faders", bytes([0xB0, 7, 44]))             # the Faders are still on layer A
        self.wait("Y to", bytes([0xB0, 99, 33]))
        self.wait("Y to", bytes([0xB0, 20, 44]))

    def test_feedback_of_a_shared_program_reaches_every_controller(self):
        cfg = self.cfg()
        cfg["controllers"][1]["layers"][0]["maps"] = [note_map(40, "X", 60)]     # both controllers listen to program X, note 60
        self.app.set_cfg(cfg, keep_web=False)
        self.app.tick()
        self.be.inject("X from", bytes([0x90, 60, 127]))
        self.wait("Pad", bytes([0x90, 36, 127]))
        self.wait("Faders", bytes([0x90, 40, 127]))

    def test_one_controller_can_be_unplugged_alone(self):
        self.be.ins, self.be.outs = ["Faders", "X from", "Y from"], ["Faders", "X to", "Y to"]
        self.app.tick()
        self.assertFalse(self.app.slots["c_p:in"].connected)
        self.assertTrue(self.app.slots["c_q:in"].connected)
        self.be.inject("Faders", bytes([0xB0, 7, 61]))
        self.wait("Y to", bytes([0xB0, 20, 61]))

    def test_learn_belongs_to_the_asked_controller(self):
        e = self.app.engines["q"]
        e.start_learn("controller", cid="q")
        self.be.inject("Pad", bytes([0xB0, 5, 1]))
        self.assertIsNone(e.learn["msg"])
        self.be.inject("Faders", bytes([0xB0, 9, 1]))
        self.assertEqual(e.learn["msg"]["n"], 9)

    def test_old_single_controller_config_and_state_are_migrated(self):
        old = {"controller": {"in": "Pad", "out": "Pad"}, "targets": [{"id": "X", "name": "X", "in": "X from", "out": "X to"}],
               "layers": [{"id": "L1", "name": "One", "maps": [note_map(36, "X", 60)]}], "controls": [], "artnet": {"rules": [
                   {"uni": 0, "ch": 1, "dst": {"target": "ctl", "type": "note", "ch": 1, "num": 1}}]}}
        app = mr.App(self.be)
        app.set_cfg(old, keep_web=False)
        c = app.cfg["controllers"]
        self.assertEqual((len(c), c[0]["id"], c[0]["in"], c[0]["layers"][0]["id"]), (1, "main", "Pad", "L1"))
        self.assertEqual(app.cfg["artnet"]["rules"][0]["dst"]["target"], "c_main")
        app.load_state({"layer": "L1", "fb": {"x": {"note:0:36": 127}}})
        app.engines["main"].fb["x"] = app.engines["main"].fb.get("x", {})
        self.assertNotIn("layers", app.cfg)


if __name__ == "__main__":
    unittest.main()
