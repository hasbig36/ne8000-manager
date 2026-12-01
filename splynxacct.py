"""Splynx "Online" status and traffic for customers on fixed (static) links.

Customers on a static sub-interface never log in through RADIUS, so Splynx sees them as
Active but never Online and has no traffic for them. This module acts as a RADIUS accounting
client (RFC 2866) for the customers the billing page has matched to an interface:

  link up and customer not blocked   ->  Accounting-Start
  every `interim` seconds            ->  Interim-Update with the bytes used so far
  link down, blocked, or unmatched   ->  Accounting-Stop

Bytes come from the traffic rates the app already polls (SNMP), added up over time.
Nothing is ever sent to the router. Mode "dry-run" builds the packets and shows them
without sending anything; "on" sends them to the Splynx RADIUS server.
"""
import hashlib
import ipaddress
import json
import os
import socket
import struct
import threading
import time

DEFAULT = {"mode": "off", "server": "", "port": 1813, "secret": "", "nas_ip": "", "nas_identifier": "ne8000-manager",
           "interim": 300, "rotate": 3600}
MODES = ("off", "dry-run", "on")
TICK = 30

# RADIUS attribute numbers
USER_NAME, NAS_IP, FRAMED_IP, CALLING_ID, NAS_ID = 1, 4, 8, 31, 32
STATUS, DELAY, IN_OCT, OUT_OCT, SESSION_ID, SESSION_TIME, TERM_CAUSE = 40, 41, 42, 43, 44, 46, 49
IN_GIGA, OUT_GIGA, EVENT_TS, NAS_PORT_TYPE, NAS_PORT_ID = 52, 53, 55, 61, 87
START, STOP, INTERIM = 1, 2, 3
CAUSE = {"down": 2, "blocked": 6, "unmatched": 6, "disabled": 6, "rotate": 5}     # 5 = session timeout     # lost carrier / admin reset


class AcctError(Exception):
    pass


def _attr(t, v):
    if isinstance(v, int):
        v = struct.pack("!I", v & 0xFFFFFFFF)
    elif isinstance(v, str):
        v = v.encode()
    if len(v) > 253:
        v = v[:253]
    return struct.pack("!BB", t, len(v) + 2) + v


def packet(ident, secret, attrs):
    """An Accounting-Request (code 4) with its Request Authenticator."""
    body = b"".join(_attr(t, v) for t, v in attrs)
    length = 20 + len(body)
    auth = hashlib.md5(struct.pack("!BBH", 4, ident, length) + b"\0" * 16 + body + secret.encode()).digest()
    return struct.pack("!BBH", 4, ident, length) + auth + body


def check_reply(data, req, secret):
    if len(data) < 20 or data[0] != 5 or data[1] != req[1]:
        return False
    length = struct.unpack("!H", data[2:4])[0]
    want = hashlib.md5(data[:4] + req[4:20] + data[20:length] + secret.encode()).digest()
    return want == data[4:20]


def decode(pkt):
    """Readable form of a packet we built, for the dry-run view."""
    names = {USER_NAME: "User-Name", NAS_IP: "NAS-IP-Address", FRAMED_IP: "Framed-IP-Address", CALLING_ID: "Calling-Station-Id",
             NAS_ID: "NAS-Identifier", STATUS: "Acct-Status-Type", DELAY: "Acct-Delay-Time", IN_OCT: "Acct-Input-Octets",
             OUT_OCT: "Acct-Output-Octets", SESSION_ID: "Acct-Session-Id", SESSION_TIME: "Acct-Session-Time",
             TERM_CAUSE: "Acct-Terminate-Cause", IN_GIGA: "Acct-Input-Gigawords", OUT_GIGA: "Acct-Output-Gigawords",
             EVENT_TS: "Event-Timestamp", NAS_PORT_TYPE: "NAS-Port-Type", NAS_PORT_ID: "NAS-Port-Id"}
    out, i = {}, 20
    while i < len(pkt):
        t, n = pkt[i], pkt[i + 1]
        v = pkt[i + 2:i + n]
        if t in (NAS_IP, FRAMED_IP):
            v = str(ipaddress.IPv4Address(v))
        elif t in (STATUS, DELAY, IN_OCT, OUT_OCT, SESSION_TIME, TERM_CAUSE, IN_GIGA, OUT_GIGA, EVENT_TS, NAS_PORT_TYPE):
            v = struct.unpack("!I", v)[0]
            if t == STATUS:
                v = {START: "Start", STOP: "Stop", INTERIM: "Interim-Update"}.get(v, v)
        else:
            v = v.decode(errors="replace")
        out[names.get(t, str(t))] = v
        i += n
    return out


def udp_send(server, port, pkt, secret, timeout=3, tries=3):
    addr = socket.getaddrinfo(server, port, socket.AF_INET, socket.SOCK_DGRAM)[0][4]
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.settimeout(timeout)
        for _ in range(tries):
            s.sendto(pkt, addr)
            try:
                while True:
                    data, _src = s.recvfrom(4096)
                    if check_reply(data, pkt, secret):
                        return True
            except socket.timeout:
                continue
    raise AcctError(f"no answer from {server}:{port} (check the secret, that this server is added as a router in Splynx, and UDP {port})")


def _load(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save(path, data):
    tmp = path + ".tmp"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        json.dump(data, f)
    os.replace(tmp, path)


class Accounting:
    def __init__(self, engine, data_dir, sender=udp_send, clock=time.time):
        self.engine = engine          # billing.BillingEngine: its last match says which interface is whose
        self.cfg_file = os.path.join(data_dir, "splynx_acct.json")
        self.state_file = os.path.join(data_dir, "splynx_acct_state.json")
        self.sender, self.clock = sender, clock
        self.lock = threading.Lock()
        self.stop_ev = threading.Event()
        self.thread = None
        self.sessions, self.log = {}, []           # customer id -> session; kept in the state file
        self._reload()
        self.last_error = ""
        self.ident = 0
        self.ppp = (0, set())         # (when read, customer ids online in Splynx through a real login)

    # settings
    def config(self):
        return {**DEFAULT, **_load(self.cfg_file).get("cfg", {})}

    def public(self):
        c = self.config()
        c["secret_set"] = bool(c.pop("secret"))
        return c

    def save_config(self, data):
        cfg = self.config()
        if "mode" in data:
            if data["mode"] not in MODES:
                raise AcctError("Mode must be off, dry-run or on.")
            cfg["mode"] = data["mode"]
        if "server" in data:
            srv = str(data["server"]).strip()
            if srv and (len(srv) > 253 or not all(ch.isalnum() or ch in ".-:" for ch in srv)):
                raise AcctError("Server must be the Splynx host name or IP address.")
            cfg["server"] = srv
        if "nas_ip" in data:
            ip = str(data["nas_ip"]).strip()
            if ip:
                try:
                    ip = str(ipaddress.IPv4Address(ip))
                except ValueError:
                    raise AcctError("NAS IP must be an IPv4 address (this server's address as entered in Splynx).")
            cfg["nas_ip"] = ip
        if "nas_identifier" in data:
            cfg["nas_identifier"] = str(data["nas_identifier"]).strip()[:64]
        for k, lo, hi in (("port", 1, 65535), ("interim", 60, 3600), ("rotate", 0, 86400)):
            if k in data and str(data[k]).strip():
                cfg[k] = max(lo, min(hi, int(data[k])))
        if cfg["rotate"] and cfg["rotate"] < 900:
            cfg["rotate"] = 900
        if data.get("secret"):
            cfg["secret"] = str(data["secret"])
        if cfg["mode"] == "on" and not (cfg["server"] and cfg["secret"] and cfg["nas_ip"]):
            raise AcctError("To send to Splynx, fill in the server, the RADIUS secret and this server's NAS IP.")
        old = self.config()
        with self.lock:
            self._reload()
            if old["mode"] != cfg["mode"]:
                # leaving "on": close the sessions Splynx knows about; sessions from a dry run were never sent
                if old["mode"] == "on":
                    now = self.clock()
                    for s in self.sessions.values():
                        self._send(old, STOP, s, now, "disabled")
                self.sessions = {}
                self._save_state()
            _save(self.cfg_file, {"cfg": cfg})
        return self.public()

    def _reload(self):
        """The state file is the truth: every browser session has its own Accounting object, but only
        one runs the loop, and a mode change may come through any of them."""
        st = _load(self.state_file)
        self.sessions, self.log = st.get("sessions", {}), st.get("log", [])

    def _save_state(self):
        self.log = self.log[-300:]
        _save(self.state_file, {"sessions": self.sessions, "log": self.log})

    # one pass
    def _bytes_since(self, name, since, now):
        """Bytes in and out on an interface between two times, from the polled rate samples."""
        try:
            pts = [p for p in self.engine.router.series("bps:" + name, since - 120) if p[1] is not None]
        except Exception:
            return 0, 0
        rx = tx = 0.0
        prev_t = since
        for t, r, x, *_ in pts:
            if t <= since:
                continue
            t2 = min(t, now)
            dt = t2 - prev_t
            if dt > 0:
                rx += r * dt / 8
                tx += x * dt / 8
            prev_t = t2
        return int(rx), int(tx)

    @staticmethod
    def _slot(t, every):
        """Which period a time falls in, on clock boundaries (on the hour; daily at local midnight)."""
        return int((t + time.localtime(t).tm_gmtoff) // every)

    def _peers(self):
        """interface -> the other end of its /30 or /31 (the customer's address on a point-to-point link)."""
        out = {}
        try:
            nets = self.engine.interface_networks()
        except Exception:
            return out
        for name, ipif in nets:
            if name in out or ipif.version != 4 or ipif.network.prefixlen not in (30, 31):
                continue
            hosts = [h for h in (ipif.network if ipif.network.prefixlen == 31 else ipif.network.hosts()) if h != ipif.ip]
            if hosts:
                out[name] = str(hosts[0])
        return out

    def _send(self, cfg, kind, s, now, cause=None):
        self.ident = (self.ident + 1) % 256
        attrs = [(STATUS, kind), (USER_NAME, s["login"]), (SESSION_ID, s["sid"]), (NAS_ID, cfg["nas_identifier"] or "ne8000-manager"),
                 (NAS_PORT_ID, s["interface"]), (NAS_PORT_TYPE, 15), (EVENT_TS, int(now))]
        if cfg["nas_ip"]:
            attrs.append((NAS_IP, ipaddress.IPv4Address(cfg["nas_ip"]).packed))
        if s.get("ip"):
            attrs.append((FRAMED_IP, ipaddress.IPv4Address(s["ip"]).packed))
        if kind != START:
            i, o = s["in"], s["out"]
            attrs += [(SESSION_TIME, int(now - s["start"])), (IN_OCT, i % 2 ** 32), (IN_GIGA, i // 2 ** 32),
                      (OUT_OCT, o % 2 ** 32), (OUT_GIGA, o // 2 ** 32)]
        if kind == STOP:
            attrs.append((TERM_CAUSE, CAUSE.get(cause, 1)))
        pkt = packet(self.ident, cfg["secret"] or "dry-run", attrs)
        entry = {"time": int(now), "type": {START: "Start", STOP: "Stop", INTERIM: "Interim"}[kind], "customer": s["customer"],
                 "name": s["name"], "interface": s["interface"], "login": s["login"], "in": s["in"], "out": s["out"],
                 "reason": cause or "", "sent": False, "result": "dry run (not sent)"}
        if cfg["mode"] == "on":
            try:
                self.sender(cfg["server"], cfg["port"], pkt, cfg["secret"])
                entry.update(sent=True, result="ok")
            except Exception as exc:
                entry["result"] = f"failed: {exc}"
                self.last_error = entry["result"]
        self.log.append(entry)
        return entry["result"] in ("ok", "dry run (not sent)"), pkt

    def _online_elsewhere(self, now):
        """Customers Splynx already has online through a real login (PPPoE / DHCP via RADIUS): never
        report those too, or they would show twice and their traffic would be counted twice."""
        if now - self.ppp[0] < 300:
            return self.ppp[1]
        try:
            rows = self.engine.source().online()
        except Exception as exc:
            if self.ppp[0]:
                return self.ppp[1]
            raise RuntimeError(f"could not read Splynx online sessions: {exc}")
        ids = {str(r.get("customer_id")) for r in rows if not str(r.get("session_id") or "").startswith("ne8k-")}
        self.ppp = (now, ids)
        return ids

    def tick(self):
        """Start, update and stop sessions so they follow the billing match and the link state."""
        cfg = self.config()
        if cfg["mode"] == "off":
            return []
        with self.lock:
            self._reload()
            # sessions opened in another mode (a dry run) were never sent: start afresh
            stale = [cid for cid, x in self.sessions.items() if x.get("mode", "dry-run") != cfg["mode"]]
            for cid in stale:
                self.sessions.pop(cid)
            now = self.clock()
            rows = (self.engine.last or {}).get("rows") or []
            blocked = set(self.engine.config().get("block_statuses") or ["blocked", "disabled"])
            try:
                ifs = {i["name"]: i for i in self.engine.router.interfaces()}
            except Exception as exc:
                self.last_error = f"could not read interfaces: {exc}"
                return []
            try:
                elsewhere = self._online_elsewhere(now)
            except Exception as exc:
                self.last_error = str(exc)
                return []
            want = {}
            for r in rows:
                i = ifs.get(r.get("interface") or "")
                if not i or not r.get("acct_login") or str(r["id"]) in elsewhere:
                    continue
                up = i.get("phy") == "up" and not i.get("admin_down") and r.get("status") not in blocked
                want[str(r["id"])] = (r, i, up)
            done, peers = [], None
            for cid, s in list(self.sessions.items()):     # count the traffic since the last pass
                i_, o_ = self._bytes_since(s["interface"], s["counted"], now)
                s["in"] += i_
                s["out"] += o_
                s["counted"] = now
                w = want.get(cid)
                cause = None
                if not w:
                    cause = "unmatched"
                elif w[0].get("status") in blocked:
                    cause = "blocked"
                elif not w[2]:
                    cause = "down"
                elif w[1]["name"] != s["interface"] or w[0]["acct_login"] != s["login"]:
                    cause = "unmatched"
                elif not s.get("ip") and not w[0].get("acct_ip"):
                    # opened without an address (Splynx ignores those): restart it with the port's peer address
                    if peers is None:
                        peers = self._peers()
                    if peers.get(s["interface"]):
                        cause = "readdress"
                if not cause and cfg.get("rotate") and self._slot(now, cfg["rotate"]) != self._slot(s["start"], cfg["rotate"]):
                    # Splynx writes a Statistics row only when a session ends: close and reopen
                    # regularly, as a PPPoE session timeout would, so the traffic shows there
                    cause = "rotate"
                if cause:
                    ok, _ = self._send(cfg, STOP, s, now, cause)
                    if ok or now - s.get("stop_tries_since", now) > 3600:
                        self.sessions.pop(cid)
                    else:
                        s.setdefault("stop_tries_since", now)
                    done.append(("stop", cid))
                elif now - s["last"] >= cfg["interim"]:
                    self._send(cfg, INTERIM, s, now)
                    s["last"] = now
                    done.append(("interim", cid))
            for cid, (r, i, up) in want.items():
                if up and cid not in self.sessions:
                    ip = r.get("acct_ip", "")
                    if not ip:        # no IP on the Splynx service: the customer's side of the port's link
                        if peers is None:
                            peers = self._peers()
                        ip = peers.get(i["name"], "")
                    s = {"customer": int(cid), "name": r.get("name", ""), "login": r["acct_login"], "ip": ip,
                         "interface": i["name"], "sid": f"ne8k-{cid}-{int(now):x}", "start": now, "last": now, "counted": now,
                         "in": 0, "out": 0, "mode": cfg["mode"]}
                    ok, _ = self._send(cfg, START, s, now)
                    if ok:
                        self.sessions[cid] = s
                    done.append(("start", cid))
            if done or stale:
                self._save_state()
                if not any(e["result"].startswith("failed") for e in self.log[-len(done):]):
                    self.last_error = ""
            return done

    def preview(self):
        """The packets the next pass would send, without sending or changing anything."""
        cfg = {**self.config(), "mode": "dry-run"}
        with self.lock:
            self._reload()
        out = []
        now = self.clock()
        for s in self.sessions.values():
            out.append(decode(self._fake(cfg, INTERIM, s, now)))
        return out

    def _fake(self, cfg, kind, s, now):
        log = self.log
        self.log = []
        try:
            return self._send(cfg, kind, s, now)[1]
        finally:
            self.log = log

    def status(self):
        with self.lock:
            self._reload()
        now = self.clock()
        return {"config": self.public(), "error": self.last_error,
                "sessions": sorted(({**{k: v for k, v in s.items() if k not in ("counted", "stop_tries_since")},
                                     "duration": int(now - s["start"])} for s in self.sessions.values()), key=lambda x: x["name"]),
                "log": list(reversed(self.log))[:100]}

    # background
    def start(self):
        if self.thread and self.thread.is_alive():
            return
        self.stop_ev.clear()
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def _loop(self):
        while not self.stop_ev.wait(TICK):
            try:
                self.tick()
            except Exception as exc:
                self.last_error = str(exc)

    def close(self):
        self.stop_ev.set()
