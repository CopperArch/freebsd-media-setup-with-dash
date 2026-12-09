#!/usr/bin/env python3
"""Guided setup in the browser — FreeBSD edition.

    ./setup.sh                 # starts this as root, prints the address to open
    ./setup.sh --remote        # reachable from another computer at home
    ./setup.sh --dry-run       # walk through everything, change nothing

Explains every step, asks for your details, opens the pages where you get
them (VPN WireGuard configs, DuckDNS / Cloudflare / No-IP / Dynu, Gmail app
passwords, Plex claim, OpenRouter), then runs the same install steps as
`install.py` and saves the profile the dashboard's updater re-applies.

Standard library + PyYAML only. The page answers only requests carrying the
one-time key printed at start, and only for its own address. Answers are
saved as you go (root-only, chmod 600) so the setup can be resumed.
"""
from __future__ import annotations

import argparse
import contextlib
import io
import ipaddress
import json
import os
import re
import secrets
import shutil
import smtplib
import ssl
import subprocess
import sys
import threading
import urllib.parse
import urllib.request
import webbrowser
from email.message import EmailMessage
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from lib.platform import Platform  # noqa: E402
from lib.profile import Profile, vpn_label  # noqa: E402

PAGE = Path(__file__).resolve().parent / "web" / "index.html"
CONF_DIR = Path(os.environ.get("MEDIA_SETUP_CONF_DIR", "/root/.config/freebsd-media-setup"))
PROGRESS = CONF_DIR / "setup-progress.yaml"
STEP_PATH = CONF_DIR / "setup-step.json"
USED = CONF_DIR / "profile-used.yaml"       # what install.py and the updater use

SECRET_FIELDS = {
    "wg_private_key", "wg_preshared_key", "nc_admin_password", "nc_db_password",
    "qbit_password", "plex_claim", "openrouter_api_key", "ddns_token",
    "cloudflare_tunnel_token", "cloudflare_api_token", "smtp_pass",
}
GENERATED = {"nc_db_password"}

# Checked 2026-12-09. Providers that hand out WireGuard configs directly.
VPN_LINKS = [
    {"label": "Proton VPN: download WireGuard configs (free plan works)",
     "url": "https://account.protonvpn.com/downloads"},
    {"label": "Proton's guide", "url": "https://protonvpn.com/support/wireguard-configurations"},
    {"label": "Windscribe: WireGuard config (free plan works)",
     "url": "https://windscribe.com/getconfig/wireguard"},
    {"label": "Mullvad: WireGuard config", "url": "https://mullvad.net/en/account/wireguard-config"},
    {"label": "Surfshark: manual setup", "url": "https://my.surfshark.com/vpn/manual-setup/main"},
]


def _out(cmd: list[str]) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def detect(plat: Platform | None) -> dict:
    lan_ip, lan_cidr, iface = "", "", ""
    with contextlib.suppress(Exception):
        iface = plat.detect_wan_interface() if plat else ""
        lan_ip = plat.detect_lan_ip() if plat else ""
    if iface:
        m = re.search(r"inet (\S+) netmask (0x[0-9a-f]+)", _out(["ifconfig", iface]))
        if m:
            bits = bin(int(m.group(2), 16)).count("1")
            with contextlib.suppress(ValueError):
                lan_cidr = str(ipaddress.ip_interface(f"{m.group(1)}/{bits}").network)
    ram_gb = 0
    with contextlib.suppress(ValueError):
        ram_gb = round(int(_out(["sysctl", "-n", "hw.physmem"]).strip() or 0) / 1024 ** 3)
    disks = []
    for name in _out(["sysctl", "-n", "kern.disks"]).split():
        if name.startswith(("cd", "md")):
            continue
        parts = _out(["diskinfo", name]).split()
        with contextlib.suppress(IndexError, ValueError):
            disks.append({"name": name, "size_gb": round(int(parts[2]) / 1e9)})
    mounts = []
    for line in _out(["df", "-k"]).splitlines()[1:]:
        p = line.split()
        if len(p) >= 6 and p[5].startswith(("/mnt", "/media", "/storage", "/data")):
            mounts.append({"path": p[5], "size_gb": round(int(p[1]) / 1e6), "free_gb": round(int(p[3]) / 1e6)})
    tz = ""
    with contextlib.suppress(OSError):
        tz = Path("/var/db/zoneinfo").read_text().strip()
    try:
        zones = sorted(z for z in __import__("zoneinfo").available_timezones() if "/" in z)
    except Exception:
        zones = []
    return {
        "os": plat.pretty if plat else "FreeBSD", "user": os.environ.get("SUDO_USER") or os.environ.get("DOAS_USER") or "",
        "lan_ip": lan_ip, "lan_cidr": lan_cidr, "iface": iface, "ram_gb": ram_gb,
        "root_free_gb": round(shutil.disk_usage("/").free / 1e9), "disks": disks,
        "mounts": mounts, "timezone": tz, "zones": zones,
        "installed_before": USED.exists(),
    }


# ── profile ─────────────────────────────────────────────────────────────────
_lock = threading.Lock()


def load_profile() -> Profile:
    for path in (PROGRESS, USED):
        if path.exists():
            return Profile.from_yaml(path)
    return Profile()


def save(p: Profile, path: Path = PROGRESS) -> None:
    CONF_DIR.mkdir(parents=True, exist_ok=True)
    CONF_DIR.chmod(0o700)
    tmp = path.with_suffix(".tmp")
    tmp.touch(mode=0o600)
    tmp.chmod(0o600)
    tmp.write_text(p.to_yaml())
    tmp.replace(path)


def public_profile(p: Profile) -> dict:
    out = {f: getattr(p, f) for f in p.__dataclass_fields__ if f not in SECRET_FIELDS}
    out["_secrets_set"] = {f: bool(getattr(p, f)) for f in SECRET_FIELDS}
    return out


def apply_update(p: Profile, data: dict) -> None:
    for k, v in data.items():
        if k not in p.__dataclass_fields__ or k in GENERATED:
            continue
        cur = getattr(p, k)
        if k in SECRET_FIELDS:
            if isinstance(v, str) and v.strip():
                setattr(p, k, v.strip())
            elif v is None:
                setattr(p, k, "")
            continue
        if isinstance(cur, bool):
            setattr(p, k, bool(v))
        elif isinstance(v, (str, int, float)):
            setattr(p, k, str(v).strip())


def field_errors(p: Profile) -> list[dict]:
    """Plain-English problems, each with the page of the guide that fixes it."""
    errs = []

    def add(step, msg):
        errs.append({"step": step, "msg": msg})

    if (p.use_media_stack or p.use_vpn_stack) and not re.fullmatch(r"[0-9.]+", p.lan_ip or ""):
        add("machine", "Enter this computer's address on your home network.")
    with contextlib.suppress(Exception):
        if p.lan_cidr:
            ipaddress.ip_network(p.lan_cidr, strict=False)
    if p.lan_cidr and not re.fullmatch(r"[0-9.]+/\d+", p.lan_cidr):
        add("machine", "The home network range must look like 192.168.1.0/24.")
    if p.use_vpn_stack and (p.wg_private_key or p.wg_peer_public_key or p.wg_endpoint):
        if p.wg_private_key and not re.fullmatch(r"[A-Za-z0-9+/]{43}=", p.wg_private_key):
            add("vpn", "The WireGuard private key should be 44 characters ending in '='.")
        if p.wg_peer_public_key and not re.fullmatch(r"[A-Za-z0-9+/]{43}=", p.wg_peer_public_key):
            add("vpn", "The server's public key should be 44 characters ending in '='.")
        if not (p.wg_private_key and p.wg_peer_public_key and p.wg_endpoint):
            add("vpn", "Fill in all three: private key, server public key and endpoint — or leave all blank to add the VPN later.")
        elif not re.fullmatch(r"\S+:\d{2,5}", p.wg_endpoint):
            add("vpn", "The endpoint must be host:port, e.g. 185.1.2.3:51820.")
    if p.public_access == "duckdns":
        if not re.fullmatch(r"[a-z0-9-]+", p.ddns_base or ""):
            add("remote", "Enter your DuckDNS name (only the part before .duckdns.org).")
        if not re.fullmatch(r"[0-9a-fA-F-]{36}", p.ddns_token or ""):
            add("remote", "Enter your DuckDNS token (36 characters).")
    elif p.public_access == "cloudflare":
        if not (p.cloudflare_domain and p.cloudflare_tunnel_token and p.cloudflare_api_token and p.cloudflare_zone_id):
            add("remote", "Fill in all four Cloudflare details (domain, tunnel token, API token, zone ID).")
    elif p.public_access in ("noip", "dynu"):
        if not (p.ddns_base and p.ddns_user and p.ddns_token):
            add("remote", "Fill in the hostname, username and password for your dynamic-DNS account.")
    if p.use_alerts and not (p.smtp_host and p.smtp_user and p.smtp_pass):
        add("alerts", "Fill in your email settings (or switch email alerts off).")
    if p.plex_claim and not p.plex_claim.startswith("claim-"):
        add("plex", "A Plex claim code starts with 'claim-'.")
    if p.daily_routine_time and not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", p.daily_routine_time):
        add("care", "The maintenance time must be HH:MM (24-hour), e.g. 03:00.")
    known = {e["msg"] for e in errs}
    import copy
    filled = copy.deepcopy(p)
    filled.fill_generated_secrets()   # blank passwords are generated at install, as install.py does
    if not filled.host_ip:
        filled.host_ip = filled.lan_ip
    for e in filled.validate():       # anything the installer itself would refuse
        if not any(w in e for w in ("lan_ip", "wg_", "ddns", "cloudflare", "smtp")) and e not in known:
            add("review", e)
    return errs


# ── connection tests ─────────────────────────────────────────────────────────
def test_duckdns(base: str, token: str) -> tuple[bool, str]:
    if not base or not token:
        return False, "Enter your DuckDNS name and token first."
    names = ",".join(f"{base}-{a}" for a in ("jellyfin",))
    url = "https://www.duckdns.org/update?" + urllib.parse.urlencode({"domains": base, "token": token, "ip": ""})
    try:
        with urllib.request.urlopen(url, timeout=20) as r:
            body = r.read(200).decode(errors="replace").strip()
    except OSError as e:
        return False, f"Could not reach DuckDNS: {e}"
    if body.startswith("OK"):
        return True, f"DuckDNS accepted the token for {base}.duckdns.org. The per-app names ({names}.duckdns.org …) are created during the install."
    return False, ("DuckDNS said KO: the token is wrong, or the name isn't added on your "
                   "DuckDNS page yet.")


def test_smtp(host, port, user, password, to) -> tuple[bool, str]:
    if not (host and user and password):
        return False, "Fill in the server, address and app password first."
    try:
        port_n = int(port or 587)
        ctx = ssl.create_default_context()
        s = smtplib.SMTP_SSL(host, port_n, timeout=20, context=ctx) if port_n == 465 else smtplib.SMTP(host, port_n, timeout=20)
        with s:
            if port_n != 465:
                s.starttls(context=ctx)
            s.login(user, password)
            m = EmailMessage()
            m["Subject"] = "Media server setup: test alert"
            m["From"], m["To"] = user, to or user
            m.set_content("This is a test from the media server setup.")
            s.send_message(m)
        return True, f"Signed in and sent a test email to {to or user}."
    except smtplib.SMTPAuthenticationError:
        return False, "The mail server refused the sign-in. For Gmail, use an App Password."
    except (OSError, smtplib.SMTPException, ValueError) as e:
        return False, f"Could not connect: {e}"


# ── install runner ───────────────────────────────────────────────────────────
class _Tee(io.TextIOBase):
    def __init__(self, sink, orig):
        self.sink, self.orig = sink, orig

    def write(self, s):
        self.orig.write(s)
        self.sink(s)
        return len(s)

    def flush(self):
        self.orig.flush()


_SECRETS: set[str] = set()


def _mask(s: str) -> str:
    for v in _SECRETS:
        if v and len(v) >= 6:
            s = s.replace(v, "••••••")
    return s


class Installer:
    def __init__(self):
        self.lines, self.results = [], []
        self.current, self.running, self.done, self.failed = "", False, False, 0
        self._buf = ""

    def _sink(self, s):
        self._buf += s
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            line = _mask(line)
            m = re.match(r"--- (.+) ---$", line.strip())
            if m:
                self.current = m.group(1)
            self.lines.append(line)

    def start(self, p: Profile, dry_run: bool):
        if self.running:
            return False, "The install is already running."
        self.__init__()
        self.running = True
        threading.Thread(target=self._run, args=(p, dry_run), daemon=True).start()
        return True, "started"

    def _run(self, p: Profile, dry_run: bool):
        from lib.steps import ORDER, Ctx
        from lib.util import Sudo
        o, e = sys.stdout, sys.stderr
        sys.stdout, sys.stderr = _Tee(self._sink, o), _Tee(self._sink, e)
        try:
            plat = Platform.detect()
            print(f"Detected: {plat.pretty}" + ("  [DRY RUN]" if dry_run else ""))
            gen = p.fill_generated_secrets()
            if gen:
                print(f"Generated (left blank): {', '.join(gen)}")
            _SECRETS.update(str(getattr(p, f)) for f in SECRET_FIELDS)
            if not p.host_ip:
                p.host_ip = p.lan_ip
            ctx = Ctx(p, plat, Sudo(), dry_run=dry_run)
            for title, step in ORDER:
                print(f"\n--- {title} ---")
                try:
                    ok, summary = step(ctx, lambda q: True)
                except Exception as ex:  # report and carry on, like install.py
                    ok, summary = False, f"{type(ex).__name__}: {ex}"
                print(f"    {'OK ' if ok else 'ERR'}: {summary}")
                bad = not ok and summary != "declined" and "disabled" not in summary
                self.results.append({"name": title, "ok": not bad, "msg": _mask(summary)})
                self.failed += bad
            if not dry_run:
                save(p, USED)            # what the dashboard's updater re-applies
                print(f"\nProfile saved to {USED} (chmod 600)")
        except Exception as ex:
            print(f"!! setup stopped: {ex}")
            self.failed += 1
        finally:
            sys.stdout, sys.stderr = o, e
            self.running, self.done = False, True


def finish_links(p: Profile) -> list[dict]:
    out = [{"name": "Status dashboard", "url": "http://127.0.0.1:8099/",
            "tip": "Every app with its status and address, the VPN, disks and updates — with fix buttons. "
                   "Open it on this computer (or through ssh -L 8099:127.0.0.1:8099)."}]
    if p.public_access == "duckdns" and p.ddns_base:
        out.append({"name": "Jellyfin (from anywhere)", "url": f"https://{p.ddns_base}-jellyfin.duckdns.org/",
                    "tip": "First visit: create your Jellyfin admin account, then add your libraries."})
    elif p.public_access == "cloudflare" and p.cloudflare_domain:
        out.append({"name": "Jellyfin (from anywhere)", "url": f"https://jellyfin.{p.cloudflare_domain}/",
                    "tip": "First visit: create your Jellyfin admin account, then add your libraries."})
    if p.use_media_stack:
        out.append({"name": "Plex", "url": "https://app.plex.tv/desktop",
                    "tip": "Sign in with your Plex account; the new server appears there."})
    return out


# ── HTTP ─────────────────────────────────────────────────────────────────────
class App:
    def __init__(self, token: str, dry_run: bool):
        self.token, self.dry_run = token, dry_run
        try:
            self.plat = Platform.detect()
        except Exception:
            self.plat = None
        self.detected = detect(self.plat)
        self.profile = load_profile()
        self.installer = Installer()
        d, p = self.detected, self.profile
        if not (PROGRESS.exists() or USED.exists()):
            p.lan_ip = d["lan_ip"] or p.lan_ip
            p.lan_cidr = d["lan_cidr"] or p.lan_cidr
            p.timezone = d["timezone"] or p.timezone
            if d["user"]:
                p.user = d["user"]

    def step(self) -> int:
        with contextlib.suppress(OSError, ValueError):
            return int(json.loads(STEP_PATH.read_text()).get("step", 0))
        return 0


def make_handler(app: App, hosts: set[str]):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body: bytes, ctype):
            self.send_response(code)
            for k, v in (("Content-Type", ctype), ("Content-Length", str(len(body))),
                         ("Cache-Control", "no-store"), ("X-Frame-Options", "DENY"),
                         ("Referrer-Policy", "no-referrer"),
                         ("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                                                     "script-src 'self' 'unsafe-inline'; img-src 'self' data:")):
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj, code=200):
            self._send(code, json.dumps(obj).encode(), "application/json")

        def _ok(self, need_token=True):
            if self.headers.get("Host", "") not in hosts:
                return False
            return not need_token or secrets.compare_digest(self.headers.get("X-Setup-Token", ""), app.token)

        def _body(self):
            n = int(self.headers.get("Content-Length") or 0)
            try:
                return json.loads(self.rfile.read(min(n, 1_000_000)) or b"{}")
            except ValueError:
                return {}

        def do_GET(self):
            path = urllib.parse.urlparse(self.path).path
            if not self._ok(need_token=False):
                return self._send(403, b"forbidden", "text/plain")
            if path in ("/", "/index.html"):
                return self._send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
            if not self._ok():
                return self._json({"error": "missing or wrong token"}, 401)
            if path == "/api/state":
                with _lock:
                    p = app.profile
                    return self._json({"detected": app.detected, "profile": public_profile(p),
                                       "errors": field_errors(p), "step": app.step(),
                                       "dry_run": app.dry_run, "vpn_links": VPN_LINKS,
                                       "vpn_label": vpn_label(p.vpn_provider, p.wg_endpoint),
                                       "profile_path": str(USED)})
            if path == "/api/install":
                q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                since = int((q.get("since") or ["0"])[0])
                ins = app.installer
                return self._json({"lines": ins.lines[since:], "next": len(ins.lines),
                                   "results": ins.results, "current": ins.current,
                                   "running": ins.running, "done": ins.done, "failed": ins.failed,
                                   "links": finish_links(app.profile) if ins.done else []})
            return self._json({"error": "not found"}, 404)

        def do_POST(self):
            if not self._ok():
                return self._json({"error": "forbidden"}, 403)
            path = urllib.parse.urlparse(self.path).path
            data = self._body()
            if path == "/api/profile":
                with _lock:
                    apply_update(app.profile, data.get("fields") or {})
                    save(app.profile)
                    if "step" in data:
                        STEP_PATH.write_text(json.dumps({"step": int(data["step"])}))
                    return self._json({"profile": public_profile(app.profile),
                                       "errors": field_errors(app.profile),
                                       "vpn_label": vpn_label(app.profile.vpn_provider, app.profile.wg_endpoint)})
            if path == "/api/test/duckdns":
                ok, msg = test_duckdns(data.get("base", ""), data.get("token") or app.profile.ddns_token)
                return self._json({"ok": ok, "message": msg})
            if path == "/api/test/smtp":
                ok, msg = test_smtp(data.get("host", ""), data.get("port", ""), data.get("user", ""),
                                    data.get("password") or app.profile.smtp_pass, data.get("to", ""))
                return self._json({"ok": ok, "message": msg})
            if path == "/api/install":
                with _lock:
                    errs = [e["msg"] for e in field_errors(app.profile)]
                    if errs:
                        return self._json({"ok": False, "message": "Fix these first: " + " ".join(errs)})
                    ok, msg = app.installer.start(app.profile, app.dry_run)
                return self._json({"ok": ok, "message": msg})
            return self._json({"error": "not found"}, 404)
    return H


def main() -> int:
    ap = argparse.ArgumentParser(description="Guided setup in your browser (FreeBSD)")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--dry-run", action="store_true", help="go through it all, change nothing")
    ap.add_argument("--remote", action="store_true", help="listen on the LAN address too")
    args = ap.parse_args()
    sys.stdout.reconfigure(line_buffering=True)
    if os.geteuid() != 0 and not args.dry_run:
        print("The setup installs system services, so it runs as root: use ./setup.sh (it asks doas/sudo).")
        return 2
    token = secrets.token_urlsafe(24)
    app = App(token, args.dry_run)
    bind = app.detected["lan_ip"] if args.remote and app.detected["lan_ip"] else "127.0.0.1"
    srv = ThreadingHTTPServer((bind, args.port), None)
    port = srv.server_address[1]
    hosts = {f"{bind}:{port}"} | ({f"127.0.0.1:{port}", f"localhost:{port}"} if bind == "127.0.0.1" else set())
    srv.RequestHandlerClass = make_handler(app, hosts)
    url = f"http://{bind}:{port}/#{token}"
    print("\n  Media server setup is running.")
    print(f"  Open: {url}")
    if args.remote:
        print("  (Reachable from your home network. The address includes a one-time key — don't share it.)")
    else:
        who = app.detected["user"] or "you"
        print(f"  From another computer: ssh -L {port}:127.0.0.1:{port} {who}@{app.detected['lan_ip'] or '<this-machine>'}\n"
              f"  then open http://127.0.0.1:{port}/#{token}   (or restart with --remote)")
    print("  Press Ctrl+C here to stop.\n")
    if not args.no_browser and os.environ.get("DISPLAY"):
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped. Your answers are saved; run ./setup.sh again to continue.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
