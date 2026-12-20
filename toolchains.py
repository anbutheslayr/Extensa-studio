"""Language/toolchain layer for Extensa Overnight Builder.

Everything language-specific lives here so the engine (auto_build.py) stays generic:
  * toolchain detection (manifest based, with explicit override)
  * build/check command runners (list of steps, Windows-aware)
  * diagnostic parsing for GCC/Clang/MSVC/make/CMake/rustc/go/tsc/eslint/mypy/ruff/
    pytest/Python tracebacks/javac/Maven/Gradle/Kotlin/dotnet
  * language-aware symbol/interface extraction
  * deterministic, non-LLM autofixes (Windows-portable Makefiles)
"""
from __future__ import annotations

import ast
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass, field

IS_WINDOWS = os.name == "nt"
BUILD_TIMEOUT_SEC = 300
IGNORED_DIRS = {
    ".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv", "env", ".tox",
    "build", "dist", "out", "target", "bin", "obj", ".gradle", ".idea", ".vs", "site-packages",
    ".mypy_cache", ".pytest_cache", ".ruff_cache", "cmake-build-debug", "cmake-build-release",
}


# --------------------------------------------------------------------------- #
# Data types
# --------------------------------------------------------------------------- #
@dataclass
class Diagnostic:
    file: str            # project-relative, forward slashes ("" when unmapped)
    line: int
    col: int
    severity: str        # error | warning | note
    message: str
    raw: str = ""        # surrounding raw text (context lines)


@dataclass
class Toolchain:
    name: str
    language: str
    manifests: tuple[str, ...]
    exts: tuple[str, ...]
    build_manifest: str = ""            # file the LLM may need to repair when diagnostics are unmapped
    description: str = ""
    entry_hints: tuple[str, ...] = ()
    repair_hint: str = ""


@dataclass
class BuildResult:
    ok: bool
    output: str
    toolchain: str
    steps: list[str] = field(default_factory=list)
    skipped_reason: str = ""


# --------------------------------------------------------------------------- #
# Registry
# --------------------------------------------------------------------------- #
TOOLCHAINS: dict[str, Toolchain] = {
    "make": Toolchain(
        "make", "c/c++", ("Makefile", "makefile", "GNUmakefile"),
        (".c", ".h", ".cpp", ".hpp", ".cc", ".cxx", ".hh"), "Makefile",
        "GNU make / mingw32-make", ("main.c", "main.cpp"),
        "Windows-safe Makefile rules only: no 'mkdir -p', 'rm -rf', 'cp'; use $(call MKDIR_P,dir). "
        "Treat -Werror warnings as errors: fix buffer sizes, signed/unsigned and unused values.",
    ),
    "cmake": Toolchain(
        "cmake", "c/c++", ("CMakeLists.txt",), (".c", ".h", ".cpp", ".hpp", ".cc", ".cxx", ".hh"),
        "CMakeLists.txt", "CMake (+Ninja/Make/MSVC)", ("main.c", "main.cpp"),
        "CMakeLists.txt must be cross-platform; no shell commands. Keep target and source lists in sync.",
    ),
    "python": Toolchain(
        "python", "python", ("pyproject.toml", "setup.py", "setup.cfg", "requirements.txt"), (".py",),
        "pyproject.toml", "python compileall + pytest/mypy/ruff when available", ("__main__.py", "main.py", "app.py"),
        "Fix syntax, imports (use package-relative imports consistently) and failing assertions.",
    ),
    "node": Toolchain(
        "node", "typescript/javascript", ("package.json",), (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".json"),
        "package.json", "npm/tsc/eslint", ("index.ts", "index.js", "main.ts", "main.js", "app.ts"),
        "Keep tsconfig.json, package.json scripts and import paths (with extensions if ESM) consistent.",
    ),
    "rust": Toolchain(
        "rust", "rust", ("Cargo.toml",), (".rs",), "Cargo.toml", "cargo check/test", ("main.rs", "lib.rs"),
        "Keep mod declarations, pub visibility and Cargo.toml dependencies consistent.",
    ),
    "go": Toolchain(
        "go", "go", ("go.mod",), (".go",), "go.mod", "go build/vet/test", ("main.go",),
        "Keep package names consistent per directory; remove unused imports/variables.",
    ),
    "maven": Toolchain(
        "maven", "java", ("pom.xml",), (".java", ".kt"), "pom.xml", "Maven", ("Main.java", "App.java"),
        "Package declarations must match directory layout (src/main/java/...).",
    ),
    "gradle": Toolchain(
        "gradle", "java/kotlin", ("build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts"),
        (".java", ".kt"), "build.gradle", "Gradle", ("Main.java", "Main.kt", "App.java"),
        "Package declarations must match directory layout.",
    ),
    "dotnet": Toolchain(
        "dotnet", "c#/.net", ("*.csproj", "*.sln", "*.fsproj", "*.vbproj"), (".cs", ".fs", ".vb"),
        "", ".NET SDK", ("Program.cs",),
        "Keep namespaces, using directives and csproj TargetFramework consistent.",
    ),
    "javac": Toolchain(
        "javac", "java", (), (".java",), "", "plain javac", ("Main.java",),
        "Package declarations must match directory layout.",
    ),
    "script": Toolchain(
        "script", "shell/sql/config", (), (".sh", ".bash", ".sql", ".toml", ".json", ".yaml", ".yml", ".ps1"),
        "", "in-process syntax checks for shell/sql/json/toml/yaml", (),
        "Fix syntax only; keep file semantics.",
    ),
}

LANGUAGE_ALIASES = {
    "c": "make", "c11": "make", "c++": "make", "cpp": "make", "cxx": "make", "make": "make", "makefile": "make",
    "cmake": "cmake",
    "python": "python", "py": "python",
    "ts": "node", "typescript": "node", "js": "node", "javascript": "node", "node": "node", "nodejs": "node",
    "rust": "rust", "rs": "rust", "cargo": "rust",
    "go": "go", "golang": "go",
    "java": "maven", "maven": "maven", "mvn": "maven", "gradle": "gradle", "kotlin": "gradle",
    "c#": "dotnet", "csharp": "dotnet", "dotnet": "dotnet", ".net": "dotnet", "fsharp": "dotnet",
    "javac": "javac",
    "sql": "script", "shell": "script", "bash": "script", "sh": "script", "config": "script", "script": "script",
}

_GOAL_KEYWORDS = (
    ("rust", r"\brust\b|\bcargo\b"),
    ("go", r"\bgolang\b|\bgo (?:module|service|program|cli)\b|\bgo1\.\d+"),
    ("node", r"\btypescript\b|\bnode\.?js\b|\bjavascript\b|\bnpm\b|\breact\b|\bvite\b|\bdeno\b"),
    ("dotnet", r"\bc#|\bcsharp\b|\.net\b|\bdotnet\b"),
    ("gradle", r"\bgradle\b|\bkotlin\b"),
    ("maven", r"\bjava\b|\bmaven\b|\bspring\b"),
    ("python", r"\bpython\b|\bfastapi\b|\bflask\b|\bdjango\b|\bpytest\b"),
    ("cmake", r"\bcmake\b"),
    ("make", r"\bc11\b|\bc99\b|\bc17\b|\bc\+\+|\bmingw|\bmakefile\b|\bgcc\b|\bembedded\b|\bC (?:library|program|project)\b"),
    ("script", r"\bsql\b|\bbash\b|\bshell script\b"),
)


def resolve_toolchain_name(language: str | None) -> str | None:
    if not language:
        return None
    key = language.strip().lower()
    if key in TOOLCHAINS:
        return key
    return LANGUAGE_ALIASES.get(key)


def guess_toolchain_from_goal(goal: str) -> str | None:
    low = goal or ""
    for name, pat in _GOAL_KEYWORDS:
        if re.search(pat, low, flags=re.IGNORECASE):
            return name
    return None


def _has_manifest(root: str, pattern: str) -> bool:
    if "*" in pattern:
        try:
            return any(_fnmatch(f, pattern) for f in os.listdir(root))
        except OSError:
            return False
    return os.path.isfile(os.path.join(root, pattern))


def _fnmatch(name: str, pat: str) -> bool:
    import fnmatch
    return fnmatch.fnmatch(name.lower(), pat.lower())


def iter_project_files(root: str):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in IGNORED_DIRS and not d.startswith(".")]
        for fn in filenames:
            full = os.path.join(dirpath, fn)
            yield os.path.relpath(full, root).replace("\\", "/")


def detect_toolchain(root: str, override: str | None = None, goal: str = "") -> str:
    """Returns a key of TOOLCHAINS. Priority: explicit override > manifest > file extensions > goal text."""
    name = resolve_toolchain_name(override)
    if name:
        return name
    # manifest priority; package.json/Cargo/go.mod/pom beat generic Makefile only if no CMake/Makefile at root
    order = ("cmake", "make", "rust", "go", "maven", "gradle", "dotnet", "node", "python")
    manifest_hits = [n for n in order if any(_has_manifest(root, m) for m in TOOLCHAINS[n].manifests)]
    if manifest_hits:
        # A Makefile inside a node/python project is usually a convenience wrapper: prefer the language
        # manifest when the source files clearly belong to that language.
        counts = _ext_counts(root)
        if "make" in manifest_hits and len(manifest_hits) > 1:
            others = [n for n in manifest_hits if n != "make"]
            c_count = sum(counts.get(e, 0) for e in TOOLCHAINS["make"].exts)
            o_count = max(sum(counts.get(e, 0) for e in TOOLCHAINS[n].exts) for n in others)
            if o_count > c_count:
                return max(others, key=lambda n: sum(counts.get(e, 0) for e in TOOLCHAINS[n].exts))
        return manifest_hits[0]
    counts = _ext_counts(root)
    ext_map = (
        ("rust", (".rs",)), ("go", (".go",)), ("dotnet", (".cs",)), ("javac", (".java",)),
        ("node", (".ts", ".tsx", ".js", ".jsx", ".mjs")), ("python", (".py",)),
        ("make", (".c", ".cpp", ".cc", ".cxx")),
    )
    best, best_n = None, 0
    for n, exts in ext_map:
        c = sum(counts.get(e, 0) for e in exts)
        if c > best_n:
            best, best_n = n, c
    if best:
        return best
    guess = guess_toolchain_from_goal(goal)
    if guess:
        return guess
    if any(counts.get(e, 0) for e in TOOLCHAINS["script"].exts):
        return "script"
    return "make"


def _ext_counts(root: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for rel in iter_project_files(root):
        ext = os.path.splitext(rel)[1].lower()
        counts[ext] = counts.get(ext, 0) + 1
    return counts


def toolchain_banner(root: str, name: str, build_cmd: str = "") -> str:
    tc = TOOLCHAINS[name]
    cmd = build_cmd or " && ".join(" ".join(s) for s in default_steps(root, name)) or "(in-process checks)"
    return f"{tc.name} [{tc.language}] -> {cmd}"


# --------------------------------------------------------------------------- #
# Build steps
# --------------------------------------------------------------------------- #
def which(cmd: str) -> str | None:
    return shutil.which(cmd)


def _py() -> str:
    return sys.executable or ("python" if IS_WINDOWS else "python3")


def default_steps(root: str, name: str) -> list[list[str]]:
    """Returns argv lists run in order inside `root`. Empty list = in-process check only."""
    if name == "make":
        mk = which("mingw32-make") or which("make") or which("gmake")
        if mk and any(_has_manifest(root, m) for m in TOOLCHAINS["make"].manifests):
            return [[os.path.basename(mk) if IS_WINDOWS else mk]]
        return [["__syntax_c__"]]
    if name == "cmake":
        cm = which("cmake")
        if not cm:
            return []
        gen = ["cmake", "-S", ".", "-B", "build"]
        if IS_WINDOWS and which("ninja"):
            gen += ["-G", "Ninja"]
        elif IS_WINDOWS and which("mingw32-make"):
            gen += ["-G", "MinGW Makefiles"]
        return [gen, ["cmake", "--build", "build"]]
    if name == "python":
        steps = [[_py(), "-m", "compileall", "-q", "-x", r"[\\/](\.venv|venv|node_modules|build|dist)[\\/]", "."]]
        has_tests = any(re.match(r"(?:.*/)?(?:test_.*|.*_test)\.py$", r) or r.startswith("tests/")
                        for r in iter_project_files(root))
        if has_tests and _py_has_module("pytest"):
            steps.append([_py(), "-m", "pytest", "-x", "-q", "--tb=short", "--no-header", "-p", "no:cacheprovider"])
        elif has_tests:
            steps.append([_py(), "-m", "unittest", "discover", "-s", "tests", "-q"] if os.path.isdir(os.path.join(root, "tests"))
                         else [_py(), "-m", "unittest", "discover", "-q"])
        return steps
    if name == "node":
        steps: list[list[str]] = []
        npm = "npm.cmd" if IS_WINDOWS else "npm"
        npx = "npx.cmd" if IS_WINDOWS else "npx"
        pkg = _read_json(os.path.join(root, "package.json"))
        if pkg and not os.path.isdir(os.path.join(root, "node_modules")) and (pkg.get("dependencies") or pkg.get("devDependencies")):
            steps.append([npm, "install", "--no-audit", "--no-fund", "--loglevel=error"])
        scripts = (pkg or {}).get("scripts", {}) if isinstance(pkg, dict) else {}
        if os.path.isfile(os.path.join(root, "tsconfig.json")):
            local_tsc = os.path.join(root, "node_modules", ".bin", "tsc.cmd" if IS_WINDOWS else "tsc")
            tsc = local_tsc if os.path.isfile(local_tsc) else (which("tsc") or None)
            steps.append([tsc, "--noEmit", "--pretty", "false"] if tsc else [npx, "--yes", "tsc", "--noEmit", "--pretty", "false"])
        elif "build" in scripts:
            steps.append([npm, "run", "build", "--silent"])
        else:
            steps.append(["__node_check__"])
        if "test" in scripts and "no test specified" not in scripts["test"]:
            steps.append([npm, "test", "--silent"])
        return steps
    if name == "rust":
        return [["cargo", "check", "--all-targets", "--color", "never"], ["cargo", "test", "--color", "never"]] if which("cargo") else []
    if name == "go":
        return [["go", "build", "./..."], ["go", "vet", "./..."], ["go", "test", "./..."]] if which("go") else []
    if name == "maven":
        return [["mvn", "-q", "-B", "-DskipTests=false", "test"]] if which("mvn") else []
    if name == "gradle":
        wrapper = "gradlew.bat" if IS_WINDOWS else "./gradlew"
        if os.path.isfile(os.path.join(root, os.path.basename(wrapper))):
            return [[wrapper, "build", "--console=plain", "-q"]]
        return [["gradle", "build", "--console=plain", "-q"]] if which("gradle") else []
    if name == "dotnet":
        return [["dotnet", "build", "--nologo", "-v", "q", "-clp:NoSummary"]] if which("dotnet") else []
    if name == "javac":
        return [["__javac__"]] if which("javac") else []
    return [["__script_check__"]]


def _py_has_module(mod: str) -> bool:
    try:
        r = subprocess.run([_py(), "-c", f"import {mod}"], capture_output=True, timeout=20)
        return r.returncode == 0
    except Exception:
        return False


def _read_json(path: str):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _run(argv_or_cmd, root: str, shell: bool = False, timeout: int = BUILD_TIMEOUT_SEC) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            argv_or_cmd, cwd=root, capture_output=True, text=True, timeout=timeout, shell=shell,
            encoding="utf-8", errors="replace",
        )
        return proc.returncode, (proc.stdout or "") + ("\n" if proc.stdout and proc.stderr else "") + (proc.stderr or "")
    except subprocess.TimeoutExpired as e:
        out = (e.stdout or b"")
        out = out.decode("utf-8", "replace") if isinstance(out, bytes) else (out or "")
        return 124, f"{out}\n[builder] step timed out after {timeout}s: {argv_or_cmd}"
    except FileNotFoundError as e:
        return 127, f"[builder] command not found: {e}"
    except Exception as e:  # pragma: no cover
        return 1, f"[builder] failed to run {argv_or_cmd}: {e}"


def run_build(root: str, name: str, build_cmd: str = "") -> BuildResult:
    """Runs the toolchain's check/build steps. `build_cmd` (if set) replaces them (shell string)."""
    root = os.path.abspath(root)
    if build_cmd.strip():
        rc, out = _run(build_cmd, root, shell=True)
        return BuildResult(rc == 0, out.strip() or ("Build succeeded." if rc == 0 else f"Exit {rc}"), name, [build_cmd])

    steps = default_steps(root, name)
    if not steps:
        need = {"rust": "cargo", "go": "go", "maven": "mvn", "gradle": "gradle", "dotnet": "dotnet",
                "cmake": "cmake", "javac": "javac"}.get(name, "toolchain")
        return BuildResult(True, f"'{need}' not found in PATH; build skipped (install it or pass --build-cmd).",
                           name, [], skipped_reason=f"{need} missing")
    outputs, ran = [], []
    for step in steps:
        label = " ".join(str(s) for s in step)
        ran.append(label)
        marker = step[0]
        if marker == "__syntax_c__":
            ok, out = _c_syntax_check(root)
        elif marker == "__node_check__":
            ok, out = _node_check(root)
        elif marker == "__javac__":
            ok, out = _javac_all(root)
        elif marker == "__script_check__":
            ok, out = script_check(root)
        else:
            rc, out = _run(step, root)
            ok = rc == 0
            if name == "go" and step[:2] == ["go", "test"] and "no test files" in out and rc == 0:
                ok = True
        outputs.append(f"$ {label}\n{out.strip()}")
        if not ok:
            return BuildResult(False, "\n".join(outputs), name, ran)
    return BuildResult(True, "\n".join(outputs) or "Build succeeded.", name, ran)


def _c_syntax_check(root: str) -> tuple[bool, str]:
    srcs = [r for r in iter_project_files(root) if r.endswith((".c", ".cpp", ".cc", ".cxx"))]
    if not srcs:
        return True, "No C/C++ sources found."
    cc = which("gcc") or which("clang") or which("cc")
    if not cc:
        return False, "No gcc/clang/make found in PATH for syntax check."
    out_all, ok_all = [], True
    for s in srcs[:60]:
        cmd = [cc, "-fsyntax-only", "-Wall", "-Wextra", f"-I{os.path.join(root, 'include')}", f"-I{root}", s]
        if s.endswith((".cpp", ".cc", ".cxx")):
            cmd.insert(1, "-std=c++17")
        rc, out = _run(cmd, root, timeout=60)
        if rc != 0:
            ok_all = False
            out_all.append(out.strip())
    return ok_all, "\n".join(out_all) or "Syntax OK."


def _node_check(root: str) -> tuple[bool, str]:
    node = which("node")
    files = [r for r in iter_project_files(root) if r.endswith((".js", ".mjs", ".cjs"))]
    if not node or not files:
        return True, "No JS files / node missing; skipped."
    outs, ok_all = [], True
    for f in files[:80]:
        rc, out = _run([node, "--check", f], root, timeout=30)
        if rc != 0:
            ok_all = False
            outs.append(out.strip())
    return ok_all, "\n".join(outs) or "node --check OK."


def _javac_all(root: str) -> tuple[bool, str]:
    files = [r for r in iter_project_files(root) if r.endswith(".java")]
    if not files:
        return True, "No Java files."
    outdir = os.path.join(root, "build", "classes")
    os.makedirs(outdir, exist_ok=True)
    rc, out = _run(["javac", "-Xlint:all", "-d", outdir, *files], root)
    return rc == 0, out.strip()


def script_check(root: str) -> tuple[bool, str]:
    """In-process syntax checks for shell, SQL, JSON, TOML and YAML."""
    problems: list[str] = []
    checked = 0
    for rel in iter_project_files(root):
        ext = os.path.splitext(rel)[1].lower()
        full = os.path.join(root, rel)
        try:
            text = open(full, "r", encoding="utf-8", errors="replace").read()
        except OSError:
            continue
        if ext == ".json":
            checked += 1
            try:
                json.loads(text)
            except json.JSONDecodeError as e:
                problems.append(f"{rel}:{e.lineno}:{e.colno}: error: {e.msg}")
        elif ext == ".toml":
            checked += 1
            try:
                import tomllib
                tomllib.loads(text)
            except Exception as e:
                m = re.search(r"line (\d+), column (\d+)", str(e))
                problems.append(f"{rel}:{m.group(1) if m else 1}:{m.group(2) if m else 1}: error: {e}")
        elif ext in (".yaml", ".yml"):
            try:
                import yaml  # type: ignore
            except ImportError:
                continue
            checked += 1
            try:
                list(yaml.safe_load_all(text))
            except Exception as e:
                mark = getattr(e, "problem_mark", None)
                problems.append(f"{rel}:{(mark.line + 1) if mark else 1}:{(mark.column + 1) if mark else 1}: error: {e}")
        elif ext == ".sql":
            checked += 1
            import sqlite3
            con = sqlite3.connect(":memory:")
            try:
                con.executescript(text)
            except sqlite3.Error as e:
                problems.append(f"{rel}:1:1: error: {e} (sqlite dialect check; ignore if dialect-specific)")
            finally:
                con.close()
        elif ext in (".sh", ".bash"):
            bash = which("bash")
            if bash:
                checked += 1
                rc, out = _run([bash, "-n", rel], root, timeout=20)
                if rc != 0:
                    problems.append(out.strip())
    if problems:
        return False, "\n".join(problems)
    return True, f"Script/config check OK ({checked} files)."


# --------------------------------------------------------------------------- #
# Diagnostics parsing
# --------------------------------------------------------------------------- #
_SEV = r"(?P<sev>fatal error|error|warning|note|info|hint)"
_PATH = r"(?P<file>(?:[A-Za-z]:)?[^\s:()\[\]\"'<>|*?]+?\.[A-Za-z0-9_+]{1,8})"

RE_GNU = re.compile(rf"^\s*{_PATH}:(?P<line>\d+)(?::(?P<col>\d+))?:\s*(?:{_SEV}\s*:\s*)?(?P<msg>.*)$", re.I)
RE_MSVC = re.compile(rf"^\s*{_PATH}\((?P<line>\d+)(?:,\s*(?P<col>\d+))?\)\s*:\s*{_SEV}\s*(?P<code>[A-Z]{{1,4}}\d+)?\s*:?\s*(?P<msg>.*)$", re.I)
RE_RUST_HDR = re.compile(r"^(?P<sev>error|warning)(?:\[(?P<code>[A-Z]\d+)\])?:\s*(?P<msg>.+)$")
RE_RUST_LOC = re.compile(rf"^\s*-->\s*{_PATH}:(?P<line>\d+):(?P<col>\d+)")
RE_PY_FRAME = re.compile(r'^\s*(?:\*\*\*\s+)?File "(?P<file>[^"]+)", line (?P<line>\d+)')
RE_PYTEST_FAIL = re.compile(r"^(?:FAILED|ERROR)\s+(?P<file>[^\s:]+\.py)(?:::\S+)?(?:\s+-\s+(?P<msg>.*))?$")
RE_NODE_SYNTAX = re.compile(r"^(?P<file>(?:[A-Za-z]:)?[^\s:]+\.(?:[cm]?[jt]sx?)):(?P<line>\d+)\s*$")
RE_JS_STACK = re.compile(r"\bat\s+(?:\S+\s+\()?(?P<file>(?:[A-Za-z]:)?[^():\s]+\.(?:[cm]?[jt]sx?)):(?P<line>\d+):(?P<col>\d+)")
RE_ESLINT_FILE = re.compile(r"^(?P<file>(?:[A-Za-z]:)?[^\s].*\.(?:[cm]?[jt]sx?|vue|svelte))\s*$")
RE_ESLINT_ROW = re.compile(r"^\s+(?P<line>\d+):(?P<col>\d+)\s+(?P<sev>error|warning)\s+(?P<msg>.+?)(?:\s{2,}\S+)?$")
RE_MAVEN = re.compile(r"^\[(?P<sev>ERROR|WARNING)\]\s+(?P<file>(?:[A-Za-z]:)?[^\s:\[\]]+\.(?:java|kt)):\[(?P<line>\d+)(?:,(?P<col>\d+))?\]\s*(?P<msg>.*)$")
RE_KOTLIN = re.compile(r"^(?P<sev>[ew]):\s*(?:file:///)?(?P<file>[^\s]+\.kt):?\s*\(?(?P<line>\d+)(?:,\s*(?P<col>\d+))?\)?:?\s*(?P<msg>.*)$")
RE_MAKE_FAIL = re.compile(r"\[(?P<file>(?:[^\s\]:]*[Mm]akefile|[^\s\]:]*\.mk)):(?P<line>\d+):\s*(?P<target>[^\]]*)\]\s*Error\s*(?P<rc>\d+)")
RE_MAKE_SYNTAX = re.compile(r"^(?P<file>(?:[^\s:]*[Mm]akefile|[^\s:]*\.mk)):(?P<line>\d+):\s*(?P<msg>.+)$")
RE_MAKE_NORULE = re.compile(r"No rule to make target ['`\"](?P<tgt>[^'`\"]+)['`\"](?:,? needed by ['`\"](?P<by>[^'`\"]+)['`\"])?")
RE_CMAKE = re.compile(r"^CMake (?P<sev>Error|Warning)(?: \(dev\))? at (?P<file>[^\s:]+):(?P<line>\d+)[^:]*:\s*(?P<msg>.*)$")
RE_NINJA_OBJ = re.compile(r"FAILED: (?:\S*/)?CMakeFiles/\S+/(?P<obj>\S+?)\.(?:o|obj)\b")
RE_LD_UNDEF = re.compile(r"undefined reference to [`'\"]?(?P<sym>[\w$@.]+)")
RE_OBJ_FALLBACK = re.compile(r"(?:build|obj|out)/(?:[\w.-]+/)*(?P<stem>[\w.-]+?)\.o\b")


def _normalize_path(raw: str, root: str, _index: dict | None = None) -> str:
    """Maps a diagnostic path onto a project-relative path ('' if outside project / non-existent)."""
    raw = raw.strip().strip("'\"").replace("\\", "/")
    if raw.startswith("file:///"):
        raw = raw[8:] if re.match(r"file:///[A-Za-z]:", raw) else raw[7:]
    root_n = os.path.abspath(root).replace("\\", "/").rstrip("/")
    cands = []
    if os.path.isabs(raw) or re.match(r"^[A-Za-z]:/", raw):
        absn = os.path.normpath(raw).replace("\\", "/")
        if absn.lower().startswith(root_n.lower() + "/"):
            cands.append(absn[len(root_n) + 1:])
        else:
            parts = absn.split("/")
            # build-dir copies or relocated trees: try suffix match later
            cands.append("")
    else:
        rel = os.path.normpath(raw).replace("\\", "/")
        cands.append(rel.lstrip("./") if rel.startswith("./") else rel)
    for c in cands:
        if c and os.path.isfile(os.path.join(root, c)) and not any(p in IGNORED_DIRS for p in c.split("/")[:-1]):
            return c
    # suffix / basename fallback (gradle, go "./x.go", docker-style paths)
    base = os.path.basename(raw)
    if _index is None:
        _index = build_file_index(root)
    hits = _index.get(base, [])
    if len(hits) == 1:
        return hits[0]
    if len(hits) > 1:
        tail = raw.lstrip("./")
        for h in hits:
            if h.endswith(tail) or tail.endswith(h):
                return h
    return ""


def build_file_index(root: str) -> dict[str, list[str]]:
    idx: dict[str, list[str]] = {}
    for rel in iter_project_files(root):
        idx.setdefault(os.path.basename(rel), []).append(rel)
    return idx


def parse_diagnostics(output: str, root: str) -> list[Diagnostic]:
    """Parses toolchain output of any supported ecosystem into project-mapped Diagnostics."""
    lines = (output or "").splitlines()
    idx = build_file_index(root)
    diags: list[Diagnostic] = []

    def ctx(i: int, before: int = 1, after: int = 6) -> str:
        return "\n".join(lines[max(0, i - before): min(len(lines), i + after)])

    def add(fraw: str, line: int, col: int, sev: str, msg: str, i: int) -> None:
        rel = _normalize_path(fraw, root, idx) if fraw else ""
        diags.append(Diagnostic(rel, line, col, (sev or "error").lower().replace("fatal ", ""), msg.strip(), ctx(i)))

    last_rust: tuple[str, str] | None = None
    eslint_file = ""
    py_tb_start = -1
    for i, raw in enumerate(lines):
        s = raw.rstrip()
        st = s.strip()
        if not st:
            continue

        # ---- make / ninja / cmake -------------------------------------------------
        m = RE_MAKE_FAIL.search(st)
        if m:
            add(m.group("file"), int(m.group("line")), 0, "error", f"make recipe failed for target '{m.group('target')}' (exit {m.group('rc')})", i)
            continue
        m = RE_MAKE_SYNTAX.match(st)
        if m and "***" in m.group("msg"):
            add(m.group("file"), int(m.group("line")), 0, "error", m.group("msg"), i)
            continue
        m = RE_MAKE_NORULE.search(st)
        if m:
            for cand in (m.group("by"), m.group("tgt")):
                if cand:
                    add(cand, 0, 0, "error", f"No rule to make target '{m.group('tgt')}'" + (f" needed by '{m.group('by')}'" if m.group('by') else ""), i)
            continue
        m = RE_CMAKE.match(st)
        if m:
            add(m.group("file"), int(m.group("line")), 0, m.group("sev"), m.group("msg"), i)
            continue

        # ---- rustc -----------------------------------------------------------------
        m = RE_RUST_HDR.match(st)
        if m and not st.startswith(("error: could not compile", "error: aborting", "warning: unused manifest")):
            last_rust = (m.group("sev"), (m.group("code") + ": " if m.group("code") else "") + m.group("msg"))
            continue
        m = RE_RUST_LOC.match(s)
        if m and last_rust:
            add(m.group("file"), int(m.group("line")), int(m.group("col")), last_rust[0], last_rust[1], i)
            last_rust = None
            continue

        # ---- python traceback / pytest --------------------------------------------
        m = RE_PY_FRAME.match(s)
        if m:
            rel = _normalize_path(m.group("file"), root, idx)
            if rel:
                # keep the deepest in-project frame; message resolved below
                end = i + 1
                while end < len(lines) and (lines[end].startswith(" ") or RE_PY_FRAME.match(lines[end])):
                    end += 1
                msg = lines[end].strip() if end < len(lines) else "Python error"
                if "SyntaxError" in msg or "IndentationError" in msg or "TabError" in msg:
                    msg = msg  # keep
                diags.append(Diagnostic(rel, int(m.group("line")), 0, "error", msg, ctx(i, 1, 8)))
            continue
        m = RE_PYTEST_FAIL.match(st)
        if m:
            add(m.group("file"), 0, 0, "error", m.group("msg") or "test failed", i)
            continue

        # ---- eslint stylish --------------------------------------------------------
        if RE_ESLINT_FILE.match(st) and ":" not in st.replace("C:", ""):
            eslint_file = st
            continue
        m = RE_ESLINT_ROW.match(s)
        if m and eslint_file:
            add(eslint_file, int(m.group("line")), int(m.group("col")), m.group("sev"), m.group("msg"), i)
            continue

        # ---- maven / kotlin --------------------------------------------------------
        m = RE_MAVEN.match(st)
        if m:
            add(m.group("file"), int(m.group("line")), int(m.group("col") or 0), m.group("sev"), m.group("msg"), i)
            continue
        m = RE_KOTLIN.match(st)
        if m:
            add(m.group("file"), int(m.group("line")), int(m.group("col") or 0), "error" if m.group("sev") == "e" else "warning", m.group("msg"), i)
            continue

        # ---- Node --check / JS stack trace ----------------------------------------
        m = RE_NODE_SYNTAX.match(st)
        if m:
            rel = _normalize_path(m.group("file"), root, idx)
            if rel:
                msg = ""
                for j in range(i + 1, min(len(lines), i + 6)):
                    cand = lines[j].strip()
                    if "Error:" in cand:
                        msg = cand
                        break
                diags.append(Diagnostic(rel, int(m.group("line")), 0, "error", msg or "JavaScript syntax error", ctx(i, 0, 6)))
                continue
        m = RE_JS_STACK.search(st)
        if m:
            rel = _normalize_path(m.group("file"), root, idx)
            if rel:
                diags.append(Diagnostic(rel, int(m.group("line")), int(m.group("col")), "error", st[:200], ctx(i, 2, 4)))
                continue

        # ---- MSVC / tsc / dotnet  path(line,col): error CODE: msg ------------------
        m = RE_MSVC.match(st)
        if m:
            add(m.group("file"), int(m.group("line")), int(m.group("col") or 0), m.group("sev"),
                ((m.group("code") + ": ") if m.group("code") else "") + m.group("msg"), i)
            continue

        # ---- GNU style (gcc/clang/go/javac/mypy/ruff/tsc --pretty false variants) --
        m = RE_GNU.match(st)
        if m and not st.startswith(("http:", "https:", "[ERROR] http")):
            sev = (m.group("sev") or "").lower()
            msg = m.group("msg")
            if not sev and not msg:
                continue
            if sev == "note":
                if diags and diags[-1].file:
                    diags[-1].raw += "\n" + st
                continue
            if not sev:
                low = msg.lower()
                if "undefined reference" in low or "multiple definition" in low:
                    sev = "error"
                elif re.match(r"^\s*(in\s+\w+|assert|\w+Error|E\d{3}|[A-Z]\d{3,4}\b)", msg):
                    sev = "error"
                elif not re.search(r"[A-Za-z]", msg):
                    continue
                else:
                    sev = "error"
            add(m.group("file"), int(m.group("line")), int(m.group("col") or 0), sev, msg, i)
            continue

    # linker / ninja failures: map object/source names even when Makefile recipe failed is also present
    link_fail = re.search(r"undefined reference|multiple definition|ld returned|collect2: error|linker command failed", output or "")
    if link_fail or not any(d.file for d in diags):
        for i, raw in enumerate(lines):
            if link_fail or "error" in raw.lower() or "undefined" in raw.lower() or "multiple definition" in raw.lower():
                mapped_line = False
                for m in RE_OBJ_FALLBACK.finditer(raw):
                    for src in _guess_sources(root, m.group("stem"), idx):
                        diags.append(Diagnostic(src, 0, 0, "error", raw.strip()[:200], ctx(i, 1, 4)))
                        mapped_line = True
                if not mapped_line and link_fail:
                    for m in re.finditer(r"\b(?P<fn>[\w.-]+\.(?:c|cpp|cc|cxx))\b", raw):
                        rel = _normalize_path(m.group("fn"), root, idx)
                        if rel:
                            diags.append(Diagnostic(rel, 0, 0, "error", raw.strip()[:200], ctx(i, 1, 4)))
        for m in RE_NINJA_OBJ.finditer(output or ""):
            for src in _guess_sources(root, m.group("obj").split(".")[0], idx):
                diags.append(Diagnostic(src, 0, 0, "error", "compile step failed", (output or "")[-1500:]))

    # Cargo.toml / go.mod manifest errors without file:line
    if not any(d.file for d in diags):
        for mf in ("Cargo.toml", "go.mod", "package.json", "pyproject.toml", "pom.xml"):
            if mf in (output or "") and os.path.isfile(os.path.join(root, mf)):
                diags.append(Diagnostic(mf, 0, 0, "error", (output or "").strip()[-400:], (output or "")[-1200:]))
                break

    # de-duplicate
    seen, out = set(), []
    for d in diags:
        key = (d.file, d.line, d.col, d.severity, d.message[:120])
        if key not in seen:
            seen.add(key)
            out.append(d)
    return out


def _guess_sources(root: str, stem: str, idx: dict[str, list[str]]) -> list[str]:
    res = []
    for ext in (".c", ".cpp", ".cc", ".cxx", ".rs", ".go", ".java", ".cs"):
        res.extend(idx.get(stem + ext, [])[:1])
    return res[:2]


def group_diagnostics(diags: list[Diagnostic], toolchain: str, root: str, raw_output: str,
                      max_chars: int = 3500) -> dict[str, list[str]]:
    """File -> diagnostic text blocks (errors first). Unmapped failures fall back to the build manifest."""
    grouped: dict[str, list[str]] = {}
    ordered = sorted(diags, key=lambda d: (d.severity != "error", d.file, d.line))
    for d in ordered:
        if not d.file:
            continue
        loc = f"{d.file}:{d.line}:{d.col}" if d.line else d.file
        text = f"{loc}: {d.severity}: {d.message}"
        if d.raw and len(grouped.get(d.file, [])) < 3:
            text += "\n" + d.raw
        grouped.setdefault(d.file, []).append(text)
    if not grouped:
        mf = find_build_manifest(root, toolchain)
        if mf:
            grouped[mf] = [raw_output[-max_chars:]]
    return grouped


def find_build_manifest(root: str, toolchain: str) -> str:
    tc = TOOLCHAINS.get(toolchain)
    if not tc:
        return ""
    for m in tc.manifests:
        if "*" in m:
            try:
                for f in sorted(os.listdir(root)):
                    if _fnmatch(f, m):
                        return f
            except OSError:
                pass
        elif os.path.isfile(os.path.join(root, m)):
            return m
    return tc.build_manifest if tc.build_manifest and os.path.isfile(os.path.join(root, tc.build_manifest)) else ""


REPAIR_HINTS: tuple[tuple[str, str], ...] = (
    (r"array-bounds|outside array bounds|stringop-overflow",
     "Buffer is smaller than the offsets used. Check every put_/get_ helper: compute offsets from named size "
     "constants (e.g. HEADER_SIZE) and make the local buffer at least as large as the highest offset + width."),
    (r"A subdirectory or file -p already exists|mkdir -p|rm -rf|cp -r",
     "Makefile runs under cmd.exe with mingw32-make. Never use POSIX 'mkdir -p'/'rm -rf'; use $(call MKDIR_P,dir)/"
     "$(call RM_RF,dir) helpers that branch on Windows_NT + SHELL."),
    (r"multiple definition of",
     "Duplicate symbol across two .c/.cpp files! Check BUILD_CONTRACT.md to see which module owns the symbol, "
     "keep the single definition there, and remove the duplicate definition from the other .c/.cpp file."),
    (r"undefined reference to",
     "Linker error: a declared function is not defined, or a source file is missing from the Makefile/CMake source list."),
    (r"implicit declaration of function",
     "Add the missing #include or declare the function in the proper header."),
    (r"ModuleNotFoundError|ImportError|No module named",
     "Fix the import path to match the real package layout; add __init__.py where needed."),
    (r"TS2307|Cannot find module",
     "Fix relative import path/extension or add the dependency to package.json."),
    (r"imported and not used|declared and not used|unused import",
     "Remove the unused import/variable (compiler treats it as an error)."),
    (r"E0432|E0433|unresolved import",
     "Fix `mod`/`use` paths and Cargo.toml dependencies."),
    (r"package .* does not exist|cannot find symbol",
     "Check package declaration vs directory, imports and symbol spelling."),
)


def repair_hints_for(text: str) -> str:
    hints = [h for pat, h in REPAIR_HINTS if re.search(pat, text or "", re.I)]
    return "\n".join(f"- {h}" for h in hints[:4])


# --------------------------------------------------------------------------- #
# Deterministic autofixes (no LLM)
# --------------------------------------------------------------------------- #
MAKE_HELPER_BLOCK = """\
# --- portable shell helpers (generated by Extensa builder) ---
ifeq ($(OS),Windows_NT)
  _EXT_SHELL_BASE := $(basename $(notdir $(SHELL)))
  ifneq ($(filter $(_EXT_SHELL_BASE),sh bash dash ksh zsh busybox ash),)
    _EXT_SHELL_IS_POSIX := 1
  else
    ifeq ($(shell echo %COMSPEC%),%COMSPEC%)
      _EXT_SHELL_IS_POSIX := 1
    endif
  endif
  ifeq ($(_EXT_SHELL_IS_POSIX),1)
    EXTENSA_WIN_CMD :=
  else
    EXTENSA_WIN_CMD := 1
  endif
else
  EXTENSA_WIN_CMD :=
endif
ifdef EXTENSA_WIN_CMD
  MKDIR_P = if not exist "$(subst /,\\,$(1))" mkdir "$(subst /,\\,$(1))"
  RM_RF   = if exist "$(subst /,\\,$(1))" rmdir /s /q "$(subst /,\\,$(1))"
  RM_F    = if exist "$(subst /,\\,$(1))" del /q "$(subst /,\\,$(1))"
else
  MKDIR_P = mkdir -p "$(1)"
  RM_RF   = rm -rf "$(1)"
  RM_F    = rm -f "$(1)"
endif
# --- end helpers ---
"""

_RE_MKDIR = re.compile(r"^(?P<lead>\t[@\-+]*\s*)mkdir\s+-p\s+(?P<args>.+?)\s*$")
_RE_RMRF = re.compile(r"^(?P<lead>\t[@\-+]*\s*)rm\s+-(?:rf|fr)\s+(?P<args>.+?)\s*$")
_RE_RMF = re.compile(r"^(?P<lead>\t[@\-+]*\s*)rm\s+-f\s+(?P<args>.+?)\s*$")


_OLD_HELPER_RE = re.compile(
    r"# --- portable shell helpers \(generated by Extensa builder\) ---.*?# --- end helpers ---\n?",
    re.S,
)
_RE_MKDIR_VAR = re.compile(r"^(\s*(?:MKDIR_P|MKDIR)\s*[:+?]?=\s*)mkdir\s+-p\b.*$")


def upgrade_make_helpers(text: str) -> tuple[str, bool]:
    """Replaces legacy findstring-sh helper block with the reliable Windows cmd.exe detection."""
    if "_EXT_SHELL_IS_POSIX" in text:
        return text, False
    m = _OLD_HELPER_RE.search(text)
    if not m:
        return text, False
    new = text[:m.start()] + MAKE_HELPER_BLOCK + text[m.end():]
    return new, new != text


def portabilize_makefile(text: str) -> tuple[str, bool]:
    """Rewrites POSIX-only recipe lines to portable helper calls. Returns (new_text, changed)."""
    out: list[str] = []
    changed = False
    for ln in text.splitlines():
        if _RE_MKDIR_VAR.match(ln) and "EXTENSA_WIN_CMD" not in text:
            # Skip rewriting if it's inside our own helper block; otherwise comment it out so helper wins
            out.append("# " + ln + "  # (replaced by portable MKDIR_P helper)")
            changed = True
            continue
        replaced = False
        for rx, helper in ((_RE_MKDIR, "MKDIR_P"), (_RE_RMRF, "RM_RF"), (_RE_RMF, "RM_F")):
            m = rx.match(ln)
            if not m:
                continue
            raw_args = m.group("args")
            if any(tok in raw_args for tok in ("&&", ";", "|", "||")):
                break  # complex chain: leave it to the LLM repair step
            try:
                args = [a for a in shlex.split(raw_args, posix=True) if a and not a.startswith("-")]
            except ValueError:
                break
            for a in args:
                out.append(f"{m.group('lead')}$(call {helper},{a})")
            replaced = changed = True
            break
        if not replaced:
            out.append(ln)
    new = "\n".join(out) + ("\n" if text.endswith("\n") else "")
    if changed and "EXTENSA_WIN_CMD" not in new:
        new = MAKE_HELPER_BLOCK + "\n" + new
    return new, changed


_MK_NOT_RECIPE = re.compile(r"^\s*(ifeq|ifneq|ifdef|ifndef|else|endif|include|-include|define|endef|export|override|vpath)\b|^\s*[\w.$()-]+\s*[:+?]?=")


def fix_makefile_tabs(text: str) -> tuple[str, bool]:
    """LLMs often indent recipes with spaces ('missing separator'). Converts them to TABs."""
    out, changed, in_rule = [], False, False
    for ln in text.splitlines():
        if ln.startswith("\t"):
            out.append(ln)
            continue
        m = re.match(r"^( {2,8})(\S.*)$", ln)
        if in_rule and m and not _MK_NOT_RECIPE.match(ln):
            out.append("\t" + m.group(2))
            changed = True
            continue
        if ln.strip() == "" or ln.lstrip().startswith("#"):
            out.append(ln)
            continue
        in_rule = bool(re.match(r"^[^\s#=][^=]*:(?!=)", ln)) or (in_rule and ln.endswith("\\"))
        out.append(ln)
    return "\n".join(out) + ("\n" if text.endswith("\n") else ""), changed


def deterministic_autofix(root: str, toolchain: str, output: str) -> list[str]:
    """Applies mechanical, language-aware fixes. Returns list of changed relative paths."""
    changed = []
    if toolchain == "make":
        for mf in ("Makefile", "makefile", "GNUmakefile"):
            p = os.path.join(root, mf)
            if os.path.isfile(p):
                with open(p, "r", encoding="utf-8", errors="replace") as fh:
                    txt = fh.read()
                new, did = portabilize_makefile(txt)
                new, did_upg = upgrade_make_helpers(new)
                did = did or did_upg
                if "missing separator" in (output or ""):
                    new, did2 = fix_makefile_tabs(new)
                    did = did or did2
                if did and new != txt:
                    with open(p, "w", encoding="utf-8", newline="\n") as f:
                        f.write(new)
                    changed.append(mf)
    return changed


# --------------------------------------------------------------------------- #
# Symbol / interface extraction
# --------------------------------------------------------------------------- #
def language_of(path: str) -> str:
    ext = os.path.splitext(path)[1].lower()
    base = os.path.basename(path).lower()
    if base in ("makefile", "gnumakefile") or ext == ".mk":
        return "make"
    return {
        ".c": "c", ".h": "c", ".cpp": "cpp", ".hpp": "cpp", ".cc": "cpp", ".cxx": "cpp", ".hh": "cpp",
        ".py": "python", ".pyi": "python",
        ".ts": "ts", ".tsx": "ts", ".js": "ts", ".jsx": "ts", ".mjs": "ts", ".cjs": "ts",
        ".rs": "rust", ".go": "go", ".java": "java", ".kt": "java", ".cs": "csharp",
        ".sql": "sql", ".sh": "shell", ".bash": "shell",
    }.get(ext, "")


_C_SIG = re.compile(
    r"^(typedef\b|struct\s+\w+\s*\{|enum\s+\w+\s*\{|union\s+\w+\s*\{|#define\s+\w+|extern\b|class\s+\w+|namespace\s+\w+|template\s*<|"
    r"(?:static\s+)?(?:inline\s+)?(?:const\s+)?[A-Za-z_][\w\s\*:<>,&]*\s+\**[A-Za-z_]\w*\s*\([^;{]*\)\s*(?:const\s*)?[;{]?$)"
)
_TS_SIG = re.compile(
    r"^(?:export\s+(?:default\s+)?)?(?:declare\s+)?(?:abstract\s+)?"
    r"(?:(?:async\s+)?function\*?\s+\w+|class\s+\w+|interface\s+\w+|type\s+\w+\s*(?:<[^=]*>)?\s*=|enum\s+\w+|"
    r"(?:const|let|var)\s+\w+\s*(?::[^=]+)?=\s*(?:async\s*)?(?:\([^)]*\)|\w+)\s*(?::[^=]+)?=>)"
)
_RUST_SIG = re.compile(r"^(?:pub(?:\([\w:]+\))?\s+)?(?:async\s+)?(?:unsafe\s+)?(?:fn|struct|enum|trait|impl|mod|type|const|static|use)\b")
_GO_SIG = re.compile(r"^(?:func\b|type\s+\w+\s+(?:struct|interface)|package\s+\w+|const\s+\w+|var\s+\w+)")
_JAVA_SIG = re.compile(
    r"^(?:package\s+[\w.]+;|(?:public|protected|private|internal|static|final|abstract|sealed|partial|open|data)\s+.*"
    r"(?:class|interface|enum|record|struct|object)\s+\w+|"
    r"(?:public|protected|internal)\s+(?:static\s+)?(?:async\s+)?(?:final\s+)?[\w<>\[\],.? ]+\s+\w+\s*\([^)]*\)\s*(?:throws [\w., ]+)?\s*(?:[;{].*)?$|"
    r"(?:namespace)\s+[\w.]+|fun\s+\w+)"
)
_SQL_SIG = re.compile(r"^create\s+(?:or\s+replace\s+)?(?:unique\s+)?(?:temp(?:orary)?\s+)?(table|view|index|function|procedure|trigger|type)\b.*", re.I)
_SH_SIG = re.compile(r"^(?:function\s+\w+|\w+\s*\(\)\s*\{?)")
_MAKE_SIG = re.compile(r"^(?:[A-Za-z_.][\w./$()%-]*\s*:(?!=)|[A-Z_]+\s*[:?+]?=)")


def extract_symbol_summary(file_path: str, max_lines: int = 45) -> str:
    try:
        with open(file_path, "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError:
        return ""
    lang = language_of(file_path)
    if lang == "python":
        return _python_symbols(text, max_lines)
    sigs: list[str] = []
    rx = {"c": _C_SIG, "cpp": _C_SIG, "ts": _TS_SIG, "rust": _RUST_SIG, "go": _GO_SIG, "java": _JAVA_SIG,
          "csharp": _JAVA_SIG, "sql": _SQL_SIG, "shell": _SH_SIG, "make": _MAKE_SIG}.get(lang)
    if rx is None:
        return ""
    in_block = False
    for ln in text.splitlines():
        s = ln.strip()
        if in_block:
            if "*/" in s:
                in_block = False
            continue
        if not s or s.startswith(("//", "#!", "--")) or (s.startswith("#") and lang not in ("c", "cpp", "make", "shell")):
            continue
        if s.startswith("/*"):
            if "*/" not in s:
                in_block = True
            continue
        if s.startswith("*"):
            continue
        if lang in ("go", "rust", "java", "csharp") and ln.startswith((" ", "\t")) and not re.match(r"^\s+(pub|public|protected|internal|func|fn)\b", ln):
            continue
        if lang in ("c", "cpp") and ln.startswith((" ", "\t")) and not s.startswith(("class", "namespace")):
            continue
        if rx.match(s):
            sigs.append(s[:160])
            if len(sigs) >= max_lines:
                break
    return "\n".join(sigs)


def _python_symbols(text: str, max_lines: int) -> str:
    try:
        tree = ast.parse(text)
    except SyntaxError as e:
        return f"# SyntaxError line {e.lineno}: {e.msg}"
    out: list[str] = []

    def sig(fn) -> str:
        try:
            args = ast.unparse(fn.args)
        except Exception:
            args = "..."
        ret = f" -> {ast.unparse(fn.returns)}" if getattr(fn, "returns", None) else ""
        kind = "async def" if isinstance(fn, ast.AsyncFunctionDef) else "def"
        return f"{kind} {fn.name}({args}){ret}"

    for node in tree.body:
        if len(out) >= max_lines:
            break
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            out.append(sig(node)[:160])
        elif isinstance(node, ast.ClassDef):
            bases = ", ".join(ast.unparse(b) for b in node.bases)
            out.append(f"class {node.name}({bases})"[:160])
            for sub in node.body:
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)) and len(out) < max_lines:
                    out.append("    " + sig(sub)[:150])
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            continue
        elif isinstance(node, ast.Assign) and all(isinstance(t, ast.Name) and t.id.isupper() for t in node.targets):
            out.append(ast.unparse(node)[:120])
    return "\n".join(out)


# --------------------------------------------------------------------------- #
# Related files (interface context for repair/generation)
# --------------------------------------------------------------------------- #
_INC_C = re.compile(r'^\s*#\s*include\s+"([^"]+)"', re.M)
_IMP_PY = re.compile(r"^\s*(?:from\s+([\w.]+)\s+import|import\s+([\w.]+))", re.M)
_IMP_TS = re.compile(r"""(?:from\s+|import\s*\(|require\()\s*['"](\.{1,2}/[^'"]+)['"]""")
_MOD_RS = re.compile(r"^\s*(?:pub\s+)?mod\s+(\w+)\s*;", re.M)


def local_dependencies(root: str, rel_path: str) -> list[str]:
    """Project files that `rel_path` directly depends on (includes/imports/mod declarations)."""
    full = os.path.join(root, rel_path)
    try:
        text = open(full, "r", encoding="utf-8", errors="replace").read()
    except OSError:
        return []
    lang = language_of(rel_path)
    here = os.path.dirname(rel_path)
    deps: list[str] = []

    def add_if(c: str) -> None:
        c = os.path.normpath(c).replace("\\", "/")
        if c != rel_path and c not in deps and os.path.isfile(os.path.join(root, c)):
            deps.append(c)

    if lang in ("c", "cpp"):
        for inc in _INC_C.findall(text):
            for base in (here, "include", "", "src"):
                add_if(os.path.join(base, inc))
        stem = os.path.splitext(os.path.basename(rel_path))[0]
        for ext in (".h", ".hpp"):
            add_if(os.path.join(here, stem + ext))
            add_if(os.path.join("include", stem + ext))
    elif lang == "python":
        for a, b in _IMP_PY.findall(text):
            mod = (a or b)
            pth = mod.replace(".", "/")
            for base in (here, "", "src"):
                add_if(os.path.join(base, pth + ".py"))
                add_if(os.path.join(base, pth, "__init__.py"))
    elif lang == "ts":
        for imp in _IMP_TS.findall(text):
            target = os.path.normpath(os.path.join(here, imp)).replace("\\", "/")
            for ext in ("", ".ts", ".tsx", ".js", ".jsx", ".d.ts", "/index.ts", "/index.js"):
                add_if(target + ext)
            if target.endswith(".js"):
                add_if(target[:-3] + ".ts")
    elif lang == "rust":
        for mod in _MOD_RS.findall(text):
            add_if(os.path.join(here, mod + ".rs"))
            add_if(os.path.join(here, mod, "mod.rs"))
        for c in ("Cargo.toml",):
            add_if(c)
    elif lang in ("go", "java", "csharp"):
        # same-package siblings are the interface surface
        try:
            sibs = sorted(f for f in os.listdir(os.path.join(root, here)) if f.endswith(os.path.splitext(rel_path)[1]))
        except OSError:
            sibs = []
        for sb in sibs[:6]:
            add_if(os.path.join(here, sb))
    return deps[:6]


# --------------------------------------------------------------------------- #
# Contract / manifest consistency checks
# --------------------------------------------------------------------------- #
_CONTRACT_PATH = re.compile(r"`([\w./-]+\.[A-Za-z0-9]{1,6}|Makefile|CMakeLists\.txt)`")


def check_contract_consistency(root: str, plan_paths: list[str], contract: str) -> list[str]:
    """Static cross-checks between BUILD_CONTRACT.md, the plan, the disk and local includes/imports."""
    problems: list[str] = []
    plan = set(plan_paths)
    if contract:
        mentioned = {p for p in _CONTRACT_PATH.findall(contract) if "/" in p or p in ("Makefile", "CMakeLists.txt")}
        for p in sorted(mentioned - plan):
            if not os.path.isfile(os.path.join(root, p)):
                problems.append(f"contract mentions '{p}' but it is neither planned nor on disk")
    for p in sorted(plan):
        if not os.path.isfile(os.path.join(root, p)):
            continue
        lang = language_of(p)
        text = open(os.path.join(root, p), "r", encoding="utf-8", errors="replace").read()
        here = os.path.dirname(p)
        if lang in ("c", "cpp"):
            for inc in _INC_C.findall(text):
                if not any(os.path.isfile(os.path.join(root, b, inc)) for b in (here, "include", "", "src")):
                    problems.append(f"{p}: #include \"{inc}\" does not resolve to a project file")
        elif lang == "ts":
            for imp in _IMP_TS.findall(text):
                target = os.path.normpath(os.path.join(here, imp)).replace("\\", "/")
                if not any(os.path.isfile(os.path.join(root, target + e)) for e in ("", ".ts", ".tsx", ".js", ".jsx", ".d.ts", "/index.ts", "/index.js")) \
                        and not (target.endswith(".js") and os.path.isfile(os.path.join(root, target[:-3] + ".ts"))):
                    problems.append(f"{p}: import '{imp}' does not resolve")
        elif lang == "rust":
            for mod in _MOD_RS.findall(text):
                if not (os.path.isfile(os.path.join(root, here, mod + ".rs")) or os.path.isfile(os.path.join(root, here, mod, "mod.rs"))):
                    problems.append(f"{p}: `mod {mod};` has no matching file")
    # Makefile source lists vs files
    mk = os.path.join(root, "Makefile")
    if os.path.isfile(mk):
        txt = open(mk, "r", encoding="utf-8", errors="replace").read()
        for src in re.findall(r"(?<![\w/.-])((?:src|tests?|lib)/[\w./-]+\.(?:c|cpp|cc))\b", txt):
            if not os.path.isfile(os.path.join(root, src)):
                problems.append(f"Makefile references missing source '{src}'")
        if re.search(r"^\t[@\-+]*\s*(mkdir\s+-p|rm\s+-rf?)\b", txt, re.M):
            problems.append("Makefile uses POSIX-only 'mkdir -p'/'rm -rf' (breaks mingw32-make under cmd.exe) - autofix available")
    return problems
