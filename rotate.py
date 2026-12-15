#!/usr/bin/env python3
"""OP's free-tier escape hatch, ported from Hailer367/OP (./start) for ARTEX.

OP keeps the opencode TUI alive past the free-tier limit: when a limit line
appears in opencode's log it swaps the exit IP (Cloudflare WARP
re-registration / TOR circuit restart / next proxy from a list / your own
command), verifies the new route (trace answers with a *different* IP, TLS
to the gateway succeeds, and a throwaway probe actually gets an answer),
then resumes the same chat.

ARTEX has no TUI to kill and resume — it is a server whose LLM calls go to
the opencode gateway with the public key, and ARTEX ignores *_PROXY env
vars. So the adaptation is:

  * detection: tail ARTEX's log (`watch --art-log`) with OP's exact
    3-class patterns (noop > rotate > ask, ask throttled by ASK_COOLDOWN),
    or probe on demand (`status --probe`, `rotate`);
  * rotation: the same hunt, but the probe is one tiny chat-completion
    through the candidate route (the raw-gateway equivalent of OP's
    throwaway `opencode run --standalone --archived` — no opencode binary
    needed, and no shared background server to ignore the route);
  * applying: instead of reopening a TUI, the winning proxy is written
    onto ARTEX's oc-free/* LLM profiles (`proxy` field) via seed_artex,
    and persisted to state.json so seeding keeps using it.

The loop guard is OP's: ROTATE_GATE_MAX (5) rotations per
ROTATE_GATE_WINDOW (1800s); past that, watching stops instead of looping.

Commands mirror OP:
  status            resolve egress, show route/exit IP/gateway (+ --probe)
  up [--apply]      bring the route up and (optionally) apply it to ARTEX
  rotate [--apply]  verified hunt for a new exit IP
  watch --art-log F [--apply]   tail ARTEX log, rotate on limit lines
  test              offline self-test (fake trace + fake gateway + exec)

Config: ~/.config/artex-opencode/config (KEY=VALUE, environment wins) and
patterns.conf beside it (rotate=/ask=/noop=), exactly like OP.
State:   ~/.local/state/artex-opencode/ (rotate.log, rotations, ask.last,
         state.json, tor/ for the TOR method).

Stdlib + curl + the egress tools themselves (warp-cli / tor bridged to an
http proxy by the bundled socks_http_bridge.py — see tor_start).
Linux only, same as OP.
"""

import argparse
import json
import os
import random
import re
import shlex
import socket
import subprocess
import sys
import threading
import time

VERSION = "0.4.3+artex1"  # OP 0.4.3 mechanism, ARTEX adaptation

DEFAULTS = {
    "EGRESS": "auto",
    "AUTO_INSTALL": "1",
    "PROXY_LIST": "",
    "PROXY_TRY_MAX": "40",
    "PROXY_TIMEOUT": "8",
    "WARP_PORT": "40000",
    "WARP_WAIT": "15",
    "TOR_SOCKS": "9050",
    "TOR_HTTP": "8118",
    "TOR_WAIT": "45",
    "TRACE_URL": "https://www.cloudflare.com/cdn-cgi/trace",
    "GATEWAY_URL": "https://opencode.ai/",
    "GATEWAY_CHAT_URL": "https://opencode.ai/inference/openai/v1/chat/completions",
    "TRACE_CMD": "",
    "EGRESS_CMD": "",
    "PAT_ROTATE": "free-limit|free usage|usage limit|out of usage|insufficient credits|payment required|quota exceeded|limit reached",
    "PAT_ASK": "rate limit|too many requests|429",
    "PAT_NOOP": "compact|compaction|context length|context window|maximum context|invalid model|model not found",
    "ASK_COOLDOWN": "600",
    "LOG_MAX_KB": "1024",
    "ROTATE_TRIES": "8",
    "ROTATE_COOLDOWN": "2",
    "ROUTE_WAIT": "15",
    "ROTATE_GATE_MAX": "5",
    "ROTATE_GATE_WINDOW": "1800",
    "PROBE": "1",
    "PROBE_TIMEOUT": "30",
    "WATCH_INTERVAL": "1",
    "ASK": "0",
    "FREE_MODELS_FILE": "",
    # what ARTEX sees (may differ from the local proxy when ARTEX is in Docker)
    "ART_PROXY_URL": "",
}


class Ctx:
    def __init__(self, cfg, state_dir, apply_flag, art_url):
        self.cfg = cfg
        self.state = state_dir
        self.apply = apply_flag
        self.art_url = art_url
        self.log_path = os.path.join(state_dir, "rotate.log")
        self.rot_hist = os.path.join(state_dir, "rotations")
        self.ask_last = os.path.join(state_dir, "ask.last")
        self.state_json = os.path.join(state_dir, "state.json")
        self._re = {}
        for name in ("PAT_ROTATE", "PAT_ASK", "PAT_NOOP"):
            pat = cfg.get(name, "")
            self._re[name] = re.compile(pat, re.I) if pat else None

    def i(self, key):
        try:
            return int(self.cfg[key])
        except Exception:
            return int(DEFAULTS[key])

    def log(self, msg):
        line = f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {msg}"
        print(line, flush=True)
        try:
            with open(self.log_path, "a") as f:
                f.write(line + "\n")
        except OSError:
            pass

    def trim_log(self):
        try:
            mx = self.i("LOG_MAX_KB") * 1024
            if os.path.getsize(self.log_path) > mx:
                with open(self.log_path, "rb") as f:
                    f.seek(-mx // 2, os.SEEK_END)
                    tail = f.read()
                with open(self.log_path, "wb") as f:
                    f.write(tail)
        except OSError:
            pass


def load_config(cli_config):
    cfg = dict(DEFAULTS)
    xdg = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    config_path = cli_config or os.environ.get("ARTEOP_CONFIG") or os.path.join(xdg, "artex-opencode", "config")
    env_keys = set(os.environ)
    try:
        with open(config_path) as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                if k in cfg and k not in env_keys:
                    cfg[k] = v.strip()
    except OSError:
        pass
    for k in cfg:  # environment wins over the file, like OP
        if k in os.environ:
            cfg[k] = os.environ[k]
    patterns_path = os.path.join(os.path.dirname(config_path), "patterns.conf")
    try:
        with open(patterns_path) as f:
            for raw in f:
                line = raw.rstrip("\n")
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                key = {"rotate": "PAT_ROTATE", "ask": "PAT_ASK", "noop": "PAT_NOOP"}.get(k.strip())
                if key:
                    cfg[key] = v
    except OSError:
        pass
    if not cfg["FREE_MODELS_FILE"]:
        cfg["FREE_MODELS_FILE"] = os.path.join(os.path.dirname(os.path.abspath(__file__)), "free_models.json")
    return cfg, config_path


# --------------------------------------------------------------- classify
def classify(ctx, text):
    """rotate | ask | noop | None. noop first, so 'context limit reached'
    does not read as 'limit reached' (OP semantics)."""
    for cls, name in (("noop", "PAT_NOOP"), ("rotate", "PAT_ROTATE"), ("ask", "PAT_ASK")):
        rx = ctx._re[name]
        if rx and rx.search(text):
            return cls
    return None


def is_limit_text(ctx, text):
    return classify(ctx, text) in ("rotate", "ask")


# --------------------------------------------------------------- processes
def run(argv, timeout=30, shell=False, log_to=None):
    try:
        p = subprocess.run(argv, shell=shell, timeout=timeout,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        out = p.stdout or ""
        if log_to:
            with open(log_to, "a") as f:
                f.write(out)
        return p.returncode, out
    except Exception as e:  # noqa: BLE001
        return 1, f"{type(e).__name__}: {e}"


def have(cmd):
    return _which(cmd)


def _which(cmd):
    for d in os.environ.get("PATH", "").split(os.pathsep):
        p = os.path.join(d, cmd)
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return True
    return False


def port_open(port):
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def port_wait(port, want_up, tries):
    for _ in range(tries):
        if port_open(port) == want_up:
            return True
        time.sleep(1)
    return port_open(port) == want_up


# --------------------------------------------------------------- route probes
def trace(ctx, proxy):
    if ctx.cfg["TRACE_CMD"]:
        _, out = run(ctx.cfg["TRACE_CMD"], timeout=15, shell=True)
        return out
    argv = ["curl", "-s", "-m", "15"]
    if proxy:
        argv += ["-x", proxy]
    argv.append(ctx.cfg["TRACE_URL"])
    _, out = run(argv, timeout=20)
    return out


def parse_trace(text):
    ip = loc = warp = ""
    for line in text.splitlines():
        if line.startswith("ip="):
            ip = line[3:].strip()
        elif line.startswith("loc="):
            loc = line[4:].strip()
        elif line.startswith("warp="):
            warp = line[5:].strip()
    return ip, loc, warp


def current_ip(ctx, proxy):
    return parse_trace(trace(ctx, proxy))[0]


def gateway_ok(ctx, proxy):
    argv = ["curl", "-s", "-o", "/dev/null", "-m", "12", "-w", "%{http_code}"]
    if proxy:
        argv += ["-x", proxy]
    argv.append(ctx.cfg["GATEWAY_URL"])
    _, out = run(argv, timeout=20)
    code = out.strip()
    ok = code.startswith(("2", "3")) or code in ("401", "403", "404")
    if not ok:
        ctx.log(f"gateway probe: HTTP {code or 'down'}")
    return ok


# --------------------------------------------------------------- egress: WARP
def warp_root_prefix():
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        return []
    if _which("sudo") and run(["sudo", "-n", "true"], timeout=10)[0] == 0:
        return ["sudo", "-n"]
    return None


def warp_run_as_root(ctx, argv, timeout=300):
    pre = warp_root_prefix()
    if pre is None:
        return 1, "no root"
    return run(pre + argv, timeout=timeout, log_to=ctx.log_path)


def warp_install(ctx):
    if _which("warp-cli"):
        return True
    if ctx.cfg["AUTO_INSTALL"] != "1":
        ctx.log("warp missing, auto-install off")
        return False
    if warp_root_prefix() is None:
        ctx.log("warp missing, no root (installing needs root or passwordless sudo)")
        return False
    ctx.log("installing Cloudflare WARP (one time)")
    if _which("apt-get"):
        codename = "stable"
        try:
            with open("/etc/os-release") as f:
                for line in f:
                    if line.startswith("VERSION_CODENAME="):
                        codename = line.split("=", 1)[1].strip().strip('"')
        except OSError:
            pass
        if not _which("gpg"):
            warp_run_as_root(ctx, ["apt-get", "install", "-y", "-qq", "gnupg"])
        # curl output must pipe INTO gpg as root; do it with a shell pipeline.
        run("curl -fsSL https://pkg.cloudflareclient.com/pubkey.gpg | "
            + shlex.join((warp_root_prefix() or []) + ["gpg", "--yes", "--dearmor", "-o",
                                                      "/usr/share/keyrings/cloudflare-warp-archive-keyring.gpg"]),
            timeout=120, shell=True, log_to=ctx.log_path)
        run("printf 'deb [signed-by=/usr/share/keyrings/cloudflare-warp-archive-keyring.gpg] "
            f"https://pkg.cloudflareclient.com/ {codename} main\\n' | "
            + shlex.join((warp_root_prefix() or []) + ["tee", "/etc/apt/sources.list.d/cloudflare-client.list",
                                                      "/dev/null"]),
            timeout=60, shell=True, log_to=ctx.log_path)
        warp_run_as_root(ctx, ["apt-get", "update", "-qq"])
        warp_run_as_root(ctx, ["apt-get", "install", "-y", "-qq", "cloudflare-warp"])
    elif _which("dnf") or _which("yum"):
        mgr = "dnf" if _which("dnf") else "yum"
        run("curl -fsSL https://pkg.cloudflareclient.com/cloudflare-warp-ascii.repo | "
            + shlex.join((warp_root_prefix() or []) + ["tee", "/etc/yum.repos.d/cloudflare-warp.repo", "/dev/null"]),
            timeout=120, shell=True, log_to=ctx.log_path)
        warp_run_as_root(ctx, [mgr, "install", "-y", "cloudflare-warp"])
    return _which("warp-cli")


class Warp:
    def __init__(self, ctx):
        self.ctx = ctx
        self.tos = []
        self.new_syntax = False

    def cli(self, *args, timeout=30):
        argv = ["warp-cli", *self.tos, *args]
        pre = warp_root_prefix()
        if pre:
            argv = pre + argv
        return run(argv, timeout=timeout, log_to=self.ctx.log_path)

    def detect(self):
        self.tos = []
        if self.cli("--accept-tos", "status", timeout=15)[0] == 0:
            self.tos = ["--accept-tos"]
        _, help_out = run(["warp-cli", "--help"], timeout=15)
        self.new_syntax = bool(re.search(r"^\s*(mode|proxy)\s{2,}", help_out, re.M | re.I))
        self.ctx.log(f"warp: tos={'--accept-tos' if self.tos else 'none'} "
                     f"syntax={'new' if self.new_syntax else 'old'}")

    def svc_up(self):
        if _which("systemctl") and run(["systemctl", "is-active", "--quiet", "warp-svc"], timeout=15)[0] == 0:
            return True
        if _which("systemctl"):
            warp_run_as_root(self.ctx, ["systemctl", "enable", "--now", "warp-svc"])
            time.sleep(2)
            if run(["systemctl", "is-active", "--quiet", "warp-svc"], timeout=15)[0] == 0:
                return True
        if os.path.isfile("/usr/bin/warp-svc"):
            warp_run_as_root(self.ctx, ["sh", "-c", "nohup /usr/bin/warp-svc >/var/log/warp-svc.log 2>&1 &"])
            for _ in range(10):
                if run(["pgrep", "-x", "warp-svc"], timeout=10)[0] == 0:
                    return True
                time.sleep(1)
        return False

    def connected(self):
        _, out = self.cli("status", timeout=15)
        return re.search(r"(^|[^a-z])connected([^a-z]|$)", out.lower()) is not None

    def apply_mode(self):
        if self.new_syntax:
            self.cli("mode", "proxy")
            self.cli("proxy", "port", self.ctx.cfg["WARP_PORT"])
        else:
            self.cli("set-mode", "proxy")
            self.cli("set-proxy-port", self.ctx.cfg["WARP_PORT"])

    def proxy_ok(self):
        proxy = f"http://127.0.0.1:{self.ctx.cfg['WARP_PORT']}"
        _, t = run(["curl", "-s", "-m", "15", "-x", proxy, self.ctx.cfg["TRACE_URL"]], timeout=20)
        return bool(re.search(r"^warp=(on|plus)", t, re.M))

    def wait_connected(self):
        for _ in range(self.ctx.i("WARP_WAIT")):
            if self.connected():
                return True
            time.sleep(1)
        return False

    def up(self):
        if not _which("warp-cli"):
            self.ctx.log("warp-cli missing")
            return None
        if not self.svc_up():
            self.ctx.log("warp-svc is not running (needs root or passwordless sudo)")
            return None
        if self.cli("registration", "show", timeout=15)[0] != 0:
            if self.cli("registration", "new", timeout=60)[0] != 0:
                self.ctx.log("warp registration failed")
                return None
        self.apply_mode()
        self.cli("connect")
        if not self.wait_connected():
            self.ctx.log("warp did not connect")
            return None
        proxy = f"http://127.0.0.1:{self.ctx.cfg['WARP_PORT']}"
        if not self.proxy_ok():
            self.ctx.log("warp proxy is not answering with warp=on")
            return None
        return proxy if gateway_ok(self.ctx, proxy) else None

    def rotate(self):
        if not _which("warp-cli"):
            return None
        self.cli("disconnect")
        self.cli("registration", "delete", timeout=60)
        if self.cli("registration", "new", timeout=60)[0] != 0:
            self.ctx.log("warp re-registration failed")
            return None
        self.apply_mode()
        self.cli("connect")
        if not self.wait_connected():
            self.ctx.log("warp did not reconnect")
            return None
        proxy = f"http://127.0.0.1:{self.ctx.cfg['WARP_PORT']}"
        if not self.proxy_ok():
            self.ctx.log("warp proxy is not answering with warp=on")
            return None
        return proxy if gateway_ok(self.ctx, proxy) else None


# --------------------------------------------------------------- egress: TOR
def tor_start(ctx):
    # OP bridges tor through privoxy because opencode (Bun) cannot use a
    # SOCKS proxy from the environment. ARTEX has the mirror-image
    # constraint: its profile save API accepts only http/https proxy
    # URLs (verified live: "proxy URL must use http or https"), even
    # though its transport could speak socks5. Debian's privoxy also
    # proved unreliable here (privilege drop vs config access under a
    # normal home dir — local E2E). So tor is bridged by the bundled
    # socks_http_bridge.py: an http:// proxy on TOR_HTTP forwarding
    # through the tor SOCKS port, which curl and ARTEX both accept.
    if not _which("tor"):
        return None
    socks, http_port = ctx.i("TOR_SOCKS"), ctx.i("TOR_HTTP")
    tor_dir = os.path.join(ctx.state, "tor")
    tor_log = os.path.join(ctx.state, "tor.log")
    if not port_open(socks):
        os.makedirs(tor_dir, exist_ok=True)
        open(tor_log, "w").close()
        with open(tor_log, "ab") as lf:
            p = subprocess.Popen(
                ["tor", "--SocksPort", f"127.0.0.1:{socks}", "--DataDirectory", tor_dir,
                 "--Log", f"notice file {tor_log}"],
                stdout=lf, stderr=lf, start_new_session=True)
        with open(os.path.join(ctx.state, "tor.pid"), "w") as f:
            f.write(str(p.pid))
        for _ in range(ctx.i("TOR_WAIT")):
            try:
                with open(tor_log) as f:
                    if "Bootstrapped 100%" in f.read():
                        break
            except OSError:
                pass
            time.sleep(1)
    if not port_open(http_port):
        bridge = os.path.join(os.path.dirname(os.path.abspath(__file__)), "socks_http_bridge.py")
        with open(os.path.join(ctx.state, "bridge.log"), "ab") as lf:
            p = subprocess.Popen(
                [sys.executable, bridge, "--listen", f"127.0.0.1:{http_port}",
                 "--socks", f"127.0.0.1:{socks}"],
                stdout=lf, stderr=lf, start_new_session=True)
        with open(os.path.join(ctx.state, "bridge.pid"), "w") as f:
            f.write(str(p.pid))
        port_wait(http_port, True, 10)
    proxy = f"http://127.0.0.1:{http_port}"
    if gateway_ok(ctx, proxy):
        return proxy
    # Bridge failed: fall back to raw SOCKS for host-side tools (curl
    # probes still work; ARTEX profile apply will refuse socks5, loudly).
    ctx.log("tor http bridge not answering; falling back to socks5h (ARTEX cannot store socks5 proxies)")
    proxy = f"socks5h://127.0.0.1:{socks}"
    return proxy if gateway_ok(ctx, proxy) else None


def tor_stop(ctx):
    # stop the http bridge first (it is ours: pidfile in state)
    try:
        with open(os.path.join(ctx.state, "bridge.pid")) as f:
            os.kill(int(f.read().strip()), 15)
        os.remove(os.path.join(ctx.state, "bridge.pid"))
    except Exception:  # noqa: BLE001
        pass
    tor_dir = os.path.join(ctx.state, "tor")
    pidfile = os.path.join(ctx.state, "tor.pid")
    try:
        with open(pidfile) as f:
            pid = int(f.read().strip())
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            if f"DataDirectory {tor_dir}".encode() in f.read():
                os.kill(pid, 15)
    except Exception:  # noqa: BLE001
        pass
    run(["pkill", "-f", f"DataDirectory {tor_dir}"], timeout=10)
    try:
        os.remove(pidfile)
    except OSError:
        pass


def tor_rotate(ctx):
    tor_stop(ctx)
    port_wait(ctx.i("TOR_SOCKS"), False, 5)
    return tor_start(ctx)


# --------------------------------------------------------------- egress: proxy list / exec
def proxy_candidates(raw):
    return re.findall(r"[0-9]{1,3}(?:\.[0-9]{1,3}){3}:[0-9]{2,5}", raw)


def proxy_pick(ctx):
    src = ctx.cfg["PROXY_LIST"]
    if not src:
        return None
    if os.path.isfile(src):
        try:
            with open(src) as f:
                raw = f.read()
        except OSError:
            raw = ""
    else:
        _, raw = run(["curl", "-s", "-m", "20", src], timeout=30)
    cands = sorted(set(proxy_candidates(raw)))
    random.shuffle(cands)
    cands = cands[: ctx.i("PROXY_TRY_MAX")]
    if not cands:
        ctx.log("proxy list empty")
        return None
    for cand in cands:
        proxy = f"http://{cand}"
        _, t = run(["curl", "-s", "-m", str(ctx.i("PROXY_TIMEOUT")), "-x", proxy,
                   ctx.cfg["TRACE_URL"]], timeout=ctx.i("PROXY_TIMEOUT") + 10)
        ip, _, _ = parse_trace(t)
        if not ip:
            continue
        if gateway_ok(ctx, proxy):
            ctx.log(f"proxy {cand} -> {ip}")
            return proxy
    return None


def exec_up(ctx):
    if not ctx.cfg["EGRESS_CMD"]:
        return None
    _, out = run(ctx.cfg["EGRESS_CMD"], timeout=120, shell=True, log_to=ctx.log_path)
    proxy = re.sub(r"\s+", "", out)
    return proxy if gateway_ok(ctx, proxy) else None


# --------------------------------------------------------------- egress control
def resolve_method(ctx):
    """Port of OP resolve_method. Returns (method, proxy_url)."""
    mode = ctx.cfg["EGRESS"]
    if mode == "auto":
        method, proxy = "none", ""
        warp = Warp(ctx)
        if not _which("warp-cli"):
            warp_install(ctx)
        if _which("warp-cli"):
            warp.detect()
            p = warp.up()
            if p:
                method, proxy = "warp", p
        if method == "none" and _which("tor"):
            p = tor_start(ctx)
            if p:
                method, proxy = "tor", p
        if method == "none":
            p = proxy_pick(ctx)
            if p:
                method, proxy = "proxy", p
    elif mode == "warp":
        warp = Warp(ctx)
        if not _which("warp-cli"):
            warp_install(ctx)
        warp.detect()
        p = warp.up()
        method, proxy = ("warp", p) if p else ("none", "")
        if not p:
            ctx.log("warp did not come up")
    elif mode == "tor":
        p = tor_start(ctx)
        method, proxy = ("tor", p) if p else ("none", "")
        if not p:
            ctx.log("tor did not come up")
    elif mode == "proxy":
        p = proxy_pick(ctx)
        method, proxy = ("proxy", p) if p else ("none", "")
        if not p:
            ctx.log("no proxy answered")
    elif mode == "exec":
        p = exec_up(ctx)
        method, proxy = ("exec", p if p is not None else "") if p is not None else ("none", "")
        if p is None:
            ctx.log("egress command failed")
    elif mode == "none":
        method, proxy = "none", ""
    else:
        ctx.log(f"unknown egress: {mode}")
        raise SystemExit(2)
    ctx.log(f"egress={method} proxy={proxy or 'direct'}")
    return method, proxy


def egress_rotate(ctx, method):
    if method == "warp":
        if not _which("warp-cli"):
            return None
        warp = Warp(ctx)
        warp.detect()
        return warp.rotate()
    if method == "tor":
        return tor_rotate(ctx)
    if method == "proxy":
        return proxy_pick(ctx)
    if method == "exec":
        return exec_up(ctx)
    return None


# --------------------------------------------------------------- gate (OP loop guard)
def gate_consume(ctx):
    now = int(time.time())
    window, mx = ctx.i("ROTATE_GATE_WINDOW"), ctx.i("ROTATE_GATE_MAX")
    keep = []
    try:
        with open(ctx.rot_hist) as f:
            for line in f:
                line = line.strip()
                if line.isdigit() and now - int(line) < window:
                    keep.append(int(line))
    except OSError:
        pass
    if len(keep) >= mx:
        return False
    keep.append(now)
    with open(ctx.rot_hist, "w") as f:
        f.write("".join(f"{t}\n" for t in keep))
    return True


def gate_count(ctx):
    now = int(time.time())
    try:
        with open(ctx.rot_hist) as f:
            return sum(1 for line in f
                       if line.strip().isdigit() and now - int(line.strip()) < ctx.i("ROTATE_GATE_WINDOW"))
    except OSError:
        return 0


# --------------------------------------------------------------- probe
def probe_models(ctx):
    """Preferred chat models from the tracker output (big-pickle first)."""
    ids = []
    try:
        with open(ctx.cfg["FREE_MODELS_FILE"]) as f:
            doc = json.load(f)
        for m in doc.get("models", []):
            if m.get("artex_format") == "openai":
                ids.append(m["id"])
    except (OSError, ValueError):
        pass
    ids.sort(key=lambda x: 0 if x == "big-pickle" else 1)
    return ids or ["big-pickle"]


def classify_probe(ctx, body, http_code):
    """0 usable, 1 limited, 2 probe broken. Mirrors OP probe_ip classes:
    a limit answer means the route is burned; anything else broken keeps
    the route (it may be the model/key, not the IP)."""
    if "FreeUsageLimitError" in body or "FreeLimitGoActiveError" in body \
            or classify(ctx, body) == "rotate":
        return 1
    if http_code and http_code.startswith("2"):
        return 0
    return 2


def probe_ip(ctx, proxy):
    if ctx.cfg["PROBE"] != "1":
        return 0
    api_key = os.environ.get("OPENCODE_API_KEY") or "public"
    last = 2
    for model in probe_models(ctx):
        payload = {"model": model, "max_tokens": 1, "stream": False,
                   "messages": [{"role": "user", "content": "ok"}]}
        argv = ["curl", "-s", "-m", str(ctx.i("PROBE_TIMEOUT")), "-w", "\n%{http_code}",
                "-H", f"Authorization: Bearer {api_key}",
                "-H", "x-opencode-session: artex-opencode-probe",
                "-H", "Content-Type: application/json",
                "-d", json.dumps(payload)]
        if proxy:
            argv += ["-x", proxy]
        argv.append(ctx.cfg["GATEWAY_CHAT_URL"])
        _, out = run(argv, timeout=ctx.i("PROBE_TIMEOUT") + 15)
        body, _, code = out.rpartition("\n")
        rc = classify_probe(ctx, body or out, code.strip())
        if rc in (0, 1):
            return rc
        last = rc
    ctx.log(f"probe broken (not a limit) via models {probe_models(ctx)[:3]}")
    return last


# --------------------------------------------------------------- hunt
def hunt(ctx, method, proxy):
    """Rotate until trace answers w/ a different IP, TLS to the gateway
    works, and the probe survives. Returns (proxy, ip, loc) or None."""
    if method == "none":
        ctx.log("egress is none: nothing to rotate")
        return None
    prev = current_ip(ctx, proxy)
    start = time.time()
    same = 0
    for attempt in range(1, ctx.i("ROTATE_TRIES") + 1):
        print(f"  [{attempt}/{ctx.i('ROTATE_TRIES')}] rotating...")
        new_proxy = egress_rotate(ctx, method)
        if new_proxy is None:
            ctx.log("rotate failed")
            time.sleep(ctx.i("ROTATE_COOLDOWN"))
            continue
        proxy = new_proxy
        ip = loc = ""
        deadline = time.time() + ctx.i("ROUTE_WAIT")
        while time.time() < deadline:
            ip, loc, _ = parse_trace(trace(ctx, proxy))
            if ip:
                break
            time.sleep(1)
        if not ip:
            ctx.log("rotate route_down")
            time.sleep(ctx.i("ROTATE_COOLDOWN"))
            continue
        if not gateway_ok(ctx, proxy):
            ctx.log("rotate tls_broken")
            time.sleep(ctx.i("ROTATE_COOLDOWN"))
            continue
        ctx.log(f"exit IP {ip} ({loc or '??'}) in {int(time.time() - start)}s")
        if prev and ip == prev:
            same += 1
            ctx.log(f"same IP as before ({same}/{ctx.i('ROTATE_TRIES')})")
            if same >= ctx.i("ROTATE_TRIES"):
                ctx.log("rotate same_ip")
                return None
            time.sleep(ctx.i("ROTATE_COOLDOWN"))
            continue
        same = 0
        if ctx.cfg["PROBE"] == "1":
            rc = probe_ip(ctx, proxy)
            if rc == 0:
                ctx.log(f"rotate accepted ip={ip}")
                return proxy, ip, loc
            if rc == 1:
                ctx.log(f"rotate burned ip={ip}")
                prev = ip
                time.sleep(ctx.i("ROTATE_COOLDOWN"))
                continue
            ctx.log(f"rotate probe_broken ip={ip} (keeping route)")
            return proxy, ip, loc
        ctx.log(f"rotate accepted ip={ip}")
        return proxy, ip, loc
    ctx.log(f"no usable route after {ctx.i('ROTATE_TRIES')} attempts")
    return None


# --------------------------------------------------------------- state + ARTEX apply
def save_state(ctx, method, proxy, ip="", loc=""):
    art_proxy = ctx.cfg["ART_PROXY_URL"] if ctx.cfg["ART_PROXY_URL"] else proxy
    # Preserve a previously applied non-loopback ARTEX proxy (containerized
    # ARTEX): a status run must not clobber it with the loopback bridge URL.
    if not ctx.cfg["ART_PROXY_URL"]:
        try:
            with open(ctx.state_json) as f:
                prev_art = json.load(f).get("art_proxy_url", "")
            if prev_art and "127.0.0.1" not in prev_art and "localhost" not in prev_art:
                art_proxy = prev_art
        except Exception:  # noqa: BLE001
            pass
    doc = {"method": method, "proxy_url": proxy, "art_proxy_url": art_proxy,
           "exit_ip": ip, "loc": loc, "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    try:
        with open(ctx.state_json, "w") as f:
            json.dump(doc, f, indent=1)
    except OSError:
        pass
    return doc


def apply_route(ctx, proxy):
    art_proxy = ctx.cfg["ART_PROXY_URL"] if ctx.cfg["ART_PROXY_URL"] else proxy
    if not ctx.apply:
        ctx.log(f"route ready (local={proxy or 'direct'} art={art_proxy or 'direct'}); "
                "pass --apply to write it into ARTEX profiles")
        return 0
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import seed_artex  # noqa: PLC0415
    token = os.environ.get("ARTEX_TOKEN", "")
    api_key = os.environ.get("OPENCODE_API_KEY") or "public"
    n = seed_artex.apply_proxy(ctx.art_url, token, art_proxy, api_key)
    ctx.log(f"applied proxy to {n} oc-free/* profile(s): {art_proxy or 'direct'}")
    return n


# --------------------------------------------------------------- watch
def ask_prompt():
    try:
        if not sys.stdin.isatty():
            return True
    except Exception:  # noqa: BLE001
        return True
    import select
    print("  rate limit, rotate the IP now? [Y/n] ", end="", flush=True)
    try:
        r, _, _ = select.select([sys.stdin], [], [], 60)
    except (OSError, ValueError):
        return True
    if not r:
        return True
    ans = sys.stdin.readline().strip().lower()
    return not ans.startswith("n")


def do_rotate(ctx, method, proxy, gated):
    if gated and not gate_consume(ctx):
        ctx.log(f"loop guard: {ctx.i('ROTATE_GATE_MAX')} rotations in "
                f"{ctx.i('ROTATE_GATE_WINDOW') // 60} minutes; stopping")
        return None, 1
    res = hunt(ctx, method, proxy)
    if not res:
        return None, 0
    new_proxy, ip, loc = res
    save_state(ctx, method, new_proxy, ip, loc)
    apply_route(ctx, new_proxy)
    return (new_proxy, ip, loc), 0


def watch(ctx, method, proxy, art_logs):
    positions = {}
    for path in art_logs:
        try:
            positions[path] = os.path.getsize(path)
        except OSError:
            positions[path] = 0
    ctx.log(f"watching {', '.join(art_logs)} for limit lines "
            f"(rotate/ask/noop classes, gate {ctx.i('ROTATE_GATE_MAX')}/{ctx.i('ROTATE_GATE_WINDOW')}s)")
    while True:
        time.sleep(ctx.i("WATCH_INTERVAL"))
        for path in art_logs:
            try:
                size = os.path.getsize(path)
            except OSError:
                continue
            pos = positions[path]
            if size < pos:  # truncated/rotated log: restart from 0
                pos = 0
            if size <= pos:
                continue
            with open(path, "rb") as f:
                f.seek(pos)
                chunk = f.read().decode("utf-8", "replace")
            positions[path] = size
            for line in chunk.splitlines():
                kind = classify(ctx, line)
                if not kind:
                    continue
                ctx.log(f"watch: {kind} line in {os.path.basename(path)}: {line[:160]}")
                if kind == "noop":
                    continue
                if kind == "ask":
                    if ctx.cfg["ASK"] != "1":
                        try:
                            with open(ctx.ask_last) as f:
                                last = int(f.read().strip() or 0)
                        except (OSError, ValueError):
                            last = 0
                        if int(time.time()) - last < ctx.i("ASK_COOLDOWN"):
                            ctx.log("watch: rate limit inside the cooldown, ignored")
                            continue
                    with open(ctx.ask_last, "w") as f:
                        f.write(str(int(time.time())))
                    if ctx.cfg["ASK"] == "1" and not ask_prompt():
                        ctx.log("watch: operator declined rotation; staying on this route")
                        continue
                res, rc = do_rotate(ctx, method, proxy, gated=True)
                if rc == 1:
                    return 1
                if res:
                    proxy = res[0]
                else:
                    ctx.log("watch: hunt failed; staying on current route, still watching")


# --------------------------------------------------------------- commands
def cmd_status(ctx, want_probe):
    method, proxy = resolve_method(ctx)
    ip, loc, _ = parse_trace(trace(ctx, proxy))
    print(f"artex-rotate {VERSION}")
    print(f"  egress      {method}")
    print(f"  proxy       {proxy or 'direct'}")
    print(f"  art proxy   {ctx.cfg['ART_PROXY_URL'] or proxy or 'direct'}")
    print(f"  exit IP     {ip or 'unknown'}")
    print(f"  country     {loc or '??'}")
    print(f"  gateway     {'reachable' if gateway_ok(ctx, proxy) else 'blocked'}")
    if want_probe:
        rc = probe_ip(ctx, proxy)
        print(f"  probe       { {0: 'usable', 1: 'LIMITED (burned route)', 2: 'broken (not a limit)'}[rc] }")
    print(f"  state       {ctx.state}")
    print(f"  log         {ctx.log_path}")
    print(f"  rotations   {gate_count(ctx)} in the last {ctx.i('ROTATE_GATE_WINDOW') // 60} min"
          f" (gate max {ctx.i('ROTATE_GATE_MAX')})")
    save_state(ctx, method, proxy, ip, loc)
    return 0


def cmd_rotate(ctx):
    method, proxy = resolve_method(ctx)
    ip, loc, _ = parse_trace(trace(ctx, proxy))
    save_state(ctx, method, proxy, ip, loc)
    print(f"current exit IP {ip or 'unknown'} {loc}")
    res, _rc = do_rotate(ctx, method, proxy, gated=False)
    if not res:
        print("no new route", file=sys.stderr)
        return 1
    new_proxy, nip, nloc = res
    print(f"new exit IP {nip} {nloc}")
    return 0


def cmd_up(ctx):
    method, proxy = resolve_method(ctx)
    ip, loc, _ = parse_trace(trace(ctx, proxy))
    save_state(ctx, method, proxy, ip, loc)
    apply_route(ctx, proxy)
    print(f"route up: egress={method} proxy={proxy or 'direct'} exit IP {ip or 'unknown'} {loc}")
    if method == "none" and ctx.cfg["EGRESS"] != "none":
        print("warning: no egress method came up; ARTEX profiles use the plain route "
              "and cannot rotate", file=sys.stderr)
    return 0


def cmd_watch(ctx, art_logs):
    method, proxy = resolve_method(ctx)
    ip, loc, _ = parse_trace(trace(ctx, proxy))
    save_state(ctx, method, proxy, ip, loc)
    apply_route(ctx, proxy)
    return watch(ctx, method, proxy, art_logs)


# --------------------------------------------------------------- self-test
def cmd_test(ctx):
    """Offline except a loopback fake gateway: fake trace that changes IP
    per rotation (OP's TRACE_CMD trick), one burned probe, then usable."""
    import http.server
    import tempfile
    import threading

    print("artex-rotate self-test (offline; loopback fake gateway)")
    tmp = tempfile.mkdtemp(prefix="artex-op-test.")
    state_dir = os.path.join(tmp, "state")
    os.makedirs(state_dir)
    trace_file = os.path.join(tmp, "trace")
    counter = os.path.join(tmp, "n")
    with open(trace_file, "w") as f:
        f.write("ip=10.0.0.1\nloc=XX\n")
    with open(counter, "w") as f:
        f.write("1")

    calls = {"chat": 0}

    class FakeGateway(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def do_POST(self):
            calls["chat"] += 1
            body = b'{"error":{"type":"FreeUsageLimitError","message":"Free usage limit reached"}}' \
                if calls["chat"] == 1 else b'{"choices":[{"message":{"content":"ok"}}]}'
            self.send_response(429 if calls["chat"] == 1 else 200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeGateway)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        rot_script = os.path.join(tmp, "rot.sh")
        with open(rot_script, "w") as f:
            f.write(f"#!/usr/bin/env bash\nn=$(cat {counter}); n=$((n+1)); echo $n > {counter}\n"
                    f"printf 'ip=10.0.0.%s\\nloc=XX\\n' \"$n\" > {trace_file}\n")
        os.chmod(rot_script, 0o755)

        tctx = Ctx(dict(ctx.cfg), state_dir, False, ctx.art_url)
        tctx.cfg.update({
            "EGRESS": "exec", "EGRESS_CMD": rot_script,
            "TRACE_CMD": f"cat {shlex.quote(trace_file)}",
            "GATEWAY_URL": f"http://127.0.0.1:{port}/",
            "GATEWAY_CHAT_URL": f"http://127.0.0.1:{port}/chat",
            "ROTATE_TRIES": "4", "ROTATE_COOLDOWN": "0", "ROUTE_WAIT": "3",
            "WATCH_INTERVAL": "1", "FREE_MODELS_FILE": os.path.join(tmp, "none.json"),
        })
        tctx._re = {name: (re.compile(tctx.cfg[name], re.I) if tctx.cfg[name] else None)
                    for name in ("PAT_ROTATE", "PAT_ASK", "PAT_NOOP")}

        # unit-ish checks inside the test, mirroring OP's class semantics
        assert classify(tctx, "context length exceeded; limit reached") == "noop"
        assert classify(tctx, "free usage limit reached") == "rotate"
        assert classify(tctx, "429 rate limit") == "ask"
        assert parse_trace("ip=1.2.3.4\nloc=NL\nwarp=on\n") == ("1.2.3.4", "NL", "on")
        assert set(proxy_candidates("x 9.9.9.9:8080 y 9.9.9.9:8080 8.8.8.8:3128")) == \
            {"9.9.9.9:8080", "8.8.8.8:3128"}
        assert classify_probe(tctx, '{"error":{"type":"FreeUsageLimitError"}}', "429") == 1
        assert classify_probe(tctx, '{"error":{"type":"FreeLimitGoActiveError"}}', "429") == 1
        assert classify_probe(tctx, '{"choices":[]}', "200") == 0
        assert classify_probe(tctx, '{"error":"model is unavailable"}', "400") == 2
        assert classify_probe(tctx, "context length exceeded", "400") == 2
        assert gate_consume(tctx) and gate_consume(tctx)
        print("  classify/trace/gate checks ok")

        res = hunt(tctx, "exec", "")
        rotations = int(open(counter).read().strip()) - 1
        ok = bool(res) and res[1] == "10.0.0.3" and calls["chat"] == 2 and rotations == 2
        print(f"  rotations={rotations} (expect 2)  probe calls={calls['chat']} (expect 2: burned, then ok)")
        print(f"  final ip={res[1] if res else None} (expect 10.0.0.3)")
        print("  PASS" if ok else "  FAIL")
        return 0 if ok else 1
    finally:
        srv.shutdown()


USAGE = f"""artex-rotate {VERSION} - OP ported to ARTEX: keep ARTEX on free opencode models
past the free-tier limit by rotating the exit IP (public key).

  status [--probe]              resolve egress, show route/exit IP/gateway
  up [--apply]                  bring the route up; --apply writes it into ARTEX profiles
  rotate [--apply]              verified hunt for a new exit IP
  watch --art-log FILE [--apply]  tail ARTEX log; rotate on limit lines (gate-guarded)
  test                          offline self-test

options
  --egress auto|warp|tor|proxy|exec|none
  --apply                       write the route into ARTEX oc-free/* profile proxies
  --art-url URL                 ARTEX base URL (default $ARTEX_URL or http://127.0.0.1:8787)
  --art-proxy-url URL           proxy as ARTEX sees it (e.g. http://host.docker.internal:40000)
  --state-dir DIR               default ~/.local/state/artex-opencode
  --config FILE                 default ~/.config/artex-opencode/config
  --dry-run                     print the plan, change nothing

After a rotation (or in watch mode), ARTEX un-rotated models keep working:
profiles fail over on quota, and every oc-free/* profile is repointed at
the new proxy. In-flight turns finish on the old provider construction;
new turns use the new route.
"""


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    cmd = "status"
    if argv and argv[0] in ("status", "up", "rotate", "watch", "test", "help", "-h", "--help"):
        cmd = argv.pop(0)
    ap = argparse.ArgumentParser(add_help=False)
    ap.add_argument("--egress")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--probe", action="store_true")
    ap.add_argument("--no-probe", action="store_true")
    ap.add_argument("--art-log", action="append", default=[])
    ap.add_argument("--art-url")
    ap.add_argument("--art-proxy-url")
    ap.add_argument("--state-dir")
    ap.add_argument("--config")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("-h", "--help", action="store_true")
    args, unknown = ap.parse_known_args(argv)
    if unknown or args.help or cmd in ("help", "-h", "--help"):
        print(USAGE)
        return 2 if unknown else 0

    cfg, config_path = load_config(args.config)
    if args.egress:
        cfg["EGRESS"] = args.egress
    if args.no_probe:
        cfg["PROBE"] = "0"
    if args.art_proxy_url is not None:
        cfg["ART_PROXY_URL"] = args.art_proxy_url
    xdg_state = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    state_dir = args.state_dir or os.environ.get("ARTEOP_STATE") or os.path.join(xdg_state, "artex-opencode")
    os.environ["ARTEOP_STATE"] = state_dir  # seed_artex.state_proxy() reads this
    os.makedirs(state_dir, exist_ok=True)
    try:
        os.chmod(state_dir, 0o700)
    except OSError:
        pass
    art_url = args.art_url or os.environ.get("ARTEX_URL", "http://127.0.0.1:8787")
    ctx = Ctx(cfg, state_dir, args.apply, art_url)
    ctx.trim_log()

    if args.dry_run:
        print(f"artex-rotate {VERSION} (dry run)")
        print(f"  command    {cmd}" + (" --apply" if args.apply else ""))
        print(f"  egress     {cfg['EGRESS']}  art-proxy {cfg['ART_PROXY_URL'] or '(= local proxy)'}")
        print(f"  probe      {'on' if cfg['PROBE'] == '1' else 'off'} models={probe_models(ctx)[:3]}")
        print(f"  gate       {cfg['ROTATE_GATE_MAX']} per {cfg['ROTATE_GATE_WINDOW']}s")
        print(f"  config     {config_path}")
        print(f"  state      {state_dir}")
        return 0

    if args.apply and not os.environ.get("ARTEX_TOKEN"):
        print("warning: --apply without ARTEX_TOKEN; ARTEX API calls will likely 401", file=sys.stderr)

    if cmd == "test":
        return cmd_test(ctx)
    if cmd == "status":
        return cmd_status(ctx, args.probe)
    if cmd == "up":
        return cmd_up(ctx)
    if cmd == "rotate":
        return cmd_rotate(ctx)
    if cmd == "watch":
        if not args.art_log:
            print("error: watch needs --art-log FILE (the ARTEX server log to tail)", file=sys.stderr)
            return 2
        return cmd_watch(ctx, args.art_log)
    print(USAGE)
    return 2


if __name__ == "__main__":
    sys.exit(main())
