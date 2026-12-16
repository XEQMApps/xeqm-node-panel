#!/usr/bin/env python3
"""XEQM Node Panel back end.

Python 3 standard library only. Runs as root under systemd and listens on
127.0.0.1:8088. Apache sits in front of it and handles HTTPS and login.

Layout: everything lives in the panel's own folder (/root/xeqm-node-panel, the git clone; XEQM_ROOT overrides it).
The data below is in .gitignore, so git pull never touches it:
  xeqm.cfg                 the only config file (mode 600)
  nodes/snNN/data/         node data folder, mounted as /data in container snNN
  backups/keys/<stamp>/    dated key backups (made weekly, before a purge, on export, or imported)
  logs/                    panel and action logs, saved node logs
"""
import argparse
import base64
import concurrent.futures
import configparser
import datetime
import hashlib
import hmac
import html
import http.cookies
import http.server
import io
import ipaddress
import json
import os
import re
import secrets
import shlex
import shutil
import socket
import ssl
import subprocess
import tarfile
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

import qr   # server/qr.py: QR codes for pairing the Android app

ROOT = Path(os.environ.get("XEQM_ROOT") or Path(__file__).resolve().parents[1])   # the panel folder itself
CFG = ROOT / "xeqm.cfg"
NODES = ROOT / "nodes"
LOGS = ROOT / "logs"
KEY_BACKUPS = ROOT / "backups" / "keys"
WEB = Path(__file__).resolve().parent.parent / "panel"
# Constants shared by every server (version, default image, seed node, Session Router release, contact): panel.json.
PANEL = json.loads((Path(__file__).resolve().parents[1] / "panel.json").read_text(encoding="utf-8"))
STATIC = {"/": "index.html", "/index.html": "index.html", "/app.js": "app.js", "/style.css": "style.css", "/logo.png": "logo.png"}
LISTEN = ("127.0.0.1", int(os.environ.get("XEQM_PORT", "8088")))
SLOTS = list(range(1, 13))
KEY_FILES = ("key_ed25519", "key_bls")
SEED_PORT = PANEL["seed_nodes"]["port"]
SEEDS = PANEL["seed_nodes"]["list"]
ATOMIC = 10 ** 9                      # 1 XEQM in atomic units
STAKE = 200_000 * ATOMIC              # full stake, from get_info staking_requirement
MIN_OPERATOR = 100_000 * ATOMIC       # from get_info min_operator_contribution
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
STAMP = re.compile(r"^\d{8}T\d{6}Z$")


def name(n):
    return f"sn{n:02d}"


def ports(n):
    return {"p2p": 9100 + 10 * n, "rpc": 9101 + 10 * n, "quorum": 9102 + 10 * n}


def data_dir(n):
    return NODES / name(n) / "data"


def now_stamp():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def log_line(fname, text):
    LOGS.mkdir(parents=True, exist_ok=True)
    with open(LOGS / fname, "a", encoding="utf-8") as f:
        f.write(f"{datetime.datetime.now().isoformat(timespec='seconds')} {text}\n")


# --------------------------------------------------------------------------- config

IPV4 = r"(25[0-5]|2[0-4]\d|1?\d?\d)(\.(25[0-5]|2[0-4]\d|1?\d?\d)){3}"
HHMM = r"([01]\d|2[0-3]):[0-5]\d"
# section -> key -> (default, regex, message). An empty value is always allowed.
SCHEMA = {
    "server": {
        "name": ("", r"[A-Za-z0-9-]{1,30}", "letters, numbers and dashes, up to 30"),
        "wallet_id": ("", r"[A-Za-z0-9]{6,120}", "letters and numbers only"),
        "public_ip": ("", IPV4, "an IPv4 address, like 203.0.113.11"),
        "image": (PANEL["defaults"]["node_image"], r"[a-z0-9][a-z0-9./_-]*(:[A-Za-z0-9._-]+)?", "an image name, like ghcr.io/xeqmlabs/xeqm-node:v1.1.4"),
        "session_router": (PANEL["defaults"]["session_router"], r"(on|off)", "on or off"),   # the header switch changes it
    },
    "backup": {
        "keep": ("10", r"([1-9]\d{0,2})", "a number from 1 to 999"),
    },
    "telegram": {
        "token": ("", r"\d{5,12}:[A-Za-z0-9_-]{30,50}", "a bot token from @BotFather"),
        "chat_id": ("", r"-?\d{3,20}", "a chat ID, like -1001234567890"),
        "daily_status": ("off", f"(off|{HHMM})", "off or a time like 12:00"),
        "status_every": ("0", r"\d{1,4}", "minutes, 0 for off"),
        # Node results at fixed clock times, like cron: 30 = :00 and :30, 60 = the top of every hour, 1440 = midnight.
        "report_minutes": ("0", r"(0|15|30|60|70|80|90|100|110|120|180|240|360|480|720|1440)", "0 (off), 15, 30, 60 to 120 in steps of 10, 180, 240, 360, 480, 720 or 1440 minutes"),
        "alerts": ("no", r"(yes|no)", "yes or no"),
        "alert_every": ("10", r"([5-9]|[1-5]\d|60)", "minutes from 5 to 60"),
    },
    "scrape": {   # Status > Scrape: reads the public explorer, on demand or on a schedule (off by default)
        "explorer": (PANEL["defaults"]["explorer"], r"https://[A-Za-z0-9.-]+(:\d+)?", "an https address"),
        "extra_pubkeys": ("", r"[0-9a-f]{64}([ ,]+[0-9a-f]{64})*", "public keys (64 hex characters) separated by spaces"),
        "free_slots": ("", r"\d{1,3}([ ,]+\d{1,3})*", "numbers separated by spaces"),
        "scrape_minutes": ("0", r"(0|15|30|60|120|360|720)", "0 (off), 15, 30, 60, 120, 360 or 720 minutes"),   # to Telegram, like cron
    },
    "schedule": {
        "health_check": ("10", r"\d{1,4}", "minutes, 0 for off"),
        "health_fails": ("1", r"[1-5]", "1 to 5"),
        "key_backup": ("03:00", f"(off|{HHMM})", "off or a time like 03:00"),
        "key_backup_day": ("sun", r"(mon|tue|wed|thu|fri|sat|sun|daily)", "a day like sun, or daily"),
        "restart_all": ("12", r"(0|[1-9]|1\d|2[0-4])", "hours from 1 to 24, 0 for off"),
    },
}
SLOT_SCHEMA = {
    "note": ("", r"[^\r\n\"]{0,100}", "up to 100 characters"),
    "registration": ("none", r"(solo|pool|none)", "solo, pool or none"),
    "pubkey": ("", r"[0-9a-f]{64}", "64 hex characters"),
    "x25519_pubkey": ("", r"[0-9a-f]{64}", "64 hex characters"),
    "bls_pubkey": ("", r"[0-9a-f]{64,256}", "hex"),
    "register_cmd": ("", r"register_service_node [ -~]{1,4000}", "a register_service_node command"),
    "register_time": ("", r"[0-9T:+-]{10,30}", "a time"),
    "restored": ("no", r"(yes|no)", "yes or no"),
}
SECRET = {("telegram", "token")}
MASK = "********"
cfg_lock = threading.RLock()

HEADER = """# XEQM Node Panel config. Edited by the panel (Server > Settings).
# Keep this file private: it holds the Telegram token. Mode 600.
"""


def new_parser():
    p = configparser.ConfigParser(interpolation=None, strict=False)
    p.optionxform = str
    return p


def load_cfg():
    with cfg_lock:
        p = new_parser()
        if CFG.exists():
            p.read(CFG, encoding="utf-8")
        old = p.get("telegram", "report_every", fallback="") if p.has_section("telegram") else ""
        if re.fullmatch(r"\d{1,2}", old) and not p.has_option("telegram", "report_minutes"):   # older panels: hours
            h = int(old)
            p.set("telegram", "report_minutes", str(min((m for m in (0, 60, 120, 180, 240, 360, 480, 720, 1440) if m >= h * 60), default=1440)))
        for sec, keys in SCHEMA.items():
            if not p.has_section(sec):
                p.add_section(sec)
            for k, (default, _, _) in keys.items():
                if not p.has_option(sec, k):
                    p.set(sec, k, default)
            for k in [k for k in p.options(sec) if k not in keys]:   # settings from older versions
                p.remove_option(sec, k)
        for n in SLOTS:
            s = name(n)
            if not p.has_section(s):
                p.add_section(s)
            for k, (default, _, _) in SLOT_SCHEMA.items():
                if not p.has_option(s, k):
                    p.set(s, k, default)
        return p


def save_cfg(p):
    with cfg_lock:
        ROOT.mkdir(parents=True, exist_ok=True)
        buf = io.StringIO()
        buf.write(HEADER)
        p.write(buf)
        tmp = CFG.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(buf.getvalue())
        if CFG.exists():
            shutil.copy2(CFG, CFG.with_suffix(".cfg.bak"))
            os.chmod(CFG.with_suffix(".cfg.bak"), 0o600)
        os.replace(tmp, CFG)
        os.chmod(CFG, 0o600)


def check_value(rule, value):
    _, rx, msg = rule
    if value == "" or re.fullmatch(rx, value):
        return None
    return msg


def validate(p):
    bad = []
    for sec, keys in SCHEMA.items():
        for k, rule in keys.items():
            m = check_value(rule, p.get(sec, k, fallback=""))
            if m:
                bad.append(f"[{sec}] {k} must be {m}.")
    for n in SLOTS:
        for k, rule in SLOT_SCHEMA.items():
            m = check_value(rule, p.get(name(n), k, fallback=""))
            if m:
                bad.append(f"[{name(n)}] {k} must be {m}.")
    return bad


def set_slot(n, **values):
    with cfg_lock:
        p = load_cfg()
        for k, v in values.items():
            p.set(name(n), k, v)
        save_cfg(p)


def cfg_public(p):
    """Config for the browser. The Telegram token is never sent, only its last 4 characters."""
    out = {}
    for sec, keys in SCHEMA.items():
        out[sec] = {}
        for k in keys:
            v = p.get(sec, k)
            if (sec, k) in SECRET:
                out[sec][k] = ""
                out[sec][k + "_set"] = bool(v)
                out[sec][k + "_last4"] = v[-4:] if v else ""
            else:
                out[sec][k] = v
    out["slots"] = {name(n): {k: p.get(name(n), k) for k in SLOT_SCHEMA} for n in SLOTS}
    return out


def cfg_text_masked(p):
    buf = io.StringIO()
    q = new_parser()
    q.read_dict(p)
    for sec, k in SECRET:
        if q.get(sec, k):
            q.set(sec, k, MASK)
    q.write(buf)
    return buf.getvalue().strip() + "\n"


# --------------------------------------------------------------------------- helpers

def run(argv, timeout=60, input_text=None):
    r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, input=input_text)
    return r.returncode, (r.stdout or "") + (r.stderr or "")


def docker_states():
    """Container name -> state (running, exited, created, restarting, paused, dead)."""
    try:
        rc, out = run(["docker", "ps", "-a", "--format", "{{.Names}}|{{.State}}|{{.Image}}"], timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if rc != 0:
        return None
    states = {}
    for line in out.splitlines():
        parts = line.strip().split("|")
        if len(parts) == 3 and re.fullmatch(r"sn(0[1-9]|1[0-2])(-sr)?", parts[0]):   # nodes and their Session Router relays
            states[parts[0]] = {"state": parts[1], "image": parts[2]}
    return states


def rpc(n, method, params=None, timeout=8):
    body = {"jsonrpc": "2.0", "id": "0", "method": method}
    if params is not None:
        body["params"] = params
    req = urllib.request.Request(f"http://127.0.0.1:{ports(n)['rpc']}/json_rpc", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        j = json.loads(r.read().decode())
    if "error" in j:
        raise RuntimeError(j["error"].get("message", "RPC error"))
    return j.get("result", {})


def key_pubkey_from_file(n):
    """The service node public key is the last 64 hex characters of key_ed25519 (0x + seed + public key)."""
    try:
        t = (data_dir(n) / "key_ed25519").read_text().strip().lower()
    except OSError:
        return ""
    t = t[2:] if t.startswith("0x") else t
    return t[-64:] if re.fullmatch(r"[0-9a-f]{128}", t) else ""


def has_keys(n):
    return all((data_dir(n) / k).exists() for k in KEY_FILES)


def has_data(n):
    d = data_dir(n)
    return d.exists() and any(d.iterdir())


def detect_public_ip():
    try:
        out = subprocess.run(["ip", "-4", "route", "get", "1.1.1.1"], capture_output=True, text=True, timeout=5).stdout
        m = re.search(r"\bsrc (\S+)", out)
        if m and ipaddress.ip_address(m.group(1)).is_global:
            return m.group(1)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    for url in ("https://api.ipify.org", "https://ifconfig.me/ip"):
        try:
            with urllib.request.urlopen(url, timeout=8) as r:
                ip = r.read().decode().strip()
            if re.fullmatch(IPV4, ip):
                return ip
        except (OSError, urllib.error.URLError):
            continue
    return ""


def telegram_send(p, text):
    t = p["telegram"]
    if not (t["token"] and t["chat_id"]):
        return False, "Telegram is not set up."
    req = urllib.request.Request(f"https://api.telegram.org/bot{t['token']}/sendMessage",
                                 data=json.dumps({"chat_id": t["chat_id"], "text": text}).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            ok = json.loads(r.read().decode()).get("ok")
        return bool(ok), "Sent." if ok else "Telegram did not accept the message."
    except urllib.error.HTTPError as e:
        return False, f"Telegram answered {e.code}. Check the token and chat ID."
    except OSError as e:
        return False, f"Could not reach Telegram: {e}"


def alert(text):
    """Every alert is written to logs/alerts.log (Status > Reports > Preview alerts shows the last ones), and sent to
    Telegram if alerts are on."""
    log_line("alerts.log", text)
    p = load_cfg()
    if p["telegram"]["alerts"] == "yes":
        telegram_send(p, f"{p['server']['name'] or socket.gethostname()}: {text}")


def resources_text():
    load = Path("/proc/loadavg").read_text().split()[:3]
    mem = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        k, v = line.split(":", 1)
        mem[k] = int(v.split()[0]) * 1024
    total, avail = mem.get("MemTotal", 0), mem.get("MemAvailable", 0)
    du = shutil.disk_usage("/")
    gib = 1024 ** 3
    lines = [
        f"CPU cores   {os.cpu_count()}",
        f"Load        {' '.join(load)}  (1, 5, 15 minutes)",
        f"Memory      {(total - avail) / gib:.1f} of {total / gib:.1f} GiB used ({(total - avail) * 100 // max(total, 1)}%)",
        f"Disk /      {du.used / gib:.0f} of {du.total / gib:.0f} GiB used ({du.used * 100 // max(du.total, 1)}%)",
        "",
    ]
    try:
        lines.append(run(["ps", "-eo", "pid,comm,%cpu,%mem", "--sort=-%cpu"], timeout=10)[1].splitlines()[0])
        lines += run(["ps", "-eo", "pid,comm,%cpu,%mem", "--sort=-%cpu"], timeout=10)[1].splitlines()[1:16]
    except (OSError, subprocess.TimeoutExpired):
        pass
    return "\n".join(lines)



# --------------------------------------------------------------------------- server overview (Status > Server)

_counters = {"t": 0.0, "cpu": None, "net": None, "disk": None}
_ctr_lock = threading.Lock()
_dstats = {"t": 0.0, "rows": []}
_dstats_lock = threading.Lock()
_static = {}


def _read_counters():
    f = [int(x) for x in Path("/proc/stat").read_text().splitlines()[0].split()[1:9]]
    net = [0, 0]
    for line in Path("/proc/net/dev").read_text().splitlines()[2:]:
        name, vals = line.split(":", 1)
        name = name.strip()
        if name == "lo" or name.startswith(("docker", "veth", "br-")):
            continue
        v = vals.split()
        net[0] += int(v[0]); net[1] += int(v[8])
    disk = [0, 0]
    for line in Path("/proc/diskstats").read_text().splitlines():
        v = line.split()
        if re.fullmatch(r"(sd[a-z]+|vd[a-z]+|xvd[a-z]+|nvme\d+n\d+)", v[2]):
            disk[0] += int(v[5]) * 512; disk[1] += int(v[9]) * 512
    return time.monotonic(), f, net, disk


def _rates():
    """CPU split and network and disk rates since the last call (or over half a second for the first)."""
    with _ctr_lock:
        if not _counters["cpu"] or time.monotonic() - _counters["t"] > 60:
            t, c, n, d = _read_counters()
            _counters.update(t=t, cpu=c, net=n, disk=d)
            time.sleep(0.5)
        t, c, n, d = _read_counters()
        dt = max(t - _counters["t"], 0.01)
        dc = [a - b for a, b in zip(c, _counters["cpu"])]
        tot = max(sum(dc), 1)
        user, nice, system, idle, iowait, irq, softirq, steal = dc
        out = {
            "cpu": {"used": round(100 * (tot - idle - iowait) / tot, 1), "user": round(100 * (user + nice) / tot, 1),
                    "system": round(100 * (system + irq + softirq) / tot, 1), "iowait": round(100 * iowait / tot, 1),
                    "steal": round(100 * steal / tot, 1)},
            "net": {"rx": (n[0] - _counters["net"][0]) / dt, "tx": (n[1] - _counters["net"][1]) / dt},
            "disk_io": {"read": (d[0] - _counters["disk"][0]) / dt, "write": (d[1] - _counters["disk"][1]) / dt},
        }
        _counters.update(t=t, cpu=c, net=n, disk=d)
        return out


def _static_info():
    if not _static:
        osr = {}
        try:
            for line in Path("/etc/os-release").read_text().splitlines():
                if "=" in line:
                    k, v = line.split("=", 1); osr[k] = v.strip('"')
        except OSError:
            pass
        model = ""
        try:
            model = next((l.split(":", 1)[1].strip() for l in Path("/proc/cpuinfo").read_text().splitlines() if l.startswith("model name")), "")
        except OSError:
            pass
        _static.update(os=osr.get("PRETTY_NAME", ""), kernel=os.uname().release, arch=os.uname().machine, cpu_model=model)
    return dict(_static)


def _docker_stats():
    """docker stats is slow (about 2 s), so it is shared for 8 seconds."""
    with _dstats_lock:
        if time.monotonic() - _dstats["t"] > 8:
            rows = []
            try:
                rc, text = run(["docker", "stats", "--no-stream", "--format", "{{json .}}"], timeout=30)
                for line in text.splitlines():
                    try:
                        j = json.loads(line)
                    except ValueError:
                        continue
                    rows.append({"name": j.get("Name", ""), "cpu": j.get("CPUPerc", ""), "mem": j.get("MemUsage", ""),
                                 "mem_pct": j.get("MemPerc", ""), "net": j.get("NetIO", ""), "block": j.get("BlockIO", ""), "pids": j.get("PIDs", "")})
            except (OSError, subprocess.TimeoutExpired):
                pass
            _dstats.update(t=time.monotonic(), rows=sorted(rows, key=lambda r: r["name"]))
        return _dstats["rows"]


def _dir_size(path):
    total = 0
    for dirpath, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.lstat(os.path.join(dirpath, f)).st_size
            except OSError:
                pass
    return total


def server_overview():
    mem = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        k, v = line.split(":", 1)
        mem[k] = int(v.split()[0]) * 1024
    disks = []
    seen = set()
    for label, path in (("System /", "/"), ("Docker", "/var/lib/docker"), ("Panel " + str(ROOT), str(ROOT))):
        try:
            st = os.statvfs(path)
        except OSError:
            continue
        if st.f_fsid in seen and label != "System /":
            continue
        seen.add(st.f_fsid)
        total, free = st.f_blocks * st.f_frsize, st.f_bavail * st.f_frsize
        disks.append({"label": label, "path": path, "total": total, "used": total - st.f_bfree * st.f_frsize, "free": free})
    nodes = []
    for n in range(1, 13):
        d = ROOT / "nodes" / f"sn{n:02d}" / "data"
        size = _dir_size(d) if d.exists() else 0
        if size:
            nodes.append({"name": f"sn{n:02d}", "size": size})
    procs = []
    try:
        text = run(["ps", "-eo", "pid,%cpu,%mem,rss,comm", "--sort=-%cpu", "--no-headers"], timeout=10)[1]
        for line in text.splitlines()[:10]:
            pid, cpu, pmem, rss, comm = line.split(None, 4)
            procs.append({"pid": pid, "cpu": cpu, "mem": pmem, "rss": int(rss) * 1024, "name": comm})
    except (OSError, subprocess.TimeoutExpired, ValueError):
        pass
    up = float(Path("/proc/uptime").read_text().split()[0])
    return {
        **_static_info(), "hostname": socket.gethostname(), "uptime": int(up), "cores": os.cpu_count(),
        "load": [float(x) for x in Path("/proc/loadavg").read_text().split()[:3]],
        **_rates(),
        "memory": {"total": mem.get("MemTotal", 0), "available": mem.get("MemAvailable", 0),
                   "cache": mem.get("Buffers", 0) + mem.get("Cached", 0) + mem.get("SReclaimable", 0),
                   "swap_total": mem.get("SwapTotal", 0), "swap_used": mem.get("SwapTotal", 0) - mem.get("SwapFree", 0)},
        "disks": disks, "nodes": nodes, "keeper": keeper_info(), "containers": _docker_stats(), "processes": procs,
    }

# --------------------------------------------------------------------------- jobs

class Job:
    MAX = 5000

    def __init__(self, title, mutating):
        self.id = uuid.uuid4().hex
        self.title = title
        self.mutating = mutating
        self.lines = []
        self.base = 0
        self.done = False
        self.ok = None
        self.proc = None
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.started = time.time()

    def say(self, text=""):
        with self.lock:
            for line in ANSI.sub("", str(text)).splitlines() or [""]:
                self.lines.append(line)
            if len(self.lines) > self.MAX:
                cut = len(self.lines) - self.MAX
                self.lines = self.lines[cut:]
                self.base += cut

    def read(self, since):
        with self.lock:
            start = max(since - self.base, 0)
            return {"lines": self.lines[start:], "next": self.base + len(self.lines), "done": self.done, "ok": self.ok}

    def cmd(self, argv, timeout=600, show=True):
        """Run a command, stream its output into the job, return the exit code."""
        if show:
            self.say("$ " + " ".join(argv))
        try:
            self.proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
        except OSError as e:
            self.say(f"Could not start {argv[0]}: {e}")
            return 127
        timer = threading.Timer(timeout, self.proc.kill)
        timer.start()
        try:
            for line in self.proc.stdout:
                self.say(line.rstrip("\n"))
                if self.stop.is_set():
                    self.proc.kill()
            return self.proc.wait()
        finally:
            timer.cancel()


jobs = {}
jobs_lock = threading.Lock()
busy = {"job": None}


def running_job():
    """The changing job (start, stop, ...) that is still running, or None. Finished jobs are cleared after an hour,
    so the id in busy may point at one that is gone."""
    j = jobs.get(busy["job"]) if busy["job"] else None
    return j if j and not j.done else None


def start_job(title, mutating, fn, *args):
    with jobs_lock:
        if mutating and (rj := running_job()):
            raise UserError(f"Busy: \"{rj.title}\" is still running. Wait for it to finish.")
        job = Job(title, mutating)
        jobs[job.id] = job
        if mutating:
            busy["job"] = job.id
        for old in [k for k, j in jobs.items() if j.done and time.time() - j.started > 3600 and k != busy["job"]]:
            del jobs[old]

    def wrap():
        try:
            r = fn(job, *args)
            job.ok = r is not False
        except UserError as e:
            job.say(str(e))
            job.ok = False
        except Exception as e:  # keep the panel up whatever happens
            job.say(f"Error: {e}")
            log_line("panel.log", traceback.format_exc())
            job.ok = False
        finally:
            if mutating and fn is not act_session_router:   # nodes may have started or stopped: add or drop their relays
                try:
                    sr_sync()
                except Exception:
                    log_line("panel.log", traceback.format_exc())
            job.done = True
            log_line("actions.log", f"{title} -> {'ok' if job.ok else 'failed'}")

    threading.Thread(target=wrap, daemon=True).start()
    return job


class UserError(Exception):
    pass


# --------------------------------------------------------------------------- node actions

def need(n, st, rule):
    """Why slot n cannot run an action with this rule, or '' if it can."""
    c = st.get(name(n))
    running = c and c["state"] == "running"
    if rule == "empty":
        return "already has a container" if c else ""
    if rule == "exists":
        return "" if c else "has no container"
    if rule == "running":
        return "" if running else "is not running"
    if rule == "stopped":
        return "" if c and not running else ("is running, stop it first" if running else "has no container")
    if rule == "purgeable":
        return "still has a container, remove it first" if c else ("" if has_data(n) else "has no data")
    return ""


def container_args(p, n):
    s, pt = p["server"], ports(n)
    return ["docker", "run", "-d", "--name", name(n), "--restart", "unless-stopped", "--network", "host",
            "--log-opt", "max-size=10m", "--log-opt", "max-file=1",
            "-v", f"{data_dir(n)}:/data", s["image"],
            "--service-node", "--data-dir=/data",
            "--p2p-bind-ip=0.0.0.0", f"--p2p-bind-port={pt['p2p']}",
            f"--rpc-admin=127.0.0.1:{pt['rpc']}",
            f"--service-node-public-ip={s['public_ip']}",
            f"--quorumnet-port={pt['quorum']}",
            *[f"--add-priority-node={x['host']}:{SEED_PORT}" for x in SEEDS if x.get("priority")],
            "--log-level=2", "--non-interactive",
            # Local control socket for the node's Session Router relay (root only, inside the node's data folder).
            f"--lmq-local-control={SR_SOCKET}"]


def fetch_keys(job, n, wait=0):
    deadline = time.time() + wait
    while True:
        try:
            r = rpc(n, "get_service_node_key")
            break
        except Exception:
            if time.time() >= deadline:
                job.say(f"{name(n)}: could not read keys yet (the node may still be starting). Try Public keys again in a minute.")
                return False
            time.sleep(3)
    pk = r.get("service_node_pubkey", "")
    set_slot(n, pubkey=pk, x25519_pubkey=r.get("service_node_x25519_pubkey", ""), bls_pubkey=r.get("service_node_bls_pubkey", ""))
    job.say(f"{name(n)}  {pk}")
    return True


def elsewhere_check(p, n, pubkey):
    """Ask a running local node whether these keys are active on another IP. Returns (blocked, message)."""
    st = docker_states() or {}
    for m in SLOTS:
        if m != n and st.get(name(m), {}).get("state") == "running":
            try:
                info = rpc(m, "get_info", timeout=5)
                if info.get("target_height", 0) and info.get("height", 0) < info["target_height"] - 5:
                    continue
                r = rpc(m, "get_service_nodes", {"service_node_pubkeys": [pubkey]}, timeout=8)
            except Exception:
                continue
            for e in r.get("service_node_states", []):
                if e.get("service_node_pubkey") != pubkey:
                    continue
                ip, proof = e.get("public_ip", ""), int(e.get("last_uptime_proof", 0) or 0)
                age = time.time() - proof if proof else None
                if ip and ip != p["server"]["public_ip"] and age is not None and age < 3600:
                    return True, (f"These keys sent an uptime proof from {ip} {int(age // 60)} minutes ago. "
                                  f"Stop the node on that server and wait about an hour before starting it here, "
                                  f"or, if it is already stopped, start it again and pick Skip the check.")
                return False, f"Checked with {name(m)}: these keys are not active on another server."
            return False, f"Checked with {name(m)}: these keys are not registered on the network yet."
    return False, "Could not check the network (no synced node is running here)."


def act_create(job, p, n, params):
    if not p["server"]["public_ip"]:
        raise UserError("Set the public IP in Settings first.")
    data_dir(n).mkdir(parents=True, exist_ok=True)
    restored = has_keys(n) and p[name(n)]["restored"] == "yes"
    if restored:
        pk = key_pubkey_from_file(n)
        blocked, msg = elsewhere_check(p, n, pk)
        if blocked and params.get("oldserver") == "skip":
            # The user says the old node is stopped: start now instead of waiting for its last proof to age out.
            seen = msg.split(" Stop the node")[0]
            job.say(seen)
            job.say(f"Skip the check was picked: starting {name(n)} now. Make sure it is stopped on the old server.")
            log_line("actions.log", f"{name(n)}: started with the old-server check skipped. {seen}")
        else:
            job.say(msg)
            if blocked:
                raise UserError(f"{name(n)} was not started.")
    rc = job.cmd(container_args(p, n), timeout=900)
    if rc != 0:
        return False
    if restored:
        set_slot(n, restored="no")
    job.say(f"{name(n)} started. Reading its keys...")
    fetch_keys(job, n, wait=60)
    if not has_keys(n) or p[name(n)]["pubkey"] == "":
        job.say("New keys were made. Run a key backup (Server > Backup) to keep a copy.")
    return True


def fill_from_parked(job, targets, force=False):
    """Copy master into the nodes about to start, so they only sync the last blocks instead of from zero.
    A node whose own chain is already as big as the parked one keeps its own. Master is stopped once."""
    src = KEEPER_DATA / "lmdb" / "data.mdb"
    if not src.is_file():
        job.say("Master has no blockchain yet, so the nodes sync from zero.")
        return
    size = src.stat().st_size
    todo = [n for n in targets if force or lmdb_size(data_dir(n)) < size]
    if not todo:
        return
    need = sum((KEEPER_DATA / f).stat().st_size for f in CHAIN_FILES if (KEEPER_DATA / f).is_file())
    try:
        info = rpc(0, "get_info", timeout=5)
        job.say(f"Copying master (height {info.get('height')}) into {', '.join(name(n) for n in todo)}.")
    except Exception:
        job.say(f"Copying master into {', '.join(name(n) for n in todo)}.")
    was = stop_for_copy(job, 0)
    try:
        for n in todo:
            free = shutil.disk_usage(ROOT).free
            if free < need + 2 * GB:
                job.say(f"Not enough free disk to copy the chain into {name(n)} and the rest ({free / GB:.1f} GiB free). They sync from zero.")
                break
            job.say(f"--- chain into {name(n)}")
            try:
                copy_chain_dir(job, KEEPER_DATA, data_dir(n))
            except OSError as e:
                job.say(f"Copy into {name(n)} failed ({e}); it syncs from zero.")
    finally:
        start_after_copy(job, 0, was)


def act_keeper_seed(job, p, n):
    """Start master from a node's chain (the node is stopped while it is read)."""
    if not (data_dir(n) / "lmdb" / "data.mdb").is_file():
        raise UserError(f"{name(n)} has no blockchain.")
    st = keeper_state()
    if st and st["state"] == "running":
        job.say("Stopping master to replace it.")
        job.cmd(["docker", "stop", "-t", "120", KEEPER], timeout=200)
    was = stop_for_copy(job, n)
    try:
        copy_chain_dir(job, data_dir(n), KEEPER_DATA)
    finally:
        start_after_copy(job, n, was)
    return act_keeper_start(job, p)


def act_upgrade(job, p):
    """Re-create every node that runs an older image, one at a time. Keys and data stay in the node folder."""
    image = p["server"]["image"]
    image_cache["t"] = 0
    want = image_id(image)
    if not want:
        job.say(f"{image} is not downloaded yet. Downloading it first.")
        if job.cmd(["docker", "pull", image], timeout=3600) != 0:
            return False
        image_cache["t"] = 0
        want = image_id(image)
    st = docker_states() or {}
    ids = container_image_ids()
    todo = [n for n in SLOTS if st.get(name(n)) and ids.get(name(n)) != want]
    if not todo:
        job.say(f"All nodes already run {image}.")
    else:
        job.say(f"Upgrading {', '.join(name(n) for n in todo)} to {image}, one at a time.")
    for n in todo:
        if job.stop.is_set():
            job.say("Stopped before the next node.")
            return False
        was_running = st[name(n)]["state"] == "running"
        job.say(f"--- {name(n)}")
        if was_running and job.cmd(["docker", "stop", "-t", "60", name(n)], timeout=180) != 0:
            return False
        if job.cmd(["docker", "rm", name(n)]) != 0:
            return False
        if job.cmd(container_args(p, n), timeout=900) != 0:
            job.say(f"{name(n)} could not be created on the new image. Its keys and data are still in {NODES / name(n)}. "
                    f"Fix the image in Settings, then use New node on this slot.")
            alert(f"Upgrade stopped: {name(n)} did not start on {image}.")
            return False
        if not was_running:
            job.cmd(["docker", "stop", name(n)], timeout=180)
            job.say(f"{name(n)} was stopped before, so it is left stopped.")
            continue
        deadline = time.time() + 180
        while time.time() < deadline:
            info = node_info(n, timeout=10)
            if info["rpc"]:
                job.say(f"{name(n)} is back: {info.get('status_line', '')}")
                break
            time.sleep(5)
        else:
            job.say(f"{name(n)} is running but has not answered yet (it may be busy). Going on.")
        # The relay lost the old node's control socket: restart it so it connects to the new one. A node without a
        # relay gets one from sr_sync after the job.
        if p["server"]["session_router"] == "on" and st.get(sr_name(n)):
            if job.cmd(["docker", "restart", "-t", "30", sr_name(n)], timeout=120) == 0:
                job.say(f"{sr_name(n)}: relay restarted")
            else:
                job.say(f"{sr_name(n)}: relay could not be restarted. Turn Session Router off and on to fix it.")
    st = keeper_state()
    if st and st["image_id"] != want:
        job.say("--- master")
        was = st["state"] == "running"
        job.cmd(["docker", "rm", "-f", KEEPER], timeout=180)
        if job.cmd(keeper_args(p), timeout=900) == 0 and not was:
            job.cmd(["docker", "stop", KEEPER], timeout=180)
    job.say("Upgrade finished.")
    return True


def act_registration(job, p, n, params, pool):
    wallet = p["server"]["wallet_id"]
    if not wallet:
        raise UserError("Add your wallet address in Settings first.")
    if pool:
        cut = str(params.get("operator_cut", "5"))
        amount = str(params.get("amount", "100000"))
        if not re.fullmatch(r"\d{1,2}(\.\d{1,2})?|100", cut):
            raise UserError("Operator fee must be a percentage, like 5.")
        if not re.fullmatch(r"\d{1,6}", amount) or not (MIN_OPERATOR <= int(amount) * ATOMIC <= STAKE):
            raise UserError("Your contribution must be between 100000 and 200000.")
        params_rpc = {"operator_cut": cut, "contributor_addresses": [wallet], "contributor_amounts": [int(amount) * ATOMIC], "staking_requirement": STAKE}
    else:
        params_rpc = {"operator_cut": "0", "contributor_addresses": [wallet], "contributor_amounts": [STAKE], "staking_requirement": STAKE}
    try:
        r = rpc(n, "get_service_node_registration_cmd", params_rpc, timeout=30)
    except Exception as e:
        raise UserError(f"{name(n)}: {e}. Check that the wallet address in Settings is correct and that the node is fully synced.")
    cmd = r.get("registration_cmd", "").strip()
    if not cmd:
        raise UserError(f"{name(n)}: the node returned no command.")
    set_slot(n, register_cmd=cmd, registration="pool" if pool else "solo",
             register_time=datetime.datetime.now().isoformat(timespec="seconds"))
    job.say(f"--- {name(n)}: paste this into your wallet")
    job.say(cmd)
    return True


def act_status(job, p, n, params, what):
    try:
        if what == "height":
            r = rpc(n, "get_info")
            job.say(json.dumps({k: r.get(k) for k in ("height", "target_height", "status_line")}, indent=2))
        elif what == "health":
            job.say(rpc(n, "get_info").get("status_line", ""))
        elif what == "registration":
            pk = p[name(n)]["pubkey"] or key_pubkey_from_file(n)
            r = rpc(n, "get_service_nodes", {"service_node_pubkeys": [pk]}, timeout=15)
            found = [e for e in r.get("service_node_states", []) if e.get("service_node_pubkey") == pk]
            job.say(pk)
            if not found:
                job.say("(not registered)")
            for e in found:
                keep = ("active", "funded", "registration_height", "last_uptime_proof", "earned_downtime_blocks",
                        "requested_unlock_height", "total_contributed", "staking_requirement", "public_ip", "operator_address")
                job.say(json.dumps({k: e[k] for k in keep if k in e}, indent=2))
    except UserError:
        raise
    except Exception as e:
        job.say(f"{name(n)}: no answer ({e})")
        return False
    return True


def act_purge(job, p, n, params):
    if has_keys(n):
        job.say("Saving a key backup before deleting...")
        if do_key_backup(job, p, only=[n], source="purge") is None:
            raise UserError("The key backup failed, so nothing was deleted.")
    shutil.rmtree(NODES / name(n), ignore_errors=False)
    data_dir(n).mkdir(parents=True, exist_ok=True)
    set_slot(n, pubkey="", x25519_pubkey="", bls_pubkey="", register_cmd="", register_time="", registration="none")
    job.say(f"Deleted {NODES / name(n)}. The key backup is in {KEY_BACKUPS}.")
    return True


# action -> (rule, mutating, danger, function)
SLOT_ACTIONS = {
    "create": ("empty", True, False, act_create),
    "start": ("stopped", True, False, lambda j, p, n, a: j.cmd(["docker", "start", name(n)]) == 0),
    "resync": ("exists", True, False, lambda j, p, n, a: j.cmd(["docker", "start", name(n)]) == 0),
    "restart": ("exists", True, False, lambda j, p, n, a: j.cmd(["docker", "restart", name(n)], timeout=180) == 0),
    "stop": ("running", True, True, lambda j, p, n, a: j.cmd(["docker", "stop", "-t", "60", name(n)], timeout=180) == 0),
    "remove": ("stopped", True, True, lambda j, p, n, a: j.cmd(["docker", "rm", name(n)]) == 0),
    "purge": ("purgeable", True, True, act_purge),
    "logs100": ("exists", False, False, lambda j, p, n, a: j.cmd(["docker", "logs", "--tail", "100", name(n)], show=False) == 0),
    "logs200": ("exists", False, False, lambda j, p, n, a: j.cmd(["docker", "logs", "--tail", "200", name(n)], show=False) == 0),
    "stream": ("exists", False, False, lambda j, p, n, a: j.cmd(["docker", "logs", "-f", "--tail", "40", name(n)], timeout=1800, show=False) in (0, -9, 137)),
    "keys": ("running", False, False, lambda j, p, n, a: fetch_keys(j, n)),
    "register_solo": ("running", False, False, lambda j, p, n, a: act_registration(j, p, n, a, False)),
    "register_pool": ("running", False, False, lambda j, p, n, a: act_registration(j, p, n, a, True)),
    "height": ("running", False, False, lambda j, p, n, a: act_status(j, p, n, a, "height")),
    "health": ("running", False, False, lambda j, p, n, a: act_status(j, p, n, a, "health")),
    "regstatus": ("running", False, False, lambda j, p, n, a: act_status(j, p, n, a, "registration")),
}


def slot_action(action, slot, params, confirm):
    rule, mutating, danger, fn = SLOT_ACTIONS[action]
    st = docker_states()
    if st is None:
        raise UserError("Docker is not answering. Check that it is installed and running.")
    if slot == "all":
        targets = [n for n in SLOTS if (st.get(name(n)) or has_data(n)) and not need(n, st, rule)]
        if action == "create" and params.get("restored"):
            # Start every slot that holds restored keys. Each one is still checked against the network first.
            targets = [n for n in SLOTS if not st.get(name(n)) and has_keys(n) and load_cfg()[name(n)]["restored"] == "yes"]
            if not targets:
                raise UserError("No slot has restored keys waiting to start.")
        elif action == "create":
            # New nodes go into the lowest empty slots. Slots holding restored keys are left out:
            # they are started with Start restored nodes, which has its own confirmation.
            free = [n for n in SLOTS if not st.get(name(n)) and not has_keys(n)]
            count = str(params.get("count", len(free)))
            if not re.fullmatch(r"\d{1,2}", count) or not 1 <= int(count) <= len(free):
                raise UserError(f"Enter a number from 1 to {len(free)}." if free else "There are no empty slots.")
            targets = free[:int(count)]
        if action == "stream":
            raise UserError("Stream one node at a time.")
        if not targets:
            raise UserError("No node can do this right now.")
        expect = "start restored" if action == "create" and params.get("restored") else f"{action} all"
    else:
        n = int(slot)
        why = need(n, st, rule)
        if why:
            raise UserError(f"{name(n)} {why}.")
        targets = [n]
        expect = f"{action} {name(n)}"
    if slot == "all" and action == "create" and params.get("restored"):
        danger = True
    elif action == "create" and has_keys(targets[0]) and load_cfg()[name(targets[0])]["restored"] == "yes":
        danger, expect = True, f"start {name(targets[0])}"
    if action == "create":
        need_master = [n for n in targets if not own_chain_ok(n)]
        if need_master:
            ready, why = master_ready()
            if not ready:
                raise UserError(why if len(need_master) == len(targets) else f"{', '.join(name(n) for n in need_master)}: {why}")
        params = {**params, "chain": "parked"}
    if action == "resync":
        # Sync with master: stop the node, copy master's current chain in, start it. Master must be synced.
        ready, why = master_ready()
        if not ready:
            raise UserError(why)
    if action == "start" and params.get("refresh"):
        # A node stopped for a day or more is refreshed from master instead of catching up on its own.
        container_image_ids()
        params = {**params, "refresh_slots": [n for n in targets if (stopped_for(n) or 0) >= 86400]}
        if params["refresh_slots"]:
            ready, why = master_ready()
            if not ready:
                raise UserError(why)
    if danger and confirm != expect:
        raise UserError(f"Type {expect} to confirm.")
    p = load_cfg()
    title = "start restored nodes" if expect == "start restored" else f"{action} {'all' if slot == 'all' else name(targets[0])}"

    def go(job):
        ok = True
        if action == "create" and params.get("chain") == "parked":
            fill_from_parked(job, targets)
        if action == "start" and params.get("refresh_slots"):
            fill_from_parked(job, params["refresh_slots"], force=True)
        if action == "resync":
            st = docker_states() or {}
            for n in targets:
                if st.get(name(n), {}).get("state") == "running":
                    job.say(f"Stopping {name(n)} while its chain is replaced.")
                    if job.cmd(["docker", "stop", "-t", "120", name(n)], timeout=200) != 0:
                        raise UserError(f"Could not stop {name(n)}.")
            fill_from_parked(job, targets, force=True)
            job.say("Starting the nodes again.")
        for n in targets:
            if len(targets) > 1:
                job.say(f"--- {name(n)}")
            try:
                ok = (fn(job, p, n, params) is not False) and ok
            except UserError as e:
                if len(targets) == 1:
                    raise
                job.say(f"{name(n)}: {e}")
                ok = False
        return ok
    return start_job(title, mutating, go)


# --------------------------------------------------------------------------- backup and restore

def do_key_backup(job, p, only=None, source="auto"):
    """Copy the keys of every node (or only some) into a dated folder on this server, after checking them.
    Returns the folder, or None when there was nothing to copy or a check failed."""
    targets = [n for n in (only or SLOTS) if has_keys(n)]
    if not targets:
        job.say("No node has keys yet. Nothing to back up.")
        return None
    stamp = now_stamp()
    dest = KEY_BACKUPS / stamp
    problems = []
    for n in targets:
        file_pk = key_pubkey_from_file(n)
        cfg_pk = p[name(n)]["pubkey"]
        if not os.access(data_dir(n) / "key_ed25519", os.R_OK):
            problems.append(f"{name(n)}: key_ed25519 cannot be read.")
        elif not file_pk:
            problems.append(f"{name(n)}: key_ed25519 is damaged or empty.")
        elif cfg_pk and cfg_pk != file_pk:
            problems.append(f"{name(n)}: key_ed25519 belongs to {file_pk[:12]}…, but the config says {cfg_pk[:12]}….")
    if problems:
        for m in problems:
            job.say(m)
        alert("Key backup stopped: " + " ".join(problems))
        job.say("Backup stopped. No files were copied, so older backups are safe.")
        return None
    os.umask(0o077)
    manifest = {"server": p["server"]["name"], "time": stamp, "source": source, "nodes": {}}
    for n in targets:
        d = dest / name(n)
        d.mkdir(parents=True, exist_ok=True)
        for k in KEY_FILES:
            shutil.copy2(data_dir(n) / k, d / k)
            os.chmod(d / k, 0o400)
        manifest["nodes"][name(n)] = key_pubkey_from_file(n)
        job.say(f"{name(n)}  {manifest['nodes'][name(n)]}")
    (dest / "manifest.json").write_text(json.dumps(manifest, indent=2))
    job.say(f"Saved on this server: {dest}")
    prune_backups(job, p)
    return dest


def backup_manifest(d):
    try:
        return json.loads((d / "manifest.json").read_text())
    except (OSError, ValueError):
        return {}


def prune_backups(job, p):
    """Keep the newest automatic backups. Imported backups are only removed by hand."""
    keep = int(p["backup"]["keep"] or 10)
    auto = sorted(x for x in KEY_BACKUPS.iterdir() if STAMP.match(x.name) and backup_manifest(x).get("source") != "import")
    old = auto[:-keep]
    for x in old:
        shutil.rmtree(x, ignore_errors=True)
    if old:
        job.say(f"Removed {len(old)} old backup(s) on this server (keeping {keep}).")


SLOT_NAME = re.compile(r"sn(0[1-9]|1[0-2])")
IMPORT_MAX = 1_000_000


def list_backups():
    out = []
    if KEY_BACKUPS.exists():
        for d in sorted(KEY_BACKUPS.iterdir(), reverse=True):
            if not STAMP.match(d.name):
                continue
            m = backup_manifest(d)
            nodes = m.get("nodes") or {x.name: "" for x in d.iterdir() if x.is_dir() and SLOT_NAME.fullmatch(x.name)}
            out.append({"stamp": d.name, "nodes": nodes, "source": m.get("source", "auto"),
                        "server": m.get("server", ""), "file": m.get("file", ""), "time": m.get("time", "")})
    return out


class _Quiet:
    def __init__(self):
        self.lines = []

    def say(self, text):
        self.lines.append(text)


def export_backup(stamp=""):
    """A .tar.gz of one key backup. With no stamp, a new checked backup is made first. Returns (file name, bytes)."""
    p = load_cfg()
    if stamp:
        if not STAMP.match(stamp) or not (KEY_BACKUPS / stamp).is_dir():
            raise UserError("That backup was not found.")
        d = KEY_BACKUPS / stamp
    else:
        q = _Quiet()
        d = do_key_backup(q, p, source="export")
        if d is None:
            raise UserError(" ".join(q.lines[-2:]) or "No node has keys yet.")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        # Only what brings a node's identity back: its two key files, and the list of nodes. Never any chain.
        for f in sorted(d.rglob("*")):
            rel = f.relative_to(d).parts
            if f.is_file() and (rel == ("manifest.json",) or (len(rel) == 2 and rel[1] in KEY_FILES)):
                info = tar.gettarinfo(str(f), arcname=f"{d.name}/{f.relative_to(d)}")
                info.uid = info.gid = 0
                info.uname = info.gname = ""
                info.mode = 0o600
                with open(f, "rb") as fh:
                    tar.addfile(info, fh)
    label = re.sub(r"[^A-Za-z0-9-]", "", p["server"]["name"] or socket.gethostname()) or "xeqm"
    log_line("actions.log", f"exported key backup {d.name}")
    return f"xeqm-keys-{label}-{d.name}.tar.gz", buf.getvalue()


def import_backup(file_name, data):
    """Check an exported .tar.gz and save it as a backup on this server. Nothing is extracted to disk
    until every item has been checked. Returns the new backup's stamp and nodes."""
    if not data or len(data) > IMPORT_MAX:
        raise UserError("That file is empty or too large for a key backup.")
    files, meta = {}, {}
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
            for m in tar.getmembers():
                if m.isdir():
                    continue
                parts = m.name.strip("/").split("/")
                if len(parts) > 1 and not SLOT_NAME.fullmatch(parts[0]):
                    parts = parts[1:]          # the dated top folder
                ok_name = parts == ["manifest.json"] or (len(parts) == 2 and SLOT_NAME.fullmatch(parts[0]) and parts[1] in (*KEY_FILES, "slot.cfg"))
                if not m.isfile() or m.size > 64_000 or not ok_name:
                    raise UserError(f"This file has something that is not part of a key backup: {m.name[:80]}")
                content = tar.extractfile(m).read()
                if parts == ["manifest.json"]:
                    try:
                        meta = json.loads(content)
                    except ValueError:
                        meta = {}
                elif parts[1] in KEY_FILES:          # slot.cfg from older backups is not needed and is left out
                    files.setdefault(parts[0], {})[parts[1]] = content
    except (tarfile.TarError, OSError, EOFError, UnicodeDecodeError):
        raise UserError("This is not a key backup exported from the panel.")
    if not isinstance(meta, dict):
        meta = {}
    nodes, bad = {}, []
    for slot_name, f in sorted(files.items()):
        ed = f.get("key_ed25519", b"").decode("ascii", "replace").strip().lower()
        ed = ed[2:] if ed.startswith("0x") else ed
        if not re.fullmatch(r"[0-9a-f]{128}", ed) or not f.get("key_bls"):
            bad.append(slot_name)
            continue
        nodes[slot_name] = ed[-64:]
    if not nodes:
        raise UserError("No usable node keys in this file." + (f" Damaged: {', '.join(bad)}." if bad else ""))
    stamp = now_stamp()
    while (KEY_BACKUPS / stamp).exists():
        time.sleep(1)
        stamp = now_stamp()
    dest = KEY_BACKUPS / stamp
    os.umask(0o077)
    for slot_name in nodes:
        d = dest / slot_name
        d.mkdir(parents=True, exist_ok=True)
        for k in KEY_FILES:
            (d / k).write_bytes(files[slot_name][k])
            os.chmod(d / k, 0o400)
    clean = lambda v, n: re.sub(r"[^A-Za-z0-9._ :-]", "", str(v))[:n]
    manifest = {"server": clean(meta.get("server", ""), 40),
                "time": clean(meta.get("time", ""), 20), "source": "import", "file": clean(file_name, 120), "nodes": nodes}
    (dest / "manifest.json").write_text(json.dumps(manifest, indent=2))
    log_line("actions.log", f"imported key backup {manifest['file']} as {stamp}: {', '.join(nodes)}")
    return {"stamp": stamp, "nodes": nodes, "damaged": bad}


def delete_backup(stamp):
    if not STAMP.match(stamp) or not (KEY_BACKUPS / stamp).is_dir():
        raise UserError("That backup was not found.")
    shutil.rmtree(KEY_BACKUPS / stamp)
    log_line("actions.log", f"deleted key backup {stamp}")


def act_restore(job, p, stamp, src_slot, n, one=True):
    if not STAMP.match(stamp) or not SLOT_NAME.fullmatch(src_slot):
        raise UserError("Pick a backup and a node from the list.")
    st = docker_states() or {}
    if st.get(name(n)):
        raise UserError(f"{name(n)} has a container. Stop and remove it first.")
    if has_keys(n):
        raise UserError(f"{name(n)} already has keys. Purge it first (a key backup is made automatically).")
    src = KEY_BACKUPS / stamp / src_slot
    if not all((src / k).exists() for k in KEY_FILES):
        raise UserError("That backup is missing key files.")
    d = data_dir(n)
    d.mkdir(parents=True, exist_ok=True)
    for k in KEY_FILES:
        shutil.copy2(src / k, d / k)
        os.chmod(d / k, 0o400)
    pk = key_pubkey_from_file(n)
    values = {"pubkey": pk, "restored": "yes"}
    set_slot(n, **values)
    job.say(f"Restored {src_slot} from {stamp} into {name(n)}.")
    job.say(f"Public key: {pk}")
    if one:
        job.say("Next: make sure this node is stopped on its old server, then use Set up > New node on this slot to start it.")
    return True


def act_restore_all(job, p, stamp):
    """Restore every node of one backup into the slot with the same number. Slots in use are skipped."""
    if not STAMP.match(stamp):
        raise UserError("Pick a backup from the list.")
    nodes = next((b["nodes"] for b in list_backups() if b["stamp"] == stamp), None)
    if nodes is None:
        raise UserError("That backup was not found.")
    st = docker_states() or {}
    done, skipped = [], []
    for src_slot in sorted(nodes):
        n = int(src_slot[2:])
        if st.get(name(n)) or has_keys(n):
            skipped.append(src_slot)
            job.say(f"--- {src_slot}: skipped, the slot is in use on this server.")
            continue
        job.say(f"--- {src_slot}")
        try:
            if act_restore(job, p, stamp, src_slot, n, one=False) is not False:
                done.append(src_slot)
        except UserError as e:
            skipped.append(src_slot)
            job.say(f"Not restored: {e}")
    job.say("")
    job.say(f"Restored {len(done)}: {', '.join(done) or 'none'}.")
    if skipped:
        job.say(f"Skipped {len(skipped)}: {', '.join(skipped)}. To restore one of these, free its slot or restore it into another slot.")
    if done:
        job.say("Next: make sure these nodes are stopped on their old server, then use Set up > Start restored nodes.")
    return bool(done)


# --------------------------------------------------------------------------- blockchain export and import
# A chain is lmdb/data.mdb plus ons.db and sqlite.db in a data folder. Master holds the one chain that is managed:
# Export packs master's chain into a .tar on this server (master is stopped while it is read), to download.
# Upload takes a .tar in pieces (so a dropped connection can carry on) and loads it into master.
# Nodes only ever get their chain from master (New node, Sync with master); key backups never hold a chain.

CHAINS = ROOT / "backups" / "chain"
CHAIN_UPLOAD = CHAINS / "upload.part"
CHAIN_UPLOAD_META = CHAINS / "upload.json"
CHAIN_FILES = ("lmdb/data.mdb", "ons.db", "sqlite.db")
CHAIN_INFO = "xeqm-chain.json"
CHAIN_NAME = re.compile(r"chain-\d{8}T\d{6}Z\.tar")
CHAIN_PIECE_MAX = 128 * 1024 * 1024
GB = 1024 ** 3
upload_lock = threading.Lock()


def chain_list():
    out = []
    if CHAINS.exists():
        for f in sorted(CHAINS.glob("chain-*.tar"), reverse=True):
            if not CHAIN_NAME.fullmatch(f.name):
                continue
            try:
                meta = json.loads(f.with_suffix(".json").read_text())
            except (OSError, ValueError):
                meta = {}
            out.append({"name": f.name, "size": f.stat().st_size, "height": meta.get("height"), "source": meta.get("source", ""),
                        "server": meta.get("server", ""), "node": meta.get("node", ""), "file": meta.get("file", ""), "time": meta.get("time", "")})
    return out


def chain_upload_state():
    try:
        meta = json.loads(CHAIN_UPLOAD_META.read_text())
        return {"name": meta["name"], "total": meta["total"], "size": CHAIN_UPLOAD.stat().st_size}
    except (OSError, ValueError, KeyError):
        return None


class _Counting:
    """File wrapper that reports progress while tarfile reads it."""
    def __init__(self, f, job, total, label):
        self.f, self.job, self.total, self.label, self.done, self.next = f, job, max(total, 1), label, 0, 0.1

    def read(self, n=-1):
        b = self.f.read(n)
        self.done += len(b)
        if self.done / self.total >= self.next:
            self.job.say(f"{self.label}: {int(self.done * 100 / self.total)}% ({self.done / GB:.1f} of {self.total / GB:.1f} GiB)")
            self.next += 0.1
        return b


def act_chain_export(job, p, n):
    src = chain_dir(n)
    files = [f for f in CHAIN_FILES if (src / f).is_file()]
    if "lmdb/data.mdb" not in files:
        raise UserError(f"{label(n).capitalize()} has no blockchain yet.")
    size = sum((src / f).stat().st_size for f in files)
    CHAINS.mkdir(parents=True, exist_ok=True)
    free = shutil.disk_usage(CHAINS).free
    if free < size + 2 * GB:
        raise UserError(f"Not enough free disk: the export needs about {size / GB:.1f} GiB and {free / GB:.1f} GiB is free. Delete an older export first.")
    height = None
    try:
        info = rpc(n, "get_info", timeout=10)
        height, target = info.get("height"), info.get("target_height") or 0
        if target and height < target - 5:
            job.say(f"Note: {label(n)} is not fully synced ({height} of {target}). The export is still useful, but a synced chain is better.")
    except Exception:
        job.say(f"Note: {label(n)} did not answer, so its height is not known.")
    stamp = now_stamp()
    out = CHAINS / f"chain-{stamp}.tar"
    tmp = out.with_suffix(".tar.part")
    meta = {"time": stamp, "height": height, "node": "master" if n == 0 else name(n), "server": p["server"]["name"], "source": "export"}
    running = stop_for_copy(job, n)
    ok = False
    try:
        os.umask(0o077)
        with tarfile.open(tmp, "w") as tar:
            data = json.dumps(meta, indent=2).encode()
            info = tarfile.TarInfo(CHAIN_INFO)
            info.size, info.mtime, info.mode = len(data), int(time.time()), 0o644
            tar.addfile(info, io.BytesIO(data))
            for f in files:
                info = tar.gettarinfo(str(src / f), arcname=f)
                info.uid = info.gid = 0
                info.uname = info.gname = ""
                with open(src / f, "rb") as fh:
                    tar.addfile(info, _Counting(fh, job, info.size, f))
        ok = True
    except OSError as e:
        job.say(f"Export failed: {e}")
    finally:
        start_after_copy(job, n, running)
    if not ok:
        tmp.unlink(missing_ok=True)
        return False
    tmp.rename(out)
    out.with_suffix(".json").write_text(json.dumps(meta, indent=2))
    for old in chain_list():
        if old["name"] != out.name and old["source"] == "export":
            (CHAINS / old["name"]).unlink(missing_ok=True)
            (CHAINS / old["name"]).with_suffix(".json").unlink(missing_ok=True)
            job.say(f"Removed the older export {old['name']} to save disk.")
    job.say(f"Ready: {out.name}, {out.stat().st_size / GB:.1f} GiB{f', height {height}' if height else ''}.")
    job.say("Download it in Server > Export backup. Then on the new server: Set up > Import backup > Upload XEQM master backup.")
    log_line("actions.log", f"exported chain of {label(n)} as {out.name}")
    return True


def chain_members(path):
    """Check a chain .tar: only the chain files, as plain files. Returns {name: TarInfo} and the info file."""
    members, meta = {}, {}
    try:
        with tarfile.open(path, "r:") as tar:
            for m in tar:
                nm = m.name[2:] if m.name.startswith("./") else m.name
                if m.isdir() and nm in ("", ".", "lmdb"):
                    continue
                if not m.isfile() or nm not in (*CHAIN_FILES, CHAIN_INFO):
                    raise UserError(f"This file has something that is not part of a blockchain export: {m.name[:80]}")
                if nm == CHAIN_INFO:
                    try:
                        meta = json.loads(tar.extractfile(m).read(65536))
                    except ValueError:
                        meta = {}
                    continue
                members[nm] = m
    except (tarfile.TarError, EOFError):
        raise UserError("This is not a blockchain exported from the panel (not a .tar file, or not complete).")
    if "lmdb/data.mdb" not in members:
        raise UserError("This file has no lmdb/data.mdb, so it is not a blockchain export.")
    return members, (meta if isinstance(meta, dict) else {})


def chain_upload_piece(name_, total, offset, length, stream):
    """Write one piece of an upload. Returns the upload state, plus the finished chain when the last piece arrived."""
    if not 0 < total < 4096 * GB or length <= 0 or length > CHAIN_PIECE_MAX or offset < 0 or offset + length > total:
        raise UserError("Bad upload piece.")
    name_ = re.sub(r"[^A-Za-z0-9._ -]", "", name_)[:120] or "chain.tar"
    with upload_lock:
        CHAINS.mkdir(parents=True, exist_ok=True)
        state = chain_upload_state()
        if offset == 0:
            have = state["size"] if state else 0
            free = shutil.disk_usage(CHAINS).free + have
            if free < total + 2 * GB:
                raise UserError(f"Not enough free disk on this server: the file is {total / GB:.1f} GiB and {free / GB:.1f} GiB is free.")
            os.umask(0o077)
            CHAIN_UPLOAD.write_bytes(b"")
            CHAIN_UPLOAD_META.write_text(json.dumps({"name": name_, "total": total}))
        elif not state or state["name"] != name_ or state["total"] != total or state["size"] != offset:
            return {"resume": state["size"] if state and state["name"] == name_ and state["total"] == total else 0}
        with open(CHAIN_UPLOAD, "r+b") as f:
            f.seek(offset)
            left = length
            while left:
                b = stream.read(min(left, 1024 * 1024))
                if not b:
                    break
                f.write(b)
                left -= len(b)
            f.truncate()
        if left:
            raise UserError("The piece did not arrive whole. It is sent again.")
        size = offset + length
        if size < total:
            return {"size": size}
        try:
            members, meta = chain_members(CHAIN_UPLOAD)
        except UserError:
            CHAIN_UPLOAD.unlink(missing_ok=True)
            CHAIN_UPLOAD_META.unlink(missing_ok=True)
            raise
        stamp = now_stamp()
        out = CHAINS / f"chain-{stamp}.tar"
        CHAIN_UPLOAD.rename(out)
        CHAIN_UPLOAD_META.unlink(missing_ok=True)
        height = meta.get("height") if isinstance(meta.get("height"), int) else None
        clean = lambda v, n: re.sub(r"[^A-Za-z0-9._ :-]", "", str(v or ""))[:n]
        info = {"time": stamp, "height": height, "node": clean(meta.get("node"), 10), "server": clean(meta.get("server"), 40),
                "source": "import", "file": name_}
        out.with_suffix(".json").write_text(json.dumps(info, indent=2))
        log_line("actions.log", f"imported chain {name_} as {out.name}")
        return {"size": size, "done": True, "name": out.name, "height": height}


def chain_delete(fname):
    if fname == "upload":
        with upload_lock:
            CHAIN_UPLOAD.unlink(missing_ok=True)
            CHAIN_UPLOAD_META.unlink(missing_ok=True)
        return
    if not CHAIN_NAME.fullmatch(fname) or not (CHAINS / fname).is_file():
        raise UserError("That blockchain file was not found.")
    (CHAINS / fname).unlink()
    (CHAINS / fname).with_suffix(".json").unlink(missing_ok=True)
    log_line("actions.log", f"deleted chain {fname}")


# --------------------------------------------------------------------------- master (the parked master node)
# One extra daemon that is not a service node: no keys, no stake. It is the only one that syncs the blockchain
# from the network; sn01 to sn12 copy its chain when they start, so they only sync the last blocks.
# Stopping it never takes a service node offline. It is "slot 0": container master, ports 9100 (P2P) and
# 9101 (RPC, this server only), data in nodes/master/data.

KEEPER = "master"
KEEPER_DATA = NODES / "master" / "data"


def chain_dir(n):
    return KEEPER_DATA if n == 0 else data_dir(n)


def cname(n):
    return KEEPER if n == 0 else name(n)


def label(n):
    return "master" if n == 0 else name(n)


def keeper_state():
    try:
        rc, out = run(["docker", "inspect", "-f", "{{.State.Status}}|{{.Image}}", KEEPER], timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if rc != 0:
        return None
    state, _, img = out.strip().partition("|")
    return {"state": state, "image_id": img}


def keeper_args(p):
    return ["docker", "run", "-d", "--name", KEEPER, "--restart", "unless-stopped", "--network", "host",
            "--log-opt", "max-size=10m", "--log-opt", "max-file=1",
            "-v", f"{KEEPER_DATA}:/data", p["server"]["image"], "--data-dir=/data",
            "--p2p-bind-ip=0.0.0.0", "--p2p-bind-port=9100", "--rpc-admin=127.0.0.1:9101",
            *[f"--add-priority-node={x['host']}:{SEED_PORT}" for x in SEEDS if x.get("priority")],
            "--log-level=1", "--non-interactive"]


def keeper_info():
    st = keeper_state()
    size = sum((KEEPER_DATA / f).stat().st_size for f in CHAIN_FILES if (KEEPER_DATA / f).is_file())
    if not st and not size:
        return None
    out = {"state": st["state"] if st else "none", "size": size, "height": None, "target": None,
           "image_current": bool(st) and bool(image_id(load_cfg()["server"]["image"])) and st["image_id"] == image_id(load_cfg()["server"]["image"])}
    if st and st["state"] == "running":
        try:
            r = rpc(0, "get_info", timeout=4)
            tgt = int(r.get("target_height") or 0)
            if tgt:
                master_top["target"] = max(tgt, master_top.get("target", 0)) if master_top.get("target", 0) - tgt < 1000 else tgt
            out["height"] = r.get("height")
            out["target"] = max(tgt, master_top.get("target", 0)) or None    # None: master does not know the network height yet
            out["top_hash"], out["peers"] = r.get("top_block_hash", ""), int(r.get("outgoing_connections_count", 0) or 0) + int(r.get("incoming_connections_count", 0) or 0)
            out["top_age"] = top_age(0, out["height"])
            out["synced"], out["sync_why"] = judge_sync(out["height"], out["target"], out["peers"], out["top_age"])
            last_seen[0] = {"height": out["height"], "target_height": out["target"], "t": time.time()}
        except Exception:
            if 0 in last_seen:
                out["last_height"], out["last_target"] = last_seen[0]["height"], last_seen[0]["target_height"]
                out["last_age"] = int(time.time() - last_seen[0]["t"])
    return out


def master_ready():
    """New nodes may only start once master is synced, so nodes never sync the chain themselves (that pins the CPU).
    Synced: running, connected to peers, and within 2 blocks of the network height. Returns (ready, reason)."""
    st = keeper_state()
    if not st:
        return False, "Master is not set up. Start it in Set up > Master and let it sync first."
    if st["state"] != "running":
        return False, "Master is stopped. Start it in Set up > Master and let it sync first."
    try:
        r = rpc(0, "get_info", timeout=8)
    except Exception:
        last = last_seen.get(0)
        if last and last.get("height") and last.get("target_height"):
            h, t = last["height"], last["target_height"]
            if h < t - 2:
                return False, (f"Master is still syncing ({h * 100 // t}%, height {h:,} of {t:,}). New nodes copy master's chain, "
                               f"so they can start once it is synced. Watch it in Set up > Master.")
        return False, "Master is busy and did not answer. Try again in a minute."
    h = int(r.get("height") or 0)
    tgt = int(r.get("target_height") or 0)
    seen = max(tgt, master_top.get("target", 0))
    if tgt:
        master_top["target"] = tgt
    peers = int(r.get("outgoing_connections_count") or 0) + int(r.get("incoming_connections_count") or 0)
    if not peers:
        return False, "Master has no peers yet, so it cannot tell whether it is synced. Wait a minute."
    if seen and h < seen - 2:
        return False, (f"Master is still syncing ({h * 100 // seen}%, height {h:,} of {seen:,}). New nodes copy master's chain, so they can "
                       f"start once it is synced. Watch it in Set up > Master.")
    ok, why = judge_sync(h, seen, peers, top_age(0, h))
    if not ok:
        return False, (f"Master is still syncing (height {h:,}, {why}). New nodes copy master's chain, so they can "
                       f"start once it is synced. Watch it in Set up > Master.")
    return True, f"Master is synced at height {h:,}."


master_top = {}
_mr_cache = {"t": 0.0, "v": [False, ""]}


def master_ready_cached():
    if time.time() - _mr_cache["t"] > 10:
        _mr_cache.update(t=time.time(), v=list(master_ready()))
    return _mr_cache["v"]


def stop_for_copy(job, n):
    """Stop a node or master while its chain is read. Returns True when it was running (start it again after)."""
    if n == 0:
        st = keeper_state()
        running = bool(st) and st["state"] == "running"
    else:
        running = (docker_states() or {}).get(name(n), {}).get("state") == "running"
    if running:
        job.say(f"Stopping {label(n)} while its chain is read, so the copy is not damaged. It starts again right after.")
        if job.cmd(["docker", "stop", "-t", "120", cname(n)], timeout=200) != 0:
            raise UserError(f"Could not stop {label(n)}.")
    return running


def start_after_copy(job, n, was_running):
    if was_running:
        job.cmd(["docker", "start", cname(n)], timeout=120)
        job.say(f"{label(n).capitalize()} started again.")


def act_keeper_start(job, p):
    if not image_present(p["server"]["image"]):
        raise UserError("Download the node image first (Settings > Node image).")
    KEEPER_DATA.mkdir(parents=True, exist_ok=True)
    st = keeper_state()
    if st and st["state"] == "running":
        job.say("Master is already running.")
        return True
    if st and st["image_id"] != image_id(p["server"]["image"]):
        job.say("Re-creating master on the current node image.")
        job.cmd(["docker", "rm", "-f", KEEPER])
        st = None
    if st:
        ok = job.cmd(["docker", "start", KEEPER]) == 0
    else:
        ok = job.cmd(keeper_args(p), timeout=900) == 0
    if ok:
        have = (KEEPER_DATA / "lmdb" / "data.mdb").is_file()
        job.say("Master is running. It keeps syncing and stays up to date." + ("" if have else " It starts from zero; upload a blockchain to skip that."))
    return ok


def act_keeper_stop(job, p):
    if not keeper_state():
        raise UserError("There is no master.")
    return job.cmd(["docker", "stop", "-t", "120", KEEPER], timeout=200) == 0


def act_keeper_remove(job, p):
    if keeper_state():
        job.cmd(["docker", "rm", "-f", KEEPER], timeout=120)
    if KEEPER_DATA.exists():
        shutil.rmtree(KEEPER_DATA)
    job.say("Master and its data are removed.")
    return True


def extract_chain(job, tar_path, members, dest):
    """Put a chain .tar into a data folder (replacing the chain that is there)."""
    dest.mkdir(parents=True, exist_ok=True)
    for f in CHAIN_FILES:
        (dest / f).unlink(missing_ok=True)
    (dest / "lmdb" / "lock.mdb").unlink(missing_ok=True)
    (dest / "lmdb").mkdir(exist_ok=True)
    with tarfile.open(tar_path, "r:") as tar:
        for m in tar:
            nm = m.name[2:] if m.name.startswith("./") else m.name
            if nm not in members:
                continue
            tmp = dest / (nm + ".part")
            with tar.extractfile(m) as src, open(tmp, "wb") as out:
                shutil.copyfileobj(_Counting(src, job, m.size, nm), out, 8 * 1024 * 1024)
            tmp.rename(dest / nm)


def copy_chain_dir(job, src, dest):
    """Copy the chain files of one data folder into another (replacing the chain that is there)."""
    dest.mkdir(parents=True, exist_ok=True)
    for f in CHAIN_FILES:
        (dest / f).unlink(missing_ok=True)
    (dest / "lmdb" / "lock.mdb").unlink(missing_ok=True)
    (dest / "lmdb").mkdir(exist_ok=True)
    for f in CHAIN_FILES:
        if not (src / f).is_file():
            continue
        tmp = dest / (f + ".part")
        with open(src / f, "rb") as a, open(tmp, "wb") as b:
            shutil.copyfileobj(_Counting(a, job, (src / f).stat().st_size, f), b, 8 * 1024 * 1024)
        tmp.rename(dest / f)


def act_keeper_load(job, p, fname):
    """Put an uploaded chain file into master and start it. The file is deleted afterwards to save disk."""
    if not CHAIN_NAME.fullmatch(fname) or not (CHAINS / fname).is_file():
        raise UserError("Pick a blockchain file from the list.")
    path = CHAINS / fname
    members, meta = chain_members(path)
    need = sum(m.size for m in members.values())
    old = sum((KEEPER_DATA / f).stat().st_size for f in CHAIN_FILES if (KEEPER_DATA / f).is_file())
    free = shutil.disk_usage(ROOT).free + old
    if free < need + 2 * GB:
        raise UserError(f"Not enough free disk: needs {need / GB:.1f} GiB, {free / GB:.1f} GiB free.")
    st = keeper_state()
    if st and st["state"] == "running":
        job.say("Stopping master to replace it.")
        if job.cmd(["docker", "stop", "-t", "120", KEEPER], timeout=200) != 0:
            return False
    try:
        extract_chain(job, path, members, KEEPER_DATA)
    except (OSError, tarfile.TarError) as e:
        job.say(f"Could not load the file: {e}")
        return False
    path.unlink(missing_ok=True)
    path.with_suffix(".json").unlink(missing_ok=True)
    job.say(f"Loaded{f' (height {meta.get('height')})' if meta.get('height') else ''}. The uploaded file is deleted; master holds it now.")
    log_line("actions.log", f"loaded {fname} into master")
    return act_keeper_start(job, p)


# --------------------------------------------------------------------------- reports and alerts
# Two different things:
#   Report: "<Node ID>" then 01..12 with each node's allowed downtime. Shown on demand (Status > Reports) and sent to
#           Telegram every few hours (Status > Reports > Report every).
#   Alert:  a Telegram message only when something is wrong (a node decommissioned or deregistered, restarted by the
#           health check, a backup failed). Sent once when it happens, not with every report.
# Allowed downtime comes from the network itself, not from a website: a synced daemon here (master first, then any
# running node) answers get_service_nodes.

def network_source():
    """A running daemon here that is in sync with the network, or None. Master first."""
    st = docker_states() or {}
    ks = keeper_state()
    cand = ([0] if ks and ks["state"] == "running" else []) + [n for n in SLOTS if st.get(name(n), {}).get("state") == "running"]
    for n in cand:
        try:
            info = rpc(n, "get_info", timeout=5)
        except Exception:
            continue
        h, t = int(info.get("height") or 0), int(info.get("target_height") or 0)
        if h and (not t or h >= t - 5):
            return n
    return None


def network_states(p):
    """{slot: state} for this server's nodes, from the network. state is None for an empty slot (FREE), "missing"
    for keys the network does not know, else the get_service_nodes entry. Raises UserError if nothing can ask."""
    keys = {n: p[name(n)]["pubkey"] or key_pubkey_from_file(n) for n in SLOTS}
    src = network_source()
    if src is None:
        raise UserError("Cannot check: master or a synced node must be running on this server to ask the network.")
    found = {}
    if any(keys.values()):
        try:
            r = rpc(src, "get_service_nodes", {"service_node_pubkeys": [k for k in keys.values() if k],
                    "fields": ["service_node_pubkey", "active", "funded", "earned_downtime_blocks"]}, timeout=30)
        except Exception as e:
            raise UserError(f"{'master' if src == 0 else name(src)} did not answer: {e}")
        found = {e.get("service_node_pubkey"): e for e in r.get("service_node_states", [])}
    return {n: (found.get(k, "missing") if k else None) for n, k in keys.items()}


def report_value(e):
    if e is None:
        return "FREE"
    if e == "missing":
        return "NOT REGISTERED"
    if not e.get("funded"):
        return "AWAITING"
    if e.get("active"):
        return str(int(e.get("earned_downtime_blocks") or 0))
    return f"DOWN ({int(e.get('earned_downtime_blocks') or 0)} blocks to deregistration)"


def act_report(job, p, send):
    head = p["server"]["name"] or socket.gethostname()
    try:
        states = network_states(p)
    except UserError as e:
        if send:
            telegram_send(p, f"{head}\n{e}")
        raise
    report = [head] + [f"{n:02d}: {report_value(states[n])}" for n in SLOTS]
    for line in report:
        job.say(line)
    if send:
        ok, msg = telegram_send(p, "\n".join(report))
        job.say(msg)
    return True


def act_alerts(job, p, send):
    """The alert report: what is wrong right now, and the alerts of the last 24 hours. Preview, or send it to Telegram."""
    head = f"{p['server']['name'] or socket.gethostname()} ALERTS"
    try:
        states = check_network_alerts(p, send=False)
        now = list(net_alerts["problems"])
        info = [f"{name(n)}: not registered on the network yet" for n, e in states.items() if e == "missing" and n not in net_seen]
    except UserError as e:
        now, info = [str(e)], []
    report = [head] + (now or ["No problems right now."]) + info
    recent = recent_alerts()
    report += ["", "Last 24 hours:"] + ([re.sub(r"^(\S{10})T(\d\d:\d\d)\S* ", r"\1 \2 ", x) for x in recent[-10:]] or ["no alerts"])
    for line in report:
        job.say(line)
    if send:
        ok, msg = telegram_send(p, "\n".join(report))
        job.say(msg)
    return True


net_seen = {}   # slot -> "ok" / "down" / "missing", so each problem is alerted once
net_alerts = {"problems": [], "checked": 0}   # what is wrong right now; the header's Alerts button shows the count


def check_network_alerts(p, send=True):
    """Runs every alert_every minutes whether or not Telegram alerts are on: it keeps the header's Alerts button up to
    date. alert() writes each new problem to alerts.log and sends it to Telegram only if alerts are on."""
    try:
        states = network_states(p)
    except UserError as e:
        if not send:
            raise
        return None
    problems = []
    for n, e in states.items():
        was = net_seen.get(n)
        if e is None or (isinstance(e, dict) and not e.get("funded")):
            net_seen.pop(n, None)
            continue
        now = "missing" if e == "missing" else "ok" if e.get("active") else "down"
        if now == "missing" and was not in ("ok", "down", "gone"):
            continue                                           # never registered yet (a new node): not a problem
        if now == "missing":
            now = "gone"
            problems.append(f"{name(n)} is deregistered")
        elif now == "down":
            left = int(e.get("earned_downtime_blocks") or 0)
            problems.append(f"{name(n)} is DECOMMISSIONED: {left} blocks (about {left // 60} h) until deregistration")
        net_seen[n] = now
        if not send:
            continue
        if now == "down" and was != "down":
            alert(problems[-1] + ".")
        elif now == "gone" and was in ("ok", "down"):
            alert(f"{name(n)} is no longer registered on the network (deregistered).")
        elif now == "ok" and was == "down":
            alert(f"{name(n)} is active again.")
    net_alerts.update(problems=problems, checked=time.time())
    return states


def recent_alerts(hours=24):
    """Alerts written to alerts.log in the last hours."""
    f = LOGS / "alerts.log"
    if not f.exists():
        return []
    with open(f, "rb") as fh:
        fh.seek(max(0, f.stat().st_size - 16384))
        lines = fh.read().decode("utf-8", "replace").splitlines()
    since = (datetime.datetime.now() - datetime.timedelta(hours=hours)).isoformat(timespec="seconds")
    return [x for x in lines if x[:19] >= since and re.match(r"\d{4}-\d\d-\d\dT", x)]


# --------------------------------------------------------------------------- scrape
# Status > Scrape reads each node's page on the public explorer. A second opinion next to Reports, which asks the
# network through this server's own daemon. The explorer is often down, so it never raises alerts, and its schedule
# (scrape_minutes) is off by default.

def explorer_downtime(base, pk):
    """Allowed downtime from the explorer's page for one node: (value, error)."""
    try:
        req = urllib.request.Request(f"{base.rstrip('/')}/sn/{pk}", headers={"User-Agent": "xeqm-panel"})
        with urllib.request.urlopen(req, timeout=20) as r:
            page = r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return ("NOT REGISTERED", "") if e.code == 404 else ("", f"explorer answered {e.code}")
    except (OSError, urllib.error.URLError) as e:
        return "", str(getattr(e, "reason", e))
    text = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", page)))
    m = re.search(r"Allowed Downtime\s*:?\s*([0-9][0-9,.]*)", text, re.I)
    if m:
        return m.group(1).replace(",", ""), ""
    if re.search(r"Service Node Lookup\s+Not Registered|Invalid search request", text, re.I):   # a key the explorer does not know
        return "NOT REGISTERED", ""
    return "", "no allowed downtime on the page"


def act_scrape(job, p, send):
    s = p["scrape"]
    free = {int(x) for x in re.findall(r"\d+", s["free_slots"])}
    rows = [(n, p[name(n)]["pubkey"] or key_pubkey_from_file(n)) for n in SLOTS]
    rows += [(len(SLOTS) + 1 + i, k) for i, k in enumerate(re.findall(r"[0-9a-f]{64}", s["extra_pubkeys"]))]   # 13, 14, ...
    ask = [(n, pk) for n, pk in rows if pk and n not in free]
    if not ask:
        raise UserError("No public keys yet. Get them with Public keys, or add other nodes below.")
    job.say(f"Reading {len(ask)} node page{'s' if len(ask) > 1 else ''} on {s['explorer']} ...")
    with concurrent.futures.ThreadPoolExecutor(6) as ex:
        got = dict(zip([n for n, _ in ask], ex.map(lambda x: explorer_downtime(s["explorer"], x[1]), ask)))
    for n, (_, err) in got.items():
        if err:
            log_line("panel.log", f"scrape {n:02d}: {err}")
    head = f"{p['server']['name'] or socket.gethostname()} SCRAPE"
    if all(err for _, err in got.values()):
        log_line("panel.log", f"scrape: explorer down ({next(iter(got.values()))[1]})")
        if send:
            telegram_send(p, f"{head}\nExplorer down")
        raise UserError("Explorer down")
    # Preview scrape shows a piece of each public key to tell the nodes apart. Send scrape shows and sends only the
    # node number and the value: public keys, even shortened, never go to Telegram.
    report, tg = [head], [head]
    for i, (n, pk) in enumerate(rows):
        if i and n > len(SLOTS) and (n - 1) % len(SLOTS) == 0:   # a line before 13, 25, 37, like the old report
            report.append("--------"); tg.append("--------")
        tag = f" {pk[:4]}...{pk[-4:]}" if pk else ""
        if n in free or not pk:
            value = "FREE"
        else:
            value, err = got[n]
            value = value or "no answer"   # the reason goes to panel.log, not into the report
        report.append(f"{n:02d}:{tag} {value}")
        tg.append(f"{n:02d}: {value}")
    for line in tg if send else report:   # Send scrape shows exactly what goes to Telegram
        job.say(line)
    if send:
        ok, msg = telegram_send(p, "\n".join(tg))
        job.say(msg)
    return True


# --------------------------------------------------------------------------- rewards (Tools > Rewards)
# Reads the explorer's front page for the network's service node reward figures. Rewards are shared evenly by the
# active service nodes, so one node earns about (SN rewards in 24 h) / (active nodes) a day. Cached for 5 minutes.
rewards_cache = {"t": 0, "data": None}


def rewards_info():
    if rewards_cache["data"] and time.time() - rewards_cache["t"] < 300:
        return rewards_cache["data"]
    base = load_cfg()["scrape"]["explorer"].rstrip("/")
    try:
        req = urllib.request.Request(base + "/", headers={"User-Agent": "xeqm-panel"})
        with urllib.request.urlopen(req, timeout=20) as r:
            page = r.read().decode("utf-8", "replace")
    except (OSError, urllib.error.URLError) as e:
        log_line("panel.log", f"rewards: explorer down ({getattr(e, 'reason', e)})")
        return {"ok": False, "error": "Explorer down", "explorer": base}
    text = re.sub(r"<script.*?</script>|<style.*?</style>", " ", page, flags=re.S | re.I)
    text = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", text)))

    def num(pattern):
        m = re.search(pattern + r"\s*:?\s*([0-9][0-9,]*(?:\.[0-9]+)?)", text, re.I)
        return float(m.group(1).replace(",", "")) if m else None
    data = {"ok": True, "explorer": base, "t": time.time(),
            "per_block": num(r"SN Reward(?!s)"), "per_day": num(r"SN Rewards \(24h\)"),
            "active": num(r"Active Service Nodes"), "stake": num(r"Staking Requirement"), "height": num(r"Block Height")}
    if not (data["per_day"] and data["active"]):
        return {"ok": False, "error": "The explorer page did not have the reward figures", "explorer": base}
    rewards_cache.update(t=time.time(), data=data)
    return data


# --------------------------------------------------------------------------- server actions

SSH_PUB = re.compile(r"^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(256|384|521)|sk-ssh-ed25519@openssh\.com|sk-ecdsa-sha2-nistp256@openssh\.com) AAAA[A-Za-z0-9+/]{20,}={0,2}( [\x20-\x7e]*)?$")
AUTH_KEYS = Path("/root/.ssh/authorized_keys")


def list_ssh_keys():
    if not AUTH_KEYS.exists():
        return []
    out = []
    for line in AUTH_KEYS.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            parts = line.split()
            kind = next((x for x in parts if x.startswith(("ssh-", "ecdsa-", "sk-"))), "?")
            i = parts.index(kind) if kind in parts else 0
            comment = " ".join(parts[i + 2:]) if len(parts) > i + 2 else ""
            out.append({"type": kind, "comment": comment, "end": parts[i + 1][-12:] if len(parts) > i + 1 else ""})
    return out


def act_add_ssh_key(job, key):
    key = key.strip()
    if "PRIVATE KEY" in key:
        raise UserError("That is a private key. It was not saved. Paste the public key, the file that ends in .pub.")
    if not SSH_PUB.match(key):
        raise UserError("That does not look like an SSH public key.")
    AUTH_KEYS.parent.mkdir(mode=0o700, exist_ok=True)
    os.chmod(AUTH_KEYS.parent, 0o700)
    existing = AUTH_KEYS.read_text() if AUTH_KEYS.exists() else ""
    if key.split()[1] in existing:
        job.say("That key is already there.")
        return True
    with open(AUTH_KEYS, "a") as f:
        if existing and not existing.endswith("\n"):
            f.write("\n")
        f.write(key + "\n")
    os.chmod(AUTH_KEYS, 0o600)
    job.say("Added to /root/.ssh/authorized_keys.")
    return True


def act_disable_password(job):
    if not list_ssh_keys():
        raise UserError("Add an SSH key first and check that you can log in with it.")
    conf = Path("/etc/ssh/sshd_config.d/00-xeqm-no-passwords.conf")
    conf.write_text("PasswordAuthentication no\nKbdInteractiveAuthentication no\n")
    if job.cmd(["sshd", "-t"]) != 0:
        conf.unlink()
        raise UserError("The SSH config test failed, so nothing was changed.")
    job.cmd(["systemctl", "reload", "ssh"])
    job.say("Password login is off. Log in with your SSH key from now on.")
    return True


def server_action(action, params, confirm):
    p = load_cfg()
    if action == "remove_images":
        ids = [x for x in params.get("ids", []) if isinstance(x, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", x)]
        if not ids:
            raise UserError("Choose at least one image.")
        return start_job("remove images", True, act_remove_images, p, ids)
    if action == "images":
        return start_job("images", False, lambda j: j.cmd(["docker", "images"]) == 0)
    if action == "containers":
        return start_job("containers", False, lambda j: j.cmd(["docker", "ps", "-a"]) == 0)
    if action == "stats":
        return start_job("container stats", False, lambda j: j.cmd(["docker", "stats", "--no-stream"], timeout=60) == 0)
    if action == "resources":
        return start_job("server resources", False, lambda j: j.say(resources_text()))
    if action == "pull_image":
        if not p["server"]["image"]:
            raise UserError("Set the node image in Settings first.")
        def pull(job):
            ok = job.cmd(["docker", "pull", p["server"]["image"]], timeout=3600) == 0
            image_cache["t"] = 0
            return ok
        return start_job("download image", True, pull)
    if action == "sr_check":
        return start_job("Session Router release check", False, act_sr_check)
    if action == "sr_update":
        return start_job("update relays", True, act_sr_update, p)
    if action == "upgrade_nodes":
        if confirm != "upgrade":
            raise UserError("Type upgrade to confirm.")
        return start_job("upgrade nodes", True, act_upgrade, p)
    if action == "key_backup":
        return start_job("key backup", True, lambda j: do_key_backup(j, p) is not None or not any(has_keys(n) for n in SLOTS))
    if action == "restore":
        to = int(params.get("to", 0))
        if to not in SLOTS:
            raise UserError("Pick the slot to restore into.")
        if confirm != f"restore {name(to)}":
            raise UserError(f"Type restore {name(to)} to confirm.")
        return start_job(f"restore {name(to)}", True, act_restore, p, str(params.get("stamp", "")), str(params.get("from", "")), to)
    if action == "restore_all":
        if confirm != "restore all":
            raise UserError("Type restore all to confirm.")
        return start_job("restore all", True, act_restore_all, p, str(params.get("stamp", "")))
    if action == "chain_export":
        return start_job("export blockchain of master", True, act_chain_export, p, 0)
    if action == "master_logs":
        mode = str(params.get("mode", ""))
        if mode not in ("stream", "100", "200"):
            raise UserError("Choose stream, 100 or 200.")
        if not keeper_state():
            raise UserError("Master has no container, so it has no logs. Start it in Set up > Master.")
        if mode == "stream":
            return start_job("master logs", False, lambda j: j.cmd(["docker", "logs", "-f", "--tail", "40", KEEPER],
                                                                   timeout=1800, show=False) in (0, -9, 137))
        return start_job(f"master last {mode} logs", False,
                         lambda j: j.cmd(["docker", "logs", "--tail", mode, KEEPER], show=False) == 0)
    if action == "keeper_start":
        return start_job("start master", True, act_keeper_start, p)
    if action == "keeper_seed":
        n = int(params.get("from", 0) or 0)
        if n not in SLOTS:
            raise UserError("Pick the node to copy the chain from.")
        return start_job(f"fill master from {name(n)}", True, act_keeper_seed, p, n)
    if action == "keeper_stop":
        return start_job("stop master", True, act_keeper_stop, p)
    if action == "keeper_remove":
        if confirm != "remove master":
            raise UserError("Type remove master to confirm.")
        return start_job("remove master", True, act_keeper_remove, p)
    if action == "keeper_load":
        return start_job("load master", True, act_keeper_load, p, str(params.get("name", "")))
    if action == "report":
        return start_job("report", False, act_report, p, bool(params.get("send")))
    if action == "scrape":
        return start_job("scrape", False, act_scrape, p, bool(params.get("send")))
    if action == "alerts":
        return start_job("alerts", False, act_alerts, p, bool(params.get("send")))
    if action == "add_ssh_key":
        return start_job("add SSH key", True, act_add_ssh_key, str(params.get("key", "")))
    if action == "disable_password":
        if confirm != "disable-password":
            raise UserError("Type disable-password to confirm.")
        return start_job("disable password login", True, act_disable_password)
    if action == "ssl_issue":
        staging = bool(params.get("staging"))
        if not staging and confirm != "get certificate":
            raise UserError("Type get certificate to confirm.")
        return start_job("SSL test certificate" if staging else "SSL certificate", True, act_ssl_issue, p, staging)
    if action == "ssl_autorenew":
        on = bool(params.get("on"))
        if not on and confirm != "stop renewal":
            raise UserError("Type stop renewal to confirm.")
        return start_job("SSL auto renewal " + ("on" if on else "off"), True, act_ssl_autorenew, p, on)
    if action == "ssl_selfsigned":
        if confirm != "self-signed":
            raise UserError("Type self-signed to confirm.")
        return start_job("self-signed certificate", True, act_ssl_selfsigned, p)
    if action == "session_router":
        return start_job("Session Router " + ("on" if params.get("on") else "off"), True, act_session_router, p, bool(params.get("on")))
    if action == "update_panel":
        if confirm != "update":
            raise UserError("Type update to confirm.")
        return start_job("update the panel", True, act_update_panel)
    if action == "test_telegram":
        def t(job):
            ok, msg = telegram_send(p, f"Test from {p['server']['name'] or socket.gethostname()}")
            job.say(msg)
            return ok
        return start_job("test Telegram", False, t)
    if action == "help":
        return start_job("help", False, lambda j: j.say(HELP_TEXT))
    raise UserError("Unknown action.")


HELP_TEXT = """XEQM Node Panel

Slots     sn01 to sn12. Node n uses ports P2P 9100+10n, admin RPC 9101+10n (this server only), quorumnet 9102+10n.
Data      /root/xeqm-node-panel/nodes/snNN/data   (key_ed25519 and key_bls are the node's identity)
Config    /root/xeqm-node-panel/xeqm.cfg (edit in Server > Settings)
Backups   /root/xeqm-node-panel/backups/keys/<time>/snNN
          Export keys and the blockchain in Server > Export backup. Bring them back in Set up > Import backup.
Logs      /root/xeqm-node-panel/logs/

Update    cd /root/xeqm-node-panel && git pull && ./init.sh
Login     /root/xeqm-node-panel/panel-login.txt (forgot it? sudo ./init.sh --new-login gives a new setup code)

Never run the same keys on two servers at once."""


# --------------------------------------------------------------------------- status

image_cache = {"t": 0, "image": "", "ok": False, "id": ""}


def image_id(image):
    """Local image ID of the configured image, or '' if it is not downloaded."""
    image_present(image)
    return image_cache["id"]


finished_at = {}   # container name -> when it last stopped (unix time), from docker inspect


def container_image_ids():
    """Container name -> image ID it runs. Also records when each container last stopped."""
    names = [name(n) for n in SLOTS]
    try:
        r = subprocess.run(["docker", "inspect", "--format", "{{.Name}} {{.Image}} {{.State.FinishedAt}}"] + names,
                           capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return {}
    out = {}
    for line in r.stdout.splitlines():
        parts = line.split()
        if len(parts) == 3:
            nm = parts[0].lstrip("/")
            out[nm] = parts[1]
            try:
                t = datetime.datetime.fromisoformat(parts[2][:19]).replace(tzinfo=datetime.timezone.utc).timestamp()
                finished_at[nm] = t if t > 946684800 else None   # Docker reports year 0001 when it never stopped
            except ValueError:
                finished_at[nm] = None
    return out


# --------------------------------------------------------------------------- image manager (Server > Images)
# Lists every Docker image with why it is kept. An image is protected, and cannot be removed here, if any container
# uses it (running or stopped: nodes, master, relays, anything else), if it is the node image in Settings (it may be
# downloaded for an upgrade that has not run yet), or if it is the Session Router relays' base image.

def images_overview():
    p = load_cfg()
    rc, out = run(["docker", "images", "--no-trunc", "--format", "{{.ID}}|{{.Repository}}|{{.Tag}}|{{.CreatedSince}}"], timeout=30)
    if rc != 0:
        raise UserError("Docker did not answer: " + out.strip()[:200])
    imgs = {}
    for line in out.splitlines():
        iid, repo, tag, created = (line.split("|") + ["", "", "", ""])[:4]
        x = imgs.setdefault(iid, {"id": iid, "tags": [], "created": created})
        if repo != "<none>":
            x["tags"].append(f"{repo}:{tag}" if tag != "<none>" else repo)
    if imgs:
        rc, out = run(["docker", "image", "inspect", "--format", "{{.Id}}|{{.Size}}|{{.Created}}"] + list(imgs), timeout=30)
        for line in out.splitlines():
            iid, size, made = (line.split("|") + ["", "", ""])[:3]
            if iid in imgs:
                imgs[iid].update(size=int(size or 0), made=made[:19])
    users = {}
    rc, ids = run(["docker", "ps", "-aq"], timeout=20)
    if rc == 0 and ids.split():
        rc, out = run(["docker", "inspect", "--format", "{{.Name}}|{{.Image}}|{{.State.Status}}"] + ids.split(), timeout=30)
        for line in out.splitlines():
            nm, iid, state = (line.split("|") + ["", "", ""])[:3]
            users.setdefault(iid, []).append({"name": nm.lstrip("/"), "state": state})
    settings_id = image_id(p["server"]["image"])
    rc, out = run(["docker", "image", "inspect", "--format", "{{.Id}}", SR_BASE], timeout=20)
    relay_id = out.strip() if rc == 0 else ""
    for iid, x in imgs.items():
        why = []
        if users.get(iid):
            why.append("in use by " + ", ".join(sorted(u["name"] for u in users[iid])))
        if iid == settings_id:
            why.append("node image in Settings")
        if iid == relay_id:
            why.append("Session Router relay base")
        x.update(used_by=users.get(iid, []), keep=why, removable=not why)
    out = sorted(imgs.values(), key=lambda x: (x["removable"], x.get("made", "")), reverse=False)
    return {"images": out, "settings_image": p["server"]["image"], "relay_base": SR_BASE,
            "unused_size": sum(x.get("size", 0) for x in out if x["removable"])}


def act_remove_images(job, p, ids):
    """Removes the chosen images, checking again right before that each one is still unused and unprotected."""
    now = {x["id"]: x for x in images_overview()["images"]}
    freed, failed = 0, 0
    for iid in ids:
        x = now.get(iid)
        label = ", ".join(x["tags"]) if x and x["tags"] else iid.replace("sha256:", "")[:12] + " (no name)"
        if not x:
            job.say(f"{label}: already gone.")
            continue
        if not x["removable"]:
            job.say(f"{label}: kept ({'; '.join(x['keep'])}).")
            continue
        for t in x["tags"][1:]:                               # an image with several names: drop the extra names first
            run(["docker", "rmi", t], timeout=120)
        if job.cmd(["docker", "rmi", x["tags"][0] if x["tags"] else iid], timeout=300) == 0:
            freed += x.get("size", 0)
            job.say(f"Removed {label}.")
        else:
            failed += 1
    image_cache["t"] = 0
    job.say(f"Freed about {freed / 1024 ** 3:.2f} GiB." if freed else "Nothing was removed.")
    log_line("actions.log", f"removed images, freed {freed} bytes")
    return failed == 0


def stopped_for(n):
    """Seconds since a stopped node stopped, or None if not known."""
    t = finished_at.get(name(n))
    return int(time.time() - t) if t else None


def lmdb_size(d):
    f = d / "lmdb" / "data.mdb"
    return f.stat().st_size if f.is_file() else 0


def own_chain_ok(n):
    """A slot whose own chain is at least as big as master's does not need master to start."""
    m = lmdb_size(KEEPER_DATA)
    return m > 0 and lmdb_size(data_dir(n)) >= m


def image_present(image):
    if image_cache["image"] == image and time.time() - image_cache["t"] < 60:
        return image_cache["ok"]
    try:
        rc, out = run(["docker", "image", "inspect", "--format", "{{.Id}}", image], timeout=15)
        ok = rc == 0
    except (OSError, subprocess.TimeoutExpired):
        ok, out = False, ""
    image_cache.update(t=time.time(), image=image, ok=ok, id=out.strip() if ok else "")
    return ok


def log_active(n, seconds):
    """True if the node wrote to its log in the last few seconds: it is alive, maybe too busy to answer RPC."""
    try:
        r = subprocess.run(["docker", "logs", "--since", f"{seconds}s", "--tail", "1", name(n)], capture_output=True, text=True, timeout=15)
        return bool((r.stdout + r.stderr).strip())
    except (OSError, subprocess.TimeoutExpired):
        return False


# A node is synced when it has peers, is within 2 blocks of the height its peers report, and its newest block is
# recent. Blocks come about once a minute, so a newest block over an hour old means it is still behind, even when
# it does not know the network height yet (a node that just started reports no target and height 1).
TOP_STALE = 3600


def top_age(n, h):
    """Seconds since the node's newest block was made, or None when it cannot tell (busy, or no blocks yet)."""
    if not h:
        return None
    try:
        hd = rpc(n, "get_block_header_by_height", {"height": int(h) - 1}, timeout=4)["block_header"]
        return max(0, int(time.time() - int(hd["timestamp"])))
    except Exception:
        return None


def judge_sync(h, target, peers, age):
    """(synced, short reason when not)."""
    h, target = int(h or 0), int(target or 0)
    if not peers:
        return False, "no peers"
    if target and h < target - 2:
        return False, f"{h * 100 // target}%"
    if age is None:
        return False, "newest block time not known yet"
    if age > TOP_STALE:
        return False, f"newest block is {age // 86400} days old" if age >= 172800 else f"newest block is {age // 3600} h old" if age >= 7200 else f"newest block is {age // 60} min old"
    return True, ""


def node_info(n, timeout=4):
    try:
        r = rpc(n, "get_info", timeout=timeout)
        peers = int(r.get("incoming_connections_count", 0) or 0) + int(r.get("outgoing_connections_count", 0) or 0)
        age = top_age(n, r.get("height"))
        synced, why = judge_sync(r.get("height"), r.get("target_height"), peers, age)
        srp = int(r.get("last_session_router_ping") or 0)
        return {"rpc": True, "height": r.get("height"), "target_height": r.get("target_height"), "status_line": r.get("status_line", ""),
                "top_hash": r.get("top_block_hash", ""), "top_age": age, "synced": synced, "sync_why": why, "peers": peers,
                "sr_ping": int(time.time() - srp) if srp else None}
    except Exception:
        return {"rpc": False, "busy": log_active(n, 60)}


last_seen = {}


def status():
    p = load_cfg()
    st = docker_states()
    slots = []
    running = [n for n in SLOTS if st and st.get(name(n), {}).get("state") == "running"]
    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as ex:
        infos = dict(zip(running, ex.map(node_info, running)))
    # Remember the last height each node reported, to show while it is too busy to answer.
    for n, i in infos.items():
        if i.get("rpc"):
            last_seen[n] = {"height": i["height"], "target_height": i["target_height"], "time": time.time()}
        elif n in last_seen:
            i.update(last_height=last_seen[n]["height"], last_target=last_seen[n]["target_height"],
                     last_age=int(time.time() - last_seen[n]["time"]))
    want = image_id(p["server"]["image"]) if st is not None else ""
    ids = container_image_ids() if st else {}
    for n in SLOTS:
        c = (st or {}).get(name(n))
        s = {"n": n, "name": name(n), "ports": ports(n), "container": c["state"] if c else "none",
             "keys": has_keys(n), "data": has_data(n), "pubkey": p[name(n)]["pubkey"] or key_pubkey_from_file(n),
             "registration": p[name(n)]["registration"], "note": p[name(n)]["note"], "register_cmd": bool(p[name(n)]["register_cmd"])}
        s["restored"] = p[name(n)]["restored"] == "yes"
        s["chain_ok"] = own_chain_ok(n)
        rel = (st or {}).get(sr_name(n))
        s["sr"] = rel["state"] if rel else "none"
        if c:
            s["image"] = c["image"]
            s["image_current"] = bool(want) and ids.get(name(n)) == want
            if c["state"] != "running":
                s["stopped_for"] = stopped_for(n)
        s.update(infos.get(n, {}))
        slots.append(s)
    srv = p["server"]
    return {
        "server": {"name": srv["name"], "wallet_id": srv["wallet_id"], "public_ip": srv["public_ip"], "image": srv["image"],
                   "hostname": socket.gethostname()},
        "ready": {"docker": st is not None, "image": bool(srv["image"]) and image_present(srv["image"]),
                  "wallet": bool(srv["wallet_id"]), "name": bool(srv["name"]), "ip": bool(srv["public_ip"]),
                  "telegram": bool(p["telegram"]["token"] and p["telegram"]["chat_id"])},
        "slots": slots,
        "keeper": keeper_info(),
        "session_router": sr_status(srv),
        "panel": {k: PANEL[k] for k in ("version", "app_name", "built_by", "source_url", "developer_session_id", "developer_address", "tip")},
        "login_user": login_record()["user"],
        "alerts": {"now": len(net_alerts["problems"]), "recent": len(recent_alerts()), "checked": net_alerts["checked"]},
        "master_ready": master_ready_cached(),
        "busy": rj.title if (rj := running_job()) else "",
        "busy_id": rj.id if rj else "",
    }


# --------------------------------------------------------------------------- app keys (Android app)
# The XEQM Panel Android app reads this server's status with an app key, made in Server > App access. An app key can
# only read GET /api/app/summary: no actions, no settings, no keys, no backups. Only a hash of each key is kept, in
# app-keys.json; the key itself is shown once, as a QR code. A wrong key counts toward the login lockout and goes to
# the auth log like a wrong password, so fail2ban blocks anyone guessing.

APP_KEYS_FILE = ROOT / "app-keys.json"
APP_KEY_MAX = 20
APP_KEY_NAME = re.compile(r"[A-Za-z0-9 ._'-]{1,40}")
APP_API = 1
app_keys_lock = threading.Lock()
app_key_seen = {}   # key id -> (time, ip) of the last use; written to the file at most every 5 minutes


def load_app_keys():
    try:
        keys = json.loads(APP_KEYS_FILE.read_text())
        return [k for k in keys if isinstance(k, dict) and {"id", "name", "hash"} <= k.keys()]
    except (OSError, ValueError):
        return []


def save_app_keys(keys):
    old = os.umask(0o077)
    try:
        tmp = APP_KEYS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(keys, indent=2))
        os.chmod(tmp, 0o600)
        tmp.replace(APP_KEYS_FILE)
    finally:
        os.umask(old)


def app_key_list():
    with app_keys_lock:
        keys = load_app_keys()
    out = []
    for k in keys:
        seen = app_key_seen.get(k["id"])
        out.append({"id": k["id"], "name": k["name"], "created": k.get("created", 0),
                    "last_used": seen[0] if seen else k.get("last_used", 0), "last_ip": seen[1] if seen else k.get("last_ip", "")})
    return out


def served_cert_pin():
    """SHA-256 of the certificate Apache serves, base64url. The app trusts exactly this certificate when the phone does
    not trust it on its own (the self-signed one a new install has). Empty when it cannot be read."""
    try:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        with socket.create_connection(("127.0.0.1", 443), timeout=5) as sock, ctx.wrap_socket(sock) as tls:
            der = tls.getpeercert(binary_form=True)
        return base64.urlsafe_b64encode(hashlib.sha256(der).digest()).rstrip(b"=").decode()
    except (OSError, ssl.SSLError, ValueError):
        return ""


def app_key_create(key_name, host):
    """Make a new app key. Returns the pairing link and its QR code: the only time the key is shown."""
    key_name = " ".join(str(key_name).split())
    if not APP_KEY_NAME.fullmatch(key_name):
        raise UserError("Give the key a name of 1 to 40 letters, numbers, spaces or . _ ' -, like My phone.")
    p = load_cfg()
    host = host if re.fullmatch(r"[A-Za-z0-9.\-]{1,253}(:\d{1,5})?|\[[0-9A-Fa-f:.]{2,45}\](:\d{1,5})?", host or "") else ""
    host = host or p["server"]["public_ip"]
    if not host:
        raise UserError("Set the public IP in Settings first.")
    token = "xqa_" + secrets.token_urlsafe(32)
    with app_keys_lock:
        keys = load_app_keys()
        if len(keys) >= APP_KEY_MAX:
            raise UserError(f"There are already {APP_KEY_MAX} app keys. Revoke one you no longer use first.")
        if any(k["name"].lower() == key_name.lower() for k in keys):
            raise UserError(f"There is already a key named {key_name}. Pick another name.")
        kid = secrets.token_hex(4)
        keys.append({"id": kid, "name": key_name, "hash": _hash(token), "created": int(time.time())})
        save_app_keys(keys)
    log_line("actions.log", f"app key made: {key_name} ({kid})")
    server_name = p["server"]["name"] or socket.gethostname()
    link = "xeqmpanel://pair?" + urllib.parse.urlencode({"u": f"https://{host}", "k": token, "f": served_cert_pin(), "n": server_name}, quote_via=urllib.parse.quote)
    return {"id": kid, "name": key_name, "link": link, "qr": qr.svg(link), "url": f"https://{host}"}


def app_key_revoke(kid):
    with app_keys_lock:
        keys = load_app_keys()
        gone = [k for k in keys if k["id"] == kid]
        if not gone:
            raise UserError("That app key was not found.")
        save_app_keys([k for k in keys if k["id"] != kid])
        app_key_seen.pop(kid, None)
    log_line("actions.log", f"app key revoked: {gone[0]['name']} ({kid})")
    return {"ok": True}


def app_key_check(ip, header):
    """The app key from an Authorization: Bearer header, checked under the login lockout. Raises UserError."""
    token = header[7:].strip() if header[:7].lower() == "bearer " else ""
    found = {}

    def check():
        if not token.startswith("xqa_") or len(token) > 100:
            return False
        h = _hash(token)
        with app_keys_lock:
            for k in load_app_keys():
                if hmac.compare_digest(k["hash"], h):
                    found.update(k)
                    return True
        return False
    try:
        guarded(ip, check)
    except UserError as e:
        raise UserError("Too many tries. Wait a minute, then try again." if "Too many" in str(e) else "Wrong or revoked app key.")
    now = time.time()
    last = app_key_seen.get(found["id"])
    app_key_seen[found["id"]] = (int(now), ip)
    if not last or now - last[0] > 300 or last[1] != ip:
        with app_keys_lock:
            keys = load_app_keys()
            for k in keys:
                if k["id"] == found["id"]:
                    k["last_used"], k["last_ip"] = int(now), ip
            save_app_keys(keys)
    return found


app_cache = {"t": 0, "data": None}
app_net = {"t": 0, "states": None, "error": ""}
app_lock = threading.Lock()
HEX_RUN = re.compile(r"[0-9a-fA-F]{8,}…?")


def app_network_states(p):
    """network_states(), kept for a minute: the network data changes once per block (2 minutes)."""
    if time.time() - app_net["t"] > 60:
        try:
            app_net.update(states=network_states(p), error="")
        except UserError as e:
            app_net.update(states=None, error=str(e))
        app_net["t"] = time.time()
    return app_net["states"], app_net["error"]


def refresh_rewards_later():
    if time.time() - rewards_cache["t"] > 300 and not rewards_cache.get("busy"):
        rewards_cache["busy"] = True

        def go():
            try:
                if not rewards_info().get("ok"):
                    rewards_cache["t"] = time.time()   # explorer down: try again in 5 minutes, not on every call
            finally:
                rewards_cache["busy"] = False
        threading.Thread(target=go, daemon=True).start()


def app_summary():
    """What the Android app shows. Nothing secret: no keys (not even shortened), no wallet, no settings."""
    with app_lock:
        if app_cache["data"] and time.time() - app_cache["t"] < 10:
            return app_cache["data"]
        p = load_cfg()
        s = status()
        states, net_error = app_network_states(p)
        nodes = []
        for x in s["slots"]:
            e = states.get(x["n"]) if states is not None else "unknown"
            if e == "unknown":
                network = "UNKNOWN"
            elif e is None:
                network = "FREE"
            elif e == "missing":
                network = "NOT_REGISTERED"
            elif not e.get("funded"):
                network = "AWAITING"
            else:
                network = "ACTIVE" if e.get("active") else "DOWN"
            nodes.append({
                "n": x["n"], "name": x["name"], "container": x["container"], "has_keys": x["keys"],
                "answering": bool(x.get("rpc")), "synced": bool(x.get("synced")), "sync_note": x.get("sync_why", ""),
                "height": x.get("height") or x.get("last_height"), "target": x.get("target_height") or x.get("last_target"),
                "peers": x.get("peers"), "network": network,
                "downtime_blocks": int(e.get("earned_downtime_blocks") or 0) if isinstance(e, dict) else None,
                "session_router": x["sr"]})
        k = s["keeper"]
        master = None if not k else {
            "container": k["state"], "height": k.get("height") or k.get("last_height"),
            "target": k.get("target") or k.get("last_target"), "synced": bool(k.get("synced")), "peers": k.get("peers")}
        refresh_rewards_later()
        rw = rewards_cache["data"]
        rewards = None if not rw else {
            "per_block": rw.get("per_block"), "per_day": rw.get("per_day"), "active_nodes": rw.get("active"),
            "per_node_day": round(rw["per_day"] / rw["active"], 2) if rw.get("per_day") and rw.get("active") else None}
        scrub = lambda t: HEX_RUN.sub("…", t)
        data = {
            "api": APP_API, "time": int(time.time()),
            "server": {"name": p["server"]["name"] or socket.gethostname(), "version": PANEL["version"]},
            "busy": s["busy"],
            "master": master, "nodes": nodes,
            "network": {"ok": states is not None, "error": net_error},
            "alerts": {"now": [scrub(x) for x in net_alerts["problems"]],
                       "recent": [scrub(x) for x in recent_alerts()[-20:]], "checked": int(net_alerts["checked"])},
            "rewards": rewards}
        app_cache.update(t=time.time(), data=data)
        return data


# --------------------------------------------------------------------------- SSL certificate
# The panel starts with a self-signed certificate (browsers warn once). Server > SSL certificate swaps in a free,
# trusted Let's Encrypt certificate for the bare IP address: no domain name needed. Let's Encrypt only issues 6-day
# certificates for IP addresses, so the Certbot snap renews it on its own timer and reloads Apache after each renewal.
# Let's Encrypt allows 5 certificates a week for the same IP: "Test first" uses its staging server, which does not count.

SITE_CONF = Path("/etc/apache2/sites-available/xeqm-panel.conf")
SELF_CERT, SELF_KEY = Path("/etc/ssl/xeqm-panel/cert.pem"), Path("/etc/ssl/xeqm-panel/key.pem")
LE_NAME = "xeqm-panel"
LE_LIVE = Path("/etc/letsencrypt/live") / LE_NAME
LE_RENEWAL = Path("/etc/letsencrypt/renewal") / f"{LE_NAME}.conf"
LE_MARK = Path("/etc/ssl/xeqm-panel/use-letsencrypt")
ACME_ROOT = Path("/var/www/xeqm-acme")
CERTBOT = "/snap/bin/certbot"
CERTBOT_MIN = (5, 4)


def certbot_version():
    try:
        rc, out = run([CERTBOT, "--version"], timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", out) if rc == 0 else None
    return tuple(int(x) for x in m.groups() if x is not None) if m else None


def cert_info(path):
    """Issuer, end date and the IP addresses of a certificate file, or None."""
    try:
        rc, out = run(["openssl", "x509", "-in", str(path), "-noout", "-issuer", "-enddate", "-ext", "subjectAltName"], timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if rc != 0:
        return None
    issuer = re.search(r"issuer=(.*)", out)
    end = re.search(r"notAfter=(.*)", out)
    try:
        ends = datetime.datetime.strptime(end.group(1).strip(), "%b %d %H:%M:%S %Y %Z").replace(tzinfo=datetime.timezone.utc) if end else None
    except ValueError:
        ends = None
    return {"issuer": issuer.group(1).strip() if issuer else "", "ends": ends.isoformat() if ends else "",
            "left": int((ends - datetime.datetime.now(datetime.timezone.utc)).total_seconds()) if ends else None,
            "ips": re.findall(r"IP Address:([0-9a-fA-F.:]+)", out)}


def apache_cert_files():
    try:
        t = SITE_CONF.read_text()
    except OSError:
        return "", ""
    c = re.search(r"^\s*SSLCertificateFile\s+(\S+)", t, re.M)
    k = re.search(r"^\s*SSLCertificateKeyFile\s+(\S+)", t, re.M)
    return (c.group(1) if c else ""), (k.group(1) if k else "")


# --------------------------------------------------------------------------- Session Router
# Session Router (XEQM's build of the Lokinet onion-routing network) runs as one relay per service node, in its own
# container next to the node. The relay reads the node's service node keys over the node's local control socket,
# announces itself under the node's identity, and pings the node; the node reports the relay's version in its uptime
# proofs. XEQM mainnet does not require it yet (HAVE_SESSION_ROUTER = false in xeqm-core): stake, rewards and uptime do
# not depend on it. XEQM Labs plan to require it at HF23.
# The relay is XEQM Labs' released package, pinned by sha256, run in a plain Ubuntu container. Each relay gets its own
# UDP port (1190 + slot) and its own TUN device inside its own container network.

SR_TAG = PANEL["session_router"]["tag"]
SR_SHA256 = PANEL["session_router"]["sha256_amd64"]   # linux-amd64 package of SR_TAG
SR_URL = PANEL["session_router"]["url"].format(tag=SR_TAG)
SR_DIR = ROOT / "relay"
SR_PKG = SR_DIR / SR_TAG
SR_BASE = PANEL["session_router"]["base_image"]
SR_SOCKET = "ipc:///data/oxend.sock"
SR_FRESH = 600    # a node that heard from its relay within this many seconds counts as connected


def sr_name(n):
    return f"{name(n)}-sr"


def sr_port(n):
    return 1190 + n


def sr_ready():
    return (SR_PKG / "bin" / "session-router").exists() and (SR_PKG / "bootstrap.signed").exists()


def sr_has_socket_flag(names):
    """Which of these node containers were created with the control socket the relay needs."""
    if not names:
        return set()
    try:
        rc, out = run(["docker", "inspect", "-f", "{{.Name}} {{json .Args}}", *names], timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return set()
    return {l.split(" ", 1)[0].lstrip("/") for l in out.splitlines() if "--lmq-local-control=" in l}


# Session Router versions. The panel runs the release pinned in panel.json (tag and checksum); a new one comes with a
# panel update. Each relay runs the package folder it was started with, so after an update the relays move to the new
# version with Update relays (Tools > Updates > Session Router). Once a day the panel asks GitHub whether a newer
# release exists, only to tell you: it never installs a release that is not pinned.
SR_RELEASE_FILE = SR_DIR / "release.json"
sr_ver_cache = {"t": 0, "v": {}}
sr_missing_told = set()


def tag_ver(tag):
    m = re.search(r"v?(\d+)\.(\d+)\.(\d+)", tag or "")
    return tuple(int(x) for x in m.groups()) if m else ()


def sr_short(tag):
    return (tag or "").replace("sidecar-", "")


def sr_versions(fresh=False):
    """{slot: tag} for each relay container: the package folder it mounts at /opt/sr. Cached 30 s."""
    if not fresh and time.time() - sr_ver_cache["t"] < 30:
        return sr_ver_cache["v"]
    st = docker_states() or {}
    names = [sr_name(n) for n in SLOTS if st.get(sr_name(n))]
    out, v = "", {}
    if names:
        try:
            _, out = run(["docker", "inspect", "-f",
                          '{{.Name}} {{range .Mounts}}{{if eq .Destination "/opt/sr"}}{{.Source}}{{end}}{{end}}', *names], timeout=30)
        except (OSError, subprocess.TimeoutExpired):
            pass
    for line in out.splitlines():
        nm, _, src = line.strip().partition(" ")
        m = re.fullmatch(r"/?sn(\d\d)-sr", nm)
        if m and src:
            v[int(m.group(1))] = Path(src).name
    sr_ver_cache.update(t=time.time(), v=v)
    return v


def sr_release():
    try:
        return json.loads(SR_RELEASE_FILE.read_text())
    except (OSError, ValueError):
        return {}


def sr_check_release():
    """Ask GitHub for the newest release of the pinned kind (sidecar-vX.Y.Z). Alerts once per new version."""
    info = sr_release()
    m = re.search(r"github\.com/([\w.-]+/[\w.-]+)/releases", PANEL["session_router"]["url"])
    prefix = SR_TAG.rsplit("-v", 1)[0] + "-v"
    try:
        req = urllib.request.Request(f"https://api.github.com/repos/{m.group(1)}/releases?per_page=30",
                                     headers={"User-Agent": "xeqm-panel", "Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(req, timeout=20) as r:
            data = json.load(r)
        tags = [x.get("tag_name", "") for x in data if isinstance(x, dict) and not x.get("draft") and not x.get("prerelease")]
        tags = [t for t in tags if t.startswith(prefix) and tag_ver(t)]
        info.update(latest=max(tags, key=tag_ver) if tags else "", error="")
    except Exception as e:
        info["error"] = f"Could not ask GitHub: {e}"[:200]
    info["checked"] = time.time()
    new = info.get("latest", "")
    if new and tag_ver(new) > tag_ver(SR_TAG) and info.get("told") != new:
        info["told"] = new
        alert(f"Session Router {sr_short(new)} is out; this panel runs {sr_short(SR_TAG)}. It is used once the panel "
              f"pins it and is updated: then click Update relays in Tools > Updates.")
    SR_DIR.mkdir(parents=True, exist_ok=True)
    tmp = SR_RELEASE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(info, indent=2))
    tmp.replace(SR_RELEASE_FILE)
    return info


def act_sr_check(job):
    info = sr_check_release()
    if info.get("error"):
        job.say(info["error"])
        return False
    new = info.get("latest", "")
    if not new:
        job.say("No release found on GitHub.")
    elif tag_ver(new) > tag_ver(SR_TAG):
        job.say(f"Session Router {sr_short(new)} is out; this panel runs {sr_short(SR_TAG)}.\n"
                f"To use it: pin it in panel.json (tag and sha256_amd64), push, Update panel, then Update relays.")
    else:
        job.say(f"Up to date: {sr_short(SR_TAG)} is the newest release.")
    return True


def act_sr_update(job, p):
    """Download the pinned release if needed, then move each running relay onto it, one at a time."""
    if not sr_install(job):
        alert(f"Session Router {sr_short(SR_TAG)} could not be downloaded. Relays stay on the version they run.")
        return False
    if job.cmd(["docker", "pull", "-q", SR_BASE], timeout=900) != 0:
        return False
    if p["server"]["session_router"] != "on":
        job.say(f"Session Router {sr_short(SR_TAG)} is ready. The switch is off, so there are no relays to move.")
        return True
    st = docker_states() or {}
    vers = sr_versions(fresh=True)
    todo = [n for n in SLOTS if st.get(sr_name(n)) and st.get(name(n), {}).get("state") == "running" and vers.get(n) != SR_TAG]
    if not todo:
        job.say(f"Every relay already runs {sr_short(SR_TAG)}.")
    for n in todo:
        if job.stop.is_set():
            job.say("Stopped before the next relay.")
            return False
        job.say(f"--- {sr_name(n)}: {sr_short(vers.get(n)) or '?'} -> {sr_short(SR_TAG)}")
        run(["docker", "rm", "-f", sr_name(n)], timeout=60)
        if job.cmd(sr_args(p, n), timeout=120) != 0:
            alert(f"Relay update stopped: {sr_name(n)} did not start on Session Router {sr_short(SR_TAG)}.")
            return False
    # Remove package folders no relay uses any more.
    used = set(sr_versions(fresh=True).values()) | {SR_TAG}
    for d in SR_DIR.iterdir() if SR_DIR.is_dir() else []:
        if d.is_dir() and re.fullmatch(r"[a-z]+-v\d+\.\d+\.\d+", d.name) and d.name not in used:
            shutil.rmtree(d, ignore_errors=True)
            job.say(f"Removed the old package {d.name}")
    job.say(f"Done. Relays run {sr_short(SR_TAG)}; each reconnects to its node within a minute or two.")
    return True


def sr_status(srv):
    vers, rel = sr_versions(), sr_release()
    new = rel.get("latest", "")
    return {"on": srv["session_router"] == "on", "version": sr_short(SR_TAG), "ready": sr_ready(), "fresh": SR_FRESH,
            "relays": {str(n): sr_short(t) for n, t in vers.items()}, "old": sum(1 for t in vers.values() if t != SR_TAG),
            "latest": sr_short(new), "newer": bool(new) and tag_ver(new) > tag_ver(SR_TAG),
            "checked": rel.get("checked", 0), "check_error": rel.get("error", "")}


def sr_args(p, n):
    folder = NODES / name(n) / "relay"
    ini = folder / "relay.ini"
    folder.joinpath("state").mkdir(parents=True, exist_ok=True)
    ini.write_text(f"""# Session Router relay for {name(n)}. Written by the XEQM Node Panel; changes are replaced.
[router]
netid=xeqm
data-dir=/relay/state
public-ip={p['server']['public_ip']}
public-port={sr_port(n)}

[network]
ifname=sr0

[bind]
listen=0.0.0.0:{sr_port(n)}

[oxend]
rpc={SR_SOCKET}

[bootstrap]
add-node=/opt/sr/bootstrap.signed

[logging]
type=print
level=warn
""")
    ini.chmod(0o600)
    # With listen=0.0.0.0 the relay would bind the public IP, which is not on the container's interface: bind the
    # container's own address instead (as XEQM Labs' Docker entrypoint does). Docker forwards the published port.
    start = ("ip=$(hostname -i | tr ' ' '\\n' | grep -E '^[0-9]+([.][0-9]+){3}$' | grep -v '^127[.]' | head -n 1); "
             "sed \"s/^listen=0[.]0[.]0[.]0:/listen=${ip}:/\" /relay/relay.ini > /tmp/relay.ini; "
             "exec /opt/sr/bin/session-router -r -c /tmp/relay.ini")
    return ["docker", "run", "-d", "--name", sr_name(n), "--restart", "unless-stopped",
            "--log-opt", "max-size=10m", "--log-opt", "max-file=1",
            "--cap-add", "NET_ADMIN", "--device", "/dev/net/tun",
            "-p", f"{sr_port(n)}:{sr_port(n)}/udp",
            "-v", f"{data_dir(n)}:/data",            # the node's control socket, /data/oxend.sock
            "-v", f"{folder}:/relay", "-v", f"{SR_PKG}:/opt/sr:ro",
            "--entrypoint", "/bin/sh", SR_BASE, "-c", start]


def sr_sync(p=None, job=None):
    """Make the relays match the switch: one relay for each running node when it is on, none when it is off."""
    p = p or load_cfg()
    say = job.say if job else (lambda t: None)
    st = docker_states()
    if st is None:
        return
    on = p["server"]["session_router"] == "on" and bool(p["server"]["public_ip"])
    # Without the pinned package (a failed download after a panel update) no relay can start, but the running ones
    # keep their own package folder: leave them running and say so once, instead of removing them.
    ready = sr_ready()
    if on and not ready and SR_TAG not in sr_missing_told:
        sr_missing_told.add(SR_TAG)
        alert(f"Session Router {sr_short(SR_TAG)} is not downloaded, so no new relay can start. Running relays stay on "
              f"their version. Click Update relays in Tools > Updates to download it.")
    running = [name(n) for n in SLOTS if st.get(name(n), {}).get("state") == "running"]
    ok = sr_has_socket_flag(running) if on else set()
    for n in SLOTS:
        want = on and name(n) in ok
        rel = st.get(sr_name(n))
        if want and (not rel or rel["state"] != "running"):
            if not ready:
                continue
            if rel:
                run(["docker", "rm", "-f", sr_name(n)], timeout=60)
            rc, out = run(sr_args(p, n), timeout=120)
            say(f"{sr_name(n)}: relay started on UDP {sr_port(n)}" if rc == 0 else f"{sr_name(n)}: could not start: {out.strip()}")
            log_line("actions.log", f"Session Router relay {sr_name(n)} {'started' if rc == 0 else 'failed: ' + out.strip()[:200]}")
        elif not want and rel:
            run(["docker", "rm", "-f", sr_name(n)], timeout=60)
            say(f"{sr_name(n)}: relay removed")


def sr_install(job):
    if sr_ready():
        return True
    SR_DIR.mkdir(parents=True, exist_ok=True)
    tmp = SR_DIR / f"{SR_TAG}.tar.xz.tmp"
    job.say(f"Downloading Session Router {SR_TAG} from XEQM Labs' GitHub releases")
    if job.cmd(["curl", "-fsSL", "--max-time", "600", "-o", str(tmp), SR_URL], timeout=660) != 0:
        tmp.unlink(missing_ok=True)
        return False
    got = hashlib.sha256(tmp.read_bytes()).hexdigest()
    if got != SR_SHA256:
        tmp.unlink(missing_ok=True)
        job.say(f"The download does not match the pinned checksum (got {got}). Nothing was installed.")
        return False
    job.say("Checksum matches the pinned one.")
    work = SR_DIR / f"{SR_TAG}.new"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir()
    if job.cmd(["tar", "-xJf", str(tmp), "-C", str(work), "--strip-components=1", "--no-same-owner"], timeout=300) != 0:
        return False
    tmp.unlink(missing_ok=True)
    if subprocess.run(["sha256sum", "-c", "--quiet", "SHA256SUMS"], cwd=work).returncode != 0:
        job.say("The package's own SHA256SUMS check failed. Nothing was installed.")
        return False
    shutil.rmtree(SR_PKG, ignore_errors=True)
    work.rename(SR_PKG)
    job.say(f"Installed in {SR_PKG}")
    return True


def act_session_router(job, p, on):
    if on:
        if not p["server"]["public_ip"]:
            raise UserError("Set the server's public IP in Server > Settings first: the relays announce it.")
        if not sr_install(job):
            return False
        if job.cmd(["docker", "pull", "-q", SR_BASE], timeout=900) != 0:
            return False
    with cfg_lock:
        p = load_cfg()
        p["server"]["session_router"] = "on" if on else "off"
        save_cfg(p)
    if not on:
        sr_sync(p, job)
        job.say("Session Router is off. Nodes keep running; nothing else changed.")
        return True
    st = docker_states() or {}
    running = [n for n in SLOTS if st.get(name(n), {}).get("state") == "running"]
    has = sr_has_socket_flag([name(n) for n in running])
    old = [n for n in running if name(n) not in has]
    if old:
        job.say(f"Re-creating {', '.join(name(n) for n in old)} with the control socket the relay needs, one at a time. "
                "Keys and data stay.")
    for n in old:
        if job.stop.is_set():
            return False
        job.say(f"--- {name(n)}")
        if job.cmd(["docker", "stop", "-t", "60", name(n)], timeout=180) != 0 or job.cmd(["docker", "rm", name(n)]) != 0:
            return False
        if job.cmd(container_args(p, n), timeout=900) != 0:
            job.say(f"{name(n)} could not be created again. Its keys and data are still in {NODES / name(n)}.")
            return False
        deadline = time.time() + 180
        while time.time() < deadline and not node_info(n, timeout=10)["rpc"]:
            time.sleep(5)
    sr_sync(p, job)
    if not running:
        job.say("No nodes are running. Each node gets its relay when it starts.")
        return True
    job.say("Waiting up to 2 minutes for the nodes to hear from their relays…")
    deadline = time.time() + 120
    while time.time() < deadline:
        heard = [n for n in running if (node_info(n, timeout=5).get("sr_ping") or 10 ** 9) < SR_FRESH]
        if len(heard) == len(running):
            break
        time.sleep(10)
    for n in running:
        a = node_info(n, timeout=5).get("sr_ping")
        job.say(f"{name(n)}: " + (f"connected, last relay ping {a} s ago" if a is not None and a < SR_FRESH else
                                  f"no ping from its relay yet. Check: docker logs {sr_name(n)}"))
    return True


# --------------------------------------------------------------------------- seed nodes
# Server > Seed Nodes: the XEQM seed nodes from panel.json. For each one: what its DNS name points to now, whether its P2P
# port answers (on the DNS address and on the address built into xeqm-core), and which of our nodes are connected to it.

def tcp_check(ip, port, timeout=4):
    t = time.time()
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return {"open": True, "ms": int((time.time() - t) * 1000)}
    except OSError as e:
        return {"open": False, "error": "timed out" if isinstance(e, (socket.timeout, TimeoutError)) else (e.strerror or str(e))}


def seed_status():
    st = docker_states() or {}
    who = [(0, KEEPER)] if (keeper_state() or {}).get("state") == "running" else []
    who += [(n, name(n)) for n in SLOTS if st.get(name(n), {}).get("state") == "running"]

    def conns(item):
        n, label = item
        try:
            return label, rpc(n, "get_connections", timeout=6).get("connections", [])
        except Exception:
            return label, None

    def resolve(host):
        try:
            return sorted({a[4][0] for a in socket.getaddrinfo(host, SEED_PORT, socket.AF_INET, socket.SOCK_STREAM)})
        except OSError:
            return []

    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as ex:
        peers = dict(ex.map(conns, who))
        dns = dict(zip([x["host"] for x in SEEDS], ex.map(resolve, [x["host"] for x in SEEDS])))
        addrs = sorted({ip for x in SEEDS for ip in dns[x["host"]] + [x["ip"]]})
        checks = dict(zip(addrs, ex.map(lambda ip: tcp_check(ip, SEED_PORT), addrs)))
    out = []
    for x in SEEDS:
        ips = dns[x["host"]]
        linked, height = [], None
        for label, cs in peers.items():
            for c in cs or []:
                if c.get("ip") in set(ips + [x["ip"]]):
                    linked.append({"node": label, "ip": c.get("ip"), "incoming": bool(c.get("incoming")), "height": c.get("height")})
                    height = max(height or 0, int(c.get("height") or 0)) or height
        out.append({"name": x["name"], "host": x["host"], "builtin_ip": x["ip"], "priority": bool(x.get("priority")),
                    "dns": ips, "dns_matches": x["ip"] in ips,
                    "ports": {ip: checks[ip] for ip in ips + ([x["ip"]] if x["ip"] not in ips else [])},
                    "connected": linked, "height": height})
    return {"port": SEED_PORT, "seeds": out, "checked_from": [label for _, label in who],
            "unanswered": [label for label, cs in peers.items() if cs is None], "time": int(time.time())}


# --------------------------------------------------------------------------- panel updates
# The panel folder is a git clone. An update is "git pull, then init.sh", the same as by hand, run from the panel.

UPDATE_LOG = LOGS / "update.log"
UPDATE_UNIT = "xeqm-panel-update"


def git(args, timeout=30):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", LC_ALL="C")
    try:
        r = subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True, timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        return 124, "", "git took too long."
    except OSError as e:
        return 127, "", str(e)
    return r.returncode, (r.stdout or "").rstrip(), (r.stderr or "").strip()   # rstrip: porcelain lines start with a space


def git_head():
    rc, out, _ = git(["rev-parse", "HEAD"], timeout=10)
    return out if rc == 0 else ""


RUNNING_COMMIT = ""   # the commit this panel process started from; set in main()


def commit_list(spec, n=30):
    rc, out, _ = git(["log", f"-{n}", "--format=%h%x1f%cI%x1f%s", spec])
    if rc != 0:
        return []
    return [dict(zip(("hash", "date", "subject"), l.split("\x1f", 2))) for l in out.splitlines() if l]


def update_status(fetch=False):
    """Where the panel's code stands against GitHub. With fetch, ask GitHub first (git fetch)."""
    out = {"folder": str(ROOT), "git": False, "log": str(UPDATE_LOG)}
    if not shutil.which("git"):
        out["problem"] = "git is not installed, so the panel cannot check for updates. Install it: apt-get install git"
        return out
    if git(["rev-parse", "--is-inside-work-tree"], timeout=10)[0] != 0:
        out["problem"] = (f"{ROOT} is not a git clone, so the panel cannot pull updates. "
                        "Install it with git clone, as the README shows.")
        return out
    out["git"] = True
    head = git_head()
    cur = commit_list("HEAD", 1)
    out["commit"] = cur[0] if cur else {"hash": head[:7], "date": "", "subject": ""}
    out["restart_needed"] = bool(RUNNING_COMMIT and head and RUNNING_COMMIT != head)
    out["running"] = RUNNING_COMMIT[:7]
    rc, branch, _ = git(["symbolic-ref", "--short", "-q", "HEAD"], timeout=10)
    out["branch"] = branch if rc == 0 else ""
    rc, up, _ = git(["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"], timeout=10)
    out["upstream"] = up if rc == 0 else ""
    rc, url, _ = git(["remote", "get-url", up.split("/", 1)[0] if up else "origin"], timeout=10)
    out["remote"] = re.sub(r"//[^/@]+@", "//", url) if rc == 0 else ""   # never show a token from the URL
    _, changed, _ = git(["status", "--porcelain", "--untracked-files=no"], timeout=20)
    out["changed"] = [l[3:] for l in changed.splitlines() if l]
    out["update_running"] = run(["systemctl", "is-active", "--quiet", UPDATE_UNIT], timeout=10)[0] == 0
    if not out["upstream"]:
        out["problem"] = ("The panel folder is not on a branch that follows GitHub, so there is nothing to pull from. "
                        f"Fix it by hand: cd {ROOT} && git checkout main")
        return out
    if fetch:
        rc, _, err = git(["fetch", "--quiet", "--prune"], timeout=60)
        if rc != 0:
            out["fetch_error"] = "Could not reach GitHub: " + (err.splitlines()[-1] if err else f"git fetch failed ({rc}).")
    fh = Path(git(["rev-parse", "--git-path", "FETCH_HEAD"], timeout=10)[1] or ".git/FETCH_HEAD")
    fh = fh if fh.is_absolute() else ROOT / fh
    out["checked"] = int(fh.stat().st_mtime) if fh.exists() else None
    out["new"] = commit_list("HEAD..@{u}")
    rc, n, _ = git(["rev-list", "--count", "HEAD..@{u}"], timeout=10)
    out["behind"] = int(n) if rc == 0 and n.isdigit() else 0
    rc, n, _ = git(["rev-list", "--count", "@{u}..HEAD"], timeout=10)
    out["ahead"] = int(n) if rc == 0 and n.isdigit() else 0
    return out


def act_update_panel(job):
    st = update_status()
    if not st["git"] or st.get("problem"):
        raise UserError(st.get("problem") or "Cannot update.")
    if st["update_running"]:
        raise UserError("An update is already running. Wait a minute, then reload this page.")
    if st["changed"]:
        raise UserError("These panel files were changed on this server, and an update would replace them:\n  "
                        + "\n  ".join(st["changed"]) + f"\nKeep a copy if you need them, then undo the changes:\n"
                        f"  cd {ROOT} && git checkout -- .\nYour settings, keys and login are not in these files.")
    git_cmd = ["env", "GIT_TERMINAL_PROMPT=0", "git", "-C", str(ROOT)]
    job.say("Asking GitHub for the latest version")
    if job.cmd(git_cmd + ["fetch", "--prune"], timeout=120) != 0:
        job.say("Could not reach GitHub. Nothing was changed.")
        return False
    st = update_status()
    if st["behind"]:
        job.say(f"\n{st['behind']} new change{'s' if st['behind'] > 1 else ''}:")
        for c in st["new"]:
            job.say(f"  {c['hash']}  {c['date'][:10]}  {c['subject']}")
        job.say("")
        if job.cmd(git_cmd + ["merge", "--ff-only", "@{u}"], timeout=120) != 0:
            job.say("Could not pull the update: this copy has its own commits that GitHub does not have. Nothing was "
                    f"changed. Fix it by hand in {ROOT}.")
            return False
    elif not st["restart_needed"]:
        job.say(f"Already up to date ({st['commit']['hash']}, {st['commit']['subject']}).")
        return True
    else:
        job.say("The code is already new; the panel just has not been restarted with it.")
    LOGS.mkdir(parents=True, exist_ok=True)
    script = f"sleep 3; cd {shlex.quote(str(ROOT))} && ./init.sh > {shlex.quote(str(UPDATE_LOG))} 2>&1"
    job.say(f"Running init.sh to apply it. Its output goes to {UPDATE_LOG}.")
    rc = job.cmd(["systemd-run", f"--unit={UPDATE_UNIT}", "--collect", "--quiet", "--setenv=HOME=/root",
                  "/bin/bash", "-c", script], timeout=30, show=False)
    if rc != 0:
        job.say(f"Could not start init.sh. The new code is in place: run it by hand: cd {ROOT} && sudo ./init.sh")
        return False
    job.say("The panel restarts in a few seconds and is back in about a minute. This page reloads by itself.\n"
            "Running nodes keep running. Settings, keys and your login stay.")
    return True


def ssl_status():
    p = load_cfg()
    cert, _ = apache_cert_files()
    info = cert_info(cert) if cert else None
    le = cert.startswith("/etc/letsencrypt/")
    staging = le and info is not None and "STAGING" in info["issuer"].upper()
    try:
        renewal = LE_RENEWAL.read_text() if LE_RENEWAL.exists() else ""
    except OSError:
        renewal = ""
    timer = False
    if le:
        try:
            timer = run(["systemctl", "is-active", "snap.certbot.renew.timer"], timeout=10)[1].strip() == "active"
        except (OSError, subprocess.TimeoutExpired):
            pass
    v = certbot_version() if Path(CERTBOT).exists() else None
    return {"kind": "staging" if staging else "letsencrypt" if le else "selfsigned", "file": cert, "cert": info,
            "ip": p["server"]["public_ip"], "acme_ready": "acme-challenge" in (SITE_CONF.read_text() if SITE_CONF.exists() else ""),
            "certbot": ".".join(map(str, v)) if v else "", "renew_timer": timer, "renew_hook": "reload apache2" in renewal,
            "autorenew": le and le_autorenew()}


def le_autorenew():
    """Whether Certbot renews the panel's certificate on its own (autorenew in its renewal file; on unless set False)."""
    try:
        t = LE_RENEWAL.read_text()
    except OSError:
        return False
    m = re.search(r"^\s*autorenew\s*=\s*(\S+)", t, re.M)
    return not m or m.group(1).lower() not in ("false", "no", "0", "off")


def act_ssl_autorenew(job, p, on):
    if not LE_RENEWAL.exists():
        raise UserError("There is no Let's Encrypt certificate to renew. Get one first.")
    t = LE_RENEWAL.read_text()
    line = f"autorenew = {'True' if on else 'False'}"
    if re.search(r"^\s*autorenew\s*=", t, re.M):
        t = re.sub(r"^\s*autorenew\s*=.*$", line, t, flags=re.M)
    elif "[renewalparams]" in t:
        t = t.replace("[renewalparams]", "[renewalparams]\n" + line, 1)
    else:
        t += f"\n[renewalparams]\n{line}\n"
    LE_RENEWAL.write_text(t)
    info = cert_info(LE_LIVE / "fullchain.pem") or {}
    hrs = max(0, (info.get("left") or 0) // 3600)
    if on:
        job.say("Automatic renewal is on again. Certbot renews the certificate about every 3 days and reloads Apache.")
        if hrs < 72:
            job.say(f"It has {hrs} hours left, so Certbot renews it at its next check (twice a day).")
    else:
        job.say(f"Automatic renewal is stopped. The certificate still works for {hrs} more hours, then it expires and browsers")
        job.say("show an expired-certificate error. Before then: turn renewal on again, get a new certificate, or use self-signed.")
    log_line("actions.log", f"Let's Encrypt auto renewal {'on' if on else 'off'}")
    return True


def set_apache_cert(job, cert, key):
    """Point Apache at a certificate and reload it. Puts the old file back if Apache does not accept the new one."""
    old = SITE_CONF.read_text()
    new = re.sub(r"^(\s*SSLCertificateFile\s+)\S+", lambda m: m.group(1) + str(cert), old, flags=re.M)
    new = re.sub(r"^(\s*SSLCertificateKeyFile\s+)\S+", lambda m: m.group(1) + str(key), new, flags=re.M)
    SITE_CONF.write_text(new)
    rc, out = run(["apache2ctl", "configtest"], timeout=30)
    if rc != 0:
        SITE_CONF.write_text(old)
        job.say("Apache did not accept the certificate, so the old one is kept:")
        job.say(out.strip())
        return False
    return job.cmd(["systemctl", "reload", "apache2"], timeout=60) == 0


def act_ssl_issue(job, p, staging):
    ip = p["server"]["public_ip"]
    if not re.fullmatch(r"\d+\.\d+\.\d+\.\d+", ip or ""):
        raise UserError("Set this server's public IP in Settings first.")
    if not SITE_CONF.exists() or "acme-challenge" not in SITE_CONF.read_text():
        raise UserError("Apache is not ready for the Let's Encrypt check yet. Run sudo ./init.sh again in the panel folder, then try again.")
    v = certbot_version() if Path(CERTBOT).exists() else None
    if not v or v < CERTBOT_MIN:
        if not shutil.which("snap"):
            raise UserError("This server has no snap, which is needed to install Certbot. Install it with: sudo apt install snapd")
        job.say("Installing Certbot (the Let's Encrypt client) from the snap store...")
        job.cmd(["snap", "install", "--classic", "certbot"] if not v else ["snap", "refresh", "certbot"], timeout=900)
        v = certbot_version()
        if not v or v < CERTBOT_MIN:
            raise UserError(f"Certbot {'.'.join(map(str, v)) if v else 'is not installed'}; certificates for an IP address need version 5.4 or newer.")
    job.say(f"Certbot {'.'.join(map(str, v))}.")
    # Apache (www-data) must be able to read the challenge files. The panel runs with umask 077, so folders it creates
    # are root-only unless their mode is set here; that made Let's Encrypt's check fail with 403.
    for d in (ACME_ROOT, ACME_ROOT / ".well-known", ACME_ROOT / ".well-known" / "acme-challenge"):
        d.mkdir(exist_ok=True)
        d.chmod(0o755)
    try:
        renewal = LE_RENEWAL.read_text() if LE_RENEWAL.exists() else ""
    except OSError:
        renewal = ""
    have = cert_info(LE_LIVE / "fullchain.pem") if (LE_LIVE / "fullchain.pem").exists() else None
    if have and ip not in have["ips"]:
        job.say("The existing Let's Encrypt certificate is for another IP. Removing it first.")
        job.cmd([CERTBOT, "delete", "--non-interactive", "--cert-name", LE_NAME], timeout=120)
        have, renewal = None, ""
    args = [CERTBOT, "certonly", "--non-interactive", "--agree-tos", "--register-unsafely-without-email",
            "--cert-name", LE_NAME, "--preferred-profile", "shortlived", "--webroot", "--webroot-path", str(ACME_ROOT),
            "--ip-address", ip, "--deploy-hook", "systemctl reload apache2"]
    if staging:
        args.append("--staging")
    was_staging = "staging" in renewal
    if have and was_staging != staging:
        args.append("--force-renewal")          # switching between the test and the real server
        if staging:
            args.append("--break-my-certs")     # Certbot asks for this before replacing a trusted certificate with a test one
    job.say(f"Asking Let's Encrypt{' (staging test server)' if staging else ''} for a certificate for {ip}. It checks this server over port 80.")
    if job.cmd(args, timeout=600) != 0:
        job.say("")
        job.say("No certificate. Common causes: port 80 is blocked by a firewall at your hosting provider, the public IP in")
        job.say("Settings is not this server's, or the limit of 5 certificates a week for this IP was reached.")
        job.say("The panel keeps its current certificate, so nothing else changed.")
        return False
    info = cert_info(LE_LIVE / "fullchain.pem")
    if not info or ip not in info["ips"]:
        job.say("The new certificate does not name this IP. The current certificate is kept.")
        return False
    if not set_apache_cert(job, LE_LIVE / "fullchain.pem", LE_LIVE / "privkey.pem"):
        return False
    LE_MARK.write_text("staging\n" if staging else "production\n")
    hrs = (info["left"] or 0) // 3600
    job.say("")
    if staging:
        job.say(f"Test certificate installed: it works, but browsers do not trust it (it is from the staging server). Valid {hrs} hours.")
        job.say("Now use Get a trusted certificate for the real one.")
    else:
        job.say(f"Trusted certificate installed for {ip}, valid {hrs} hours. Reload the page: the browser warning is gone.")
        job.say("Certbot renews it on its own about every 3 days and reloads Apache. Nothing to do.")
    log_line("actions.log", f"installed {'staging' if staging else 'trusted'} Let's Encrypt certificate for {ip}")
    return True


def act_ssl_selfsigned(job, p):
    ip = p["server"]["public_ip"]
    info = cert_info(SELF_CERT)
    if not info or ip not in info["ips"]:
        job.say(f"Making a new self-signed certificate for {ip}.")
        os.umask(0o077)
        SELF_CERT.parent.mkdir(parents=True, exist_ok=True)
        if job.cmd(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-sha256", "-days", "825", "-nodes", "-subj", f"/CN={ip}",
                    "-addext", f"subjectAltName=IP:{ip}", "-keyout", str(SELF_KEY), "-out", str(SELF_CERT)], timeout=60) != 0:
            return False
        os.chmod(SELF_CERT, 0o644)
    if not set_apache_cert(job, SELF_CERT, SELF_KEY):
        return False
    LE_MARK.unlink(missing_ok=True)
    if (LE_LIVE / "fullchain.pem").exists() and Path(CERTBOT).exists():
        job.say("Removing the Let's Encrypt certificate so it is no longer renewed.")
        job.cmd([CERTBOT, "delete", "--non-interactive", "--cert-name", LE_NAME], timeout=120)
    job.say("The panel uses its self-signed certificate again. Browsers warn once, as before.")
    log_line("actions.log", "switched to the self-signed certificate")
    return True


def keys_list():
    p = load_cfg()
    out = []
    for n in SLOTS:
        s = p[name(n)]
        pk = s["pubkey"] or key_pubkey_from_file(n)
        if pk or s["register_cmd"]:
            out.append({"n": n, "name": name(n), "pubkey": pk, "x25519_pubkey": s["x25519_pubkey"], "bls_pubkey": s["bls_pubkey"],
                        "registration": s["registration"], "register_cmd": s["register_cmd"], "register_time": s["register_time"]})
    return out


# --------------------------------------------------------------------------- scheduler

def scheduler():
    last = {}
    fails = {}
    while True:
        time.sleep(30)
        try:
            p = load_cfg()
            now = datetime.datetime.now()
            today = now.strftime("%Y-%m-%d")
            hhmm = now.strftime("%H:%M")
            idle = not running_job()
            if idle:
                sr_sync(p)   # relays follow the nodes: started with a node, removed when it stops or is removed

            # Once a day: is there a newer Session Router release? (only tells; a new one is pinned by a panel update)
            if time.time() - max(last.get("srcheck", 0), sr_release().get("checked", 0)) >= 86400:
                last["srcheck"] = time.time()
                threading.Thread(target=sr_check_release, daemon=True).start()

            hc = int(p["schedule"]["health_check"] or 0)
            if hc and idle and time.time() - last.get("health", 0) >= hc * 60:
                last["health"] = time.time()
                st = docker_states() or {}
                for n in SLOTS:
                    if st.get(name(n), {}).get("state") != "running":
                        fails.pop(n, None)
                        continue
                    # Alive if it answers within 20 s, or if it is still writing to its log (busy syncing on a loaded server).
                    if node_info(n, timeout=20)["rpc"] or log_active(n, 180):
                        fails.pop(n, None)
                        continue
                    fails[n] = fails.get(n, 0) + 1
                    if fails[n] >= int(p["schedule"]["health_fails"] or 1):   # no answer on this many checks in a row
                        fails.pop(n, None)
                        with open(LOGS / f"{name(n)}-{now_stamp()}.log", "w") as f:
                            subprocess.run(["docker", "logs", "--tail", "1000", name(n)], stdout=f, stderr=subprocess.STDOUT, timeout=60)
                        subprocess.run(["docker", "restart", name(n)], capture_output=True, timeout=180)
                        log_line("actions.log", f"health check restarted {name(n)}")
                        alert(f"{name(n)} stopped answering and was restarted.")

            # Like cron "0 */N * * *": at fixed clock times (12 = 00:00 and 12:00), so a panel restart does not
            # move it. If an action is running on the hour, it still happens within the first 10 minutes.
            ra = int(p["schedule"]["restart_all"] or 0)
            slot = now.strftime("%Y-%m-%d %H")
            if ra and idle and now.hour % ra == 0 and now.minute < 10 and last.get("restart_all") != slot:
                last["restart_all"] = slot
                for n in SLOTS:
                    if (docker_states() or {}).get(name(n), {}).get("state") == "running":
                        subprocess.run(["docker", "restart", name(n)], capture_output=True, timeout=180)
                log_line("actions.log", "scheduled restart of all nodes")

            kb = p["schedule"]["key_backup"]
            kd = p["schedule"]["key_backup_day"]   # weekly on this day (sun by default), or daily
            if kb != "off" and hhmm == kb and kd in ("daily", now.strftime("%a").lower()) and last.get("key_backup") != today and idle:
                last["key_backup"] = today
                start_job("scheduled key backup", True, lambda j: do_key_backup(j, p) is not None or not any(has_keys(n) for n in SLOTS))

            # Node results to Telegram at fixed clock times, like cron: every report_minutes counted from midnight
            # (30 = :00 and :30, 60 = the top of every hour). Sent within the first minutes of each slot, once.
            # Counted in local minutes since 1970, so intervals that do not divide a day (70, 100, 110) keep an even
            # beat across midnight; the ones that do (30, 60, 120, 1440) land on :00 / midnight as before.
            mins = int((time.time() + now.astimezone().utcoffset().total_seconds()) // 60)

            def due(key, every):   # every `every` minutes at fixed clock times, once per slot
                if not every or not p["telegram"]["token"] or mins % every >= min(5, every) or last.get(key) == mins // every:
                    return False
                last[key] = mins // every
                return True

            if due("report", int(p["telegram"]["report_minutes"] or 0)):
                start_job("scheduled node results", False, act_report, p, True)
            # Scrape of the public explorer to Telegram, same clock times. Off by default; "Explorer down" when it is.
            if due("scrape", int(p["scrape"]["scrape_minutes"] or 0)):
                start_job("scheduled scrape", False, act_scrape, p, True)

            # Alerts: look at the network every alert_every minutes (10 by default); a message only when a node's
            # state turns bad (or recovers).
            # Runs even with Telegram alerts off, so the header's Alerts button is always current.
            if time.time() - last.get("net", 0) >= int(p["telegram"]["alert_every"] or 10) * 60:
                last["net"] = time.time()
                check_network_alerts(p)

            ds = p["telegram"]["daily_status"]
            if ds != "off" and hhmm == ds and last.get("daily") != today:
                last["daily"] = today
                telegram_send(p, status_message())

            se = int(p["telegram"]["status_every"] or 0)
            if se and time.time() - last.get("every", 0) >= se * 60:
                last["every"] = time.time()
                telegram_send(p, status_message())
        except Exception:
            log_line("panel.log", traceback.format_exc())


def status_message():
    s = status()
    lines = [f"{s['server']['name'] or s['server']['hostname']}  {datetime.datetime.now().strftime('%Y-%m-%d %H:%M')}", resources_text().split("\n\n")[0], ""]
    for x in s["slots"]:
        if x["container"] != "none":
            lines.append(f"{x['name']}: {x.get('status_line') or x['container']}")
    return "\n".join(lines)


# --------------------------------------------------------------------------- HTTP

# --------------------------------------------------------------------------- login
# The panel has its own login page: a plain box with a user name and password, and nothing else, so a visitor cannot
# tell what the server is. Nothing of the panel (page, scripts, data) is sent before a good login. The login is the
# one in panel-login.txt (chosen in the first-time setup below). A good login gets a random session cookie (HttpOnly, Secure,
# SameSite=Strict) for 12 hours; only its hash is kept, in sessions.json, so a panel restart does not log you out.
# Three wrong passwords within 10 minutes lock that IP out for 1 minute. Every failure goes to the auth log, which
# fail2ban watches as a backstop against hammering (20 tries in 10 minutes block the IP at the firewall).

LOGIN_FILE = ROOT / "panel-login.txt"
SESSIONS_FILE = ROOT / "sessions.json"
AUTH_LOG = Path("/var/log/xeqm-panel-auth.log")
SESSION_SECONDS = 12 * 3600
LOCK_TRIES, LOCK_WINDOW, LOCK_SECONDS = 3, 600, 60
COOKIE = "xs"
auth_lock = threading.Lock()
sessions = {}       # sha256 of token -> expiry time
login_fails = {}    # ip -> times of recent failures
login_locked = {}   # ip -> locked until


def _hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def load_sessions():
    try:
        data = json.loads(SESSIONS_FILE.read_text())
        now = time.time()
        sessions.update({k: float(v) for k, v in data.items() if re.fullmatch(r"[0-9a-f]{64}", k) and float(v) > now})
    except (OSError, ValueError, AttributeError):
        pass


def save_sessions():
    now = time.time()
    for k in [k for k, v in sessions.items() if v <= now]:
        sessions.pop(k, None)
    tmp = SESSIONS_FILE.with_suffix(".tmp")
    old = os.umask(0o077)
    try:
        tmp.write_text(json.dumps(sessions))
        tmp.replace(SESSIONS_FILE)
    except OSError:
        pass
    finally:
        os.umask(old)


def auth_log(msg):
    try:
        with open(AUTH_LOG, "a") as f:
            f.write(f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S} {msg}\n")
    except OSError:
        pass


SCRYPT_N, SCRYPT_R, SCRYPT_P = 2 ** 14, 8, 1
USER_RE = re.compile(r"[A-Za-z0-9._-]{3,32}")
PASS_MIN = 16


def hash_password(password):
    salt = secrets.token_bytes(16)
    h = hashlib.scrypt(password.encode(), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, dklen=32)
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${salt.hex()}${h.hex()}"


def check_hash(password, stored):
    try:
        kind, n, r, p, salt, h = stored.split("$")
        if kind != "scrypt":
            return False
        got = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=int(n), r=int(r), p=int(p), dklen=len(h) // 2)
        return hmac.compare_digest(got.hex(), h)
    except (ValueError, TypeError):
        return False


def login_record():
    """The panel login from panel-login.txt: user, and hash= (scrypt) or, in files from older versions, password=."""
    try:
        t = LOGIN_FILE.read_text()
    except OSError:
        return {"user": "", "hash": "", "password": ""}
    g = lambda k: (re.search(rf"^{k}=(.*)$", t, re.M) or [None, ""])[1].strip()
    return {"user": g("user"), "hash": g("hash"), "password": g("password")}


def password_ok(user, password):
    rec = login_record()
    ok_user = hmac.compare_digest(user.encode(), rec["user"].encode())
    if rec["hash"]:
        ok_pass = check_hash(password, rec["hash"])
    else:
        ok_pass = bool(rec["password"]) and hmac.compare_digest(password.encode(), rec["password"].encode())
    return bool(rec["user"]) and ok_user and ok_pass


def write_login(user, password):
    """Save the login as a hash only (mode 600). The plain password is never written."""
    old = os.umask(0o077)
    try:
        tmp = LOGIN_FILE.with_suffix(".tmp")
        tmp.write_text(f"user={user}\nhash={hash_password(password)}\n")
        os.chmod(tmp, 0o600)
        tmp.replace(LOGIN_FILE)
    finally:
        os.umask(old)


def guarded(ip, check):
    """Run a password check under the lockout: 3 failures within 10 minutes lock this IP for 1 minute."""
    now = time.time()
    with auth_lock:
        for k in [k for k, v in login_locked.items() if v <= now]:
            login_locked.pop(k, None)
        for k in [k for k, v in login_fails.items() if not v or now - v[-1] > LOCK_WINDOW]:
            login_fails.pop(k, None)
        if login_locked.get(ip, 0) > now:
            auth_log(f"login refused (locked) from {ip}")
            raise UserError("Too many tries. Wait a minute, then try again.")
        if check():
            login_fails.pop(ip, None)
            return
        recent = [t for t in login_fails.get(ip, []) if now - t < LOCK_WINDOW] + [now]
        auth_log(f"login failed from {ip}")
        if len(recent) >= LOCK_TRIES:
            login_fails.pop(ip, None)
            login_locked[ip] = now + LOCK_SECONDS
            raise UserError("Too many tries. Wait a minute, then try again.")
        login_fails[ip] = recent
    raise UserError("Wrong user name or password.")


def try_login(ip, user, password):
    """Returns a new session token, or raises UserError with what to tell the visitor."""
    guarded(ip, lambda: password_ok(user, password))
    token = secrets.token_urlsafe(32)
    with auth_lock:
        sessions[_hash(token)] = time.time() + SESSION_SECONDS
        save_sessions()
    auth_log(f"login ok from {ip}")
    return token


def change_login(ip, headers, current, new_user, new_password):
    """Change the user name and/or password. The current password is required (and counts toward the lockout).
    Every other session is logged out; this one stays."""
    rec = login_record()
    new_user = (new_user or "").strip() or rec["user"]
    if not USER_RE.fullmatch(new_user):
        raise UserError("User name: 3 to 32 letters, numbers, dots, dashes or underscores.")
    if len(new_password) < PASS_MIN or len(new_password) > 200:
        raise UserError(f"The new password must be at least {PASS_MIN} characters.")
    try:
        guarded(ip, lambda: password_ok(rec["user"], current))
    except UserError as e:
        raise UserError("The current password is wrong." if "Wrong" in str(e) else str(e))
    write_login(new_user, new_password)
    keep = _hash(session_token(headers))
    with auth_lock:
        for k in [k for k in sessions if k != keep]:
            sessions.pop(k, None)
        save_sessions()
    auth_log(f"login changed from {ip}")
    log_line("actions.log", "panel login changed; other sessions logged out")
    return {"ok": True, "user": new_user}


def end_all_sessions():
    with auth_lock:
        sessions.clear()
        save_sessions()


def session_token(headers):
    c = http.cookies.SimpleCookie()
    try:
        c.load(headers.get("Cookie", ""))
    except http.cookies.CookieError:
        return ""
    return c[COOKIE].value if COOKIE in c else ""


def session_ok(headers):
    t = session_token(headers)
    return bool(t) and sessions.get(_hash(t), 0) > time.time()


def end_session(headers):
    t = session_token(headers)
    if t:
        with auth_lock:
            sessions.pop(_hash(t), None)
            save_sessions()


LOGIN_PAGE = b"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow"><title>Login</title>
<style>
html,body{height:100%;margin:0}body{display:grid;place-items:center;background:#f3f4f6;font:16px/1.4 system-ui,-apple-system,"Segoe UI",sans-serif;color:#111}
@media (prefers-color-scheme:dark){body{background:#111418;color:#e8e8e8}form{background:#1b1f24!important;border-color:#2c323a!important}input{background:#111418!important;color:#e8e8e8!important;border-color:#2c323a!important}}
form{background:#fff;border:1px solid #d9dce1;border-radius:12px;padding:26px;width:min(320px,calc(100vw - 40px));display:grid;gap:12px;box-sizing:border-box}
input{font:inherit;padding:10px 12px;border:1px solid #c9ccd2;border-radius:8px;width:100%;box-sizing:border-box;background:#fff;color:#111}
button{font:inherit;font-weight:600;padding:10px;border:0;border-radius:8px;background:#2563eb;color:#fff;cursor:pointer}button:disabled{opacity:.6}
p{margin:0;min-height:1.4em;font-size:14px;color:#c62828}
</style></head><body>
<form id="f" autocomplete="on"><input id="u" name="username" autocomplete="username" aria-label="User name" placeholder="User name" required autofocus>
<input id="p" name="password" type="password" autocomplete="current-password" aria-label="Password" placeholder="Password" required>
<button id="b">Log in</button><p id="m" role="alert"></p></form><script src="/login.js"></script></body></html>"""

LOGIN_JS = b"""document.getElementById("f").onsubmit = async e => {
  e.preventDefault();
  const b = document.getElementById("b"), m = document.getElementById("m");
  b.disabled = true; m.textContent = "";
  try {
    const r = await fetch("/api/login", {method: "POST", headers: {"Content-Type": "application/json", "X-XEQM-Panel": "1"},
      body: JSON.stringify({user: document.getElementById("u").value, password: document.getElementById("p").value})});
    const j = await r.json().catch(() => ({}));
    if (r.ok && j.ok) { location.replace("/"); return; }
    m.textContent = j.error || "Could not log in.";
  } catch { m.textContent = "Could not reach the server."; }
  document.getElementById("p").value = ""; b.disabled = false; document.getElementById("p").focus();
};
"""


# --------------------------------------------------------------------------- first-time setup
# Like a WordPress install, but claimed with a setup code: until someone enters the right code, the address shows a
# plain box asking for the code, a user name and a password. init.sh makes the code (five words) or takes the one
# given in XEQM_SETUP_CODE (from the VPS "User data" box). The panel keeps only its hash, in setup-code.txt, until it
# is used. A made-up code is also left in /root/xeqm-setup-code.txt (root only) so the owner can find it.
# Wrong codes count toward the same lockout as wrong passwords, and after 30 wrong codes in all the code stops working
# (run init.sh --new-login for a new one). The right code saves the login, deletes the code and logs the visitor in.

SETUP_FILE = ROOT / "setup-code.txt"
SETUP_NOTE = Path("/root/xeqm-setup-code.txt")   # a made-up code, in plain text for root to find; gone after setup
SETUP_MIN = 12
SETUP_MAX_FAILS = 30
setup_fails = [0]
SETUP_WORDS = """
able acid acorn actor adapt agent alarm album alert alien alley amber angle ankle apple april apron arena arrow
aspen atlas attic audio autumn award bacon badge bagel baker bamboo banjo barn basil basin beach beam bean bear
beaver bell belt bench berry bike bird blade blank blaze blend bloom board boat bolt bone bonus book boot brain
brave bread brick bridge brook brush bucket buddy bunny butter cabin cable cactus camel camera candle canoe canvas
cargo carpet carrot castle cedar chair chalk charm cheese cherry chess chief chip cider cinema circle city clay
clever cliff clock cloud clover coach coast cobra cocoa comet copper coral cotton couch crane crayon cream crown
cube cupid curve daisy dance delta denim desk diary dinner disco dock dolphin donut dragon dream drift drum eagle
earth easel echo elbow ember empty engine fable falcon fancy farm feather fence ferry fiber field finch fire flag
flame flute focus forest fossil fox frost fruit galaxy garden gecko giant ginger glass globe glove goat gold grape
grass gravel guitar hammer harbor hazel heart hello helmet honey hotel humble igloo island ivory jacket jaguar jelly
jewel jungle kayak kettle kitten koala ladder lake lemon lens lily lime lion lizard lobster lotus lunar magnet mango
maple marble meadow melon mint mirror moon motor mount muffin music needle nest noble north nutmeg ocean olive onion
orbit otter owl paddle panda paper parrot peach pearl pencil pepper piano pilot pine planet plum polar pony poppy
potato prism pumpkin puzzle quartz quiet rabbit radar radio rain raven river robin rocket rose ruby saddle salmon
sand silver sketch snow solar spark spider spoon spring squid star stone storm sugar summer sunny swan table tiger
toast tomato topaz tower train tulip turtle umbrella valley velvet violet walnut whale willow window winter wolf
yellow zebra
""".split()


def drop_setup_note():
    try:
        SETUP_NOTE.unlink(missing_ok=True)
    except OSError:
        pass


def setup_norm(code):
    """Case, spaces and separators do not matter: "Blue River" and "blue-river" are the same code."""
    return "-".join(re.findall(r"[a-z0-9]+", code.lower()))


def setup_record():
    try:
        t = SETUP_FILE.read_text()
    except OSError:
        return None
    h = re.search(r"^hash=(\S+)$", t, re.M)
    return {"hash": h.group(1)} if h else None


def setup_pending():
    return setup_record() is not None


def new_setup_code(given):
    """Save a new setup code (hash only) until it is used, remove the current login and log out every session.
    Returns the code when it was made up here, or "" when it was given."""
    code = setup_norm(given) if given else "-".join(secrets.choice(SETUP_WORDS) for _ in range(5))
    if len(code) < SETUP_MIN:
        raise UserError(f"The setup code must be at least {SETUP_MIN} characters.")
    old = os.umask(0o077)
    try:
        tmp = SETUP_FILE.with_suffix(".tmp")
        tmp.write_text(f"hash={hash_password(code)}\n")
        os.chmod(tmp, 0o600)
        tmp.replace(SETUP_FILE)
    finally:
        os.umask(old)
    drop_setup_note()
    if not given:
        old = os.umask(0o077)
        try:
            SETUP_NOTE.write_text(f"XEQM Node Panel setup code: {code}\n"
                                  f"Open https://<this server's IP>, enter it, then choose your user name and password.\n"
                                  f"It works once. This file is deleted after setup.\n")
            os.chmod(SETUP_NOTE, 0o600)
        except OSError:
            pass
        finally:
            os.umask(old)
    LOGIN_FILE.unlink(missing_ok=True)
    SESSIONS_FILE.unlink(missing_ok=True)
    return "" if given else code


def try_setup(ip, code, user, password):
    """Claim the panel with the setup code. Returns a new session token, or raises UserError."""
    user = user.strip()
    if not USER_RE.fullmatch(user):
        raise UserError("User name: 3 to 32 letters, numbers, dots, dashes or underscores.")
    if len(password) < PASS_MIN or len(password) > 200:
        raise UserError(f"The password must be at least {PASS_MIN} characters.")
    rec = setup_record()
    if not rec:
        raise UserError("Setup has ended. Reload the page.")
    try:
        guarded(ip, lambda: check_hash(setup_norm(code), rec["hash"]))
    except UserError as e:
        if "Wrong" in str(e):
            setup_fails[0] += 1
            if setup_fails[0] >= SETUP_MAX_FAILS:
                SETUP_FILE.unlink(missing_ok=True)
                drop_setup_note()
                auth_log(f"setup code voided after {SETUP_MAX_FAILS} wrong tries")
                log_line("actions.log", "setup code voided after too many wrong tries; run init.sh --new-login")
        raise UserError("Wrong setup code." if "Wrong" in str(e) else str(e))
    with auth_lock:
        if not SETUP_FILE.exists():   # someone else finished setup a moment ago
            raise UserError("Setup has ended. Reload the page.")
        write_login(user, password)
        SETUP_FILE.unlink(missing_ok=True)
        drop_setup_note()
        sessions.clear()
        token = secrets.token_urlsafe(32)
        sessions[_hash(token)] = time.time() + SESSION_SECONDS
        save_sessions()
    setup_fails[0] = 0
    auth_log(f"setup done from {ip}")
    log_line("actions.log", f"first-time setup done: panel login {user} saved")
    return token


SETUP_PAGE = LOGIN_PAGE.replace(b"<title>Login</title>", b"<title>Setup</title>").replace(
    b'<form id="f" autocomplete="on"><input id="u" name="username" autocomplete="username" aria-label="User name" placeholder="User name" required autofocus>\n'
    b'<input id="p" name="password" type="password" autocomplete="current-password" aria-label="Password" placeholder="Password" required>\n'
    b'<button id="b">Log in</button><p id="m" role="alert"></p></form><script src="/login.js"></script>',
    b'<form id="f" autocomplete="off"><input id="c" aria-label="Setup code" placeholder="Setup code" required autofocus autocomplete="off" spellcheck="false" autocapitalize="off">\n'
    b'<input id="u" name="username" autocomplete="username" aria-label="Choose a user name" placeholder="Choose a user name" required>\n'
    b'<input id="p" name="password" type="password" autocomplete="new-password" aria-label="Choose a password" placeholder="Choose a password (16+ characters)" required minlength="16">\n'
    b'<input id="p2" type="password" autocomplete="new-password" aria-label="Password again" placeholder="Password again" required>\n'
    b'<button id="b">Save and log in</button><p id="m" role="alert"></p></form><script src="/setup.js"></script>')
assert b"/setup.js" in SETUP_PAGE

SETUP_JS = b"""document.getElementById("f").onsubmit = async e => {
  e.preventDefault();
  const v = id => document.getElementById(id).value, b = document.getElementById("b"), m = document.getElementById("m");
  if (v("p") !== v("p2")) { m.textContent = "The two passwords are not the same."; return; }
  b.disabled = true; m.textContent = "";
  try {
    const r = await fetch("/api/setup", {method: "POST", headers: {"Content-Type": "application/json", "X-XEQM-Panel": "1"},
      body: JSON.stringify({code: v("c"), user: v("u"), password: v("p")})});
    const j = await r.json().catch(() => ({}));
    if (r.ok && j.ok) { location.replace("/"); return; }
    m.textContent = j.error || "Could not save.";
    if (/ended/.test(m.textContent)) setTimeout(() => location.reload(), 1500);
  } catch { m.textContent = "Could not reach the server."; }
  b.disabled = false;
};
"""


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "httpd"
    sys_version = ""

    def log_message(self, fmt, *args):
        pass

    def send_json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_chain(self, fname):
        """Send a chain .tar with its size, and from an offset when the browser resumes a download (Range)."""
        if not CHAIN_NAME.fullmatch(fname) or not (CHAINS / fname).is_file():
            return self.fail("That blockchain file was not found.", 404)
        path = CHAINS / fname
        size = path.stat().st_size
        start = 0
        m = re.fullmatch(r"bytes=(\d+)-", self.headers.get("Range", "").strip())
        if m and int(m.group(1)) < size:
            start = int(m.group(1))
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{size - 1}/{size}")
        else:
            self.send_response(200)
        self.send_header("Content-Type", "application/x-tar")
        self.send_header("Content-Disposition", f'attachment; filename="xeqm-{fname}"')
        self.send_header("Content-Length", str(size - start))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        with open(path, "rb") as f:
            try:
                self.connection.sendfile(f, start, size - start)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def fail(self, msg, code=400):
        self.send_json({"error": msg}, code)

    def client_ip(self):
        # Apache adds the visitor's address as the last X-Forwarded-For entry; the panel only listens on 127.0.0.1.
        xff = self.headers.get("X-Forwarded-For", "")
        return (xff.split(",")[-1].strip() if xff else self.client_address[0])[:45]

    def send_plain(self, body, ctype):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; script-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def set_cookie_json(self, obj, cookie):
        body = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Set-Cookie", cookie)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def logged_in(self):
        """Lets a request through only with a good session. Without one: the login box for pages, 401 for the API."""
        if session_ok(self.headers):
            return True
        if urllib.parse.urlsplit(self.path).path.startswith("/api/"):
            self.close_connection = self.command == "POST"
            self.fail("login", 401)
        else:
            self.send_plain(SETUP_PAGE if setup_pending() else LOGIN_PAGE, "text/html; charset=utf-8")
        return False

    def do_GET(self):
        u = urllib.parse.urlsplit(self.path)
        q = urllib.parse.parse_qs(u.query)
        if u.path == "/login.js":
            return self.send_plain(LOGIN_JS, "text/javascript; charset=utf-8")
        if u.path == "/setup.js":
            return self.send_plain(SETUP_JS, "text/javascript; charset=utf-8")
        if u.path == "/api/app/summary":
            try:
                app_key_check(self.client_ip(), self.headers.get("Authorization", ""))
                return self.send_json(app_summary())
            except UserError as e:
                return self.fail(str(e), 429 if "Too many" in str(e) else 401)
            except Exception as e:
                log_line("panel.log", traceback.format_exc())
                return self.fail(f"Server error: {e}", 500)
        if not self.logged_in():
            return
        try:
            if u.path in STATIC:
                f = WEB / STATIC[u.path]
                body = f.read_bytes()
                ctype = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
                         ".css": "text/css; charset=utf-8", ".png": "image/png"}[f.suffix]
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; script-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Referrer-Policy", "no-referrer")
                self.end_headers()
                self.wfile.write(body)
            elif u.path == "/api/status":
                self.send_json(status())
            elif u.path == "/api/config":
                p = load_cfg()
                self.send_json(cfg_public(p))
            elif u.path == "/api/config/raw":
                self.send_json({"text": cfg_text_masked(load_cfg())})
            elif u.path == "/api/keys":
                self.send_json({"keys": keys_list()})
            elif u.path == "/api/backups":
                self.send_json({"backups": list_backups()})
            elif u.path == "/api/chains":
                self.send_json({"chains": chain_list(), "upload": chain_upload_state(), "keeper": keeper_info(),
                                "free": shutil.disk_usage(CHAINS if CHAINS.exists() else ROOT).free})
            elif u.path == "/api/chain/file":
                self.send_chain(q.get("name", [""])[0])
            elif u.path == "/api/export":
                fname, body = export_backup(q.get("stamp", [""])[0])
                self.send_response(200)
                self.send_header("Content-Type", "application/gzip")
                self.send_header("Content-Disposition", f'attachment; filename="{fname}"')
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                self.wfile.write(body)
            elif u.path == "/api/sshkeys":
                self.send_json({"keys": list_ssh_keys()})
            elif u.path == "/api/server":
                self.send_json(server_overview())
            elif u.path == "/api/ssl":
                self.send_json(ssl_status())
            elif u.path == "/api/appkeys":
                self.send_json({"keys": app_key_list()})
            elif u.path == "/api/rewards":
                self.send_json(rewards_info())
            elif u.path == "/api/images":
                self.send_json(images_overview())
            elif u.path == "/api/seeds":
                self.send_json(seed_status())
            elif u.path == "/api/updates":
                self.send_json(update_status(fetch=urllib.parse.parse_qs(u.query).get("fetch") == ["1"]))
            elif u.path == "/api/detect-ip":
                self.send_json({"ip": detect_public_ip()})
            elif u.path.startswith("/api/job/"):
                job = jobs.get(u.path.split("/")[3])
                if not job:
                    return self.fail("That job has ended.", 404)
                self.send_json(job.read(int(q.get("from", ["0"])[0])))
            else:
                self.fail("Not found.", 404)
        except UserError as e:
            self.fail(str(e))
        except Exception as e:
            log_line("panel.log", traceback.format_exc())
            self.fail(f"Server error: {e}", 500)

    def do_POST(self):
        u = urllib.parse.urlsplit(self.path)
        # Requests that change things must come from this page: a custom header (which other sites cannot send
        # without a CORS preflight we never allow), JSON only, and a matching Origin when the browser sends one.
        raw = u.path == "/api/chain/upload"   # blockchain pieces are sent as plain bytes, not JSON
        ctype = self.headers.get("Content-Type", "")
        if self.headers.get("X-XEQM-Panel") != "1" or not ctype.startswith("application/octet-stream" if raw else "application/json"):
            return self.fail("Forbidden.", 403)
        origin = self.headers.get("Origin")
        host = self.headers.get("X-Forwarded-Host") or self.headers.get("Host", "")
        if origin and urllib.parse.urlsplit(origin).netloc != host.split(",")[0].strip():
            return self.fail("Forbidden.", 403)
        if u.path == "/api/login":
            try:
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(min(length, 4096)) or b"{}") if length <= 4096 else {}
                token = try_login(self.client_ip(), str(body.get("user", ""))[:200], str(body.get("password", ""))[:200])
            except UserError as e:
                return self.fail(str(e), 401)
            except ValueError:
                return self.fail("Could not log in.", 400)
            return self.set_cookie_json({"ok": True}, f"{COOKIE}={token}; Path=/; Max-Age={SESSION_SECONDS}; HttpOnly; Secure; SameSite=Strict")
        if u.path == "/api/setup":
            try:
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(min(length, 4096)) or b"{}") if length <= 4096 else {}
                token = try_setup(self.client_ip(), str(body.get("code", ""))[:200], str(body.get("user", ""))[:64],
                                  str(body.get("password", ""))[:400])
            except UserError as e:
                return self.fail(str(e), 401)
            except ValueError:
                return self.fail("Could not save.", 400)
            return self.set_cookie_json({"ok": True}, f"{COOKIE}={token}; Path=/; Max-Age={SESSION_SECONDS}; HttpOnly; Secure; SameSite=Strict")
        if u.path in ("/api/logout", "/api/logout-all"):
            if u.path == "/api/logout-all" and session_ok(self.headers):
                end_all_sessions()
            end_session(self.headers)
            return self.set_cookie_json({"ok": True}, f"{COOKIE}=; Path=/; Max-Age=0; HttpOnly; Secure; SameSite=Strict")
        if not self.logged_in():
            return
        if u.path == "/api/password":
            try:
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length) or b"{}") if length <= 4096 else {}
                return self.send_json(change_login(self.client_ip(), self.headers, str(body.get("current", ""))[:200],
                                                   str(body.get("user", ""))[:64], str(body.get("password", ""))[:400]))
            except UserError as e:
                return self.fail(str(e))
            except ValueError:
                return self.fail("Could not read the request.")
        if raw:
            try:
                q = urllib.parse.parse_qs(u.query)
                arg = lambda k: q.get(k, [""])[0]
                self.send_json(chain_upload_piece(arg("name"), int(arg("total")), int(arg("offset")),
                                                  int(self.headers.get("Content-Length", "0")), self.rfile))
            except UserError as e:
                self.close_connection = True
                self.fail(str(e))
            except (ValueError, OSError) as e:
                self.close_connection = True
                self.fail(f"Upload failed: {e}")
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length > (IMPORT_MAX * 4 // 3 + 4096 if u.path == "/api/import" else 200_000):
                return self.fail("Too large.", 413)
            body = json.loads(self.rfile.read(length) or b"{}")
            if u.path == "/api/action":
                action, slot = str(body.get("action", "")), body.get("slot")
                params = body.get("params") or {}
                confirm = str(body.get("confirm", ""))
                if action in SLOT_ACTIONS:
                    if slot != "all" and not (isinstance(slot, int) and slot in SLOTS):
                        return self.fail("Pick a node.")
                    job = slot_action(action, slot, params, confirm)
                else:
                    job = server_action(action, params, confirm)
                self.send_json({"job": job.id, "title": job.title})
            elif u.path == "/api/import":
                try:
                    data = base64.b64decode(str(body.get("data", "")), validate=True)
                except ValueError:
                    return self.fail("The file did not arrive whole. Try again.")
                self.send_json(import_backup(str(body.get("name", "")), data))
            elif u.path == "/api/chain/delete":
                if body.get("confirm") != "delete":
                    return self.fail("Type delete to confirm.")
                if rj := running_job():
                    return self.fail(f"Wait for \"{rj.title}\" to finish.")
                chain_delete(str(body.get("name", "")))
                self.send_json({"ok": True})
            elif u.path == "/api/backup/delete":
                if body.get("confirm") != "delete":
                    return self.fail("Type delete to confirm.")
                if rj := running_job():
                    return self.fail(f"Wait for \"{rj.title}\" to finish.")
                delete_backup(str(body.get("stamp", "")))
                self.send_json({"ok": True})
            elif u.path.startswith("/api/job/") and u.path.endswith("/stop"):
                job = jobs.get(u.path.split("/")[3])
                if job:
                    job.stop.set()
                    if job.proc and job.proc.poll() is None:
                        job.proc.kill()
                self.send_json({"ok": True})
            elif u.path == "/api/config":
                self.send_json(save_config_form(body))
            elif u.path == "/api/config/raw":
                self.send_json(save_config_raw(str(body.get("text", ""))))
            elif u.path == "/api/appkeys/create":
                host = (self.headers.get("X-Forwarded-Host") or self.headers.get("Host", "")).split(",")[0].strip()
                self.send_json(app_key_create(body.get("name", ""), host))
            elif u.path == "/api/appkeys/revoke":
                self.send_json(app_key_revoke(str(body.get("id", ""))))
            else:
                self.fail("Not found.", 404)
        except UserError as e:
            self.fail(str(e))
        except (ValueError, TypeError):
            self.fail("Bad request.")
        except Exception as e:
            log_line("panel.log", traceback.format_exc())
            self.fail(f"Server error: {e}", 500)


def save_config_form(body):
    with cfg_lock:
        p = load_cfg()
        old = p["telegram"]["token"]
        for sec, values in body.items():
            if sec not in SCHEMA or not isinstance(values, dict):
                continue
            for k, v in values.items():
                if k not in SCHEMA[sec]:
                    continue
                v = str(v).strip()
                if (sec, k) in SECRET and v == "":
                    continue      # empty means keep the saved token
                if (sec, k) in SECRET and v == "-":
                    v = ""        # "-" removes it
                p.set(sec, k, v)
        if body.get("clear_token"):
            p.set("telegram", "token", "")
        notes = body.get("notes") or {}
        for n in SLOTS:
            if name(n) in notes:
                p.set(name(n), "note", str(notes[name(n)]).strip())
        bad = validate(p)
        if bad:
            raise UserError(" ".join(bad))
        save_cfg(p)
        return {"ok": True, "token_changed": p["telegram"]["token"] != old}


def save_config_raw(text):
    with cfg_lock:
        old = load_cfg()
        q = new_parser()
        try:
            q.read_string(text)
        except configparser.Error as e:
            raise UserError(f"The file could not be read: {str(e).splitlines()[0]}")
        unknown = [s for s in q.sections() if s not in SCHEMA and not re.fullmatch(r"sn(0[1-9]|1[0-2])", s)]
        if unknown:
            raise UserError(f"Unknown section(s): {', '.join(unknown)}.")
        for sec, k in SECRET:
            if q.has_section(sec) and q.get(sec, k, fallback="") == MASK:
                q.set(sec, k, old.get(sec, k))
        p = load_cfg()
        for sec in q.sections():
            for k, v in q.items(sec):
                allowed = SCHEMA.get(sec, SLOT_SCHEMA if sec.startswith("sn") else {})
                if k not in allowed:
                    raise UserError(f"Unknown setting [{sec}] {k}.")
                p.set(sec, k, v.strip())
        bad = validate(p)
        if bad:
            raise UserError(" ".join(bad))
        save_cfg(p)
        return {"ok": True}


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True


def main():
    ap = argparse.ArgumentParser(description="XEQM Node Panel")
    ap.add_argument("--init-config", action="store_true", help="create or complete xeqm.cfg, then exit")
    ap.add_argument("--public-ip", default="", help="with --init-config: public IP to save if none is set")
    ap.add_argument("--get", metavar="SECTION.KEY", help="print one config value, then exit")
    ap.add_argument("--set-login", metavar="USER", help="set the panel login (password read from stdin), log out every session, then exit")
    ap.add_argument("--new-setup", action="store_true", help="make a setup code (or use XEQM_SETUP_CODE), remove the login, "
                    "log out every session; prints the code if it was made up here, then exit")
    ap.add_argument("--hash-login", action="store_true", help="turn a plain-text password in panel-login.txt into a hash, then exit")
    ap.add_argument("--install-relay", action="store_true", help="download the Session Router relay package and its base image, then exit")
    a = ap.parse_args()
    if a.install_relay:
        class Out:   # a Job that prints, for init.sh
            stop = threading.Event()
            say = staticmethod(lambda t="": print(t, flush=True))
            cmd = Job.cmd
            proc = None
        out = Out()
        ok = sr_install(out) and out.cmd(["docker", "pull", "-q", SR_BASE], timeout=900) == 0
        sys.exit(0 if ok else 1)
    if a.set_login:
        pw = sys.stdin.readline().strip()
        if not USER_RE.fullmatch(a.set_login) or len(pw) < PASS_MIN:
            sys.exit(f"A user name of 3 to 32 letters or numbers, and a password of at least {PASS_MIN} characters, are needed.")
        write_login(a.set_login, pw)
        SESSIONS_FILE.unlink(missing_ok=True)
        SETUP_FILE.unlink(missing_ok=True)   # a login is set, so first-time setup is over
        drop_setup_note()
        return
    if a.new_setup:
        try:
            code = new_setup_code(os.environ.get("XEQM_SETUP_CODE", "").strip())
        except UserError as e:
            sys.exit(str(e))
        if code:
            print(code)
        return
    if a.hash_login:
        rec = login_record()
        if rec["password"] and not rec["hash"] and rec["user"]:
            write_login(rec["user"], rec["password"])
            print("The panel password is now stored as a hash only.")
        return
    if a.get:
        sec, _, key = a.get.partition(".")
        print(load_cfg().get(sec, key, fallback=""))
        return
    if a.init_config:
        p = load_cfg()
        if a.public_ip and re.fullmatch(IPV4, a.public_ip):
            current = p["server"]["public_ip"]
            if not current:
                p.set("server", "public_ip", a.public_ip)
            elif current != a.public_ip:
                print(f"Note: xeqm.cfg has public_ip {current}, but this server now reports {a.public_ip}. "
                      f"Change it in Settings if the server's IP has changed.")
        save_cfg(p)
        for n in SLOTS:
            data_dir(n).mkdir(parents=True, exist_ok=True)
        for d in (LOGS, KEY_BACKUPS, CHAINS):
            d.mkdir(parents=True, exist_ok=True)
        print(f"Config ready: {CFG}")
        return
    os.umask(0o077)
    for d in (LOGS, KEY_BACKUPS, CHAINS):
        d.mkdir(parents=True, exist_ok=True)
    load_sessions()
    global RUNNING_COMMIT
    RUNNING_COMMIT = git_head() if shutil.which("git") else ""
    threading.Thread(target=scheduler, daemon=True).start()
    srv = Server(LISTEN, Handler)
    print(f"XEQM Node Panel on http://{LISTEN[0]}:{LISTEN[1]}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
