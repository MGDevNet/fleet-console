#!/usr/bin/env python3
"""Fleet Console collector (runs on the IT laptop, cron every 15 min). READ-ONLY.

Every x86 packing station (from ~/.ssh/config TP-* aliases) gets one SSH call with a small remote script.
It reads: standard items, Chrome version, last 03:30 clean, QZ instances, labels this shift, printer state.
It also reads the Foreman host list (hammer on 10.0.50.97) and the latest shift-report JSON.
The result is written to /var/lib/fleet-console/collect.json on the fleet-console CT (10.0.50.41).
Nothing on any station or on Foreman is changed.
"""
import concurrent.futures as cf, json, os, re, subprocess, sys, time, datetime as dt
from zoneinfo import ZoneInfo

TZ = ZoneInfo("America/New_York")
HOME = os.path.expanduser("~")
OUT_LOCAL = os.path.join(HOME, "vscode/fleet-console/collector/last-collect.json")
DEST = "root@10.0.50.41:/var/lib/fleet-console/collect.json"   # CT 107 fleet-console
REPORT_SITE = os.path.join(HOME, "agents/packing-stations/reports/site")

REMOTE = r'''
shift_start=$(python3 - <<'PY'
import datetime as d
from zoneinfo import ZoneInfo
n=d.datetime.now(ZoneInfo("America/New_York")); s=n.replace(hour=16,minute=0,second=0,microsecond=0)
if n.hour<16: s-=d.timedelta(days=1)
print(int(s.timestamp()))
PY
)
labels=$(lpstat -W completed -o 2>/dev/null | awk '{print $4,$5,$6,$7,$8}' | python3 -c "
import sys,datetime as d
S=$shift_start; n=0
for l in sys.stdin:
    try: t=d.datetime.strptime(l.strip(),'%a %b %d %H:%M:%S %Y').replace(tzinfo=d.timezone.utc).timestamp()
    except Exception: continue
    n+= t>=S
print(n)")
clean=$(journalctl -t kiosk-shift-reset -t kiosk-clean --since "-30h" --no-pager -o short-unix 2>/dev/null | grep -E "done:|profile cleaned|WARN|abort|skip: WMS" | tail -1)
echo "host=$(hostname)"
echo "chrome=$(google-chrome --version 2>/dev/null | grep -oE '[0-9]+(\.[0-9]+)+')"
echo "qz_java=$(ps -eo args | grep -c '^java -Xms512m.*qz')"
echo "clean_hook=$(grep -c maybe_clean_profile /home/ubuntu/kiosk-watchdog.sh 2>/dev/null)"
echo "clean_timer=$(systemctl is-enabled kiosk-shift-reset.timer 2>/dev/null | head -1)"
echo "clean_last=$clean"
echo "logrotate_window=$(systemctl show logrotate.timer -p TimersCalendar 2>/dev/null | grep -c '04:50')"
echo "needrestart=$(grep -hE '^\$nrconf\{restart\}' /etc/needrestart/conf.d/* 2>/dev/null | grep -oE "'[a-z]'" | tr -d "'" | tail -1)"
echo "powerkey=$(busctl get-property org.freedesktop.login1 /org/freedesktop/login1 org.freedesktop.login1.Manager HandlePowerKey 2>/dev/null | cut -d'"' -f2)"
echo "cups_browsed=$(systemctl is-active cups-browsed 2>/dev/null)"
echo "ipv6_off=$(cat /proc/sys/net/ipv6/conf/all/disable_ipv6 2>/dev/null)"
echo "split_dns=$(resolvectl status 2>/dev/null | grep -q 172.31 && echo 1 || echo 0)"
echo "wazuh=$(systemctl is-active wazuh-agent 2>/dev/null)"
echo "alloy=$(systemctl is-active alloy 2>/dev/null)"
echo "printer_state=$(lpstat -p 'Pack Printer' 2>/dev/null | head -1 | grep -oE 'idle|printing|disabled|stopped')"
echo "printer_reason=$(lpstat -p 'Pack Printer' 2>/dev/null | sed -n 2p | sed 's/^[[:space:]]*//' | cut -c1-80)"
echo "printer_model=$(lpstat -v 'Pack Printer' 2>/dev/null | grep -oE 'ZD[0-9]+-[0-9]+dpi' | head -1)"
echo "extra_printers=$(lpstat -p 2>/dev/null | grep -c '^printer' | awk '{print $1-1}')"
echo "labels_shift=$labels"
echo "usb_drops_24h=$(journalctl -k --since -24h --no-pager 2>/dev/null | grep -cE 'usblp[0-9]+: removed')"
echo "ram_gb=$(free -g | awk '/Mem:/{print $2+1}')"
echo "model=$(cat /sys/class/dmi/id/sys_vendor /sys/class/dmi/id/product_name 2>/dev/null | paste -sd' ')"
echo "ip=$(hostname -I | cut -d' ' -f1)"
echo "boot=$(date -d "$(uptime -s)" +%s)"
'''


def ssh_hosts():
    hosts = []
    for line in open(os.path.join(HOME, ".ssh/config")):
        m = re.match(r"^\s*Host\s+(TP\S+)", line, re.I)
        if m and "*" not in m.group(1):
            hosts.append(m.group(1))
    return hosts


def collect(h):
    t0 = time.time()
    try:
        p = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6", h, "bash", "-s"],
                           input=REMOTE, capture_output=True, text=True, timeout=60)
        kv = dict(l.split("=", 1) for l in p.stdout.splitlines() if "=" in l)
        if p.returncode != 0 or "host" not in kv:
            return {"alias": h, "reachable": False, "error": (p.stderr.strip().splitlines() or ["no output"])[-1][:140]}
        kv.update(alias=h, reachable=True, secs=round(time.time() - t0, 1))
        return kv
    except subprocess.TimeoutExpired:
        return {"alias": h, "reachable": False, "error": "timeout"}


def foreman_hosts():
    """Foreman API (read-only, creds stay on Foreman in /etc/pi5-sync.conf): name, group, MAC, IP, build flag."""
    cmd = ("sudo -n bash -c 'source /etc/pi5-sync.conf; curl -sk -u \"$FOREMAN_USER:$FOREMAN_PASS\" "
           "\"https://localhost/api/hosts?per_page=500\"'")
    try:
        p = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6", "itadmin@10.0.50.97", cmd],
                           capture_output=True, text=True, timeout=90)
        return [{"Name": h.get("name"), "Host Group": {"Name": h.get("hostgroup_name")}, "MAC": h.get("mac"), "IP": h.get("ip"),
                 "build": h.get("build"), "Global Status": h.get("global_status_label"),
                 "installed_at": h.get("installed_at")} for h in json.loads(p.stdout).get("results", [])]
    except Exception as e:
        return {"error": str(e)[:200]}


def report_json(name):
    try:
        return json.load(open(os.path.join(REPORT_SITE, name)))
    except Exception:
        return None


def main():
    with cf.ThreadPoolExecutor(12) as ex:
        stations = list(ex.map(collect, ssh_hosts()))
    doc = {
        "collected_at": int(time.time()),
        "collected_at_et": dt.datetime.now(TZ).strftime("%Y-%m-%d %H:%M"),
        "pinned_chrome": "159.0.8154.112",
        "stations": stations,
        "foreman": foreman_hosts(),
        "shift_report": {"summary": report_json("summary.json"), "stations": report_json("stations.json"),
                         "wms_time": report_json("wms_time.json")},
    }
    os.makedirs(os.path.dirname(OUT_LOCAL), exist_ok=True)
    json.dump(doc, open(OUT_LOCAL, "w"), indent=1)
    r = subprocess.run(["scp", "-q", "-o", "BatchMode=yes", OUT_LOCAL, DEST], capture_output=True, text=True, timeout=60)
    ok = sum(1 for s in stations if s.get("reachable"))
    print(f"{doc['collected_at_et']} fleet collect: {ok}/{len(stations)} stations, "
          f"foreman {len(doc['foreman']) if isinstance(doc['foreman'], list) else 'ERR'} hosts, push rc={r.returncode} {r.stderr.strip()[:120]}")


if __name__ == "__main__":
    main()
