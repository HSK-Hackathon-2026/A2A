"""Browser smoke test: the main AgentPort and Delego pages render in headless Chrome — signed out and signed in — with
no uncaught error and no error screen, and the AgentPort home stays up while its animations run, also after the page
is rewritten the way Chrome's built-in translation rewrites text. Catches blank white pages that the API tests cannot
see. Skipped when Chrome or the built frontend is missing; CHROME_BIN points at another Chrome/Chromium binary and
AGENT_MARKET_DIST at another build."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
import urllib.request
from pathlib import Path

import httpx
import pytest
from hspkit.testing import free_port

pytestmark = pytest.mark.browser

DIST = Path(os.environ.get("AGENT_MARKET_DIST") or Path(__file__).resolve().parents[2] / "frontend" / "dist")
CHROME = next(
    (c for c in (os.environ.get("CHROME_BIN"), "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                 shutil.which("google-chrome"), shutil.which("chromium"), shutil.which("chromium-browser"))
     if c and Path(c).exists()),
    None,
)
if not CHROME:
    pytest.skip("Chrome is not installed (set CHROME_BIN)", allow_module_level=True)
if not (DIST / "index.html").exists():
    pytest.skip("frontend is not built (npm run build)", allow_module_level=True)
pytest.importorskip("websockets.sync.client")

SIGNED_OUT = [
    ("/", "AgentPort"),
    ("/market", "Agent market"),
    ("/agents/word-stats", "AgentPort"),
    ("/integrations", "AgentPort"),
    ("/standards/mandatepay", "AgentPort"),
    ("/provider", "AgentPort"),
    ("/login", "AgentPort"),
    ("/delego", "Delego"),
    ("/delego/chat", "Delego"),
    ("/delego/connect", "Delego"),
]
SIGNED_IN = [
    ("/", "AgentPort"),
    ("/market", "Agent market"),
    ("/publish", "AgentPort"),
    ("/wallet", "AgentPort"),
    ("/delego", "Delego"),
    ("/delego/chat", "Delego"),
    ("/delego/policy", "Delego"),
    ("/delego/guard", "Delego"),
    ("/delego/wallet", "Delego"),
    ("/delego/history", "Delego"),
]

STATE_JS = """(() => {
  const root = document.getElementById('root');
  return {
    children: root ? root.children.length : 0,
    html: root ? root.innerHTML.length : 0,
    crash: !!document.querySelector('.crash'),
    crashDetail: (document.querySelector('.crash-detail') || {}).textContent || '',
    text: (document.body.innerText || '').slice(0, 4000),
  };
})()"""

# Chrome's translation swaps each text node for <font><font>translation</font></font> and keeps doing so as the
# page changes; React must keep rendering on top of that.
TRANSLATE_JS = """(() => {
  const run = () => {
    const root = document.getElementById('root');
    const walk = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    const nodes = [];
    while (walk.nextNode()) {
      const n = walk.currentNode, p = n.parentNode;
      if (!n.nodeValue.trim() || !p || p.nodeName === 'FONT' || p.closest('svg,textarea,script,style')) continue;
      nodes.push(n);
    }
    for (const n of nodes) {
      const outer = document.createElement('font'), inner = document.createElement('font');
      outer.style.verticalAlign = inner.style.verticalAlign = 'inherit';
      inner.textContent = n.nodeValue;
      outer.appendChild(inner);
      n.parentNode.replaceChild(outer, n);
    }
    return nodes.length;
  };
  const first = run();
  window.__translate = setInterval(run, 300);
  return first;
})()"""


class Chrome:
    """Headless Chrome driven over the DevTools protocol (one tab)."""

    def __init__(self, profile: Path):
        from websockets.sync.client import connect

        port = free_port()
        self.proc = subprocess.Popen(
            [CHROME, "--headless=new", "--disable-gpu", "--no-first-run", "--no-default-browser-check",
             f"--remote-debugging-port={port}", f"--user-data-dir={profile}", "about:blank"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        base = f"http://127.0.0.1:{port}"
        end = time.time() + 20
        while True:
            try:
                urllib.request.urlopen(f"{base}/json/version", timeout=1)
                break
            except OSError:
                if time.time() > end:
                    raise
                time.sleep(0.2)
        new_tab = urllib.request.Request(f"{base}/json/new?about:blank", method="PUT")
        tab = json.load(urllib.request.urlopen(new_tab, timeout=5))
        self.ws = connect(tab["webSocketDebuggerUrl"], max_size=None, open_timeout=10)
        self.seq = 0
        self.events: list[dict] = []
        self.call("Runtime.enable")
        self.call("Page.enable")

    def call(self, method: str, **params) -> dict:
        self.seq += 1
        me = self.seq
        self.ws.send(json.dumps({"id": me, "method": method, "params": params}))
        while True:
            msg = json.loads(self.ws.recv(timeout=30))
            if msg.get("id") == me:
                if "error" in msg:
                    raise RuntimeError(f"{method}: {msg['error']}")
                return msg.get("result", {})
            self.events.append(msg)

    def run_js(self, expression: str):
        res = self.call("Runtime.evaluate", expression=expression, returnByValue=True, awaitPromise=True)
        return res.get("result", {}).get("value")

    def state(self) -> dict:
        return self.run_js(STATE_JS) or {}

    def errors(self) -> list[str]:
        """Uncaught exceptions and console.error calls since the last page load."""
        self.run_js("0")  # pull pending events
        out = []
        for e in self.events:
            method, p = e.get("method"), e.get("params", {})
            if method == "Runtime.exceptionThrown":
                d = p.get("exceptionDetails", {})
                out.append((d.get("exception", {}).get("description") or d.get("text", "")).split("\n")[0])
            elif method == "Runtime.consoleAPICalled" and p.get("type") == "error":
                out.append(" ".join(str(a.get("value", a.get("description", ""))) for a in p.get("args", []))[:300])
        return out

    def open(self, url: str, expect: str, settle: float = 1.2) -> dict:
        """Load a page, wait until the app has rendered `expect`, then let data and animations run a moment."""
        self.events.clear()
        self.call("Page.navigate", url=url)
        end = time.time() + 15
        while time.time() < end:
            st = self.state()
            if st.get("children") and expect in st.get("text", ""):
                break
            time.sleep(0.2)
        time.sleep(settle)
        return self.state()

    def close(self) -> None:
        try:
            self.ws.close()
        finally:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()


@pytest.fixture(scope="module")
def chrome(tmp_path_factory):
    browser = Chrome(tmp_path_factory.mktemp("chrome-profile"))
    yield browser
    browser.close()


def assert_rendered(chrome: Chrome, path: str, st: dict, expect: str) -> None:
    assert st.get("children") and expect in st.get("text", ""), f"{path}: blank page ({st.get('html')} chars in #root)"
    assert not st.get("crash"), f"{path}: error screen — {st.get('crashDetail')} | {chrome.errors()[:2]}"
    errors = chrome.errors()
    assert not errors, f"{path}: {errors[:3]}"


def test_pages_render_signed_out(stack, chrome):
    base = stack["market"].url
    for path, expect in SIGNED_OUT:
        assert_rendered(chrome, path, chrome.open(base + path, expect), expect)


def test_pages_render_signed_in(stack, chrome):
    base = stack["market"].url
    r = httpx.post(f"{base}/api/v1/auth/login", json={"username": "demo", "password": "demo1234"}, timeout=30)
    assert r.status_code == 200, r.text
    chrome.open(base + "/login", "AgentPort")
    chrome.run_js(f"localStorage.setItem('am_token', {json.dumps(r.json()['token'])})")
    try:
        for path, expect in SIGNED_IN:
            assert_rendered(chrome, path, chrome.open(base + path, expect), expect)
    finally:
        chrome.run_js("localStorage.removeItem('am_token')")


def test_old_market_links_open_the_market(stack, chrome):
    """The market used to live at `/`; its search and filter links now open `/market` with the same query."""
    base = stack["market"].url
    st = chrome.open(base + "/?category=Language&q=trans", "Agent market")
    assert_rendered(chrome, "/?category=…", st, "Agent market")
    assert chrome.run_js("location.pathname + location.search") == "/market?category=Language&q=trans"


def test_home_survives_animation_and_translation(stack, chrome):
    base = stack["market"].url
    assert_rendered(chrome, "/", chrome.open(base + "/", "AgentPort"), "AgentPort")
    time.sleep(4)  # the hero animations keep updating the page
    assert_rendered(chrome, "/ (animating)", chrome.state(), "AgentPort")
    assert chrome.run_js(TRANSLATE_JS) > 50
    time.sleep(6)
    assert_rendered(chrome, "/ (translated)", chrome.state(), "AgentPort")
