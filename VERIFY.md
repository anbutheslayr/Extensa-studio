# Verification (Windows, from `D:\AI projs\Extensa-builder`)

Python 3.10+. `pip install psutil` is optional (netstat is used otherwise).

## 0. Run the automated suite (no GPU, no real model)
    python -m unittest discover -s tests -v

## 1. Abort handling (no more `'NoneType' ... 'peek'`)
    start python tests\mock_server.py --port 8099 --slow
    python auto_build.py "Build a python tool" --language python --output-dir C:\temp\t1 --api-url http://127.0.0.1:8099/v1/chat/completions --no-auto-restart
    (press Ctrl+C mid-stream -> "Interrupted (Ctrl+C): aborting active request.", exit code 130, no traceback)
    GUI: Start, then "Stop Now"/Esc -> status "Aborted", task returns to `pending`.
    Abort during server prefill:  mock_server.py --prefill-delay 20  (abort returns in <1s)

## 2. OOM recovery (mock) - tokens must never go UP
    start python tests\mock_server.py --port 8099 --oom-first 2 --request-log C:\temp\reqs.jsonl
    python auto_build.py "Build a python tool" --language python --output-dir C:\temp\t2 --api-url http://127.0.0.1:8099/v1/chat/completions --no-auto-restart
    type C:\temp\reqs.jsonl        (max_tokens: 4096, 3072, 2304 ... non-increasing)
    Persistent OOM:  mock_server.py --oom-always  -> halts after --oom-max-retries with diagnostics; task stays `pending`.
    503 variant:     mock_server.py --recovery-fail-first 1

## 3. Server restart (dry run, then real)
    python auto_build.py --server-dry-run --output-dir "D:\Ai projs\large test" "x" --plan-only   (logs PIDs/script it WOULD use)
    Real restart needs --server-start "D:\AI projs\Extensa-builder\start.bat" (or env EXTENSA_START_BAT).
    It kills the process TREE listening on the API port (not by image name), waits for the port to free,
    launches the script, polls /v1/models. A start.bat that launches the builder itself is refused.

## 4. `--repair-only` on the C11 project
    python auto_build.py --output-dir "D:\Ai projs\large test" --check-only
        -> prints toolchain, build output, and "mapped diagnostics" (Makefile / src/wal.c ...). No LLM used.
    python auto_build.py --output-dir "D:\Ai projs\large test" --repair-only
        -> `mkdir -p` is rewritten to portable $(call MKDIR_P,..) WITHOUT the model; then src/wal.c array-bounds is
           sent to the model with the headers as context.
    python auto_build.py --output-dir "D:\Ai projs\large test" --sync-status   (fixes the "0/8 done" drift)

## 5. Non-C smoke checks
    Python : python auto_build.py "A small python CLI that counts words, with pytest tests" --language python --output-dir C:\temp\py
    TS     : python auto_build.py "TypeScript CLI that sums numbers, tsc strict" --language typescript --output-dir C:\temp\ts
    Go     : python auto_build.py "Go HTTP health service with a test" --language go --output-dir C:\temp\go
    Rust   : python auto_build.py "Rust CLI that reverses lines" --language rust --output-dir C:\temp\rs
    Override: --build-cmd "npm run build && npm test"      Detect only: --detect
