# Extensa-builder

An autonomous, contract-first multi-file software builder and zero-intervention repair studio for [Extensa](https://github.com/dialectmaterial/extensa) (and any local OpenAI-compatible LLM server).

It plans topologically ordered tasks from a locked `BUILD_CONTRACT.md`, generates code atomically, runs your real compiler/test suite, and autonomously diagnoses and patches build errors—with live phase telemetry and hardware-aware server launching.

---

## Features

- **Contract-First Cross-File Coherence**
  - Generates and locks `BUILD_CONTRACT.md` + `.symbols_manifest.json` before writing code.
  - Orders tasks topologically (manifests/configs → interfaces/headers → core modules → entrypoints → tests).
  - Re-verifies SHA-256 hashes of completed dependencies before building downstream files.
- **Token-Limit & OOM Safety**
  - Writes files atomically (temp file + `os.replace`) so truncated outputs never poison downstream tasks.
  - Escalates `max_tokens` **only** on `finish_reason == "length"`.
  - On server OOM (`500`/`503`/CUDA errors), backs off, shrinks tokens, and cleanly restarts the server process tree listening on the API port.
- **Zero-Intervention Build & Repair Loop**
  - Auto-detects toolchains: **C/C++** (`mingw32-make`, `make`, `gcc`, `clang`, `cmake`), **Python** (`compileall`, `pytest`, `unittest`), **TypeScript / Node.js**, **Rust** (`cargo`), **Go**, **Java / Kotlin** (`javac`, `maven`, `gradle`), **C# / .NET**, **SQL**, and **Shell**.
  - Applies deterministic Windows `Makefile` portability fixes (replacing POSIX `mkdir -p` / `rm -rf` with `cmd.exe`-safe helpers) before spending LLM tokens.
  - **Fix until built (autonomous)** mode (`--autonomous`) continues past individual file failures and runs up to 25+ repair passes until the build passes or a loop/blocker is hit.
- **Mandatory Failure Escalation (`BUILD_ERRORS.md` + `BUILD_ERRORS.json`)**
  - If issues remain unresolved or a fatal server/environment error stops the run, generates `BUILD_ERRORS.md` (with Executive Status, Root-Cause Analysis, Chronological Attempted Fixes Log, Cross-File Impact Map, and Exact Manual Next Steps).
- **Modern Studio GUI & Hardware-Aware Server Launcher**
  - Dark studio UI (`auto_build_gui.py`) with live phase badge (`PREFILL`, `THINKING`, `CODING`, `COMPILING`), 250ms telemetry heartbeat (chars, elapsed, `ch/s`, token budget, total run time), Task Queue & Inspector, `AI Thoughts`, `BUILD_CONTRACT.md`, and `BUILD_ERRORS.md` tabs.
  - Probes your GPU/VRAM (`nvidia-smi` / CIM) and system RAM, recommends safe `start.bat` flags (e.g. `--ctx`, `--kv-mode`, `--vram-headroom`), and prompts you to review/edit them before launching the LLM server.

---

## Setup (After Installing Extensa)

### 1. Set up Extensa
Follow the build and model instructions in **[github.com/dialectmaterial/extensa](https://github.com/dialectmaterial/extensa)** so you have:
- `extensa.exe` built (e.g., `D:\extensa\build\extensa.exe`)
- A quantized model (and optional draft/speculative model, e.g., `Qwen4-35B-A3B-NVFP4` + `Qwen4-35B-A3B-Dflash2`)

### 2. Prerequisites for Extensa-builder
- **Python 3.10+** (standard library + `tkinter`, included with standard Windows Python installers)
- Optional: `pip install psutil` (falls back to `netstat` / `GlobalMemoryStatusEx` if not installed)
- Your target language toolchain on `PATH` (e.g. `mingw32-make` + `gcc`, `node`/`npm`, `cargo`, `go`, `dotnet`, `python`)

### 3. Configure `start.bat`
Edit [`start.bat`](start.bat) to match your Extensa and model paths:

```bat
@echo off
title Extensa Server - Overnight Loop
cd /d D:\extensa

:loop
build\extensa.exe serve D:\models\Qwen4-35B-A3B-NVFP4 ^
  --dflash D:\models\Qwen4-35B-A3B-Dflash2 ^
  --host 127.0.0.1 ^
  --port 8087 ^
  --kv-mode int4 ^
  --ctx 16384 ^
  --vram-headroom 1280 ^
  --idle-sleep 300 ^
  --prefix-cache-dir D:\extensa\prefix-cache

echo [!] Extensa exited. Restarting in 5 seconds...
timeout /t 5 /nobreak >nul
goto loop
```

> **Tip:** You don't have to guess `--ctx` or `--vram-headroom`. When you open the GUI (or click **Start LLM** / **Start / Resume** while the server is offline), Extensa-builder detects your GPU VRAM and system RAM, recommends safe values, and lets you edit them before saving and launching `start.bat`.

---

## Usage

### Studio GUI (Recommended)
```bash
python -B auto_build_gui.py
```
1. If your LLM server isn't running yet, review the detected hardware & recommended `start.bat` parameters in the launch dialog and click **Apply & Start Server**.
2. Set your **Output Dir** and paste/load your **Project Goal / Spec**.
3. Keep **Fix until built (autonomous)** checked for hands-off overnight builds, then click **Start / Resume**.

### CLI
Build a project autonomously from scratch:
```bash
python auto_build.py "Build a C11 key-value store with WAL persistence and tests" --output-dir "D:\projects\kvstore" --autonomous
```

Resume an existing `auto_plan.json`:
```bash
python auto_build.py --output-dir "D:\projects\kvstore" --resume --autonomous
```

Run only the build/diagnose/repair loop on an existing directory:
```bash
python auto_build.py --output-dir "D:\projects\kvstore" --repair-only --autonomous
```

Check build & mapped diagnostics without calling the LLM:
```bash
python auto_build.py --output-dir "D:\projects\kvstore" --check-only
```

Override language, build command, or server start script:
```bash
python auto_build.py "TypeScript CLI" --language typescript --build-cmd "npm run build && npm test" --server-start "D:\extensa\start.bat"
```

---

## Architecture

| File | Purpose |
| --- | --- |
| `auto_build_gui.py` | Modern Tkinter Studio UI, live phase/telemetry heartbeat, task inspector, and hardware-aware `start.bat` launcher dialog |
| `auto_build.py` | Core engine & CLI: contract generation, topological planning, atomic file writes, length-escalation, autonomous repair loop, and `BUILD_ERRORS.md` escalation |
| `toolchains.py` | Multi-language toolchain detection, build/test runners, diagnostic parsers, symbol extraction, and deterministic `Makefile` autofixes |
| `server_ctl.py` | Port/PID discovery, process-tree restart, `/v1/models` health polling, hardware detection, and `start.bat` parameter tuning |
| `common.py` | Thread-safe `AbortController` (socket-shutdown cancellation) and shared exception types |
| `start.bat` | Local Extensa server loop script |
