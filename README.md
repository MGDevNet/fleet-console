# Fleet Console: Example Warehouse packing line

> Generic version of a system I built and run at work. Company names, addresses, hostnames, accounts and keys are examples: change them for your own network.

> **Something broken? → [TROUBLESHOOTING.md](TROUBLESHOOTING.md)** (step by step: checks, fixes, deploy, rollback).

One web page with the health of every packing station. **Scope: packing stations only: x86 (Foreman `ws-packing`) and Pi 5 (`pi5-kiosk`).** Plan: phase 1 = **read-only health (live)**, phase 2 = one-click fixes, phase 3 = deployment (Foreman) + lifecycle, phase 4 = leads login.

- **URL:** http://10.0.50.41/ (CT 107 `fleet-console` on pve8, disk on the NAS, under HA)
- **Access:** only the IT laptop 10.0.60.26 (`FC_ALLOWED`) until Google sign-in (oauth2-proxy) is enabled.

## How it works
| Part | Where | What |
|---|---|---|
| `app/fleet_console.py` + `app/static/index.html` | CT 107, `/opt/fleet-console`, `fleet-console.service` (port 80, user `fleet`) | Python stdlib. Queries Prometheus `10.0.50.10:9090` live (node + kiosk metrics), reads `/var/lib/fleet-console/collect.json`, evaluates each station, serves the page + `/api/fleet` |
| `collector/fleet_collect.py` | IT laptop, cron `*/15` | Read-only SSH to every station (unified standard, Chrome version, last 03:30 clean, QZ copies, labels this shift, Zebra USB drops) + Foreman API host list (read-only) + latest shift report, then scp to CT 107 |

## States and checks
- **States:** Healthy / Warning / Problem / Offline / Out of service (target label `alert_down: off`) / Not deployed (in Foreman `ws-packing`/`ws-receiving`/`pi5-kiosk` but not in Prometheus).
- **Problem (red):** offline, Zebra not on USB, queue disabled, Chrome down, QZ not answering on 8182, WMS unreachable.
- **Warning (amber):** labels stuck, memory/disk < 10 %, 2+ reboots in 24 h, 2 QZ copies, not on the unified standard, no nightly clean, Zebra USB drops ≥ 4 in 24 h.
- **Note (blue):** Chrome not on the pinned version, last clean skipped, extra printer queues, 1 reboot.
- Every check shows its **fix guide**. Phase 2 turns these into buttons (shift-safe rules + action log).

## Deploy
```bash
rsync -a --delete app/ root@10.0.50.41:/opt/fleet-console/ && ssh root@10.0.50.41 systemctl restart fleet-console
```

## Phase 2: one-click fixes
Buttons in each station's panel run `/usr/local/sbin/fleet-action` on the station over SSH, with the console key locked to that script (`restrict,command=...`).
- **Safe in the shift:** test label, re-enable printer, clear stuck labels.
- **Locked 4 PM–3 AM:** restart QZ, clean + restart Chrome, reboot, reboot into network.
- **Log:** `/var/lib/fleet-console/actions.jsonl` on the CT and `journalctl -t fleet-action` on the station.

## Phase 3: lifecycle + deployment (Foreman)
- **Deployment section:** every packing station in Foreman with its state: Not deployed / Deploying / Production / Out of service, plus Build ON/OFF buttons and a **Register new station** form (name + MAC; for a Pi also the serial).
- **Rebuild wizard** in each station:
  1. IT moves the port to VLAN 50.
  2. Build ON (locked in the shift, type the name to confirm).
  3. Reboot into network.
  4. Wait ~30 min.
  5. IT moves the port back to VLAN 70.
- **Foreman API user `fleet-console`:** role "Fleet Console" can view/create/edit/build hosts **only in host groups ws-packing / pi5-kiosk**, enforced by Foreman. The password is only in `/var/lib/fleet-console/foreman.env` (600, user fleet).
- **Not automated yet:** the VLAN change (IT, by choice) and adding a new station to Prometheus targets.
