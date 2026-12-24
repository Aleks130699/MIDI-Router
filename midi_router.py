#!/usr/bin/env python3
"""MIDI Router: one MIDI controller -> many programs (via virtual MIDI ports such as loopMIDI),
with layers, a shift function, stored program feedback, hot-plugging, Art-Net -> MIDI and a live MIDI monitor.

Run:    python midi_router.py            (Python 3.11+ recommended)
Open:   the address printed in the console (default http://127.0.0.1:8092)
Needs:  pip install python-rtmidi         (optional: pystray pillow for the tray icon)
Config: midi_router.json next to this script (as .exe: %APPDATA%\\MidiRouter).
"""
import base64, hmac, json, os, queue, re, secrets, shutil, socket, struct, subprocess, sys, threading, time, uuid, webbrowser
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

VERSION = "0.1.0"
APP_NAME = "MidiRouter"
FROZEN = getattr(sys, "frozen", False)
WINDOWS = os.name == "nt"
LOCK_PORT = 47683                      # local port used to allow only one running copy (unique: ShowControl uses 47654)
DEFAULT_WEB_PORT = 8092                # ShowControl uses 8090
ARTNET_PORT = 6454
WEB_PORT = 0
RES_DIR = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))


def cfg_dir():
    if not FROZEN:
        return os.path.dirname(os.path.abspath(__file__))
    d = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), APP_NAME)
    os.makedirs(d, exist_ok=True)
    return d


CFG_DIR = cfg_dir()
CFG_PATH = os.path.join(CFG_DIR, "midi_router.json")
STATE_PATH = os.path.join(CFG_DIR, "midi_router_state.json")


# ---------------------------------------------------------------- MIDI messages
TYPES = ("note", "cc", "pc", "pb", "cp", "pp")     # note, control change, program change, pitch bend, channel pressure, poly pressure
NONUM = ("pb", "cp")                               # types without a number
FBT = ("note", "cc", "pb", "cp", "pp")             # types a controller can display (LEDs, motor faders, rings)
CONT = ("cc", "pb", "cp", "pp")                    # continuous types
NOTE_NAMES = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")


def vmax(t):
    return 16383 if t == "pb" else 127


def note_name(n):
    return f"{NOTE_NAMES[n % 12]}{n // 12 - 1}"


def decode(raw):
    """bytes -> {"t","ch","n","v","raw"} or None. Channel 0..15; note off = note with v 0."""
    b = bytes(raw)
    if not b or b[0] < 0x80:
        return None
    s = b[0]
    if s == 0xF0:
        return {"t": "sysex", "ch": 0, "n": 0, "v": 0, "raw": b}
    if s >= 0xF0:
        return {"t": "sys", "ch": 0, "n": s, "v": 0, "raw": b}
    k, ch = s & 0xF0, s & 15
    d1 = b[1] if len(b) > 1 else 0
    d2 = b[2] if len(b) > 2 else 0
    if k == 0x80:
        t, n, v = "note", d1, 0
    elif k == 0x90:
        t, n, v = "note", d1, d2
    elif k == 0xA0:
        t, n, v = "pp", d1, d2
    elif k == 0xB0:
        t, n, v = "cc", d1, d2
    elif k == 0xC0:
        t, n, v = "pc", d1, 127
    elif k == 0xD0:
        t, n, v = "cp", 0, d1
    else:
        t, n, v = "pb", 0, d1 | (d2 << 7)
    return {"t": t, "ch": ch, "n": n, "v": v, "raw": b, "off": k == 0x80}


def encode(t, ch, n, v, off80=True):
    """off80: a note with value 0 is sent as Note Off (0x80) instead of Note On velocity 0 (0x90)."""
    ch &= 15
    n = max(0, min(127, int(n)))
    v = max(0, min(vmax(t), int(v)))
    if t == "note":
        return bytes((0x90 | ch, n, v)) if v > 0 or not off80 else bytes((0x80 | ch, n, 0))
    if t == "pp":
        return bytes((0xA0 | ch, n, v))
    if t == "cc":
        return bytes((0xB0 | ch, n, v))
    if t == "pc":
        return bytes((0xC0 | ch, n))
    if t == "cp":
        return bytes((0xD0 | ch, v))
    return bytes((0xE0 | ch, v & 127, (v >> 7) & 127))


def describe(m):
    if m is None:
        return ""
    t, ch, n, v = m["t"], m["ch"] + 1, m["n"], m["v"]
    if t == "note":
        return f"Note {'Off' if v == 0 else 'On'} ch{ch} {note_name(n)} ({n}) vel {v}"
    if t == "cc":
        return f"CC ch{ch} #{n} = {v}"
    if t == "pc":
        return f"Program ch{ch} {n}"
    if t == "pb":
        return f"Pitch bend ch{ch} {v}"
    if t == "cp":
        return f"Pressure ch{ch} {v}"
    if t == "pp":
        return f"Poly pressure ch{ch} {note_name(n)} ({n}) {v}"
    if t == "sysex":
        return f"SysEx {len(m['raw'])} bytes"
    return f"System 0x{n:02X}"


def hexs(b):
    b = bytes(b)
    s = " ".join(f"{x:02X}" for x in b[:24])
    return s + (" \u2026" if len(b) > 24 else "")


def ci(v, lo, hi, default):
    try:
        return max(lo, min(hi, int(v)))
    except (TypeError, ValueError):
        return default


def och(v):
    """optional channel: None / 0 / '' = any, else 1..16"""
    if v in (None, "", 0, "0"):
        return None
    return ci(v, 1, 16, None)


def onum(v, hi=127):
    return None if v in (None, "") else ci(v, 0, hi, None)


def new_id():
    return uuid.uuid4().hex[:8]


def key_str(key):
    return f"{key[0]}:{key[1]}:{key[2]}"


def str_key(s):
    t, ch, n = s.split(":")
    return (t, int(ch), int(n))


# ---------------------------------------------------------------- configuration
ACTIONS = ("goto", "next", "prev", "shift", "hold_layer")
WEB_KEYS = ("http_host", "http_port", "web_password")


def clean_map(d):
    d = d if isinstance(d, dict) else {}
    s = d.get("src") if isinstance(d.get("src"), dict) else {}
    t = d.get("dst") if isinstance(d.get("dst"), dict) else {}
    st = s.get("type") if s.get("type") in TYPES else "cc"
    dt = t.get("type") if t.get("type") in TYPES else st
    sc = d.get("scale") if isinstance(d.get("scale"), dict) else {}
    out = {"id": str(d.get("id") or new_id()), "name": str(d.get("name", ""))[:40], "enabled": bool(d.get("enabled", True)),
           "src": {"type": st, "ch": och(s.get("ch")), "num": 0 if st in NONUM else ci(s.get("num"), 0, 127, 0), "num_to": None},
           "dst": {"target": str(t.get("target", "")), "type": dt, "ch": och(t.get("ch")),
                   "num": None if dt in NONUM else onum(t.get("num"))},
           "scale": {k: onum(sc.get(k), 16383) for k in ("in_min", "in_max", "out_min", "out_max")},
           "invert": bool(d.get("invert", False)),
           "echo": bool(d["echo"]) if isinstance(d.get("echo"), bool) else st in CONT}
    if st not in NONUM and s.get("num_to") not in (None, ""):
        out["src"]["num_to"] = max(out["src"]["num"], ci(s.get("num_to"), 0, 127, out["src"]["num"]))
    return out


def clean_controller(d, cid, n):
    """One physical controller: its own port pair, layers, global mappings and layer/shift buttons."""
    layers, lseen = [], set()
    for L in d.get("layers") or []:
        if not isinstance(L, dict):
            continue
        lid = str(L.get("id") or new_id())
        if lid in lseen:
            lid = new_id()
        lseen.add(lid)
        layers.append({"id": lid, "name": str(L.get("name") or f"Layer {len(layers) + 1}")[:40],
                       "default_target": str(L.get("default_target", "")),
                       "maps": [clean_map(m) for m in L.get("maps") or []],
                       "shift_maps": [clean_map(m) for m in L.get("shift_maps") or []]})
    if not layers:
        layers = [{"id": new_id(), "name": "Layer 1", "default_target": "", "maps": [], "shift_maps": []}]
    controls = []
    for k in d.get("controls") or []:
        if not isinstance(k, dict):
            continue
        t = k.get("type") if k.get("type") in ("note", "cc", "pc") else "note"
        controls.append({"id": str(k.get("id") or new_id()), "name": str(k.get("name", ""))[:40], "type": t, "ch": och(k.get("ch")),
                         "num": ci(k.get("num"), 0, 127, 0), "action": k.get("action") if k.get("action") in ACTIONS else "goto",
                         "layer": str(k.get("layer", "")), "mode": "toggle" if k.get("mode") == "toggle" else "hold",
                         "led": bool(k.get("led", True)), "led_on": ci(k.get("led_on"), 0, 127, 127), "led_off": ci(k.get("led_off"), 0, 127, 0)})
    return {"id": cid, "name": str(d.get("name") or f"Controller {n}")[:40], "in": str(d.get("in", ""))[:200], "out": str(d.get("out", ""))[:200],
            "layers": layers, "global_maps": [clean_map(m) for m in d.get("global_maps") or []], "controls": controls}


def sub_cfg(cfg, cid=""):
    """What one Engine needs from the full config: its controller's layers/maps/buttons plus the shared options."""
    if "controllers" in cfg:
        cs = cfg["controllers"]
        c = next((x for x in cs if x["id"] == cid), cs[0])
        return {"layers": c["layers"], "global_maps": c["global_maps"], "controls": c["controls"], "options": cfg["options"]}
    return cfg


def clean_cfg(raw):
    c = raw if isinstance(raw, dict) else {}
    out = {"http_host": "0.0.0.0" if c.get("http_host") == "0.0.0.0" else "127.0.0.1",
           "http_port": ci(c.get("http_port"), 1, 65535, DEFAULT_WEB_PORT), "web_password": str(c.get("web_password", ""))[:100]}
    seen, targets = set(), []
    for t in c.get("targets") or []:
        if not isinstance(t, dict):
            continue
        tid = str(t.get("id") or new_id())
        if tid in seen or tid in ("ctl", "") or tid.startswith("c_") or ":" in tid:
            tid = new_id()
        seen.add(tid)
        targets.append({"id": tid, "name": str(t.get("name") or f"Program {len(targets) + 1}")[:40],
                        "in": str(t.get("in", ""))[:200], "out": str(t.get("out", ""))[:200]})
    out["targets"] = targets
    raw_ctls = [x for x in c.get("controllers") or [] if isinstance(x, dict)]
    if not raw_ctls:                                   # old config: one controller with layers at the top level
        legacy = c.get("controller") if isinstance(c.get("controller"), dict) else {}
        raw_ctls = [{"id": "main", "name": "Controller 1", "in": legacy.get("in", ""), "out": legacy.get("out", ""),
                     "layers": c.get("layers"), "global_maps": c.get("global_maps"), "controls": c.get("controls")}]
    ctls, cseen = [], set()
    for d in raw_ctls:
        cid = str(d.get("id") or new_id())
        if cid in cseen or ":" in cid:
            cid = new_id()
        cseen.add(cid)
        ctls.append(clean_controller(d, cid, len(ctls) + 1))
    out["controllers"] = ctls
    a = c.get("artnet") if isinstance(c.get("artnet"), dict) else {}
    rules = []
    for r in a.get("rules") or []:
        if not isinstance(r, dict):
            continue
        d = r.get("dst") if isinstance(r.get("dst"), dict) else {}
        dt = d.get("type") if d.get("type") in TYPES else "cc"
        sc = {k: onum(r.get(k), 16383) for k in ("in_min", "in_max", "out_min", "out_max")}
        rules.append({"id": str(r.get("id") or new_id()), "name": str(r.get("name", ""))[:40], "enabled": bool(r.get("enabled", True)),
                      "uni": ci(r.get("uni"), 0, 32767, 0), "ch": ci(r.get("ch"), 1, 512, 1), "count": ci(r.get("count"), 1, 128, 1),
                      "dst": {"target": "c_" + ctls[0]["id"] if d.get("target") == "ctl" else str(d.get("target", "")), "type": dt, "ch": ci(d.get("ch"), 1, 16, 1),
                              "num": 0 if dt in NONUM else ci(d.get("num"), 0, 127, 0)},
                      "mode": "threshold" if r.get("mode") == "threshold" else "continuous",
                      "threshold": ci(r.get("threshold"), 1, 255, 128), **sc})
    out["artnet"] = {"enabled": bool(a.get("enabled", False)), "iface": str(a.get("iface") or "0.0.0.0")[:64], "rules": rules}
    o = c.get("options") if isinstance(c.get("options"), dict) else {}
    out["options"] = {"clear_unknown": bool(o.get("clear_unknown", True)), "clear_faders": bool(o.get("clear_faders", True)), "touch_guard_ms": ci(o.get("touch_guard_ms"), 0, 2000, 150),
                      "pace_ms": ci(o.get("pace_ms"), 0, 50, 1),
                      "note_off": o.get("note_off") if o.get("note_off") in ("auto", "on0", "off") else "auto"}
    return out


# ---------------------------------------------------------------- compiled mappings
class Map:
    """One controller message -> one program message (and back, for feedback)."""
    is_pass = False

    def __init__(self, d):
        s, t, sc = d["src"], d["dst"], d["scale"]
        self.id, self.name, self.enabled, self.echo = d["id"], d["name"], d["enabled"], d["echo"]
        self.last_ch = 0
        self.st, self.sch = s["type"], None if s["ch"] is None else s["ch"] - 1
        self.sn = 0 if self.st in NONUM else s["num"]
        self.sn_to = self.sn if self.st in NONUM or s["num_to"] is None else max(self.sn, s["num_to"])
        self.tgt, self.dt, self.dch = t["target"], t["type"], None if t["ch"] is None else t["ch"] - 1
        self.dn = None if self.dt in NONUM else t["num"]
        self.in_min = sc["in_min"] if sc["in_min"] is not None else 0
        self.in_max = sc["in_max"] if sc["in_max"] is not None else vmax(self.st)
        o0 = sc["out_min"] if sc["out_min"] is not None else 0
        o1 = sc["out_max"] if sc["out_max"] is not None else vmax(self.dt)
        self.out_min, self.out_max = (o1, o0) if d["invert"] else (o0, o1)

    def scale(self, v):
        a, b, c, d = self.in_min, self.in_max, self.out_min, self.out_max
        v = max(min(a, b), min(max(a, b), v))
        r = (v - a) / (b - a) if b != a else 0.0
        return max(0, min(vmax(self.dt), int(round(c + r * (d - c)))))

    def rscale(self, v):
        a, b, c, d = self.in_min, self.in_max, self.out_min, self.out_max
        v = max(min(c, d), min(max(c, d), v))
        r = (v - c) / (d - c) if d != c else 0.0
        return max(0, min(vmax(self.st), int(round(a + r * (b - a)))))

    def match_src(self, m):
        if m["t"] != self.st or (self.sch is not None and m["ch"] != self.sch):
            return False
        return self.st in NONUM or self.sn <= m["n"] <= self.sn_to

    def matches_key(self, key):
        if key[0] != self.st or (self.sch is not None and key[1] != self.sch):
            return False
        return self.st in NONUM or self.sn <= key[2] <= self.sn_to

    def forward(self, m):
        ch = self.dch if self.dch is not None else m["ch"]
        if self.dt in NONUM:
            n = 0
        else:
            n = self.dn + (m["n"] - self.sn) if self.dn is not None else m["n"]
            if not 0 <= n <= 127:
                return None
        v = self.scale(m["v"])
        if self.sch is None:
            self.last_ch = m["ch"]                  # remember the controller's channel for feedback
        if self.dt == "pc" and v == 0:
            return None
        return encode(self.dt, ch, n, v)

    def reverse(self, m):
        """program message -> (type, ch, num, value) as the controller should show it, or None."""
        if self.st == "pc" or m["t"] != self.dt or (self.dch is not None and m["ch"] != self.dch):
            return None
        if self.st in NONUM:
            n = 0
        elif self.dt in NONUM:
            n = self.sn
        elif self.dn is not None:
            off = m["n"] - self.dn
            if not 0 <= off <= self.sn_to - self.sn:
                return None
            n = self.sn + off
        else:
            if not self.sn <= m["n"] <= self.sn_to:
                return None
            n = m["n"]
        if self.sch is not None:
            ch = self.sch
        elif self.dch is None:
            ch = m["ch"]                            # channel is passed through, so it is the controller's channel too
        else:
            ch = self.last_ch
        return (self.st, ch, n, self.rscale(m["v"]))

    def keys(self):
        if self.st == "pc":
            return []
        ch = self.sch if self.sch is not None else 0
        return [(self.st, ch, n) for n in ([0] if self.st in NONUM else range(self.sn, self.sn_to + 1))]


class Pass:
    """Layer fallback: messages nobody maps are passed unchanged to default_target (and its feedback back)."""
    is_pass = True

    def __init__(self, layer):
        self.id, self.tgt = "pt:" + layer.id, layer.default_target


class Layer:
    def __init__(self, d):
        self.id, self.name, self.default_target = d["id"], d["name"], d["default_target"]
        self.maps = [Map(x) for x in d["maps"]]
        self.shift_maps = [Map(x) for x in d["shift_maps"]]


class Control:
    """A controller button that switches layers or acts as shift."""

    def __init__(self, d):
        self.id, self.name, self.t, self.n = d["id"], d["name"], d["type"], d["num"]
        self.ch = None if d["ch"] is None else d["ch"] - 1
        self.action, self.layer, self.mode = d["action"], d["layer"], d["mode"]
        self.led, self.led_on, self.led_off = d["led"] and d["type"] != "pc", d["led_on"], d["led_off"]

    def match(self, m):
        return m["t"] == self.t and m["n"] == self.n and (self.ch is None or m["ch"] == self.ch)

    def key(self):
        return (self.t, self.ch if self.ch is not None else 0, self.n)


class LearnBox:
    """The one pending "learn" request (shared by all controllers and Art-Net)."""

    def __init__(self):
        self.learn = None


# ---------------------------------------------------------------- the routing engine
class Engine:
    """Pure routing logic: no ports, no threads. `send(owner, bytes)` owner is "ctl" or a program id; `log(text)` is for the monitor."""

    def __init__(self, send, log, clock=time.time, learn=None, cid=""):
        self.send_cb, self.log_cb, self.now = send, log, clock
        self.cid, self.lb = cid, learn or LearnBox()
        self.lock = threading.RLock()
        self.cfg = clean_cfg({})
        self.layers, self.lmap, self.globals, self.controls, self.all_maps = [], {}, [], [], []
        self.layer, self.shift, self.mom = None, False, []
        self.fb = {}            # map id (or "pt:<layer>") -> {(type, ch, num): value}   what the programs last told us
        self.sent = {}          # controller keys we have written -> value
        self.off_style = {}     # controller key -> "off" / "on0": how the program itself switches that note off
        self.user_keys = set()  # controller keys the user moved (never blanked on layer change)
        self.last_in = {}       # controller key -> time of the last user move
        self.ctl_ok = False
        self.dirty = False
        self.opt = self.cfg["options"]
        self.apply_cfg(self.cfg)

    @property
    def learn(self):
        return self.lb.learn

    @learn.setter
    def learn(self, v):
        self.lb.learn = v

    # -- helpers
    def send(self, owner, data):
        if owner:
            self.send_cb(owner, data)

    def log(self, text):
        self.log_cb(text)

    def layer_name(self, lid=None):
        L = self.lmap.get(lid or self.layer)
        return L.name if L else ""

    # -- configuration
    def apply_cfg(self, cfg):
        with self.lock:
            self.cfg, self.opt = cfg, cfg["options"]
            sc = sub_cfg(cfg, self.cid)
            self.layers = [Layer(d) for d in sc["layers"]]
            self.lmap = {L.id: L for L in self.layers}
            self.globals = [Map(d) for d in sc["global_maps"]]
            self.controls = [Control(d) for d in sc["controls"]]
            self.all_maps = [m for m in self.globals if m.enabled] + [m for L in self.layers for m in L.maps + L.shift_maps if m.enabled]
            ids = {m.id for m in self.all_maps} | {"pt:" + L.id for L in self.layers}
            self.fb = {k: v for k, v in self.fb.items() if k in ids}
            if self.layer not in self.lmap:
                self.layer = self.layers[0].id
            self.mom = [x for x in self.mom if x[1] in self.lmap]
            self.refresh_all()

    def view(self):
        """Lookup order for controller input: shift maps, layer maps, global maps, pass-through."""
        L = self.lmap.get(self.layer)
        v = []
        if L:
            if self.shift:
                v += L.shift_maps
            v += L.maps
        v += self.globals
        if L and L.default_target:
            v.append(Pass(L))
        return v

    # -- feedback store
    def fb_set(self, mid, key, v):
        self.fb.setdefault(mid, {})[key] = v
        self.dirty = True

    def clear_fb(self, layer_id=None):
        with self.lock:
            if layer_id is None:
                self.fb.clear()
            else:
                L = self.lmap.get(layer_id)
                if L:
                    for m in L.maps + L.shift_maps:
                        self.fb.pop(m.id, None)
                    self.fb.pop("pt:" + L.id, None)
            self.dirty = True
            self.refresh_all()

    def fb_count(self):
        return sum(len(v) for v in self.fb.values())

    def dump(self):
        with self.lock:
            return {"layer": self.layer, "fb": {mid: {key_str(k): v for k, v in d.items()} for mid, d in self.fb.items()}}

    def load(self, data):
        with self.lock:
            try:
                self.fb = {mid: {str_key(k): int(v) for k, v in d.items()} for mid, d in (data.get("fb") or {}).items()}
                if data.get("layer") in self.lmap:
                    self.layer = data["layer"]
            except (ValueError, AttributeError, TypeError):
                self.fb = {}

    # -- what the controller should show
    def ctl_led(self, c):
        if c.action in ("goto", "hold_layer"):
            return c.led_on if self.layer == c.layer else c.led_off
        if c.action == "shift":
            return c.led_on if self.shift else c.led_off
        return None

    def desired(self):
        d = {}
        for e in reversed(self.view()):
            store = self.fb.get(e.id, {})
            if e.is_pass:
                d.update(store)
            elif e.enabled:
                for k in e.keys():
                    d[k] = store.get(k)
                for k, v in store.items():
                    d[k] = v
        for c in self.controls:
            v = self.ctl_led(c) if c.led else None
            if v is not None:
                d[c.key()] = v
        return d

    def value_for(self, key):
        for c in self.controls:
            if c.led and c.key() == key:
                v = self.ctl_led(c)
                if v is not None:
                    return v
        for e in self.view():
            if e.is_pass:
                if key in self.fb.get(e.id, {}):
                    return self.fb[e.id][key]
            elif e.enabled and e.matches_key(key):
                return self.fb.get(e.id, {}).get(key)
        return None

    def put_ctl(self, key, v):
        self.sent[key] = v
        mode = self.opt.get("note_off", "auto")
        if mode == "auto":
            mode = self.off_style.get(key, "on0")
        self.send("ctl", encode(key[0], key[1], key[2], v, off80=(mode == "off")))

    def refresh_all(self):
        """Write the stored state of the active layer to the controller (LEDs, motor faders, rings)."""
        if not self.ctl_ok:
            return
        d = self.desired()
        clear = self.opt["clear_unknown"]
        for key, v in d.items():
            if v is None:
                if not clear:
                    continue
                v = 0
            self.put_ctl(key, v)
        if clear:
            for key in list(self.sent):
                if key not in d and (self.opt["clear_faders"] or key not in self.user_keys) and key[0] in FBT and self.sent[key] != 0:
                    self.put_ctl(key, 0)

    def refresh_key(self, key):
        if not self.ctl_ok:
            return
        v = self.value_for(key)
        if v is None:
            if not self.opt["clear_unknown"]:
                return
            v = 0
        t = self.last_in.get(key)
        if t is not None and (self.now() - t) * 1000 < self.opt["touch_guard_ms"]:
            return                                   # the user is touching this control right now
        if self.sent.get(key) != v:
            self.put_ctl(key, v)

    def set_ctl_connected(self, ok):
        with self.lock:
            self.ctl_ok = ok
            self.sent = {}
            if ok:
                self.refresh_all()

    # -- layers and shift
    def set_layer(self, lid, force=False):
        with self.lock:
            if lid not in self.lmap or (lid == self.layer and not force):
                return
            self.layer = lid
            self.dirty = True
            self.log(f"Layer \u2192 {self.layer_name()}")
            self.refresh_all()

    def cycle(self, step):
        i = next((i for i, L in enumerate(self.layers) if L.id == self.layer), 0)
        self.set_layer(self.layers[(i + step) % len(self.layers)].id)

    def set_shift(self, on):
        with self.lock:
            if on == self.shift:
                return
            self.shift = on
            self.log("Shift " + ("ON" if on else "OFF"))
            self.refresh_all()

    def control(self, c, m):
        pressed = m["v"] > 0
        a = c.action
        if a == "goto" and pressed:
            self.set_layer(c.layer)
        elif a == "next" and pressed:
            self.cycle(1)
        elif a == "prev" and pressed:
            self.cycle(-1)
        elif a == "shift":
            if c.mode == "toggle":
                if pressed:
                    self.set_shift(not self.shift)
            else:
                self.set_shift(pressed)
        elif a == "hold_layer":
            if pressed:
                self.mom.append((c.id, self.layer))
                self.set_layer(c.layer)
            else:
                for i, (cid, prev) in enumerate(self.mom):
                    if cid == c.id:
                        del self.mom[i]
                        self.set_layer(prev)
                        break

    # -- learn (fill a field from the next message)
    def start_learn(self, src, tid=None, cid=""):
        with self.lock:
            self.learn = {"id": int(time.time() * 1000) % 10 ** 9, "from": src, "tid": tid or "", "cid": cid or "", "msg": None}
            return self.learn["id"]

    def cancel_learn(self):
        with self.lock:
            self.learn = None

    def learn_take(self, src, m, tid=None):
        L = self.learn
        if not L or L["msg"] is not None or L["from"] != src or m["t"] in ("sys", "sysex"):
            return False
        if src == "target" and L["tid"] and L["tid"] != tid:
            return False
        if src == "controller" and L.get("cid") and L["cid"] != self.cid:
            return False
        if m["t"] == "note" and m["v"] == 0:
            return False
        L["msg"] = {"t": m["t"], "ch": m["ch"] + 1, "n": m["n"], "v": m["v"], "target": tid or ""}
        return True

    # -- input from the controller
    def on_ctl(self, data):
        m = decode(data)
        if m is None or m["t"] == "sys":
            return
        with self.lock:
            if self.learn_take("controller", m):
                return
            L = self.lmap.get(self.layer)
            if m["t"] == "sysex":
                if L and L.default_target:
                    self.send(L.default_target, m["raw"])
                return
            key = (m["t"], m["ch"], m["n"])
            for c in self.controls:
                if c.match(m):
                    self.control(c, m)
                    return
            if m["t"] in CONT:                       # faders and knobs: do not fight the user's hand; buttons must light up at once
                self.last_in[key] = self.now()
                self.user_keys.add(key)
                self.sent[key] = m["v"]
            mp = next((x for x in self.view() if not x.is_pass and x.enabled and x.match_src(m)), None)
            if mp is not None:
                out = mp.forward(m)
                if out:
                    self.send(mp.tgt, out)
                if mp.echo and m["t"] in FBT:
                    self.fb_set(mp.id, key, m["v"])
            elif L and L.default_target:
                self.send(L.default_target, m["raw"])

    # -- feedback from a program
    def on_target(self, tid, data):
        m = decode(data)
        if m is None:
            return
        with self.lock:
            if self.learn_take("target", m, tid):
                return
            if m["t"] not in FBT:
                return
            changed, claimed = set(), False
            for mp in self.all_maps:
                if mp.tgt != tid:
                    continue
                r = mp.reverse(m)
                if r is not None:
                    claimed = True
                    self.fb_set(mp.id, r[:3], r[3])
                    changed.add(r[:3])
            if not claimed:
                key = (m["t"], m["ch"], m["n"])
                for L in self.layers:
                    if L.default_target == tid:
                        self.fb_set("pt:" + L.id, key, m["v"])
                        changed.add(key)
            if m["t"] == "note" and m["v"] == 0:                  # remember the form of "off" the program uses
                for key in changed:
                    if key[0] == "note":
                        self.off_style[key] = "off" if m.get("off") else "on0"
            for key in changed:
                self.refresh_key(key)

    def status(self):
        with self.lock:
            return {"id": self.layer, "name": self.layer_name(), "shift": self.shift, "fb": self.fb_count()}


# ---------------------------------------------------------------- MIDI backends
def norm_port(name):
    """Port names change when other devices come and go (Windows adds an index, ALSA a client:port); compare without it."""
    n = name
    if WINDOWS:
        n = re.sub(r"\s+\d+$", "", n)
    else:
        n = re.sub(r"\s+\d+:\d+$", "", n)
    return n.strip().lower()


def find_port(want, listing, taken=()):
    if not want:
        return None
    for p in listing:
        if p == want and p not in taken:
            return p
    w = norm_port(want)
    for p in listing:
        if norm_port(p) == w and p not in taken:
            return p
    return None


class RtBackend:
    def __init__(self):
        import rtmidi
        self.rt = rtmidi
        self.error = ""

    def ports_in(self):
        m = self.rt.MidiIn()
        try:
            return list(m.get_ports())
        finally:
            del m

    def ports_out(self):
        m = self.rt.MidiOut()
        try:
            return list(m.get_ports())
        finally:
            del m

    def open_in(self, name, cb):
        m = self.rt.MidiIn()
        ports = list(m.get_ports())
        if name not in ports:
            raise OSError("port disappeared")
        m.ignore_types(False, True, True)          # keep SysEx, drop clock and active sensing
        m.open_port(ports.index(name))
        m.set_callback(lambda ev, data=None: cb(bytes(ev[0])))

        class H:
            def close(self_):
                try:
                    m.cancel_callback()
                    m.close_port()
                finally:
                    del self_

        return H()

    def open_out(self, name):
        m = self.rt.MidiOut()
        ports = list(m.get_ports())
        if name not in ports:
            raise OSError("port disappeared")
        m.open_port(ports.index(name))

        class H:
            def send(self_, b):
                m.send_message(list(b))

            def close(self_):
                m.close_port()

        return H()


class NullBackend:
    """No MIDI library: the web UI still starts and shows what is missing."""

    def __init__(self, error):
        self.error = error

    def ports_in(self):
        return []

    ports_out = ports_in

    def open_in(self, name, cb):
        raise OSError(self.error)

    open_out = open_in


class FakeBackend:
    """In-memory MIDI ports for tests and for `--demo`."""

    def __init__(self, ins=(), outs=()):
        self.error = ""
        self.ins, self.outs = list(ins), list(outs)
        self.in_cb, self.out_log = {}, {}

    def ports_in(self):
        return list(self.ins)

    def ports_out(self):
        return list(self.outs)

    def open_in(self, name, cb):
        self.in_cb[name] = cb
        be = self

        class H:
            def close(self_):
                be.in_cb.pop(name, None)

        return H()

    def open_out(self, name):
        log = self.out_log.setdefault(name, [])

        class H:
            def send(self_, b):
                log.append(bytes(b))

            def close(self_):
                pass

        return H()

    def inject(self, name, data):
        cb = self.in_cb.get(name)
        if cb:
            cb(bytes(data))


# ---------------------------------------------------------------- MIDI in a helper process (Windows)
# WinMM, which python-rtmidi uses on Windows, builds its device list when the process starts, so a controller plugged in
# later (or a loopMIDI port created later) may stay invisible until the program is restarted. A fresh helper process always
# sees the current devices: the router watches for device changes, starts a fresh helper, and switches to it if the list differs.
def send_frame(sock, lock, typ, payload=b""):
    with lock:
        sock.sendall(struct.pack(">IB", len(payload), ord(typ)) + payload)


def recv_exact(sock, n):
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            return None
        buf += chunk
    return buf


def recv_frame(sock):
    try:
        head = recv_exact(sock, 5)
        if head is None:
            return None
        n, t = struct.unpack(">IB", head)
        body = recv_exact(sock, n) if n else b""
        return None if body is None else (chr(t), body)
    except OSError:
        return None


class FileFakeBackend(FakeBackend):
    """Test double for the helper: the port list is read once at start (like WinMM) and bytes written to a port come back on the input of the same name."""

    def __init__(self, path):
        d = json.load(open(path, encoding="utf-8"))
        super().__init__(d["in"], d["out"])
        self.path = path

    def open_in(self, name, cb):
        if name not in self.ins:
            raise OSError("no such MIDI input")
        return super().open_in(name, cb)

    def open_out(self, name):
        if name not in self.outs:
            raise OSError("no such MIDI output")
        h, be = super().open_out(name), self

        class H:
            def send(self_, b):
                h.send(b)
                with open(be.path + ".log", "a", encoding="utf-8") as f:
                    f.write(name + " " + bytes(b).hex() + "\n")
                be.inject(name, b)

            def close(self_):
                h.close()
        return H()


def worker_main(port, token):
    """Runs in the helper process: owns the real MIDI ports, talks to the router over a local socket."""
    err = ""
    try:
        be = FileFakeBackend(os.environ["MR_FAKE_PORTS"]) if os.environ.get("MR_FAKE_PORTS") else RtBackend()
        lists = {"in": be.ports_in(), "out": be.ports_out()}
    except Exception as e:
        be, lists, err = None, {"in": [], "out": []}, str(e) or "MIDI library error"
    sock = socket.create_connection(("127.0.0.1", port), 10)
    sock.settimeout(None)                                # the connect timeout must not turn an idle minute into a "disconnect"
    lock = threading.Lock()
    send_frame(sock, lock, "H", token.encode())
    send_frame(sock, lock, "P", json.dumps({**lists, "error": err}).encode())
    handles = {}

    def on_midi(sid, data):
        try:
            send_frame(sock, lock, "M", sid.to_bytes(2, "big") + bytes(data))
        except OSError:
            os._exit(0)

    while True:
        fr = recv_frame(sock)
        if fr is None or fr[0] == "Q":
            break
        t, p = fr
        sid = int.from_bytes(p[:2], "big")
        if t in "IO":
            try:
                if be is None:
                    raise OSError(err)
                name = p[2:].decode("utf-8")
                handles[sid] = be.open_in(name, lambda d, sid=sid: on_midi(sid, d)) if t == "I" else be.open_out(name)
                send_frame(sock, lock, "R", p[:2] + b"\x01")
            except Exception as e:
                send_frame(sock, lock, "R", p[:2] + b"\x00" + (str(e) or "cannot open port").encode("utf-8")[:200])
        elif t == "C":
            h = handles.pop(sid, None)
            try:
                h and h.close()
            except Exception:
                pass
        elif t == "D":
            h = handles.get(sid)
            try:
                h and h.send(p[2:])
            except Exception:
                pass
    os._exit(0)


def worker_cmd(port, token):
    base = [sys.executable] if FROZEN else [sys.executable, os.path.abspath(__file__)]
    return base + ["--midi-worker", str(port), token]


class HostWorker:
    """The router's side of one helper process."""

    def __init__(self, proc, sock, token):
        self.proc, self.sock, self.token = proc, sock, token
        self.lock = threading.Lock()
        self.alive, self.ready = True, threading.Event()
        self.ports, self.error = {"in": [], "out": []}, ""
        self.handlers, self.waiters, self.next_id = {}, {}, 1
        self.authed = False
        threading.Thread(target=self.read_loop, daemon=True).start()

    def read_loop(self):
        while True:
            fr = recv_frame(self.sock)
            if fr is None:
                break
            t, p = fr
            if t == "H":
                self.authed = hmac.compare_digest(p, self.token.encode())
                if not self.authed:
                    break
            elif not self.authed:
                break
            elif t == "P":
                d = json.loads(p.decode("utf-8"))
                self.ports, self.error = {"in": d["in"], "out": d["out"]}, d.get("error", "")
                self.ready.set()
            elif t == "M":
                cb = self.handlers.get(int.from_bytes(p[:2], "big"))
                if cb:
                    try:
                        cb(p[2:])
                    except Exception:
                        pass
            elif t == "R":
                w = self.waiters.get(int.from_bytes(p[:2], "big"))
                if w:
                    w[1].append((p[2:3] == b"\x01", p[3:].decode("utf-8", "replace")))
                    w[0].set()
        self.alive = False
        self.ready.set()
        for w in list(self.waiters.values()):
            w[0].set()

    def send(self, typ, payload=b""):
        if not self.alive:
            raise OSError("MIDI helper is not running")
        try:
            send_frame(self.sock, self.lock, typ, payload)
        except OSError:
            self.alive = False
            raise OSError("MIDI helper is not running")

    def open(self, kind, name, cb=None):
        sid, self.next_id = self.next_id, (self.next_id % 65000) + 1
        ev, res = threading.Event(), []
        self.waiters[sid] = (ev, res)
        if cb:
            self.handlers[sid] = cb
        try:
            self.send(kind, sid.to_bytes(2, "big") + name.encode("utf-8"))
            if not ev.wait(5) or not res:
                raise OSError("MIDI helper did not answer")
            if not res[0][0]:
                raise OSError(res[0][1])
        except Exception:
            self.handlers.pop(sid, None)
            raise
        finally:
            self.waiters.pop(sid, None)
        w = self
        sidb = sid.to_bytes(2, "big")

        class H:
            def send(self_, b):
                w.send("D", sidb + bytes(b))

            def close(self_):
                w.handlers.pop(sid, None)
                try:
                    w.send("C", sidb)
                except OSError:
                    pass
        return H()

    def quit(self):
        try:
            self.send("Q")
        except OSError:
            pass
        self.alive = False
        try:
            self.sock.close()
        except OSError:
            pass
        threading.Timer(3, lambda: self.proc.poll() is None and self.proc.kill()).start()


def spawn_worker(timeout=20):
    token = secrets.token_hex(8)
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    flags = 0x08000000 if WINDOWS else 0                 # CREATE_NO_WINDOW
    proc = subprocess.Popen(worker_cmd(srv.getsockname()[1], token), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, creationflags=flags)
    try:
        srv.settimeout(timeout)
        conn, _ = srv.accept()
    except OSError:
        proc.kill()
        raise OSError("MIDI helper did not start")
    finally:
        srv.close()
    conn.settimeout(None)
    w = HostWorker(proc, conn, token)
    if not w.ready.wait(timeout) or not w.alive:
        w.quit()
        raise OSError("MIDI helper did not start")
    return w


class ProcBackend:
    """Same interface as RtBackend, but the real MIDI ports live in a helper process that is replaced when the devices change."""

    def __init__(self, log=None, probe_secs=30, debounce=1.5):
        self.log, self.probe_secs, self.debounce = log or print, probe_secs, debounce
        self.error, self.generation = "", 0
        self.w = spawn_worker()
        self.error = self.w.error
        self.changed_at, self.force_swap, self.immediate = 0.0, False, False
        threading.Thread(target=self.manage, daemon=True).start()

    def ports_in(self):
        return list(self.w.ports["in"])

    def ports_out(self):
        return list(self.w.ports["out"])

    def open_in(self, name, cb):
        return self.w.open("I", name, cb)

    def open_out(self, name):
        return self.w.open("O", name)

    def notify_change(self):
        self.changed_at = time.time()

    def request_refresh(self, force_swap=False, immediate=True):
        """force_swap: restart the helper even if the port list looks the same (reconnect everything)."""
        self.force_swap, self.immediate = self.force_swap or force_swap, self.immediate or immediate
        self.changed_at = self.changed_at or time.time()

    def swap(self, new):
        old, self.w = self.w, new
        self.error = new.error
        self.generation += 1
        old.quit()

    def manage(self):
        last = time.time()
        while True:
            time.sleep(0.25)
            now = time.time()
            if not self.w.alive:
                try:
                    self.log("MIDI helper stopped, restarting it")
                    self.swap(spawn_worker())
                except Exception as e:
                    self.error = str(e)
                    time.sleep(3)
                last = time.time()
                continue
            due = self.immediate or (self.changed_at and now - self.changed_at >= self.debounce) or now - last >= self.probe_secs
            if not due:
                continue
            force, self.force_swap, self.immediate, self.changed_at, last = self.force_swap, False, False, 0.0, now
            try:
                probe = spawn_worker()
            except Exception as e:
                self.error = str(e)
                continue
            if force or probe.ports != self.w.ports:
                self.log("MIDI devices changed: ports refreshed")
                self.swap(probe)
            else:
                probe.quit()


def watch_device_changes(callback):
    """Windows only: calls callback() whenever Windows reports that a device appeared or went away."""
    import ctypes
    from ctypes import wintypes
    user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
    LRESULT = ctypes.c_ssize_t
    WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

    class WNDCLASS(ctypes.Structure):
        _fields_ = [("style", wintypes.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
                    ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HANDLE), ("hCursor", wintypes.HANDLE),
                    ("hbrBackground", wintypes.HANDLE), ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR)]
    user32.DefWindowProcW.restype = LRESULT
    user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASS)]
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_int, ctypes.c_int,
                                       ctypes.c_int, ctypes.c_int, wintypes.HWND, wintypes.HANDLE, wintypes.HINSTANCE, wintypes.LPVOID]
    user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
    kernel32.GetModuleHandleW.restype = wintypes.HINSTANCE

    def proc(hwnd, msg, wp, lp):
        if msg == 0x0219 and wp in (0x0007, 0x8000, 0x8004):     # WM_DEVICECHANGE: devnodes changed / arrival / removal
            callback()
        return user32.DefWindowProcW(hwnd, msg, wp, lp)
    cb = WNDPROC(proc)
    wc = WNDCLASS()
    wc.lpfnWndProc, wc.hInstance, wc.lpszClassName = cb, kernel32.GetModuleHandleW(None), "MidiRouterDeviceWatch"
    user32.RegisterClassW(ctypes.byref(wc))
    user32.CreateWindowExW(0, wc.lpszClassName, wc.lpszClassName, 0, 0, 0, 0, 0, None, None, wc.hInstance, None)
    msg = wintypes.MSG()
    while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
        user32.TranslateMessage(ctypes.byref(msg))
        user32.DispatchMessageW(ctypes.byref(msg))


class Slot:
    """One port connection (input or output) that is opened and closed as the device comes and goes."""

    def __init__(self, key, kind, label):
        self.key, self.kind, self.label = key, kind, label
        self.want, self.raw, self.h, self.q, self.error = "", "", None, None, ""

    @property
    def connected(self):
        return self.h is not None

    def close(self):
        h, self.h = self.h, None
        q, self.q = self.q, None
        if q is not None:
            q.put(None)
        if h is not None:
            try:
                h.close()
            except Exception:
                pass
        self.raw = ""

    def open(self, backend, raw, on_msg, pace):
        self.close()
        if self.kind == "in":
            self.h = backend.open_in(raw, on_msg)
        else:
            h = backend.open_out(raw)
            q = queue.Queue()

            def pump():
                while True:
                    b = q.get()
                    if b is None:
                        break
                    try:
                        h.send(b)
                    except Exception:
                        pass
                    p = pace()
                    if p:
                        time.sleep(p)
            threading.Thread(target=pump, daemon=True).start()
            self.h, self.q = h, q
        self.raw, self.error = raw, ""

    def send(self, b):
        q = self.q
        if q is None:
            return False
        q.put(bytes(b))
        return True


# ---------------------------------------------------------------- monitor
class Monitor:
    def __init__(self, size=3000):
        self.lock = threading.Lock()
        self.q, self.id = deque(maxlen=size), 0
        self.counts, self.rates = {}, {}
        self.tick_t = time.time()

    def add(self, dirn, port, data=None, text=""):
        with self.lock:
            self.id += 1
            m = decode(data) if data is not None else None
            self.q.append({"id": self.id, "ts": round(time.time(), 3), "dir": dirn, "port": port,
                           "hex": hexs(data) if data is not None else "", "text": text or describe(m)})
            if dirn in ("in", "out"):
                k = (port, dirn)
                self.counts[k] = self.counts.get(k, 0) + 1

    def since(self, last, limit=500):
        with self.lock:
            out = [e for e in self.q if e["id"] > last]
            return out[-limit:], self.id

    def sample(self):
        with self.lock:
            now = time.time()
            dt = max(0.2, now - self.tick_t)
            self.rates = {k: round(v / dt) for k, v in self.counts.items()}
            self.counts, self.tick_t = {}, now

    def rate(self, port, dirn):
        return self.rates.get((port, dirn), 0)


# ---------------------------------------------------------------- Art-Net -> MIDI
class ArtNet:
    """Listens for ArtDMX and turns channel values into MIDI messages (only when a value changes)."""

    def __init__(self, engine, send):
        self.e, self.send = engine, send
        self.lock = threading.Lock()
        self.rules, self.last, self.unis = [], {}, {}
        self.sock, self.stop_evt, self.bound = None, None, None
        self.error = ""

    def configure(self, acfg):
        with self.lock:
            self.rules = [r for r in acfg["rules"] if r["enabled"]]
            self.last = {}
        want = (acfg["iface"]) if acfg["enabled"] else None
        if want != self.bound:
            self.stop()
            if want:
                self.start(want)

    def start(self, iface):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            s.bind((iface if os.name == "nt" else "0.0.0.0", ARTNET_PORT))
            s.settimeout(0.5)
        except OSError as e:
            self.error, self.bound = f"Art-Net: {e}", None
            return
        self.error, self.bound, self.sock = "", iface, s
        self.stop_evt = threading.Event()
        threading.Thread(target=self.run, args=(s, self.stop_evt), daemon=True).start()

    def stop(self):
        if self.stop_evt:
            self.stop_evt.set()
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass
        self.sock, self.stop_evt, self.bound = None, None, None
        with self.lock:
            self.unis = {}

    def run(self, sock, stop):
        while not stop.is_set():
            try:
                data, addr = sock.recvfrom(1024)
            except socket.timeout:
                continue
            except OSError:
                break
            if len(data) < 18 or data[:8] != b"Art-Net\x00" or (data[8] | data[9] << 8) != 0x5000:
                continue
            uni = data[14] | ((data[15] & 0x7F) << 8)
            self.frame(uni, bytes(data[18:18 + min(512, (data[16] << 8) | data[17])]), addr[0])

    def frame(self, uni, dmx, src="", now=None):
        now = now or time.time()
        with self.lock:
            st = self.unis.setdefault(uni, {"cnt": 0, "t0": now, "fps": 0.0, "frame": b"", "src": "", "last": now})
            prev, st["frame"], st["src"], st["last"] = st["frame"], dmx, src, now
            st["cnt"] += 1
            if now - st["t0"] >= 1:
                st["fps"], st["cnt"], st["t0"] = st["cnt"] / (now - st["t0"]), 0, now
            rules = [r for r in self.rules if r["uni"] == uni]
        L = self.e.learn
        if L and L["from"] == "artnet" and L["msg"] is None and prev:
            best = max(range(min(len(prev), len(dmx))), key=lambda i: abs(dmx[i] - prev[i]), default=None)
            if best is not None and abs(dmx[best] - prev[best]) >= 8:
                L["msg"] = {"uni": uni, "ch": best + 1, "v": dmx[best]}
        for r in rules:
            self.apply(r, dmx)

    @staticmethod
    def value(r, dv):
        dt = r["dst"]["type"]
        o0 = r["out_min"] if r["out_min"] is not None else 0
        o1 = r["out_max"] if r["out_max"] is not None else vmax(dt)
        if r["mode"] == "threshold":
            return o1 if dv >= r["threshold"] else 0
        a = r["in_min"] if r["in_min"] is not None else 0
        b = r["in_max"] if r["in_max"] is not None else 255
        dv = max(min(a, b), min(max(a, b), dv))
        k = (dv - a) / (b - a) if b != a else 0.0
        return max(0, min(vmax(dt), int(round(o0 + k * (o1 - o0)))))

    def apply(self, r, dmx):
        d = r["dst"]
        for i in range(r["count"]):
            c = r["ch"] - 1 + i
            out = self.value(r, dmx[c] if c < len(dmx) else 0)
            k = (r["id"], i)
            with self.lock:
                first = k not in self.last
                if self.last.get(k) == out:
                    continue
                self.last[k] = out
            n = d["num"] + i
            if d["type"] not in NONUM and n > 127:
                continue
            if (d["type"] == "pc" and out == 0) or (d["type"] == "note" and out == 0 and first):
                continue                       # a program change fires on "on" only; no note-off for a note that never started
            self.send(d["target"], encode(d["type"], d["ch"] - 1, n, out))


# ---------------------------------------------------------------- the application
class App:
    def __init__(self, backend):
        self.backend = backend
        self.mon = Monitor()
        self.lb = LearnBox()
        self.engines = {}                      # controller id -> Engine
        self.artnet = ArtNet(self.lb, self.route_out)
        self.slots, self.cfg = {}, clean_cfg({})
        self.ports_in, self.ports_out, self.scan_error = [], [], ""
        self.rev, self.gen = 1, 0
        self.wake = threading.Event()
        self.names = {}

    def first_engine(self):
        return next(iter(self.engines.values()), None)

    def make_engine(self, cid):
        def send(owner, data):
            self.route_out("c_" + cid if owner == "ctl" else owner, data)
        return Engine(send, lambda text: self.sys_log(f"{self.names.get('c_' + cid, cid)}: {text}"), learn=self.lb, cid=cid)

    # -- plumbing
    def sys_log(self, text):
        self.mon.add("sys", "Router", None, text)

    def pace(self):
        return self.cfg["options"]["pace_ms"] / 1000.0

    def route_out(self, owner, data):
        s = self.slots.get(owner + ":out")
        if s is not None and s.send(data):
            self.mon.add("out", self.names.get(owner, owner), data)

    def on_in(self, owner, data):
        self.mon.add("in", self.names.get(owner, owner), data)
        if owner.startswith("c_"):
            e = self.engines.get(owner[2:])
            if e is not None:
                e.on_ctl(data)
        else:
            for e in list(self.engines.values()):          # every controller may show feedback of a shared program
                e.on_target(owner, data)

    # -- configuration
    def set_cfg(self, new, keep_web=True):
        c = clean_cfg(new)
        if keep_web:
            for k in WEB_KEYS:
                c[k] = self.cfg[k]
        self.cfg = c
        self.names = {**{t["id"]: t["name"] for t in c["targets"]}, **{"c_" + x["id"]: x["name"] for x in c["controllers"]}}
        want = {}
        for x in c["controllers"]:
            want["c_" + x["id"] + ":in"], want["c_" + x["id"] + ":out"] = x["in"], x["out"]
        for t in c["targets"]:
            want[t["id"] + ":in"], want[t["id"] + ":out"] = t["in"], t["out"]
        for k in list(self.slots):
            if k not in want:
                self.slots.pop(k).close()
        for k, w in want.items():
            s = self.slots.get(k)
            if s is None:
                s = self.slots[k] = Slot(k, k.split(":")[1], self.names.get(k.split(":")[0], k))
            s.label = self.names.get(k.split(":")[0], k)
            if s.want != w:
                s.want = w
                s.close()
                s.error = ""
        ids = [x["id"] for x in c["controllers"]]
        for cid in list(self.engines):
            if cid not in ids:
                del self.engines[cid]
        for cid in ids:
            if cid not in self.engines:
                self.engines[cid] = self.make_engine(cid)
        for e in self.engines.values():
            e.apply_cfg(c)
        self.artnet.configure(c["artnet"])
        self.rev += 1
        self.wake.set()

    def save(self):
        tmp = CFG_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.cfg, f, indent=2, ensure_ascii=False)
        os.replace(tmp, CFG_PATH)

    def save_state(self):
        engines = list(self.engines.items())
        if any(e.dirty for _, e in engines):
            data = {"controllers": {cid: e.dump() for cid, e in engines}}
            for _, e in engines:
                e.dirty = False
            tmp = STATE_PATH + ".tmp"
            try:
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(data, f)
                os.replace(tmp, STATE_PATH)
            except OSError:
                pass

    def load_state(self, data):
        if not isinstance(data, dict):
            return
        if "controllers" in data and isinstance(data["controllers"], dict):
            for cid, d in data["controllers"].items():
                if cid in self.engines:
                    self.engines[cid].load(d)
        elif self.first_engine() is not None:              # state file of the single-controller version
            self.first_engine().load(data)

    def mark_dirty(self):
        for e in self.engines.values():
            e.dirty = True

    # -- hot-plug
    def tick(self):
        try:
            ins, outs = self.backend.ports_in(), self.backend.ports_out()
            self.scan_error = ""
        except Exception as e:
            self.scan_error = str(e)
            return
        self.ports_in, self.ports_out = ins, outs
        gen = getattr(self.backend, "generation", 0)
        if gen != self.gen:                              # the MIDI helper was replaced: every open port is gone
            self.gen = gen
            for s in self.slots.values():
                if s.connected:
                    s.close()
                    self.after_change(s, False)
        taken = {"in": set(), "out": set()}
        for s in self.slots.values():
            if s.connected:
                taken[s.kind].add(s.raw)
        for s in list(self.slots.values()):
            lst = ins if s.kind == "in" else outs
            if s.connected and norm_port(s.raw) not in {norm_port(p) for p in lst}:
                s.close()
                self.after_change(s, False)
            if s.connected or not s.want:
                continue
            raw = find_port(s.want, lst, taken[s.kind])
            if raw is None:
                s.error = "" if not any(norm_port(p) == norm_port(s.want) for p in lst) else "port is used by another entry"
                continue
            owner = s.key.split(":")[0]
            try:
                s.open(self.backend, raw, (lambda d, o=owner: self.on_in(o, d)), self.pace)
                taken[s.kind].add(raw)
                self.after_change(s, True)
            except Exception as e:
                err = str(e) or "cannot open port"
                if err != s.error:
                    self.sys_log(f"{s.label} {s.kind}put: {err}")
                s.error = err
        self.mon.sample()

    def after_change(self, s, up):
        self.sys_log(f"{s.label}: MIDI {s.kind}put " + (f"connected \u2013 {s.raw}" if up else "disconnected"))
        owner = s.key.split(":")[0]
        e = self.engines.get(owner[2:]) if owner.startswith("c_") else None
        if e is None:
            return
        if s.kind == "out":
            e.set_ctl_connected(up)
        elif not up:
            with e.lock:                                 # held buttons can never be released now
                e.set_shift(False)
                e.mom.clear()

    def loop(self):
        n = 0
        while True:
            self.tick()
            n += 1
            if n % 2 == 0:
                self.save_state()
            self.wake.wait(1.0)
            self.wake.clear()

    # -- API
    def slot_info(self, key):
        s = self.slots.get(key)
        if s is None:
            return {"want": "", "connected": False, "name": "", "error": "", "rate": 0}
        return {"want": s.want, "connected": s.connected, "name": s.raw, "error": s.error,
                "rate": self.mon.rate(s.label, s.kind if s.kind == "in" else "out")}

    def state(self):
        art = self.artnet
        with art.lock:
            now = time.time()
            unis = [{"uni": u, "fps": round(s["fps"]), "src": s["src"], "age": round(now - s["last"], 1)}
                    for u, s in sorted(art.unis.items()) if now - s["last"] < 30]
        ctls = []
        for x in self.cfg["controllers"]:
            e = self.engines.get(x["id"])
            if e is None:
                continue
            ctls.append({"id": x["id"], "name": x["name"], "layer": e.status(), "layers": [{"id": L.id, "name": L.name} for L in e.layers],
                         "in": self.slot_info("c_" + x["id"] + ":in"), "out": self.slot_info("c_" + x["id"] + ":out")})
        return {"version": VERSION, "rev": self.rev, "controllers": ctls,
                "targets": {t["id"]: {"in": self.slot_info(t["id"] + ":in"), "out": self.slot_info(t["id"] + ":out")} for t in self.cfg["targets"]},
                "ports": {"in": self.ports_in, "out": self.ports_out}, "backend_error": self.backend.error or self.scan_error,
                "artnet": {"on": art.bound is not None, "error": art.error, "unis": unis},
                "learn": self.lb.learn, "log": self.mon.id, "web": web_info()}

    def action(self, req):
        a = req.get("a")
        e = self.engines.get(str(req.get("cid", ""))) or self.first_engine()
        if e is None:
            return {"ok": False, "error": "no controller"}
        if a == "layer":
            e.set_layer(str(req.get("id")))
        elif a == "shift":
            e.set_shift(bool(req.get("on")))
        elif a == "learn":
            return {"ok": True, "id": e.start_learn(str(req.get("from", "controller")), str(req.get("tid", "")), e.cid)}
        elif a == "learn_cancel":
            e.cancel_learn()
        elif a == "clear_fb":
            for x in (self.engines.values() if req.get("cid") == "all" else [e]):
                x.clear_fb(req.get("layer") or None)
        elif a == "refresh":
            for x in self.engines.values():
                with x.lock:
                    x.sent = {}
                    x.refresh_all()
        elif a == "rescan":
            if hasattr(self.backend, "request_refresh"):
                self.backend.request_refresh(force_swap=True, immediate=True)
            self.wake.set()
        elif a == "panic":
            for t in self.cfg["targets"]:
                for ch in range(16):
                    self.route_out(t["id"], bytes((0xB0 | ch, 123, 0)))
        elif a == "send":
            try:
                data = bytes(int(x, 16) for x in str(req.get("data", "")).split())
            except ValueError:
                return {"ok": False, "error": "bad hex"}
            if not data or data[0] < 0x80:
                return {"ok": False, "error": "bad MIDI message"}
            self.route_out(str(req.get("target", "")), data)
        else:
            return {"ok": False, "error": "unknown action"}
        return {"ok": True}


APP = None


# ---------------------------------------------------------------- web server
def local_ips():
    ips = set()
    try:
        for r in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(r[4][0])
    except OSError:
        pass
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ips.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    return sorted(i for i in ips if not i.startswith("127."))


WEB = {"srv": None}


def web_info():
    return {"lan": APP.cfg["http_host"] == "0.0.0.0", "port": WEB_PORT, "password": bool(APP.cfg["web_password"]),
            "urls": [f"http://{ip}:{WEB_PORT}" for ip in local_ips()], "autostart": autostart_get(), "cfg_dir": CFG_DIR,
            "windows": os.name == "nt"}


def open_web_server(host, port):
    last = None
    for p in [port] + [x for x in range(18090, 18110) if x != port]:
        try:
            return ThreadingHTTPServer((host, p), Handler), None
        except OSError as e:
            print(f"Port {p} unavailable: {e}")
            last = e
    return None, last


def set_lan_access(on):
    global WEB_PORT
    host = "0.0.0.0" if on else "127.0.0.1"
    old, old_host = WEB["srv"], APP.cfg["http_host"]
    if old is not None and old_host == host:
        return ""
    if old is not None:
        old.shutdown()
        old.server_close()
    srv, err = open_web_server(host, WEB_PORT)
    msg = ""
    if srv is None:
        msg = f"could not switch ({err})"
        host = old_host
        srv, err = open_web_server(host, WEB_PORT)
        if srv is None:
            return msg + "; web interface is down"
    WEB["srv"], WEB_PORT = srv, srv.server_address[1]
    APP.cfg["http_host"] = host
    APP.save()
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return msg


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, body, ctype="application/json"):
        b = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(200)
        self.send_header("Content-Type", ctype + ("; charset=utf-8" if ctype.startswith("text") or "json" in ctype else ""))
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b)

    def _is_local(self):
        return self.client_address[0] in ("127.0.0.1", "::1")

    def _auth_ok(self):
        pw = APP.cfg["web_password"]
        if not pw or self._is_local():
            return True
        h = self.headers.get("Authorization", "")
        if h.startswith("Basic "):
            try:
                given = base64.b64decode(h[6:]).decode("utf-8").partition(":")[2]
            except Exception:
                given = ""
            return hmac.compare_digest(given.encode(), pw.encode())
        return False

    def _deny(self):
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="MIDI Router"')
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        if not self._auth_ok():
            return self._deny()
        u = urlparse(self.path)
        if u.path == "/favicon.ico":
            try:
                with open(os.path.join(RES_DIR, "midi_router.ico"), "rb") as f:
                    self._send(f.read(), "image/x-icon")
            except OSError:
                self.send_error(404)
        elif u.path == "/api/state":
            st = APP.state()
            st["web"]["local"] = self._is_local()
            self._send(json.dumps(st))
        elif u.path == "/api/config":
            c = dict(APP.cfg)
            c.pop("web_password", None)
            self._send(json.dumps(c))
        elif u.path == "/api/log":
            try:
                since = int(parse_qs(u.query).get("since", ["0"])[0])
            except ValueError:
                since = 0
            ev, last = APP.mon.since(since)
            self._send(json.dumps({"events": ev, "last": last}))
        else:
            try:
                with open(os.path.join(RES_DIR, "web", "index.html"), "rb") as f:
                    self._send(f.read(), "text/html")
            except OSError:
                self._send("web/index.html is missing", "text/plain")

    def do_POST(self):
        if not self._auth_ok():
            return self._deny()
        n = int(self.headers.get("Content-Length", 0))
        try:
            req = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return self._send(json.dumps({"ok": False, "error": "bad json"}))
        try:
            if self.path == "/api/config":
                APP.set_cfg(req)
                APP.save()
                c = dict(APP.cfg)
                c.pop("web_password", None)
                res = {"ok": True, "cfg": c}
            elif self.path == "/api/action":
                res = APP.action(req)
            elif self.path == "/api/web":
                if not self._is_local():
                    res = {"ok": False, "error": "only from this PC"}
                else:
                    if "password" in req:
                        APP.cfg["web_password"] = str(req["password"])[:100]
                        APP.save()
                    if req.get("lan") is not None and bool(req["lan"]) != (APP.cfg["http_host"] == "0.0.0.0"):
                        threading.Timer(0.4, set_lan_access, (bool(req["lan"]),)).start()
                    if req.get("autostart") is not None:
                        autostart_set(bool(req["autostart"]))
                    res = {"ok": True}
            else:
                res = {"ok": False, "error": "unknown endpoint"}
        except Exception as e:
            res = {"ok": False, "error": str(e)}
        self._send(json.dumps(res))


# ---------------------------------------------------------------- autostart (Windows registry)
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def autostart_cmd():
    if FROZEN:
        return f'"{sys.executable}"'
    exe = sys.executable
    if exe.lower().endswith("python.exe"):
        exe = exe[:-10] + "pythonw.exe"
    return f'"{exe}" "{os.path.abspath(__file__)}"'


def autostart_get():
    if os.name != "nt":
        return False
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.QueryValueEx(k, APP_NAME)
            return True
    except OSError:
        return False


def autostart_set(on):
    if os.name != "nt":
        return
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if on:
            winreg.SetValueEx(k, APP_NAME, 0, winreg.REG_SZ, autostart_cmd())
        else:
            try:
                winreg.DeleteValue(k, APP_NAME)
            except OSError:
                pass


def autostart_refresh():
    if os.name == "nt" and autostart_get():
        autostart_set(True)


# ---------------------------------------------------------------- single instance
def single_instance():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", LOCK_PORT))
        s.listen(2)
    except OSError:
        try:
            c = socket.create_connection(("127.0.0.1", LOCK_PORT), 2)
            reply = c.recv(64).decode().strip()
            c.close()
            name, _, port = reply.partition(":")
            if name == APP_NAME and port.isdigit():          # only our own copy; another program on this port is not a duplicate
                webbrowser.open(f"http://127.0.0.1:{port}")
        except OSError:
            pass
        return None

    def serve():
        while True:
            try:
                c, _ = s.accept()
                c.sendall(f"{APP_NAME}:{WEB_PORT}".encode())
                c.close()
            except OSError:
                break
    threading.Thread(target=serve, daemon=True).start()
    return s


# ---------------------------------------------------------------- tray icon
COLORS = {"ok": (240, 178, 50), "bad": (229, 100, 90), "off": (138, 151, 163)}


def make_icon(kind):
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse((4, 4, 60, 60), fill=COLORS[kind] + (255,), outline=(20, 24, 29, 255), width=3)
    dark = (20, 24, 29, 255)
    d.line([(17, 44), (17, 20), (32, 36), (47, 20), (47, 44)], fill=dark, width=6, joint="curve")   # "M"
    return img


def run_tray():
    import pystray

    def open_ui(icon=None, item=None):
        host = "127.0.0.1" if APP.cfg["http_host"] in ("0.0.0.0", "") else APP.cfg["http_host"]
        webbrowser.open(f"http://{host}:{WEB_PORT}")

    def toggle_lan(icon, item):
        on = APP.cfg["http_host"] != "0.0.0.0"
        err = set_lan_access(on)
        try:
            if err:
                icon.notify(err, "MIDI Router")
            elif on:
                icon.notify("Other devices can open: " + (", ".join(web_info()["urls"]) or f"port {WEB_PORT}"), "MIDI Router")
            else:
                icon.notify("Web interface is available on this PC only", "MIDI Router")
        except Exception:
            pass

    def toggle_autostart(icon, item):
        autostart_set(not autostart_get())

    def open_folder(icon, item):
        if os.name == "nt":
            os.startfile(CFG_DIR)

    menu = pystray.Menu(
        pystray.MenuItem("Open web UI", open_ui, default=True),
        pystray.MenuItem("Start with Windows", toggle_autostart, checked=lambda item: autostart_get(), visible=os.name == "nt"),
        pystray.MenuItem("Allow access from other devices", toggle_lan, checked=lambda item: APP.cfg["http_host"] == "0.0.0.0"),
        pystray.MenuItem("Open config folder", open_folder, visible=os.name == "nt"),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Quit", lambda icon, item: icon.stop()))
    icon = pystray.Icon(APP_NAME, make_icon("off"), "MIDI Router", menu)

    def status_loop():
        last = None
        while True:
            time.sleep(1)
            try:
                cs = [x for x in APP.cfg["controllers"] if x["in"] or x["out"]]
                up = [bool(APP.slots.get("c_" + x["id"] + ":in") and APP.slots["c_" + x["id"] + ":in"].connected) for x in cs]
                if not cs:
                    key, tip = "off", "MIDI Router: no controller selected"
                elif all(up):
                    key, tip = "ok", "MIDI Router: " + ", ".join(f"{x['name']}: {APP.engines[x['id']].layer_name()}" for x in cs if x["id"] in APP.engines)
                else:
                    key, tip = "bad", "MIDI Router: not connected: " + ", ".join(x["name"] for x, u in zip(cs, up) if not u)
                if (key, tip) != last:
                    last = (key, tip)
                    icon.icon, icon.title = make_icon(key), tip
            except Exception:
                pass
    threading.Thread(target=status_loop, daemon=True).start()
    icon.run()


def main():
    global APP, WEB_PORT
    if "--midi-worker" in sys.argv:                       # helper process: nothing else may run here
        i = sys.argv.index("--midi-worker")
        worker_main(int(sys.argv[i + 1]), sys.argv[i + 2])
        return
    if FROZEN or sys.stdout is None:
        sys.stdout = sys.stderr = open(os.path.join(CFG_DIR, "midi_router.log"), "w", buffering=1, encoding="utf-8")
    if "--demo" not in sys.argv and single_instance() is None:
        return
    autostart_refresh()
    if "--demo" in sys.argv:
        backend = FakeBackend(["Demo Controller 0", "Demo Out 1"], ["Demo Controller 0", "Demo Out 1"])
    else:
        try:
            backend = RtBackend()
        except ImportError:
            backend = NullBackend("python-rtmidi is not installed: run  pip install python-rtmidi")
            print(backend.error)
        else:
            if WINDOWS and "--inproc" not in sys.argv:
                try:
                    backend = ProcBackend()
                    threading.Thread(target=watch_device_changes, args=(backend.notify_change,), daemon=True).start()
                except Exception as e:
                    print("MIDI helper unavailable, using the built-in MIDI:", e)
    APP = App(backend)
    if isinstance(backend, ProcBackend):
        backend.log = APP.sys_log
    cfg = {}
    if os.path.exists(CFG_PATH):
        try:
            with open(CFG_PATH, encoding="utf-8") as f:
                cfg = json.load(f)
        except (OSError, ValueError) as e:
            print("Config unreadable, starting empty:", e)
    APP.set_cfg(cfg, keep_web=False)
    if os.path.exists(STATE_PATH):
        try:
            with open(STATE_PATH, encoding="utf-8") as f:
                APP.load_state(json.load(f))
        except (OSError, ValueError):
            pass
    threading.Thread(target=APP.loop, daemon=True).start()
    port = int(sys.argv[sys.argv.index("--port") + 1]) if "--port" in sys.argv else APP.cfg["http_port"]
    srv, err = open_web_server(APP.cfg["http_host"], port)
    if srv is None:
        raise SystemExit(f"Could not open any web port ({err}). Check antivirus/firewall.")
    WEB["srv"], WEB_PORT = srv, srv.server_address[1]
    print(f"Web UI: http://{APP.cfg['http_host']}:{WEB_PORT}")
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    tray = "--no-tray" not in sys.argv
    if tray:
        try:
            import pystray, PIL   # noqa: F401
        except ImportError:
            tray = False
    if not tray:
        try:
            threading.Event().wait()
        except KeyboardInterrupt:
            pass
    else:
        run_tray()
    APP.mark_dirty()
    APP.save_state()
    os._exit(0)


if __name__ == "__main__":
    main()
