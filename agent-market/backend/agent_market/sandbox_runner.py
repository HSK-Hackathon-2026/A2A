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


class CodePolicyError(ValueError):
    def __init__(self, issues: list[str]):
        super().__init__("; ".join(issues))
        self.issues = issues


def check_code(code: str) -> list[str]:
    """Return a list of policy violations (empty == OK)."""
    issues: list[str] = []
    if len(code) > MAX_CODE:
        return [f"Code is too long (max {MAX_CODE:,} characters)"]
    try:
        tree = ast.parse(code)
    except SyntaxError as e:
        return [f"Syntax error: {e.msg} (line {e.lineno})"]
    has_run = False
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "run" and node in tree.body:
            has_run = True
            if not node.args.args:
                issues.append("run(input) must take one argument")
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.name not in ALLOWED_MODULES and a.name.split(".")[0] not in {m for m in ALLOWED_MODULES if "." not in m}:
                    issues.append(f"Import not allowed: {a.name} (line {node.lineno})")
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if node.level or (mod not in ALLOWED_MODULES and mod.split(".")[0] not in {m for m in ALLOWED_MODULES if "." not in m}):
                issues.append(f"Import not allowed: from {mod} (line {node.lineno})")
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in BANNED_CALLS:
            issues.append(f"Forbidden function call: {node.func.id}() (line {node.lineno})")
        elif isinstance(node, ast.Name) and node.id in BANNED_CALLS and isinstance(node.ctx, ast.Load):
            issues.append(f"Forbidden name: {node.id} (line {node.lineno})")
        elif isinstance(node, ast.Attribute) and node.attr.startswith("__") and node.attr.endswith("__"):
            issues.append(f"Dunder attribute access is not allowed: .{node.attr} (line {node.lineno})")
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            pass
    if not has_run:
        issues.append("Define a top-level def run(input): function")
    return sorted(set(issues))


def _sandbox_cmd(script: Path) -> tuple[list[str], str]:
    py = [sys.executable, "-I", "-S", "-B", str(script), json.dumps(sorted(ALLOWED_MODULES)), json.dumps(SAFE_BUILTINS)]
    se = shutil.which("sandbox-exec")
    if sys.platform == "darwin" and se and os.environ.get("AGENT_SANDBOX_EXEC", "1") != "0":
        return [se, "-p", SANDBOX_PROFILE, *py], "sandbox-exec+rlimit"
    return py, "rlimit"


async def run_python_agent(code: str, input_: dict[str, Any], timeout: float = 10.0) -> dict[str, Any]:
    issues = check_code(code)
    if issues:
        return {"ok": False, "error": "Code policy violation: " + "; ".join(issues), "issues": issues, "duration_ms": 0}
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
            return {"ok": False, "error": f"Timed out ({timeout:.0f} s)", "duration_ms": int((time.time() - t0) * 1000),
                    "sandbox": mode}
    ms = int((time.time() - t0) * 1000)
    text = out.decode("utf-8", "replace")[-MAX_OUTPUT:]
    if "@@RESULT@@" not in text:
        tail = err.decode("utf-8", "replace")[-600:]
        reason = "CPU time limit exceeded" if proc.returncode in (-24, 152) else f"Process exited (code {proc.returncode})"
        return {"ok": False, "error": f"{reason}: {tail.strip()}", "duration_ms": ms, "sandbox": mode}
    payload = json.loads(text.rsplit("@@RESULT@@", 1)[1])
    payload["duration_ms"] = ms
    payload["sandbox"] = mode
    if payload.get("ok") and not isinstance(payload.get("result"), (dict, list, str, int, float, bool, type(None))):
        payload["result"] = str(payload["result"])
    return payload


PYTHON_TEMPLATE = '''"""My agent — each run(input) call is one market call.

Allowed modules: json, math, re, datetime, statistics, collections, itertools, random, hashlib, ... (part of the standard library)
Network and file access are blocked. Maximum run time: 10 seconds.
"""
import re
from collections import Counter


def run(input):
    text = input.get("text", "")
    words = re.findall(r"[0-9A-Za-z\\uac00-\\ud7a3]+", text)  # letters, digits and Hangul syllables
    top = Counter(w.lower() for w in words).most_common(5)
    return {
        "chars": len(text),
        "words": len(words),
        "top_words": [{"word": w, "count": c} for w, c in top],
    }
'''
