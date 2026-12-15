#!/usr/bin/env python3
"""compute: a small compute broker that shares heavy work between this machine and an optional second one.

Local slots are flock-based semaphores under a state directory. Portable jobs
(those given --sync DIR) can overflow to a remote host over ssh/rsync, where the
same file runs as a helper (`compute.py _remote ...`) that owns the remote slot,
the job and its cleanup. With no remote host configured it is a local scheduler.

Settings come from the `compute` section of the skill's resource profile
(profiles/default.json, or the file named by COMPUTE_PROFILE); see
references/compute.md. Nothing machine-specific lives in this file.

Locks are kernel flocks, so a crashed holder frees its slot automatically; the
JSON sidecars next to each lock only describe the holder for `compute status`.
Python 3.9+, standard library only (the same file is copied to the remote host).
"""
from __future__ import annotations

import argparse
import errno
import fcntl
import hashlib
import json
import math
import shutil
import sqlite3
import statistics
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import os
import platform
import re
import select
import shlex
import signal
import socket
import subprocess
import sys
import threading
import time

VERSION = 1
AGING_SECONDS = 120
PRIORITIES = ("immediate", "interactive", "background", "overnight")
CLASSES = ("heavy", "moderate", "light")
EXIT_BROKER = 125
EXIT_BUSY, EXIT_MEASURING, EXIT_DIRBUSY, EXIT_ABORTED = 75, 76, 77, 78
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
SKILL_PROFILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "profiles", "default.json")


def normalize_arch(value: str | None) -> str | None:
    if not value:
        return None
    v = value.lower()
    return {"aarch64": "arm64", "arm64": "arm64", "x86_64": "x86_64", "amd64": "x86_64", "x64": "x86_64"}.get(v, v)


def this_arch() -> str:
    return normalize_arch(platform.machine()) or "unknown"


def default_balance() -> dict:
    return {
        # Estimated finish time is multiplied by these on the local machine, so ties go local.
        "local_bias": {"interactive": 0.8, "batch": 0.9},
        # Seconds of work on an idle speed-1.0 machine, used when --expect is not given.
        "work_seconds": {"light": 5, "moderate": 60, "heavy": 600},
        "wait_seconds": 0,  # bounded preference for a busy host with known release times
        "sync_default_seconds": 10,       # first-time rsync estimate; later runs use the last measured time
        "cache_seconds": 5,               # how long a remote load sample is reused, across processes
        "recent_seconds": 90,             # recently started jobs' threads count against load until it catches up
        "batch_remote_ratio": 6,          # batch work keeps off a host's interactive reserve unless the other host is this much slower
        "down_seconds": 30,               # skip an unreachable host for this long
    }


def default_machine(entry: dict, local: bool = False) -> dict:
    """Capacity of one machine. Units are a pool; a heavy job takes 2, moderate 1, so the default is one heavy or two moderate."""
    cpus = os.cpu_count() or 4
    base = {
        "slots": {"shared": 2 * max(1, cpus // 4)} if local else {"shared": 2},
        "classes": {"heavy": ["shared", 2], "moderate": ["shared", 1]},
        "jobs": ({"heavy": max(2, cpus - 2), "moderate": max(2, cpus // 3), "light": 2} if local
                 else {"heavy": 8, "moderate": 4, "light": 2}),
        "speed": 1.0,           # relative per-logical-CPU speed; a number, or "auto" to use `compute calibrate`
        "arch": None,           # arm64 | x86_64; local defaults to this machine, remotes to what the host reports
        "adaptive": False,      # scale new jobs to CPU headroom
        "ci_units": 0,          # units reserved per active CI worker
        "max_norm_load": None,  # optional: skip the machine above this load average / CPUs
        "interactive_reserve": 0,  # units batch jobs leave free for latency-sensitive ones
        "command_resources": {},  # command fragments mapped to exclusive resources on this host
    }
    base.update(entry)
    return base


def default_config() -> dict:
    return {
        "state": None,
        "default_host": None,
        "hosts": {},
        "local": default_machine({}, local=True),
        "balance": default_balance(),
        "poll_seconds": 0.5,
        "remote_poll_seconds": 5,
    }


def default_host(entry: dict) -> dict:
    base = default_machine({}, local=False)
    base.update({
        "ssh": None, "python": "python3", "root": "~/compute", "env_dir": None,
        "measure_marker": "~/compute/MEASURING", "path_prepend": ["~/.cargo/bin"],
        "ci_min_units": 0, "github_runners": {},
        "busy_pattern": "Runner.Worker", "pause_commands": [], "resume_commands": [],
    })
    base.update(entry)
    base["ssh"] = base["ssh"] or entry.get("name")
    return base


# Rsync excludes applied to every --sync. Add more per project with a
# `.compute-sync` file in DIR (rsync filter rules, one per line, `+ pat` or
# `- pat`, applied before these) or with --include/--exclude.
DEFAULT_EXCLUDES = [
    "target/", "node_modules/", ".git/", ".cargo-targets/", "/build/", "/out/",
    "/cache/", "/dist/", "/reports/", "/tmp/", ".venv/", "__pycache__/",
    ".pytest_cache/", ".DS_Store", ".next/", ".turbo/",
]
ENV_TEMPLATES = (".env.example", ".env.sample", ".env.template")
PRIVATE_INPUTS = (".env", ".env.*", ".envrc", ".local", ".direnv/")


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------

def log(msg: str) -> None:
    print(f"[compute] {msg}", file=sys.stderr, flush=True)


def die(msg: str, code: int = EXIT_BROKER) -> "None":
    log(msg)
    raise SystemExit(code)


def _profile_path() -> str:
    return os.environ.get("COMPUTE_PROFILE") or SKILL_PROFILE


def check_machine(where: str, m: dict, path: str) -> None:
    """Reject the pre-balancing profile format and malformed capacity settings with a message that says what to change."""
    slots, classes = m["slots"], m["classes"]
    if not isinstance(slots, dict) or not all(isinstance(v, int) and v > 0 for v in slots.values()):
        die(f"profile {path}: {where}.slots must map pool names to positive integers")
    if set(slots) & {"heavy", "moderate"} and any(isinstance(sp, list) and sp and sp[0] not in slots for sp in classes.values()):
        die(f"profile {path}: {where}.slots uses the old separate heavy/moderate pools; use "
            f'slots {{"shared": N}} with classes {{"heavy": ["shared", 2], "moderate": ["shared", 1]}} (units, not jobs)')
    for cls, spec in classes.items():
        if cls not in CLASSES or not (isinstance(spec, list) and len(spec) == 2 and spec[0] in slots and isinstance(spec[1], int)):
            die(f"profile {path}: {where}.classes[{cls!r}] must be [pool, units] naming a pool in {where}.slots")
    sp = m["speed"]
    if sp != "auto" and (isinstance(sp, bool) or not isinstance(sp, (int, float)) or sp <= 0):
        die(f"profile {path}: {where}.speed must be a positive number or \"auto\"")
    m["arch"] = normalize_arch(m["arch"])
    limit = m["max_norm_load"]
    if limit is not None and not (type(limit) in (int, float) and math.isfinite(limit) and limit > 0):
        die(f"profile {path}: {where}.max_norm_load must be a positive number")
    if type(m["ci_units"]) is not int or m["ci_units"] < 0 or type(m["adaptive"]) is not bool:
        die(f"profile {path}: {where} needs nonnegative integer ci_units and boolean adaptive")
    floor, sources = m.get("ci_min_units", 0), m.get("github_runners", {})
    if type(floor) is not int or floor < 0 or (where == "local" and (floor or sources)):
        die(f"profile {path}: ci_min_units and github_runners require a remote host and a nonnegative floor")
    if not isinstance(sources, dict) or (sources and not m["ci_units"]):
        die(f"profile {path}: {where}.github_runners needs a scope map and positive ci_units")
    for scope, names in sources.items():
        if (not re.fullmatch(r"(orgs/[a-zA-Z0-9-]+|repos/[a-zA-Z0-9-]+/[a-zA-Z0-9_.-]+)", scope)
                or scope.split("/")[-1] in (".", "..") or not isinstance(names, list) or not names
                or not all(isinstance(n, str) and n.strip() for n in names) or len(set(names)) != len(names)):
            die(f"profile {path}: {where}.github_runners expects orgs/OWNER or repos/OWNER/REPO and distinct names")
    if any(type(m["jobs"].get(cls)) is not int or m["jobs"][cls] < 1 for cls in CLASSES):
        die(f"profile {path}: {where}.jobs requires positive integer thread counts")
    rules = m["command_resources"]
    if not isinstance(rules, dict) or any(not fragment.strip() for fragment in rules):
        die(f"profile {path}: {where}.command_resources must map non-empty command fragments to resource names")
    try:
        for resource in rules.values():
            safe_name(resource, "resource")
    except ValueError as exc:
        die(f"profile {path}: {where}.command_resources: {exc}")
    m["pools"], m["class_pool"] = slots, classes


def load_config(profile_path: str | None = None) -> dict:
    """Defaults, overlaid by the `compute` section of the resource profile."""
    cfg = default_config()
    path = os.path.realpath(os.path.expanduser(profile_path if profile_path is not None else _profile_path()))
    explicit = profile_path is not None or bool(os.environ.get("COMPUTE_PROFILE"))
    profile = {}
    if explicit or os.path.exists(path):
        try:
            with open(path) as fh:
                profile = json.load(fh)
        except (OSError, ValueError) as exc:
            die(f"bad resource profile {path}: {exc}")
    user = profile.get("compute", {}) if isinstance(profile, dict) else {}
    if not isinstance(user, dict):
        die(f"profile {path}: compute must be an object")
    allowed = {"state", "default_host", "hosts", "local", "balance", "job_limits", "portable_checks",
               "poll_seconds", "remote_poll_seconds"}
    if user.keys() - allowed:
        die(f"profile {path}: unknown compute fields {sorted(user.keys() - allowed)}")
    for key in ("state", "default_host", "poll_seconds", "remote_poll_seconds"):
        if key in user:
            cfg[key] = user[key]
    cfg["portable_checks"] = {}
    checks = user.get("portable_checks", [])
    if not isinstance(checks, list):
        die(f"profile {path}: portable_checks must be a list")
    for check in checks:
        if not isinstance(check, dict) or check.keys() - {"root", "argv", "tools"}:
            die(f"profile {path}: invalid portable_checks entry")
        root, argv, tools = check.get("root"), check.get("argv"), check.get("tools", [])
        if (not isinstance(root, str) or not os.path.isabs(os.path.expanduser(root))
                or not isinstance(argv, list) or not argv or not all(isinstance(a, str) and a for a in argv)
                or not isinstance(tools, list) or not all(isinstance(t, str) and NAME_RE.fullmatch(t) for t in tools)):
            die(f"profile {path}: invalid portable_checks root, argv or tools")
        key = (os.path.normpath(os.path.expanduser(root)), tuple(argv))
        if not NAME_RE.fullmatch(os.path.basename(key[0])):
            die(f"profile {path}: invalid portable_checks project name")
        if key in cfg["portable_checks"]:
            die(f"profile {path}: duplicate portable_checks entry for {root}")
        cfg["portable_checks"][key] = tools
    cfg["job_limits"] = user.get("job_limits", {})
    if not isinstance(cfg["job_limits"], dict):
        die(f"profile {path}: compute.job_limits must be an object")
    for repo, limits in cfg["job_limits"].items():
        if not NAME_RE.fullmatch(repo) or not isinstance(limits, dict):
            die(f"profile {path}: invalid job_limits for {repo!r}")
        for var, cap in limits.items():
            if (not re.fullmatch(r"[A-Z][A-Z0-9_]*_(JOBS|WORKERS|THREADS)", var)
                    or var.startswith("COMPUTE_") or type(cap) is not int or cap < 1):
                die(f"profile {path}: invalid job_limits entry {repo}.{var}")
    if "local" in user:
        cfg["local"] = default_machine(user["local"], local=True)
        cfg["local"]["jobs"] = {**default_machine({}, local=True)["jobs"], **user["local"].get("jobs", {})}
    for key, val in user.get("balance", {}).items():
        if key not in cfg["balance"]:
            die(f"profile {path}: unknown balance field {key!r}")
        cfg["balance"][key] = {**cfg["balance"][key], **val} if isinstance(val, dict) else val
    wait = cfg["balance"]["wait_seconds"]
    if type(wait) not in (int, float) or not 0 <= wait <= 600:
        die(f"profile {path}: balance.wait_seconds must be between 0 and 600")
    for name, entry in user.get("hosts", {}).items():
        safe_name(name, "host")
        cfg["hosts"][name] = default_host(dict(entry, name=name))
        cfg["hosts"][name]["jobs"] = {**default_host({})["jobs"], **entry.get("jobs", {})}
    if cfg["default_host"] is None and len(cfg["hosts"]) == 1:
        cfg["default_host"] = next(iter(cfg["hosts"]))
    if cfg["default_host"] is not None and cfg["default_host"] not in cfg["hosts"]:
        die(f"profile {path}: default_host {cfg['default_host']!r} is not in compute.hosts")
    check_machine("local", cfg["local"], path)
    cfg["local"]["arch"] = cfg["local"]["arch"] or this_arch()
    for hname, h in cfg["hosts"].items():
        check_machine(f"hosts.{hname}", h, path)
        h["env_dir"] = h["env_dir"] or h["root"].rstrip("/") + "/env"
    cfg["profile_path"] = path
    cfg["scratch"] = profile.get("scratch") if isinstance(profile, dict) else None
    cfg["require_mount"] = profile.get("require_mount", True) if isinstance(profile, dict) else True
    return cfg


def state_root(cfg: dict) -> str:
    """COMPUTE_STATE, then compute.state, then <profile scratch>/.compute, then the user's state dir."""
    env = os.environ.get("COMPUTE_STATE")
    if env:
        return os.path.abspath(os.path.expanduser(env))
    if cfg["state"]:
        return os.path.expanduser(cfg["state"])
    if cfg["scratch"]:
        return os.path.join(os.path.expanduser(cfg["scratch"]), ".compute")
    base = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
    return os.path.join(base, "dsstack", "compute")


def queue_identity(cfg: dict, root: str) -> dict:
    return {"profile_path": cfg["profile_path"], "state_root": os.path.realpath(os.path.expanduser(root))}


def queue_description(identity: dict) -> str:
    return f"profile: {identity['profile_path']}, state: {identity['state_root']}"


def ensure_state(root: str, cfg: dict) -> None:
    scratch = cfg["scratch"] and os.path.expanduser(cfg["scratch"])
    if scratch and not os.environ.get("COMPUTE_STATE") and not cfg["state"]:
        if not os.path.isdir(scratch) or (cfg["require_mount"] and not os.path.ismount(scratch)):
            die(f"output root {scratch} is unavailable; refusing to use another disk")
    os.makedirs(root, exist_ok=True)


def atomic_write(path: str, data: dict | str) -> None:
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w") as fh:
        fh.write(data if isinstance(data, str) else json.dumps(data))
    os.replace(tmp, path)


def read_json(path: str):
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def safe_name(value: str, what: str) -> str:
    if not isinstance(value, str) or not NAME_RE.fullmatch(value) or value in (".", ".."):
        raise ValueError(f"unsafe {what} name {value!r}: use letters, digits, . _ - only")
    return value


def fmt_secs(sec: float) -> str:
    sec = int(sec)
    if sec < 60:
        return f"{sec}s"
    if sec < 3600:
        return f"{sec // 60}m{sec % 60:02d}s"
    return f"{sec // 3600}h{(sec % 3600) // 60:02d}m"


def uptime_line() -> str:
    try:
        out = subprocess.run(["uptime"], capture_output=True, text=True, timeout=5).stdout
        return out.strip()
    except Exception as exc:  # pragma: no cover
        return f"unavailable ({exc})"


def pid_alive(pid) -> bool:
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except (PermissionError, ValueError, TypeError):
        return True
    return True


# --------------------------------------------------------------------------
# flock pools (used locally and, via the helper, on the remote host)
# --------------------------------------------------------------------------

class Lease:
    def __init__(self, pool: "Pool", units: list[tuple[int, int]], info: dict):
        self.pool, self.units, self.info = pool, units, info

    @property
    def fds(self) -> list[int]:
        return [fd for _, fd in self.units]

    @property
    def label(self) -> str:
        return ",".join(f"{self.pool.name}.{i}" for i, _ in self.units)

    def release(self) -> None:
        for i, fd in self.units:
            try:
                os.unlink(self.pool.info_path(i))
            except OSError:
                pass
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)  # frees every inherited copy too
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass
        self.units = []


class Pool:
    def __init__(self, root: str, name: str, units: int):
        self.root, self.name, self.units = root, name, int(units)
        os.makedirs(root, exist_ok=True)

    def lock_path(self, i: int) -> str:
        return os.path.join(self.root, f"{self.name}.{i}.lock")

    def info_path(self, i: int) -> str:
        return os.path.join(self.root, f"{self.name}.{i}.info")

    def try_acquire(self, weight: int, info: dict, inheritable: bool = True, reserve: int = 0) -> Lease | None:
        weight = min(weight, self.units)
        mutex = os.open(os.path.join(self.root, f"{self.name}.mutex"), os.O_CREAT | os.O_RDWR, 0o644)
        try:
            fcntl.flock(mutex, fcntl.LOCK_EX)
            # Recheck under the pool mutex. Several schedulers can race on the same CI sample.
            if reserve and self.holders().count(None) < weight + reserve:
                return None
            got: list[tuple[int, int]] = []
            for i in range(self.units):
                fd = os.open(self.lock_path(i), os.O_CREAT | os.O_RDWR, 0o644)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    os.close(fd)
                    continue
                got.append((i, fd))
                if len(got) == weight:
                    break
            if len(got) < weight:
                for _, fd in got:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                    os.close(fd)
                return None
            for i, fd in got:
                os.set_inheritable(fd, inheritable)
                atomic_write(self.info_path(i), dict(info, unit=i, units=[u for u, _ in got]))
            return Lease(self, got, info)
        finally:
            fcntl.flock(mutex, fcntl.LOCK_UN)
            os.close(mutex)

    def holders(self) -> list[dict | None]:
        """Per-unit state: None when free, else the holder's info (flock-verified)."""
        out: list[dict | None] = []
        for i in range(self.units):
            fd = os.open(self.lock_path(i), os.O_CREAT | os.O_RDWR, 0o644)
            try:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    out.append(read_json(self.info_path(i)) or {"unknown": True})
                    continue
                fcntl.flock(fd, fcntl.LOCK_UN)
                out.append(None)  # any sidecar left here is a crashed holder's; it is ignored
            finally:
                os.close(fd)
        return out

    def free_units(self) -> int:
        return sum(1 for h in self.holders() if h is None)


def resource_pool(root: str, name: str) -> Pool:
    return Pool(os.path.join(root, "resources"), name, 1)


def resource_holders(root: str, running: list[dict], rules: dict) -> dict:
    """Use verified locks and recognize matching jobs started by an older helper."""
    holders = {}
    directory = os.path.join(root, "resources")
    if os.path.isdir(directory):
        for file in os.listdir(directory):
            if not file.endswith(".0.lock"):
                continue
            name = file[:-len(".0.lock")]
            if NAME_RE.fullmatch(name):
                holder = resource_pool(root, name).holders()[0]
                if holder is not None:
                    holders[name] = holder
    for job in unique_jobs(running):
        for fragment, name in rules.items():
            if fragment in job.get("cmd", ""):
                holder = holders.setdefault(name, {"legacy_jobs": []})
                if "legacy_jobs" in holder and job.get("id") not in holder["legacy_jobs"]:
                    holder["legacy_jobs"].append(job.get("id"))
    return holders


def job_resources(argv: list[str], requested: str | None, machine: dict) -> list[str]:
    declared = {name for fragment, name in machine["command_resources"].items()
                if any(fragment in arg for arg in argv)}
    if requested:
        declared.add(requested)
    return sorted(declared)


def try_resources(root: str, names: list[str], info: dict, inheritable: bool) -> tuple[list[Lease], str | None]:
    leases = []
    try:
        for name in names:
            lease = resource_pool(root, name).try_acquire(1, info, inheritable=inheritable)
            if lease is None:
                return [], name
            leases.append(lease)
        return leases, None
    finally:
        if len(leases) != len(names):
            for acquired in reversed(leases):
                acquired.release()


# --------------------------------------------------------------------------
# waiter queue (local FIFO per class); liveness == waiter holds a flock
# --------------------------------------------------------------------------

def queue_key(info: dict, name: str, now: float) -> tuple:
    # Older clients without a priority keep their place. Ties use original FIFO order.
    priority = info.get("priority")
    level = PRIORITIES.index(priority) if priority in PRIORITIES else 0
    age = int(max(0, now - info.get("since", now)) // AGING_SECONDS)
    return max(0, level - age), name


class Waiter:
    def __init__(self, root: str, pool: str, info: dict):
        self.dir = os.path.join(root, "queue", pool)
        os.makedirs(self.dir, exist_ok=True)
        self.path = os.path.join(self.dir, f"{time.time_ns():020d}-{os.getpid()}.json")
        self.fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o644)
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        self.info = dict(info)
        atomic_write_fd(self.fd, json.dumps(info))

    def update(self, **fields) -> None:
        if any(self.info.get(k) != v for k, v in fields.items()):
            self.info.update(fields)
            atomic_write_fd(self.fd, json.dumps(self.info))

    def ahead(self) -> int:
        """Count live local competitors ahead of this job after priority aging."""
        now = time.time()
        key = queue_key(self.info, os.path.basename(self.path), now)
        n = 0
        for name in os.listdir(self.dir):
            full = os.path.join(self.dir, name)
            if full != self.path and waiter_alive(full):
                other = read_json(full) or {}
                if other.get("contending", True) and queue_key(other, name, now) < key:
                    n += 1
        return n

    def close(self) -> None:
        try:
            os.unlink(self.path)
        except OSError:
            pass
        try:
            fcntl.flock(self.fd, fcntl.LOCK_UN)
            os.close(self.fd)
        except OSError:
            pass


def atomic_write_fd(fd: int, text: str) -> None:
    os.ftruncate(fd, 0)
    os.pwrite(fd, text.encode(), 0)


def waiter_alive(path: str) -> bool:
    try:
        fd = os.open(path, os.O_RDWR)
    except OSError:
        return False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        # Unlocked: dead waiter. Give a just-created file a moment before pruning.
        try:
            if time.time() - os.fstat(fd).st_mtime > 5:
                os.unlink(path)
                return False
        except OSError:
            return False
        return True
    finally:
        os.close(fd)


def list_waiters(root: str, pool: str) -> list[dict]:
    d = os.path.join(root, "queue", pool)
    out = []
    if not os.path.isdir(d):
        return out
    for name in sorted(os.listdir(d)):
        full = os.path.join(d, name)
        if waiter_alive(full):
            info = read_json(full) or {}
            out.append(info)
    return out


# --------------------------------------------------------------------------
# measurement windows
# --------------------------------------------------------------------------

def local_marker_path(root: str, host: str) -> str:
    return os.path.join(root, "measure", f"{host}.json")


DEFAULT_WINDOW_SECONDS = 3 * 3600
ONE_SHOT_SHELLS = {"sh", "bash", "zsh", "dash", "fish", "ksh"}


def parse_duration(text: str) -> float:
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([smh])", text.strip())
    if not m:
        raise ValueError(f"duration {text!r} needs a unit: 90s, 45m or 3h")
    return float(m.group(1)) * {"s": 1, "m": 60, "h": 3600}[m.group(2)]


def proc_start(pid) -> str | None:
    """Start time of a process, to tell it from a later process that reused the pid."""
    try:
        out = subprocess.run(["ps", "-o", "lstart=", "-p", str(int(pid))], capture_output=True, text=True, timeout=5)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    return out.stdout.strip() or None


def proc_name(pid) -> str:
    try:
        out = subprocess.run(["ps", "-o", "comm=", "-p", str(int(pid))], capture_output=True, text=True, timeout=5)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return ""
    return os.path.basename(out.stdout.strip()).lstrip("-")


def window_info(reason: str, max_seconds: float, owner_pid) -> dict:
    now = time.time()
    return {"reason": reason, "since": now, "since_human": time.strftime("%Y-%m-%d %H:%M:%S %Z", time.localtime(now)),
            "by": os.environ.get("USER", ""), "owner_host": socket.gethostname(), "owner_pid": owner_pid,
            "owner_start": proc_start(owner_pid) if owner_pid else None, "max_seconds": max_seconds,
            "expires": now + max_seconds}


def window_status(marker: dict, now: float | None = None, check_owner: bool = True) -> dict:
    """Is a measurement window still in force? The owner's pid is checked only on the host it was recorded on;
    elsewhere, or when no owner was recorded, only the maximum duration applies."""
    now = now or time.time()
    expires = marker.get("expires") or (marker.get("since", now) + DEFAULT_WINDOW_SECONDS)
    pid, owner = marker.get("owner_pid"), "untracked"
    if pid and marker.get("owner_host") == socket.gethostname() and check_owner:
        start = marker.get("owner_start")
        owner = "alive" if pid_alive(pid) and (not start or proc_start(pid) == start) else "exited"
    elif pid:
        owner = "unknown (owner is on another host)"
    status = {"owner": owner, "remaining": expires - now, "ended": None}
    if owner == "exited":
        status["ended"] = f"owner pid {pid} exited"
    elif now > expires:
        status["ended"] = f"past its {fmt_secs(marker.get('max_seconds') or DEFAULT_WINDOW_SECONDS)} maximum"
    return status


def describe_window(marker: dict) -> str:
    st = window_status(marker)
    owner = f"pid {marker.get('owner_pid')} on {marker.get('owner_host')}: {st['owner']}" if marker.get("owner_pid") else "no owner tracked"
    return (f"\"{marker.get('reason', '')}\" since {marker.get('since_human', '?')}, owner {owner}, "
            f"{'ends in ' + fmt_secs(st['remaining']) if st['remaining'] > 0 else 'past its maximum'}")


def measuring(root: str, host: str) -> dict | None:
    """The host's window marker, or None. A window whose owner is gone or that outlived its maximum is cleared here."""
    marker = read_json(local_marker_path(root, host))
    if not marker:
        return None
    st = window_status(marker)
    if st["ended"]:
        log(f"measurement window on {host} ended ({st['ended']}); markers cleared")
        try:
            os.unlink(local_marker_path(root, host))
        except OSError:
            pass
        forget_sample(root, host)
        return None
    return marker


# --------------------------------------------------------------------------
# project / directory naming
# --------------------------------------------------------------------------

# Only known tool and action names can appear in persistent history.
BUILD_TOOLS = frozenset("cargo cmake ctest docker forge go gradle make ninja node npm pnpm python3 "
                        "pytest swift xcodebuild yarn".split())
ACTIONS = frozenset("build check test clippy nextest lint verify coverage run fmt install".split())


def workload_label(argv: list[str]) -> str:
    digest = hashlib.sha256(json.dumps(argv).encode()).hexdigest()[:16]
    tool = os.path.basename(argv[0])
    if tool not in BUILD_TOOLS and tool not in ("sh", "bash", "zsh"):
        return digest
    action = "-" + argv[1] if len(argv) > 1 and argv[1] in ACTIONS else ""
    return f"{tool}{action}-{digest}"


def checkout_name(directory: str) -> str | None:
    """Report the checkout, even from a subpackage. Leave remote sync/env keys alone."""
    path = os.path.realpath(directory)
    worktrees = os.path.expanduser("~/Workspaces/worktrees/")
    if path.startswith(worktrees):
        return path[len(worktrees):].split(os.sep)[0]
    while os.path.dirname(path) != path:
        marker = os.path.join(path, ".git")
        if os.path.isfile(marker):
            try:
                with open(marker, errors="replace") as fh:
                    pointer = fh.readline(4096).strip()
                if pointer.startswith("gitdir: "):
                    admin = os.path.realpath(os.path.join(path, pointer[8:]))
                    common = os.path.dirname(os.path.dirname(admin))
                    if (os.path.basename(os.path.dirname(admin)) == "worktrees"
                            and os.path.basename(common) == ".git" and os.path.isdir(admin)):
                        return os.path.basename(os.path.dirname(common))
            except OSError:
                pass
        if os.path.exists(marker):
            return os.path.basename(path)
        path = os.path.dirname(path)
    return None


def derive_names(sync_dir: str, project: str | None, name: str | None) -> tuple[str, str]:
    d = os.path.realpath(sync_dir)
    home = os.path.expanduser("~")
    ws = os.path.join(home, "Workspaces")
    wt = os.path.join(ws, "worktrees")
    p, n = project, name
    if d.startswith(wt + os.sep):
        parts = d[len(wt) + 1:].split(os.sep)
        p = p or parts[0]
        n = n or ("-".join(parts[1:]) or parts[0])
    elif d.startswith(ws + os.sep):
        parts = d[len(ws) + 1:].split(os.sep)
        p = p or parts[0]
        n = n or ("-".join(parts[1:]) or parts[0])
    else:
        p = p or os.environ.get("COMPUTE_PROJECT") or os.path.basename(os.path.dirname(d)) or "adhoc"
        n = n or os.path.basename(d)
    return safe_name(p, "project"), safe_name(n, "dir")


# --------------------------------------------------------------------------
# remote helper (runs on the remote host as `compute.py _remote <cmd>`)
# --------------------------------------------------------------------------

def self_hash() -> str:
    with open(os.path.abspath(__file__), "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


def _rhome() -> str:
    return os.path.expanduser("~")


_RROOT = ["~/compute"]  # set per request by cmd_remote


def _rbase() -> str:
    return os.path.abspath(os.path.expanduser(_RROOT[0]))


def _expand(path: str) -> str:
    return os.path.expanduser(path)


def memory_pressure() -> str:
    if sys.platform == "darwin":
        try:
            value = subprocess.check_output(["/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level"],
                                            text=True, timeout=1, stderr=subprocess.DEVNULL).strip()
            return {"1": "normal", "2": "warning", "4": "critical"}.get(value, "unknown")
        except (OSError, subprocess.SubprocessError):
            pass
    return "unknown"


def machine_facts() -> dict:
    try:
        load = os.getloadavg()
    except OSError:
        load = (0.0, 0.0, 0.0)
    return {"load1": load[0], "load5": load[1], "cpus": os.cpu_count() or 1, "arch": this_arch()}


def bench(seconds: float = 1.0) -> float:
    """Single-thread integer/dict/float mix per CPU-second (process time, so a busy host is not penalised for waiting)."""
    import math
    start = time.process_time()
    done, x, acc, table = 0, 1, 0.0, {}
    while time.process_time() - start < seconds:
        for i in range(20000):
            x = (x * 1103515245 + 12345) & 0x7FFFFFFF
            table[x & 1023] = table.get(x & 1023, 0) + (x % 7)
            acc += math.sqrt(i + 1)
        done += 20000
    return done / max(time.process_time() - start, 1e-6)


def remote_bench(req: dict) -> dict:
    return {"score": bench(float(req.get("seconds", 1.0))), **machine_facts()}


def remote_command_resources(req: dict) -> dict:
    path = os.path.join(_rbase(), "command-resources.json")
    host_rules = read_json(path)
    if host_rules is None and os.path.exists(path):
        raise ValueError(f"invalid host resource policy: {path}")
    rules = {**req.get("command_resources", {}), **(host_rules or {})}
    for name in rules.values():
        safe_name(name, "resource")
    return rules


def worker_limits(env: dict, jobs: int, extra: dict) -> dict:
    """Keep stricter user limits. Several tools interpret zero as all CPUs."""
    limits = {}
    for key in {"CARGO_BUILD_JOBS", "RUST_TEST_THREADS", "RAYON_NUM_THREADS",
                "CMAKE_BUILD_PARALLEL_LEVEL", "CTEST_PARALLEL_LEVEL", "VITEST_MAX_WORKERS",
                "GOMAXPROCS", *extra}:
        cap = min(jobs, extra.get(key, jobs))
        value = env.get(key, "")
        if re.fullmatch(r"[1-9][0-9]{0,8}", value):
            cap = min(cap, int(value))
        limits[key] = str(cap)
    return limits


def remote_limits(ctx: dict, jobs: int) -> dict:
    # Forward only numeric ceilings. The remote environment may tighten these further.
    return {k: int(v) for k, v in worker_limits(os.environ, jobs, ctx.get("job_limits", {})).items()}


def job_environment(req: dict, project: str, dirname: str, slot: str) -> tuple[dict, list]:
    """Use the same environment and setup scripts during readiness checks and execution."""
    base = _rbase()
    env = dict(os.environ)
    paths = [os.path.expanduser(p) for p in req.get("path_prepend", [])]
    env["PATH"] = ":".join(paths + [env.get("PATH", "/usr/bin:/bin")])
    env.update({
        "COMPUTE_JOBS": str(req["jobs"]), "COMPUTE_CLASS": req["class"], "COMPUTE_HOST": req.get("host", "remote"),
        "COMPUTE_PROJECT": project, "COMPUTE_DIRNAME": dirname, "COMPUTE_SLOT": slot,
        "COMPUTE_JOBDIR": os.path.join(base, "jobs", project, dirname),
        "CARGO_TARGET_DIR": os.path.join(base, "cargo", project, dirname),
        "TMPDIR": os.path.join(base, "tmp", project, dirname),
    })
    limits = worker_limits(env, req["jobs"], req.get("job_limits", {}))
    env.update(limits)
    envdir = _expand(req.get("env_dir") or os.path.join(base, "env"))
    env_files = [os.path.join(envdir, "default.sh"), os.path.join(envdir, project + ".sh")]
    # Project setup may export its own worker counts. Reapply the ceilings after sourcing it.
    wrapper = """
set -a
while [ "$1" != "--" ]; do [ -f "$1" ] && . "$1"; shift; done
shift
set +a
export COMPUTE_JOBS="$1"
shift
while [ "$1" != "--" ]; do
    if ! [[ ${!1} =~ ^[1-9][0-9]{0,8}$ ]] || (( ${!1} > $2 )); then
        export "$1=$2"
    else
        export "$1"
    fi
    shift 2
done
shift
exec "$@"
"""
    pairs = [item for pair in limits.items() for item in pair]
    return env, ["/bin/bash", "-c", wrapper, "bash", *env_files, "--", str(req["jobs"]), *pairs, "--"]


def remote_tools(req: dict) -> dict:
    env, wrapper = job_environment(req, safe_name(req["project"], "project"), safe_name(req["dir"], "dir"), "probe")
    script = 'for tool in "$@"; do type -P "$tool" >/dev/null || echo "$tool"; done'
    check = subprocess.run([*wrapper, "/bin/bash", "-c", script, "bash", *req["tools"]],
                           env=env, capture_output=True, text=True, timeout=10)
    if check.returncode:
        return {"error": "project environment failed"}
    return {"missing": [tool for tool in req["tools"] if tool in check.stdout.splitlines()]}


def remote_probe(req: dict) -> dict:
    base = _rbase()
    out: dict = {"hash": self_hash(), "home": _rhome(), "pools": {}, "running": []}
    pattern = req.get("busy_pattern") or ""
    for pname, units in req.get("pools", {}).items():
        pool = Pool(os.path.join(base, "slots"), pname, units)
        holders = pool.holders()
        out["pools"][pname] = {"units": units, "free": sum(1 for h in holders if h is None)}
        seen = set()
        for h in holders:
            if h and h.get("id") not in seen:
                seen.add(h.get("id"))
                out["running"].append(h)
    out["resources"] = resource_holders(base, out["running"], remote_command_resources(req))
    marker = req.get("marker")
    out["measuring"] = read_json(_expand(marker)) if marker else None
    out["load"] = uptime_line()
    out.update(machine_facts())
    if req.get("adaptive"):
        out["memory_pressure"] = memory_pressure()
    try:
        ps = subprocess.run(["ps", "-axo", "pid,user,command"], capture_output=True, text=True, timeout=10).stdout
        out["ci_workers"] = [ln.strip()[:160] for ln in ps.splitlines() if pattern and pattern in ln]
    except Exception:
        out["ci_workers"] = []
    return out


def remote_measure(req: dict) -> dict:
    marker = _expand(req["marker"])
    action = req["action"]
    if action == "begin":
        os.makedirs(os.path.dirname(marker), exist_ok=True)
        existing = read_json(marker)
        if existing and not req.get("force"):
            return {"ok": False, "existing": existing}
        atomic_write(marker, req["info"])
        return {"ok": True}
    if action == "end":
        try:
            os.unlink(marker)
        except FileNotFoundError:
            pass
        return {"ok": True}
    return {"ok": False, "error": "bad action"}


def remote_result(req: dict) -> dict:
    rec = read_json(os.path.join(_rbase(), "runs", safe_name(req["id"], "id") + ".json"))
    if not rec:
        return {"state": "unknown"}
    if rec.get("state") == "running" and not pid_alive(rec.get("pid")):
        return {"state": "unknown", "note": "helper gone without result"}
    return rec


def remote_kill(req: dict) -> dict:
    rec = read_json(os.path.join(_rbase(), "runs", safe_name(req["id"], "id") + ".json"))
    if rec and rec.get("state") == "running" and pid_alive(rec.get("pid")):
        os.kill(int(rec["pid"]), signal.SIGTERM)
        return {"killed": True}
    return {"killed": False}


def kill_group(proc: subprocess.Popen, sig=signal.SIGTERM, grace: float = 10.0) -> None:
    """Signal a job's process group; escalate to SIGKILL after `grace` seconds."""
    try:
        os.killpg(proc.pid, sig)
    except (ProcessLookupError, PermissionError):
        return

    def reaper():
        end = time.time() + grace
        while time.time() < end:
            if proc.poll() is not None:
                return
            time.sleep(0.2)
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass

    threading.Thread(target=reaper, daemon=True).start()


def artifact_snapshot(base: str, paths: list[str]) -> dict:
    """Track output files in a reused checkout. Avoid following links at any level."""
    snapshot = {}
    if paths:
        base = os.path.realpath(base)
        for path in paths:
            full = os.path.join(base, path)
            if os.path.realpath(full) != full:
                continue
            try:
                stat = os.stat(full)
            except OSError:
                continue
            if os.path.isfile(full):
                snapshot[path] = (stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size)
            elif os.path.isdir(full):
                snapshot[path] = None  # Changing a child need not change the directory timestamp.
    return snapshot


def available_artifacts(base: str, paths: list[str], before: dict) -> list[str]:
    after = artifact_snapshot(base, paths)
    return [p for p, stamp in after.items() if stamp is None or stamp != before.get(p)]


def remote_run(req: dict) -> int:
    """Acquire slot+dir, report READY, wait for GO, run the job. See protocol in the module docs."""
    def say(tag: str, payload: dict) -> None:
        sys.stdout.write(f"{tag} {json.dumps(payload)}\n")
        sys.stdout.flush()

    def active_marker():
        marker = req.get("marker")
        current = read_json(_expand(marker)) if marker and not req.get("ignore_measure") else None
        return current if current and not window_status(current, check_owner=False)["ended"] else None

    try:
        project = safe_name(req["project"], "project")
        dirname = safe_name(req["dir"], "dir")
        job_id = safe_name(req["id"], "id")
        rules = remote_command_resources(req)
        resources = set(job_resources(req["argv"], None, {"command_resources": rules}))
        resources.update(safe_name(name, "resource") for name in req.get("resources", []))
        resources = sorted(resources)
    except ValueError as exc:
        say("ERROR", {"error": str(exc)})
        return EXIT_BROKER
    base = _rbase()
    cls = req["class"]
    lease = None
    resource_leases = []
    dirlock = None
    try:
        if cls != "light":
            mk = active_marker()
            if mk:
                say("BUSY", {"reason": "measuring", "marker": mk})
                return EXIT_MEASURING
            pool = Pool(os.path.join(base, "slots"), req["pool"], req["units"])
            info = {"id": job_id, "project": project, "dir": dirname, "class": cls,
                    "cmd": req.get("cmd", ""), "pid": os.getpid(), "start": time.time(), "host": "remote",
                    "expected": req.get("expected"), "weight": req["weight"], "pool": req["pool"],
                    "threads": int(req.get("jobs", 1)), "resources": resources}
            if resources:
                running = [holder for holder in pool.holders() if holder] if rules else []
                busy = resource_holders(base, running, rules)
                blocked = next((name for name in resources if name in busy), None)
                if blocked is None:
                    resource_leases, blocked = try_resources(base, resources, info, inheritable=False)
                if blocked is not None:
                    say("BUSY", {"reason": f"resource busy: {blocked}"})
                    return EXIT_BUSY
            lease = pool.try_acquire(int(req["weight"]), info, inheritable=False,
                                     reserve=req.get("ci_reserved", 0))
            if lease is None:
                say("BUSY", {"reason": "full", "running": [h for h in pool.holders() if h]})
                return EXIT_BUSY
            mk = active_marker()
            if mk:
                say("BUSY", {"reason": "measuring", "marker": mk})
                return EXIT_MEASURING
        locks = os.path.join(base, "locks")
        os.makedirs(locks, exist_ok=True)
        dirlock = os.open(os.path.join(locks, f"{project}.{dirname}.lock"), os.O_CREAT | os.O_RDWR, 0o644)
        try:
            fcntl.flock(dirlock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            say("BUSY", {"reason": "dirbusy"})
            return EXIT_DIRBUSY
        jobdir = os.path.join(base, "jobs", project, dirname)
        tmpdir = os.path.join(base, "tmp", project, dirname)
        cargo = os.path.join(base, "cargo", project, dirname)
        for d in (jobdir, tmpdir, cargo, os.path.join(base, "runs")):
            os.makedirs(d, exist_ok=True)
        say("READY", {"jobdir": jobdir, "home": _rhome(), "slot": lease.label if lease else "light"})

        line = sys.stdin.readline()
        if line.strip() != "GO":
            return EXIT_ABORTED

        cwd = os.path.normpath(os.path.join(jobdir, req.get("cwd_rel") or "."))
        if not (cwd == jobdir or cwd.startswith(jobdir + os.sep)):
            say("ERROR", {"error": "cwd escapes job dir"})
            return EXIT_BROKER
        os.makedirs(cwd, exist_ok=True)
        env, wrapper = job_environment(req, project, dirname, lease.label if lease else "light")
        argv = [*wrapper, *req["argv"]]

        runs = os.path.join(base, "runs", job_id + ".json")
        artifacts = req.get("artifacts", [])
        before = artifact_snapshot(jobdir, artifacts)
        atomic_write(runs, {"state": "running", "pid": os.getpid(), "start": time.time()})
        try:
            proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, start_new_session=True)
        except OSError as exc:
            atomic_write(runs, {"state": "done", "rc": 127, "error": str(exc)})
            sys.stderr.write(f"compute: cannot start job: {exc}\n")
            return 127

        stop = {"sig": None}

        def on_signal(signum, _frame):
            stop["sig"] = signum
            kill_group(proc, signal.SIGTERM)

        for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(s, on_signal)

        def watch_stdin():  # EOF means the client went away (Ctrl-C, ssh death)
            try:
                while os.read(0, 4096):
                    pass
            except OSError:
                pass
            stop["sig"] = stop["sig"] or signal.SIGHUP
            kill_group(proc, signal.SIGTERM)

        threading.Thread(target=watch_stdin, daemon=True).start()
        rc = proc.wait()
        rc = 128 - rc if rc < 0 else rc
        atomic_write(runs, {"state": "done", "rc": rc, "end": time.time(), "killed_by": stop["sig"],
                            "artifacts": available_artifacts(jobdir, artifacts, before)})
        return rc
    finally:
        if lease:
            lease.release()
        for resource_lease in reversed(resource_leases):
            resource_lease.release()
        if dirlock is not None:
            try:
                fcntl.flock(dirlock, fcntl.LOCK_UN)
                os.close(dirlock)
            except OSError:
                pass


def cmd_remote(argv: list[str]) -> int:
    sub = argv[0] if argv else ""
    if sub == "hash":
        print(self_hash())
        return 0
    req = json.loads(sys.stdin.readline() or "{}")
    _RROOT[0] = req.get("root", _RROOT[0])
    if sub == "run":
        return remote_run(req)
    handlers = {"tools": remote_tools, "probe": remote_probe, "bench": remote_bench, "measure": remote_measure, "result": remote_result, "kill": remote_kill}
    if sub in handlers:
        print(json.dumps(handlers[sub](req)))
        return 0
    print(f"unknown remote command {sub}", file=sys.stderr)
    return 2


# --------------------------------------------------------------------------
# remote client (runs on this machine)
# --------------------------------------------------------------------------

class Remote:
    def __init__(self, cfg: dict, host: str, root: str):
        self.cfg, self.host, self.root = cfg, host, root
        h = cfg["hosts"].get(host)
        if not h:
            die(f"unknown host {host!r}; configured: {', '.join(cfg['hosts'])}")
        self.h = h
        self.ssh_bin = os.environ.get("COMPUTE_SSH", "ssh")
        self.ssh_opts = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
                         "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4"]
        self.base = h["root"].rstrip("/")
        # Older queued clients may still refresh their helper at bin/compute.py.
        # Keep queued v1 clients from replacing a helper between the tool probe and GO.
        self.helper = self.base + "/bin/compute-resources-v2.py"
        self.ready = False

    def ssh_argv(self, remote_cmd: str) -> list[str]:
        return [self.ssh_bin, *self.ssh_opts, self.h["ssh"], remote_cmd]

    @staticmethod
    def rq(path: str) -> str:
        """Quote a remote path but keep a leading ~/ expandable by the remote shell."""
        return "~/" + shlex.quote(path[2:]) if path.startswith("~/") else shlex.quote(path)

    def helper_cmd(self, sub: str) -> str:
        return f"{shlex.quote(self.h['python'])} {self.rq(self.helper)} _remote {sub}"

    def req(self, **extra) -> dict:
        return {"root": self.base, "env_dir": self.h["env_dir"], **extra}

    def call(self, sub: str, req: dict, timeout: float = 30) -> dict | None:
        try:
            cp = subprocess.run(self.ssh_argv(self.helper_cmd(sub)), input=json.dumps(req) + "\n",
                                capture_output=True, text=True, timeout=timeout)
        except (subprocess.TimeoutExpired, OSError):
            return None
        if cp.returncode != 0:
            return None
        try:
            return json.loads(cp.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            return None

    def ensure_helper(self) -> bool:
        if self.ready:
            return True
        mine = self_hash()
        try:
            cp = subprocess.run(self.ssh_argv(self.helper_cmd("hash")), capture_output=True, text=True, timeout=30)
        except (subprocess.TimeoutExpired, OSError):
            return False
        if cp.returncode == 0 and cp.stdout.strip() == mine:
            self.ready = True
            return True
        try:
            with open(os.path.abspath(__file__), "rb") as fh:
                data = fh.read()
            h = self.rq(self.helper)
            cp = subprocess.run(self.ssh_argv(f"mkdir -p {self.rq(self.base + '/bin')} && cat > {h}.new.$$ && mv {h}.new.$$ {h}"),
                                input=data, capture_output=True, timeout=60)
        except (subprocess.TimeoutExpired, OSError):
            return False
        self.ready = cp.returncode == 0
        return self.ready

    def probe(self) -> dict | None:
        if not self.ensure_helper():
            return None
        return self.call("probe", self.req(pools=self.h["pools"], marker=self.h.get("measure_marker"),
                                           busy_pattern=self.h.get("busy_pattern"), adaptive=self.h["adaptive"],
                                           command_resources=self.h["command_resources"]))

    def rsync_e(self) -> str:
        return " ".join(shlex.quote(x) for x in [self.ssh_bin, *self.ssh_opts])

    def run_request(self, ctx: dict) -> dict:
        pool, weight = self.h["class_pool"].get(ctx["class"], [None, 0])
        return self.req(**{
            "id": ctx["id"], "project": ctx["project"], "dir": ctx["dirname"], "class": ctx["class"],
            "pool": pool, "units": self.h["pools"].get(pool, 0), "weight": weight,
            "argv": ctx["argv"], "cmd": ctx["cmd"], "cwd_rel": ctx.get("cwd_rel", "."),
            "artifacts": ctx.get("artifacts", []),
            "job_limits": remote_limits(ctx, ctx["threads"]),
            "jobs": ctx["threads"], "expected": ctx["expected"], "host": self.host,
            "ci_reserved": ctx["ci_reserved"],
            "marker": self.h.get("measure_marker"), "ignore_measure": ctx.get("ignore_measure", False),
            "path_prepend": self.h.get("path_prepend", []),
            "resources": ctx.get("resources", {}).get(self.host, []), "command_resources": self.h["command_resources"],
        })


class RemoteInterrupted(Exception):
    pass


def sync_filters(sync_dir: str, includes: list[str], excludes: list[str]) -> list[str]:
    rules: list[str] = []
    for pat in includes:
        rules.append(f"--include={pat}")
    for pat in excludes:
        rules.append(f"--exclude={pat}")
    extra = os.path.join(sync_dir, ".compute-sync")
    if os.path.isfile(extra):
        with open(extra) as fh:
            for line in fh:
                line = line.strip()
                if line and not line.startswith("#"):
                    rules.append(f"--filter={line}")
    # Project filters can exclude templates too. Hide private inputs on the
    # sender only so --delete can remove prior copies in the builder's mirror.
    rules.extend(f"--include={pat}" for pat in ENV_TEMPLATES)
    rules.extend(f"--filter=H {pat}" for pat in PRIVATE_INPUTS)
    rules += [f"--exclude={pat}" for pat in DEFAULT_EXCLUDES]
    return rules


def run_remote(remote: Remote, ctx: dict, args) -> tuple[str, int, str]:
    """One remote attempt. Returns (status, rc, detail): status in ran|busy|unreachable|error."""
    if not remote.ensure_helper():
        return "unreachable", 0, "ssh/helper install failed"
    req = remote.run_request(ctx)
    proc = subprocess.Popen(remote.ssh_argv(remote.helper_cmd("run")), stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, text=False)
    interrupted = {"sig": None}
    old = {}

    def on_signal(signum, _frame):
        interrupted["sig"] = signum
        try:
            proc.stdin.close()
        except Exception:
            pass
        try:
            proc.terminate()
        except Exception:
            pass

    def abort_remote():
        remote.call("kill", remote.req(id=ctx["id"]), timeout=10)

    def read_line(timeout: float) -> str:
        end = time.time() + timeout
        buf = b""
        fd = proc.stdout.fileno()
        while time.time() < end and not buf.endswith(b"\n"):
            if interrupted["sig"]:
                raise RemoteInterrupted()
            r, _, _ = select.select([fd], [], [], 0.5)
            if r:
                ch = os.read(fd, 1)
                if not ch:
                    break
                buf += ch
        return buf.decode(errors="replace").strip()

    for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        old[s] = signal.signal(s, on_signal)
    try:
        try:
            proc.stdin.write((json.dumps(req) + "\n").encode())
            proc.stdin.flush()
            first = read_line(45)
        except (BrokenPipeError, OSError):
            first = ""
        if not first:
            proc.kill()
            proc.wait()
            return "unreachable", 0, "no response from remote helper"
        tag, _, payload = first.partition(" ")
        try:
            data = json.loads(payload) if payload else {}
        except ValueError:
            data = {}
        if tag == "BUSY":
            proc.wait()
            return "busy", 0, data.get("reason", "busy")
        if tag != "READY":
            proc.wait()
            return "error", EXIT_BROKER, f"remote said: {first[:200]}"
        jobdir = data["jobdir"]
        if ctx.get("on_ready"):
            ctx["on_ready"]()
        ctx["queued"] = time.monotonic() - ctx["started"]
        log(f"{ctx['host']}: slot {data.get('slot')} held; syncing")
        if ctx.get("sync_dir"):
            started = time.time()
            try:
                rc = rsync_up(remote, ctx, jobdir)
            except (OSError, UnicodeError) as exc:
                proc.stdin.close()
                proc.wait()
                return "error", EXIT_BROKER, f"source sync failed: {exc}"
            if rc:
                proc.stdin.close()
                proc.wait()
                return "error", EXIT_BROKER, f"source sync failed (rsync exit {rc}); job did not run"
            ctx["sync_seconds"] = time.time() - started
            if ctx.get("state_root"):
                record_sync(ctx["state_root"], sync_key(ctx["host"], ctx.get("project"), ctx.get("dirname")),
                            time.time() - started)
        try:
            proc.stdin.write(b"GO\n")
            proc.stdin.flush()
        except (BrokenPipeError, OSError):
            proc.wait()
            # GO may already have reached the builder. Never dispatch twice.
            return "ran", 255, "connection lost sending GO; remote job outcome unknown"
        log(f"{ctx['host']}: running ({ctx['class']}, COMPUTE_JOBS={req['jobs']}) in {jobdir}")

        def pump():
            out = sys.stdout.buffer
            while True:
                chunk = proc.stdout.read1(65536)
                if not chunk:
                    return
                out.write(chunk)
                out.flush()

        t = threading.Thread(target=pump, daemon=True)
        t.start()
        while proc.poll() is None:
            if interrupted["sig"]:
                break
            time.sleep(0.1)
        if interrupted["sig"]:
            log("interrupted; stopping the remote job")
            abort_remote()
            try:
                proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                proc.kill()
            return "ran", 128 + interrupted["sig"], "interrupted"
        t.join(timeout=5)
        rc = proc.returncode
        if rc == 255:  # ssh itself failed after start: ask the remote what happened
            rc2, note = fetch_result(remote, ctx["id"])
            if rc2 is None:
                return "ran", 255, "connection lost; remote job outcome unknown"
            rc, detail = rc2, note
        else:
            detail = ""
        if ctx.get("artifacts"):
            result = remote.call("result", remote.req(id=ctx["id"])) or {}
            rc = deliver_artifacts(ctx, rc, result.get("artifacts", []), remote, jobdir)
        return "ran", rc, detail
    except RemoteInterrupted:
        abort_remote()
        try:
            proc.kill()
        except Exception:
            pass
        return "ran", 128 + (interrupted["sig"] or signal.SIGINT), "interrupted"
    finally:
        for s, h in old.items():
            signal.signal(s, h)


def fetch_result(remote: Remote, job_id: str) -> tuple[int | None, str]:
    for _ in range(6):
        rec = remote.call("result", remote.req(id=job_id), timeout=15)
        if rec and rec.get("state") == "done":
            return int(rec.get("rc", 255)), "ssh dropped; exit code recovered from remote"
        if rec and rec.get("state") == "unknown":
            return None, ""
        time.sleep(5)
    return None, ""


def tracked_filter(root: str) -> bytes:
    """Only regular tracked files, including edits. Never apply repo-supplied rsync rules here."""
    def files(*flags):
        return subprocess.check_output(["git", "-C", root, "ls-files", "-z", *flags],
                                       stderr=subprocess.DEVNULL, timeout=10).split(b"\0")[:-1]

    if (not os.path.isdir(os.path.join(root, ".git")) or os.path.exists(os.path.join(root, ".compute-sync"))
            or any(os.environ.get(k) for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"))):
        raise ValueError("requires a plain Git checkout without custom sync rules")
    if files("--others", "--exclude-standard"):
        raise ValueError("untracked inputs")
    # Sender-only rules let rsync delete stale files from the dedicated mirror.
    paths = set()
    for record in files("--stage"):
        meta, name = record.split(b"\t", 1)
        mode, _, stage = meta.split()
        path = os.fsdecode(name)
        if (mode not in (b"100644", b"100755") or stage != b"0"
                or not re.fullmatch(r"[a-zA-Z0-9_./+-]+", path)
                or any(part.startswith(".env") or part in (".local", ".direnv", ".npmrc", ".scratch.json")
                       for part in path.split("/"))
                or path.endswith((".pem", ".key", ".p12"))):
            raise ValueError("unsupported or private tracked path")
        full = os.path.join(root, path)
        if not os.path.isfile(full) or os.path.realpath(full) != full:
            raise ValueError("missing or linked tracked input")
        paths.add(path)
        while "/" in path:
            path = os.path.dirname(path)
            paths.add(path + "/")
    if not paths:
        raise ValueError("empty checkout")
    return ("".join(f"S /{path}\n" for path in sorted(paths)) + "H *\n").encode()


def rsync_up(remote: Remote, ctx: dict, jobdir: str) -> int:
    src = ctx["sync_dir"].rstrip("/") + "/"
    manifest = ctx.get("tracked_filter")
    filters = (["--no-links", "--filter=merge -"] if manifest else
               sync_filters(ctx["sync_dir"], ctx.get("includes", []), ctx.get("excludes", [])))
    cmd = ["rsync", "-a", "--delete", "--safe-links", "--timeout=120",
           *(["--checksum"] if ctx.get("checksum") else []),
           *filters,
           "-e", remote.rsync_e(), src, f"{remote.h['ssh']}:{jobdir}/"]
    return subprocess.run(cmd, input=manifest).returncode


def deliver_artifacts(ctx: dict, rc: int, available: list[str], remote: Remote | None = None,
                      jobdir: str | None = None) -> int:
    """Copy requested outputs once, preserving a nonzero command result."""
    if not ctx.get("artifacts"):
        return rc
    base = os.path.realpath(ctx["artifacts_dir"])
    paths = []
    for path in ctx["artifacts"]:
        dest = os.path.join(base, path)
        if path not in available or os.path.realpath(dest) != dest:
            log(f"artifact {path!r} missing, unchanged, or linked")
        else:
            paths.append(path)
    try:
        if paths and (remote or base != os.path.realpath(ctx["sync_dir"])):
            os.makedirs(base, exist_ok=True)
            # Keep user paths out of the remote shell, including wildcard characters.
            cmd = ["rsync", "-ar", "--safe-links", "--from0", "--files-from=-", "--timeout=120"]
            if remote:
                cmd.extend(["-e", remote.rsync_e(), f"{remote.h['ssh']}:{jobdir}/"])
            else:
                cmd.append(ctx["sync_dir"] + "/")
            cp = subprocess.run([*cmd, base + "/"], input=b"\0".join(map(os.fsencode, paths)) + b"\0")
            if cp.returncode:
                raise OSError(f"rsync exit {cp.returncode}")
        if len(paths) != len(ctx["artifacts"]):
            raise OSError("incomplete output")
    except OSError as exc:
        log(f"job exited {rc}; artifact delivery failed: {exc}")
        return rc or EXIT_BROKER
    return rc


# --------------------------------------------------------------------------
# local execution
# --------------------------------------------------------------------------

def run_local_job(ctx: dict, lease: Lease | None, cfg: dict, resource_leases: list[Lease] | None = None) -> int:
    env = dict(os.environ)
    jobs = ctx.get("threads", cfg["local"]["jobs"].get(ctx["class"], 2))
    env.update({"COMPUTE_JOBS": str(jobs), "COMPUTE_CLASS": ctx["class"], "COMPUTE_HOST": "local",
                "COMPUTE_SLOT": lease.label if lease else "light"})
    env.update(worker_limits(env, jobs, ctx.get("job_limits", {})))
    paths = ctx.get("artifacts", [])
    before = artifact_snapshot(ctx["sync_dir"], paths)
    pass_fds = tuple(fd for acquired in ([lease] if lease else []) + (resource_leases or []) for fd in acquired.fds)
    try:
        proc = subprocess.Popen(ctx["argv"], cwd=ctx.get("cwd"), env=env, pass_fds=pass_fds, start_new_session=True)
    except FileNotFoundError:
        log(f"command not found: {ctx['argv'][0]}")
        return 127
    except OSError as exc:
        log(f"cannot start: {exc}")
        return 126
    got = {"sig": None}

    def on_signal(signum, _frame):
        if got["sig"] is not None:  # second signal: no more grace
            kill_group(proc, signal.SIGKILL, 0)
            return
        got["sig"] = signum
        kill_group(proc, signum if signum != signal.SIGHUP else signal.SIGTERM, grace=15)

    old = {s: signal.signal(s, on_signal) for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    try:
        while True:
            try:
                rc = proc.wait()
                break
            except InterruptedError:  # pragma: no cover
                continue
    finally:
        for s, h in old.items():
            signal.signal(s, h)
    if got["sig"] is not None:
        return 128 + got["sig"]
    return deliver_artifacts(ctx, 128 - rc if rc < 0 else rc,
                             available_artifacts(ctx["sync_dir"], paths, before))


# --------------------------------------------------------------------------
# placement: load snapshots and the ranking function
# --------------------------------------------------------------------------

def unique_jobs(holders) -> list[dict]:
    seen, out = set(), []
    for h in holders:
        if h and (h.get("id") or id(h)) not in seen:
            seen.add(h.get("id") or id(h))
            out.append(h)
    return out


def scan_slots(root: str, cfg: dict) -> dict:
    """Holders of every lock file under slots/, including pools the profile no longer defines (older heavy/moderate locks)."""
    d = os.path.join(root, "slots")
    found: dict[str, int] = {}
    if os.path.isdir(d):
        for name in os.listdir(d):
            m = re.match(r"^(.+)\.(\d+)\.lock$", name)
            if m:
                found[m.group(1)] = max(found.get(m.group(1), 0), int(m.group(2)) + 1)
    for pname, units in cfg["local"]["slots"].items():
        found[pname] = max(found.get(pname, 0), units)
    return {pname: {"units": units, "holders": Pool(d, pname, units).holders()} for pname, units in sorted(found.items())}


def legacy_units(pools: dict, cfg: dict) -> int:
    """Units held through pools the profile no longer defines, charged by class so they still count against capacity."""
    used = 0
    for pname, p in pools.items():
        if pname in cfg["local"]["slots"]:
            continue
        for job in unique_jobs(p["holders"]):
            used += cfg["local"]["classes"].get(job.get("class", ""), ["", 1])[1]
    return used


def recent_threads(jobs: list[dict], bal: dict, now: float) -> float:
    """Threads of jobs started a moment ago: the load average has not seen them yet."""
    window = float(bal["recent_seconds"])
    return sum(float(j.get("threads", 0)) * max(0.0, 1 - (now - j.get("start", 0)) / window) for j in jobs)


def calibration(root: str) -> dict:
    return read_json(os.path.join(root, "calibration.json")) or {}


def resolve_speed(machine: dict, name: str, calib: dict) -> tuple[float, str]:
    if machine["speed"] != "auto":
        return float(machine["speed"]), "profile"
    base, mine = calib.get("local", {}).get("score"), calib.get(name, {}).get("score")
    if base and mine:
        return round(mine / base, 3), "calibrated"
    return 1.0, "default (run `compute calibrate`)"


def fake_facts(name: str) -> dict:
    """Test hook: COMPUTE_FAKE_LOADS='{"local": {"load1": 15, "cpus": 12}}' overrides sampled load, cpus or arch."""
    raw = os.environ.get("COMPUTE_FAKE_LOADS")
    return json.loads(raw).get(name, {}) if raw else {}


def github_pressure(root: str, name: str, sources: dict) -> dict:
    """Sample named runners from the coordinator only. Missing observations consume capacity."""
    if not sources:
        return {}

    def sample(scope):
        try:
            result = subprocess.run(["gh", "api", "--hostname", "github.com", scope + "/actions/runners?per_page=100"],
                                    capture_output=True, timeout=3, check=True)
            states = {r["name"]: r.get("busy") for r in json.loads(result.stdout)["runners"]}
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError):
            states = {}
        return [states.get(n) for n in sources[scope]]

    # One bounded refresh across concurrent dispatchers. Keep only counts, never runner records.
    key = hashlib.sha256(json.dumps(sources, sort_keys=True).encode()).hexdigest()[:16]
    directory = os.path.join(root, "load")
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, f"{name}-ci-{key}.json")
    with open(path + ".lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        cached = read_json(path) or {}
        if cached and 0 <= time.time() - cached["ts"] < 20:
            return cached["counts"]
        with ThreadPoolExecutor(max_workers=4) as pool:
            states = [state for group in pool.map(sample, sources) for state in group]
        counts = {"github_busy": sum(s is True for s in states), "ci_unknown": sum(type(s) is not bool for s in states)}
        atomic_write(path, {"ts": time.time(), "counts": counts})
        return counts


def ci_pressure(machine: dict, facts: dict) -> tuple[int, int, int]:
    # A runner can be visible to both observers. Windows VM leases are accounted for in the pool itself.
    workers = max(len(facts.get("ci_workers", ())), facts.get("github_busy", 0))
    unknown = facts.get("ci_unknown", 0)
    return workers, unknown, max(machine.get("ci_min_units", 0), (workers + unknown) * machine["ci_units"])


def build_snapshot(name: str, machine: dict, facts: dict, pools: dict, running: list, measuring_marker, cfg: dict,
                   calib: dict, down: bool = False) -> dict:
    facts = {**facts, **fake_facts(name)}
    speed, source = resolve_speed(machine, name, calib)
    cpus = int(facts.get("cpus") or 1)
    load1 = float(facts.get("load1") or 0.0)
    recent = recent_threads(running, cfg["balance"], time.time())
    eff_load = load1 + recent
    workers, unknown, reserved = ci_pressure(machine, facts)
    jobs = machine["jobs"]
    pressure = facts.get("memory_pressure", "unknown") if machine.get("adaptive") else "unknown"
    if machine.get("adaptive"):
        # Reduce new fan-out only. Never reconfigure a running job.
        available = max(1, int(cpus - eff_load))
        # Load average lags. Avoid reducing large compiles to a single thread after a busy minute.
        jobs = dict(jobs)
        for cls in ("heavy", "moderate"):
            maximum = jobs[cls]
            half = max(1, maximum // 2)
            jobs[cls] = half if pressure == "warning" else min(maximum, max(2, available))
    return {
        "name": name, "local": name == "local", "down": down, "cpus": cpus, "load1": load1, "recent_threads": round(recent, 2),
        "norm_load": round(eff_load / cpus, 3), "arch": machine.get("arch") or normalize_arch(facts.get("arch")),
        "speed": speed, "speed_source": source, "pools": pools, "running": running, "measuring": measuring_marker,
        "resources": facts.get("resources", {}),
        "max_norm_load": machine.get("max_norm_load"), "reserve": machine.get("interactive_reserve", 0),
        "jobs": jobs, "classes": machine["classes"],
        "memory_pressure": pressure, "ci_workers": workers, "ci_unknown": unknown, "ci_reserved": reserved,
        "free_cpu_capacity": round(max(0.0, cpus - eff_load) * speed, 2),
        "window": window_status(measuring_marker) if measuring_marker else None,
    }


def local_snapshot(root: str, cfg: dict) -> dict:
    pools = scan_slots(root, cfg)
    running = unique_jobs(h for p in pools.values() for h in p["holders"])
    view = {}
    for pname, p in pools.items():
        if pname in cfg["local"]["slots"]:
            used = sum(1 for h in p["holders"] if h)
            view[pname] = {"units": p["units"], "free": max(0, p["units"] - used - legacy_units(pools, cfg))}
    facts = machine_facts()
    if cfg["local"]["adaptive"]:
        facts["memory_pressure"] = memory_pressure()
    facts["resources"] = resource_holders(root, running, cfg["local"]["command_resources"])
    return build_snapshot("local", cfg["local"], facts, view, running, measuring(root, "local"), cfg, calibration(root))


def remote_snapshot(cfg: dict, name: str, root: str, remotes: dict, force: bool = False) -> dict:
    """Probe a remote host, reusing a sample younger than balance.cache_seconds (shared by every process)."""
    bal = cfg["balance"]
    os.makedirs(os.path.join(root, "load"), exist_ok=True)
    cache_path = os.path.join(root, "load", f"{name}.json")
    cached = read_json(cache_path) or {}
    now = time.time()
    data = None
    if not force and cached.get("down_until", 0) > now:
        pass
    elif not force and cached.get("data") and now - cached.get("ts", 0) < float(bal["cache_seconds"]):
        data = cached["data"]
    else:
        remote = remotes.setdefault(name, Remote(cfg, name, root))
        data = remote.probe()
        if data is None:
            atomic_write(cache_path, {"ts": now, "data": None, "down_until": now + float(bal["down_seconds"])})
        else:
            atomic_write(cache_path, {"ts": now, "data": data})
    machine = cfg["hosts"][name]
    if data is None:
        return build_snapshot(name, machine, {}, {}, [], measuring(root, name), cfg, calibration(root), down=True)
    marker = data.get("measuring")
    if marker:
        ended = window_status(marker)["ended"]
        if ended:
            log(f"measurement window on {name} ended ({ended}); clearing its markers")
            remote = remotes.setdefault(name, Remote(cfg, name, root))
            remote.call("measure", remote.req(action="end", marker=machine["measure_marker"]))
            try:
                os.unlink(local_marker_path(root, name))
            except OSError:
                pass
            forget_sample(root, name)
            marker = None
    data = {**data, **github_pressure(root, name, machine["github_runners"])}
    return build_snapshot(name, machine, data, data.get("pools", {}), data.get("running", []),
                          marker or measuring(root, name), cfg, calibration(root))


def forget_sample(root: str, name: str) -> None:
    try:
        os.unlink(os.path.join(root, "load", f"{name}.json"))
    except OSError:
        pass


def sync_key(host: str, project: str | None, dirname: str | None) -> str:
    return f"{host}|{project}|{dirname}"


def record_sync(root: str, key: str, seconds: float) -> None:
    path = os.path.join(root, "sync-times.json")
    # Independent agents can finish uploading at the same time.
    with open(path + ".lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        data = read_json(path) or {}
        data[key] = round(seconds, 2)
        atomic_write(path, data)


def release_delay(sn: dict, pool: str, need: int, now: float) -> float | None:
    """Only predict a release for running leases with an unexpired timing estimate."""
    releases = []
    for holder in sn["running"]:
        if holder.get("pool") == pool and holder.get("expected"):
            remaining = holder["start"] + holder["expected"] - now
            if remaining > 0:
                releases.append((remaining, holder["weight"]))
    for delay, units in sorted(releases):
        need -= units
        if need <= 0:
            return delay
    return None


def rank_hosts(job: dict, snaps: list[dict], bal: dict) -> dict:
    """Rank eligible hosts using the snapshot and remaining lease times.

    job: class, latency (interactive|batch), arch (any|arm64|x86_64), work (seconds on an idle speed-1.0 host),
         ignore_measure, sync (host -> estimated rsync seconds).
    Estimated finish = sync + work * max(1, (load + recent starts + job threads) / cpus) / speed. The local machine's
    estimate is scaled by balance.local_bias, so near-ties stay local. Batch jobs keep off a machine's
    interactive_reserve while another candidate exists, unless that candidate is balance.batch_remote_ratio times slower.
    """
    cls, latency = job["class"], job["latency"]
    options = []
    priority = job.get("priority", "background")
    aged = job.get("waited", 0) >= max(1, PRIORITIES.index(priority)) * AGING_SECONDS
    for sn in snaps:
        pool, weight = sn["classes"].get(cls, [None, 0]) if cls != "light" else (None, 0)
        free = sn["pools"].get(pool, {}).get("free", 0) if pool else 0
        ci = sn.get("ci_reserved", 0) if weight else 0
        free = max(0, free - ci)
        threads = sn["jobs"].get(cls, 1)
        slowdown = max(1.0, (sn["load1"] + sn["recent_threads"] + threads) / sn["cpus"]) / sn["speed"]
        estimate = job.get("predictions", {}).get(sn["name"])
        # A measured runtime already includes host speed. Still charge current contention.
        runtime = estimate * (slowdown * sn["speed"]) if estimate is not None else job["work"] * slowdown
        sync = 0 if sn["local"] else job["sync"].get(sn["name"], bal["sync_default_seconds"])
        finish = runtime + sync
        if sn["local"]:
            finish *= bal["local_bias"][latency]
        why = None
        blocked_resource = next((name for name in job.get("resources", {}).get(sn["name"], [])
                                 if name in sn.get("resources", {})), None)
        if job["arch"] != "any" and sn["arch"] != job["arch"]:
            why = "arch"
        elif sn["down"]:
            why = "down"
        elif sn["measuring"] and not job.get("ignore_measure"):
            why = "measuring"
        elif sn.get("missing_tools"):
            why = "tools"
        elif weight and sn.get("memory_pressure") == "critical":
            why = "memory"
        elif weight and sn["max_norm_load"] and sn["norm_load"] > sn["max_norm_load"]:
            why = "load"
        elif blocked_resource:
            why = "resource"
        elif weight and free < weight:
            why = "ci" if ci and sn["pools"][pool]["free"] >= weight else "full"
        held = bool(not aged and why in (None, "full") and weight and latency == "batch" and sn["reserve"]
                    and free - weight < sn["reserve"])
        delay = None
        if why == "full" and not ci and not job.get("ahead", 0):
            delay = release_delay(sn, pool, weight - free, time.time())
        options.append({"host": sn["name"], "ci_reserved": ci, "delay": delay, "history": estimate is not None,
                        "expected": runtime + sync, "tools": sn.get("missing_tools", []), "finish": round(finish, 1), "slowdown": round(slowdown, 3), "why": why,
                        "resource": blocked_resource if why == "resource" else None,
                        "held_back": held, "free": free, "weight": weight, "load1": sn["load1"], "cpus": sn["cpus"],
                        "speed": sn["speed"], "norm_load": sn["norm_load"], "threads": threads})
    alternatives = [o for o in options if o["why"] in (None, "full") and not o["held_back"]]
    for o in options:
        if o["held_back"] and alternatives:
            best = min(x["finish"] for x in alternatives)
            if not best > bal["batch_remote_ratio"] * o["finish"]:
                o["why"] = "reserved"
    order = sorted((o for o in options if o["why"] is None), key=lambda o: o["finish"])
    # Give a busy but faster machine a bounded head start. Never park on old,
    # missing or overdue estimates, an ineligible host, or an unrelated queue.
    budget = bal["wait_seconds"] - job.get("waited", 0)
    if order and budget > 0:
        for candidate in options:
            delay = candidate["delay"]
            if (candidate["why"] == "full" and delay is not None and delay <= budget
                    and candidate["finish"] + delay + 2 < order[0]["finish"]):
                for available in order:
                    available["why"] = "deferred"
                order = []
                break
    contending = any(o["host"] == "local" and o["why"] in (None, "full") for o in options)
    return {"order": order, "options": options, "local_contending": contending}


def explain(job: dict, ranking: dict, chosen: str) -> str:
    parts = []
    for o in sorted(ranking["options"], key=lambda o: o["finish"]):
        note = "" if o["why"] is None else f" [{o['why']}]"
        if o["history"]:
            note += " [history]"
        if o["delay"] is not None:
            note += f" [release ~{o['delay']:.0f}s]"
        if o["tools"]:
            note += " [missing " + ", ".join(o["tools"]) + "]"
        parts.append(f"{o['host']} ~{o['finish']:g}s (load {o['load1']:.1f}/{o['cpus']}, speed {o['speed']:g}, "
                     f"{o['free']} free units, {o['threads']} threads){note}")
    route = f" [{job['route']}]" if "route" in job else ""
    return f"{job['class']}/{job['latency']} -> {chosen}: " + "; ".join(parts) + route


def history_path(root: str) -> str:
    return os.path.join(root, "history.sqlite3")


def record_result(ctx: dict, rc: int) -> int:
    """Telemetry is best effort. Never replace a command result or persist its arguments."""
    now = time.time()
    elapsed = time.monotonic() - ctx["started"]
    duration = max(0, elapsed - ctx["queued"] - ctx.get("sync_seconds", 0))
    try:
        with closing(sqlite3.connect(history_path(ctx["state_root"]), timeout=1)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS jobs (
                finished REAL, project TEXT, workload TEXT, workspace TEXT, class TEXT,
                host TEXT, threads INTEGER, queued REAL, sync REAL, duration REAL, rc INTEGER)""")
            db.execute("CREATE INDEX IF NOT EXISTS by_time ON jobs(finished)")
            db.execute("CREATE INDEX IF NOT EXISTS by_task ON jobs(workspace, workload, class, finished)")
            db.execute("DELETE FROM jobs WHERE finished < ?", (now - 30 * 86400,))
            db.execute("INSERT INTO jobs VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                       (now, ctx["label"], ctx["workload"], ctx["workspace"], ctx["class"], ctx["host"],
                        ctx["threads"], round(ctx["queued"], 3), round(ctx.get("sync_seconds", 0), 3),
                        round(duration, 3), rc))
    except sqlite3.Error as exc:
        log(f"history unavailable: {exc}")
    return rc


def predictions(ctx: dict) -> dict:
    """Use recent successful timings from the same working tree and host as a cache affinity signal."""
    path = history_path(ctx["state_root"])
    if not os.path.exists(path):
        return {}
    samples = {}
    try:
        with closing(sqlite3.connect(path, timeout=0.2)) as db:
            rows = db.execute("""SELECT host, duration FROM jobs WHERE workspace=? AND workload IN (?, ?)
                              AND class=? AND finished>? AND rc=0 ORDER BY finished DESC LIMIT 100""",
                              (ctx["workspace"], ctx["workload"], ctx.get("previous_workload", ctx["workload"]),
                               ctx["class"], time.time() - 7 * 86400))
            for host, duration in rows:
                samples.setdefault(host, []).append(duration)
    except sqlite3.Error:
        return {}
    return {h: max(1.0, statistics.median(values[:9])) for h, values in samples.items() if len(values) >= 3}


def cmd_history(args) -> int:
    path = history_path(state_root(load_config()))
    rows = []
    if os.path.exists(path):
        try:
            with closing(sqlite3.connect(path, timeout=1)) as db:
                db.row_factory = sqlite3.Row
                rows = [dict(r) for r in db.execute("""SELECT finished, project, workload, class, host, threads,
                        queued, sync, duration, rc FROM jobs WHERE finished >= ?
                        AND (? IS NULL OR project=?) ORDER BY finished DESC, rowid DESC LIMIT ?""",
                        (time.time() - 30 * 86400, args.project, args.project, args.limit))]
        except sqlite3.Error as exc:
            die(f"history unavailable: {exc}")
    if args.cmd == "usage":
        groups = {}
        for row in rows:
            groups.setdefault((row["project"], row["host"]), []).append(row)
        summary = []
        for (project, host), batch in sorted(groups.items()):
            waits = sorted(r["queued"] for r in batch)
            totals = [r["queued"] + r["sync"] + r["duration"] for r in batch]
            summary.append(dict(project=project, host=host, jobs=len(batch),
                                failures=sum(r["rc"] != 0 for r in batch),
                                p95_queue=waits[math.ceil(len(waits) * .95) - 1],
                                median_total=round(statistics.median(totals), 3),
                                sync=round(sum(r["sync"] for r in batch), 3)))
        if args.json:
            print(json.dumps(summary, indent=2))
        else:
            print(f"Last {len(rows)} completed jobs in 30 days")
            for item in summary:
                print("{project} on {host}: {jobs} jobs, {failures} failed, p95 wait {p95_queue:g}s, "
                      "median total {median_total:g}s, sync {sync:g}s".format(**item))
        return 0
    if args.json:
        print(json.dumps(rows, indent=2))
    elif not rows:
        print("No completed jobs recorded.")
    else:
        print("Finished          Host  Project / workload  Threads  Queue  Sync  Run  Exit")
        for row in rows:
            stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(row["finished"]))
            print(f"{stamp}  {row['host']}  {row['project']}/{row['workload']}  {row['threads']}  "
                  f"{row['queued']:g}s  {row['sync']:g}s  {row['duration']:g}s  {row['rc']}")
    return 0


def record_decision(root: str, entry: dict) -> None:
    path = os.path.join(root, "placements.jsonl")
    try:
        with open(path, "a") as fh:
            fh.write(json.dumps(entry) + "\n")
        if os.path.getsize(path) > 64 * 1024:
            with open(path) as fh:
                keep = fh.readlines()[-100:]
            atomic_write(path, "".join(keep))
    except OSError:
        pass


def recent_decisions(root: str, n: int = 5) -> list[dict]:
    try:
        with open(os.path.join(root, "placements.jsonl")) as fh:
            lines = fh.readlines()[-n:]
        return [json.loads(x) for x in lines]
    except (OSError, ValueError):
        return []


def wait_message(job: dict, ranking: dict, running: int, ahead: int) -> str:
    notes = []
    for o in ranking["options"]:
        if o["why"] == "full" and o["host"] == "local":
            notes.append(f"queued behind {running + ahead} jobs ({running} running, {ahead} waiting)")
        elif o["why"] == "full":
            notes.append(f"{o['host']} slots busy")
        elif o["why"] == "measuring":
            notes.append("local measurement window active" if o["host"] == "local"
                         else f"{o['host']} is in a measurement window")
        elif o["why"] == "down":
            notes.append(f"{o['host']} unreachable")
        elif o["why"] == "load":
            notes.append(f"{o['host']} load too high")
        elif o["why"] == "memory":
            notes.append(f"{o['host']} memory pressure critical")
        elif o["why"] == "ci":
            notes.append(f"{o['host']} capacity reserved for CI")
        elif o["why"] == "deferred":
            notes.append(f"deferring {o['host']} for a faster host")
        elif o["why"] == "tools":
            notes.append(f"{o['host']} missing {', '.join(o['tools'])}")
        elif o["why"] == "reserved":
            notes.append(f"{o['host']} keeps its interactive reserve free")
        elif o["why"] == "resource":
            notes.append(f"{o['host']} resource busy: {o['resource']}")
    return "queued: " + "; ".join(notes) if notes else "queued"


def cmd_run(args, rest: list[str]) -> int:
    if not rest:
        die("usage: compute run --class heavy|moderate|light [...] -- COMMAND ...", 2)
    cfg = load_config()
    root = state_root(cfg)
    log(queue_description(queue_identity(cfg, root)))
    overrides = [name for name in ("COMPUTE_PROFILE", "COMPUTE_STATE") if os.environ.get(name)]
    if overrides:
        log(f"queue override: {', '.join(overrides)}")
    elif not (cfg["state"] or cfg["scratch"]):
        log("using the per-user state directory because the profile selects no shared state")
    ensure_state(root, cfg)
    bal = cfg["balance"]
    cls = args.cls
    resource = None
    if args.resource is not None:
        try:
            resource = safe_name(args.resource, "resource")
        except ValueError as exc:
            die(str(exc), 2)
    if args.expect is not None and (not math.isfinite(args.expect) or args.expect <= 0):
        die("--expect must be positive finite seconds", 2)
    try:
        for tool in args.require_tool:
            safe_name(tool, "tool")
        if args.workload:
            safe_name(args.workload, "workload")
    except ValueError as exc:
        die(str(exc), 2)
    where = args.where
    sync_dir = os.path.abspath(args.sync) if args.sync else None
    manifest = None
    cwd = os.getcwd()
    tools = cfg["portable_checks"].get((cwd, tuple(rest)))
    if (tools is not None and where != "local" and cfg["hosts"] and cls != "light"
            and (sync_dir == cwd or (not sync_dir and where == "auto"))
            and not (args.name or args.include or args.exclude or args.artifacts or resource)
            and args.project in (None, os.path.basename(cwd))):
        try:
            manifest = tracked_filter(cwd)
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            if where != "auto":
                die(f"cannot prepare tracked check: {exc}")
            log(f"keeping registered check local: {exc}")
            sync_dir = None
        else:
            sync_dir = cwd
            args.checksum = True
            args.project = os.path.basename(cwd)
            args.name = "tracked-" + hashlib.sha256(os.fsencode(cwd)).hexdigest()[:12]
            args.require_tool.extend(t for t in tools if t not in args.require_tool)
            log(f"registered check: {args.project} (tracked files only)")
    if sync_dir and not os.path.isdir(sync_dir):
        die(f"--sync {args.sync}: not a directory", 2)
    if args.checksum and not sync_dir:
        die("--checksum requires --sync DIR", 2)
    if args.artifacts and not sync_dir:
        die("--artifacts requires --sync DIR", 2)
    if args.artifacts_dir and not args.artifacts:
        die("--artifacts-dir requires --artifacts PATH", 2)
    artifacts_dir = os.path.abspath(args.artifacts_dir) if args.artifacts_dir else sync_dir
    for path in args.artifacts or []:
        if os.path.isabs(path) or ".." in path.split(os.sep) or os.path.normpath(path) == ".":
            die(f"artifact {path!r} must be a relative path within --sync DIR", 2)
    arch = "any" if args.arch == "any" else normalize_arch(args.arch)
    explicit_host = where if where not in ("auto", "local") else None
    if explicit_host and explicit_host not in cfg["hosts"]:
        die(f"unknown host {explicit_host!r}; configured: {', '.join(cfg['hosts']) or 'none (local-only)'}", 2)
    if explicit_host:
        allowed = [explicit_host]
    elif where == "local":
        allowed = ["local"]
    else:
        allowed = ["local"] + (list(cfg["hosts"]) if sync_dir else [])
    local_ok = arch == "any" or cfg["local"]["arch"] == arch
    if arch != "any":
        allowed = [h for h in allowed if (cfg["local"]["arch"] if h == "local" else cfg["hosts"][h]["arch"]) in (arch, None)]
        if not allowed:
            hint = "" if sync_dir or explicit_host else " (add --sync DIR so the job can run on another host)"
            die(f"no eligible host has --arch {arch}{hint}", 2)
    resources = {h: job_resources(rest, resource, cfg["local"] if h == "local" else cfg["hosts"][h])
                 for h in {*allowed, "local"}}
    if cls == "light" and any(resources.values()):
        die("jobs with exclusive resources must be moderate or heavy", 2)
    project = dirname = None
    cwd_rel = "."
    remote_allowed = [h for h in allowed if h != "local"]
    if remote_allowed:
        try:
            project, dirname = derive_names(sync_dir or os.getcwd(), args.project, args.name)
        except ValueError as exc:
            die(str(exc), 2)
        if sync_dir:
            cwd = os.path.realpath(os.getcwd())
            rd = os.path.realpath(sync_dir)
            if cwd == rd or cwd.startswith(rd + os.sep):
                cwd_rel = os.path.relpath(cwd, rd)
    ctx = {
        "id": f"{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}", "class": cls, "argv": rest,
        "cmd": " ".join(shlex.quote(a) for a in rest)[:300], "cwd": os.getcwd(), "project": project,
        "dirname": dirname, "sync_dir": sync_dir, "artifacts": [os.path.normpath(p) for p in args.artifacts or []],
        "artifacts_dir": artifacts_dir,
        "host": None,
        "cwd_rel": cwd_rel, "includes": args.include or [], "excludes": args.exclude or [],
        "ignore_measure": args.ignore_measure, "state_root": root,
        "resources": resources, "checksum": args.checksum, "tracked_filter": manifest,
    }
    checkout = checkout_name(sync_dir or os.getcwd())
    if sync_dir and os.path.commonpath([os.path.realpath(sync_dir), os.getcwd()]) == os.path.realpath(sync_dir):
        checkout = checkout_name(os.getcwd()) or checkout
    proj_label = args.project or checkout or project or os.path.basename(os.getcwd())
    ctx["job_limits"] = cfg["job_limits"].get(checkout or proj_label, {})
    # Keep the original workspace and argv digests eligible for warm-cache estimates.
    key = [project or args.project or os.path.basename(os.getcwd()), os.path.realpath(sync_dir or os.getcwd()),
           dirname, cwd_rel]
    ctx.update(started=time.monotonic(), label=proj_label,
               workspace=hashlib.sha256(json.dumps(key).encode()).hexdigest(),
               workload=args.workload or workload_label(rest),
               queued=0.0)
    ctx["previous_workload"] = args.workload or ctx["workload"][-16:]
    if rest[0] in BUILD_TOOLS and rest[0] not in args.require_tool:
        args.require_tool.append(rest[0])
    if args.require_tool and "local" in allowed and cls == "light":
        missing = [t for t in args.require_tool if not shutil.which(t)]
        if missing:
            die("local missing " + ", ".join(missing))
    if cls == "light" and "local" in allowed and local_ok:
        if args.dry_run:
            print("light -> local (unmetered)")
            return 0
        return run_local_job(ctx, None, cfg)

    latency = args.latency or ("batch" if cls == "heavy" else "interactive")
    priority = args.priority or ("background" if latency == "batch" else "interactive")
    if args.priority and not args.latency:
        latency = "interactive" if priority in ("immediate", "interactive") else "batch"
    sync_times = read_json(os.path.join(root, "sync-times.json")) or {}
    job = {"class": cls, "latency": latency, "arch": arch, "ignore_measure": args.ignore_measure,
           "priority": priority, "resources": resources,
           "predictions": {} if args.expect else predictions(ctx),
           "work": float(args.expect or bal["work_seconds"][cls]),
           "sync": {h: sync_times.get(sync_key(h, project, dirname), bal["sync_default_seconds"]) if sync_dir else 0
                    for h in remote_allowed}}
    job["route"] = ("pinned" if where != "auto" else "tracked" if manifest else
                    "explicit sync" if sync_dir else "no sync")
    if arch != "any":
        job["route"] += f", {arch}"
    pool_name, weight = cfg["local"]["classes"].get(cls, [None, 0]) if cls != "light" else (None, 0)
    pool = Pool(os.path.join(root, "slots"), pool_name, cfg["local"]["slots"][pool_name]) if pool_name else None
    remotes: dict = {}
    t0 = time.time()
    poll = float(cfg["poll_seconds"])
    info = {"id": ctx["id"], "project": proj_label, "class": cls, "cmd": ctx["cmd"], "pid": os.getpid(),
            "start": time.time(), "host": "local", "threads": cfg["local"]["jobs"].get(cls, 1),
            "resources": resources["local"]}
    held = {"waiter": None}

    def drop_waiter():  # a job that holds a remote slot must not block the local queue
        if held["waiter"] is not None:
            held["waiter"].close()
            held["waiter"] = None
    ctx["on_ready"] = drop_waiter
    busy_until: dict[str, float] = {}
    last_msg = None
    unreachable_warned = set()
    tool_checks = {}
    lease = None
    resource_leases = []
    try:
        while True:
            if not args.dry_run and "local" in allowed and pool and held["waiter"] is None:
                held["waiter"] = Waiter(root, pool_name, {"pid": os.getpid(), "project": proj_label, "cmd": ctx["cmd"],
                                                          "since": t0, "priority": priority,
                                                          "class": cls, "weight": weight,
                                                          "contending": True})
            snaps = []
            for h in allowed:
                if h == "local":
                    snaps.append(local_snapshot(root, cfg))
                else:
                    sn = remote_snapshot(cfg, h, root, remotes)
                    if busy_until.get(h, 0) > time.time() and sn["pools"].get(cfg["hosts"][h]["classes"].get(cls, [""])[0]):
                        sn["pools"] = {k: dict(v, free=0) for k, v in sn["pools"].items()}
                    snaps.append(sn)
            if args.require_tool:
                for sn in snaps:
                    name = sn["name"]
                    if sn["down"] or (sn["measuring"] and not args.ignore_measure):
                        continue
                    if name not in tool_checks:
                        if sn["local"]:
                            tool_checks[name] = [t for t in args.require_tool if not shutil.which(t)]
                        else:
                            client = remotes.setdefault(name, Remote(cfg, name, root))
                            req = client.req(tools=args.require_tool, project=project, dir=dirname,
                                             job_limits=remote_limits(ctx, sn["jobs"][cls]),
                                             host=name, jobs=sn["jobs"][cls], **{"class": cls},
                                             path_prepend=client.h["path_prepend"])
                            checked = client.call("tools", req) if client.ensure_helper() else None
                            if not checked or "missing" not in checked:
                                log(f"{name}: tool probe failed before sync")
                                tool_checks[name] = ["environment-unavailable"]
                            else:
                                tool_checks[name] = checked["missing"]
                    sn["missing_tools"] = tool_checks[name]
            job["waited"] = time.monotonic() - ctx["started"]
            job["ahead"] = held["waiter"].ahead() if held["waiter"] and bal["wait_seconds"] else 0
            ranking = rank_hosts(job, snaps, bal)
            if args.dry_run:
                selected = ranking["order"][0]["host"] if ranking["order"] else "(queue)"
                print(explain(job, ranking, selected))
                return 0
            if any(o["why"] == "tools" for o in ranking["options"]) and all(
                    o["why"] in ("tools", "down", "arch") for o in ranking["options"]):
                drop_waiter()
                die(explain(job, ranking, "(unavailable)"))
            if arch != "any" and all(o["why"] == "arch" for o in ranking["options"]):
                die(f"no eligible host has --arch {arch}", 2)
            if explicit_host and any(o["host"] == explicit_host and o["why"] == "down" for o in ranking["options"]):
                if args.no_fallback or not local_ok:
                    die(f"{explicit_host} unreachable and no fallback is allowed")
                if explicit_host not in unreachable_warned:
                    log(f"{explicit_host} unreachable; using the local queue")
                    unreachable_warned.add(explicit_host)
                allowed = ["local"]
                continue
            if held["waiter"] is not None:
                held["waiter"].update(contending=ranking["local_contending"])
            for opt in ranking["order"]:
                ctx.update(threads=opt["threads"], expected=opt["expected"], ci_reserved=opt["ci_reserved"])
                if opt["host"] == "local":
                    w = held["waiter"]
                    if pool is None or w is None or args.ignore_measure or w.ahead() == 0:
                        info.update(start=time.time(), expected=opt["expected"], pool=pool_name,
                                    weight=weight, threads=opt["threads"])
                        resource_leases, blocked = try_resources(root, resources["local"], info, inheritable=True)
                        if blocked is not None:
                            opt.update(why="resource", resource=blocked)
                            if w:
                                w.update(contending=False)
                            continue
                        lease = pool.try_acquire(weight, info, reserve=opt["ci_reserved"]) if pool else None
                        if lease and not args.ignore_measure and measuring(root, "local"):
                            lease.release()  # a window opened between the check and the take
                            lease = None
                        if lease or pool is None:
                            chosen = "local"
                            break
                        for resource_lease in reversed(resource_leases):
                            resource_lease.release()
                        resource_leases = []
                    continue
                ctx["host"] = opt["host"]
                remote = remotes.setdefault(opt["host"], Remote(cfg, opt["host"], root))
                status, rc, detail = run_remote(remote, ctx, args)
                if status == "ran":
                    drop_waiter()
                    record_decision(root, {"ts": time.time(), "project": proj_label, "class": cls, "latency": latency,
                                           "chosen": opt["host"], "why": explain(job, ranking, opt["host"])})
                    if detail and rc != 0:
                        log(detail)
                    return record_result(ctx, rc)
                if status == "unreachable":
                    atomic_write(os.path.join(root, "load", f"{opt['host']}.json"),
                                 {"ts": time.time(), "data": None, "down_until": time.time() + float(bal["down_seconds"])})
                    if opt["host"] not in unreachable_warned:
                        log(f"{opt['host']} unreachable ({detail}); considering other hosts")
                        unreachable_warned.add(opt["host"])
                elif status == "error":
                    die(detail)
                else:  # busy: someone else took the slot after the sample was taken
                    busy_until[opt["host"]] = time.time() + float(cfg["remote_poll_seconds"])
                    if detail.startswith("resource busy: "):
                        opt.update(why="resource", resource=detail.removeprefix("resource busy: "))
            else:
                running = sum(1 for h in snaps[0]["running"]) if snaps and snaps[0]["local"] else 0
                ahead = held["waiter"].ahead() if held["waiter"] else 0
                msg = wait_message(job, ranking, running, ahead)
                if held["waiter"] and resources["local"]:
                    held["waiter"].update(reason=msg)
                if msg != last_msg:
                    log(msg)
                    last_msg = msg
                time.sleep(poll)
                continue
            break
    except KeyboardInterrupt:
        drop_waiter()
        log("cancelled while queued")
        return 130

    drop_waiter()
    if len(ranking["options"]) > 1:
        log("placement: " + explain(job, ranking, chosen))
    elif job["route"] == "no sync" and cfg["hosts"] and time.time() - t0 >= 10:
        log("local-only wait: use --sync DIR for portable jobs after checking private inputs")
    record_decision(root, {"ts": time.time(), "project": proj_label, "class": cls, "latency": latency,
                           "chosen": "local", "why": explain(job, ranking, "local")})
    waited = time.time() - t0
    if waited >= 1 and lease:
        log(f"waited {fmt_secs(waited)} for a {cls} slot; running locally ({lease.label})")
    try:
        ctx.update(host="local", queued=time.monotonic() - ctx["started"])
        rc = run_local_job(ctx, lease, cfg, resource_leases)
    finally:
        if lease:
            lease.release()
        for resource_lease in reversed(resource_leases):
            resource_lease.release()
    return record_result(ctx, rc)


# --------------------------------------------------------------------------
# status / balance / calibrate / measure
# --------------------------------------------------------------------------

def local_status(root: str, cfg: dict) -> dict:
    out: dict = {"pools": {}, "queue": {}, "measuring": measuring(root, "local"), "load": uptime_line()}
    for pname, p in scan_slots(root, cfg).items():
        out["pools"][pname] = p
    for pname in cfg["local"]["slots"]:
        out["queue"][pname] = list_waiters(root, pname)
    return out


def describe_holder(h: dict) -> str:
    if h.get("unknown"):
        return "held (details unavailable)"
    age = fmt_secs(time.time() - h.get("start", time.time()))
    return f"{h.get('class', '?')} {h.get('project', '?')} pid={h.get('pid')} {age}: {h.get('cmd', '')[:80]}"


def gather(cfg: dict, root: str) -> dict:
    local = local_status(root, cfg)
    snaps = {"local": local_snapshot(root, cfg)}
    remotes: dict = {}
    for name in cfg["hosts"]:
        snaps[name] = remote_snapshot(cfg, name, root, remotes, force=True)
    return {"local": local, "snapshots": snaps}


def plans(cfg: dict, snaps: dict, arch: str = "any") -> list[dict]:
    bal = cfg["balance"]
    out = []
    for cls, latency in (("heavy", "batch"), ("moderate", "interactive"), ("heavy", "interactive")):
        job = {"class": cls, "latency": latency, "arch": arch, "work": bal["work_seconds"][cls], "sync": {}}
        ranking = rank_hosts(job, list(snaps.values()), bal)
        chosen = ranking["order"][0]["host"] if ranking["order"] else None
        out.append({"class": cls, "latency": latency, "chosen": chosen, "explain": explain(job, ranking, chosen or "(queue)")})
    return out


def print_host(name: str, sn: dict, root: str) -> None:
    if sn["down"]:
        print(f"{name}: unreachable over ssh")
        return
    pools = ", ".join(f"{pn} {p['units'] - p['free']}/{p['units']} units used" for pn, p in sn["pools"].items())
    print(f"{name}: load {sn['load1']:.1f} on {sn['cpus']} cpus (normalized {sn['norm_load']:.2f}"
          f"{', incl. ' + format(sn['recent_threads'], 'g') + ' recent threads' if sn['recent_threads'] else ''}), "
          f"speed {sn['speed']:g} [{sn['speed_source']}], arch {sn['arch']}")
    print(f"  effective free capacity {sn['free_cpu_capacity']:g} (free cpus x speed); {pools}")
    if sn["memory_pressure"] != "unknown":
        print(f"  memory pressure: {sn['memory_pressure']}, new job threads: {sn['jobs']}")
    if sn["ci_workers"] or sn["ci_reserved"]:
        print(f"  CI workers: {sn['ci_workers']}, unknown: {sn['ci_unknown']}, reserved units: {sn['ci_reserved']}")
    if sn["measuring"]:
        print(f"  MEASURING: {describe_window(sn['measuring'])}")
    for resource, holder in sorted(sn["resources"].items()):
        if "legacy_jobs" in holder:
            print(f"  resource {resource}: occupied by matching pre-upgrade jobs ({len(holder['legacy_jobs'])})")
        else:
            print(f"  resource {resource} held by {holder.get('project', 'unknown')} pid={holder.get('pid', '?')}")
    for j in sn["running"]:
        print(f"    - {describe_holder(j)} [{j.get('threads', '?')} threads]")


def cmd_status(args) -> int:
    cfg = load_config()
    root = state_root(cfg)
    identity = queue_identity(cfg, root)
    ensure_state(root, cfg)
    g = gather(cfg, root)
    local, snaps = g["local"], g["snapshots"]
    decisions = recent_decisions(root)
    if args.json:
        hosts = {}
        for name in cfg["hosts"]:
            sn = snaps[name]
            hosts[name] = {"unreachable": True} if sn["down"] else {
                **sn, "running": sn["running"], "pools": sn["pools"]}
            hosts[name]["local_marker"] = measuring(root, name)
        print(json.dumps({**identity,
                          "local": {**local, **{k: v for k, v in snaps["local"].items() if k not in ("pools", "running")}},
                          "hosts": hosts, "decisions": decisions, "plan": plans(cfg, snaps)}, indent=2))
        return 0
    print(queue_description(identity))
    print_host("local (this machine)", snaps["local"], root)
    for pname, p in local["pools"].items():
        legacy = "" if pname in cfg["local"]["slots"] else "  (older pool, still held)"
        for h in unique_jobs(p["holders"]):
            if not legacy:
                continue
            print(f"    - {describe_holder(h)}{legacy}")
    for pname, waiters in local["queue"].items():
        for w in waiters:
            print(f"  queued {w.get('class')}: {w.get('project')} pid={w.get('pid')} "
                  f"{fmt_secs(time.time() - w.get('since', time.time()))}: {w.get('cmd', '')[:60]}")
    for name in cfg["hosts"]:
        print_host(name, snaps[name], root)
        if snaps[name]["down"] and measuring(root, name):
            print(f"  local marker says MEASURING: {measuring(root, name)}")
    if decisions:
        print("recent placements:")
        for d in decisions:
            print(f"  {time.strftime('%H:%M:%S', time.localtime(d['ts']))} {d['project']}: {d['why']}")
    return 0


def cmd_balance(args) -> int:
    cfg = load_config()
    root = state_root(cfg)
    identity = queue_identity(cfg, root)
    ensure_state(root, cfg)
    g = gather(cfg, root)
    snaps = g["snapshots"]
    arch = "any" if args.arch == "any" else normalize_arch(args.arch)
    result = plans(cfg, snaps, arch)
    if args.json:
        print(json.dumps({**identity,
                          "hosts": {n: {k: v for k, v in sn.items() if k != "classes"} for n, sn in snaps.items()},
                          "plan": result, "decisions": recent_decisions(root, 10)}, indent=2))
        return 0
    print(queue_description(identity))
    for name, sn in snaps.items():
        print_host(name if name != "local" else "local (this machine)", sn, root)
    print("a new portable job would go to:")
    for r in result:
        print(f"  {r['class']}/{r['latency']}: {r['chosen'] or 'nowhere yet (queued)'}")
        print(f"    {r['explain']}")
    return 0


def cmd_calibrate(args) -> int:
    cfg = load_config()
    root = state_root(cfg)
    ensure_state(root, cfg)
    calib = calibration(root)
    scores = {"local": {"score": bench(args.seconds), "ts": time.time(), **machine_facts()}}
    for name in cfg["hosts"]:
        if args.host and args.host != name:
            continue
        r = Remote(cfg, name, root)
        res = r.ensure_helper() and r.call("bench", r.req(seconds=args.seconds), timeout=60 + 3 * args.seconds)
        if res:
            scores[name] = {"score": res["score"], "ts": time.time(), "cpus": res["cpus"], "arch": res["arch"]}
        else:
            log(f"{name}: unreachable; not calibrated")
    calib.update(scores)
    atomic_write(os.path.join(root, "calibration.json"), calib)
    base = scores["local"]["score"]
    for name, sc in scores.items():
        machine = cfg["local"] if name == "local" else cfg["hosts"][name]
        print(f"{name}: {sc['score'] / 1e6:.2f} M ops/cpu-second, relative speed {sc['score'] / base:.2f} "
              f"(profile speed: {machine['speed']})")
    print("A profile speed that is a number always wins; set \"speed\": \"auto\" to use these ratios. "
          "The benchmark is a pure-Python mix, a rough guide to compile speed.")
    return 0


def ci_commands(host_cfg: dict, action: str) -> list[list[str]]:
    """Profile-defined pause/resume commands, run over ssh. `sudo` always gets -n: no password is ever requested."""
    cmds = []
    for cmd in host_cfg.get("pause_commands" if action == "pause" else "resume_commands", []):
        cmd = list(cmd)
        if cmd and cmd[0] == "sudo" and "-n" not in cmd[1:2]:
            cmd.insert(1, "-n")
        cmds.append(cmd)
    return cmds


def sudoers_rule(host_cfg: dict) -> str:
    """A NOPASSWD sudoers rule covering exactly the profile's pause and resume commands."""
    import getpass
    allowed = []
    for action in ("pause", "resume"):
        for cmd in ci_commands(host_cfg, action):
            if cmd[:2] == ["sudo", "-n"]:
                allowed.append(shlex.join(cmd[2:]).replace(",", "\\,"))
    if not allowed:
        return "# no sudo pause/resume commands configured for this host"
    return f"{getpass.getuser()} ALL=(root) NOPASSWD: " + ", \\\n  ".join(allowed)


def print_ci_commands(host_cfg: dict, action: str) -> None:
    for c in ci_commands(host_cfg, action):
        print("    ssh {} {}".format(host_cfg["ssh"], shlex.join(c)))


def owner_pid(requested: str | None) -> int | None:
    """The process whose exit ends the window: --owner-pid, else the calling process unless it is a shell
    (a one-shot shell exits as soon as the command returns, which would end the window at once)."""
    if requested == "none":
        return None
    if requested:
        try:
            return int(requested)
        except ValueError:
            die("--owner-pid takes a pid or 'none'", 2)
    parent = os.getppid()
    if proc_name(parent) in ONE_SHOT_SHELLS:
        log("owner not tracked (the caller is a shell); the window ends after --max or `measure end`. "
            "Pass --owner-pid PID of the long-lived process to end it when that exits")
        return None
    return parent


def cmd_measure(args) -> int:
    cfg = load_config()
    root = state_root(cfg)
    ensure_state(root, cfg)
    host = args.host or cfg["default_host"] or "local"
    os.makedirs(os.path.join(root, "measure"), exist_ok=True)
    is_local = host == "local"
    if not is_local and host not in cfg["hosts"]:
        die(f"unknown host {host!r}", 2)
    hcfg = {} if is_local else cfg["hosts"][host]
    remote = None if is_local else Remote(cfg, host, root)
    info = None
    if args.action == "begin":
        try:
            max_seconds = parse_duration(args.max) if args.max else DEFAULT_WINDOW_SECONDS
        except ValueError as exc:
            die(str(exc), 2)
        owner = owner_pid(args.owner_pid)
        info = window_info(args.reason or "", max_seconds, owner)

    def running_jobs() -> tuple[list, int, bool]:
        if is_local:
            jobs = unique_jobs(h for p in local_status(root, cfg)["pools"].values() for h in p["holders"])
            return jobs, 0, True
        pr = remote.probe()
        if pr is None:
            return [], 0, False
        busy, unknown, _ = ci_pressure(hcfg, {**pr, **github_pressure(root, host, hcfg["github_runners"])})
        return unique_jobs(pr["running"]), busy + unknown, True

    if args.action == "sudoers":
        if is_local:
            die("sudoers: pass --host with a configured remote host", 2)
        print(sudoers_rule(hcfg))
        return 0

    if args.action == "status":
        marker = measuring(root, host)
        jobs, workers, reachable = running_jobs()
        print(f"{host}: {'MEASURING ' + describe_window(marker) if marker else 'no measurement window'}")
        if not is_local:
            pr = remote.probe()
            if pr and pr["measuring"] and not marker:
                ended = window_status(pr["measuring"])["ended"]
                print(f"  remote marker only: {describe_window(pr['measuring'])}" + (f" (ended: {ended})" if ended else ""))
            elif not pr:
                print("  remote marker: unreachable")
        print(f"  running broker jobs: {len(jobs)}" + ("" if reachable else " (host unreachable)"))
        for j in jobs:
            print(f"    - {describe_holder(j)}")
        if not is_local:
            print(f"  busy or unverified CI workers: {workers}")
        return 0

    if args.action == "begin":
        existing = measuring(root, host)
        if existing and not args.force:
            die(f"{host} already has a measurement window: {describe_window(existing)}. "
                "Use `compute measure end` or --force.")
        if remote:
            res = remote.ensure_helper() and remote.call(
                "measure", remote.req(action="begin", marker=hcfg["measure_marker"], info=info, force=args.force))
            if not res:
                die(f"cannot reach {host}; no marker written. Retry when ssh works.")
            if not res.get("ok") and window_status(res.get("existing", {}))["ended"]:
                log(f"replacing an ended window on {host} ({window_status(res['existing'])['ended']})")
                res = remote.call("measure", remote.req(action="begin", marker=hcfg["measure_marker"], info=info, force=True))
            if not res or not res.get("ok"):
                die(f"remote marker already exists: {describe_window(res['existing'])}. Use --force to take over.")
        atomic_write(local_marker_path(root, host), info)
        forget_sample(root, host)
        jobs, workers, _ = running_jobs()
        print(f"measurement window open on {host}: new jobs queue; light jobs and --ignore-measure jobs are unaffected")
        print(f"  ends after {fmt_secs(info['max_seconds'])}" + (f" or when pid {info['owner_pid']} exits"
                                                              if info["owner_pid"] else ""))
        if is_local:
            print("local heavy and moderate jobs now queue until `compute measure end --host local`")
        print(f"running broker jobs to drain: {len(jobs)}")
        for j in jobs:
            print(f"  - {describe_holder(j)}")
        if remote:
            print(f"busy or unverified CI workers: {workers}")
            if args.pause and not ci_commands(hcfg, "pause"):
                log("--pause: no pause_commands are configured for this host")
            elif args.pause:
                if workers and not args.force:
                    log("CI is active or unverified on the host; not pausing (re-run with --force to override)")
                else:
                    pause_or_resume(remote, hcfg, "pause")
            elif ci_commands(hcfg, "pause"):
                print("pause background services (run these, or use --pause; `compute measure sudoers` prints a sudoers rule):")
                print_ci_commands(hcfg, "pause")
        if args.wait:
            deadline = time.time() + args.wait
            while time.time() < deadline:
                jobs, workers, ok = running_jobs()
                if ok and not jobs and (is_local or not workers):
                    print("host drained")
                    return 0
                time.sleep(5)
            log("timeout: jobs are still running on the host")
            return 3
        return 0 if not jobs else 3

    if args.action == "end":
        if remote:
            res = remote.ensure_helper() and remote.call("measure", remote.req(action="end", marker=hcfg["measure_marker"]))
            if not res:
                log(f"cannot reach {host}; remote marker may remain at {hcfg['measure_marker']}")
        try:
            os.unlink(local_marker_path(root, host))
        except FileNotFoundError:
            pass
        forget_sample(root, host)
        print(f"measurement window closed on {host}")
        if remote:
            if args.resume:
                pause_or_resume(remote, hcfg, "resume")
            elif ci_commands(hcfg, "resume"):
                print("if you paused background services, resume them:")
                print_ci_commands(hcfg, "resume")
        return 0
    return 2


def pause_or_resume(remote: Remote, hcfg: dict, action: str) -> None:
    for cmd in ci_commands(hcfg, action):
        cp = subprocess.run(remote.ssh_argv(shlex.join(cmd)), capture_output=True, text=True)
        label = shlex.join(cmd[2:] if cmd[:2] == ["sudo", "-n"] else cmd)[:80]
        if cp.returncode == 0:
            log(f"{action}: ok {label}")
        else:
            log(f"{action}: FAILED {label}: {cp.stderr.strip().splitlines()[-1] if cp.stderr.strip() else cp.returncode}"
                " (sudo -n needs the NOPASSWD rule; no password is ever sent)")


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="compute", description="Two-Mac compute broker")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="run a command in a slot: compute run --class heavy -- cargo test")
    r.add_argument("--class", dest="cls", choices=CLASSES, required=True)
    r.add_argument("--where", default="auto", help="auto, local, or a host name from the profile's compute.hosts")
    r.add_argument("--host", help="host used for auto overflow (default from config)")
    r.add_argument("--checksum", action="store_true", help="compare file contents for rsync even when timestamps match")
    r.add_argument("--sync", metavar="DIR", help="portable job: rsync DIR to the remote host when it runs there")
    r.add_argument("--artifacts", nargs="+", metavar="PATH", help="paths relative to --sync DIR to copy back")
    r.add_argument("--artifacts-dir", metavar="DIR", help="destination for returned paths (default: --sync DIR)")
    r.add_argument("--project", help="override the remote project name")
    r.add_argument("--name", help="override the remote dir name")
    r.add_argument("--resource", metavar="NAME", help="exclusive host resource required before CPU admission")
    r.add_argument("--include", action="append", help="extra rsync include pattern")
    r.add_argument("--exclude", action="append", help="extra rsync exclude pattern")
    r.add_argument("--ignore-measure", action="store_true", help="run even inside a measurement window")
    r.add_argument("--arch", default="any", choices=["any", "arm64", "aarch64", "x86_64", "amd64"],
                   help="only run on a host with this CPU architecture (default any)")
    r.add_argument("--latency", choices=["interactive", "batch"],
                   help="interactive: an agent waits on the result, prefer the fastest host (default for moderate and light); "
                        "batch: long work that may go to the slower host when the fast one is busy (default for heavy)")
    r.add_argument("--workload", type=str, help="stable task label for learning host-specific runtimes")
    r.add_argument("--priority", choices=PRIORITIES, help="queue priority, ages toward immediate")
    r.add_argument("--dry-run", action="store_true", help="show placement without reserving slots or sending source")
    r.add_argument("--require-tool", action="append", default=[], help="check executable availability before sync")
    r.add_argument("--expect", type=float, metavar="SECONDS", help="expected runtime on an idle fast host (placement hint)")
    r.add_argument("--no-fallback", action="store_true", help="fail instead of falling back when the host is unreachable")
    history = sub.add_parser("history", help="recent completion times, queue delays and exit codes")
    usage = sub.add_parser("usage", help="summarize up to 30 days of job timings by project and host")
    for report, limit in ((history, 20), (usage, 10000)):
        report.add_argument("--project")
        report.add_argument("--json", action="store_true")
        report.add_argument("--limit", type=int, default=limit)
    s = sub.add_parser("status", help="slots, queue, measurement windows and load on both Macs")
    s.add_argument("--json", action="store_true")
    b = sub.add_parser("balance", help="per-host load, running jobs, and where a new job would be placed")
    b.add_argument("--arch", default="any", choices=["any", "arm64", "aarch64", "x86_64", "amd64"])
    b.add_argument("--json", action="store_true")
    check = sub.add_parser("check-profile", help="validate a profile without accessing hosts or writing state")
    check.add_argument("path")
    c = sub.add_parser("calibrate", help="benchmark each host and report relative per-CPU speed")
    c.add_argument("--host")
    c.add_argument("--seconds", type=float, default=1.5)
    m = sub.add_parser("measure", help="exclusive measurement window on a host")
    m.add_argument("action", choices=["begin", "end", "status", "sudoers"])
    m.add_argument("--host", help="a configured host name (default: compute.default_host), or local")
    m.add_argument("--reason")
    m.add_argument("--wait", type=int, metavar="SECONDS", help="begin: wait for running jobs to drain")
    m.add_argument("--max", metavar="DURATION", help="begin: longest the window may last, e.g. 90m or 3h (default 3h)")
    m.add_argument("--owner-pid", metavar="PID",
                   help="begin: the window ends when this process exits (default: the caller unless it is a shell; 'none' to disable)")
    m.add_argument("--force", action="store_true")
    m.add_argument("--pause", action="store_true", help="begin: run the host's configured pause commands (sudo -n only)")
    m.add_argument("--resume", action="store_true", help="end: run the host's configured resume commands (sudo -n only)")
    return ap


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "_remote":
        return cmd_remote(argv[1:])
    rest: list[str] = []
    if "--" in argv:
        i = argv.index("--")
        argv, rest = argv[:i], argv[i + 1:]
    args = build_parser().parse_args(argv)
    if args.cmd == "run":
        return cmd_run(args, rest)
    if args.cmd in ("history", "usage"):
        if not 1 <= args.limit <= 10000:
            die("--limit must be 1 to 10000", 2)
        return cmd_history(args)
    if args.cmd == "status":
        return cmd_status(args)
    if args.cmd == "balance":
        return cmd_balance(args)
    if args.cmd == "calibrate":
        return cmd_calibrate(args)
    if args.cmd == "check-profile":
        load_config(args.path)
        return 0
    return cmd_measure(args)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
