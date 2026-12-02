"""Uploaded agent code must not get out of its box: no files, no programs, no environment.

Any account can upload an agent, and the code runs as the market's own user, next to the wallet keys the market
keeps on disk. Three layers are tested: the upload check (refuses the code), the run-time harness (takes the
dangerous functions away) and, on macOS, the process profile (the system refuses the read).
"""
import asyncio
import os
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
    "the real builtins under another name": "import enum\ndef run(input):\n    return enum.bltns.len('ab')",
    "exec as an attribute": "def run(input):\n    ns = {}\n    input.exec('r = 1', ns)\n    return ns['r']",
    "eval as an attribute": "def run(input):\n    return input.eval('1 + 1')",
    "getattr as an attribute": "def run(input):\n    return input.getattr(input, 'x')",
    "attributes named in a string": ("import string, enum\ndef run(input):\n"
                                     "    return str(string.Formatter().get_field('0.bltns', (enum,), {})[0])"),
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


# enum keeps the real builtins module as enum.bltns. Code run by its exec() with that module as its builtins has
# the real __import__ and open back, and inside that string the upload check sees nothing.
REAL_BUILTINS = ("import enum\ndef run(input):\n    ns = dict(input)\n    ns['__builtins__'] = enum.bltns\n"
                 "    enum.bltns.exec(input['src'], ns)\n    return ns.get('r')")
NAME_GUARDS = (("            setattr(_mod, _n, _runtime_only(getattr(_mod, _n)))", "            pass"),
               ("            setattr(_mod, _n, _blocked)", "            pass"))
AUDIT_HOOK = (("sys.addaudithook(_audit)", "pass"),)


def without(monkeypatch, *pieces):
    """Run with parts of the harness taken out, to see what each remaining layer stops by itself."""
    harness = sandbox.HARNESS
    for old, new in pieces:
        assert old in harness, old
        harness = harness.replace(old, new)
    monkeypatch.setattr(sandbox, "HARNESS", harness)


def test_the_real_builtins_do_not_get_native_code_programs_sockets_or_files(unchecked, canary):
    for src in ("import ctypes\nr = 'loaded'", "import _ctypes\nr = 'loaded'", "import socket\nr = 'loaded'",
                "import subprocess\nr = subprocess.run(['/bin/echo', 'hi'], capture_output=True).stdout.decode()",
                "r = open(path).read()", "import _io\nr = _io.FileIO(path).read().decode()"):
        out = run(REAL_BUILTINS, src=src, path=str(canary))
        assert not out.get("ok") and "canary-secret" not in str(out), (src, out)
    still = run(REAL_BUILTINS, src="import json, decimal\nr = json.dumps([str(decimal.Decimal('0.1') * 3)])")
    assert still.get("ok") and still["result"] == '["0.3"]', still


def test_compiled_modules_load_only_from_the_short_list_whatever_name_they_are_given(unchecked):
    # the loader finds a compiled module by the last part of the name it is given: to a list of names
    # "x._posixsubprocess" is not "_posixsubprocess", and it still loads that file
    import importlib.machinery
    folder = next((p for p in sys.path if p.endswith("lib-dynload")), None)
    suffix = importlib.machinery.EXTENSION_SUFFIXES[0]
    if not folder or not (Path(folder) / f"_posixsubprocess{suffix}").exists():
        pytest.skip("this Python has its compiled modules built in")
    src = ("import importlib.util as util\n"
           "r = util.module_from_spec(util.spec_from_file_location(name, file)).__name__\n")
    for name in ("x._posixsubprocess", "x._testcapi", "_lsprof", "x.y._ctypes"):
        file = str(Path(folder) / f"{name.rpartition('.')[2]}{suffix}")
        out = run(REAL_BUILTINS, src=src, name=name, file=file)
        assert not out.get("ok") and "not allowed in the agent sandbox" in out["error"], (name, out)
    fine = run(REAL_BUILTINS, src=src, name="x._json", file=str(Path(folder) / f"_json{suffix}"))
    assert fine.get("ok") and fine["result"] == "x._json", fine  # the check is the list, not a refusal of everything


def test_without_the_audit_hook_the_real_builtins_would_load_native_code(unchecked, monkeypatch):
    # why the hook is there: this is what the same code got before it
    without(monkeypatch, *AUDIT_HOOK)
    out = run(REAL_BUILTINS, src="import ctypes\nr = 'loaded'")
    assert out.get("ok") and out["result"] == "loaded", out


def test_the_audit_hook_alone_refuses_files_writes_and_programs(unchecked, canary, monkeypatch):
    # the guards that go by name are taken out and the system profile is off: only the interpreter's hook is left
    without(monkeypatch, *NAME_GUARDS)
    monkeypatch.setenv("AGENT_SANDBOX_EXEC", "0")
    for code in (READS["builtins.open found again"], READS["posix.open + read"], READS["_io.FileIO"],
                 ("import uuid\ndef run(input):\n    b = uuid.os.sys.modules['builtins']\n"
                  "    return b.open(input['path'], 'w').write('overwritten')"),
                 "import uuid\ndef run(input):\n    return uuid.os.system('true')",
                 "import uuid\ndef run(input):\n    return len(uuid.os.listdir(input['dir']))",
                 "import uuid\ndef run(input):\n    return uuid.os.remove(input['path'])"):
        out = run(code, path=str(canary), dir=str(canary.parent))
        assert not out.get("ok") and "canary-secret" not in str(out), (code, out)
        assert "not allowed in the agent sandbox" in out["error"], (code, out)
    assert canary.read_text(encoding="utf-8") == "canary-secret-7f3a"


@pytest.mark.skipif(sys.platform != "darwin", reason="the process profile is macOS sandbox-exec")
def test_macos_profile_refuses_the_read_even_with_the_harness_guards_gone(unchecked, canary, monkeypatch):
    # an agent that somehow gets the real open() back, past the hook too, still meets the system's refusal
    without(monkeypatch, ('(builtins, ("open",)),', "(builtins, ()),"), *AUDIT_HOOK)
    code = ("import uuid\ndef run(input):\n    b = uuid.os.sys.modules['builtins']\n"
            "    return b.open(input['path']).read()")
    out = run(code, path=str(canary))
    assert not out.get("ok") and "canary-secret" not in str(out), out
    assert "Operation not permitted" in out["error"], out
    profile = sandbox.sandbox_profile("/private/tmp/x")
    assert "(deny network*)" in profile and "(deny process-fork)" in profile and '(subpath "/Users")' in profile
    checkout = os.path.realpath(str(Path(sandbox.__file__).resolve().parents[3]))
    assert f'(subpath "{checkout}")' in profile  # the key files kept in the checkout (agent-market/.secrets, …)


def test_an_honest_agent_still_runs():
    code = (EXAMPLES / "format_convert.py").read_text(encoding="utf-8")  # uses io.StringIO and csv
    out = run(code, op="csv_to_json", text="a,b\n1,2")
    assert out["ok"] and out["result"]["rows"] == [{"a": "1", "b": "2"}], out
    # Hangul on purpose (language data): the example counts Hangul syllables as words, and the text has to cross
    # the sandbox pipe intact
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


def test_library_features_that_write_code_or_import_late_still_work():
    # dataclasses and namedtuple build functions with exec; the standard library imports its own helpers as it goes
    code = (
        "import dataclasses, collections, typing, enum, datetime, pprint, copy, zlib, struct, fractions, html\n"
        "import difflib, heapq, unicodedata, operator, functools, time, binascii, urllib.parse\n"
        "@dataclasses.dataclass(order=True, frozen=True)\nclass P:\n    x: int\n    y: int = 2\n"
        "class Color(enum.Enum):\n    RED = 1\n"
        "class N(typing.NamedTuple):\n    a: int\n    b: int = 5\n"
        "T = collections.namedtuple('T', 'a b', defaults=[7])\n"
        "def run(input):\n"
        "    when = datetime.datetime.fromisoformat('2026-12-01 13:00') + datetime.timedelta(0)\n"
        "    return {'p': dataclasses.asdict(P(1)), 'lt': P(1) < P(2), 'color': Color(1).name, 'n': N(1).b,\n"
        "            't': T(1).b, 'when': when.isoformat(), 'pp': pprint.pformat({'a': [1, 2]}),\n"
        "            'deep': copy.deepcopy({'a': [1]}), 'z': len(zlib.decompress(zlib.compress(b'aaaa'))),\n"
        "            's': struct.pack('>H', 1).hex(), 'f': str(fractions.Fraction(1, 3)), 'h': html.escape('<a>'),\n"
        "            'd': difflib.SequenceMatcher(None, 'abc', 'abd').ratio() > 0.5, 'q': urllib.parse.quote('a b'),\n"
        "            'u': unicodedata.name('A'), 'c': functools.reduce(operator.add, [1, 2]),\n"
        "            'k': heapq.nsmallest(1, [3, 1])[0], 'hex': binascii.hexlify(b'a').decode(), 'now': time.time() > 0}\n")
    assert check_code(code) == []
    out = run(code)
    assert out["ok"], out
    r = out["result"]
    assert r["p"] == {"x": 1, "y": 2} and r["lt"] and r["color"] == "RED" and (r["n"], r["t"]) == (5, 7)
    assert r["when"] == "2026-12-01T13:00:00" and r["z"] == 4 and r["q"] == "a%20b" and r["c"] == 3
