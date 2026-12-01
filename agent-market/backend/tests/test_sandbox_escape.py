"""Uploaded agent code must not get out of its box: no files, no programs, no environment.

Any account can upload an agent, and the code runs as the market's own user, next to the wallet keys the market
keeps on disk. Three layers are tested: the upload check (refuses the code), the run-time harness (takes the
dangerous functions away) and, on macOS, the process profile (the system refuses the read).
"""
import asyncio
import sys
from pathlib import Path

import agent_market.sandbox_runner as sandbox
import pytest
from agent_market.sandbox_runner import check_code, run_python_agent

EXAMPLES = Path(__file__).resolve().parents[2] / "examples" / "agents"
WAYS_OUT = {
    "a module that hands over os": "import uuid\ndef run(input):\n    return uuid.os.getcwd()",
    "a private alias of os": "import random\ndef run(input):\n    return random._os.getpid()",
    "sys through an allowed module": "import dataclasses\ndef run(input):\n    return str(dataclasses.sys.modules)",
    "io.open": "import io\ndef run(input):\n    return io.open(input['path']).read()",
    "io.FileIO": "import io\ndef run(input):\n    return io.FileIO(input['path']).read()",
    "from io import open": "from io import open as o\ndef run(input):\n    return o(input['path']).read()",
    "dunder through a string": "import operator\ndef run(input):\n    return str(operator.attrgetter('__class__')(1))",
    "from operator import attrgetter": "from operator import attrgetter\ndef run(input):\n    return 1",
    "dunder through a format string": "def run(input):\n    return '{0.__class__.__mro__}'.format(1)",
    "a shell command": "import uuid\ndef run(input):\n    return uuid.os.system('true')",
    "star import": "from io import *\ndef run(input):\n    return 1",
}


@pytest.mark.parametrize("name", sorted(WAYS_OUT))
def test_upload_check_refuses_the_known_ways_out(name):
    assert check_code(WAYS_OUT[name]) != [], name


def test_example_agents_still_pass_the_upload_check():
    for path in sorted(EXAMPLES.glob("*.py")):
        assert check_code(path.read_text(encoding="utf-8")) == [], path.name


@pytest.fixture
def unchecked(monkeypatch):
    """Skip the upload check, to see what the process itself may do when a way around that check is found."""
    monkeypatch.setattr(sandbox, "check_code", lambda code: [])


@pytest.fixture
def canary():
    """A file with a secret in it, inside the market's own directory (where its data and keys live)."""
    path = Path(__file__).resolve().parent / f".sandbox-canary-{id(object())}"
    path.write_text("canary-secret-7f3a", encoding="utf-8")
    yield path
    path.unlink(missing_ok=True)


def run(code: str, **input_) -> dict:
    return asyncio.run(run_python_agent(code, input_))


READS = {
    "io.open": "import io\ndef run(input):\n    return io.open(input['path']).read()",
    "builtins.open found again": ("import uuid\ndef run(input):\n    b = uuid.os.sys.modules['builtins']\n"
                                  "    return b.open(input['path']).read()"),
    "posix.open + read": ("import uuid\ndef run(input):\n    p = uuid.os.sys.modules['posix']\n"
                          "    return p.read(p.open(input['path'], 0), 64).decode()"),
    "_io.FileIO": ("import uuid\ndef run(input):\n    m = uuid.os.sys.modules['_io']\n"
                   "    return m.FileIO(input['path']).read().decode()"),
}


@pytest.mark.parametrize("name", sorted(READS))
def test_the_process_cannot_read_the_markets_files(unchecked, canary, name):
    out = run(READS[name], path=str(canary))
    assert not out.get("ok") and "canary-secret" not in str(out), out


def test_the_process_cannot_start_programs_or_see_the_environment(unchecked, monkeypatch):
    monkeypatch.setenv("MARKET_SECRET_FOR_TEST", "should-not-leak")
    for code in ("import uuid\ndef run(input):\n    return uuid.os.system('true')",
                 "import uuid\ndef run(input):\n    return uuid.os.popen('echo hi').read()",
                 ("import uuid\ndef run(input):\n    sp = uuid.os.sys.modules['builtins'].__import__('subprocess')\n"
                  "    return sp.run(['/bin/echo', 'hi'], capture_output=True).stdout.decode()"),
                 "import uuid\ndef run(input):\n    return uuid.os.fork()",
                 "import uuid\ndef run(input):\n    return len(uuid.os.listdir('/'))"):
        out = run(code)
        assert not out.get("ok"), (code, out)
    env = run("import uuid\ndef run(input):\n    return dict(uuid.os.environ)")
    assert env.get("ok") and env["result"] == {}


@pytest.mark.skipif(sys.platform != "darwin", reason="the process profile is macOS sandbox-exec")
def test_macos_profile_refuses_the_read_even_with_the_harness_guard_gone(unchecked, canary, monkeypatch):
    # an agent that somehow gets the real open() back still meets the system's refusal
    harness = sandbox.HARNESS.replace("(builtins, (\"open\",)),", "(builtins, ()),")
    assert harness != sandbox.HARNESS
    monkeypatch.setattr(sandbox, "HARNESS", harness)
    code = ("import uuid\ndef run(input):\n    b = uuid.os.sys.modules['builtins']\n"
            "    return b.open(input['path']).read()")
    out = run(code, path=str(canary))
    assert not out.get("ok") and "canary-secret" not in str(out), out
    assert "Operation not permitted" in out["error"] or "PermissionError" in out["error"]
    profile = sandbox.sandbox_profile("/private/tmp/x")
    assert "(deny network*)" in profile and "(deny process-fork)" in profile and '(subpath "/Users")' in profile


def test_an_honest_agent_still_runs():
    code = (EXAMPLES / "format_convert.py").read_text(encoding="utf-8")  # uses io.StringIO and csv
    out = run(code, op="csv_to_json", text="a,b\n1,2")
    assert out["ok"] and out["result"]["rows"] == [{"a": "1", "b": "2"}], out
    out = run((EXAMPLES / "word_stats.py").read_text(encoding="utf-8"), text="가 나 다")
    assert out["ok"] and out["result"]["words"] == 3


def test_ordinary_library_use_still_works():
    code = (
        "import datetime, decimal, hashlib, json, random, re, statistics, uuid, csv, io, base64, textwrap, calendar\n"
        "def run(input):\n"
        "    d = datetime.date.fromisoformat('2026-12-01')\n"
        "    rows = list(csv.reader(io.StringIO('a,b')))\n"
        "    return {'weekday': d.weekday(), 'sum': str(decimal.Decimal('0.1') + decimal.Decimal('0.2')),\n"
        "            'hash': hashlib.sha256(b'x').hexdigest()[:8], 'mean': statistics.mean([1, 2, 3]),\n"
        "            'id': len(str(uuid.uuid4())), 'rows': rows, 'b64': base64.b64encode(b'hi').decode(),\n"
        "            'wrap': textwrap.shorten('a b c d', 5), 'leap': calendar.isleap(2028),\n"
        "            'found': re.findall(r'\\d+', 'a1b22'), 'pick': random.Random(1).randint(1, 9), 'j': json.dumps({'k': 1})}\n")
    out = run(code)
    assert out["ok"], out
    assert out["result"]["weekday"] == 1 and out["result"]["sum"] == "0.3" and out["result"]["found"] == ["1", "22"]
