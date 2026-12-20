# Extensa-builder

An autonomous, contract-first multi-file software builder and zero-intervention repair studio for **[Extensa](https://github.com/dialectmaterial/extensa)** (and any local OpenAI-compatible LLM server).

Extensa-builder turns a high-level project specification into a complete, compiled, and verified multi-file codebase: it locks an architectural contract first, plans topologically ordered tasks, writes files atomically, verifies dependency checksums, runs your real compiler/test suite, and autonomously diagnoses and patches build or linker errors—while giving you live phase telemetry and hardware-aware server management.

---

## Table of Contents

1. [Supported Languages & Toolchains](#1-supported-languages--toolchains)
2. [Prerequisites & Setup (After Extensa)](#2-prerequisites--setup-after-extensa)
3. [Hardware-Aware Server Launcher & `start.bat`](#3-hardware-aware-server-launcher--startbat)
4. [Studio GUI Guide (`auto_build_gui.py`)](#4-studio-gui-guide-auto_build_guipy)
5. [CLI Reference (`auto_build.py`)](#5-cli-reference-auto_buildpy)
6. [How It Works Under the Hood](#6-how-it-works-under-the-hood)
7. [Generated Project Artifacts](#7-generated-project-artifacts)
8. [Troubleshooting](#8-troubleshooting)
9. [Repository Architecture](#9-repository-architecture)

---

## 1. Supported Languages & Toolchains

Toolchain detection is automatic (based on manifests, existing files, or goal keywords) and can be overridden with `--language` or `--build-cmd`.

| Language / Ecosystem | Toolchain ID | Detected Manifests | Default Build / Check / Test Steps |
| --- | --- | --- | --- |
| **C / C++ (Make)** | `make` | `Makefile`, `makefile`, `GNUmakefile` | `mingw32-make` / `make` / `gmake` (or `gcc`/`clang -fsyntax-only` if no Makefile) |
| **C / C++ (CMake)** | `cmake` | `CMakeLists.txt` | `cmake -S . -B build` (Ninja / MinGW Makefiles on Windows) + `cmake --build build` |
| **Python** | `python` | `pyproject.toml`, `setup.py`, `setup.cfg`, `requirements.txt` | `python -m compileall` + `pytest` (or `unittest discover`) if test files exist |
| **TypeScript / JavaScript** | `node` | `package.json` | `npm install` (if needed) + `tsc --noEmit` / `npm run build` / `node --check` + `npm test` |
| **Rust** | `rust` | `Cargo.toml` | `cargo check --all-targets --color never` + `cargo test --color never` |
| **Go** | `go` | `go.mod` | `go build ./...` + `go vet ./...` + `go test ./...` |
| **Java (Maven)** | `maven` | `pom.xml` | `mvn -q -B -DskipTests=false test` |
| **Java / Kotlin (Gradle)** | `gradle` | `build.gradle`, `build.gradle.kts`, `settings.gradle*` | `gradlew.bat` / `./gradlew` / `gradle build --console=plain -q` |
| **Java (Standalone)** | `javac` | `*.java` (no Maven/Gradle) | `javac -Xlint:all -d build/classes ...` |
| **C# / F# / .NET** | `dotnet` | `*.csproj`, `*.sln`, `*.fsproj`, `*.vbproj` | `dotnet build --nologo -v q -clp:NoSummary` |
| **Shell / SQL / Config** | `script` | `.sh`, `.bash`, `.sql`, `.json`, `.toml`, `.yaml`, `.yml` | `bash -n`, `sqlite3 :memory:`, `json.loads`, `tomllib.loads`, `yaml.safe_load_all` |

---

## 2. Prerequisites & Setup (After Extensa)

### Step 1: Set up Extensa
Follow the installation and model setup instructions in **[github.com/dialectmaterial/extensa](https://github.com/dialectmaterial/extensa)** so you have:
- A working `extensa.exe` binary (for example, `D:\extensa\build\extensa.exe`).
- Your local model weights (and optional draft/speculative model), e.g. `D:\models\Qwen4-35B-A3B-NVFP4` and `D:\models\Qwen4-35B-A3B-Dflash2`.

### Step 2: Set up Python & Toolchains
1. **Python 3.10+** (standard library + `tkinter`, included with the official Windows Python installer).
2. *(Optional)* Install `psutil` for faster port/process-tree inspection (falls back to `netstat`, `GlobalMemoryStatusEx`, and PowerShell CIM if not installed):
   ```bash
   pip install psutil
   ```
3. Ensure the compiler/runtime for your target language is on `PATH`:
   - **C/C++ on Windows**: MSYS2 / MinGW-w64 (`gcc`, `g++`, `mingw32-make`) or CMake + Ninja.
   - **Python**: `python` (and optionally `pytest`).
   - **Node / TS**: `node`, `npm`, `npx`.
   - **Rust / Go / Java / .NET**: `cargo`, `go`, `mvn`/`gradle`/`javac`, `dotnet`.

### Step 3: Clone / Open Extensa-builder
```bash
git clone <your-repo-url>
cd Extensa-builder
```

### Step 4: Configure `start.bat`
Edit [`start.bat`](start.bat) so the directory, executable, and model paths match your machine:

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

> **Note:** You do **not** need to hand-tune `--ctx`, `--kv-mode`, or `--vram-headroom` beforehand. The Studio GUI probes your GPU/VRAM and RAM automatically and prompts you with hardware-tailored values before launching `start.bat`.

---

## 3. Hardware-Aware Server Launcher & `start.bat`

When you launch the Studio GUI (or click **Start LLM**, **Start / Resume**, **Plan Tasks**, **Rebuild Contract**, or **Auto-Repair** while the server is not yet listening on the configured port):

1. **Hardware Detection (`server_ctl.detect_hardware`)**:
   - Probes your GPU name and VRAM via `nvidia-smi` (with Windows `Win32_VideoController` CIM fallback).
   - Probes total physical system RAM via Windows `GlobalMemoryStatusEx` (or `psutil`).
2. **Parameter Recommendation (`server_ctl.recommend_server_params`)**:
   - **≤ 6.5 GB VRAM**: `--ctx 8192`, `--kv-mode int4`, `--vram-headroom 1024`, `Base Tokens = 3072`.
   - **8 GB VRAM + ≤ 20 GB RAM** *(e.g. ASUS TUF A16 with RTX 5070 8 GB + 16 GB RAM)*: `--ctx 16384`, `--kv-mode int4`, `--vram-headroom 1280`, `Base Tokens = 4096` — prevents `cudaHostAlloc` / `replicate_embed` OOM during long overnight builds.
   - **8 GB VRAM + > 20 GB RAM**: `--ctx 24576`, `--kv-mode int4`, `--vram-headroom 1024`, `Base Tokens = 5120`.
   - **10–13 GB VRAM**: `--ctx 32768`, `--kv-mode int4`, `--vram-headroom 1024`, `Base Tokens = 5200`.
   - **≥ 14 GB VRAM**: `--ctx 32768`, `--kv-mode int8` (if ≥ 20 GB) or `int4`, `--vram-headroom 1024`, `Base Tokens = 6144`.
3. **Interactive Pre-Start Prompt**:
   - Displays your detected hardware, the current values in `start.bat`, and editable fields for `--ctx`, `--kv-mode`, `--vram-headroom`, `--idle-sleep`, `--port`, and `Builder Base Tokens`.
   - **Apply & Start Server**: Atomically updates `start.bat` (if checked), applies `Base Tokens` / port to the UI, launches `start.bat`, and waits for `/v1/models` `200` before continuing.
   - **Start As-Is**: Launches `start.bat` without modifying it.
4. **Single-Instance Process-Tree Cleanup**:
   - On restart or relaunch, `server_ctl.stop_server_processes` locates and kills the **enclosing `cmd.exe` `:loop` wrapper** first, then the listening server PID, and waits for the port to free—so two server terminals never fight for VRAM/RAM.

---

## 4. Studio GUI Guide (`auto_build_gui.py`)

Launch the GUI:
```bash
python -B auto_build_gui.py
```

### Header & Live Telemetry
- **Phase Badge**: Color-coded live state (`IDLE`, `STARTING`, `PREFILL`, `THINKING`, `CODING`, `COMPILING`).
- **Telemetry Badge**: Updates every 250ms with `<phase> | <chars> | <step_elapsed> (<ch/s>) | tok: <budget> | run <total_elapsed>`. Even during model reasoning (`<think>` / `reasoning_content`), character counts and throughput tick live.

### Endpoint, Output & Budget
- **API URL / Model / Effort**: OpenAI-compatible chat completions endpoint (default `http://127.0.0.1:8087/v1/chat/completions`), model ID, and reasoning effort (`default`, `none`, `low`, `medium`, `high`).
- **Max Tasks / Base Tokens / Repairs**: Task cap (`1–40`), initial `max_tokens` (`512–32768`), and repair pass budget (`0–50`, default `10`).
- **Output Dir (`Browse...`, `Load Dir`, `Open Dir`)**: Target project directory. `Load Dir` reads an existing `auto_plan.json` and reconciles task statuses against files on disk.
- **Language / Build cmd / Server start**: Optional toolchain override, custom shell build/test command, and explicit path to `start.bat` (if blank, auto-discovers `EXTENSA_START_CMD`, `EXTENSA_START_BAT`, `<builder_dir>\start.bat`, `%EXTENSA_DIR%\start.bat`, or `D:\extensa\start.bat`).
- **Start LLM**: Opens the hardware-tuning & server launch dialog on demand.

### Project Goal / Spec & Action Buttons
- **Load Spec**: Load a `.md` or `.txt` specification into the prompt box.
- **Rebuild Contract**: Regenerates `BUILD_CONTRACT.md` for the current goal.
- **Plan Tasks**: Generates a topologically sorted task queue (`auto_plan.json`).
- **Start / Resume**: Plans (if no tasks exist) and executes all pending/failed tasks, then runs compile/test + auto-repair.
- **Force Continue**: Same as Start / Resume, but forces `halt_on_failure=False`.
- **Stop Now** (`Esc`): Immediately aborts the active HTTP stream cleanly via socket shutdown (no race conditions).
- **Build Check**: Runs the detected build/test command once and maps diagnostics without calling the LLM.
- **Auto-Repair**: Runs only the autonomous diagnose → fix → verify loop on the current workspace.
- **Export Log**: Saves the Live Stream & Log buffer to a `.log`/`.txt` file.

### Option Toggles
- **Show AI thoughts / Clear per file**: Streams model reasoning into the **AI Thoughts** tab and clears between files/repair passes.
- **Strict coherence (stop on failure)**: Halts the generation queue if a single file fails (ignored when **Fix until built (autonomous)** is enabled).
- **Auto-repair compile errors**: Automatically runs the repair loop after file generation.
- **Auto-restart on OOM**: Allows `ServerController` to restart the server process tree on CUDA/host OOM.
- **Fix until built (autonomous)** *(recommended for overnight runs)*: Forces `auto_repair=True`, disables `halt_on_failure`, and sets the repair budget to at least `25` passes.

### Task Queue, Inspector & Output Tabs
- **Task Queue**: Filterable list showing `Status` (including `+Nfix` repair counts), `File`, `On disk` byte size, and `Context` dependencies. Includes `Refresh`, `Reset Selected`, `Retry Failed`, `Sync From Disk`, `Up`, and `Down`.
- **Inspector**: Edit a selected task's prompt or comma-separated `context_files` and click `Save Task Edit`.
- **Tabs**:
  - **Live Stream & Log**: Timestamped build events, diagnostics, repair timings, and final `[ledger]`.
  - **AI Thoughts**: Live model reasoning stream.
  - **BUILD_CONTRACT.md**: Editable source-of-truth contract (`Ctrl+S` to save).
  - **BUILD_ERRORS.md**: Automatically populated whenever a run stops with unresolved errors.

---

## 5. CLI Reference (`auto_build.py`)

The CLI and GUI share the exact same execution and repair engine.

### Common Workflows
```bash
# 1. Full autonomous build from a prompt (plans, builds, compiles, and repairs up to 25 passes)
python auto_build.py "Build a C11 key-value store with WAL persistence and tests" --output-dir "D:\projects\kvstore" --autonomous

# 2. Build from a spec file
python auto_build.py --prompt-file spec.md --output-dir "D:\projects\kvstore" --autonomous

# 3. Resume an interrupted run
python auto_build.py --output-dir "D:\projects\kvstore" --resume --autonomous

# 4. Run only the build/repair loop on an existing project
python auto_build.py --output-dir "D:\projects\kvstore" --repair-only --autonomous

# 5. Run a build check and inspect mapped diagnostics (no LLM calls)
python auto_build.py --output-dir "D:\projects\kvstore" --check-only

# 6. Reconcile auto_plan.json with files on disk and build status
python auto_build.py --output-dir "D:\projects\kvstore" --sync-status

# 7. Override toolchain or build/test command
python auto_build.py "TypeScript CLI" --output-dir "D:\projects\ts-cli" --language typescript --build-cmd "npm run build && npm test"
```

### All CLI Flags
| Flag | Default | Description |
| --- | --- | --- |
| `prompt` | *(optional)* | Project goal text (positional). |
| `--prompt-file` | — | Read project goal from a `.md`/`.txt` file. |
| `--output-dir` | `.` | Target workspace directory. |
| `--api-url` | `http://127.0.0.1:8087/v1/chat/completions` | OpenAI-compatible chat completions URL. |
| `--model` | `qwen4-35b-a3b` | Model name sent in API requests. |
| `--resume` | `False` | Resume an existing `auto_plan.json`. |
| `--plan-only` | `False` | Generate `BUILD_CONTRACT.md` + `auto_plan.json` and exit. |
| `--repair-only` | `False` | Run the build/diagnose/repair loop on `--output-dir`. |
| `--check-only` | `False` | Run build once and print mapped diagnostics (no LLM). |
| `--detect` | `False` | Print detected toolchain and exit. |
| `--sync-status` | `False` | Reconcile `auto_plan.json` with disk + build result and exit. |
| `--rebuild-contract` | `False` | Force-regenerate `BUILD_CONTRACT.md`. |
| `--language` | `""` (auto) | Force toolchain (`c`, `c++`, `cmake`, `python`, `typescript`, `javascript`, `rust`, `go`, `java`, `gradle`, `kotlin`, `csharp`, `sql`, `shell`). |
| `--build-cmd` | `""` (auto) | Custom shell command for build/test verification. |
| `--autonomous`, `--until-built` | `False` | Hands-off mode: disables `halt_on_failure`, enables `auto_repair`, sets `max_repairs >= 25`. |
| `--continue-on-error` | `False` | Continue queue if an individual file fails. |
| `--no-auto-repair` | `False` | Skip the post-build repair loop. |
| `--max-repairs` | `10` | Maximum repair passes. |
| `--max-tasks` | `12` | Maximum planned files. |
| `--max-tokens` | `4096` | Base `max_tokens` per generation request. |
| `--reasoning-effort` | `default` | `default`, `none`, `low`, `medium`, `high`. |
| `--no-auto-restart` | `False` | Disable server restart on OOM (backoff + shrink tokens only). |
| `--server-start` | `""` | Explicit path/command to launch the server (`start.bat`). |
| `--server-kill-image` | `""` | Optional fallback image name to `taskkill` on restart (e.g. `extensa.exe`). |
| `--server-dry-run` | `False` | Log restart actions without killing/launching processes. |
| `--max-restarts` | `3` | Maximum server restarts per run. |
| `--oom-max-retries` | `3` | Maximum OOM recovery attempts per request. |

---

## 6. How It Works Under the Hood

1. **Contract-First Planning**:
   - Generates `BUILD_CONTRACT.md` defining directory layout, public types, function signatures, constants, and invariants.
   - Plans files and topologically sorts them (`coherent_split_tasks`) so build manifests, headers, and interfaces are generated before implementations and tests.
2. **Atomic Generation & Truncation Safety**:
   - Every file is staged to a temporary file and atomically moved into place (`write_text` -> `os.replace`).
   - If the model hits `finish_reason == "length"`, the partial output is **discarded** and retried with escalated `max_tokens` (`used + max(1536, used // 2)`).
   - If the server reports OOM (`500`/`503`/CUDA allocation errors), `max_tokens` is **never** escalated—instead, the builder backs off, optionally restarts the server cleanly, and shrinks `max_tokens` (`× 0.75`, floor `1024`).
3. **Dependency Integrity**:
   - `.symbols_manifest.json` stores extracted symbol summaries and SHA-256 digests (`_hashes`) for each generated file. Before generating downstream modules, `verify_dependency_hashes` re-checks upstream files on disk and refreshes stale summaries.
4. **Zero-Intervention Repair Loop**:
   - Runs the real build/test command.
   - Applies deterministic non-LLM fixes first (e.g., rewriting POSIX `mkdir -p` / `rm -rf` in Windows Makefiles to portable `$(call MKDIR_P,...)` helpers and fixing space-indented Makefile recipes).
   - Parses compiler, linker (`ld.exe` `.o`/`.c` mapping for `multiple definition` / `undefined reference`), `tsc`, `node --check`, `compileall`, `pytest`, `cargo`, `go`, `mvn`/`gradle`, and `dotnet` diagnostics back to exact project files.
   - Prioritizes source files over manifests when linker/source errors exist, scales repair `max_tokens` to file size, and stops cleanly if the exact error signature repeats 3 times.
5. **Failure Escalation (`BUILD_ERRORS.md`)**:
   - If repair passes are exhausted or a fatal server/environment blocker occurs, writes `BUILD_ERRORS.md` + `BUILD_ERRORS.json` with Executive Status, Root-Cause Analysis, Chronological Attempted Fixes Log, Cross-File Impact Map, and Exact Manual Next Steps. On a clean passing build, stale error reports are removed automatically.

---

## 7. Generated Project Artifacts

Inside your `--output-dir`:
- `BUILD_CONTRACT.md` — Locked architectural contract.
- `auto_plan.json` — Task queue, prompts, dependencies, and status/repair counts.
- `.symbols_manifest.json` — Extracted public symbol summaries + SHA-256 file hashes.
- `.build_contract_meta.json` — Contract fingerprint metadata.
- `overnight.log` — Full timestamped execution log.
- `BUILD_ERRORS.md` / `BUILD_ERRORS.json` — Generated on unresolved failures; cleared on passing builds.

---

## 8. Troubleshooting

- **Two server terminals open / fighting for VRAM**:
  - Make sure you are running the updated `server_ctl.py` / `auto_build_gui.py`, which kills the enclosing `cmd.exe` (`start.bat` `:loop`) wrapper process tree before relaunching. Close any leftover `Extensa Server` console windows once.
- **CUDA / `cudaHostAlloc` / `replicate_embed` OOM on 8 GB VRAM / 16 GB RAM**:
  - Use the GUI's **Start LLM** prompt (or edit `start.bat`) to set `--ctx 16384 --kv-mode int4 --vram-headroom 1280` and keep `Base Tokens` around `4096`.
- **Windows `Makefile` fails with `A subdirectory or file -p already exists`**:
  - `toolchains.py` deterministically rewrites `mkdir -p` / `rm -rf` and upgrades legacy `EXTENSA_WIN_CMD` helper blocks using `%COMSPEC%` + POSIX shell name detection. Run **Auto-Repair** or `--repair-only`.
- **`multiple definition` linker errors across `.c` files**:
  - `toolchains.py` maps `ld.exe` object/source pairs (`snapshot.o` + `kv.o` -> `src/snapshot.c` + `src/kv.c`) directly to the conflicting source files instead of looping on `Makefile`.

---

## 9. Repository Architecture

| File | Role |
| --- | --- |
| [`auto_build_gui.py`](auto_build_gui.py) | Modern dark Studio GUI, 250ms live phase/telemetry heartbeat, task queue & inspector, `BUILD_ERRORS.md` tab, and hardware-aware `start.bat` launcher dialog |
| [`auto_build.py`](auto_build.py) | Core engine & CLI: contract generation, topological planning, atomic writes, SHA-256 dependency verification, length escalation, autonomous repair loop, and `BUILD_ERRORS.md` generation |
| [`toolchains.py`](toolchains.py) | Multi-language toolchain detection, build/test runners, diagnostic parsers across 11 toolchains, symbol extraction, and deterministic `Makefile` autofixes |
| [`server_ctl.py`](server_ctl.py) | Port/PID discovery, Windows wrapper-aware process-tree cleanup, `/v1/models` health polling, GPU/RAM hardware detection, and `start.bat` parameter tuning |
| [`common.py`](common.py) | Thread-safe `AbortController` (socket-shutdown cancellation) and shared exception types |
| [`start.bat`](start.bat) | Local Extensa server loop script |
