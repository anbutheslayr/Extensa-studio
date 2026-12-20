"""Extensa/LLM server lifecycle: discovery-based, port/PID aware, bounded and abortable.

Design rules
  * We find the server by the PORT in the API URL (not by image name), so a Python/wrapper
    launcher, extensa.exe or anything else listening on 8087 is handled the same way.
  * Kill = process tree of the listening PID (taskkill /T on Windows). Image-name kills are
    opt-in only (`kill_image`).
  * We wait for the port to be free BEFORE launching, then poll /v1/models until healthy.
  * Never restart more than `max_restarts` times, honour a cooldown, and report actionable
    diagnostics instead of looping.
  * The start script is discovered (explicit > env > builder dir > EXTENSA_DIR > cwd) and we
    refuse a script that would launch the builder itself.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import signal
import socket
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Callable

from common import AbortController, GenerationAborted

IS_WINDOWS = os.name == "nt"
BUILDER_DIR = os.path.dirname(os.path.abspath(__file__))

OOM_MARKERS = (
    "replicate_embed",
    "cudahostalloc",
    "engine state recovery reset failed",
    "online_spec_reset",
    "out of memory",
    "cuda error: out of memory",
    "cudamalloc",
)
CONNECTION_MARKERS = ("10054", "10061", "connection refused", "connection reset", "remote end closed", "connection aborted")


def is_oom_text(text: str) -> bool:
    low = (text or "").lower()
    return any(m in low for m in OOM_MARKERS)


def is_connection_text(text: str) -> bool:
    low = (text or "").lower()
    return any(m in low for m in CONNECTION_MARKERS)


def models_url_from_chat_url(api_url: str) -> str:
    idx = api_url.find("/v1/")
    return (api_url[:idx] + "/v1/models") if idx != -1 else api_url.rstrip("/") + "/models"


def port_from_url(api_url: str) -> int:
    u = urllib.parse.urlparse(api_url)
    return u.port or (443 if u.scheme == "https" else 80)


def host_from_url(api_url: str) -> str:
    return urllib.parse.urlparse(api_url).hostname or "127.0.0.1"


@dataclass
class ServerConfig:
    api_url: str = "http://127.0.0.1:8087/v1/chat/completions"
    auto_restart: bool = True
    start_cmd: str = ""            # explicit command line or path to .bat/.cmd/.sh
    start_cwd: str = ""
    kill_image: str = ""           # optional fallback image name, e.g. "extensa.exe" (off by default)
    max_restarts: int = 3
    ready_timeout: int = 180
    cooldown: int = 20
    port_free_timeout: int = 45
    dry_run: bool = False          # log what would happen, touch nothing
    backoff_base: float = 8.0      # first OOM backoff (doubles per attempt, capped at 90s)


@dataclass
class RestartResult:
    ok: bool
    message: str
    pids_killed: list[int] = field(default_factory=list)


# ---------------------------------------------------------------------------- #
# discovery helpers
# ---------------------------------------------------------------------------- #
def discover_start_script(explicit: str = "") -> tuple[str, str]:
    """Returns (command_or_path, how_found). Empty string if nothing found."""
    if explicit.strip():
        return explicit.strip(), "explicit setting"
    for env in ("EXTENSA_START_CMD", "EXTENSA_START_BAT"):
        v = os.environ.get(env, "").strip()
        if v:
            return v, f"env {env}"
    candidates = [
        (os.path.join(BUILDER_DIR, "start.bat"), "builder dir"),
        (os.path.join(os.environ.get("EXTENSA_DIR", ""), "start.bat") if os.environ.get("EXTENSA_DIR") else "", "EXTENSA_DIR"),
        (r"D:\extensa\start.bat", "legacy default"),
        (os.path.join(os.getcwd(), "start.bat"), "cwd"),
    ]
    for path, how in candidates:
        if path and os.path.isfile(path):
            return path, how
    return "", "not found"


def script_launches_builder(path: str) -> bool:
    """Guards against restarting 'the server' by running a bat that starts the builder/GUI itself."""
    try:
        if not os.path.isfile(path):
            return False
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            txt = fh.read().lower()
    except OSError:
        return False
    return ("auto_build_gui" in txt or "auto_build.py" in txt) and not re.search(r"extensa|llama|vllm|server|8087", txt)


def parse_netstat(text: str, port: int) -> set[int]:
    """Parses `netstat -ano -p tcp` output (Windows) for LISTENING sockets on `port`."""
    pids: set[int] = set()
    for ln in text.splitlines():
        parts = ln.split()
        if len(parts) >= 5 and parts[0].upper() == "TCP" and parts[3].upper() == "LISTENING" \
                and parts[1].rsplit(":", 1)[-1] == str(port) and parts[4].isdigit():
            pids.add(int(parts[4]))
    return pids


def find_listening_pids(port: int) -> list[int]:
    pids: set[int] = set()
    try:
        import psutil  # type: ignore
        for c in psutil.net_connections(kind="tcp"):
            if c.status == psutil.CONN_LISTEN and c.laddr and c.laddr.port == port and c.pid:
                pids.add(c.pid)
        if pids:
            return sorted(pids)
    except Exception:
        pass
    try:
        if IS_WINDOWS:
            out = subprocess.run(["netstat", "-ano", "-p", "tcp"], capture_output=True, text=True, timeout=15).stdout
            pids |= parse_netstat(out, port)
        else:
            r = subprocess.run(["lsof", "-t", f"-iTCP:{port}", "-sTCP:LISTEN"], capture_output=True, text=True, timeout=15)
            for tok in r.stdout.split():
                if tok.isdigit():
                    pids.add(int(tok))
            if not pids:
                r = subprocess.run(["ss", "-ltnpH", f"sport = :{port}"], capture_output=True, text=True, timeout=15)
                pids.update(int(x) for x in re.findall(r"pid=(\d+)", r.stdout))
    except Exception:
        pass
    pids.discard(os.getpid())
    return sorted(pids)


def find_wrapper_pids_windows(child_pids: list[int], script: str = "") -> list[int]:
    """Finds enclosing cmd.exe (:loop) wrapper PIDs on Windows so taskkill /T stops the respawn loop too."""
    if not IS_WINDOWS:
        return []
    targets: set[int] = set()
    script_name = os.path.basename(script).lower() if script else "start.bat"
    try:
        import psutil  # type: ignore
        for pid in child_pids:
            try:
                p = psutil.Process(pid)
                for anc in p.parents():
                    name = (anc.name() or "").lower()
                    cmd = " ".join(anc.cmdline() or []).lower()
                    if "cmd.exe" in name and (script_name in cmd or "start.bat" in cmd or "extensa" in cmd):
                        targets.add(anc.pid)
            except Exception:
                pass
        if targets:
            return sorted(targets)
    except Exception:
        pass
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "Get-CimInstance Win32_Process -Filter \"Name='cmd.exe'\" | Select-Object ProcessId,CommandLine | ConvertTo-Json"],
            capture_output=True, text=True, timeout=6,
        )
        if r.returncode == 0 and r.stdout.strip():
            rows = json.loads(r.stdout)
            if isinstance(rows, dict):
                rows = [rows]
            for row in rows or []:
                cmd = str(row.get("CommandLine") or "").lower()
                pid = row.get("ProcessId")
                if pid and int(pid) != os.getpid() and (script_name in cmd or "start.bat" in cmd):
                    targets.add(int(pid))
    except Exception:
        pass
    return sorted(targets)


def stop_server_processes(port: int, script: str = "", kill_image: str = "", log_fn: Callable[[str], None] | None = None) -> list[int]:
    """Stops the listening server AND its enclosing start.bat cmd.exe loop so it cannot respawn."""
    pids = find_listening_pids(port)
    wrappers = find_wrapper_pids_windows(pids, script)
    killed: list[int] = []
    # Kill enclosing cmd.exe loop wrappers FIRST so they don't restart the child 5s later
    for wpid in wrappers:
        if kill_process_tree(wpid):
            killed.append(wpid)
            if log_fn:
                log_fn(f"  stopped wrapper PID {wpid} (process tree)")
    for pid in pids:
        if pid in killed:
            continue
        if kill_process_tree(pid):
            killed.append(pid)
            if log_fn:
                log_fn(f"  stopped PID {pid} (process tree)")
        elif log_fn:
            log_fn(f"  WARNING: could not stop PID {pid}")
    if kill_image and IS_WINDOWS:
        subprocess.run(["taskkill", "/F", "/IM", kill_image], capture_output=True, text=True)
    return killed


def kill_process_tree(pid: int) -> bool:
    if pid == os.getpid():
        return False
    try:
        if IS_WINDOWS:
            r = subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, text=True, timeout=20)
            return r.returncode == 0
        try:
            import psutil  # type: ignore
            p = psutil.Process(pid)
            kids = p.children(recursive=True)
            for k in kids:
                try:
                    k.terminate()
                except Exception:
                    pass
            p.terminate()
            _, alive = psutil.wait_procs([p, *kids], timeout=8)
            for a in alive:
                try:
                    a.kill()
                except Exception:
                    pass
            return True
        except ImportError:
            os.kill(pid, signal.SIGTERM)
            for _ in range(40):
                time.sleep(0.2)
                try:
                    os.kill(pid, 0)
                except OSError:
                    return True
            os.kill(pid, signal.SIGKILL)
            return True
    except Exception:
        return False


def port_is_open(host: str, port: int, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def check_health(api_url: str, timeout: float = 5.0) -> bool:
    try:
        req = urllib.request.Request(models_url_from_chat_url(api_url), method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as r:
            if r.status != 200:
                return False
            body = r.read(65536)
        try:
            json.loads(body.decode("utf-8", "replace"))
        except Exception:
            pass  # 200 is good enough for servers with non-JSON /models
        return True
    except Exception:
        return False


# ---------------------------------------------------------------------------- #
# controller
# ---------------------------------------------------------------------------- #
class ServerController:
    """One instance per run (not module global) -> no cross-thread global mutation."""

    def __init__(self, cfg: ServerConfig, log: Callable[[str], None] | None = None) -> None:
        self.cfg = cfg
        self._log = log or (lambda m: print(m, flush=True))
        self._lock = threading.Lock()
        self.restart_count = 0
        self.last_restart_ts = 0.0

    def log(self, msg: str) -> None:
        self._log(msg)

    # -- health ---------------------------------------------------------------
    def wait_ready(self, abort: AbortController | None, timeout: float | None = None, quiet: bool = False) -> bool:
        timeout = self.cfg.ready_timeout if timeout is None else timeout
        deadline = time.time() + timeout
        delay = 1.0
        while time.time() < deadline:
            if abort:
                abort.raise_if_aborted()
            if check_health(self.cfg.api_url):
                if not quiet:
                    self.log("Server healthy (/v1/models 200).")
                return True
            if abort:
                abort.sleep(delay)
            else:
                time.sleep(delay)
            delay = min(5.0, delay * 1.5)
        if not quiet:
            self.log(f"Server did not become healthy within {int(timeout)}s.")
        return False

    def backoff_wait(self, attempt: int, abort: AbortController | None, base: float | None = None, cap: float = 90.0) -> None:
        """Gives the allocator/driver time to recover after an OOM. Exponential, abortable."""
        base = self.cfg.backoff_base if base is None else base
        delay = min(cap, base * (2 ** max(0, attempt - 1)))
        self.log(f"  [oom-backoff] waiting {delay:.0f}s for the server to release memory...")
        if abort:
            abort.sleep(delay)
        else:
            time.sleep(delay)

    # -- restart ---------------------------------------------------------------
    def diagnostics(self) -> str:
        port = port_from_url(self.cfg.api_url)
        script, how = discover_start_script(self.cfg.start_cmd)
        pids = find_listening_pids(port)
        return (
            f"port={port} listening_pids={pids or 'none'} start_script={script or 'NOT FOUND'} ({how}) "
            f"restarts={self.restart_count}/{self.cfg.max_restarts} auto_restart={self.cfg.auto_restart}"
        )

    def restart(self, reason: str, abort: AbortController | None = None) -> RestartResult:
        if not self.cfg.auto_restart:
            return RestartResult(False, "auto-restart disabled")
        with self._lock:
            if abort:
                abort.raise_if_aborted()
            if self.restart_count >= self.cfg.max_restarts:
                return RestartResult(False, f"restart limit ({self.cfg.max_restarts}) reached")
            wait = self.cfg.cooldown - (time.time() - self.last_restart_ts)
            if self.last_restart_ts and wait > 0:
                self.log(f"Restart cooldown: waiting {wait:.0f}s...")
                if abort:
                    abort.sleep(wait)
                else:
                    time.sleep(wait)

            script, how = discover_start_script(self.cfg.start_cmd)
            port, host = port_from_url(self.cfg.api_url), host_from_url(self.cfg.api_url)
            if not script:
                return RestartResult(False, "no start script found. Set --server-start / EXTENSA_START_BAT to your server's start.bat")
            if script_launches_builder(script):
                return RestartResult(False, f"refusing to use {script}: it appears to launch the builder, not the server")

            self.restart_count += 1
            self.last_restart_ts = time.time()
            self.log(f"[server-restart {self.restart_count}/{self.cfg.max_restarts}] reason: {reason[:160]}")
            self.log(f"  start script: {script} (found via {how}); port {port}")

            pids = find_listening_pids(port)
            if self.cfg.dry_run:
                msg = f"DRY RUN: would kill PIDs {pids or 'none'} on port {port} and launch {script}"
                self.log("  " + msg)
                return RestartResult(True, msg, [])

            killed = stop_server_processes(port, script=script, kill_image=self.cfg.kill_image, log_fn=self.log)

            # wait for the port to be released so the new instance does not hit "address in use"
            deadline = time.time() + self.cfg.port_free_timeout
            while port_is_open(host, port) and time.time() < deadline:
                if abort:
                    abort.sleep(1.0)
                else:
                    time.sleep(1.0)
            if port_is_open(host, port):
                return RestartResult(False, f"port {port} is still in use after {self.cfg.port_free_timeout}s (PIDs tried: {pids}); "
                                            f"stop the server manually", killed)
            # let the driver reclaim pinned/host memory before reloading a 35B model
            if abort:
                abort.sleep(4.0)
            else:
                time.sleep(4.0)

            try:
                self._launch(script)
            except Exception as e:
                return RestartResult(False, f"failed to launch {script}: {e}", killed)
            self.log("  launched; waiting for model reload...")
            ok = self.wait_ready(abort)
            return RestartResult(ok, "server healthy after restart" if ok else "server not healthy after restart", killed)

    def _launch(self, script: str) -> None:
        launch_start_script(script, cwd=self.cfg.start_cwd or None)


# ---------------------------------------------------------------------------- #
# hardware detection & start.bat tuning
# ---------------------------------------------------------------------------- #
def launch_start_script(script: str, cwd: str | None = None) -> None:
    """Launches start.bat / server command in its own console window."""
    work_dir = cwd or (os.path.dirname(script) if os.path.isfile(script) else None) or None
    if IS_WINDOWS:
        flags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        if os.path.isfile(script) and script.lower().endswith((".bat", ".cmd")):
            subprocess.Popen(["cmd.exe", "/c", script], cwd=work_dir, creationflags=flags, close_fds=True)
        else:
            subprocess.Popen(script, cwd=work_dir, creationflags=flags, shell=True, close_fds=True)
    else:
        if os.path.isfile(script):
            argv = ["bash", script] if script.endswith(".sh") else [script]
        else:
            argv = shlex.split(script)
        subprocess.Popen(argv, cwd=work_dir, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)


def detect_hardware() -> dict:
    """Detects GPU name, VRAM (MB), system RAM (GB), and CPU count."""
    gpu_name = "Unknown GPU"
    vram_mb = 0
    ram_gb = 0.0
    cpu_count = os.cpu_count() or 4

    # 1. System RAM
    if IS_WINDOWS:
        try:
            import ctypes

            class _MEMSTAT(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            ms = _MEMSTAT()
            ms.dwLength = ctypes.sizeof(_MEMSTAT)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms)):
                ram_gb = round(ms.ullTotalPhys / (1024 ** 3), 1)
        except Exception:
            pass
    if ram_gb <= 0:
        try:
            import psutil  # type: ignore
            ram_gb = round(psutil.virtual_memory().total / (1024 ** 3), 1)
        except Exception:
            pass

    # 2. NVIDIA GPU via nvidia-smi
    try:
        r = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=6,
        )
        if r.returncode == 0 and r.stdout.strip():
            line = r.stdout.strip().splitlines()[0]
            parts = [p.strip() for p in line.split(",")]
            if parts:
                gpu_name = parts[0]
            if len(parts) >= 2 and parts[1].isdigit():
                vram_mb = int(parts[1])
    except Exception:
        pass

    # 3. Fallback WMI/CIM on Windows
    if vram_mb <= 0 and IS_WINDOWS:
        try:
            r = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 "Get-CimInstance Win32_VideoController | Select-Object -First 1 Name,AdapterRAM | ConvertTo-Json"],
                capture_output=True, text=True, timeout=6,
            )
            if r.returncode == 0 and r.stdout.strip():
                info = json.loads(r.stdout)
                if isinstance(info, dict):
                    gpu_name = info.get("Name") or gpu_name
                    if info.get("AdapterRAM"):
                        vram_mb = int(int(info["AdapterRAM"]) / (1024 * 1024))
        except Exception:
            pass

    return {
        "gpu_name": gpu_name,
        "vram_mb": vram_mb,
        "vram_gb": round(vram_mb / 1024, 1) if vram_mb else 0.0,
        "ram_gb": ram_gb,
        "cpu_count": cpu_count,
    }


def parse_start_bat(path: str) -> dict[str, str]:
    """Extracts CLI flag values from start.bat."""
    if not path or not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            txt = f.read()
    except OSError:
        return {}
    flat = re.sub(r"\^\s*\r?\n\s*", " ", txt)
    out: dict[str, str] = {}
    for flag in ("ctx", "kv-mode", "vram-headroom", "idle-sleep", "port", "host", "dflash", "prefix-cache-dir"):
        m = re.search(rf"--{re.escape(flag)}\s+(\"[^\"]+\"|\S+)", flat)
        if m:
            out[flag] = m.group(1).strip('"')
    return out


def recommend_server_params(hw: dict, current: dict[str, str] | None = None, work_kind: str = "coding") -> dict:
    """Computes hardware-aware start.bat + builder recommendations."""
    current = current or {}
    vram_gb = float(hw.get("vram_gb") or 0.0)
    ram_gb = float(hw.get("ram_gb") or 0.0)

    if 0 < vram_gb <= 6.5:
        ctx, kv_mode, headroom, base_tokens = 8192, "int4", 1024, 3072
        reason = f"Low VRAM ({vram_gb:.1f} GB): --ctx 8192 and --kv-mode int4 keep memory within budget."
    elif 0 < vram_gb <= 9.0 and (ram_gb <= 0 or ram_gb <= 20.0):
        ctx, kv_mode, headroom, base_tokens = 16384, "int4", 1280, 4096
        reason = (
            f"{vram_gb:.1f} GB VRAM + {ram_gb:.1f} GB RAM: --ctx 16384, --kv-mode int4, and --vram-headroom 1280 "
            "prevent cudaHostAlloc / replicate_embed OOM on overnight multi-file builds."
        )
    elif 0 < vram_gb <= 9.0:
        ctx, kv_mode, headroom, base_tokens = 24576, "int4", 1024, 5120
        reason = f"{vram_gb:.1f} GB VRAM + {ram_gb:.1f} GB RAM: --ctx 24576 with --kv-mode int4 balances context and VRAM headroom."
    elif 0 < vram_gb <= 13.0:
        ctx, kv_mode, headroom, base_tokens = 32768, "int4", 1024, 5200
        reason = f"{vram_gb:.1f} GB VRAM: --ctx 32768 with --kv-mode int4 fits comfortably."
    elif vram_gb > 13.0:
        kv = "int8" if vram_gb >= 20.0 else "int4"
        ctx, kv_mode, headroom, base_tokens = 32768, kv, 1024, 6144
        reason = f"High VRAM ({vram_gb:.1f} GB): --ctx 32768 with --kv-mode {kv} maximizes quality and speed."
    else:
        ctx, kv_mode, headroom, base_tokens = 16384, "int4", 1280, 4096
        reason = "Conservative default (--ctx 16384, --kv-mode int4) when GPU VRAM could not be probed."

    if work_kind == "quick":
        ctx = min(ctx, 16384)

    return {
        "ctx": str(ctx),
        "kv-mode": kv_mode,
        "vram-headroom": str(headroom),
        "idle-sleep": current.get("idle-sleep", "300"),
        "port": current.get("port", "8087"),
        "base_tokens": base_tokens,
        "reason": reason,
    }


def update_start_bat(path: str, updates: dict[str, str]) -> str:
    """Atomically updates CLI flag values in start.bat while preserving structure."""
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        txt = f.read()
    for flag, val in updates.items():
        val = str(val).strip()
        if not val:
            continue
        pat = re.compile(rf"(--{re.escape(flag)}\s+)(\"[^\"]+\"|\S+)")
        if pat.search(txt):
            txt = pat.sub(rf"\g<1>{val}", txt, count=1)
        else:
            # Insert before first blank line after serve command or at end of ^ continuation chain
            txt = re.sub(
                r"(--port\s+\S+)",
                rf"\1 ^\n  --{flag} {val}",
                txt,
                count=1,
            )
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8", newline="\r\n" if IS_WINDOWS else "\n") as f:
        f.write(txt)
        f.flush()
    os.replace(tmp, path)
    return txt
