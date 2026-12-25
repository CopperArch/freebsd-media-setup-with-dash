#!/usr/bin/env python3.11
"""
status-collect.py — FreeBSD edition. Gathers host + jail state into one JSON
blob for the desktop status dashboard, emitting the SAME schema the Linux
edition's index.html consumes so the collector side needs no schema changes
(the dashboard's "Jails (containers)" panel shows Bastille jails under this
schema's "docker" key -- see collect_docker() below).

Retargeted sources vs. the Linux edition:
  /proc/*            -> sysctl (kern.cp_time(s), vm.stats, kern.boottime, hw.*)
  lm-sensors         -> sysctl dev.cpu.N.temperature / hw.acpi.thermal
  docker ps/inspect  -> jls + jexec (state, per-service health)
  gluetun logs       -> wg handshake + exit-IP probe from inside the vpn jail
  df --output/-B1    -> df -k (portable) x1024
  systemctl --failed -> rc services enabled-but-not-running
  apt -s upgrade     -> pkg upgrade -n  (+ pkg audit for the "security" count)

Run from cron, which starts a one-minute `--loop 60 10` (every 10 s).
"""
from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from pathlib import Path

from status_keys import (HOME_DIR, installed_jails, jail_ip, load_env,
                         load_group)

OUT_DIR = HOME_DIR / ".local/share/status-dashboard"
OUT_FILE = OUT_DIR / "status.json"
LOG_DIR = HOME_DIR / ".dbmedia/maintenance-logs"

# Set to a country name to be warned when the tunnel exits somewhere else;
# blank (the default) means any exit country is fine.
EXPECTED_VPN_COUNTRY = ""
DAILY_ROUTINE_NEXT_RUN = "03:00 daily"
INTERESTING_MOUNTS = {"/", "{{MEDIA_POOL}}", "{{NEXTCLOUD_DATA}}",
                      "/var", "/usr", "/boot", "/tmp"}

# Managed jails and the port each app's WebUI/API listens on inside its jail.
# The collector runs on the host and reaches jails on the bastille0 bridge by
# IP (subnet.N), so probes target the jail IP, not localhost.
# Only the jails that exist on this machine: a stack the profile left off
# (VPN, Nextcloud) is not installed, and must not be reported as down.
JAILS = installed_jails(
    ["jellyfin", "plex", "prowlarr", "bazarr", "seerr", "caddy", "nextcloud",
     "nextcloud-db", "vpn", "qbittorrent", "sonarr", "radarr"])
PORTS = {"jellyfin": 8096, "plex": 32400, "prowlarr": 9696, "bazarr": 6767,
         "seerr": 5055, "caddy": 80, "nextcloud": 80, "qbittorrent": 8080, "sonarr": 8989,
         "radarr": 7878}

KEYS = load_env()
def _url(jail, path=""):
    return f"http://{jail_ip(jail)}:{PORTS[jail]}{path}"

QBIT = {"url": _url("qbittorrent"), "user": KEYS.get("QBIT_USER", "admin"),
        "pass": KEYS.get("QBIT_PASS", "")}
RADARR = {"url": _url("radarr"), "key": KEYS.get("RADARR_KEY", "")}
SONARR = {"url": _url("sonarr"), "key": KEYS.get("SONARR_KEY", "")}
PROWLARR = {"url": _url("prowlarr"), "key": KEYS.get("PROWLARR_KEY", "")}
JELLYFIN = {"url": _url("jellyfin"), "key": KEYS.get("JELLYFIN_KEY", "")}
PLEX = {"url": _url("plex"), "token": None}

SERVICE_PROBES = [(label, _url(jail, path), codes) for label, jail, path, codes in (
    ("qBittorrent", "qbittorrent", "", (200, 401, 403)),
    ("Prowlarr", "prowlarr", "", (200, 401)),
    ("Radarr", "radarr", "", (200, 401)),
    ("Sonarr", "sonarr", "", (200, 401)),
    ("Seerr", "seerr", "", (200, 307, 302)),
    ("Plex", "plex", "/identity", (200,)),
    ("Jellyfin", "jellyfin", "/health", (200,)),
    ("Bazarr", "bazarr", "", (200, 401, 302)),
    ("Caddy", "caddy", "", (200, 301, 302, 308, 404, 502)),
    ("Nextcloud", "nextcloud", "/status.php", (200,)),
) if jail in JAILS]

# The VPN "hub" jail and the jails confined to its tunnel (was gluetun netns).
GROUP_HUB, GROUP_MEMBERS = load_group()

TIMEOUT = 8


# ── helpers ──────────────────────────────────────────────────────────────────
def run(cmd, timeout=15):
    try:
        p = subprocess.run(cmd, shell=isinstance(cmd, str), capture_output=True,
                           text=True, timeout=timeout)
        return p.stdout
    except Exception:
        return ""


def sysctl(name, default=""):
    out = run(["sysctl", "-n", name], timeout=6).strip()
    return out or default


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **kw):
        return None  # tell urlopen not to follow -- see http()'s follow_redirects


_no_redirect_opener = urllib.request.build_opener(_NoRedirect)


_reach = {}


def reachable(url):
    """One short TCP connect per host:port per run. A stopped jail's address
    answers nothing at all, and without this every API call to it waits out
    its own 20-25 s timeout -- the collector then takes longer than the
    minute between its runs."""
    u = urllib.parse.urlsplit(url)
    key = (u.hostname, u.port or (443 if u.scheme == "https" else 80))
    if key not in _reach:
        try:
            socket.create_connection(key, timeout=3).close()
            _reach[key] = True
        except OSError:
            _reach[key] = False
    return _reach[key]


def http(url, headers=None, timeout=TIMEOUT, data=None, method=None,
         follow_redirects=True):
    if not reachable(url):
        return None, ""
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    opener = urllib.request.urlopen if follow_redirects else _no_redirect_opener.open
    try:
        with opener(req, timeout=timeout) as r:
            return r.getcode(), r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        try:
            return e.code, e.read().decode("utf-8", "replace")
        except Exception:
            return e.code, ""
    except Exception:
        return None, ""


def http_json(url, headers=None, timeout=TIMEOUT):
    code, body = http(url, headers, timeout)
    if code != 200:
        return None
    try:
        return json.loads(body)
    except Exception:
        return None


def guard(name, fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except Exception as e:  # noqa: BLE001
        return {"error": f"{type(e).__name__}: {e}"}


def human(n, unit=1024):
    n = float(n or 0)
    for s in ("B", "K", "M", "G", "T", "P"):
        if abs(n) < unit:
            return f"{n:.0f}{s}" if s in ("B", "K") else f"{n:.1f}{s}"
        n /= unit
    return f"{n:.1f}E"


def jexec(jail, argv, timeout=15):
    """Run a command INSIDE a jail (the docker-exec replacement).

    jexec directly, the way `bastille cmd` does underneath, and not through
    bastille: every bastille command builds its jail list in fixed
    /tmp/bastille-list-<jail> files, so two running at once wipe each
    other's list. This collector runs every 10 s, and going through bastille
    made `bastille list` come back empty for anything else on the machine
    (the installer then tried to create jails that already existed)."""
    return run(["jexec", "-l", "-U", "root", jail] + argv, timeout=timeout)


# ── host ─────────────────────────────────────────────────────────────────────
def cpu_read():
    """Raw (total, idle) ticks: the aggregate, then one pair per core, from
    kern.cp_time / kern.cp_times. Columns: user nice sys intr idle."""
    vals = [int(x) for x in sysctl("kern.cp_time").split()]
    agg = (sum(vals), vals[4]) if len(vals) >= 5 else None
    raw = [int(x) for x in sysctl("kern.cp_times").split()]
    cores = []
    for i in range(0, len(raw) - 4, 5):
        c = raw[i:i + 5]
        cores.append((sum(c), c[4]))
    return agg, cores


def cpu_usage(a, b):
    """Busy% total + per-core between two cpu_read() samples."""
    def busy(x, y):
        dt = y[0] - x[0]; di = y[1] - x[1]
        return round(100.0 * (dt - di) / dt, 1) if dt > 0 else 0.0

    (a_t, a_c), (b_t, b_c) = a, b
    total = busy(a_t, b_t) if a_t and b_t else 0.0
    cores = [busy(a_c[i], b_c[i]) for i in range(min(len(a_c), len(b_c)))]
    return {"total": total, "cores": cores}


def cpu_sample():
    """Busy% total + per-core over a short sampling window."""
    a = cpu_read()
    time.sleep(0.4)
    return cpu_usage(a, cpu_read())


def collect_sensors():
    """Temps from sysctl (coretemp/amdtemp expose dev.cpu.N.temperature;
    ACPI exposes hw.acpi.thermal.tzN.temperature). Values are like '54.0C'."""
    temps, fans = [], []
    # Only the two subtrees that hold temperatures: this runs every 2 s for
    # the live gauges, and `sysctl -a` walks thousands of values.
    raw = run(["sysctl", "dev.cpu", "hw.acpi.thermal"], timeout=10)
    for line in raw.splitlines():
        m = re.match(r"(dev\.cpu\.(\d+)\.temperature|hw\.acpi\.thermal\.tz\d+\.temperature):\s*([\d.]+)C", line)
        if m:
            label = ("cpu%s" % m.group(2)) if m.group(2) else "acpi"
            temps.append({"chip": "cpu", "label": label,
                          "value": round(float(m.group(3)), 1), "crit": None})
    return {"temps": temps, "fans": fans}


# Readings that change with a package upgrade or a reboot, not from one
# minute to the next. Kept for the life of the process, so the 10 s loop
# (see main) asks for each once a minute, as the once-a-minute collector did.
_SLOW = {}


# A temperature only counts as a problem when it stays high: brief turbo spikes
# to 95C+ are normal for many CPUs. Readings over the last few minutes live here.
HEAT_FILE = OUT_DIR / "heat-history.json"
HEAT_SHARE, HEAT_KEEP = 0.92, 6        # warn when >= 92% of the limit in 4 of the last 6 readings
# Jails you keep stopped on purpose (one name per line): shown grey, never a fault.
OFF_ON_PURPOSE_FILE = HOME_DIR / ".config/status-dashboard/off-on-purpose"


def off_on_purpose():
    try:
        return {l.strip() for l in OFF_ON_PURPOSE_FILE.read_text().splitlines()
                if l.strip() and not l.startswith("#")}
    except OSError:
        return set()


def sustained_heat(temps):
    """The hottest sensor of each chip that has been >= HEAT_SHARE of its limit in
    most recent readings. Keeps a short history so a single turbo spike never warns."""
    hot = {}
    for t in temps:
        if t.get("crit") and t["value"] >= t["crit"] * HEAT_SHARE:
            if t["chip"] not in hot or t["value"] > hot[t["chip"]]["value"]:
                hot[t["chip"]] = t
    try:
        hist = json.loads(HEAT_FILE.read_text())
    except (OSError, ValueError):
        hist = []
    hist = (hist + [sorted(hot)])[-HEAT_KEEP:]
    try:
        HEAT_FILE.write_text(json.dumps(hist))
    except OSError:
        pass
    return [t for chip, t in hot.items() if sum(chip in h for h in hist) >= 4]


def slow(key, fn):
    if key not in _SLOW:
        _SLOW[key] = fn()
    return _SLOW[key]


def collect_memory():
    names = ["hw.pagesize", "hw.physmem", "vm.stats.vm.v_free_count",
             "vm.stats.vm.v_inactive_count", "vm.stats.vm.v_cache_count",
             "vm.stats.vm.v_wire_count"]
    vals = run(["sysctl", "-n"] + names, timeout=6).split()
    if len(vals) != len(names):
        vals = ["4096", "0", "0", "0", "0", "0"]
    pagesize, total, free, inactive, cache, wired = (int(v) for v in vals)
    # ZFS keeps its disk cache (the ARC) in wired memory and hands it back
    # when programs need it, down to a floor of c_min. Counting it as used
    # shows a healthy ZFS machine as permanently ~90% full; Linux's page
    # cache, the same thing, is counted as available there too.
    arc = run(["sysctl", "-n", "kstat.zfs.misc.arcstats.size",
               "kstat.zfs.misc.arcstats.c_min"], timeout=6).split()
    arc_free = max(0, int(arc[0]) - int(arc[1])) if len(arc) == 2 else 0
    avail = min(total, (free + inactive + cache) * pagesize + arc_free)
    used = total - avail
    # swapinfo -k: Device 1K-blocks Used Avail Capacity (one row per device)
    swap_total = swap_used = 0
    for line in run(["swapinfo", "-k"], timeout=6).splitlines()[1:]:
        f = line.split()
        if len(f) >= 3 and f[0] != "Total" and f[1].isdigit() and f[2].isdigit():
            swap_total += int(f[1]) * 1024
            swap_used += int(f[2]) * 1024
    return {
        "total": total, "used": used, "available": avail,
        "cached": cache * pagesize + arc_free, "buffers": wired * pagesize,
        "percent": round(100.0 * used / total, 1) if total else 0,
        "swap_total": swap_total, "swap_used": swap_used,
    }


# Xe cores, vector engines and memory: Intel's published figures, the system doesn't report them.
ARC_SPECS = {"Arc A310": (6, 96, "4 GB GDDR6"), "Arc A380": (8, 128, "6 GB GDDR6"), "Arc A580": (24, 384, "8 GB GDDR6"),
             "Arc A750": (28, 448, "8 GB GDDR6"), "Arc A770": (32, 512, "GDDR6"), "Arc B570": (18, 144, "10 GB GDDR6"),
             "Arc B580": (20, 160, "12 GB GDDR6")}


def parse_gpu(raw):
    """The graphics card in `pciconf -lv`; a separate card before one built into the CPU."""
    found = []
    for block in re.split(r"\n(?=\S)", raw):
        if not re.search(r"class=0x03", block):
            continue
        v = re.search(r"vendor\s*=\s*'([^']+)'", block)
        dev = re.search(r"device\s*=\s*'([^']+)'", block)
        if not dev:
            continue
        short = re.search(r"\[([^\]]+)\]", dev[1])
        name = short[1] if short else dev[1]
        maker = re.sub(r"[ ,]*(Corporation|Corp\.?|Inc\.?).*", "", v[1]) if v else ""
        gpu = {"name": name if name in ARC_SPECS or not maker or name.startswith(maker) else f"{maker} {name}"}
        if name in ARC_SPECS:
            gpu["cores"], gpu["engines"], gpu["memory"] = ARC_SPECS[name]
        found.append((":0:2:0:" in block.split("\n")[0], gpu))
    return min(found, key=lambda x: x[0])[1] if found else {}


def parse_ram(raw):
    """The memory sticks in `dmidecode -t 17`."""
    slots = [dict(re.findall(r"^\s+([^:\n]+):[ \t]*(.*)$", b, re.M)) for b in raw.split("Memory Device\n")[1:]]
    sticks = [(int(m[1]) if m[2] == "G" else int(m[1]) // 1024, s) for s in slots
              for m in [re.match(r"(\d+) ([GM])i?B", s.get("Size", ""))] if m]
    if not sticks or not sum(gb for gb, _ in sticks):
        return {}
    real = lambda v: "" if v in ("Unknown", "Other", "Not Specified", "None") else v
    s = sticks[0][1]
    speed = re.match(r"\d+", s.get("Configured Memory Speed") or s.get("Speed") or "")
    return {"sticks": len(sticks), "gb": sum(gb for gb, _ in sticks), "slots": len(slots),
            "each": sticks[0][0] if len({gb for gb, _ in sticks}) == 1 else None,
            "type": real(s.get("Type", "")), "mts": speed[0] if speed else None, "form": real(s.get("Form Factor", "")),
            "maker": real(re.sub(r" Technology.*", "", s.get("Manufacturer", "")))}


def collect_specs():
    """What the CPU, graphics card and memory are. dmidecode is optional: without it the RAM line is left out."""
    num = lambda n: int(sysctl(n)) if sysctl(n).isdigit() else None
    cpu = {"threads": num("hw.ncpu") or os.cpu_count() or 1}
    if num("kern.smp.cores"):
        cpu["cores"] = num("kern.smp.cores")
    top = re.match(r"\d+", sysctl("dev.cpu.0.freq_levels"))
    if top:
        cpu["max_mhz"] = int(top[0])
    return {"cpu": cpu, "gpu": parse_gpu(run(["pciconf", "-lv"], timeout=10)),
            "ram": parse_ram(run(["dmidecode", "-t", "17"], timeout=10))}


_SPECS = {}


def collect_host():
    if not _SPECS:                      # doesn't change while running
        _SPECS.update(collect_specs())
    # boottime -> uptime
    bt = sysctl("kern.boottime")
    m = re.search(r"sec = (\d+)", bt)
    boot_epoch = int(m.group(1)) if m else int(time.time())
    uptime = max(0, int(time.time()) - boot_epoch)

    load = os.getloadavg()
    ncpu = int(sysctl("hw.ncpu", str(os.cpu_count() or 1)))

    # reboot needed when the installed kernel differs from the running one
    running_k = sysctl("kern.osrelease") or run(["uname", "-r"]).strip()
    installed_k = slow("kernel", lambda: run(["freebsd-version", "-k"]).strip())
    reboot_required = bool(installed_k and running_k and
                           installed_k.split("-p")[0] != running_k.split("-p")[0]
                           or (installed_k and installed_k != running_k))

    # rc services that are enabled but not currently running
    # Only services this machine has switched on -- a fixed list reported
    # ntpd and sddm as failures on every box that simply does not use them.
    # bastille is not in it: its rc script starts the jails and exits, so
    # "not running" is its normal state (the jails themselves are reported
    # under their own heading).
    failed = []
    for svc in ("pf", "sddm", "sshd", "ntpd"):
        try:
            if subprocess.run(["service", svc, "enabled"], capture_output=True,
                              timeout=10).returncode != 0:
                continue
        except Exception:  # noqa: BLE001
            continue
        st = run(["service", svc, "status"], timeout=10)
        if st and re.search(r"is not running|not running", st, re.I):
            failed.append(svc)

    # pending pkg upgrades (offline plan) + vulnerable pkgs as "security"
    upg = slow("upgrade", lambda: run(["pkg", "upgrade", "-n"], timeout=40))
    pend = re.search(r"(\d+)\s+package[s]?\s+will be (?:upgraded|affected)", upg)
    pending = int(pend.group(1)) if pend else (
        len(re.findall(r"^\s+\S+:\s+\S+\s+->\s+\S+", upg, re.M)))
    audit = slow("audit", lambda: run(["pkg", "audit", "-q"], timeout=40))
    security = len([l for l in audit.splitlines() if l.strip()])

    return {
        "hostname": socket.gethostname(),
        "kernel": running_k,
        "os": "FreeBSD " + (slow("userland", lambda: run(
            ["freebsd-version", "-u"]).strip()) or running_k),
        "uptime_seconds": uptime,
        "booted_at": datetime.fromtimestamp(boot_epoch).isoformat(timespec="seconds"),
        "load": {"1": load[0], "5": load[1], "15": load[2], "ncpu": ncpu},
        "cpu": {"model": sysctl("hw.model"), "cores": ncpu, **cpu_sample()},
        "memory": collect_memory(),
        "specs": _SPECS,
        "sensors": collect_sensors(),
        "reboot_required": reboot_required,
        "reboot_packages": [],
        "failed_units": failed,
        "updates_pending": pending,
        "updates_security": security,
        "update_packages": [],
    }


# ── disks (df -k, portable) ──────────────────────────────────────────────────
def collect_disks():
    out, seen = [], set()
    raw = run(["df", "-k"], timeout=15)
    for line in raw.splitlines()[1:]:
        f = line.split()
        if len(f) < 6:
            continue
        src, size, used, avail, cap, target = f[0], f[1], f[2], f[3], f[4], f[5]
        if src in ("devfs", "tmpfs", "fdescfs", "procfs", "linprocfs"):
            continue
        if target not in INTERESTING_MOUNTS and not target.startswith("{{MEDIA_POOL}}"):
            continue
        if target in seen:
            continue
        seen.add(target)
        try:
            size_i = int(size) * 1024; used_i = int(used) * 1024
            avail_i = int(avail) * 1024
        except ValueError:
            continue
        out.append({"mount": target, "source": src,
                    "fstype": "zfs" if ":" not in src and "/" in src else "zfs",
                    "size": size_i, "used": used_i, "avail": avail_i,
                    "percent": float(cap.rstrip("%") or 0),
                    "pool_member": target.startswith("{{MEDIA_POOL}}")})
    out.sort(key=lambda d: (d["pool_member"], d["mount"]))
    return {"filesystems": out}


# ── hotplug drives (devd-flagged, not yet in any pool) ──────────────────────
HOTPLUG_DIR = Path("/var/db/freebsd-media-setup/hotplug-disks")


def collect_hotplug_drives():
    """One marker file per disk devd saw attached since it was last claimed
    (see templates/scripts/drive-hotplug.sh). Re-checks zpool membership here
    too -- belt-and-suspenders in case a marker survived a pool-add that
    didn't get to clean up after itself."""
    if not HOTPLUG_DIR.is_dir():
        return []
    claimed = set(run(["zpool", "status"], timeout=15).split())
    names = []
    for f in sorted(HOTPLUG_DIR.iterdir()):
        if f.is_file() and f.name not in claimed:
            names.append(f.name)
    return names


# ── jails (the docker collector, retargeted) ────────────────────────────────
def _running_jails():
    """Names of currently-running jails (jls is authoritative)."""
    raw = run(["jls", "-N", "name"], timeout=15) or run(["jls", "name"], timeout=15)
    return set(raw.split())


# Jails whose main package isn't named after the jail.
_JAIL_PKG_HINT = {"plex": "plexmediaserver", "nextcloud-db": "postgresql",
                  "vpn": "wireguard-tools"}


def _jail_version(j):
    """Installed version of the jail's main package, for the dashboard's
    click-the-dot reveal. Best effort: '' when pkg can't say."""
    try:
        raw = jexec(j, ["pkg", "query", "%n\t%v"], timeout=12) or ""
    except Exception:  # noqa: BLE001
        return ""
    want = _JAIL_PKG_HINT.get(j, re.sub(r"[^a-z0-9]", "", j.lower()))
    best = ""
    for line in raw.splitlines():
        name, _, ver = line.partition("\t")
        if ver and re.sub(r"[^a-z0-9]", "", name.lower()).startswith(
                re.sub(r"[^a-z0-9]", "", want)):
            # shortest matching name = the app itself, not a plugin of it
            if not best or len(name) < len(best[0]):
                best = (name, ver)
    return best[1] if best else ""


def collect_docker():
    """Emitted under the key 'docker' so index.html renders it unchanged; the
    contents are Bastille jails. state=running|exited, health from the jail's
    primary service, image=the app it runs."""
    running = _running_jails()
    containers = []
    for j in JAILS:
        up = j in running
        # primary service health: ask rc inside the jail
        health = ""
        svc = {"plex": "plexmediaserver_plexpass"}.get(j, j)
        if up and j != "vpn":
            st = jexec(j, ["service", svc, "status"], timeout=12)
            if st and re.search(r"is running", st):
                health = "healthy"
            elif st and re.search(r"not running", st, re.I):
                health = "unhealthy"
        # uptime-ish: jail start not tracked; show state text
        containers.append({
            "name": j, "state": "running" if up else "exited",
            "status": "up" if up else "stopped",
            "image": j, "since": "", "health": health,
            "restarts": 0, "cpu": None, "mem": None, "mem_pct": None,
            "version": slow("version:" + j, lambda: _jail_version(j)) if up else "",
        })
    lst = sorted(containers, key=lambda c: c["name"])
    keep_off = off_on_purpose()
    for c in lst:           # stopped on purpose: the page shows these grey, not red
        if c["state"] != "running" and c["name"] in keep_off:
            c["off_on_purpose"] = True
    return {
        "containers": lst,
        "total": len(lst),
        "running": len([c for c in lst if c["state"] == "running"]),
        "unhealthy": [c["name"] for c in lst if c["health"] == "unhealthy"],
        "not_running": [c["name"] for c in lst if c["state"] != "running"],
        "restart_loops": [],
    }


# ── vpn (wg tunnel + confined-jail routing) ─────────────────────────────────
def collect_vpn():
    """Schema-compatible with the page: healthy/siblings_ok/ip/country/siblings.
    'healthy' == 'healthy' when the tunnel's exit IP differs from the host WAN.
    'siblings' are the confined jails; 'bound' means their default route is the
    vpn jail (the FreeBSD analogue of sharing gluetun's netns)."""
    info = {"provider": None, "vpn_type": "WireGuard",
            "ip": None, "country": None, "city": None, "healthy": None,
            "siblings": [], "siblings_ok": True, "configured": True}
    # Which VPN this is: written by the installer and by the dashboard's
    # Change VPN provider dialog.
    try:
        info["provider"] = (HOME_DIR / ".config/status-dashboard/vpn-name"
                            ).read_text().strip() or None
    except OSError:
        pass

    if GROUP_HUB not in JAILS:
        # the VPN stack was never installed here: nothing to be unhealthy
        info.update(installed=False, vpn_type=None)
        return info
    if GROUP_HUB not in _running_jails():
        info["healthy"] = "hub down"
        info["siblings_ok"] = False
        return info

    info["configured"] = Path(f"/usr/local/bastille/jails/{GROUP_HUB}/root"
                              "/usr/local/etc/wireguard/wg0.conf").exists()

    # Without a WireGuard config there is no tunnel to measure: the exit-IP
    # comparison below would only report this machine's own address as an
    # "unhealthy" VPN.
    if info["configured"]:
        # Health = the tunnel has completed a WireGuard handshake in the
        # last three minutes (peers re-handshake every two while traffic
        # flows, and PersistentKeepalive keeps it flowing). The kill-switch
        # guarantees the confined jails have no other way out, so a live
        # tunnel is the whole question. An earlier version compared the
        # exit address with this machine's own instead, which called a
        # self-hosted server on the same connection permanently unhealthy.
        newest = 0
        for line in jexec(GROUP_HUB, ["wg", "show", "wg0", "latest-handshakes"],
                          timeout=10).splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[1].isdigit():
                newest = max(newest, int(parts[1]))
        info["healthy"] = ("healthy" if newest and time.time() - newest < 180
                           else "unhealthy")
        exit_ip = jexec(GROUP_HUB, ["fetch", "-qo", "-", "https://api.ipify.org"], timeout=15).strip()
        info["ip"] = exit_ip or None

        # country lookup (best-effort, through the tunnel)
        geo = jexec(GROUP_HUB, ["fetch", "-qo", "-",
                                f"https://ipapi.co/{exit_ip}/country_name/"], timeout=12).strip()
        info["country"] = geo or None

    # confined jails: default route must be the vpn jail IP
    vpn_ip = jail_ip(GROUP_HUB)
    for name in GROUP_MEMBERS:
        if name not in JAILS:
            continue
        # the jail's own rc.conf, read from the host (no bastille: see jexec)
        dr = run(["sysrc", "-f", f"/usr/local/bastille/jails/{name}/root/etc/rc.conf",
                  "-n", "defaultrouter"], timeout=10).strip()
        bound = (vpn_ip in dr) if dr else False
        info["siblings"].append({"name": name, "bound": bound,
                                 "mode": dr or "?"})
        if not bound:
            info["siblings_ok"] = False
    return info


# ── media (arr/qbit/jellyfin/plex — HTTP, carried over; endpoints=jail IPs) ─
def plex_token():
    if PLEX["token"]:
        return PLEX["token"]
    raw = jexec("plex", ["sh", "-c",
                'grep -o \'PlexOnlineToken="[^"]*"\' '
                '"/plexdata/Plex Media Server/Preferences.xml" 2>/dev/null || '
                'grep -ro \'PlexOnlineToken="[^"]*"\' /var/db/plexdata 2>/dev/null | head -1'],
                timeout=15)
    m = re.search(r'PlexOnlineToken="([^"]+)"', raw)
    PLEX["token"] = m.group(1) if m else None
    return PLEX["token"]


CF_BAN_CODES = {"1006": "IP address banned", "1007": "IP range banned",
                "1008": "ASN banned", "1015": "rate limited by Cloudflare"}


def detect_cloudflare_blocks(hours=6, live_hosts=None):
    raw = jexec("prowlarr", ["sh", "-c",
                "tail -n 4000 /var/db/prowlarr/logs/prowlarr.txt 2>/dev/null"],
                timeout=30)
    if not raw:
        return {"blocked": [], "checked": False}
    hits = {}
    for i, line in enumerate(raw.splitlines()):
        m = re.search(r"\[GET\]\s+(https?://([^/\s]+)\S*):\s*403", line, re.I)
        if not m:
            continue
        host = m.group(2)
        code = None
        for c in re.findall(r"error code:\s*(10\d\d)", line):
            code = c
        if code not in CF_BAN_CODES:
            continue
        if live_hosts is not None:
            tail = ".".join(host.split(".")[-2:])
            if not any(tail == ".".join(h.split(".")[-2:]) for h in live_hosts):
                continue
        hits[host] = {"host": host, "code": code, "reason": CF_BAN_CODES[code],
                      "url": m.group(1)[:120]}
    return {"blocked": sorted(hits.values(), key=lambda h: h["host"]), "checked": True}


def collect_media():
    out = {}

    def radarr():
        d = {}
        rh = {"X-Api-Key": RADARR["key"]}
        movies = http_json(f"{RADARR['url']}/api/v3/movie", rh, timeout=25)
        if isinstance(movies, list):
            d["radarr"] = {"movies": len(movies),
                           "with_file": len([m for m in movies if m.get("hasFile")]),
                           "missing": len([m for m in movies if m.get("monitored") and not m.get("hasFile")]),
                           "size": sum(m.get("sizeOnDisk", 0) or 0 for m in movies)}
        q = http_json(f"{RADARR['url']}/api/v3/queue?pageSize=200", rh, timeout=20)
        if isinstance(q, dict):
            recs = q.get("records", [])
            d.setdefault("radarr", {})["queue"] = len(recs)
            d["radarr"]["queue_warn"] = len([r for r in recs if r.get("trackedDownloadStatus") == "warning"])
        return d

    def sonarr():
        d = {}
        sh = {"X-Api-Key": SONARR["key"]}
        series = http_json(f"{SONARR['url']}/api/v3/series", sh, timeout=25)
        if isinstance(series, list):
            stats = [s.get("statistics", {}) or {} for s in series]
            d["sonarr"] = {"series": len(series),
                           "episodes": sum(s.get("episodeFileCount", 0) for s in stats),
                           "episodes_total": sum(s.get("totalEpisodeCount", 0) for s in stats),
                           "missing": sum(max(0, s.get("episodeCount", 0) - s.get("episodeFileCount", 0)) for s in stats),
                           "size": sum(s.get("sizeOnDisk", 0) or 0 for s in stats)}
        q = http_json(f"{SONARR['url']}/api/v3/queue?pageSize=200", sh, timeout=20)
        if isinstance(q, dict):
            recs = q.get("records", [])
            d.setdefault("sonarr", {})["queue"] = len(recs)
            d["sonarr"]["queue_warn"] = len([r for r in recs if r.get("trackedDownloadStatus") == "warning"])
        return d

    def prowlarr():
        d = {}
        ph = {"X-Api-Key": PROWLARR["key"]}
        idx = http_json(f"{PROWLARR['url']}/api/v1/indexer", ph, timeout=20)
        status = http_json(f"{PROWLARR['url']}/api/v1/indexerstatus", ph, timeout=20)
        live_hosts = set()
        for i in (idx if isinstance(idx, list) else []):
            for fld in i.get("fields", []):
                if fld.get("name") == "baseUrl" and fld.get("value"):
                    h = urllib.parse.urlparse(str(fld["value"])).hostname
                    if h:
                        live_hosts.add(h)
        d["cloudflare"] = detect_cloudflare_blocks(live_hosts=live_hosts or None)
        if isinstance(idx, list):
            failing = {s.get("indexerId") for s in (status or []) if s.get("disabledTill")}
            d["prowlarr"] = {"indexers": len(idx),
                             "enabled": len([i for i in idx if i.get("enable")]),
                             "failing": sorted(i.get("name", "?") for i in idx if i.get("id") in failing)}
        return d

    def qbittorrent():
        try:
            cj = __import__("http.cookiejar", fromlist=["CookieJar"]).CookieJar()
            op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
            data = urllib.parse.urlencode({"username": QBIT["user"], "password": QBIT["pass"]}).encode()
            req = urllib.request.Request(f"{QBIT['url']}/api/v2/auth/login", data=data,
                                         headers={"Referer": QBIT["url"]})
            op.open(req, timeout=TIMEOUT).read()

            def qget(path):
                r = urllib.request.Request(f"{QBIT['url']}{path}", headers={"Referer": QBIT["url"]})
                return json.loads(op.open(r, timeout=TIMEOUT).read().decode())

            tr = qget("/api/v2/transfer/info")
            tor = qget("/api/v2/torrents/info")
            states = {}
            for t in tor:
                states[t["state"]] = states.get(t["state"], 0) + 1
            active = [t for t in tor if t.get("progress", 1) < 1]
            return {"qbittorrent": {
                "torrents": len(tor), "incomplete": len(active), "states": states,
                "dl_speed": tr.get("dl_info_speed", 0), "up_speed": tr.get("up_info_speed", 0),
                "connection": tr.get("connection_status", "?"), "dht": tr.get("dht_nodes", 0),
                "active": sorted([{"name": t["name"][:60], "state": t["state"],
                                   "progress": round(t.get("progress", 0) * 100, 1),
                                   "dl": t.get("dlspeed", 0), "seeds": t.get("num_seeds", 0),
                                   "eta": t.get("eta", 0)} for t in active], key=lambda x: -x["dl"])[:12]}}
        except Exception as e:  # noqa: BLE001
            return {"qbittorrent": {"error": str(e)}}

    def jellyfin():
        d = {}
        jh = {"Authorization": f'MediaBrowser Token={JELLYFIN["key"]}'}
        jf = http_json(f"{JELLYFIN['url']}/Items/Counts", jh, timeout=20)
        if isinstance(jf, dict):
            d["jellyfin"] = {"movies": jf.get("MovieCount", 0),
                             "series": jf.get("SeriesCount", 0),
                             "episodes": jf.get("EpisodeCount", 0)}
        sessions = http_json(f"{JELLYFIN['url']}/Sessions", jh, timeout=15)
        if isinstance(sessions, list):
            d.setdefault("jellyfin", {})["streams"] = len([s for s in sessions if s.get("NowPlayingItem")])
        return d

    def plex(tok):
        d = {}
        ph2 = {"X-Plex-Token": tok, "Accept": "application/json"}
        secs = http_json(f"{PLEX['url']}/library/sections", ph2, timeout=20)
        libs = []
        if isinstance(secs, dict):
            for sec in secs.get("MediaContainer", {}).get("Directory", []):
                cnt = http_json(f"{PLEX['url']}/library/sections/{sec.get('key')}/all"
                                f"?X-Plex-Container-Start=0&X-Plex-Container-Size=0", ph2, timeout=20)
                libs.append({"title": sec.get("title"), "type": sec.get("type"),
                             "count": (cnt or {}).get("MediaContainer", {}).get("totalSize")})
        ses = http_json(f"{PLEX['url']}/status/sessions", ph2, timeout=15)
        d["plex"] = {"libraries": libs, "streams": (ses or {}).get("MediaContainer", {}).get("size", 0)}
        return d

    jobs = {"radarr": radarr, "sonarr": sonarr, "prowlarr": prowlarr,
            "qbittorrent": qbittorrent, "jellyfin": jellyfin}
    jobs = {name: fn for name, fn in jobs.items() if name in JAILS}
    tok = plex_token() if "plex" in JAILS else None
    if tok:
        jobs["plex"] = lambda: plex(tok)
    with ThreadPoolExecutor(max_workers=len(jobs)) as ex:
        futs = {ex.submit(fn): name for name, fn in jobs.items()}
        for fut in as_completed(futs):
            try:
                out.update(fut.result())
            except Exception as e:  # noqa: BLE001
                out[futs[fut]] = {"error": f"{type(e).__name__}: {e}"}
    return out


# ── services ─────────────────────────────────────────────────────────────────
def probe(item):
    label, url, ok_codes = item
    t0 = time.time()
    # Redirects must NOT be auto-followed here: several probes explicitly
    # accept a 3xx as "alive" (Caddy's HTTP->HTTPS 308, Seerr/Bazarr's login
    # redirects). Following them anyway used to mean the real response never
    # got inspected at all -- a self-signed HTTPS cert on the other end (like
    # Caddy's own local CA) fails verification and turns a perfectly healthy
    # 308 into a reported "no connection".
    code, _ = http(url, timeout=6, follow_redirects=False)
    return {"name": label, "url": url, "code": code,
            "ok": code in ok_codes, "ms": int((time.time() - t0) * 1000)}


def collect_services():
    with ThreadPoolExecutor(max_workers=8) as ex:
        return list(ex.map(probe, SERVICE_PROBES))


# ── daily-routine log (unchanged parser) ─────────────────────────────────────
STATUS_RE = re.compile(r"\[(OK|WARN|FAIL|SKIP)\]\s*(.*)$")
TS_RE = re.compile(r"^\[(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\]\s*(.*)$")
BANNER_RE = re.compile(r"^=+\s*(.+?)\s*=+$")


def _read_daily_routine_schedule():
    """Return (frequency, hh, mm) for the nightly self-heal routine, or None.

    Primary source: routine-schedule.json in the dashboard conf dir --
    published (and chowned to this user) by the installer's
    install_daily_routine step and by the repair server's
    set_daily_routine_schedule(), which is where the schedule is actually
    changed. The authoritative copy lives in ROOT's crontab, which a
    user-run collector can never read, so the file is what makes live
    schedule changes visible here at all. Fallback: parse the crontab tag
    block directly -- only possible when running as root (the repair
    server's recollect path), where `crontab -l` is root's own table."""
    sched_file = HOME_DIR / ".config/status-dashboard/routine-schedule.json"
    try:
        data = json.loads(sched_file.read_text())
        hh_s, mm_s = str(data["time"]).split(":")
        hh, mm = int(hh_s), int(mm_s)
        freq = data.get("frequency")
        if freq in ("daily", "weekly", "monthly", "yearly") and 0 <= hh < 24 and 0 <= mm < 60:
            return freq, hh, mm
    except Exception:  # noqa: BLE001 -- missing/corrupt file just means "fall through"
        pass
    if os.geteuid() != 0:
        return None
    try:
        p = subprocess.run(["crontab", "-l"], capture_output=True, text=True, timeout=10)
    except Exception:  # noqa: BLE001
        return None
    if p.returncode != 0:
        return None
    begin, end = "# freebsd-media-setup:daily-routine BEGIN", "# freebsd-media-setup:daily-routine END"
    inside = False
    for line in p.stdout.splitlines():
        stripped = line.strip()
        if stripped == begin:
            inside = True; continue
        if stripped == end:
            inside = False; continue
        if inside and stripped and not stripped.startswith("#"):
            parts = stripped.split()
            if len(parts) < 5:
                continue
            mm, hh, dom, mon, dow = parts[:5]
            try:
                hh, mm = int(hh), int(mm)
            except ValueError:
                continue
            if dom != "*" and mon != "*":
                freq = "yearly"
            elif dom != "*":
                freq = "monthly"
            elif dow != "*":
                freq = "weekly"
            else:
                freq = "daily"
            return freq, hh, mm
    return None


def _next_run_human(frequency, hh, mm):
    now = datetime.now()
    candidate = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if frequency == "weekly":
        days_ahead = (6 - now.weekday()) % 7  # cron dow=0 (Sun); Sunday is weekday() 6
        candidate += timedelta(days=days_ahead)
        if candidate <= now:
            candidate += timedelta(days=7)
    elif frequency == "monthly":
        candidate = candidate.replace(day=1)
        if candidate <= now:
            candidate = (candidate.replace(day=28) + timedelta(days=4)).replace(day=1)
    elif frequency == "yearly":
        candidate = candidate.replace(month=1, day=1)
        if candidate <= now:
            candidate = candidate.replace(year=candidate.year + 1)
    else:
        if candidate <= now:
            candidate += timedelta(days=1)
    return candidate.strftime("%Y-%m-%d %H:%M") + f" ({frequency})"


def collect_daily_routine():
    logs = sorted(LOG_DIR.glob("daily-routine-*.log"))
    if not logs:
        return {"error": "no daily-routine logs found", "entries": []}
    latest = logs[-1]
    text = latest.read_text(errors="replace")
    section, entries = "start", []
    counts = {"OK": 0, "WARN": 0, "FAIL": 0, "SKIP": 0}
    for raw_line in text.splitlines():
        line = raw_line
        m = TS_RE.match(line)
        stamp = None
        if m:
            stamp, line = m.group(1), m.group(2)
        line = re.sub(r"^WARNING:\s*", "", line.strip())
        b = BANNER_RE.match(line)
        if b:
            section = b.group(1); continue
        s = STATUS_RE.search(line)
        if s:
            kind, msg = s.group(1), s.group(2).strip()
            counts[kind] += 1
            if kind != "OK":
                entries.append({"kind": kind, "section": section, "message": msg, "time": stamp})
            continue
        if re.search(r"\bWARNING\b|\bERROR\b", raw_line):
            counts["WARN"] += 1
            entries.append({"kind": "WARN", "section": section, "message": line[:200], "time": stamp})
    mtime = latest.stat().st_mtime
    age_h = (time.time() - mtime) / 3600.0
    sched = _read_daily_routine_schedule()
    if sched:
        frequency, hh, mm = sched
        next_run = _next_run_human(frequency, hh, mm)
        schedule = {"frequency": frequency, "time": f"{hh:02d}:{mm:02d}"}
    else:
        next_run, schedule = DAILY_ROUTINE_NEXT_RUN, None
    return {"log": str(latest),
            "ran_at": datetime.fromtimestamp(mtime).isoformat(timespec="seconds"),
            "age_hours": round(age_h, 1), "stale": age_h > 26,
            "next_run": next_run, "schedule": schedule, "counts": counts,
            "entries": entries, "history": [p.name for p in logs[-7:]]}


# ── attention (fix ids retargeted: jail_*/service_*/pkg_upgrade/vpn_*) ───────
def build_attention(host, disks, docker, vpn, services, media, routine,
                    hotplug_drives=None):
    failed, warning, todo = [], [], []

    def add(bucket, source, message, action=None, fix=None, open_link=None):
        bucket.append({"source": source, "message": message, "action": action,
                       "fix": fix, "open": open_link})

    SERVICE_JAIL = {"qBittorrent": "qbittorrent", "Prowlarr": "prowlarr",
                    "Radarr": "radarr", "Sonarr": "sonarr", "Seerr": "seerr",
                    "Plex": "plex", "Jellyfin": "jellyfin", "Bazarr": "bazarr",
                    "Caddy": "caddy", "Nextcloud": "nextcloud"}

    if isinstance(docker, dict) and not docker.get("error"):
        keep_off = off_on_purpose()
        for n in docker.get("not_running", []):
            if n in keep_off:
                continue                       # listed in ~/.config/status-dashboard/off-on-purpose
            add(failed, "jail", f"Jail {n} is not running", f"bastille start {n}",
                {"id": "jail_start", "args": {"name": n}, "label": f"Start {n}"})
        for n in docker.get("unhealthy", []):
            add(failed, "jail", f"Jail {n} service reports unhealthy",
                f"bastille cmd {n} service {n} status",
                {"id": "jail_restart", "args": {"name": n}, "label": f"Restart {n}"})

    for s in services if isinstance(services, list) else []:
        if not s["ok"]:
            code = s["code"] if s["code"] is not None else "no connection"
            jn = SERVICE_JAIL.get(s["name"])
            add(failed, "service", f"{s['name']} not responding ({code})",
                f"curl -v {s['url']}",
                {"id": "jail_restart", "args": {"name": jn}, "label": f"Restart {jn}"} if jn else None)

    if isinstance(vpn, dict) and not vpn.get("error") and vpn.get("installed", True):
        if not vpn.get("configured", True):
            add(todo, "vpn", "No WireGuard config set -- qBittorrent/Sonarr/Radarr "
                "have no internet access until one is added (any provider works, "
                "these three have real free tiers)",
                open_link={"id": "protonvpn_wg", "label": "Get ProtonVPN (free)"})
            add(todo, "vpn", "Windscribe also has a genuine free WireGuard tier",
                open_link={"id": "windscribe_wg", "label": "Get Windscribe (free)"})
            add(todo, "vpn", "Surfshark is a cheap paid option if you'd rather not "
                "juggle a free tier's limits",
                open_link={"id": "surfshark_wg", "label": "Get Surfshark"})
        elif vpn.get("healthy") and vpn["healthy"] != "healthy":
            add(failed, "vpn", f"VPN tunnel is {vpn['healthy']} (no recent WireGuard handshake)",
                "bastille cmd vpn wg show",
                {"id": "vpn_rotate", "args": {}, "label": "Restart tunnel / rotate exit"})
        if not vpn.get("siblings_ok"):
            broken = [s["name"] for s in vpn.get("siblings", []) if not s["bound"]]
            add(failed, "vpn",
                f"Not routed through the VPN jail: {', '.join(broken)} — traffic may bypass the tunnel",
                "check defaultrouter in the confined jails",
                {"id": "vpn_recreate", "args": {}, "label": "Restart the VPN jail group"})
        if (EXPECTED_VPN_COUNTRY and vpn.get("country")
                and vpn["country"] != EXPECTED_VPN_COUNTRY):
            add(warning, "vpn", f"VPN exit is {vpn['country']}, expected {EXPECTED_VPN_COUNTRY}",
                "bastille cmd vpn wg show", {"id": "vpn_rotate", "args": {}, "label": "Restart VPN tunnel"})

    for fs in (disks or {}).get("filesystems", []):
        if fs["percent"] >= 90:
            add(failed, "disk", f"{fs['mount']} is {fs['percent']:.0f}% full ({human(fs['avail'])} free)")
        elif fs["percent"] >= 80:
            add(warning, "disk", f"{fs['mount']} is {fs['percent']:.0f}% full ({human(fs['avail'])} free)")

    if host.get("reboot_required"):
        add(todo, "system", "Reboot required (installed kernel newer than running)", "sudo shutdown -r now")
    for u in host.get("failed_units", []):
        add(failed, "rc", f"Service enabled but not running: {u}", f"service {u} status",
            {"id": "restart_service", "args": {"name": u}, "label": f"Restart {u}"})
    if host.get("updates_security"):
        add(todo, "updates", f"{host['updates_security']} vulnerable package(s) (pkg audit)",
            "sudo pkg upgrade", {"id": "pkg_upgrade", "args": {}, "label": "Upgrade packages"})
    elif host.get("updates_pending"):
        add(todo, "updates", f"{host['updates_pending']} package update(s) pending",
            "sudo pkg upgrade", {"id": "pkg_upgrade", "args": {}, "label": "Upgrade packages"})

    # Only heat that lasts (most of the last ~6 minutes), one line per chip.
    for t in sustained_heat((host.get("sensors") or {}).get("temps", [])):
        add(warning, "thermal",
            f"{t['chip']} running hot for several minutes: {t['label']} at {t['value']}°C "
            f"(limit {t['crit']:.0f}°C) - check the fan and airflow")

    cf = (media or {}).get("cloudflare", {})
    for b in cf.get("blocked", []):
        add(failed, "cloudflare",
            f"{b['host']} is blocking this VPN exit — Cloudflare {b['code']} ({b['reason']})",
            "restart the tunnel, then re-test indexers",
            {"id": "cloudflare_unblock", "args": {"host": b["host"]},
             "label": f"Rotate VPN exit and re-test ({b['host']})"})
    pw = (media or {}).get("prowlarr", {})
    if pw.get("failing"):
        add(warning, "indexers", f"Indexers failing: {', '.join(pw['failing'])}",
            "Prowlarr → Test All", {"id": "prowlarr_testall", "args": {}, "label": "Re-test all indexers"})
    qb = (media or {}).get("qbittorrent", {})
    if qb.get("error"):
        add(warning, "qbittorrent", f"qBittorrent API error: {qb['error'][:90]}", None,
            {"id": "jail_restart", "args": {"name": "qbittorrent"}, "label": "Restart qBittorrent"})
    elif qb.get("incomplete") and qb.get("dl_speed", 0) < 50_000:
        add(warning, "qbittorrent",
            f"{qb['incomplete']} incomplete torrent(s) but download speed is {human(qb.get('dl_speed', 0))}/s — possible stall",
            "daily-routine.sh --quick",
            {"id": "daily_routine_quick", "args": {}, "label": "Run self-heal (quick)"})

    if isinstance(routine, dict):
        if routine.get("stale"):
            add(warning, "daily-routine",
                f"Last run was {routine.get('age_hours')}h ago — cron may not be firing", "crontab -l")
        for e in routine.get("entries", []):
            if e["kind"] == "SKIP":
                continue
            bucket = failed if e["kind"] == "FAIL" else warning
            add(bucket, f"daily-routine › {e['section']}", e["message"], None,
                {"id": "daily_routine_quick", "args": {}, "label": "Re-run daily routine (quick)"})

    for d in hotplug_drives or []:
        add(todo, "storage", f"New drive detected: {d} (not yet in any pool)",
            f"zpool add storage {d}",
            {"id": "pool_add_drive", "args": {"disk": d},
             "label": f"Add {d} to storage pool"})

    def dedupe(items):
        seen, o = set(), []
        for i in items:
            if i["message"] in seen:
                continue
            seen.add(i["message"]); o.append(i)
        return o

    return {"failed": dedupe(failed), "warning": dedupe(warning), "todo": dedupe(todo)}


# ── main ─────────────────────────────────────────────────────────────────────
def loop(total, every):
    """Collect every `every` seconds for `total` seconds, then exit.

    cron cannot fire more often than once a minute, so it starts this once a
    minute and this fills the minute. A lock keeps two loops from collecting
    at once when a slow collection runs past the minute: the next loop waits
    for it, then uses what is left of its own minute."""
    import fcntl
    start = time.time()
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    lock = open(OUT_DIR / ".collect.lock", "w")
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except OSError:
            if time.time() - start > total - every:
                return 0            # the earlier loop took this whole minute
            time.sleep(0.5)
    while True:
        main()
        done = time.time() - start
        nxt = (int(done // every) + 1) * every      # next slot on the grid
        # out of minute, or too little of it left for another collection
        if nxt >= total or done > total - every / 2:
            return 0
        time.sleep(max(0.0, start + nxt - time.time()))


def main():
    t0 = time.time()
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    # Independent sources, so they run side by side: the wall time is the
    # slowest one, not the sum.
    jobs = {"host": collect_host, "disks": collect_disks, "docker": collect_docker,
            "vpn": collect_vpn, "services": collect_services, "media": collect_media,
            "daily_routine": collect_daily_routine, "hotplug_drives": collect_hotplug_drives}
    with ThreadPoolExecutor(max_workers=len(jobs)) as ex:
        futs = {name: ex.submit(guard, name, fn) for name, fn in jobs.items()}
    host, disks, docker, vpn, services, media, routine, hotplug = (futs[n].result() for n in jobs)
    attention = guard("attention", build_attention,
                      host if isinstance(host, dict) else {},
                      disks if isinstance(disks, dict) else {},
                      docker if isinstance(docker, dict) else {},
                      vpn if isinstance(vpn, dict) else {},
                      services if isinstance(services, list) else [],
                      media if isinstance(media, dict) else {},
                      routine if isinstance(routine, dict) else {},
                      hotplug if isinstance(hotplug, list) else [])
    payload = {"generated_at": datetime.now().isoformat(timespec="seconds"),
               "generated_epoch": time.time(),
               "collect_seconds": round(time.time() - t0, 1),
               "host": host, "disks": disks, "docker": docker, "vpn": vpn,
               "services": services, "media": media, "daily_routine": routine,
               "hotplug_drives": hotplug,
               "attention": attention}
    tmp = OUT_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=1))
    tmp.replace(OUT_FILE)
    print(f"wrote {OUT_FILE} in {payload['collect_seconds']}s "
          f"(fail={len(attention.get('failed', []))} "
          f"warn={len(attention.get('warning', []))} "
          f"todo={len(attention.get('todo', []))})")


if __name__ == "__main__":
    # status-collect.py                 one collection (Refresh button, tests)
    # status-collect.py --loop 60 10    every 10 s for a minute (cron)
    if len(sys.argv) == 4 and sys.argv[1] == "--loop":
        sys.exit(loop(float(sys.argv[2]), float(sys.argv[3])))
    sys.exit(main())
