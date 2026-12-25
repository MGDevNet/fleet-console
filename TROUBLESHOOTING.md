# Fleet Console: deploy and troubleshooting

> **If the console is down, the packing stations still work.** To fix a station by hand, use
> `sudo station-doctor` on the station (see Foreman_Deploy_Packing/docs/TROUBLESHOOTING.md).

## What runs where
| Part | Where | Check |
|---|---|---|
| Web app | **CT 107 `fleet-console`**, 10.0.50.41, on pve8, disk on the NAS, HA | `ssh root@10.0.50.41 systemctl status fleet-console`, `curl -s localhost/healthz` (on the CT) |
| Live data | Prometheus on monitor-metrics 10.0.50.10:9090 | `curl -s http://10.0.50.10:9090/-/ready` |
| Detailed checks | collector, cron `*/15` on the IT laptop → `/var/lib/fleet-console/collect.json` | `tail ~/vscode/fleet-console/collector/collect.log` |
| One-click fixes | SSH from the CT with key `/var/lib/fleet-console/ssh/id_ed25519` → `/usr/local/sbin/fleet-action` on the station | `journalctl -t fleet-action` on the station, `/var/lib/fleet-console/actions.jsonl` on the CT |

## Problems and fixes
| Symptom | Fix |
|---|---|
| Page does not open | Is the CT running? (Proxmox → CT 107; HA restarts it.) Then `systemctl restart fleet-console`. Only allowed IPs can open it (`FC_ALLOWED` in the service file). Others get "access restricted". |
| "checks N h ago" (old) | The collector is not running: IT laptop off, or the cron is broken. Run it by hand: `python3 -I ~/vscode/fleet-console/collector/fleet_collect.py` |
| All stations grey/empty | Prometheus is down (monitor-metrics VM 131): `ssh ubuntu@10.0.50.10 systemctl status prometheus` |
| A fix button fails "Permission denied" | The station lacks fleet-action or the console key. IT: `bash scripts/rollout-unified-standard.sh HOST` (Foreman repo). |
| A button is locked 🔒 | It interrupts the packer, so it is blocked 4 PM–3 AM by design. Use `sudo station-doctor <fix>` at the station if it is really free. |
| Station missing from the console | It is not in Prometheus targets (`/etc/prometheus/targets/packing-stations.yml` on 10.0.50.10). Add it and `pkill -HUP prometheus`. |

## Deploy / update
```bash
# from the IT laptop, in this repo
rsync -a --delete app/ root@10.0.50.41:/opt/fleet-console/ && ssh root@10.0.50.41 'chmod -R a+rX /opt/fleet-console; systemctl restart fleet-console'
```
**Rebuild the CT from zero** (pve8):
1. `pct create 107 synology:vztmpl/ubuntu-24.04-standard_24.04-2_amd64.tar.zst --hostname fleet-console --cores 2 --memory 2048 --rootfs synology:8 --net0 name=eth0,bridge=vmbr0,ip=10.0.50.41/24,gw=10.0.50.1 --unprivileged 1 --onboot 1`, then start it, and `ha-manager add ct:107`.
2. On the CT:
   - `apt install python3 openssh-client`
   - `useradd --system fleet`
   - create `/var/lib/fleet-console` (root:fleet 770) and `/var/lib/fleet-console/ssh` (fleet 700)
3. Copy `app/` to `/opt/fleet-console`. Install the systemd unit (see README); it runs as user `fleet` on :80 with CAP_NET_BIND_SERVICE.
4. **New console key?** Generate it with `sudo -u fleet ssh-keygen -t ed25519 -f /var/lib/fleet-console/ssh/id_ed25519 -C fleet-console@10.0.50.41`. Then copy the `.pub` to `Foreman_Deploy_Packing/config/fleet-console.pub` and re-run the unified rollout so the stations trust the new key.
