import argparse
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime

API_URL = "http://127.0.0.1:8087/v1/chat/completions"
MODEL = "qwen4-35b-a3b"
PLAN_FILE = "auto_plan.json"
CONTRACT_FILE = "BUILD_CONTRACT.md"
CONTRACT_META_FILE = ".build_contract_meta.json"
LOG_FILE = "overnight.log"

MAX_CONTEXT_CHARS_TOTAL = 12000
MAX_CONTEXT_CHARS_PER_FILE = 3500
MIN_OUTPUT_CHARS = 20
REQUEST_GAP_SECONDS = 1.5
PLAN_MAX_TOKENS = 2048


def log(msg: str) -> None:
    line = f"[{datetime.now().strftime('%H:%M:%S')}] {msg}"
    print(line, flush=True)
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def strip_thinking(text: str) -> str:
    return re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()


def extract_code(text: str) -> str:
    cleaned = strip_thinking(text)
    blocks = re.findall(r"```[a-zA-Z0-9_+-]*\n(.*?)```", cleaned, flags=re.DOTALL)
    if blocks:
        return max(blocks, key=len).strip() + "\n"
    open_fence = re.search(r"```[a-zA-Z0-9_+-]*\r?\n(.*)$", cleaned, flags=re.DOTALL)
    if open_fence:
        return open_fence.group(1).strip() + "\n"
    return (cleaned.strip() + "\n") if cleaned.strip() else ""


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
        log("Warning: planner JSON was truncated; recovered partial task list.")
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
    tokens = max(256, int(max_tokens))
    payload = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": tokens,
        "stream": stream,
    }
    if reasoning_effort and reasoning_effort != "default":
        payload["reasoning_effort"] = reasoning_effort
    return payload


def open_chat(payload: dict, api_url: str = API_URL, retries: int = 4):
    data = json.dumps(payload).encode("utf-8")
    last_err = None
    for attempt in range(1, retries + 1):
        try:
            time.sleep(REQUEST_GAP_SECONDS if attempt == 1 else 0)
            req = urllib.request.Request(
                api_url,
                data=data,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            return urllib.request.urlopen(req, timeout=600)
        except urllib.error.HTTPError as e:
            body_snippet = ""
            try:
                body_snippet = e.read().decode("utf-8", errors="replace").strip()[:300]
            except Exception:
                pass
            last_err = RuntimeError(
                f"HTTP {e.code}: {e.reason}" + (f" | {body_snippet}" if body_snippet else "")
            )
            if attempt == retries:
                raise last_err
            is_oom = "out of memory" in body_snippet.lower() or "replicate_embed" in body_snippet.lower()
            delay = min(30, attempt * (12 if is_oom else 6)) if e.code in (429, 500, 502, 503, 504) else 6
            log(f"  [retry {attempt}/{retries}] {last_err} (sleep {delay}s)")
            time.sleep(delay)
        except Exception as e:
            last_err = e
            if attempt == retries:
                raise
            delay = min(30, attempt * 6)
            log(f"  [retry {attempt}/{retries}] {e} (sleep {delay}s)")
            time.sleep(delay)
    raise RuntimeError(f"Request failed: {last_err}")


def _consume_stream(
    resp,
    on_chunk=None,
    on_thought=None,
    print_progress: bool = False,
) -> str:
    chunks, total_chars = [], 0
    in_think = False
    think_buf = ""
    t0 = time.time()

    try:
        for raw_line in resp:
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
            delta = choices[0].get("delta", {})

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
        try:
            resp.close()
        except Exception:
            pass

    if in_think and on_thought and think_buf:
        on_thought(think_buf)
    if print_progress:
        print()
    return "".join(chunks)


def _goal_fingerprint(goal: str) -> str:
    return hashlib.sha256(goal.strip().encode("utf-8")).hexdigest()[:16]


def load_contract(goal: str | None = None) -> str:
    if not os.path.exists(CONTRACT_FILE):
        return ""
    with open(CONTRACT_FILE, "r", encoding="utf-8", errors="replace") as f:
        text = f.read().strip()
    if len(text) < 40:
        return ""
    if goal and os.path.exists(CONTRACT_META_FILE):
        try:
            with open(CONTRACT_META_FILE, "r", encoding="utf-8") as f:
                meta = json.load(f)
            if meta.get("goal_hash") != _goal_fingerprint(goal):
                return ""
        except Exception:
            pass
    return text


def save_contract(goal: str, contract: str) -> None:
    cleaned = strip_thinking(contract).strip()
    if len(cleaned) < 40:
        raise ValueError("Generated build contract was empty or too short.")
    with open(CONTRACT_FILE, "w", encoding="utf-8") as f:
        f.write(cleaned + "\n")
    with open(CONTRACT_META_FILE, "w", encoding="utf-8") as f:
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
    retries: int = 2,
) -> str:
    contract_tokens = max(256, int(max_tokens))
    log(f"Generating dynamic architecture contract (max_tokens={contract_tokens})...")
    system_prompt = (
        "You are a principal software architect. Create a concise, authoritative "
        "BUILD_CONTRACT tailored strictly to the user's goal and tech stack so all "
        f"files stay compatible. Include: (1) target file layout (<= {max_tasks} files), "
        "(2) exact module/import/include paths, (3) shared data structures, schemas, "
        "or public APIs/signatures, (4) ownership, error, and edge-case rules, "
        "(5) build and verification commands. No filler."
    )

    last_err = None
    for attempt in range(1, retries + 1):
        payload = _build_payload(
            model=model,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": goal[:2000]},
            ],
            temperature=0.15,
            max_tokens=contract_tokens,
            stream=True,
            reasoning_effort=reasoning_effort,
        )
        try:
            with open_chat(payload, api_url=api_url) as resp:
                raw = _consume_stream(resp, on_thought=on_thought, print_progress=False)
            contract = strip_thinking(raw).strip()
            save_contract(goal, contract)
            log(f"Saved dynamic {CONTRACT_FILE} ({len(contract)} chars).")
            return contract
        except Exception as e:
            last_err = e
            log(f"Contract attempt {attempt}/{retries} failed: {e}")
            time.sleep(4)
    raise RuntimeError(f"Failed to generate {CONTRACT_FILE}: {last_err}")


def ensure_contract(
    goal: str,
    max_tasks: int = 12,
    api_url: str = API_URL,
    model: str = MODEL,
    max_tokens: int = 4096,
    reasoning_effort: str = "default",
    on_thought=None,
    force: bool = False,
) -> str:
    if not force:
        existing = load_contract(goal=goal)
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


def plan_tasks_synced(
    prompt: str,
    max_tasks: int = 12,
    api_url: str = API_URL,
    model: str = MODEL,
    max_tokens: int = 4096,
    reasoning_effort: str = "default",
    on_thought=None,
    stream: bool = True,
) -> list[dict]:
    contract = ensure_contract(
        prompt,
        max_tasks=max_tasks,
        api_url=api_url,
        model=model,
        max_tokens=min(max(1024, int(max_tokens)), PLAN_MAX_TOKENS),
        reasoning_effort=reasoning_effort,
        on_thought=on_thought,
        force=False,
    )
    plan_tokens = min(max(1024, int(max_tokens)), PLAN_MAX_TOKENS)
    log(f"Planning compact task queue (max_tokens={plan_tokens}, max_tasks={max_tasks})...")
    time.sleep(2)

    system_prompt = (
        "Output ONLY a raw JSON array (no markdown, no explanation). "
        f"Max {max_tasks} items. Each item: "
        '{"path":"...","context_files":["..."],"prompt":"<=6 words"}. '
        "Headers before .c files. Max 2 context_files per item."
    )
    user_prompt = (
        f"Goal: {prompt[:600]}\n"
        f"Contract:\n{_compact_contract_for_plan(contract, 1800)}"
    )

    def _request_plan(use_stream: bool, user_msg: str, max_tok: int) -> str:
        payload = _build_payload(
            model=model,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_msg},
            ],
            temperature=0.1,
            max_tokens=max_tok,
            stream=use_stream,
            reasoning_effort=reasoning_effort,
        )
        with open_chat(payload, api_url=api_url) as resp:
            if use_stream:
                return _consume_stream(resp, on_thought=on_thought, print_progress=False)
            body = json.loads(resp.read().decode("utf-8"))
            msg = (body.get("choices") or [{}])[0].get("message", {})
            return msg.get("content") or ""

    try:
        content = _request_plan(stream, user_prompt, plan_tokens)
    except Exception as e:
        err_s = str(e)
        if "500" not in err_s and "503" not in err_s:
            raise
        log("Planner hit 500/503; retrying with compact contract & non-streaming mode...")
        time.sleep(5)
        tiny_prompt = f"Goal:\n{prompt[:400]}\n\nContract:\n{_compact_contract_for_plan(contract, 1200)}"
        content = _request_plan(False, tiny_prompt, plan_tokens)

    raw_tasks = extract_json_array(content)[:max_tasks]
    seen_paths = set()
    normalized = []

    for item in raw_tasks:
        path = str(item.get("path", "")).strip().replace("\\", "/")
        if not path or os.path.isabs(path) or ".." in path.split("/") or path in seen_paths:
            continue
        seen_paths.add(path)
        ctx = []
        for c in item.get("context_files", []):
            c_norm = str(c).strip().replace("\\", "/")
            if c_norm and c_norm != path and c_norm not in ctx:
                ctx.append(c_norm)
        desc = " ".join(str(item.get("prompt", "")).strip().split())[:80] or f"Implement {path}"
        normalized.append(
            {
                "path": path,
                "context_files": ctx[:2],
                "prompt": desc,
                "status": "pending",
            }
        )

    if not normalized:
        raise ValueError("No valid relative file paths in planner output.")

    ordered = _topo_sort_tasks(normalized)
    allowed = set()
    for t in ordered:
        filtered = []
        for c in t["context_files"]:
            if c not in allowed:
                continue
            header_equiv = c[:-2] + ".h" if c.endswith(".c") else None
            if header_equiv and header_equiv in allowed:
                continue
            filtered.append(c)
        t["context_files"] = filtered[:2]
        allowed.add(t["path"])

    return ordered


def plan_tasks(
    prompt: str,
    max_tasks: int = 12,
    api_url: str = API_URL,
    model: str = MODEL,
    max_tokens: int = 4096,
    reasoning_effort: str = "default",
    on_thought=None,
    stream: bool = True,
) -> list[dict]:
    return plan_tasks_synced(
        prompt,
        max_tasks=max_tasks,
        api_url=api_url,
        model=model,
        max_tokens=max_tokens,
        reasoning_effort=reasoning_effort,
        on_thought=on_thought,
        stream=stream,
    )


def build_context_blob(ctx_files: list[str], contract_text: str) -> str:
    parts = []
    used = 0
    if contract_text:
        snippet = _compact_contract_for_plan(contract_text, 1600)
        parts.append(f"\n--- {CONTRACT_FILE} (excerpt) ---\n{snippet}\n")
        used += len(snippet)

    for cf in ctx_files:
        if used >= MAX_CONTEXT_CHARS_TOTAL or not os.path.exists(cf):
            continue
        with open(cf, "r", encoding="utf-8", errors="replace") as f:
            content = f.read()
        room = min(MAX_CONTEXT_CHARS_PER_FILE, MAX_CONTEXT_CHARS_TOTAL - used)
        if room <= 200:
            break
        parts.append(f"\n--- {cf} ---\n{content[:room]}\n")
        used += room
    return "".join(parts)


def stream_file_generation(
    system_prompt: str,
    user_prompt: str,
    max_tokens: int = 4096,
    api_url: str = API_URL,
    model: str = MODEL,
    reasoning_effort: str = "default",
    on_chunk=None,
    on_thought=None,
) -> str:
    payload = _build_payload(
        model=model,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        temperature=0.2,
        max_tokens=max(256, int(max_tokens)),
        stream=True,
        reasoning_effort=reasoning_effort,
    )
    with open_chat(payload, api_url=api_url) as resp:
        return _consume_stream(
            resp,
            on_chunk=on_chunk,
            on_thought=on_thought,
            print_progress=(on_chunk is None),
        )


def save_plan(goal: str, tasks: list[dict]) -> None:
    with open(PLAN_FILE, "w", encoding="utf-8") as f:
        json.dump({"goal": goal, "tasks": tasks}, f, indent=2)


def render_progress(tasks: list[dict]) -> str:
    done = sum(1 for t in tasks if t["status"] == "done")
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
) -> None:
    contract_text = ensure_contract(
        goal,
        max_tasks=max_tasks,
        api_url=api_url,
        model=model,
        max_tokens=max_tokens,
        reasoning_effort=reasoning_effort,
        force=False,
    )

    system_prompt = (
        "You are an expert developer. Follow the contract strictly. Output ONLY the "
        "complete file content inside a single fenced code block. No commentary before "
        "or after. Keep comments concise."
    )
    log(f"Goal: {goal}")
    for i, task in enumerate(tasks, 1):
        out_path = task["path"]
        if (
            task["status"] == "done"
            and os.path.exists(out_path)
            and os.path.getsize(out_path) >= MIN_OUTPUT_CHARS
        ):
            log(f"{render_progress(tasks)} ({i}/{len(tasks)}) SKIP {out_path}")
            continue

        log(f"{render_progress(tasks)} ({i}/{len(tasks)}) BUILD {out_path} (max_tokens={max_tokens})")
        os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)

        ctx_blob = build_context_blob(task.get("context_files", []), contract_text)
        user_prompt = f"Project goal: {goal}\nTask: {task['prompt']}\n{ctx_blob}"
        t0 = time.time()
        try:
            raw = stream_file_generation(
                system_prompt,
                user_prompt,
                max_tokens=max_tokens,
                api_url=api_url,
                model=model,
                reasoning_effort=reasoning_effort,
            )
            code = extract_code(raw)
            if len(code.strip()) < MIN_OUTPUT_CHARS:
                raise ValueError("Empty/collapsed code output")
            with open(out_path, "w", encoding="utf-8") as f:
                f.write(code)
            task["status"] = "done"
            save_plan(goal, tasks)
            log(f"{render_progress(tasks)} DONE {out_path} ({len(code)}B, {time.time() - t0:.1f}s)")
        except Exception as e:
            task["status"] = "failed"
            save_plan(goal, tasks)
            log(f"{render_progress(tasks)} FAIL {out_path}: {e}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Modular autonomous builder for Extensa.")
    parser.add_argument("prompt", nargs="?", help="Goal prompt to plan and build.")
    parser.add_argument("--prompt-file", help="Read goal prompt from a text/markdown file.")
    parser.add_argument("--resume", action="store_true", help="Resume existing auto_plan.json.")
    parser.add_argument("--plan-only", action="store_true", help="Generate auto_plan.json and exit.")
    parser.add_argument("--rebuild-contract", action="store_true", help="Force regenerate BUILD_CONTRACT.md.")
    parser.add_argument("--max-tasks", type=int, default=12)
    parser.add_argument("--max-tokens", type=int, default=4096)
    parser.add_argument(
        "--reasoning-effort",
        choices=["default", "none", "low", "medium", "high"],
        default="default",
    )
    args = parser.parse_args()

    if args.resume and os.path.exists(PLAN_FILE):
        with open(PLAN_FILE, "r", encoding="utf-8") as f:
            saved = json.load(f)
        goal, tasks = saved["goal"], saved["tasks"]
        if args.rebuild_contract:
            ensure_contract(
                goal,
                max_tasks=args.max_tasks,
                max_tokens=args.max_tokens,
                reasoning_effort=args.reasoning_effort,
                force=True,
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
        )
        save_plan(goal, tasks)
        log(f"Planned {len(tasks)} tasks -> {PLAN_FILE}")
        for idx, t in enumerate(tasks, 1):
            log(f"  {idx}. {t['path']} (ctx: {t['context_files']})")

    if args.plan_only:
        return

    execute_tasks(
        goal,
        tasks,
        max_tokens=args.max_tokens,
        max_tasks=args.max_tasks,
        reasoning_effort=args.reasoning_effort,
    )
    log(f"Finished {render_progress(tasks)}")


if __name__ == "__main__":
    main()