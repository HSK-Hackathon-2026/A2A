"""Run user-uploaded Python agents in an isolated subprocess.

Defence in depth (demo-grade; production should use containers / gVisor / Firecracker):
  1. Static AST policy: only allow-listed stdlib imports, no eval/exec/open/__import__/getattr,
     no dunder attribute access, must define ``run(input) -> dict | str``.
  2. Fresh interpreter ``python -I -S -B`` (isolated, no site-packages, no bytecode writes),
     empty env, temp working dir, restricted ``__builtins__`` and import hook.
  3. rlimits: CPU seconds, file size, open files, memory (where the OS supports it).
  4. macOS ``sandbox-exec`` profile denying network and file writes outside temp dirs.
  5. Wall-clock timeout and output size cap.
"""
from __future__ import annotations

import ast
import asyncio
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

ALLOWED_MODULES = {
    "json", "math", "re", "datetime", "statistics", "collections", "itertools", "functools", "random", "hashlib",
    "base64", "string", "textwrap", "decimal", "fractions", "unicodedata", "heapq", "bisect", "dataclasses",
    "typing", "enum", "uuid", "time", "calendar", "difflib", "html", "urllib.parse", "csv", "io", "operator",
    "copy", "zlib", "binascii", "struct", "pprint", "colorsys",
}
BANNED_CALLS = {"eval", "exec", "compile", "open", "__import__", "globals", "locals", "vars", "breakpoint",
                "exit", "quit", "help", "getattr", "setattr", "delattr", "memoryview"}
SAFE_BUILTINS = [
    "abs", "all", "any", "ascii", "bin", "bool", "bytearray", "bytes", "callable", "chr", "complex", "dict", "dir",
    "divmod", "enumerate", "filter", "float", "format", "frozenset", "hash", "hex", "int", "isinstance",
    "issubclass", "iter", "len", "list", "map", "max", "min", "next", "object", "oct", "ord", "pow", "print",
    "range", "repr", "reversed", "round", "set", "slice", "sorted", "staticmethod", "str", "sum", "super", "tuple",
    "type", "zip", "property", "Exception", "ValueError", "TypeError", "KeyError", "IndexError", "RuntimeError",
    "ZeroDivisionError", "ArithmeticError", "StopIteration", "AttributeError", "NotImplementedError", "LookupError",
    "True", "False", "None", "__build_class__",
]
MAX_CODE = 60_000
MAX_OUTPUT = 256_000

HARNESS = r'''
import builtins, io, json, sys
ALLOWED = set(json.loads(sys.argv[1]))
SAFE = json.loads(sys.argv[2])
try:
    import resource
    resource.setrlimit(resource.RLIMIT_CPU, (5, 5))
    resource.setrlimit(resource.RLIMIT_FSIZE, (1 << 20, 1 << 20))
    try:
        resource.setrlimit(resource.RLIMIT_AS, (768 << 20, 768 << 20))
    except (ValueError, OSError):
        pass
except ImportError:
    pass
data = json.loads(sys.stdin.read())
# This process exists for one agent run. Whichever way the code reaches them, the functions that open files
# only open the Python runtime's own files (imports keep working), and the ones that start programs, change
# files or signal processes are gone. The upload check is the first line; this is the second.
import os, _io
os.environ.clear()
try:
    resource.setrlimit(resource.RLIMIT_NPROC, (0, 0))  # the kernel refuses any new process
except Exception:
    pass
_real = os.path.realpath
_ROOTS = tuple({_real(p) for p in (sys.prefix, sys.base_prefix, sys.exec_prefix, os.path.dirname(_real(sys.executable)))})
def _blocked(*a, **k):
    raise PermissionError("not allowed in the agent sandbox")
def _runtime_only(real):
    def call(path, *a, **k):
        try:
            p = os.fsdecode(_real(os.fspath(path)))
        except TypeError:  # a file descriptor number, or not a path at all
            _blocked()
        if not any(p == r or p.startswith(r + os.sep) for r in _ROOTS):
            _blocked()
        return real(path, *a, **k)
    return call
for _mod, _names in ((_io, ("open", "open_code", "FileIO")), (io, ("open", "open_code", "FileIO")),
                     (builtins, ("open",)), (os, ("listdir", "scandir")), (sys.modules.get("posix"), ("listdir", "scandir"))):
    for _n in _names:
        if _mod is not None and hasattr(_mod, _n):
            setattr(_mod, _n, _runtime_only(getattr(_mod, _n)))
_GONE = ("system", "popen", "open", "openpty", "posix_spawn", "posix_spawnp", "fork", "forkpty", "kill", "killpg",
         "remove", "unlink", "rename", "replace", "chmod", "chown", "symlink", "link", "mkdir", "makedirs", "rmdir",
         "putenv", "unsetenv", "pipe", "dup", "dup2", "sendfile", "startfile", "truncate", "mkfifo", "mknod"
         ) + tuple(n for n in dir(os) if n.startswith(("exec", "spawn")))
for _mod in (os, sys.modules.get("posix")):
    for _n in _GONE:
        if _mod is not None and hasattr(_mod, _n):
            setattr(_mod, _n, _blocked)
try:
    import _posixsubprocess
    _posixsubprocess.fork_exec = _blocked
except ImportError:
    pass
real_import = builtins.__import__
def guarded_import(name, globals=None, locals=None, fromlist=(), level=0):
    if level != 0 or (name not in ALLOWED and name.split(".")[0] not in {m for m in ALLOWED if "." not in m}):
        raise ImportError("module '%s' is not allowed in the agent sandbox" % name)
    return real_import(name, globals, locals, fromlist, level)
safe = {k: getattr(builtins, k) for k in SAFE if hasattr(builtins, k)}
safe["__import__"] = guarded_import
g = {"__builtins__": safe, "__name__": "agent"}
out, real_stdout = io.StringIO(), sys.stdout
sys.stdout = out
try:
    exec(compile(data["code"], "agent.py", "exec"), g)
    res = g["run"](data["input"])
    payload = {"ok": True, "result": res}
except BaseException as e:  # noqa
    payload = {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}
sys.stdout = real_stdout
payload["logs"] = out.getvalue()[-4000:]
real_stdout.write("\n@@RESULT@@" + json.dumps(payload, ensure_ascii=False, default=str))
real_stdout.flush()
'''

SANDBOX_PROFILE = (
    '(version 1)(allow default)(deny network*)'
    '(deny file-write*)'
    '(allow file-write* (literal "/dev/null") (literal "/dev/stdout") (literal "/dev/stderr"))'
)
# Attribute names (and names in "from x import …") that lead out of the sandbox: an allowed module that itself
# imported os or sys hands them over as a plain attribute (uuid.os, random._os, dataclasses.sys), io.open reads
# any file, and operator.attrgetter reaches dunder attributes through a string. A name list cannot be complete:
# the limits on the process (the harness above, the profile below) are what the isolation rests on.
BANNED_ATTRS = {
    "os", "_os", "sys", "_sys", "io", "_io", "builtins", "posix", "nt", "subprocess", "socket", "_socket", "ssl",
    "importlib", "ctypes", "gc", "inspect", "pathlib", "shutil", "tempfile", "codecs", "linecache", "tokenize",
    "fileinput", "signal", "threading", "_thread", "multiprocessing", "asyncio", "pickle", "marshal", "runpy",
    "modules", "meta_path", "path_hooks", "open", "open_code", "FileIO", "fdopen", "system", "popen", "spawn",
    "fork", "environ", "getenv", "putenv", "attrgetter", "methodcaller", "f_globals", "f_builtins", "f_back",
    "f_locals", "gi_frame", "cr_frame", "ag_frame", "tb_frame", "tb_next", "func_globals", "co_consts",
}


def _sbpl(path: str) -> str:
    return '"' + path.replace("\\", "\\\\").replace('"', '\\"') + '"'


def sandbox_profile(workdir: str) -> str:
    """The macOS profile for one run: no network, no writes, no new processes, and no reading of file contents
    where people keep things (home directories, other volumes, the market's own directory and data) — only the
    Python runtime and the run's temporary directory. Uploaded code runs as the market's user: without this it
    could read the wallet keys the market keeps on disk."""
    deny = ["/Users", "/Volumes", "/private/var/root", "/home", os.path.realpath(str(Path(__file__).resolve().parents[2]))]
    if os.environ.get("DATA_DIR"):
        deny.append(os.path.realpath(os.environ["DATA_DIR"]))
    allow = {os.path.realpath(p) for p in (sys.prefix, sys.base_prefix, sys.exec_prefix,
                                           os.path.dirname(os.path.realpath(sys.executable)), workdir)}
    return (SANDBOX_PROFILE
            + "(deny file-read-data " + " ".join(f"(subpath {_sbpl(p)})" for p in deny) + ")"
            + "(allow file-read-data " + " ".join(f"(subpath {_sbpl(p)})" for p in sorted(allow)) + ")"
            + "(deny process-fork)")


class CodePolicyError(ValueError):
    def __init__(self, issues: list[str]):
        super().__init__("; ".join(issues))
        self.issues = issues


def check_code(code: str) -> list[str]:
    """Return a list of policy violations (empty == OK)."""
    issues: list[str] = []
    if len(code) > MAX_CODE:
        return [f"코드가 너무 깁니다 (최대 {MAX_CODE:,}자)"]
    try:
        tree = ast.parse(code)
    except SyntaxError as e:
        return [f"문법 오류: {e.msg} (line {e.lineno})"]
    has_run = False
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "run" and node in tree.body:
            has_run = True
            if not node.args.args:
                issues.append("run(input) 은 인자 1개를 받아야 합니다")
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.name not in ALLOWED_MODULES and a.name.split(".")[0] not in {m for m in ALLOWED_MODULES if "." not in m}:
                    issues.append(f"허용되지 않은 import: {a.name} (line {node.lineno})")
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if node.level or (mod not in ALLOWED_MODULES and mod.split(".")[0] not in {m for m in ALLOWED_MODULES if "." not in m}):
                issues.append(f"허용되지 않은 import: from {mod} (line {node.lineno})")
            for a in node.names:
                if a.name in BANNED_ATTRS or a.name == "*":
                    issues.append(f"허용되지 않은 import: from {mod} import {a.name} (line {node.lineno})")
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in BANNED_CALLS:
            issues.append(f"금지된 함수 호출: {node.func.id}() (line {node.lineno})")
        elif isinstance(node, ast.Name) and node.id in BANNED_CALLS and isinstance(node.ctx, ast.Load):
            issues.append(f"금지된 이름 참조: {node.id} (line {node.lineno})")
        elif isinstance(node, ast.Attribute) and node.attr.startswith("__") and node.attr.endswith("__"):
            issues.append(f"던더 속성 접근 금지: .{node.attr} (line {node.lineno})")
        elif isinstance(node, ast.Attribute) and node.attr in BANNED_ATTRS:
            issues.append(f"금지된 속성 접근: .{node.attr} (line {node.lineno})")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and "__" in node.value and "{" in node.value:
            # "{0.__class__…}".format(x) walks attributes from inside a string, where the checks above cannot look
            issues.append(f"던더 이름이 든 서식 문자열 금지 (line {node.lineno})")
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            pass
    if not has_run:
        issues.append("최상위에 def run(input): 함수를 정의해야 합니다")
    return sorted(set(issues))


def _sandbox_cmd(script: Path) -> tuple[list[str], str]:
    py = [sys.executable, "-I", "-S", "-B", str(script), json.dumps(sorted(ALLOWED_MODULES)), json.dumps(SAFE_BUILTINS)]
    se = shutil.which("sandbox-exec")
    if sys.platform == "darwin" and se and os.environ.get("AGENT_SANDBOX_EXEC", "1") != "0":
        return [se, "-p", sandbox_profile(os.path.realpath(str(script.parent))), *py], "sandbox-exec+rlimit"
    return py, "rlimit"


async def run_python_agent(code: str, input_: dict[str, Any], timeout: float = 10.0) -> dict[str, Any]:
    issues = check_code(code)
    if issues:
        return {"ok": False, "error": "코드 정책 위반: " + "; ".join(issues), "issues": issues, "duration_ms": 0}
    t0 = time.time()
    with tempfile.TemporaryDirectory(prefix="agent-sbx-") as tmp:
        script = Path(tmp) / "harness.py"
        script.write_text(HARNESS)
        cmd, mode = _sandbox_cmd(script)
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            cwd=tmp, env={"PATH": "/usr/bin:/bin", "PYTHONHASHSEED": "0", "LANG": "C.UTF-8"})
        try:
            out, err = await asyncio.wait_for(proc.communicate(json.dumps({"code": code, "input": input_}).encode()), timeout)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            return {"ok": False, "error": f"시간 초과 ({timeout:.0f}초)", "duration_ms": int((time.time() - t0) * 1000),
                    "sandbox": mode}
    ms = int((time.time() - t0) * 1000)
    text = out.decode("utf-8", "replace")[-MAX_OUTPUT:]
    if "@@RESULT@@" not in text:
        tail = err.decode("utf-8", "replace")[-600:]
        reason = "CPU 시간 초과" if proc.returncode in (-24, 152) else f"프로세스 종료 (code {proc.returncode})"
        return {"ok": False, "error": f"{reason}: {tail.strip()}", "duration_ms": ms, "sandbox": mode}
    payload = json.loads(text.rsplit("@@RESULT@@", 1)[1])
    payload["duration_ms"] = ms
    payload["sandbox"] = mode
    if payload.get("ok") and not isinstance(payload.get("result"), (dict, list, str, int, float, bool, type(None))):
        payload["result"] = str(payload["result"])
    return payload


PYTHON_TEMPLATE = '''"""내 에이전트 — run(input) 이 마켓 호출 1회에 해당합니다.

허용 모듈: json, math, re, datetime, statistics, collections, itertools, random, hashlib, ... (표준 라이브러리 일부)
네트워크·파일 접근은 차단됩니다. 실행 시간 최대 10초.
"""
import re
from collections import Counter


def run(input):
    text = input.get("text", "")
    words = re.findall(r"[0-9A-Za-z가-힣]+", text)
    top = Counter(w.lower() for w in words).most_common(5)
    return {
        "chars": len(text),
        "words": len(words),
        "top_words": [{"word": w, "count": c} for w, c in top],
    }
'''
