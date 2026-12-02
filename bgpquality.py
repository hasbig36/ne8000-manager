"""BGP quality: how well the important destinations are reached, and through which upstream.

Every few minutes, from the router itself (read-only commands over the app's existing SSH session,
so no extra login is used), for each target (YouTube's video cache, Google, Meta, Netflix, ...):

  ping                                  -> loss, average and worst round-trip time
  display ip routing-table <ip>         -> next hop and outgoing interface
  display bgp routing-table <ip>        -> the best path's AS path and the peer it came from

The peer is named from its BGP description (e.g. SIMBANET, CMI), so a destination that moves to
another upstream - like YouTube going through CMI after UNWIRED went down - shows at a glance and
raises an alert, as do packet loss and a round-trip time well above that target's normal.
"""
import ipaddress
import json
import os
import re
import socket
import statistics
import threading
import time

import parsers as P

DEFAULT_TARGETS = [
    {"name": "YouTube video cache", "host": "rr1---sn-nphc5oxu3x-ocvl.googlevideo.com", "fallback": "197.211.23.136"},
    {"name": "YouTube (web)", "host": "www.youtube.com"},
    {"name": "Google DNS", "host": "8.8.8.8"},
    {"name": "Meta (Facebook / WhatsApp)", "host": "www.facebook.com", "fallback": "157.240.1.35"},
    {"name": "Netflix", "host": "www.netflix.com"},
    {"name": "Cloudflare", "host": "1.1.1.1"},
]
DEFAULT = {"targets": DEFAULT_TARGETS, "every": 300, "count": 10, "source": "", "avoid": ["CMI"],
           "loss_pct": 2, "rtt_jump_ms": 20}
KEEP = 7 * 86400
# names for upstreams whose BGP peer has no description
KNOWN_AS = {"58453": "CMI", "37027": "SIMBANET", "37662": "WIOCC", "15399": "Liquid", "30844": "Liquid", "36866": "Jamii",
            "33771": "Safaricom", "36914": "KENET", "6939": "Hurricane Electric", "3356": "Lumen", "1299": "Arelion",
            "174": "Cogent", "2914": "NTT", "6453": "Tata", "6762": "Sparkle", "5511": "Orange"}
FIELDS = ["t", "loss", "avg", "max", "upstream", "path", "next_hop", "interface", "ip"]


def parse_ping(text):
    m = re.search(r"([\d.]+)%\s*packet loss", text)
    loss = float(m.group(1)) if m else None
    m = re.search(r"min/avg/max\s*=\s*([\d.]+)/([\d.]+)/([\d.]+)", text)
    return {"loss": loss, "min": float(m.group(1)) if m else None, "avg": float(m.group(2)) if m else None,
            "max": float(m.group(3)) if m else None}


def parse_bgp_entry(text):
    """`display bgp routing-table <ip>`: the best path's peer and AS path."""
    blocks = re.split(r"\n\s*From:\s*", "\n" + text)[1:]
    best = None
    for b in blocks:
        peer = b.split()[0] if b.split() else ""
        m = re.search(r"AS-path\s+([^,]*),", b)
        path = (m.group(1).strip() if m else "")
        if path.lower() == "nil":
            path = ""
        row = {"peer": peer, "path": path, "best": bool(re.search(r",\s*best\b", b))}
        if row["best"]:
            return row
        best = best or row
    return best or {"peer": "", "path": "", "best": False}


def peer_names(bgp_config):
    """peer IP -> description (and group members -> the group's description) from the BGP configuration."""
    out, groups = {}, {}
    for line in bgp_config.splitlines():
        s = line.strip()
        m = re.match(r"^peer (\S+) description (.+)$", s)
        if m:
            out[m.group(1)] = m.group(2).strip()
            continue
        m = re.match(r"^peer (\S+) group (\S+)", s)
        if m:
            groups[m.group(1)] = m.group(2)
    for ip, g in groups.items():
        if ip not in out and g in out:
            out[ip] = out[g]
        elif ip not in out:
            out[ip] = g
    return out


class BgpQuality:
    def __init__(self, data_dir, routers, resolve=None, clock=time.time):
        self.path = os.path.join(data_dir, "bgpq.json")
        self.routers = routers          # () -> [(key, router)]: one connected router with SSH per device
        self.resolve = resolve or self._resolve
        self.clock = clock
        self.lock = threading.Lock()
        d = self._load()
        self.cfg = {**DEFAULT, **d.get("cfg", {})}
        self.hist = d.get("hist", {})   # device key -> target name -> [row, ...]
        self.last_run = d.get("last_run", {})
        self.errors = {}
        self._up, self._up_busy = {}, False    # Major sites map: ip -> how the router reaches it
        self.stop = threading.Event()
        self.thread = None

    # storage
    def _load(self):
        try:
            with open(self.path) as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def _save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"cfg": self.cfg, "hist": self.hist, "last_run": self.last_run}, f)
        os.replace(tmp, self.path)

    def save_config(self, d):
        cfg = dict(self.cfg)
        if "targets" in d:
            ts = []
            for t in d["targets"]:
                name, host = str(t.get("name") or "").strip()[:60], str(t.get("host") or "").strip()
                if not host:
                    continue
                if len(host) > 253 or not re.match(r"^[A-Za-z0-9.\-:]+$", host):
                    raise ValueError(f"{host!r} is not a host name or IPv4 address.")
                fb = str(t.get("fallback") or "").strip()
                if fb:
                    try:
                        fb = str(ipaddress.IPv4Address(fb))
                    except ValueError:
                        raise ValueError(f"Fallback {fb!r} must be an IPv4 address.")
                ts.append({"name": name or host, "host": host, **({"fallback": fb} if fb else {})})
            if len({t["name"] for t in ts}) != len(ts):
                raise ValueError("Each target needs its own name.")
            if len(ts) > 15:
                raise ValueError("At most 15 targets.")
            cfg["targets"] = ts
        if "source" in d:
            src = str(d["source"] or "").strip()
            if src:
                try:
                    src = str(ipaddress.IPv4Address(src))
                except ValueError:
                    raise ValueError("Source must be an IPv4 address on the router, or empty.")
            cfg["source"] = src
        if "avoid" in d:
            av = d["avoid"] if isinstance(d["avoid"], list) else re.split(r"[,\n]+", str(d["avoid"]))
            cfg["avoid"] = [x.strip() for x in av if x.strip()][:10]
        for k, lo, hi in (("every", 60, 3600), ("count", 3, 50), ("loss_pct", 0, 100), ("rtt_jump_ms", 1, 1000)):
            if k in d and str(d[k]).strip() != "":
                cfg[k] = max(lo, min(hi, int(float(d[k]))))
        with self.lock:
            self.cfg = cfg
            self._save()
        return cfg

    # measuring
    @staticmethod
    def _resolve(host):
        try:
            return str(ipaddress.IPv4Address(host))
        except ValueError:
            pass
        try:
            return socket.getaddrinfo(host, None, socket.AF_INET)[0][4][0]
        except (OSError, IndexError):
            return None

    def _names(self, r):
        try:
            names = peer_names(r.cached("display current-configuration configuration bgp", 600))
        except Exception:
            names = {}
        try:
            descs = P.parse_descriptions(r.cached("display interface description", 600))
        except Exception:
            descs = {}
        return names, descs

    def measure(self, r, target, names, descs, source=""):
        ip = self.resolve(target["host"]) or target.get("fallback")
        row = {"t": int(self.clock()), "ip": ip or "", "loss": None, "avg": None, "max": None,
               "upstream": "", "path": "", "next_hop": "", "interface": ""}
        if not ip:
            row["error"] = f"could not resolve {target['host']}"
            return row
        src = f" -a {source}" if source else ""
        try:
            ping = parse_ping(r.run(f"ping -c {int(self.cfg['count'])} -m 100 -t 1000{src} {ip}", read_timeout=60))
            row.update(loss=ping["loss"], avg=ping["avg"], max=ping["max"])
        except Exception as exc:
            row["error"] = f"ping: {exc}"
        row.update(self.route_of(r, ip, names, descs))
        return row

    @staticmethod
    def route_of(r, ip, names, descs):
        """How the router sends traffic to ip: next hop, interface, AS path and the upstream's name."""
        row = {"next_hop": "", "interface": "", "path": ""}
        try:
            routes = P.parse_routing_table(r.run(f"display ip routing-table {ip}", read_timeout=30))
            if routes:
                row.update(next_hop=routes[0]["next_hop"], interface=routes[0]["interface"])
                proto = routes[0].get("protocol") or ""
                if proto and not proto.upper().startswith(("BGP", "EBGP", "IBGP")):
                    # a static (or other) route wins over BGP: the BGP best path is not the way traffic goes
                    row["path"] = f"{proto.lower()} via {row['next_hop']}"
                    row["upstream"] = names.get(row["next_hop"]) or descs.get(row["interface"], "") or row["interface"] or row["next_hop"]
                    return row
        except Exception:
            pass
        try:
            b = parse_bgp_entry(r.run(f"display bgp routing-table {ip}", read_timeout=30))
            row["path"] = b["path"]
            peer = b["peer"] or row["next_hop"]
        except Exception:
            peer = row["next_hop"]
        # name the upstream from the BGP peer's description; without one, from the neighbour AS in the path
        # (an interface description can name another network sharing the port, e.g. an IXP on the same link)
        first_as = row["path"].split()[0] if row["path"] else ""
        row["upstream"] = names.get(peer) or names.get(row["next_hop"]) or \
            (f"{KNOWN_AS[first_as]} (AS{first_as})" if first_as in KNOWN_AS else f"AS{first_as}" if first_as else "") or \
            descs.get(row["interface"], "") or row["interface"] or peer
        return row

    def upstreams(self, ips, ttl=900):
        """{ip: route} for the Major sites map, from a cache; addresses not known yet (or older than ttl) are
        looked up on the router in the background, one at a time, read-only."""
        now = self.clock()
        cache = self._up
        want = [ip for ip in dict.fromkeys(ips) if ip and (ip not in cache or now - cache[ip]["t"] > ttl)]
        if want and not self._up_busy:
            self._up_busy = True
            threading.Thread(target=self._fill_upstreams, args=(want,), daemon=True, name="bgpq-up").start()
        return {ip: cache[ip] for ip in ips if ip in cache}

    def _fill_upstreams(self, ips):
        try:
            rs = self.routers()
            if not rs:
                return
            r = next((r for _, r in rs if not getattr(r, "demo", False)), rs[0][1])
            names, descs = self._names(r)
            for ip in ips:
                row = self.route_of(r, ip, names, descs)
                local = re.match(r"(?i)(NULL|InLoop|LoopBack)", row["interface"] or "")   # blackholed or the router itself
                row["short"] = "" if local else re.sub(r"\s*\(AS\d+\)$", "", row["upstream"] or "")
                row["t"] = self.clock()
                self._up[ip] = row
        except Exception as exc:
            print(f"bgp quality: upstream lookup: {exc}", flush=True)
        finally:
            self._up_busy = False

    def run_device(self, key, r):
        names, descs = self._names(r)
        source = self.cfg.get("source") or ""
        if not source:
            try:
                source = str(ipaddress.IPv4Address(getattr(r, "host", "")))
            except ValueError:
                source = ""
            if getattr(r, "demo", False):
                source = ""
        rows = {}
        for t in self.cfg["targets"]:
            rows[t["name"]] = self.measure(r, t, names, descs, source)
        now = self.clock()
        with self.lock:
            dev = self.hist.setdefault(key, {})
            for name, row in rows.items():
                lst = dev.setdefault(name, [])
                lst.append([row.get(k) for k in FIELDS])
                cut = now - KEEP
                while lst and lst[0][0] < cut:
                    lst.pop(0)
            for name in [n for n in dev if n not in rows and not any(t["name"] == n for t in self.cfg["targets"])]:
                dev.pop(name)
            self.last_run[key] = now
            self.errors[key] = "; ".join(f"{n}: {row['error']}" for n, row in rows.items() if row.get("error"))
            self._save()
        return rows

    def tick(self, force=False):
        now = self.clock()
        done = []
        for key, r in self.routers():
            if not force and now - self.last_run.get(key, 0) < self.cfg["every"] - 5:
                continue
            try:
                self.run_device(key, r)
                done.append(key)
            except Exception as exc:
                self.errors[key] = str(exc)
        return done

    # reading
    def _rows(self, key, name, since=0):
        return [dict(zip(FIELDS, x)) for x in self.hist.get(key, {}).get(name, []) if x[0] >= since]

    def status(self, key):
        now = self.clock()
        out = []
        for t in self.cfg["targets"]:
            rows = self._rows(key, t["name"], now - KEEP)
            last = rows[-1] if rows else None
            day = [x for x in rows[:-1] if x["t"] >= now - 86400]
            avgs = [x["avg"] for x in day if x["avg"] is not None]
            ups = [x["upstream"] for x in day[:-2] if x["upstream"]]
            usual = max(set(ups), key=ups.count) if ups else ""
            changes, prev = [], None
            for x in rows:
                if x["upstream"] and prev and x["upstream"] != prev["upstream"]:
                    changes.append({"t": x["t"], "from": prev["upstream"], "to": x["upstream"], "path": x["path"]})
                if x["upstream"]:
                    prev = x
            out.append({"name": t["name"], "host": t["host"], "last": last, "usual_upstream": usual,
                        "baseline_ms": round(statistics.median(avgs), 1) if len(avgs) >= 6 else None,
                        "series": [[x["t"], x["avg"], x["loss"]] for x in rows], "changes": changes[-20:]})
        return {"config": self.cfg, "targets": out, "last_run": self.last_run.get(key), "error": self.errors.get(key, "")}

    def problems(self, key, where):
        """Alert problems for this device, from each target's latest measurement."""
        now = self.clock()
        out = []
        if now - self.last_run.get(key, 0) > max(900, 3 * self.cfg["every"]):
            return out
        for s in self.status(key)["targets"]:
            x = s["last"]
            if not x or now - x["t"] > max(900, 3 * self.cfg["every"]):
                continue
            base = {"where": where, "target": s["name"], "since": x["t"]}
            if x["loss"] is not None and x["loss"] >= max(self.cfg["loss_pct"], 0.01):
                out.append({**base, "key": f"bgpq:{key}:{s['name']}:loss", "kind": "loss", "severity": "critical" if x["loss"] >= 100 else "warning",
                            "title": f"{s['name']}: {x['loss']:g}% packet loss", "detail": f"{x['ip']} via {x['upstream'] or '?'}"})
            if x["avg"] is not None and s["baseline_ms"] is not None and x["avg"] > s["baseline_ms"] + self.cfg["rtt_jump_ms"]:
                out.append({**base, "key": f"bgpq:{key}:{s['name']}:rtt", "kind": "latency", "severity": "warning",
                            "title": f"{s['name']}: {x['avg']:g} ms (normally {s['baseline_ms']:g} ms)", "detail": f"{x['ip']} via {x['upstream'] or '?'}"})
            up = x["upstream"] or ""
            avoid = [a for a in self.cfg.get("avoid", []) if a and a.lower() in up.lower()]
            if avoid:
                out.append({**base, "key": f"bgpq:{key}:{s['name']}:avoid", "kind": "bgp_path", "severity": "warning",
                            "title": f"{s['name']} goes via {up}", "detail": f"{x['ip']}, AS path {x['path'] or '-'}, {x['avg'] if x['avg'] is not None else '?'} ms"})
            elif s["usual_upstream"] and up and up != s["usual_upstream"]:
                out.append({**base, "key": f"bgpq:{key}:{s['name']}:moved", "kind": "bgp_path", "severity": "warning",
                            "title": f"{s['name']} moved from {s['usual_upstream']} to {up}", "detail": f"{x['ip']}, AS path {x['path'] or '-'}"})
        return out

    # background
    def start(self):
        if self.thread and self.thread.is_alive():
            return
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def _loop(self):
        while not self.stop.wait(30):
            try:
                self.tick()
            except Exception as exc:
                print(f"bgp quality: {exc}", flush=True)
