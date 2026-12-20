import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime

API_URL = "http://127.0.0.1:8087/v1/chat/completions"
MODEL = "qwen4-35b-a3b"
DEFAULT_OUTPUT_DIR = "."

EXTENSA_DIR = os.environ.get("EXTENSA_DIR", r"D:\extensa")
EXTENSA_START_BAT = os.environ.get("EXTENSA_START_BAT", os.path.join(EXTENSA_DIR, "start.bat"))
AUTO_RESTART_ON_OOM = True
MAX_SERVER_RESTARTS = 3
SERVER_READY_TIMEOUT_SEC = 180
SERVER_RESTART_COOLDOWN_SEC = 20

AUTO_REPAIR_ON_BUILD_FAIL = True
MAX_REPAIR_PASSES = 3
MAX_REPAIR_ERROR_CHARS = 3500

PLAN_FILENAME = "auto_plan.json"
CONTRACT_FILENAME = "BUILD_CONTRACT.md"
CONTRACT_META_FILENAME = ".build_contract_meta.json"
SYMBOLS_FILENAME = ".symbols_manifest.json"
LOG_FILENAME = "overnight.log"

MAX_CONTEXT_CHARS_TOTAL = 14000
MAX_CONTEXT_CHARS_PER_FILE = 4000
MIN_OUTPUT_CHARS = 24
REQUEST_GAP_SECONDS = 1.0
PLAN_MAX_TOKENS = 2560
LENGTH_RETRY_STEP = 1536
LENGTH_RETRY_ATTEMPTS = 3
MAX_TOKEN_CEILING = 32768

_SERVER_RESTART_LOCK = threading.Lock()
_SERVER_RESTART_COUNT = 0
_LAST_SERVER_RESTART_TS = 0.0

OOM_ERROR_MARKERS = (
    "replicate_embed",
    "cudahostalloc",
    "engine state recovery reset failed",
    "online_spec_reset",
    "out of memory",
)


class AbortController:
    """Thread-safe cancellation handle that can close an in-flight HTTP response."""

    def __init__(self) -> None:
        self.stop_event = threading.Event()
        self._lock = threading.Lock()
        self._active_resp = None

    def reset(self) -> None:
        self.stop_event.clear()
        with self._lock:
            self._active_resp = None

    def set_response(self, resp) -> None:
        with self._lock:
            self._active_resp = resp

    def clear_response(self, resp=None) -> None:
        with self._lock:
            if resp is None or self._active_resp is resp:
                self._active_resp = None

    def abort(self) -> None:
        self.stop_event.set()
        with self._lock:
            resp = self._active_resp
            self._active_resp = None
        if resp is not None:
            try:
                fp = getattr(resp, "fp", None)
                if fp is not None:
                    fp.close()
            except Exception:
                pass
            try:
                resp.close()
            except Exception:
                pass

    @property
    def is_aborted(self) -> bool:
        return self.stop_event.is_set()


class GenerationAborted(Exception):
    pass


class LengthTruncatedError(Exception):
    pass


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


def log(msg: str, output_dir: str = DEFAULT_OUTPUT_DIR) -> None:
    paths = project_paths(output_dir)
    os.makedirs(paths["root"], exist_ok=True)
    line = f"[{datetime.now().strftime('%H:%M:%S')}] {msg}"
    print(line, flush=True)
    with open(paths["log"], "a", encoding="utf-8") as f:
        f.write(line + "\n")


def _is_oom_or_recovery_error(text: str) -> bool:
    low = (text or "").lower()
    return any(marker in low for marker in OOM_ERROR_MARKERS)


def _models_url_from_chat_url(api_url: str) -> str:
    idx = api_url.find("/v1/")
    if idx != -1:
        return api_url[:idx] + "/v1/models"
    return api_url.rstrip("/") + "/models"


def _wait_for_server_ready(api_url: str, abort_ctrl: AbortController | None, output_dir: str) -> bool:
    models_url = _models_url_from_chat_url(api_url)
    deadline = time.time() + SERVER_READY_TIMEOUT_SEC
    while time.time() < deadline:
        if abort_ctrl and abort_ctrl.is_aborted:
            raise GenerationAborted("Generation aborted by user.")
        try:
            req = urllib.request.Request(models_url, method="GET")
            with urllib.request.urlopen(req, timeout=5) as r:
                if r.status == 200:
                    log("Extensa server is back online and ready.", output_dir)
                    return True
        except Exception:
            pass
        time.sleep(3)
    log(f"Timed out waiting {SERVER_READY_TIMEOUT_SEC}s for Extensa server reload.", output_dir)
    return False


def restart_extensa_server(
    api_url: str = API_URL,
    abort_ctrl: AbortController | None = None,
    output_dir: str = DEFAULT_OUTPUT_DIR,
    reason: str = "",
) -> bool:
    global _SERVER_RESTART_COUNT, _LAST_SERVER_RESTART_TS
    if not AUTO_RESTART_ON_OOM:
        return False

    with _SERVER_RESTART_LOCK:
        if abort_ctrl and abort_ctrl.is_aborted:
            raise GenerationAborted("Generation aborted by user.")
        if _SERVER_RESTART_COUNT >= MAX_SERVER_RESTARTS:
            log(f"Server auto-restart limit ({MAX_SERVER_RESTARTS}) reached.", output_dir)
            return False
        now = time.time()
        if now - _LAST_SERVER_RESTART_TS < SERVER_RESTART_COOLDOWN_SEC:
            wait_left = SERVER_RESTART_COOLDOWN_SEC - (now - _LAST_SERVER_RESTART_TS)
            log(f"Server restart cooldown active; waiting {wait_left:.1f}s...", output_dir)
            time.sleep(wait_left)

        _SERVER_RESTART_COUNT += 1
        _LAST_SERVER_RESTART_TS = time.time()
        log(
            f"[server-restart {_SERVER_RESTART_COUNT}/{MAX_SERVER_RESTARTS}] "
            f"Triggering Extensa reload due to: {reason[:160]}",
            output_dir,
        )

        try:
            subprocess.run(
                ["taskkill", "/F", "/IM", "extensa.exe"],
                capture_output=True,
                text=True,
                timeout=15,
            )
        except Exception as e:
            log(f"Warning: taskkill extensa.exe failed: {e}", output_dir)

        time.sleep(3)

        if os.path.exists(EXTENSA_START_BAT):
            try:
                creation_flags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
                subprocess.Popen(
                    ["cmd.exe", "/c", EXTENSA_START_BAT],
                    cwd=EXTENSA_DIR if os.path.isdir(EXTENSA_DIR) else None,
                    creationflags=creation_flags,
                )
                log(f"Launched {EXTENSA_START_BAT}; waiting for model reload...", output_dir)
            except Exception as e:
                log(f"Warning: failed to launch {EXTENSA_START_BAT}: {e}", output_dir)
        else:
            log(
                f"Note: {EXTENSA_START_BAT} not found; polling {api_url} in case loop restarts on its own.",
                output_dir,
            )

        return _wait_for_server_ready(api_url, abort_ctrl, output_dir)


def strip_thinking(text: str) -> str:
    return re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()


def extract_code(text: str) -> tuple[str, bool]:
    """Returns (code, had_closed_fence)."""
    cleaned = strip_thinking(text)
    blocks = re.findall(r"```[a-zA-Z0-9_+-]*\n(.*?)```", cleaned, flags=re.DOTALL)
    if blocks:
        return max(blocks, key=len).strip() + "\n", True
    open_fence = re.search(r"```[a-zA-Z0-9_+-]*\r?\n(.*)$", cleaned, flags=re.DOTALL)
    if open_fence:
        return open_fence.group(1).strip() + "\n", False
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

    objs = re.findall(r"\{[^{}]*?\}", snippet, flags=re.DOTALL)
    recovered = []
    for o in objs:
        try:
            obj = json.loads(o)
            if isinstance(obj, dict) and "path" in obj:
                recovered.append(obj)
        except json.JSONDecodeError:
            continue
    if recovered:
        return recovered
    raise ValueError("Planner returned invalid/truncated JSON.")


def _build_payload(
    model: str,
    messages: list[dict],
    temperature: float,
    max_tokens: int,
    stream: bool,
    reasoning_effort: str = "default",
) -> dict:
    payload = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max(256, min(MAX_TOKEN_CEILING, int(max_tokens))),
        "stream": stream,
    }
    if reasoning_effort and reasoning_effort != "default":
        payload["reasoning_effort"] = reasoning_effort
    return payload


def open_chat(
    payload: dict,
    api_url: str = API_URL,
    retries: int = 4,
    abort_ctrl: AbortController | None = None,
    output_dir: str = DEFAULT_OUTPUT_DIR,
):
    data = json.dumps(payload).encode("utf-8")
    last_err = None
    for attempt in range(1, retries + 1):
        if abort_ctrl and abort_ctrl.is_aborted:
            raise GenerationAborted("Generation aborted by user.")
        try:
            if attempt == 1 and REQUEST_GAP_SECONDS > 0:
                time.sleep(REQUEST_GAP_SECONDS)
            req = urllib.request.Request(
                api_url,
                data=data,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            resp = urllib.request.urlopen(req, timeout=600)
            if resp is None:
                raise RuntimeError("Server returned a None response object.")
            if abort_ctrl:
                abort_ctrl.set_response(resp)
            return resp
        except urllib.error.HTTPError as e:
            if abort_ctrl and abort_ctrl.is_aborted:
                raise GenerationAborted("Generation aborted by user.")
            body_snippet = ""
            try:
                body_snippet = e.read().decode("utf-8", errors="replace").strip()[:300]
            except Exception:
                pass
            err_msg = f"HTTP {e.code}: {e.reason}" + (f" | {body_snippet}" if body_snippet else "")
            last_err = RuntimeError(err_msg)

            if _is_oom_or_recovery_error(err_msg):
                restarted = restart_extensa_server(
                    api_url=api_url,
                    abort_ctrl=abort_ctrl,
                    output_dir=output_dir,
                    reason=err_msg,
                )
                if restarted and attempt < retries:
                    continue

            if attempt == retries:
                raise last_err
            delay = min(30, attempt * 6) if e.code in (429, 500, 502, 503, 504) else 6
            log(f"  [retry {attempt}/{retries}] {last_err} (sleep {delay}s)", output_dir)
            time.sleep(delay)
        except Exception as e:
            if abort_ctrl and abort_ctrl.is_aborted:
                raise GenerationAborted("Generation aborted by user.")
            last_err = e
            if _is_oom_or_recovery_error(str(e)):
                restarted = restart_extensa_server(
                    api_url=api_url,
                    abort_ctrl=abort_ctrl,
                    output_dir=output_dir,
                    reason=str(e),
                )
                if restarted and attempt < retries:
                    continue
            if attempt == retries:
                raise
            delay = min(30, attempt * 6)
            log(f"  [retry {attempt}/{retries}] {e} (sleep {delay}s)", output_dir)
            time.sleep(delay)
    raise RuntimeError(f"Request failed: {last_err}")


def _consume_stream(
    resp,
    on_chunk=None,
    on_thought=None,
    print_progress: bool = False,
    abort_ctrl: AbortController | None = None,
) -> tuple[str, str]:
    """Returns (content, finish_reason)."""
    if resp is None:
        raise GenerationAborted("Empty HTTP response.")

    chunks, total_chars = [], 0
    finish_reason = ""
    in_think = False
    think_buf = ""
    t0 = time.time()

    try:
        while True:
            if abort_ctrl and abort_ctrl.is_aborted:
                raise GenerationAborted("Generation aborted by user.")
            try:
                raw_line = resp.readline()
            except (AttributeError, ValueError, OSError) as e:
                if abort_ctrl and abort_ctrl.is_aborted:
                    raise GenerationAborted("Generation aborted by user.") from e
                raise RuntimeError(f"Stream read interrupted: {e}") from e
            if not raw_line:
                break

            line = raw_line.decode("utf-8", errors="ignore").strip()
            if not line.startswith("data: "):
                continue
            data_str = line[6:]
            if data_str == "[DONE]":
                break
            try:
                evt = json.loads(data_str)
            except json.JSONDecodeError:
                continue
            choices = evt.get("choices") or []
            if not choices:
                continue
            choice = choices[0]
            if choice.get("finish_reason"):
                finish_reason = str(choice["finish_reason"])
            delta = choice.get("delta", {})

            reasoning = (
                delta.get("reasoning_content")
                or delta.get("reasoning")
                or delta.get("thought")
                or ""
            )
            if isinstance(reasoning, (dict, list)):
                reasoning = json.dumps(reasoning)
            if reasoning and on_thought:
                on_thought(reasoning)

            piece = delta.get("content", "")
            if piece:
                chunks.append(piece)
                total_chars += len(piece)
                elapsed = time.time() - t0
                if on_chunk:
                    on_chunk(total_chars, elapsed)
                elif print_progress:
                    print(f"\r    streaming {total_chars} chars ({elapsed:.1f}s)", end="", flush=True)

                if on_thought:
                    think_buf += piece
                    while True:
                        if not in_think:
                            idx = think_buf.find("<think>")
                            if idx == -1:
                                think_buf = think_buf[-8:]
                                break
                            think_buf = think_buf[idx + 7 :]
                            in_think = True
                        else:
                            end_idx = think_buf.find("</think>")
                            if end_idx == -1:
                                if len(think_buf) > 64:
                                    on_thought(think_buf[:-8])
                                    think_buf = think_buf[-8:]
                                break
                            on_thought(think_buf[:end_idx])
                            think_buf = think_buf[end_idx + 8 :]
                            in_think = False
    finally:
        if abort_ctrl:
            abort_ctrl.clear_response(resp)
        try:
            resp.close()
        except Exception:
            pass

    if in_think and on_thought and think_buf:
        on_thought(think_buf)
    if print_progress:
        print()
    return "".join(chunks), finish_reason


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
    os.makedirs(paths["root"], exist_ok=True)
    cleaned = strip_thinking(contract).strip()
    if len(cleaned) < 40:
        raise ValueError("Generated build contract was empty or too short.")
    with open(paths["contract"], "w", encoding="utf-8") as f:
        f.write(cleaned + "\n")
    with open(paths["contract_meta"], "w", encoding="utf-8") as f:
        json.dump(
            {"goal_hash": _goal_fingerprint(goal), "updated_at": datetime.now().isoformat()},
            f,
        )


def _compact_contract_for_plan(contract: str, limit: int = 1800) -> str:
    lines = []
    for line in contract.splitlines():
        s = line.strip()
        if not s or s.startswith(("├", "│", "└", "```")):
            continue
        lines.append(line)
    return "\n".join(lines)[:limit]


def generate_contract(
    goal: str,
    max_tasks: int = 12,
    api_url: str = API_URL,
    model: str = MODEL,
    max_tokens: int = 4096,
    reasoning_effort: str = "default",
    on_thought=None,
    abort_ctrl: AbortController | None = None,
    output_dir: str = DEFAULT_OUTPUT_DIR,
) -> str:
    tokens = max(512, int(max_tokens))
    system_prompt = (
        "You are a principal software architect. Output a concise, authoritative "
        "BUILD_CONTRACT with exact file layout, include/import paths, struct/type "
        "definitions, function signatures, ownership rules, and compile command. "
        "No prose essays or ASCII trees."
    )
    last_err = None
    for retry_idx in range(LENGTH_RETRY_ATTEMPTS + 1):
        if abort_ctrl and abort_ctrl.is_aborted:
            raise GenerationAborted("Generation aborted by user.")
        log(f"Generating BUILD_CONTRACT.md (attempt {retry_idx + 1}, max_tokens={tokens})...", output_dir)
        payload = _build_payload(
            model=model,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": f"Max files: {max_tasks}\nGoal:\n{goal[:2400]}"},
            ],
            temperature=0.15,
            max_tokens=tokens,
            stream=True,
            reasoning_effort=reasoning_effort,
        )
        try:
            resp = open_chat(payload, api_url=api_url, retries=3, abort_ctrl=abort_ctrl, output_dir=output_dir)
            raw, finish_reason = _consume_stream(resp, on_thought=on_thought, abort_ctrl=abort_ctrl)
            cleaned = strip_thinking(raw).strip()
            if finish_reason == "length" or len(cleaned) < 40:
                last_err = LengthTruncatedError(
                    f"Contract hit finish={finish_reason or 'length'} ({len(cleaned)} chars)"
                )
                tokens = min(MAX_TOKEN_CEILING, tokens + LENGTH_RETRY_STEP)
                log(f"  [length-retry] {last_err}; escalating max_tokens -> {tokens}", output_dir)
                continue
            save_contract(goal, cleaned, output_dir=output_dir)
            log(f"Saved BUILD_CONTRACT.md ({len(cleaned)} chars).", output_dir)
            return cleaned
        except GenerationAborted:
            raise
        except Exception as e:
            if abort_ctrl and abort_ctrl.is_aborted:
                raise GenerationAborted("Generation aborted by user.") from e
            last_err = e
            log(f"Contract attempt failed: {e}", output_dir)
            time.sleep(3)
    raise RuntimeError(f"Failed to generate BUILD_CONTRACT.md: {last_err}")


def ensure_contract(
    goal: str,
    max_tasks: int = 12,
    api_url: str = API_URL,
    model: str = MODEL,
    max_tokens: int = 4096,
    reasoning_effort: str = "default",
    on_thought=None,
    abort_ctrl: AbortController | None = None,
    force: bool = False,
    output_dir: str = DEFAULT_OUTPUT_DIR,
) -> str:
    if not force:
        existing = load_contract(goal=goal, output_dir=output_dir)
        if existing:
            return existing
    return generate_contract(
        goal,
        max_tasks=max_tasks,
        api_url=api_url,
        model=model,
        max_tokens=max_tokens,
        reasoning_effort=reasoning_effort,
        on_thought=on_thought,
        abort_ctrl=abort_ctrl,
        output_dir=output_dir,
    )


def _topo_sort_tasks(tasks: list[dict]) -> list[dict]:
    by_path = {t["path"]: t for t in tasks}
    visited = set()
    visiting = set()
    ordered = []

    def visit(path: str) -> None:
        if path in visited or path in visiting:
            return
        visiting.add(path)
        task = by_path.get(path)
        if task:
            deps = [c for c in task.get("context_files", []) if c in by_path and c != path]
            for dep in deps:
                visit(dep)
            visiting.remove(path)
            visited.add(path)
            ordered.append(task)

    for t in tasks:
        visit(t["path"])
    return ordered


def _coherent_split_tasks(raw_tasks: list[dict], max_tasks: int) -> list[dict]:
    seen = set()
    normalized = []
    for item in raw_tasks[: max_tasks * 2]:
        path = str(item.get("path", "")).strip().replace("\\", "/").lstrip("./")
        if not path or os.path.isabs(path) or ".." in path.split("/") or path in seen:
            continue
        seen.add(path)
        ctx = []
        for c in item.get("context_files", []):
            c_norm = str(c).strip().replace("\\", "/").lstrip("./")
            if c_norm and c_norm != path and c_norm not in ctx:
                ctx.append(c_norm)
        for ext, hdr_ext in ((".c", ".h"), (".cpp", ".hpp"), (".cc", ".h")):
            if path.endswith(ext):
                base = path[: -len(ext)]
                candidates = [f"{base}{hdr_ext}", f"include/{os.path.basename(base)}{hdr_ext}"]
                for cand in candidates:
                    if cand in seen and cand not in ctx:
                        ctx.insert(0, cand)
        desc = " ".join(str(item.get("prompt", "")).strip().split())[:110] or f"Implement {path}"
        normalized.append(
            {
                "path": path,
                "context_files": ctx,
                "prompt": desc,
                "status": "pending",
            }
        )

    def priority(t: dict) -> tuple[int, str]:
        p = t["path"]
        if p.endswith((".h", ".hpp", ".hxx")):
            return (0, p)
        if p.lower() in ("makefile", "cmakelists.txt", "meson.build"):
            return (1, p)
        if p.endswith(("main.c", "main.cpp", "app.py")):
            return (3, p)
        return (2, p)

    normalized.sort(key=priority)
    ordered = _topo_sort_tasks(normalized)[:max_tasks]

    allowed = set()
    for t in ordered:
        filtered = [c for c in t["context_files"] if c in allowed]
        t["context_files"] = filtered[:4]
        allowed.add(t["path"])
    return ordered


def plan_tasks_synced(
    prompt: str,
    max_tasks: int = 12,
    api_url: str = API_URL,
    model: str = MODEL,
    max_tokens: int = 4096,
    reasoning_effort: str = "default",
    on_thought=None,
    stream: bool = True,
    abort_ctrl: AbortController | None = None,
    output_dir: str = DEFAULT_OUTPUT_DIR,
) -> list[dict]:
    contract = ensure_contract(
        prompt,
        max_tasks=max_tasks,
        api_url=api_url,
        model=model,
        max_tokens=max_tokens,
        reasoning_effort=reasoning_effort,
        on_thought=on_thought,
        abort_ctrl=abort_ctrl,
        force=False,
        output_dir=output_dir,
    )
    tokens = min(max(1024, int(max_tokens)), max(PLAN_MAX_TOKENS, int(max_tokens)))
    system_prompt = (
        "Output ONLY a compact JSON array (no markdown, no explanation). "
        f"Exactly at most {max_tasks} items. Each item: "
        '{"path":"...","context_files":["..."],"prompt":"concise scope"}. '
        "Headers before implementations. Only reference earlier files in context_files."
    )
    user_prompt = (
        f"Goal: {prompt[:700]}\n"
        f"Contract:\n{_compact_contract_for_plan(contract, 2200)}"
    )

    last_err = None
    for retry_idx in range(LENGTH_RETRY_ATTEMPTS + 1):
        if abort_ctrl and abort_ctrl.is_aborted:
            raise GenerationAborted("Generation aborted by user.")
        log(f"Planning tasks (attempt {retry_idx + 1}, max_tokens={tokens})...", output_dir)
        payload = _build_payload(
            model=model,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.1,
            max_tokens=tokens,
            stream=stream,
            reasoning_effort=reasoning_effort,
        )
        try:
            resp = open_chat(payload, api_url=api_url, retries=3, abort_ctrl=abort_ctrl, output_dir=output_dir)
            if stream:
                content, finish_reason = _consume_stream(resp, on_thought=on_thought, abort_ctrl=abort_ctrl)
            else:
                try:
                    body = json.loads(resp.read().decode("utf-8"))
                finally:
                    if abort_ctrl:
                        abort_ctrl.clear_response(resp)
                    try:
                        resp.close()
                    except Exception:
                        pass
                choice = (body.get("choices") or [{}])[0]
                finish_reason = str(choice.get("finish_reason") or "")
                content = (choice.get("message") or {}).get("content") or ""
            raw_tasks = extract_json_array(content)
            ordered = _coherent_split_tasks(raw_tasks, max_tasks=max_tasks)
            if not ordered:
                raise ValueError("No valid relative file paths in planner output.")
            if finish_reason == "length" and len(ordered) < max_tasks and retry_idx < LENGTH_RETRY_ATTEMPTS:
                tokens = min(MAX_TOKEN_CEILING, tokens + LENGTH_RETRY_STEP)
                log(f"  [length-retry] Plan truncated; escalating max_tokens -> {tokens}", output_dir)
                continue
            return ordered
        except GenerationAborted:
            raise
        except Exception as e:
            if abort_ctrl and abort_ctrl.is_aborted:
                raise GenerationAborted("Generation aborted by user.") from e
            last_err = e
            tokens = min(MAX_TOKEN_CEILING, tokens + LENGTH_RETRY_STEP)
            log(f"Planner attempt failed ({e}); escalating max_tokens -> {tokens}", output_dir)
            time.sleep(3)
    raise RuntimeError(f"Planning failed: {last_err}")


def extract_symbol_summary(file_path: str, max_lines: int = 45) -> str:
    try:
        with open(file_path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
    except OSError:
        return ""
    sigs = []
    for ln in lines:
        s = ln.strip()
        if not s or s.startswith(("//", "/*", "*")):
            continue
        if re.match(
            r"^(typedef\b|struct\s+\w+\s*\{|enum\s+\w+\s*\{|#define\s+\w+|extern\b|"
            r"(?:static\s+)?(?:inline\s+)?(?:const\s+)?[A-Za-z_][\w\s\*]*\s+[A-Za-z_]\w*\s*\([^;]*\)\s*[;\{]?$)",
            s,
        ):
            sigs.append(s[:160])
            if len(sigs) >= max_lines:
                break
    return "\n".join(sigs)


def update_symbols_manifest(output_dir: str, rel_path: str) -> None:
    paths = project_paths(output_dir)
    full = os.path.join(paths["root"], rel_path)
    summary = extract_symbol_summary(full)
    manifest = {}
    if os.path.exists(paths["symbols"]):
        try:
            with open(paths["symbols"], "r", encoding="utf-8") as f:
                manifest = json.load(f)
        except Exception:
            manifest = {}
    manifest[rel_path] = summary
    with open(paths["symbols"], "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2)


def build_context_blob(
    ctx_files: list[str],
    contract_text: str,
    output_dir: str = DEFAULT_OUTPUT_DIR,
) -> str:
    paths = project_paths(output_dir)
    parts = []
    used = 0

    if contract_text:
        snippet = _compact_contract_for_plan(contract_text, 1800)
        parts.append(f"\n--- {CONTRACT_FILENAME} (excerpt) ---\n{snippet}\n")
        used += len(snippet)

    manifest = {}
    if os.path.exists(paths["symbols"]):
        try:
            with open(paths["symbols"], "r", encoding="utf-8") as f:
                manifest = json.load(f)
        except Exception:
            manifest = {}

    for cf in ctx_files:
        full_cf = os.path.join(paths["root"], cf)
        if not os.path.exists(full_cf):
            continue
        with open(full_cf, "r", encoding="utf-8", errors="replace") as f:
            content = f.read()
        room = min(MAX_CONTEXT_CHARS_PER_FILE, MAX_CONTEXT_CHARS_TOTAL - used)
        if room <= 250:
            break
        if len(content) > room and cf in manifest and manifest[cf]:
            hdr = f"\n--- {cf} (symbols + head) ---\n{manifest[cf]}\n\n{content[: max(400, room // 2)]}\n"
            parts.append(hdr)
            used += len(hdr)
        else:
            chunk = content[:room]
            parts.append(f"\n--- {cf} ---\n{chunk}\n")
            used += len(chunk)
    return "".join(parts)


def generate_file_with_length_escalation(
    system_prompt: str,
    user_prompt: str,
    base_max_tokens: int = 4096,
    api_url: str = API_URL,
    model: str = MODEL,
    reasoning_effort: str = "default",
    on_chunk=None,
    on_thought=None,
    on_retry=None,
    abort_ctrl: AbortController | None = None,
    output_dir: str = DEFAULT_OUTPUT_DIR,
) -> tuple[str, int]:
    tokens = max(512, int(base_max_tokens))
    last_raw = ""
    last_reason = ""

    for attempt in range(LENGTH_RETRY_ATTEMPTS + 1):
        if abort_ctrl and abort_ctrl.is_aborted:
            raise GenerationAborted("Generation aborted by user.")
        payload = _build_payload(
            model=model,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.2,
            max_tokens=tokens,
            stream=True,
            reasoning_effort=reasoning_effort,
        )
        resp = open_chat(payload, api_url=api_url, retries=3, abort_ctrl=abort_ctrl, output_dir=output_dir)
        raw, finish_reason = _consume_stream(
            resp,
            on_chunk=on_chunk,
            on_thought=on_thought,
            print_progress=(on_chunk is None),
            abort_ctrl=abort_ctrl,
        )
        last_raw = raw
        last_reason = finish_reason
        code, closed = extract_code(raw)

        if finish_reason == "length" or (not closed and len(code.strip()) < MIN_OUTPUT_CHARS):
            if attempt < LENGTH_RETRY_ATTEMPTS:
                next_tokens = min(MAX_TOKEN_CEILING, tokens + LENGTH_RETRY_STEP)
                log(
                    f"  [length-retry {attempt + 1}/{LENGTH_RETRY_ATTEMPTS}] "
                    f"finish={finish_reason or 'truncated'}; escalating max_tokens {tokens} -> {next_tokens}",
                    output_dir,
                )
                if on_retry:
                    on_retry(attempt + 1, LENGTH_RETRY_ATTEMPTS, tokens, next_tokens)
                tokens = next_tokens
                continue
            raise LengthTruncatedError(
                f"Exceeded {LENGTH_RETRY_ATTEMPTS} length retries (final max_tokens={tokens}, finish={last_reason})"
            )

        if len(code.strip()) < MIN_OUTPUT_CHARS:
            raise ValueError("Empty/collapsed code output")
        return code, tokens

    code, _ = extract_code(last_raw)
    if len(code.strip()) < MIN_OUTPUT_CHARS:
        raise LengthTruncatedError(f"Empty output after finish={last_reason}")
    return code, tokens


def save_plan(goal: str, tasks: list[dict], output_dir: str = DEFAULT_OUTPUT_DIR) -> None:
    paths = project_paths(output_dir)
    os.makedirs(paths["root"], exist_ok=True)
    with open(paths["plan"], "w", encoding="utf-8") as f:
        json.dump({"goal": goal, "tasks": tasks}, f, indent=2)


def load_plan(output_dir: str = DEFAULT_OUTPUT_DIR) -> tuple[str, list[dict]]:
    paths = project_paths(output_dir)
    if not os.path.exists(paths["plan"]):
        return "", []
    with open(paths["plan"], "r", encoding="utf-8") as f:
        data = json.load(f)
    return data.get("goal", ""), data.get("tasks", [])


def shutil_which(cmd: str) -> str | None:
    for p in os.environ.get("PATH", "").split(os.pathsep):
        cand = os.path.join(p, cmd)
        if os.path.isfile(cand) or os.path.isfile(cand + ".exe"):
            return cand
    return None


def run_compile_check(output_dir: str = DEFAULT_OUTPUT_DIR) -> tuple[bool, str]:
    root = os.path.abspath(output_dir or DEFAULT_OUTPUT_DIR)
    makefile = os.path.join(root, "Makefile")
    make_cmd = "mingw32-make" if shutil_which("mingw32-make") else ("make" if shutil_which("make") else None)
    if os.path.exists(makefile) and make_cmd:
        proc = subprocess.run([make_cmd], cwd=root, capture_output=True, text=True, timeout=180)
        out = (proc.stdout + "\n" + proc.stderr).strip()
        if proc.returncode == 0:
            return True, out or "Build succeeded."
        return False, out or f"Exit {proc.returncode}"

    c_files = []
    for dirpath, _, filenames in os.walk(root):
        for fn in filenames:
            if fn.endswith((".c", ".cpp")):
                c_files.append(os.path.join(dirpath, fn))
    if c_files:
        compiler = "gcc" if shutil_which("gcc") else ("clang" if shutil_which("clang") else None)
        if not compiler:
            return False, "No gcc/clang/make found in PATH for syntax check."
        cmd = [compiler, "-fsyntax-only", "-Wall", "-Wextra", f"-I{os.path.join(root, 'include')}", *c_files[:20]]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        out = (proc.stdout + "\n" + proc.stderr).strip()
        return proc.returncode == 0, out or f"Exit {proc.returncode}"
    return True, "No C/C++ source files found to syntax-check."


def parse_compiler_errors(compiler_output: str, root_dir: str) -> dict[str, list[str]]:
    """Groups compiler and Makefile diagnostics by relative project file path."""
    grouped: dict[str, list[str]] = {}
    root_norm = os.path.abspath(root_dir).replace("\\", "/").rstrip("/").lower()
    current_file: str | None = None
    diag_re = re.compile(r"^\s*([A-Za-z]:[\\/][^:\r\n]+|[^:\r\n]+\.(?:c|h|cpp|hpp|cc)):\d+:\d+:")
    make_re = re.compile(r"^\s*(Makefile|makefile|GNUmakefile):(\d+):\s*(.+)$")

    lines = (compiler_output or "").splitlines()
    for i, line in enumerate(lines):
        stripped = line.strip()
        m_make = make_re.match(stripped)
        if m_make:
            rel = "Makefile"
            current_file = rel
            ctx_window = "\n".join(lines[max(0, i - 4) : min(len(lines), i + 3)])
            grouped.setdefault(rel, []).append(ctx_window)
            continue

        m = diag_re.match(stripped)
        if m:
            raw_path = m.group(1).replace("\\", "/")
            abs_p = os.path.abspath(raw_path).replace("\\", "/").lower()
            if abs_p.startswith(root_norm + "/"):
                rel = abs_p[len(root_norm) + 1 :]
            else:
                rel = raw_path.lstrip("./")
            current_file = rel
            grouped.setdefault(current_file, []).append(stripped)
        elif current_file and (line.startswith(" ") or stripped.startswith(("note:", "error:", "warning:", "|", "^", "~"))):
            if len(grouped[current_file]) < 60:
                grouped[current_file].append(line.rstrip())

    if not grouped:
        for obj_m in re.finditer(r"build/([A-Za-z0-9_-]+)\.o", compiler_output or ""):
            src_guess = f"src/{obj_m.group(1)}.c"
            if os.path.exists(os.path.join(root_dir, src_guess)):
                grouped.setdefault(src_guess, []).append(compiler_output[-MAX_REPAIR_ERROR_CHARS:])
    return grouped


def _related_headers_for_file(root_dir: str, rel_path: str) -> list[str]:
    if rel_path.lower() == "makefile":
        return []
    candidates = []
    base = os.path.splitext(rel_path)[0]
    stem = os.path.basename(base)
    for c in (
        f"{base}.h",
        f"{base}.hpp",
        f"include/{stem}.h",
        f"include/{stem}.hpp",
        "include/wal.h",
        "include/kv.h",
    ):
        if c != rel_path and c not in candidates and os.path.exists(os.path.join(root_dir, c)):
            candidates.append(c)
    return candidates[:4]


def repair_failed_builds(
    goal: str,
    tasks: list[dict] | None = None,
    max_repairs: int = MAX_REPAIR_PASSES,
    max_tokens: int = 4096,
    api_url: str = API_URL,
    model: str = MODEL,
    reasoning_effort: str = "default",
    output_dir: str = DEFAULT_OUTPUT_DIR,
    abort_ctrl: AbortController | None = None,
) -> bool:
    """Autonomous compile-error feedback loop: compiles, diagnoses per-file errors, rewrites, repeats."""
    root = os.path.abspath(output_dir or DEFAULT_OUTPUT_DIR)
    contract_text = load_contract(goal=goal, output_dir=output_dir) or load_contract(output_dir=output_dir)
    repair_system = (
        "You are an expert C11/Windows systems debugger. Fix ONLY the build/compiler errors "
        "and warnings in the target file while preserving public APIs and contract compatibility. "
        "For Makefile on Windows mingw32-make, never use 'mkdir -p'; use Windows-safe directory creation. "
        "Output ONLY the complete corrected file inside a single fenced code block."
    )

    for pass_num in range(1, max_repairs + 1):
        if abort_ctrl and abort_ctrl.is_aborted:
            log("Auto-repair aborted by user.", output_dir)
            return False

        ok, diag_out = run_compile_check(output_dir)
        if ok:
            log(f"[auto-repair] Build succeeded on pass {pass_num}.", output_dir)
            return True

        log(f"[auto-repair pass {pass_num}/{max_repairs}] Build failed; diagnosing errors...", output_dir)
        grouped = parse_compiler_errors(diag_out, root)
        if not grouped:
            log("[auto-repair] Could not map compiler errors to project files; stopping repair loop.", output_dir)
            return False

        repaired_any = False
        for rel_path, err_lines in grouped.items():
            if abort_ctrl and abort_ctrl.is_aborted:
                return False
            full_path = os.path.join(root, rel_path)
            if not os.path.exists(full_path):
                continue
            with open(full_path, "r", encoding="utf-8", errors="replace") as f:
                current_code = f.read()

            hdr_ctx = build_context_blob(_related_headers_for_file(root, rel_path), contract_text, output_dir=output_dir)
            err_blob = "\n".join(err_lines)[-MAX_REPAIR_ERROR_CHARS:]
            user_prompt = (
                f"Goal: {goal[:800]}\n"
                f"Target file to fix: {rel_path}\n"
                f"Compiler/Make diagnostics (treat warnings as errors):\n{err_blob}\n"
                f"{hdr_ctx}\n"
                f"--- Current {rel_path} ---\n{current_code[:9000]}\n"
            )
            try:
                fixed_code, used_tokens = generate_file_with_length_escalation(
                    repair_system,
                    user_prompt,
                    base_max_tokens=max_tokens,
                    api_url=api_url,
                    model=model,
                    reasoning_effort=reasoning_effort,
                    abort_ctrl=abort_ctrl,
                    output_dir=output_dir,
                )
                with open(full_path, "w", encoding="utf-8") as f:
                    f.write(fixed_code)
                update_symbols_manifest(output_dir, rel_path)
                repaired_any = True
                log(f"[auto-repair] Patched {rel_path} ({len(fixed_code)}B, tokens={used_tokens})", output_dir)
                if tasks is not None:
                    for t in tasks:
                        if t.get("path") == rel_path:
                            t["status"] = "done"
                    save_plan(goal, tasks, output_dir=output_dir)
            except GenerationAborted:
                return False
            except Exception as e:
                log(f"[auto-repair] Failed to patch {rel_path}: {e}", output_dir)

        if not repaired_any:
            log("[auto-repair] No files were patched; stopping repair loop.", output_dir)
            return False

    ok, final_diag = run_compile_check(output_dir)
    if ok:
        log("[auto-repair] Build succeeded after repair passes.", output_dir)
        return True
    log(f"[auto-repair] Build still failing after {max_repairs} passes:\n{final_diag[-1500:]}", output_dir)
    return False


def render_progress(tasks: list[dict]) -> str:
    done = sum(1 for t in tasks if t.get("status") == "done")
    total = len(tasks)
    pct = int((done / total) * 100) if total else 0
    bar = "#" * (pct // 5) + "-" * (20 - pct // 5)
    return f"[{bar}] {pct}% ({done}/{total})"


def execute_tasks(
    goal: str,
    tasks: list[dict],
    max_tokens: int = 4096,
    api_url: str = API_URL,
    model: str = MODEL,
    max_tasks: int = 12,
    reasoning_effort: str = "default",
    output_dir: str = DEFAULT_OUTPUT_DIR,
    abort_ctrl: AbortController | None = None,
    halt_on_failure: bool = True,
    auto_repair: bool = AUTO_REPAIR_ON_BUILD_FAIL,
    max_repairs: int = MAX_REPAIR_PASSES,
) -> bool:
    paths = project_paths(output_dir)
    os.makedirs(paths["root"], exist_ok=True)
    contract_text = ensure_contract(
        goal,
        max_tasks=max_tasks,
        api_url=api_url,
        model=model,
        max_tokens=max_tokens,
        reasoning_effort=reasoning_effort,
        abort_ctrl=abort_ctrl,
        force=False,
        output_dir=output_dir,
    )

    system_prompt = (
        "You are an expert systems developer. Follow BUILD_CONTRACT strictly. "
        "Output ONLY the complete file inside a single fenced code block. "
        "Keep every type, struct field, and function signature compatible with context files."
    )
    log(f"Output dir: {paths['root']} | Goal: {goal[:160]}", output_dir)

    all_tasks_ok = True
    for i, task in enumerate(tasks, 1):
        if abort_ctrl and abort_ctrl.is_aborted:
            log("Aborted by user.", output_dir)
            return False

        rel_path = task["path"]
        full_path = os.path.join(paths["root"], rel_path)
        if (
            task.get("status") == "done"
            and os.path.exists(full_path)
            and os.path.getsize(full_path) >= MIN_OUTPUT_CHARS
        ):
            update_symbols_manifest(output_dir, rel_path)
            log(f"{render_progress(tasks)} ({i}/{len(tasks)}) SKIP {rel_path}", output_dir)
            continue

        log(f"{render_progress(tasks)} ({i}/{len(tasks)}) BUILD {rel_path} (max_tokens={max_tokens})", output_dir)
        os.makedirs(os.path.dirname(full_path) or paths["root"], exist_ok=True)

        ctx_blob = build_context_blob(task.get("context_files", []), contract_text, output_dir=output_dir)
        user_prompt = f"Project goal: {goal[:1500]}\nTarget file: {rel_path}\nTask: {task['prompt']}\n{ctx_blob}"
        t0 = time.time()
        try:
            code, used_tokens = generate_file_with_length_escalation(
                system_prompt,
                user_prompt,
                base_max_tokens=max_tokens,
                api_url=api_url,
                model=model,
                reasoning_effort=reasoning_effort,
                abort_ctrl=abort_ctrl,
                output_dir=output_dir,
            )
            with open(full_path, "w", encoding="utf-8") as f:
                f.write(code)
            update_symbols_manifest(output_dir, rel_path)
            task["status"] = "done"
            save_plan(goal, tasks, output_dir=output_dir)
            log(
                f"{render_progress(tasks)} DONE {rel_path} ({len(code)}B, tokens={used_tokens}, {time.time() - t0:.1f}s)",
                output_dir,
            )
        except GenerationAborted:
            save_plan(goal, tasks, output_dir=output_dir)
            log(f"Stopped during {rel_path}.", output_dir)
            return False
        except Exception as e:
            task["status"] = "failed"
            all_tasks_ok = False
            save_plan(goal, tasks, output_dir=output_dir)
            log(f"{render_progress(tasks)} FAIL {rel_path}: {e}", output_dir)
            if halt_on_failure:
                log("Halting queue to preserve cross-file coherence. Fix/retry this file before continuing.", output_dir)
                return False

    if auto_repair and not (abort_ctrl and abort_ctrl.is_aborted):
        repaired_ok = repair_failed_builds(
            goal=goal,
            tasks=tasks,
            max_repairs=max_repairs,
            max_tokens=max_tokens,
            api_url=api_url,
            model=model,
            reasoning_effort=reasoning_effort,
            output_dir=output_dir,
            abort_ctrl=abort_ctrl,
        )
        return all_tasks_ok and repaired_ok
    return all_tasks_ok


def main() -> None:
    parser = argparse.ArgumentParser(description="Modular autonomous builder for Extensa.")
    parser.add_argument("prompt", nargs="?", help="Goal prompt to plan and build.")
    parser.add_argument("--prompt-file", help="Read goal prompt from a text/markdown file.")
    parser.add_argument("--output-dir", default=DEFAULT_OUTPUT_DIR, help="Target output directory.")
    parser.add_argument("--resume", action="store_true", help="Resume existing auto_plan.json.")
    parser.add_argument("--plan-only", action="store_true", help="Generate auto_plan.json and exit.")
    parser.add_argument("--repair-only", action="store_true", help="Run compile-and-repair loop on existing output-dir.")
    parser.add_argument("--rebuild-contract", action="store_true", help="Force regenerate BUILD_CONTRACT.md.")
    parser.add_argument("--continue-on-error", action="store_true", help="Do not halt queue on file failure.")
    parser.add_argument("--no-auto-restart", action="store_true", help="Disable auto-restarting Extensa on OOM.")
    parser.add_argument("--no-auto-repair", action="store_true", help="Disable autonomous compile-error repair.")
    parser.add_argument("--max-repairs", type=int, default=MAX_REPAIR_PASSES)
    parser.add_argument("--max-tasks", type=int, default=12)
    parser.add_argument("--max-tokens", type=int, default=4096)
    parser.add_argument(
        "--reasoning-effort",
        choices=["default", "none", "low", "medium", "high"],
        default="default",
    )
    args = parser.parse_args()
    global AUTO_RESTART_ON_OOM
    if args.no_auto_restart:
        AUTO_RESTART_ON_OOM = False

    abort_ctrl = AbortController()

    if args.repair_only:
        goal, tasks = load_plan(args.output_dir)
        ok = repair_failed_builds(
            goal=goal or "Fix C11 build errors.",
            tasks=tasks,
            max_repairs=args.max_repairs,
            max_tokens=args.max_tokens,
            reasoning_effort=args.reasoning_effort,
            output_dir=args.output_dir,
            abort_ctrl=abort_ctrl,
        )
        log(f"Repair finished ({'OK' if ok else 'FAILED'})", args.output_dir)
        return

    if args.resume and os.path.exists(project_paths(args.output_dir)["plan"]):
        goal, tasks = load_plan(args.output_dir)
        if args.rebuild_contract:
            ensure_contract(
                goal,
                max_tasks=args.max_tasks,
                max_tokens=args.max_tokens,
                reasoning_effort=args.reasoning_effort,
                abort_ctrl=abort_ctrl,
                force=True,
                output_dir=args.output_dir,
            )
    else:
        goal = args.prompt
        if args.prompt_file:
            with open(args.prompt_file, "r", encoding="utf-8") as f:
                goal = f.read().strip()
        if not goal:
            goal = input("Enter build prompt: ").strip()
        if not goal:
            sys.exit("No prompt provided.")
        tasks = plan_tasks_synced(
            goal,
            max_tasks=args.max_tasks,
            max_tokens=args.max_tokens,
            reasoning_effort=args.reasoning_effort,
            abort_ctrl=abort_ctrl,
            output_dir=args.output_dir,
        )
        save_plan(goal, tasks, output_dir=args.output_dir)
        log(f"Planned {len(tasks)} tasks.", args.output_dir)

    if args.plan_only:
        return

    ok = execute_tasks(
        goal,
        tasks,
        max_tokens=args.max_tokens,
        max_tasks=args.max_tasks,
        reasoning_effort=args.reasoning_effort,
        output_dir=args.output_dir,
        abort_ctrl=abort_ctrl,
        halt_on_failure=not args.continue_on_error,
        auto_repair=not args.no_auto_repair,
        max_repairs=args.max_repairs,
    )
    log(f"Finished ({'OK' if ok else 'STOPPED'}) {render_progress(tasks)}", args.output_dir)


if __name__ == "__main__":
    main()
