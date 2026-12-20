"""Extensa Overnight Builder - engine + CLI.

Layout
  common.py      AbortController (race-free), exception types
  server_ctl.py  server discovery / clean restart / health polling
  toolchains.py  language detection, build runners, diagnostics, symbol extraction
  auto_build.py  (this file) planning, generation, repair loop, CLI
  auto_build_gui.py  thin Tkinter front-end over execute_tasks()/repair_failed_builds()

All behaviour is configured through BuildConfig and passed explicitly; nothing mutates module
globals, so the GUI (worker thread) and CLI share exactly the same code path.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import http.client
import json
import os
import re
import sys
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable

import toolchains as tcs
from common import (
    AbortController,
    GenerationAborted,
    LengthTruncatedError,
    ServerOOMError,
    ServerUnavailableError,
)
from server_ctl import (
    ServerConfig,
    ServerController,
    is_connection_text,
    is_oom_text,
    port_from_url,
)

# ----------------------------------------------------------------------------- defaults
API_URL = "http://127.0.0.1:8087/v1/chat/completions"
MODEL = "qwen4-35b-a3b"
DEFAULT_OUTPUT_DIR = "."

MAX_REPAIR_PASSES = 10
MAX_REPAIR_ERROR_CHARS = 3500
MAX_REPAIR_FILES_PER_PASS = 5

PLAN_FILENAME = "auto_plan.json"
CONTRACT_FILENAME = "BUILD_CONTRACT.md"
CONTRACT_META_FILENAME = ".build_contract_meta.json"
SYMBOLS_FILENAME = ".symbols_manifest.json"
BUILD_ERRORS_FILENAME = "BUILD_ERRORS.md"
BUILD_ERRORS_JSON = "BUILD_ERRORS.json"
LOG_FILENAME = "overnight.log"

MAX_CONTEXT_CHARS_TOTAL = 14000
MAX_CONTEXT_CHARS_PER_FILE = 4000
MIN_OUTPUT_CHARS = 8
PLAN_MAX_TOKENS = 2560
LENGTH_RETRY_STEP = 1536
LENGTH_RETRY_ATTEMPTS = 4
MAX_TOKEN_CEILING = 32768
OOM_TOKEN_FLOOR = 1024
OOM_TOKEN_SHRINK = 0.75

_FILE_LOCK = threading.RLock()


# ----------------------------------------------------------------------------- config / context
@dataclass
class BuildConfig:
    output_dir: str = DEFAULT_OUTPUT_DIR
    api_url: str = API_URL
    model: str = MODEL
    reasoning_effort: str = "default"
    max_tokens: int = 4096
    max_tasks: int = 12
    max_repairs: int = MAX_REPAIR_PASSES
    language: str = ""            # "" = auto-detect (manifest > extensions > goal text)
    build_cmd: str = ""           # "" = toolchain default; otherwise a shell command string
    auto_repair: bool = True
    halt_on_failure: bool = True
    # server lifecycle
    auto_restart: bool = True
    server_start: str = ""
    server_kill_image: str = ""
    server_dry_run: bool = False
    max_server_restarts: int = 3
    server_ready_timeout: int = 180
    server_cooldown: int = 20
    server_backoff_base: float = 8.0
    # transport / resilience
    oom_max_retries: int = 3
    stream_retries: int = 2
    http_retries: int = 4
    connect_timeout: float = 15.0
    read_timeout: float = 900.0
    request_gap: float = 1.0

    def server_config(self) -> ServerConfig:
        return ServerConfig(
            api_url=self.api_url,
            auto_restart=self.auto_restart,
            start_cmd=self.server_start,
            kill_image=self.server_kill_image,
            max_restarts=self.max_server_restarts,
            ready_timeout=self.server_ready_timeout,
            cooldown=self.server_cooldown,
            dry_run=self.server_dry_run,
            backoff_base=self.server_backoff_base,
        )


@dataclass
class Callbacks:
    """All optional. Called from the worker thread; GUI must marshal to its own thread (it uses a queue)."""
    log: Callable[[str], None] | None = None
    status: Callable[[str], None] | None = None
    thought: Callable[[str], None] | None = None
    chunk: Callable[[int, float, int], None] | None = None          # chars, elapsed, max_tokens
    retry: Callable[[int, int, int, int], None] | None = None       # attempt, total, old_tokens, new_tokens
    tasks: Callable[[list[dict]], None] | None = None               # deep-copied snapshot
    toolchain: Callable[[str, str], None] | None = None             # name, banner
    new_file: Callable[[str], None] | None = None                   # called when a new file starts generating
    phase: Callable[[str], None] | None = None                      # prefill | thinking | coding | compiling


class RunContext:
    def __init__(
        self,
        cfg: BuildConfig,
        abort: AbortController | None = None,
        cb: Callbacks | None = None,
        server: ServerController | None = None,
    ) -> None:
        self.cfg = cfg
        self.abort = abort or AbortController()
        self.cb = cb or Callbacks()
        self.server = server or ServerController(cfg.server_config(), log=self.log)
        self._log_lock = threading.Lock()

    @property
    def root(self) -> str:
        return os.path.abspath(self.cfg.output_dir or DEFAULT_OUTPUT_DIR)

    def log(self, msg: str) -> None:
        line = f"[{datetime.now().strftime('%H:%M:%S')}] {msg}"
        with self._log_lock:
            try:
                os.makedirs(self.root, exist_ok=True)
                with open(project_paths(self.root)["log"], "a", encoding="utf-8") as f:
                    f.write(line + "\n")
            except OSError:
                pass
            if self.cb.log:
                self.cb.log(line)
            else:
                try:
                    print(line, flush=True)
                except Exception:
                    pass

    def status(self, msg: str) -> None:
        if self.cb.status:
            self.cb.status(msg)

    def phase(self, msg: str) -> None:
        if self.cb.phase:
            self.cb.phase(msg)

    def tasks_changed(self, tasks: list[dict]) -> None:
        if self.cb.tasks:
            self.cb.tasks(copy.deepcopy(tasks))


# ----------------------------------------------------------------------------- paths / persistence
def project_paths(output_dir: str = DEFAULT_OUTPUT_DIR) -> dict[str, str]:
    root = os.path.abspath(output_dir or DEFAULT_OUTPUT_DIR)
    return {
        "root": root,
        "plan": os.path.join(root, PLAN_FILENAME),
        "contract": os.path.join(root, CONTRACT_FILENAME),
        "contract_meta": os.path.join(root, CONTRACT_META_FILENAME),
        "symbols": os.path.join(root, SYMBOLS_FILENAME),
        "log": os.path.join(root, LOG_FILENAME),
    }


def _atomic_write_json(path: str, data) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


def save_plan(goal: str, tasks: list[dict], output_dir: str = DEFAULT_OUTPUT_DIR, meta: dict | None = None) -> None:
    paths = project_paths(output_dir)
    with _FILE_LOCK:
        old_meta = {}
        if meta is None and os.path.exists(paths["plan"]):
            try:
                with open(paths["plan"], "r", encoding="utf-8") as f:
                    old_meta = json.load(f).get("meta", {})
            except Exception:
                old_meta = {}
        _atomic_write_json(paths["plan"], {"goal": goal, "tasks": tasks, "meta": meta if meta is not None else old_meta})


def load_plan(output_dir: str = DEFAULT_OUTPUT_DIR) -> tuple[str, list[dict]]:
    goal, tasks, _ = load_plan_full(output_dir)
    return goal, tasks


def load_plan_full(output_dir: str = DEFAULT_OUTPUT_DIR) -> tuple[str, list[dict], dict]:
    paths = project_paths(output_dir)
    if not os.path.exists(paths["plan"]):
        return "", [], {}
    with _FILE_LOCK, open(paths["plan"], "r", encoding="utf-8") as f:
        data = json.load(f)
    tasks = data.get("tasks", [])
    for t in tasks:  # crash residue: a task left "building" never finished
        if t.get("status") == "building":
            t["status"] = "pending"
    return data.get("goal", ""), tasks, data.get("meta", {})


def reconcile_tasks(root: str, tasks: list[dict], build_ok: bool | None = None) -> int:
    """Makes task states agree with the disk. Returns number of changes.

    * 'done' but file missing/empty -> 'pending'
    * after a PASSING build, every existing planned file is 'done' (repairs may have touched any of them)
    """
    changed = 0
    for t in tasks:
        full = os.path.join(root, t["path"])
        exists = os.path.isfile(full) and os.path.getsize(full) >= MIN_OUTPUT_CHARS
        old = t.get("status", "pending")
        new = old
        if old == "done" and not exists:
            new = "pending"
        elif old == "building":
            new = "done" if (exists and build_ok) else "pending"
        elif build_ok and exists and old in ("pending", "failed"):
            new = "done"
        if new != old:
            t["status"] = new
            changed += 1
    return changed


# ----------------------------------------------------------------------------- text helpers
def strip_thinking(text: str) -> str:
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL)
    if "<think>" in text and "</think>" not in text:  # truncated reasoning: drop it
        text = text.split("<think>", 1)[0]
    return text.strip()


def extract_code(text: str) -> tuple[str, bool]:
    """Returns (code, had_closed_fence)."""
    cleaned = strip_thinking(text)
    blocks = re.findall(r"```[a-zA-Z0-9_+#.-]*[ \t]*\r?\n(.*?)```", cleaned, flags=re.DOTALL)
    if blocks:
        return max(blocks, key=len).strip("\r\n") + "\n", True
    open_fence = re.search(r"```[a-zA-Z0-9_+#.-]*[ \t]*\r?\n(.*)$", cleaned, flags=re.DOTALL)
    if open_fence:
        return open_fence.group(1).rstrip() + "\n", False
    if cleaned.strip():
        return cleaned.strip() + "\n", False
    return "", False


def extract_json_array(text: str) -> list:
    cleaned = strip_thinking(text)
    fence = re.search(r"```(?:json)?\s*(\[.*)", cleaned, flags=re.DOTALL)
    raw = fence.group(1) if fence else cleaned
    start = raw.find("[")
    if start == -1:
        raise ValueError("Planner did not return a JSON array.")
    snippet = raw[start:]
    end = snippet.rfind("]")
    if end != -1:
        try:
            data = json.loads(snippet[: end + 1])
            if isinstance(data, list) and data:
                return data
        except json.JSONDecodeError:
            pass
    recovered = []
    for o in re.findall(r"\{[^{}]*?\}", snippet, flags=re.DOTALL):
        try:
            obj = json.loads(o)
            if isinstance(obj, dict) and "path" in obj:
                recovered.append(obj)
        except json.JSONDecodeError:
            continue
    if recovered:
        return recovered
    raise ValueError("Planner returned invalid/truncated JSON.")


def write_text(path: str, text: str) -> None:
    """Atomically writes LF-normalized text via a staging temp file + os.replace."""
    parent = os.path.dirname(path) or "."
    os.makedirs(parent, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:  # LF always: Makefiles/shell hate CRLF
        f.write(text)
        f.flush()
    os.replace(tmp, path)


# ----------------------------------------------------------------------------- HTTP streaming
class StreamInterrupted(RuntimeError):
    """Connection died mid-stream (server crash, reset, truncated SSE)."""


class FatalHTTPError(RuntimeError):
    """Non-retryable HTTP error (400/401/404/422...). Retrying or escalating tokens cannot help."""


class ChatStream:
    """Owns the connection+response. ONLY the reader thread closes it (see common.py)."""

    def __init__(self, ctx: RunContext, conn: http.client.HTTPConnection, resp: http.client.HTTPResponse) -> None:
        self.ctx, self.conn, self.resp = ctx, conn, resp

    def readline(self) -> bytes:
        try:
            return self.resp.readline()
        except (AttributeError, ValueError, OSError, http.client.HTTPException) as e:
            if self.ctx.abort.is_aborted:
                raise GenerationAborted("Generation aborted by user.") from e
            raise StreamInterrupted(f"Stream read interrupted: {e}") from e

    def close(self) -> None:
        for obj in (self.resp, self.conn):
            try:
                obj.close()
            except Exception:
                pass
        self.ctx.abort.detach(self.conn)


def _classify_http_error(code: int, body: str) -> str:
    if is_oom_text(body):
        return "oom"
    if code in (429, 500, 502, 503, 504):
        return "transient"
    return "fatal"


def open_chat(ctx: RunContext, payload: dict) -> ChatStream:
    """Opens a streaming chat request. Handles transient HTTP/connection failures with bounded retries.

    OOM responses raise ServerOOMError immediately - recovery (backoff/restart, SHRINKING tokens)
    is chat_complete()'s job; it must never be 'fixed' by asking for more tokens.
    """
    cfg = ctx.cfg
    u = urllib.parse.urlparse(cfg.api_url)
    host, port = u.hostname or "127.0.0.1", u.port or (443 if u.scheme == "https" else 80)
    path = (u.path or "/") + (f"?{u.query}" if u.query else "")
    body = json.dumps(payload).encode("utf-8")
    last: Exception | None = None

    for attempt in range(1, cfg.http_retries + 1):
        ctx.abort.raise_if_aborted()
        conn = None
        try:
            if attempt == 1 and cfg.request_gap > 0:
                ctx.abort.sleep(cfg.request_gap)
            cls = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
            conn = cls(host, port, timeout=cfg.connect_timeout)
            ctx.abort.attach(conn)
            conn.connect()
            if conn.sock is not None:
                conn.sock.settimeout(cfg.read_timeout)
            conn.request("POST", path, body=body, headers={"Content-Type": "application/json", "Accept": "text/event-stream"})
            resp = conn.getresponse()
            ctx.abort.raise_if_aborted()
            if resp.status == 200:
                return ChatStream(ctx, conn, resp)
            try:
                err_body = resp.read(2000).decode("utf-8", "replace").strip()
            except Exception:
                err_body = ""
            resp.close()
            conn.close()
            ctx.abort.detach(conn)
            msg = f"HTTP {resp.status}: {resp.reason}" + (f" | {err_body[:300]}" if err_body else "")
            kind = _classify_http_error(resp.status, err_body)
            if kind == "oom":
                raise ServerOOMError(msg)
            last = RuntimeError(msg)
            if kind == "fatal":
                raise FatalHTTPError(msg)
        except GenerationAborted:
            _quiet_close(conn, ctx)
            raise
        except (ServerOOMError, FatalHTTPError):
            _quiet_close(conn, ctx)
            raise
        except (OSError, http.client.HTTPException, AttributeError, ValueError) as e:
            _quiet_close(conn, ctx)
            if ctx.abort.is_aborted:
                raise GenerationAborted("Generation aborted by user.") from e
            last = e
            if is_oom_text(str(e)):
                raise ServerOOMError(str(e)) from e
            if is_connection_text(str(e)) or isinstance(e, (ConnectionError, TimeoutError)):
                ctx.log(f"  [connect {attempt}/{cfg.http_retries}] {e}; waiting for server health...")
                if not ctx.server.wait_ready(ctx.abort, timeout=min(15 * attempt, cfg.server_ready_timeout), quiet=True) and attempt == cfg.http_retries:
                    raise ServerUnavailableError(f"Server unreachable at {cfg.api_url}: {e}") from e
                continue

        if attempt == cfg.http_retries:
            break
        delay = min(30, attempt * 6)
        ctx.log(f"  [retry {attempt}/{cfg.http_retries}] {last} (sleep {delay}s)")
        ctx.abort.sleep(delay)
    raise RuntimeError(f"Request failed: {last}")


def _quiet_close(conn, ctx: RunContext) -> None:
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass
        ctx.abort.detach(conn)


def build_payload(cfg: BuildConfig, messages: list[dict], temperature: float, max_tokens: int) -> dict:
    payload = {
        "model": cfg.model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max(256, min(MAX_TOKEN_CEILING, int(max_tokens))),
        "stream": True,
    }
    if cfg.reasoning_effort and cfg.reasoning_effort != "default":
        payload["reasoning_effort"] = cfg.reasoning_effort
    return payload


def consume_stream(
    ctx: RunContext,
    stream: ChatStream,
    on_chunk: Callable[[int, float], None] | None = None,
    on_thought: Callable[[str], None] | None = None,
    print_progress: bool = False,
) -> tuple[str, str]:
    """Returns (content, finish_reason). finish_reason == 'interrupted' if the stream ended without a terminator."""
    chunks: list[str] = []
    total_chars = 0
    thought_chars = 0
    cur_phase = ""
    finish_reason = ""
    saw_done = False
    in_think, think_buf = False, ""
    t0 = time.time()
    try:
        while True:
            ctx.abort.raise_if_aborted()
            raw_line = stream.readline()
            if not raw_line:
                break
            line = raw_line.decode("utf-8", errors="ignore").strip()
            if not line.startswith("data:"):
                continue
            data_str = line[5:].strip()
            if data_str == "[DONE]":
                saw_done = True
                break
            try:
                evt = json.loads(data_str)
            except json.JSONDecodeError:
                continue
            if isinstance(evt, dict) and evt.get("error"):
                err = json.dumps(evt["error"]) if not isinstance(evt["error"], str) else evt["error"]
                if is_oom_text(err):
                    raise ServerOOMError(f"stream error: {err[:300]}")
                raise StreamInterrupted(f"stream error: {err[:300]}")
            choices = evt.get("choices") or []
            if not choices:
                continue
            choice = choices[0]
            if choice.get("finish_reason"):
                finish_reason = str(choice["finish_reason"])
            delta = choice.get("delta") or {}
            reasoning = delta.get("reasoning_content") or delta.get("reasoning") or delta.get("thought") or ""
            if isinstance(reasoning, (dict, list)):
                reasoning = json.dumps(reasoning)
            if reasoning:
                thought_chars += len(reasoning)
                if cur_phase != "thinking":
                    cur_phase = "thinking"
                    ctx.phase("thinking")
                if on_thought:
                    on_thought(reasoning)
                elapsed = time.time() - t0
                if on_chunk:
                    on_chunk(thought_chars + total_chars, elapsed)
                elif print_progress:
                    print(f"\r    thinking {thought_chars} chars ({elapsed:.1f}s)", end="", flush=True)
            piece = delta.get("content") or ""
            if piece:
                chunks.append(piece)
                total_chars += len(piece)
                elapsed = time.time() - t0
                if on_thought:
                    think_buf += piece
                    while True:
                        if not in_think:
                            idx = think_buf.find("<think>")
                            if idx == -1:
                                think_buf = think_buf[-8:]
                                break
                            think_buf, in_think = think_buf[idx + 7:], True
                        else:
                            end_idx = think_buf.find("</think>")
                            if end_idx == -1:
                                if len(think_buf) > 64:
                                    on_thought(think_buf[:-8])
                                    think_buf = think_buf[-8:]
                                break
                            on_thought(think_buf[:end_idx])
                            think_buf, in_think = think_buf[end_idx + 8:], False
                next_phase = "thinking" if (in_think or "<think>" in piece) else "coding"
                if cur_phase != next_phase:
                    cur_phase = next_phase
                    ctx.phase(next_phase)
                if on_chunk:
                    on_chunk(thought_chars + total_chars, elapsed)
                elif print_progress:
                    print(f"\r    streaming {thought_chars + total_chars} chars ({elapsed:.1f}s)", end="", flush=True)
    finally:
        stream.close()  # reader thread is the only closer

    # abort shutdown() makes readline() return b'' (EOF) - must not look like a clean finish
    ctx.abort.raise_if_aborted()
    if in_think and on_thought and think_buf:
        on_thought(think_buf)
    if print_progress and not on_chunk:
        print()
    if not finish_reason and not saw_done:
        finish_reason = "interrupted"
    return "".join(chunks), finish_reason


def chat_complete(
    ctx: RunContext,
    messages: list[dict],
    temperature: float,
    max_tokens: int,
    on_chunk: Callable[[int, float], None] | None = None,
    on_thought: Callable[[str], None] | None = None,
    print_progress: bool = False,
) -> tuple[str, str, int]:
    """One logical completion with resilience. Returns (content, finish_reason, max_tokens_used).

    Policy:
      * OOM / recovery failures (HTTP 500/503 or SSE error): backoff or restart, then retry with FEWER
        tokens (x0.75, floor 1024). After cfg.oom_max_retries raise ServerOOMError with diagnostics.
      * Mid-stream disconnects: wait for health, retry with the SAME tokens (cfg.stream_retries times).
      * Token escalation happens elsewhere and ONLY for finish_reason == 'length'.
    """
    cfg = ctx.cfg
    tokens = max(256, min(MAX_TOKEN_CEILING, int(max_tokens)))
    oom_fails = 0
    interrupts = 0
    while True:
        ctx.abort.raise_if_aborted()
        payload = build_payload(cfg, messages, temperature, tokens)
        try:
            ctx.phase("prefill")
            stream = open_chat(ctx, payload)
            raw, finish = consume_stream(ctx, stream, on_chunk=on_chunk, on_thought=on_thought, print_progress=print_progress)
        except ServerOOMError as e:
            oom_fails += 1
            ctx.log(f"  [oom {oom_fails}/{cfg.oom_max_retries}] {str(e)[:200]}")
            if oom_fails > cfg.oom_max_retries:
                raise ServerOOMError(
                    f"Server stayed out of memory after {cfg.oom_max_retries} recoveries. Last error: {str(e)[:200]}\n"
                    f"Diagnostics: {ctx.server.diagnostics()}\n"
                    "Actions: close other GPU/RAM consumers (host RAM ~11 GiB free is tight for pinning), lower the server's "
                    "max_ctx / KV size, or lower 'Base Tokens'. The builder did NOT escalate max_tokens."
                ) from e
            _recover_server(ctx, str(e), oom_fails)
            new_tokens = max(OOM_TOKEN_FLOOR, int(tokens * OOM_TOKEN_SHRINK))
            if new_tokens < tokens:
                ctx.log(f"  [oom] reducing max_tokens {tokens} -> {new_tokens} for the retry")
                tokens = new_tokens
            continue
        except StreamInterrupted as e:
            interrupts += 1
            ctx.log(f"  [stream {interrupts}/{cfg.stream_retries}] {e}")
            if interrupts > cfg.stream_retries:
                raise ServerUnavailableError(f"Stream kept dropping: {e}") from e
            if not ctx.server.wait_ready(ctx.abort, timeout=min(120, cfg.server_ready_timeout), quiet=True):
                raise ServerUnavailableError(f"Server unhealthy after stream drop: {e}") from e
            continue
        if finish == "interrupted" and interrupts < cfg.stream_retries and len(strip_thinking(raw)) < 40:
            interrupts += 1
            ctx.log(f"  [stream {interrupts}/{cfg.stream_retries}] stream ended without terminator; retrying")
            continue
        return raw, finish, int(payload["max_tokens"])


def _recover_server(ctx: RunContext, reason: str, attempt: int) -> None:
    """OOM recovery: restart if allowed and possible, otherwise exponential backoff + health wait."""
    cfg = ctx.cfg
    restarted = False
    low = reason.lower()
    needs_restart = "recovery reset failed" in low or "online_spec_reset" in low or attempt >= 2
    if cfg.auto_restart and needs_restart:
        res = ctx.server.restart(reason, ctx.abort)
        ctx.log(f"  [server-restart] {'OK' if res.ok else 'not done'}: {res.message}")
        restarted = res.ok
    if not restarted:
        ctx.server.backoff_wait(attempt, ctx.abort)
        if not ctx.server.wait_ready(ctx.abort, timeout=min(120, cfg.server_ready_timeout), quiet=True):
            ctx.log("  [oom] server not healthy yet; the next attempt will wait/restart again")


# ----------------------------------------------------------------------------- toolchain helpers
def resolve_toolchain(ctx: RunContext, goal: str = "") -> str:
    _, _, meta = load_plan_full(ctx.root) if os.path.exists(project_paths(ctx.root)["plan"]) else ("", [], {})
    override = ctx.cfg.language or meta.get("toolchain_override", "")
    return tcs.detect_toolchain(ctx.root, override=override or None, goal=goal)


def language_brief(name: str, build_cmd: str = "") -> str:
    tc = tcs.TOOLCHAINS[name]
    cmd = build_cmd or "the toolchain default (" + tc.description + ")"
    return (
        f"Language/toolchain: {tc.language} via {tc.name}. Build/verify command: {cmd}. "
        "Target OS is Windows 10/11 (must also work on Linux/macOS): no POSIX-only shell commands in build files."
    )


# ----------------------------------------------------------------------------- contract
def _goal_fingerprint(goal: str) -> str:
    return hashlib.sha256(goal.strip().encode("utf-8")).hexdigest()[:16]


def load_contract(goal: str | None = None, output_dir: str = DEFAULT_OUTPUT_DIR) -> str:
    paths = project_paths(output_dir)
    if not os.path.exists(paths["contract"]):
        return ""
    with open(paths["contract"], "r", encoding="utf-8", errors="replace") as f:
        text = f.read().strip()
    if len(text) < 40:
        return ""
    if goal and os.path.exists(paths["contract_meta"]):
        try:
            with open(paths["contract_meta"], "r", encoding="utf-8") as f:
                meta = json.load(f)
            if meta.get("goal_hash") != _goal_fingerprint(goal):
                return ""
        except Exception:
            pass
    return text


def save_contract(goal: str, contract: str, output_dir: str = DEFAULT_OUTPUT_DIR) -> None:
    paths = project_paths(output_dir)
    cleaned = strip_thinking(contract).strip()
    if len(cleaned) < 40:
        raise ValueError("Generated build contract was empty or too short.")
    write_text(paths["contract"], cleaned + "\n")
    _atomic_write_json(paths["contract_meta"], {"goal_hash": _goal_fingerprint(goal), "updated_at": datetime.now().isoformat()})


def _compact_contract(contract: str, limit: int = 1800) -> str:
    lines = []
    for line in contract.splitlines():
        s = line.strip()
        if not s or s.startswith(("├", "│", "└", "```")):
            continue
        lines.append(line)
    return "\n".join(lines)[:limit]


def generate_contract(ctx: RunContext, goal: str) -> str:
    cfg = ctx.cfg
    tokens = max(512, int(cfg.max_tokens))
    tc_name = tcs.detect_toolchain(ctx.root, override=cfg.language or None, goal=goal)
    system_prompt = (
        "You are a principal software architect. Output a concise, authoritative BUILD_CONTRACT with the exact file layout "
        "(use backticked relative paths), module/import paths, type/struct/class definitions, function signatures, "
        "ownership/error-handling rules and the exact build + test command. No prose essays or ASCII trees. "
        + language_brief(tc_name, cfg.build_cmd)
    )
    last_err: Exception | None = None
    for attempt in range(LENGTH_RETRY_ATTEMPTS + 1):
        ctx.abort.raise_if_aborted()
        ctx.log(f"Generating {CONTRACT_FILENAME} (attempt {attempt + 1}, max_tokens={tokens}, toolchain={tc_name})...")
        try:
            raw, finish, used = chat_complete(
                ctx,
                [{"role": "system", "content": system_prompt},
                 {"role": "user", "content": f"Max files: {cfg.max_tasks}\nGoal:\n{goal[:2400]}"}],
                temperature=0.15, max_tokens=tokens, on_thought=ctx.cb.thought,
            )
        except (GenerationAborted, ServerOOMError, ServerUnavailableError):
            raise
        except Exception as e:
            last_err = e
            ctx.log(f"Contract attempt failed: {e}")
            ctx.abort.sleep(3)
            continue
        cleaned = strip_thinking(raw).strip()
        if finish == "length" or len(cleaned) < 40:
            last_err = LengthTruncatedError(f"Contract hit finish={finish or 'length'} ({len(cleaned)} chars)")
            if finish == "length":
                tokens = min(MAX_TOKEN_CEILING, used + LENGTH_RETRY_STEP)
                ctx.log(f"  [length-retry] {last_err}; escalating max_tokens -> {tokens}")
            else:
                ctx.log(f"  [retry] {last_err}")
            continue
        save_contract(goal, cleaned, output_dir=ctx.root)
        ctx.log(f"Saved {CONTRACT_FILENAME} ({len(cleaned)} chars).")
        return cleaned
    raise RuntimeError(f"Failed to generate {CONTRACT_FILENAME}: {last_err}")


def ensure_contract(ctx: RunContext, goal: str, force: bool = False) -> str:
    if not force:
        existing = load_contract(goal=goal, output_dir=ctx.root)
        if existing:
            return existing
    return generate_contract(ctx, goal)


# ----------------------------------------------------------------------------- planning
def _topo_sort_tasks(tasks: list[dict]) -> list[dict]:
    by_path = {t["path"]: t for t in tasks}
    visited: set[str] = set()
    visiting: set[str] = set()
    ordered: list[dict] = []

    def visit(path: str) -> None:
        if path in visited or path in visiting:
            return
        visiting.add(path)
        task = by_path.get(path)
        if task:
            for dep in [c for c in task.get("context_files", []) if c in by_path and c != path]:
                visit(dep)
        visiting.discard(path)
        visited.add(path)
        if task:
            ordered.append(task)

    for t in tasks:
        visit(t["path"])
    return ordered


_MANIFEST_NAMES = {"package.json", "tsconfig.json", "pyproject.toml", "setup.py", "requirements.txt", "cargo.toml",
                   "go.mod", "pom.xml", "build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts"}
_BUILD_NAMES = {"makefile", "cmakelists.txt", "meson.build", "gnumakefile"}
_PAIRS = ((".c", (".h",)), (".cpp", (".hpp", ".h")), (".cc", (".h", ".hpp")), (".cxx", (".hpp", ".h")))


def _clean_rel(p: str) -> str:
    p = str(p).strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p


def coherent_split_tasks(raw_tasks: list[dict], max_tasks: int) -> list[dict]:
    seen: set[str] = set()
    normalized: list[dict] = []
    for item in raw_tasks[: max_tasks * 2]:
        if not isinstance(item, dict):
            continue
        path = _clean_rel(item.get("path", ""))
        if not path or os.path.isabs(path) or re.match(r"^[A-Za-z]:", path) or ".." in path.split("/") or path in seen:
            continue
        seen.add(path)
        ctx_files: list[str] = []
        for c in item.get("context_files", []) or []:
            c_norm = _clean_rel(c)
            if c_norm and c_norm != path and c_norm not in ctx_files:
                ctx_files.append(c_norm)
        for ext, hdr_exts in _PAIRS:
            if path.endswith(ext):
                base = path[: -len(ext)]
                for hx in hdr_exts:
                    for cand in (f"{base}{hx}", f"include/{os.path.basename(base)}{hx}"):
                        if cand not in ctx_files:
                            ctx_files.insert(0, cand)
        desc = " ".join(str(item.get("prompt", "")).strip().split())[:140] or f"Implement {path}"
        normalized.append({"path": path, "context_files": ctx_files, "prompt": desc, "status": "pending"})

    paths_all = {t["path"] for t in normalized}

    def priority(t: dict) -> tuple[int, str]:
        p, low = t["path"], t["path"].lower()
        base = os.path.basename(low)
        if base in _MANIFEST_NAMES or base.endswith((".csproj", ".sln")):
            return (0, p)
        if p.endswith((".h", ".hpp", ".hxx", ".hh", ".d.ts", ".pyi")) or re.search(r"(?:^|/)(types|models|schema|interfaces?)\.[a-z]+$", low):
            return (0, p)
        if base in _BUILD_NAMES:
            return (1, p)
        if re.search(r"(?:^|/)(tests?|__tests__|spec)(/|$)|(?:^|/)(test_[^/]*|[^/]*_test\.[a-z]+|[^/]*\.(?:test|spec)\.[a-z]+)$", low):
            return (4, p)
        if re.search(r"(?:^|/)(main|app|index|program|__main__|server|cli)\.[a-z]+$", low):
            return (3, p)
        return (2, p)

    normalized.sort(key=priority)
    ordered = _topo_sort_tasks(normalized)[:max_tasks]
    allowed: set[str] = set()
    for t in ordered:
        t["context_files"] = [c for c in t["context_files"] if c in allowed][:4]
        allowed.add(t["path"])
    _ = paths_all
    return ordered


def plan_tasks_synced(ctx: RunContext, goal: str) -> list[dict]:
    cfg = ctx.cfg
    contract = ensure_contract(ctx, goal, force=False)
    tc_name = tcs.detect_toolchain(ctx.root, override=cfg.language or None, goal=goal)
    tokens = min(max(1024, int(cfg.max_tokens)), max(PLAN_MAX_TOKENS, int(cfg.max_tokens)))
    system_prompt = (
        "Output ONLY a compact JSON array (no markdown, no explanation). "
        f"At most {cfg.max_tasks} items. Each item: "
        '{"path":"...","context_files":["..."],"prompt":"concise scope"}. '
        "Interfaces/manifests (headers, types, package.json, Cargo.toml, go.mod, pom.xml...) before implementations; "
        "include the build manifest and tests. Only reference EARLIER files in context_files. "
        + language_brief(tc_name, cfg.build_cmd)
    )
    user_prompt = f"Goal: {goal[:700]}\nContract:\n{_compact_contract(contract, 2200)}"
    last_err: Exception | None = None
    for attempt in range(LENGTH_RETRY_ATTEMPTS + 1):
        ctx.abort.raise_if_aborted()
        ctx.log(f"Planning tasks (attempt {attempt + 1}, max_tokens={tokens})...")
        try:
            raw, finish, used = chat_complete(
                ctx,
                [{"role": "system", "content": system_prompt}, {"role": "user", "content": user_prompt}],
                temperature=0.1, max_tokens=tokens, on_thought=ctx.cb.thought,
            )
            ordered = coherent_split_tasks(extract_json_array(raw), cfg.max_tasks)
            if not ordered:
                raise ValueError("No valid relative file paths in planner output.")
            if finish == "length" and len(ordered) < cfg.max_tasks and attempt < LENGTH_RETRY_ATTEMPTS:
                tokens = min(MAX_TOKEN_CEILING, used + LENGTH_RETRY_STEP)
                ctx.log(f"  [length-retry] plan truncated; escalating max_tokens -> {tokens}")
                continue
            return ordered
        except (GenerationAborted, ServerOOMError, ServerUnavailableError):
            raise
        except Exception as e:
            last_err = e
            # escalate ONLY when the failure looks like truncation of our own output
            if isinstance(e, ValueError) and "truncated" in str(e):
                tokens = min(MAX_TOKEN_CEILING, tokens + LENGTH_RETRY_STEP)
                ctx.log(f"Planner output truncated ({e}); max_tokens -> {tokens}")
            else:
                ctx.log(f"Planner attempt failed: {e}")
            ctx.abort.sleep(3)
    raise RuntimeError(f"Planning failed: {last_err}")


def create_plan(ctx: RunContext, goal: str) -> list[dict]:
    """plan + persist (+ toolchain meta). Used by CLI and GUI."""
    tasks = plan_tasks_synced(ctx, goal)
    meta = _plan_meta(ctx, goal)
    save_plan(goal, tasks, output_dir=ctx.root, meta=meta)
    ctx.log(f"Planned {len(tasks)} tasks. Toolchain: {meta['toolchain']}")
    ctx.tasks_changed(tasks)
    return tasks


def _plan_meta(ctx: RunContext, goal: str) -> dict:
    name = tcs.detect_toolchain(ctx.root, override=ctx.cfg.language or None, goal=goal)
    return {"toolchain": name, "toolchain_override": ctx.cfg.language, "build_cmd": ctx.cfg.build_cmd}


# ----------------------------------------------------------------------------- symbols / context
def _file_sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def update_symbols_manifest(output_dir: str, rel_path: str) -> None:
    paths = project_paths(output_dir)
    full = os.path.join(paths["root"], rel_path)
    summary = tcs.extract_symbol_summary(full)
    digest = _file_sha256(full) if os.path.isfile(full) else ""
    with _FILE_LOCK:
        manifest: dict = {}
        if os.path.exists(paths["symbols"]):
            try:
                with open(paths["symbols"], "r", encoding="utf-8") as f:
                    manifest = json.load(f)
            except Exception:
                manifest = {}
        manifest[rel_path] = summary
        hashes = manifest.setdefault("_hashes", {})
        if isinstance(hashes, dict) and digest:
            hashes[rel_path] = digest
        _atomic_write_json(paths["symbols"], manifest)


def verify_dependency_hashes(output_dir: str, rel_paths: list[str], log_fn: Callable[[str], None] | None = None) -> list[str]:
    """Re-verifies SHA-256 hashes of completed dependencies; refreshes manifest if modified on disk."""
    paths = project_paths(output_dir)
    if not os.path.exists(paths["symbols"]):
        return []
    try:
        with _FILE_LOCK, open(paths["symbols"], "r", encoding="utf-8") as f:
            manifest = json.load(f)
    except Exception:
        return []
    hashes = manifest.get("_hashes") if isinstance(manifest, dict) else None
    if not isinstance(hashes, dict):
        return []
    refreshed: list[str] = []
    for rel in rel_paths:
        full = os.path.join(paths["root"], rel)
        if not os.path.isfile(full):
            continue
        cur = _file_sha256(full)
        if hashes.get(rel) and hashes[rel] != cur:
            update_symbols_manifest(output_dir, rel)
            refreshed.append(rel)
            if log_fn:
                log_fn(f"[verify] Dependency {rel} changed on disk; refreshed symbol manifest.")
    return refreshed


def build_context_blob(ctx_files: list[str], contract_text: str, output_dir: str = DEFAULT_OUTPUT_DIR) -> str:
    paths = project_paths(output_dir)
    parts: list[str] = []
    used = 0
    if contract_text:
        snippet = _compact_contract(contract_text, 1800)
        parts.append(f"\n--- {CONTRACT_FILENAME} (excerpt) ---\n{snippet}\n")
        used += len(snippet)
    manifest: dict = {}
    if os.path.exists(paths["symbols"]):
        try:
            with _FILE_LOCK, open(paths["symbols"], "r", encoding="utf-8") as f:
                manifest = json.load(f)
        except Exception:
            manifest = {}
    for cf in ctx_files:
        full_cf = os.path.join(paths["root"], cf)
        if not os.path.isfile(full_cf):
            continue
        with open(full_cf, "r", encoding="utf-8", errors="replace") as f:
            content = f.read()
        room = min(MAX_CONTEXT_CHARS_PER_FILE, MAX_CONTEXT_CHARS_TOTAL - used)
        if room <= 250:
            break
        if len(content) > room and manifest.get(cf):
            hdr = f"\n--- {cf} (symbols + head) ---\n{manifest[cf]}\n\n{content[: max(400, room // 2)]}\n"
            parts.append(hdr)
            used += len(hdr)
        else:
            chunk = content[:room]
            parts.append(f"\n--- {cf} ---\n{chunk}\n")
            used += len(chunk)
    return "".join(parts)


# ----------------------------------------------------------------------------- generation
def generate_file_with_length_escalation(
    ctx: RunContext,
    system_prompt: str,
    user_prompt: str,
    base_max_tokens: int | None = None,
) -> tuple[str, int]:
    """Generates one file. max_tokens is escalated ONLY when the model reports finish_reason == 'length'."""
    tokens = max(512, int(base_max_tokens or ctx.cfg.max_tokens))
    last_reason = ""
    for attempt in range(LENGTH_RETRY_ATTEMPTS + 1):
        ctx.abort.raise_if_aborted()

        def on_chunk(chars: int, elapsed: float, tok=tokens) -> None:
            if ctx.cb.chunk:
                ctx.cb.chunk(chars, elapsed, tok)
            elif not ctx.cb.log:
                print(f"\r    streaming {chars} chars ({elapsed:.1f}s)", end="", flush=True)

        raw, finish, used = chat_complete(
            ctx,
            [{"role": "system", "content": system_prompt}, {"role": "user", "content": user_prompt}],
            temperature=0.2, max_tokens=tokens, on_chunk=on_chunk, on_thought=ctx.cb.thought,
        )
        if not ctx.cb.chunk and not ctx.cb.log:
            print()
        last_reason = finish
        code, closed = extract_code(raw)
        if finish == "length":
            if attempt < LENGTH_RETRY_ATTEMPTS:
                step = max(LENGTH_RETRY_STEP, used // 2)
                nxt = min(MAX_TOKEN_CEILING, used + step)
                ctx.log(f"  [length-retry {attempt + 1}/{LENGTH_RETRY_ATTEMPTS}] finish=length; max_tokens {used} -> {nxt}")
                if ctx.cb.retry:
                    ctx.cb.retry(attempt + 1, LENGTH_RETRY_ATTEMPTS, used, nxt)
                tokens = nxt
                continue
            raise LengthTruncatedError(f"Exceeded {LENGTH_RETRY_ATTEMPTS} length retries (final max_tokens={used})")
        if finish == "interrupted" and not closed:
            raise ServerUnavailableError("Stream ended without a terminator and no complete code block was received.")
        if len(code.strip()) < MIN_OUTPUT_CHARS:
            raise ValueError("Empty/collapsed code output")
        return code, used
    raise LengthTruncatedError(f"Empty output after finish={last_reason}")


def _gen_system_prompt(tc_name: str, cfg: BuildConfig) -> str:
    return (
        "You are an expert software engineer. Follow BUILD_CONTRACT strictly. "
        "Output ONLY the complete file inside a single fenced code block. "
        "Keep every type, field and function signature compatible with the context files. "
        + language_brief(tc_name, cfg.build_cmd)
    )


# ----------------------------------------------------------------------------- build check / repair
def run_compile_check(ctx_or_dir, language: str = "", build_cmd: str = "", goal: str = "") -> tuple[bool, str]:
    """Back-compat wrapper returning (ok, output)."""
    root = ctx_or_dir.root if isinstance(ctx_or_dir, RunContext) else os.path.abspath(ctx_or_dir or DEFAULT_OUTPUT_DIR)
    if isinstance(ctx_or_dir, RunContext):
        language, build_cmd = ctx_or_dir.cfg.language, ctx_or_dir.cfg.build_cmd
    name = tcs.detect_toolchain(root, override=language or None, goal=goal)
    res = tcs.run_build(root, name, build_cmd)
    return res.ok, res.output


def _error_signature(diags: list[tcs.Diagnostic], raw: str) -> str:
    errs = [d for d in diags if d.severity == "error"] or diags
    key = "|".join(sorted(f"{d.file}:{re.sub(r'[0-9]+', 'N', d.message)[:100]}" for d in errs)) or raw[-400:]
    return hashlib.sha1(key.encode("utf-8", "replace")).hexdigest()


def _repair_system_prompt(tc_name: str, rel_path: str, is_manifest: bool) -> str:
    tc = tcs.TOOLCHAINS[tc_name]
    base = (
        f"You are an expert {tc.language} build/debug engineer ({tc.description}) working on Windows 10/11. "
        "Fix ONLY the diagnostics listed for the target file; preserve every public API and BUILD_CONTRACT compatibility. "
        f"{tc.repair_hint} "
    )
    if is_manifest:
        base += (
            "The target is a build manifest: keep all existing targets, source lists and flags; make rules portable "
            "(no POSIX-only shell commands) and syntactically valid (Makefile recipes need TAB indentation). "
        )
    return base + "Output ONLY the complete corrected file inside a single fenced code block."


def repair_file(ctx: RunContext, goal: str, rel_path: str, err_lines: list[str], contract_text: str,
                tc_name: str, previous_failed: bool) -> bool:
    root = ctx.root
    full_path = os.path.join(root, rel_path)
    if not os.path.isfile(full_path):
        return False
    with open(full_path, "r", encoding="utf-8", errors="replace") as f:
        current = f.read()
    related = tcs.local_dependencies(root, rel_path)
    ctx_blob = build_context_blob(related, contract_text, output_dir=root)
    err_blob = "\n".join(err_lines)[-MAX_REPAIR_ERROR_CHARS:]
    hints = tcs.repair_hints_for(err_blob)
    is_manifest = os.path.basename(rel_path).lower() in _BUILD_NAMES | _MANIFEST_NAMES or rel_path.lower().endswith((".csproj", ".sln"))
    user_prompt = (
        f"Goal: {goal[:800]}\nTarget file to fix: {rel_path}\n"
        f"Diagnostics (warnings count as errors when the build uses -Werror/strict mode):\n{err_blob}\n"
        + (f"Known fix guidance:\n{hints}\n" if hints else "")
        + ("NOTE: a previous automated fix did not change these errors. Re-check the root cause, including constants/"
           "sizes/signatures declared in the related interface files below.\n" if previous_failed else "")
        + f"{ctx_blob}\n--- Current {rel_path} ---\n{current[:9000]}\n"
    )
    est_tokens = max(ctx.cfg.max_tokens, min(MAX_TOKEN_CEILING, int(len(current) / 2.2) + 3072))
    ctx.log(f"[auto-repair] Sending {rel_path} ({len(current):,}B, max_tokens={est_tokens}) to model...")
    t0 = time.time()
    fixed, used = generate_file_with_length_escalation(
        ctx, _repair_system_prompt(tc_name, rel_path, is_manifest), user_prompt, base_max_tokens=est_tokens
    )
    elapsed = time.time() - t0
    if fixed.strip() == current.strip():
        ctx.log(f"[auto-repair] Model returned {rel_path} unchanged ({elapsed:.1f}s).")
        return False
    if len(current) > 600 and len(fixed) < 0.4 * len(current):
        ctx.log(f"[auto-repair] Rejected fix for {rel_path}: output shrank {len(current)}B -> {len(fixed)}B (likely truncation).")
        return False
    write_text(full_path, fixed)
    update_symbols_manifest(root, rel_path)
    ctx.log(f"[auto-repair] Patched {rel_path} ({len(fixed)}B, tokens={used}, {elapsed:.1f}s)")
    return True


def clear_build_errors(output_dir: str) -> None:
    for name in (BUILD_ERRORS_FILENAME, BUILD_ERRORS_JSON):
        p = os.path.join(output_dir, name)
        if os.path.isfile(p):
            try:
                os.remove(p)
            except OSError:
                pass


def write_build_errors(
    root: str,
    tc_name: str,
    build_cmd: str,
    reason: str,
    raw_output: str,
    diags: list[tcs.Diagnostic] | None = None,
    attempts_log: list[dict] | None = None,
    tasks: list[dict] | None = None,
    log_fn: Callable[[str], None] | None = None,
) -> str:
    """Generates mandatory BUILD_ERRORS.md + BUILD_ERRORS.json escalation artifacts on unresolved failure."""
    diags = diags or []
    attempts_log = attempts_log or []
    tasks = tasks or []
    failing_files = sorted({d.file for d in diags if d.file})
    impacted: dict[str, list[str]] = {}
    all_files = [t.get("path", "") for t in tasks if t.get("path")] or list(tcs.iter_project_files(root))
    for f in all_files:
        deps = tcs.local_dependencies(root, f)
        hit = [d for d in deps if d in failing_files]
        if hit:
            impacted[f] = hit

    done_files = [t.get("path") for t in tasks if t.get("status") == "done"]
    failed_files = [t.get("path") for t in tasks if t.get("status") == "failed"]
    pending_files = [t.get("path") for t in tasks if t.get("status") not in ("done", "failed")]
    hints = tcs.repair_hints_for(raw_output)

    md_lines = [
        "# BUILD_ERRORS.md — Failure Escalation Report",
        "",
        f"Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}  ",
        f"Toolchain: `{tc_name}` | Build cmd: `{build_cmd or '(auto)'}`",
        "",
        "## 1. Executive Status",
        f"- **Outcome:** FAILED — {reason}",
        f"- **Tasks:** {len(done_files)} done, {len(failed_files)} failed, {len(pending_files)} pending",
        f"- **Failing diagnostics:** {len(diags)} across {len(failing_files)} file(s): {', '.join(f'`{f}`' for f in failing_files) or 'unmapped'}",
        "",
        "## 2. Root-Cause Analysis",
        f"- **Primary blocker:** {reason}",
    ]
    if hints:
        md_lines.append(f"- **Detected patterns / guidance:**\n  {hints.replace(chr(10), chr(10) + '  ')}")
    if diags:
        md_lines.append("- **Top diagnostics:**")
        for d in diags[:15]:
            loc = f"{d.file}:{d.line}" if d.file else "(global)"
            md_lines.append(f"  - `{loc}` [{d.severity}]: {d.message}")
    if raw_output.strip():
        md_lines += ["", "```text", raw_output.strip()[-2500:], "```"]

    md_lines += ["", "## 3. Attempted Fixes Log (Chronological)"]
    if attempts_log:
        for a in attempts_log:
            md_lines.append(
                f"- **Pass {a.get('pass')}**: targets={a.get('targets')} | "
                f"patched={a.get('patched')} | errors={a.get('errors_before')} | note={a.get('note', '')}"
            )
    else:
        md_lines.append("- No repair passes were completed before stopping.")

    md_lines += ["", "## 4. Cross-File Impact Map"]
    if impacted:
        for mod, deps in impacted.items():
            md_lines.append(f"- `{mod}` depends on failing module(s): {', '.join(f'`{d}`' for d in deps)}")
    else:
        md_lines.append("- No downstream local dependencies mapped to failing files.")

    md_lines += [
        "",
        "## 5. Exact Manual Next Steps",
        f"1. Inspect the diagnostics above (and `{CONTRACT_FILENAME}` for interface mismatches).",
        f"2. Run a local check: `python auto_build.py --output-dir \"{root}\" --check-only`",
        f"3. After fixing or adjusting `--max-tokens` / `--server-start`, resume: `python auto_build.py --output-dir \"{root}\" --repair-only --autonomous`",
        "",
    ]
    err_md = os.path.join(root, BUILD_ERRORS_FILENAME)
    write_text(err_md, "\n".join(md_lines))
    _atomic_write_json(
        os.path.join(root, BUILD_ERRORS_JSON),
        {
            "generated_at": datetime.now().isoformat(),
            "toolchain": tc_name,
            "build_cmd": build_cmd,
            "reason": reason,
            "failing_files": failing_files,
            "impacted_files": impacted,
            "attempts": attempts_log,
            "diagnostics": [{"file": d.file, "line": d.line, "severity": d.severity, "message": d.message} for d in diags[:50]],
        },
    )
    if log_fn:
        log_fn(f"[escalation] Wrote {err_md}")
    return err_md


def repair_failed_builds(ctx: RunContext, goal: str, tasks: list[dict] | None = None) -> bool:
    """Autonomous check -> diagnose -> (deterministic fix | LLM fix) -> re-check loop for any supported toolchain."""
    cfg, root = ctx.cfg, ctx.root
    goal = goal or "Fix the build errors."
    contract_text = load_contract(goal=goal, output_dir=root) or load_contract(output_dir=root)
    tc_name = tcs.detect_toolchain(root, override=cfg.language or None, goal=goal)
    if ctx.cb.toolchain:
        ctx.cb.toolchain(tc_name, tcs.toolchain_banner(root, tc_name, cfg.build_cmd))
    ctx.log(f"[auto-repair] toolchain: {tcs.toolchain_banner(root, tc_name, cfg.build_cmd)}")

    prev_sig, stuck = "", 0
    total_passes = max(1, cfg.max_repairs)
    attempts_log: list[dict] = []
    last_diags: list[tcs.Diagnostic] = []
    last_output = ""
    for pass_num in range(1, total_passes + 1):
        if ctx.abort.is_aborted:
            ctx.log("Auto-repair aborted by user.")
            return False
        ctx.phase("compiling")
        ctx.status(f"Build check (pass {pass_num}/{total_passes})...")
        res = tcs.run_build(root, tc_name, cfg.build_cmd)
        last_output = res.output
        if res.ok:
            note = f" (unverified: {res.skipped_reason})" if res.skipped_reason else ""
            ctx.log(f"[auto-repair] Build succeeded on pass {pass_num}{note}.")
            clear_build_errors(root)
            if tasks is not None:
                reconcile_tasks(root, tasks, build_ok=True)
                save_plan(goal, tasks, output_dir=root)
                ctx.tasks_changed(tasks)
            return True
        if cfg.max_repairs <= 0:
            write_build_errors(root, tc_name, cfg.build_cmd, "Auto-repair disabled (max_repairs=0)", res.output, [], attempts_log, tasks, ctx.log)
            return False

        ctx.log(f"[auto-repair pass {pass_num}/{total_passes}] Build failed; diagnosing...")
        fixed_det = tcs.deterministic_autofix(root, tc_name, res.output)
        if fixed_det:
            ctx.log(f"[auto-repair] Deterministic fix applied (no LLM) to: {', '.join(fixed_det)}")
            attempts_log.append({"pass": pass_num, "targets": fixed_det, "patched": fixed_det, "errors_before": 0, "note": "deterministic_autofix"})
            prev_sig = ""
            continue

        diags = tcs.parse_diagnostics(res.output, root)
        last_diags = diags
        grouped = tcs.group_diagnostics(diags, tc_name, root, res.output, MAX_REPAIR_ERROR_CHARS)
        if not grouped:
            reason = f"Could not map diagnostics to any project file (toolchain={tc_name})."
            ctx.log("[auto-repair] " + reason + f"\n{res.output[-1200:]}\n  Try --language/--build-cmd, or create the manifest. Stopping repair loop.")
            write_build_errors(root, tc_name, cfg.build_cmd, reason, res.output, diags, attempts_log, tasks, ctx.log)
            return False
        ctx.log("[auto-repair] diagnostics -> " + ", ".join(f"{f} ({len(v)})" for f, v in list(grouped.items())[:8]))

        sig = _error_signature(diags, res.output)
        stuck = stuck + 1 if sig == prev_sig else 0
        prev_sig = sig
        if stuck >= 3:
            reason = "Same error signature repeated across 3 consecutive passes."
            ctx.log(f"[auto-repair] {reason}\n" + res.output[-1200:])
            write_build_errors(root, tc_name, cfg.build_cmd, reason, res.output, diags, attempts_log, tasks, ctx.log)
            return False

        # rank: most errors first; deprioritize build manifests when source files have diagnostics
        err_count = {d.file: 0 for d in diags if d.file}
        for d in diags:
            if d.file and d.severity == "error":
                err_count[d.file] += 1
        src_targets = [f for f in grouped if os.path.basename(f).lower() not in _BUILD_NAMES | _MANIFEST_NAMES]
        if src_targets and "multiple definition of" in res.output:
            candidates = src_targets
        else:
            candidates = list(grouped)
        targets = sorted(
            candidates,
            key=lambda f: (os.path.basename(f).lower() in _BUILD_NAMES | _MANIFEST_NAMES, -err_count.get(f, 0), f),
        )[:MAX_REPAIR_FILES_PER_PASS]
        if stuck >= 1:
            for f in list(targets):
                for dep in tcs.local_dependencies(root, f):
                    if dep not in grouped and dep not in targets and len(targets) < MAX_REPAIR_FILES_PER_PASS + 3:
                        grouped[dep] = [f"(context) errors surface in {f}; verify that {dep} declares consistent "
                                        f"types/sizes/signatures.\n" + "\n".join(grouped[f][:3])]
                        targets.append(dep)

        repaired_any = False
        patched_this_pass: list[str] = []
        for rel in targets:
            if ctx.abort.is_aborted:
                return False
            if ctx.cb.new_file:
                ctx.cb.new_file(f"[Repair {pass_num}/{total_passes}] {rel}")
            ctx.status(f"Repair pass {pass_num}/{total_passes}: {rel}")
            try:
                if repair_file(ctx, goal, rel, grouped[rel], contract_text, tc_name, previous_failed=stuck >= 1):
                    repaired_any = True
                    patched_this_pass.append(rel)
                    if tasks is not None:
                        for t in tasks:
                            if t.get("path") == rel:
                                t["status"] = "done"
                                t["repairs"] = int(t.get("repairs", 0)) + 1
                        save_plan(goal, tasks, output_dir=root)
                        ctx.tasks_changed(tasks)
            except GenerationAborted:
                return False
            except (ServerOOMError, ServerUnavailableError) as e:
                reason = f"Server/OOM error during repair of {rel}: {e}"
                ctx.log(f"[auto-repair] {reason}")
                attempts_log.append({"pass": pass_num, "targets": targets, "patched": patched_this_pass, "errors_before": len(diags), "note": reason})
                write_build_errors(root, tc_name, cfg.build_cmd, reason, res.output, diags, attempts_log, tasks, ctx.log)
                return False
            except Exception as e:
                ctx.log(f"[auto-repair] Failed to patch {rel}: {e}")
        attempts_log.append({
            "pass": pass_num, "targets": targets, "patched": patched_this_pass,
            "errors_before": len(diags), "note": "patched" if repaired_any else "no_changes",
        })
        if not repaired_any:
            if stuck == 0 and pass_num < total_passes:
                stuck = 1
                ctx.log("[auto-repair] No files were patched; retrying next pass with dependency context.")
                continue
            reason = "No files could be patched in repair pass."
            ctx.log(f"[auto-repair] {reason} Stopping repair loop.")
            write_build_errors(root, tc_name, cfg.build_cmd, reason, res.output, diags, attempts_log, tasks, ctx.log)
            return False

    ctx.phase("compiling")
    res = tcs.run_build(root, tc_name, cfg.build_cmd)
    if res.ok:
        ctx.log("[auto-repair] Build succeeded after repair passes.")
        clear_build_errors(root)
        if tasks is not None:
            reconcile_tasks(root, tasks, build_ok=True)
            save_plan(goal, tasks, output_dir=root)
            ctx.tasks_changed(tasks)
        return True
    last_diags = tcs.parse_diagnostics(res.output, root)
    reason = f"Build still failing after {total_passes} repair passes."
    ctx.log(f"[auto-repair] {reason}\n{res.output[-1500:]}")
    write_build_errors(root, tc_name, cfg.build_cmd, reason, res.output, last_diags, attempts_log, tasks, ctx.log)
    return False


def collect_artifacts(root: str, limit: int = 12) -> list[str]:
    found: list[str] = []
    for d in ("build", "bin", "dist", "out", "target/debug", "target/release", "obj"):
        base = os.path.join(root, d)
        if not os.path.isdir(base):
            continue
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = [x for x in dirnames if x not in ("deps", "incremental", ".fingerprint", "CMakeFiles")]
            for fn in filenames:
                if fn.endswith((".exe", ".dll", ".so", ".a", ".dylib", ".jar", ".wasm", ".whl")) or (
                    os.access(os.path.join(dirpath, fn), os.X_OK) and "." not in fn and not fn.startswith("build")
                ):
                    found.append(os.path.relpath(os.path.join(dirpath, fn), root).replace("\\", "/"))
            if len(found) >= limit:
                return found[:limit]
    return found


def render_progress(tasks: list[dict]) -> str:
    done = sum(1 for t in tasks if t.get("status") == "done")
    total = len(tasks)
    pct = int((done / total) * 100) if total else 0
    bar = "#" * (pct // 5) + "-" * (20 - pct // 5)
    return f"[{bar}] {pct}% ({done}/{total})"


# ----------------------------------------------------------------------------- unified build loop
def execute_tasks(ctx: RunContext, goal: str, tasks: list[dict]) -> bool:
    """THE build loop - used verbatim by the CLI and the GUI."""
    cfg, root = ctx.cfg, ctx.root
    os.makedirs(root, exist_ok=True)
    reconcile_tasks(root, tasks)
    contract_text = ensure_contract(ctx, goal, force=False)
    tc_name = tcs.detect_toolchain(root, override=cfg.language or None, goal=goal)
    banner = tcs.toolchain_banner(root, tc_name, cfg.build_cmd)
    if ctx.cb.toolchain:
        ctx.cb.toolchain(tc_name, banner)
    save_plan(goal, tasks, output_dir=root, meta=_plan_meta(ctx, goal))
    ctx.log(f"Output dir: {root} | Toolchain: {banner} | Goal: {goal[:140]}")
    system_prompt = _gen_system_prompt(tc_name, cfg)

    all_ok = True
    total = len(tasks)
    for i, task in enumerate(tasks, 1):
        if ctx.abort.is_aborted:
            ctx.log("Aborted by user.")
            save_plan(goal, tasks, output_dir=root)
            return False
        rel = task["path"]
        full = os.path.join(root, rel)
        if task.get("status") == "done" and os.path.isfile(full) and os.path.getsize(full) >= MIN_OUTPUT_CHARS:
            update_symbols_manifest(root, rel)
            ctx.log(f"{render_progress(tasks)} ({i}/{total}) SKIP {rel}")
            continue

        task["status"] = "building"
        ctx.tasks_changed(tasks)
        if ctx.cb.new_file:
            ctx.cb.new_file(f"[{i}/{total}] {rel}")
        ctx.status(f"[{i}/{total}] Building {rel} (tokens={cfg.max_tokens})...")
        ctx.log(f"{render_progress(tasks)} ({i}/{total}) BUILD {rel} (max_tokens={cfg.max_tokens})")
        os.makedirs(os.path.dirname(full) or root, exist_ok=True)
        verify_dependency_hashes(root, task.get("context_files", []), log_fn=ctx.log)
        ctx_blob = build_context_blob(task.get("context_files", []), contract_text, output_dir=root)
        user_prompt = f"Project goal: {goal[:1500]}\nTarget file: {rel}\nTask: {task['prompt']}\n{ctx_blob}"
        t0 = time.time()
        try:
            code, used = generate_file_with_length_escalation(ctx, system_prompt, user_prompt)
            write_text(full, code)
            update_symbols_manifest(root, rel)
            task["status"] = "done"
            save_plan(goal, tasks, output_dir=root)
            ctx.tasks_changed(tasks)
            ctx.log(f"{render_progress(tasks)} DONE {rel} ({len(code)}B, tokens={used}, {time.time() - t0:.1f}s)")
        except GenerationAborted:
            task["status"] = "pending"
            save_plan(goal, tasks, output_dir=root)
            ctx.tasks_changed(tasks)
            ctx.log(f"Stopped during {rel}.")
            return False
        except (ServerOOMError, ServerUnavailableError) as e:
            # infrastructure failure, not a code failure: keep the task pending and stop (continuing would just thrash)
            task["status"] = "pending"
            save_plan(goal, tasks, output_dir=root)
            ctx.tasks_changed(tasks)
            ctx.log(f"SERVER PROBLEM on {rel}: {e}")
            ctx.log("Stopping the queue (even with 'continue on error') so the server is not hammered. Fix the server, then Resume.")
            write_build_errors(root, tc_name, cfg.build_cmd, f"Server/OOM failure on {rel}: {e}", str(e), [], [], tasks, ctx.log)
            return False
        except Exception as e:
            task["status"] = "failed"
            all_ok = False
            save_plan(goal, tasks, output_dir=root)
            ctx.tasks_changed(tasks)
            ctx.log(f"{render_progress(tasks)} FAIL {rel}: {e}")
            if cfg.halt_on_failure:
                ctx.log("Halting queue to preserve cross-file coherence. Fix/retry this file before continuing.")
                write_build_errors(root, tc_name, cfg.build_cmd, f"Task {rel} failed (halt_on_failure=True): {e}", str(e), [], [], tasks, ctx.log)
                return False

    for p in tcs.check_contract_consistency(root, [t["path"] for t in tasks], contract_text):
        ctx.log(f"[contract] {p}")

    build_ok = True
    if cfg.auto_repair and cfg.max_repairs > 0 and not ctx.abort.is_aborted:
        ctx.status(f"Compile/repair (up to {cfg.max_repairs} passes)...")
        build_ok = repair_failed_builds(ctx, goal, tasks)
    elif not ctx.abort.is_aborted:
        ctx.phase("compiling")
        ctx.status("Build check...")
        res = tcs.run_build(root, tc_name, cfg.build_cmd)
        build_ok = res.ok
        ctx.log(f"[build] {'OK' if res.ok else 'FAILED'}\n{res.output[-1500:]}")
        if not build_ok:
            write_build_errors(root, tc_name, cfg.build_cmd, "Build check failed (auto-repair disabled).", res.output, tcs.parse_diagnostics(res.output, root), [], tasks, ctx.log)
    if any(t.get("status") != "done" for t in tasks):
        all_ok = False
    reconcile_tasks(root, tasks, build_ok=build_ok if all_ok else None)
    save_plan(goal, tasks, output_dir=root)
    ctx.tasks_changed(tasks)
    arts = collect_artifacts(root)
    if arts:
        ctx.log("[artifacts] " + ", ".join(arts))
    repaired_cnt = sum(int(t.get("repairs", 0) or 0) for t in tasks)
    err_md = os.path.join(root, BUILD_ERRORS_FILENAME)
    err_note = f" | errors_report={err_md}" if os.path.isfile(err_md) and not (all_ok and build_ok) else ""
    ctx.log(f"[ledger] status={'PASS' if (all_ok and build_ok) else 'FAIL'} | tasks={render_progress(tasks)} | repairs_applied={repaired_cnt}{err_note}")
    return all_ok and build_ok


# ----------------------------------------------------------------------------- CLI
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Autonomous multi-language builder for a local OpenAI-compatible LLM (Extensa).")
    p.add_argument("prompt", nargs="?", help="Goal prompt to plan and build.")
    p.add_argument("--prompt-file", help="Read goal prompt from a text/markdown file.")
    p.add_argument("--output-dir", default=DEFAULT_OUTPUT_DIR)
    p.add_argument("--api-url", default=API_URL)
    p.add_argument("--model", default=MODEL)
    p.add_argument("--resume", action="store_true", help="Resume existing auto_plan.json.")
    p.add_argument("--plan-only", action="store_true")
    p.add_argument("--repair-only", action="store_true", help="Run build/diagnose/repair loop on the existing output dir.")
    p.add_argument("--check-only", action="store_true", help="Run the build once, print parsed diagnostics. No LLM calls.")
    p.add_argument("--detect", action="store_true", help="Print detected toolchain and exit.")
    p.add_argument("--sync-status", action="store_true", help="Reconcile auto_plan.json with files on disk (+build result) and exit.")
    p.add_argument("--rebuild-contract", action="store_true")
    p.add_argument("--language", default="", help="Force toolchain: c, c++, cmake, python, typescript, javascript, rust, go, java, gradle, kotlin, csharp, sql, shell")
    p.add_argument("--build-cmd", default="", help="Override build/verify command (shell string), e.g. \"npm run build && npm test\"")
    p.add_argument("--continue-on-error", action="store_true")
    p.add_argument("--no-auto-repair", action="store_true")
    p.add_argument("--autonomous", "--until-built", action="store_true",
                   help="Hands-off mode: continue on file errors and auto-repair up to 25 passes until build succeeds.")
    p.add_argument("--max-repairs", type=int, default=MAX_REPAIR_PASSES)
    p.add_argument("--max-tasks", type=int, default=12)
    p.add_argument("--max-tokens", type=int, default=4096)
    p.add_argument("--reasoning-effort", choices=["default", "none", "low", "medium", "high"], default="default")
    g = p.add_argument_group("server lifecycle")
    g.add_argument("--no-auto-restart", action="store_true", help="Never restart the server (OOM => backoff, shrink tokens, halt).")
    g.add_argument("--server-start", default="", help="Server start command or .bat (default: env EXTENSA_START_CMD/EXTENSA_START_BAT, "
                                                      "then <builder dir>\\start.bat, EXTENSA_DIR\\start.bat)")
    g.add_argument("--server-kill-image", default="", help="Optional fallback: also taskkill this image name (e.g. extensa.exe).")
    g.add_argument("--server-dry-run", action="store_true", help="Log what a restart would do without touching processes.")
    g.add_argument("--max-restarts", type=int, default=3)
    g.add_argument("--oom-max-retries", type=int, default=3)
    return p


def config_from_args(a: argparse.Namespace) -> BuildConfig:
    autonomous = bool(getattr(a, "autonomous", False))
    max_repairs = max(a.max_repairs, 25) if autonomous else a.max_repairs
    return BuildConfig(
        output_dir=a.output_dir, api_url=a.api_url, model=a.model, reasoning_effort=a.reasoning_effort,
        max_tokens=a.max_tokens, max_tasks=a.max_tasks, max_repairs=max_repairs, language=a.language,
        build_cmd=a.build_cmd, auto_repair=True if autonomous else (not a.no_auto_repair),
        halt_on_failure=False if autonomous else (not a.continue_on_error),
        auto_restart=not a.no_auto_restart, server_start=a.server_start, server_kill_image=a.server_kill_image,
        server_dry_run=a.server_dry_run, max_server_restarts=a.max_restarts, oom_max_retries=a.oom_max_retries,
    )


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    cfg = config_from_args(args)
    abort = AbortController()
    ctx = RunContext(cfg, abort=abort)
    root = ctx.root

    try:
        if args.detect:
            goal0, _ = load_plan(root)
            name = tcs.detect_toolchain(root, override=cfg.language or None, goal=goal0 or (args.prompt or ""))
            print(tcs.toolchain_banner(root, name, cfg.build_cmd))
            return 0

        if args.check_only or args.sync_status:
            goal0, tasks0 = load_plan(root)
            name = tcs.detect_toolchain(root, override=cfg.language or None, goal=goal0)
            res = tcs.run_build(root, name, cfg.build_cmd)
            print(f"toolchain={name} ok={res.ok} steps={res.steps}")
            if not res.ok:
                diags = tcs.parse_diagnostics(res.output, root)
                grouped = tcs.group_diagnostics(diags, name, root, res.output)
                print(res.output[-2500:])
                print("--- mapped diagnostics ---")
                for f, v in grouped.items():
                    print(f"{f}: {len(v)} item(s); first: {v[0].splitlines()[0][:160]}")
            if args.sync_status and tasks0:
                n = reconcile_tasks(root, tasks0, build_ok=res.ok)
                save_plan(goal0, tasks0, output_dir=root)
                print(f"synced {n} task state(s); {render_progress(tasks0)}")
            return 0 if res.ok else 1

        if args.repair_only:
            goal, tasks = load_plan(root)
            ok = repair_failed_builds(ctx, goal or "Fix the build errors.", tasks or None)
            ctx.log(f"Repair finished ({'OK' if ok else 'FAILED'})")
            return 0 if ok else 1

        if args.resume and os.path.exists(project_paths(root)["plan"]):
            goal, tasks = load_plan(root)
            if args.rebuild_contract:
                ensure_contract(ctx, goal, force=True)
        else:
            goal = args.prompt
            if args.prompt_file:
                with open(args.prompt_file, "r", encoding="utf-8") as f:
                    goal = f.read().strip()
            if not goal:
                goal = input("Enter build prompt: ").strip()
            if not goal:
                sys.exit("No prompt provided.")
            if args.rebuild_contract:
                ensure_contract(ctx, goal, force=True)
            tasks = create_plan(ctx, goal)
        if args.plan_only:
            return 0
        ok = execute_tasks(ctx, goal, tasks)
        ctx.log(f"Finished ({'OK' if ok else 'STOPPED'}) {render_progress(tasks)}")
        return 0 if ok else 1
    except KeyboardInterrupt:
        abort.abort()
        ctx.log("Interrupted (Ctrl+C): aborting active request.")
        return 130
    except GenerationAborted:
        ctx.log("Aborted.")
        return 130
    except (ServerOOMError, ServerUnavailableError) as e:
        ctx.log(f"SERVER PROBLEM: {e}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
