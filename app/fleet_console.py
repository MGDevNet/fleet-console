#!/usr/bin/env python3
"""Fleet Console - phase 1 (read-only): health of every Example Warehouse packing station in one page.

Data:
  * Prometheus (monitor-metrics 10.0.50.10:9090): live node + kiosk metrics per station (job packing-stations)
  * /var/lib/fleet-console/collect.json: pushed every 15 min by collector/fleet_collect.py on the IT laptop
    (unified standard, Chrome version, last 03:30 clean, QZ instances, labels this shift, Foreman hosts)
Endpoints: GET /  (page)   GET /api/fleet   GET /healthz
Access (until Google SSO): only the IPs in ALLOWED (IT's IT laptop). Python stdlib only.
"""
import ipaddress, json, os, re, subprocess, threading, time, urllib.error, urllib.parse, urllib.request
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

HERE = os.path.dirname(os.path.abspath(__file__))
PROM = os.environ.get("FC_PROM", "http://10.0.50.10:9090")
COLLECT = os.environ.get("FC_COLLECT", "/var/lib/fleet-console/collect.json")
ALLOWED = [ipaddress.ip_network(n) for n in os.environ.get("FC_ALLOWED", "10.0.60.26/32,127.0.0.1/32").split(",")]
PINNED_CHROME = "159.0.8154.112"
PACKING_GROUPS = ("ws-packing", "pi5-kiosk")   # Fleet Console scope: x86 + Pi packing stations ONLY
SHIFT = (16, 3)            # 4 PM - 3 AM ET

METRICS = ["up", "kiosk_chrome_up", "kiosk_qz_port_up", "kiosk_qz_process_up", "kiosk_web_up", "kiosk_web_response_seconds",
           "kiosk_printer_configured", "kiosk_printer_enabled", "kiosk_printer_usb_present", "kiosk_printer_queue_jobs",
           "kiosk_printer_swaps_24h", "kiosk_watchdog_running", "kiosk_metrics_last_run_timestamp_seconds",
           "node_boot_time_seconds", "node_load1"]
EXPR = {
    "mem_avail_pct": '100 * node_memory_MemAvailable_bytes{job="packing-stations"} / node_memory_MemTotal_bytes{job="packing-stations"}',
    "disk_avail_pct": '100 * min by (hostname) (node_filesystem_avail_bytes{job="packing-stations",mountpoint="/"} / node_filesystem_size_bytes{job="packing-stations",mountpoint="/"})',
    "chrome_restarts_1h": 'sum by (hostname) (kiosk_watchdog_restarts_1h{component="chrome"})',
    "qz_restarts_1h": 'sum by (hostname) (kiosk_watchdog_restarts_1h{component="qz_tray"})',
    "reboots_24h": 'changes(node_boot_time_seconds{job="packing-stations"}[24h])',
    "down_minutes_24h": 'sum_over_time((1 - up{job="packing-stations"})[24h:1m])',
}

# --- fix guides (phase 2 turns these into one-click buttons) ---
FIX = {
    "offline": "Check power and the network cable at the table. If the PC is on but unreachable, reboot it (hold the power button 5 s: a short press is ignored on purpose).",
    "printer_usb": "The Zebra is not seen on USB. Check the printer is ON, reseat the USB cable at both ends (try another USB port). The printer-watchdog re-enables the queue by itself once the Zebra is back.",
    "printer_disabled": "CUPS disabled the 'Pack Printer' queue. Usually the Zebra was unplugged/off: fix the cable first. Phase 2 button: re-enable queue + test label.",
    "printer_queue": "Labels are stuck in the queue. Check paper/ribbon and that the Zebra is not paused. Phase 2 button: cancel stuck jobs + test label.",
    "chrome_down": "The kiosk browser is not running. The kiosk-watchdog restarts it within seconds; if it stays down, reboot the station.",
    "qz_down": "QZ Tray (label printing bridge, port 8182) is down. The watchdog restarts it; if it stays down, reboot the station.",
    "qz_double": "Two QZ Tray copies are running (they fight for port 8182). Run the unified standard on this station (it removes the 2nd autostart).",
    "wms_down": "The station cannot reach the WMS (packing.example.com). Check the network/DNS; other stations at the same time = network or WMS problem.",
    "mem_low": "Memory almost full (Chrome grows if never restarted). The 03:30 clean restarts Chrome nightly; if urgent, restart Chrome outside the shift.",
    "disk_low": "Disk almost full. IT: check /var/log and old Chrome/backup files.",
    "chrome_old": f"Chrome is not the fleet version ({PINNED_CHROME}). IT: scripts/chrome-update.sh apply HOST (outside the shift).",
    "standard_drift": "The station is missing parts of the unified standard. IT: scripts/rollout-unified-standard.sh HOST (outside the shift).",
    "clean_missing": "No nightly 03:30 clean in the last 30 h (login page problems come back). IT: check kiosk-shift-reset.timer / run the unified standard.",
    "clean_skipped": "Last nightly clean was skipped or failed. It retries at 04:30; check the station's journal (kiosk-shift-reset).",
    "usb_flapping": "The Zebra keeps disconnecting (USB drops in 24 h): replace the USB cable or try another port, check the printer power cable.",
    "rebooted": "The station rebooted recently (power cut or someone turned it off). If it repeats, check the power strip/cable.",
    "no_collect": "No detailed check from the collector yet (or the station was unreachable over SSH).",
    "extra_printers": "Extra printer queues besides 'Pack Printer' (network printers auto-added). IT: remove them / run the unified standard.",
}

_cache = {"t": 0, "data": None}
_lock = threading.Lock()


def prom(q):
    u = PROM + "/api/v1/query?" + urllib.parse.urlencode({"query": q})
    with urllib.request.urlopen(u, timeout=8) as r:
        return json.load(r)["data"]["result"]


def in_shift(now=None):
    lt = time.localtime(now or time.time())
    return lt.tm_hour >= SHIFT[0] or lt.tm_hour < SHIFT[1]


def build():
    now = time.time()
    st = {}
    for r in prom('up{job="packing-stations"}'):
        m = r["metric"]; h = m.get("hostname", m.get("instance"))
        st[h] = {"name": h, "ip": m.get("instance", "").split(":")[0], "group": "DRY" if "DRY" in h.upper() else ("Repack" if "Repack" in h else "Fresh"),
                 "retired": m.get("alert_down") == "off", "no_printer": m.get("printer_alert") == "off", "m": {}}
    for name in METRICS:
        for r in prom(f'{name}{{job="packing-stations"}}'):
            h = r["metric"].get("hostname")
            if h in st:
                st[h]["m"][name] = float(r["value"][1])
    for key, q in EXPR.items():
        try:
            for r in prom(q):
                h = r["metric"].get("hostname")
                if h in st:
                    st[h]["m"][key] = float(r["value"][1])
        except Exception:
            pass
    try:
        col = json.load(open(COLLECT))
    except Exception:
        col = {"stations": [], "foreman": [], "collected_at": 0}
    byname = {}
    for c in col.get("stations", []):
        k = (c.get("host") or c.get("alias") or "").lower()
        byname[k] = c; byname[c.get("alias", "").lower()] = c
    for h, s in st.items():
        s["c"] = byname.get(h.lower(), {})
        evaluate(s, now)
    fm = col.get("foreman") if isinstance(col.get("foreman"), list) else []
    prod = {h.lower() for h in st}
    staging = []
    for f in fm:
        hg = (f.get("Host Group") or {}).get("Name", "") if isinstance(f.get("Host Group"), dict) else ""
        short = f.get("Name", "").split(".")[0]
        if hg in PACKING_GROUPS and short.lower() not in prod:   # scope: packing stations only (IT 12-23)
            staging.append({"name": short, "fqdn": f.get("Name"), "hostgroup": hg, "mac": f.get("MAC"), "ip": f.get("IP"),
                            "build": f.get("build"), "status": f.get("Global Status")})
    stations = sorted(st.values(), key=lambda s: (s["group"], s["name"].lower()))
    sev = {"ok": 0, "warn": 0, "crit": 0, "offline": 0, "retired": 0}
    for s in stations:
        sev[s["state"]] += 1
    return {"now": now, "in_shift": in_shift(now), "pinned_chrome": PINNED_CHROME,
            "collected_at": col.get("collected_at", 0), "counts": sev, "stations": stations, "staging": staging}


def evaluate(s, now):
    m, c = s["m"], s["c"]
    checks = []                                   # (level, key, title, detail)

    def add(level, key, title, detail=""):
        checks.append({"level": level, "key": key, "title": title, "detail": detail, "fix": FIX.get(key, "")})

    online = m.get("up") == 1
    s["online"] = online
    if s["retired"]:
        s["state"] = "retired"; s["checks"] = []; s["summary"] = "Out of service"; return
    if not online:
        add("crit", "offline", "Station offline", f"down {int(m.get('down_minutes_24h', 0))} min in the last 24 h")
    else:
        if not s["no_printer"]:
            if m.get("kiosk_printer_usb_present") == 0:
                add("crit", "printer_usb", "Zebra not connected (USB)")
            elif m.get("kiosk_printer_enabled") == 0:
                add("crit", "printer_disabled", "Printer queue disabled", c.get("printer_reason", ""))
            if m.get("kiosk_printer_queue_jobs", 0) >= 3:
                add("warn", "printer_queue", f"{int(m['kiosk_printer_queue_jobs'])} labels stuck in the queue")
        if m.get("kiosk_chrome_up") == 0:
            add("crit", "chrome_down", "Kiosk browser not running")
        if m.get("kiosk_qz_port_up") == 0:
            add("crit", "qz_down", "QZ Tray not answering on 8182")
        if m.get("kiosk_web_up") == 0:
            add("crit", "wms_down", "WMS not reachable from the station")
        if m.get("mem_avail_pct", 100) < 10:
            add("warn", "mem_low", f"Memory low: {m['mem_avail_pct']:.0f}% free")
        if m.get("disk_avail_pct", 100) < 10:
            add("warn", "disk_low", f"Disk low: {m['disk_avail_pct']:.0f}% free")
        if m.get("reboots_24h", 0) >= 1:
            add("warn" if m["reboots_24h"] >= 2 else "info", "rebooted", f"Rebooted {int(m['reboots_24h'])}× in 24 h")
    # detailed checks from the collector (every 15 min, SSH read-only)
    if c.get("reachable"):
        try:
            if int(c.get("qz_java") or 0) > 1:
                add("warn", "qz_double", f"{c['qz_java']} QZ Tray copies running")
        except ValueError:
            pass
        if c.get("chrome") and c["chrome"] != PINNED_CHROME:
            add("info", "chrome_old", f"Chrome {c['chrome']} (fleet: {PINNED_CHROME})")
        drift = [n for n, ok in (("nightly clean", c.get("clean_timer") == "enabled" and c.get("clean_hook", "0") != "0"),
                                 ("update window", c.get("logrotate_window") == "1"),
                                 ("needrestart", c.get("needrestart") == "l"),
                                 ("power key", c.get("powerkey") == "ignore"),
                                 ("cups-browsed off", c.get("cups_browsed") != "active"),
                                 ("IPv6 off", c.get("ipv6_off") == "1"),
                                 ("split DNS", c.get("split_dns") == "1"),
                                 ("Wazuh", c.get("wazuh") == "active")) if not ok]
        if drift:
            add("warn", "standard_drift", "Not on the unified standard", "missing: " + ", ".join(drift))
        last = c.get("clean_last", "")
        if not last:
            add("warn", "clean_missing", "No nightly clean in the last 30 h")
        elif re.search(r"WARN|abort|skip: WMS", last):
            add("info", "clean_skipped", "Last nightly clean skipped/failed", last.split(": ", 1)[-1][:90])
        try:
            if int(c.get("extra_printers") or 0) > 0 and not s["no_printer"]:
                add("info", "extra_printers", f"{c['extra_printers']} extra printer queue(s)")
            if int(c.get("usb_drops_24h") or 0) >= 4 and not s["no_printer"]:
                add("warn", "usb_flapping", f"Zebra USB dropped {c['usb_drops_24h']}× in 24 h")
        except ValueError:
            pass
    elif online:
        add("info", "no_collect", "No detailed check yet", c.get("error", ""))
    order = {"crit": 0, "warn": 1, "info": 2}
    checks.sort(key=lambda x: order[x["level"]])
    s["checks"] = checks
    levels = {x["level"] for x in checks}
    s["state"] = "offline" if not online else "crit" if "crit" in levels else "warn" if "warn" in levels else "ok"
    serious = [x for x in checks if x["level"] in ("crit", "warn")]
    notes = len(checks) - len(serious)
    s["summary"] = serious[0]["title"] if serious else ("All OK" + (f" · {notes} note{'s' if notes > 1 else ''}" if notes else ""))
    s["facts"] = {
        "ip": c.get("ip") or s["ip"], "model": c.get("model", ""), "ram_gb": c.get("ram_gb", ""),
        "chrome": c.get("chrome", ""), "printer": c.get("printer_model", "") or ("none" if s["no_printer"] else ""),
        "printer_state": c.get("printer_state", ""), "labels_shift": c.get("labels_shift", ""),
        "uptime_h": round((now - m["node_boot_time_seconds"]) / 3600, 1) if m.get("node_boot_time_seconds") else None,
        "wms_ms": round(m["kiosk_web_response_seconds"] * 1000) if m.get("kiosk_web_response_seconds") else None,
        "mem_free_pct": round(m["mem_avail_pct"]) if "mem_avail_pct" in m else None,
        "last_clean": clean_time(c.get("clean_last", "")),
    }


def clean_time(line):
    try:
        return time.strftime("%m-%d %H:%M", time.localtime(float(line.split()[0])))
    except (ValueError, IndexError):
        return ""


def fleet():
    with _lock:
        if _cache["data"] is None or time.time() - _cache["t"] > 20:
            _cache["data"] = build(); _cache["t"] = time.time()
        return _cache["data"]


# ---------------- phase 2: one-click fixes ----------------
# safe = allowed during the shift (does not log a packer out or stop printing for long)
ACTIONS = {
    "test_label":     {"label": "Print test label",         "safe": True,  "confirm": "Print one small test label on this station's Zebra?"},
    "printer_enable": {"label": "Re-enable printer",        "safe": True,  "confirm": "Re-enable the 'Pack Printer' queue?"},
    "clear_queue":    {"label": "Clear stuck labels",       "safe": True,  "confirm": "Cancel ALL labels waiting in the queue? Packers must reprint them."},
    "restart_qz":     {"label": "Restart QZ Tray",          "safe": False, "confirm": "Restart QZ Tray? Printing stops ~10 s."},
    "clean_chrome":   {"label": "Clean + restart Chrome",   "safe": False, "confirm": "Clean the browser and restart it? The packer is LOGGED OUT of the WMS."},
    "reboot":         {"label": "Reboot station",           "safe": False, "confirm": "Reboot this station in 1 minute? It is down ~2 min."},
    "netboot":        {"label": "Reboot into network (rebuild)", "safe": False, "it": True,
                       "confirm": "Reboot ONCE into network boot? It only rebuilds if IT moved the port to VLAN 50 AND Build is ON in Foreman (Deployment section). Otherwise it just boots normally."},
}
SSH_KEY = os.environ.get("FC_SSH_KEY", "/var/lib/fleet-console/ssh/id_ed25519")
SSH_USER = os.environ.get("FC_SSH_USER", "ubuntu")
LOG = os.environ.get("FC_ACTION_LOG", "/var/lib/fleet-console/actions.jsonl")
_alock = threading.Lock()


def run_action(station, action, who):
    a = ACTIONS.get(action)
    if not a:
        return 400, {"ok": False, "error": "unknown action"}
    data = fleet()
    s = next((x for x in data["stations"] if x["name"] == station), None)
    if not s:
        return 404, {"ok": False, "error": "unknown station"}
    if s["state"] in ("offline", "retired"):
        return 409, {"ok": False, "error": "station is offline / out of service"}
    if data["in_shift"] and not a["safe"]:
        return 409, {"ok": False, "error": "not allowed during the shift (4 PM - 3 AM): it would interrupt the packer"}
    ip = (s.get("facts") or {}).get("ip") or s["ip"]
    t0 = time.time()
    try:
        p = subprocess.run(["ssh", "-i", SSH_KEY, "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "-o", "IdentitiesOnly=yes",
                            "-o", "StrictHostKeyChecking=accept-new", "-o", "UserKnownHostsFile=/var/lib/fleet-console/ssh/known_hosts",
                            f"{SSH_USER}@{ip}", action], capture_output=True, text=True, timeout=60)
        ok, out = p.returncode == 0, (p.stdout + p.stderr).strip()[-600:]
    except subprocess.TimeoutExpired:
        ok, out = False, "timeout"
    rec = {"t": int(t0), "who": who, "station": station, "ip": ip, "action": action, "ok": ok,
           "secs": round(time.time() - t0, 1), "out": out, "in_shift": data["in_shift"]}
    with _alock, open(LOG, "a") as f:
        f.write(json.dumps(rec) + "\n")
    with _lock:
        _cache["t"] = 0                                   # refresh health on next load
    return (200 if ok else 502), rec


def action_log(n=100, station=None):
    try:
        lines = open(LOG).read().splitlines()[-2000:]
    except FileNotFoundError:
        return []
    recs = [json.loads(l) for l in lines if l.strip()]
    if station:
        recs = [r for r in recs if r["station"] == station]
    return recs[-n:][::-1]



# ---------------- phase 3: lifecycle + deployment (Foreman API, packing stations only) ----------------
FENV = os.environ.get("FC_FOREMAN_ENV", "/var/lib/fleet-console/foreman.env")
HG_TYPE = {"ws-packing": "x86", "pi5-kiosk": "pi"}


def _fenv():
    d = {}
    for l in open(FENV):
        if "=" in l:
            k, v = l.strip().split("=", 1); d[k] = v
    return d


def foreman(method, path, body=None):
    import base64, ssl
    e = _fenv()
    req = urllib.request.Request(e["FOREMAN_URL"] + "/api" + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json", "Accept": "application/json",
                                          "Authorization": "Basic " + base64.b64encode(f"{e['FOREMAN_USER']}:{e['FOREMAN_PASS']}".encode()).decode()})
    ctx = ssl.create_default_context(); ctx.check_hostname = False; ctx.verify_mode = ssl.CERT_NONE   # Foreman self-signed, LAN only
    try:
        with urllib.request.urlopen(req, timeout=20, context=ctx) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as err:
        try:
            return err.code, json.load(err)
        except ValueError:
            return err.code, {"error": str(err)}


def lifecycle():
    code, d = foreman("GET", "/hosts?per_page=500&search=" + urllib.parse.quote("hostgroup = ws-packing or hostgroup = pi5-kiosk"))
    if code != 200:
        return {"error": f"Foreman API {code}", "hosts": []}
    fl = fleet()
    prod = {s["name"].lower(): s for s in fl["stations"]}
    out = []
    for h in d.get("results", []):
        short = h["name"].split(".")[0]
        st = prod.get(short.lower())
        if st and st.get("retired"):
            state = "retired"
        elif h.get("build"):
            state = "deploying"
        elif st:
            state = "production"
        else:
            state = "not_deployed"
        out.append({"name": short, "fqdn": h["name"], "id": h["id"], "type": HG_TYPE.get(h.get("hostgroup_name"), "?"),
                    "hostgroup": h.get("hostgroup_name"), "mac": h.get("mac"), "ip": (st or {}).get("ip") or h.get("ip"),
                    "build": bool(h.get("build")), "installed_at": h.get("installed_at"), "state": state,
                    "health": (st or {}).get("state")})
    order = {"deploying": 0, "not_deployed": 1, "production": 2, "retired": 3}
    return {"hosts": sorted(out, key=lambda x: (order[x["state"]], x["name"])), "in_shift": fl["in_shift"]}


NAME_RE = re.compile(r"^(ws-pack-(dry|fresh|fres)\d{2}|packing-pi-[0-9a-z]{2,12})$", re.I)
MAC_RE = re.compile(r"^([0-9a-f]{2}:){5}[0-9a-f]{2}$")


def lifecycle_action(body, who):
    op, name = str(body.get("op", "")), str(body.get("name", "")).strip()
    rec = {"t": int(time.time()), "who": who, "station": name, "action": "lifecycle:" + op}
    if in_shift() and op in ("build_on",):
        return 409, {"ok": False, "error": "Build ON is not allowed during the shift (4 PM - 3 AM)"}
    if op == "register":
        typ, mac = body.get("type"), str(body.get("mac", "")).strip().lower().replace("-", ":")
        if not NAME_RE.match(name):
            return 400, {"ok": False, "error": "name must look like WS-Pack-Fresh16 / WS-Pack-DRY09 (x86) or packing-pi-<id> (Pi)"}
        if not MAC_RE.match(mac):
            return 400, {"ok": False, "error": "MAC must look like 02:00:00:00:00:01"}
        hg = {"x86": "ws-packing", "pi": "pi5-kiosk"}.get(typ)
        if not hg:
            return 400, {"ok": False, "error": "type must be x86 or pi"}
        c, g = foreman("GET", "/hostgroups?search=" + urllib.parse.quote(f"name = {hg}"))
        hgid = (g.get("results") or [{}])[0].get("id")
        host = {"name": name.lower(), "hostgroup_id": hgid, "build": False, "managed": True,
                "interfaces_attributes": [{"mac": mac, "primary": True, "provision": True, "managed": True}]}
        if typ == "pi":
            serial = str(body.get("pi_serial", "")).strip().lower()
            if not re.match(r"^[0-9a-f]{8}$", serial):
                return 400, {"ok": False, "error": "Pi needs pi_serial = last 8 hex digits of the serial"}
            host["host_parameters_attributes"] = [{"name": "pi_serial", "value": serial, "parameter_type": "string"}]
        code, r = foreman("POST", "/hosts", {"host": host})
        ok = code in (200, 201)
        rec.update(ok=ok, out=f"registered in {hg} (Build OFF)" if ok else json.dumps(r.get("error", r))[:300])
    elif op in ("build_on", "build_off"):
        hosts = {h["name"].lower(): h for h in lifecycle()["hosts"]}
        h = hosts.get(name.lower())
        if not h:
            return 404, {"ok": False, "error": "not a packing station in Foreman"}
        code, r = foreman("PUT", f"/hosts/{h['id']}", {"host": {"build": op == "build_on"}})
        ok = code == 200
        rec.update(ok=ok, out=("Build ON: next network boot reinstalls it" if op == "build_on" else "Build OFF: network boot just starts the local disk") if ok else json.dumps(r.get("error", r))[:300])
    else:
        return 400, {"ok": False, "error": "unknown op"}
    with _alock, open(LOG, "a") as f:
        f.write(json.dumps(rec) + "\n")
    return (200 if rec["ok"] else 502), rec


class H(BaseHTTPRequestHandler):
    server_version = "fleet-console/1"

    def log_message(self, *a):
        pass

    def send(self, code, body, ctype="application/json"):
        b = body if isinstance(body, bytes) else body.encode()
        self.send_response(code); self.send_header("Content-Type", ctype); self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

    def do_GET(self):
        ip = ipaddress.ip_address(self.client_address[0])
        if not any(ip in n for n in ALLOWED):
            return self.send(403, "Fleet Console: access restricted (IT only until Google sign-in is enabled)", "text/plain")
        p = self.path.split("?")[0]
        if p == "/healthz":
            return self.send(200, "ok", "text/plain")
        if p == "/api/actions":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            return self.send(200, json.dumps({"actions": ACTIONS, "log": action_log(200, (q.get("station") or [None])[0])}))
        if p == "/api/lifecycle":
            try:
                return self.send(200, json.dumps(lifecycle()))
            except Exception as e:
                return self.send(502, json.dumps({"error": str(e), "hosts": []}))
        if p == "/api/fleet":
            try:
                return self.send(200, json.dumps(fleet()))
            except Exception as e:
                return self.send(502, json.dumps({"error": str(e)}))
        if p in ("/portal", "/portal/"):                     # Example Warehouse LAN portal (all web pages), built in lan-handbook/portal
            with open(os.path.join(HERE, "static", "portal.html"), "rb") as f:
                return self.send(200, f.read(), "text/html; charset=utf-8")
        if p in ("/", "/index.html"):
            with open(os.path.join(HERE, "static", "index.html"), "rb") as f:
                return self.send(200, f.read(), "text/html; charset=utf-8")
        self.send(404, '{"error":"not found"}')

    def do_POST(self):
        ip = ipaddress.ip_address(self.client_address[0])
        if not any(ip in n for n in ALLOWED):
            return self.send(403, '{"error":"access restricted"}')
        if self.path.split("?")[0] not in ("/api/action", "/api/lifecycle") or self.headers.get("X-FC") != "1":
            return self.send(404, '{"error":"not found"}')
        try:
            body = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length", 0)), 4096)) or b"{}")
        except ValueError:
            return self.send(400, '{"error":"bad json"}')
        who = self.headers.get("X-Forwarded-Email") or str(ip)
        if self.path.split("?")[0] == "/api/lifecycle":
            code, res = lifecycle_action(body, who)
            with _lock:
                _cache["t"] = 0
            return self.send(code, json.dumps(res))
        code, res = run_action(str(body.get("station", "")), str(body.get("action", "")), who)
        self.send(code, json.dumps(res))


if __name__ == "__main__":
    port = int(os.environ.get("FC_PORT", "80"))
    srv = ThreadingHTTPServer(("0.0.0.0", port), H); srv.daemon_threads = True
    print(f"fleet-console on :{port}", flush=True); srv.serve_forever()
