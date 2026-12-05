"""`cardea-preview`, the workspace's UI preview (ADR-037 amendment 2026-12-05).

Portable: the DevTools pipe framing and the driver run against a stand-in browser process
that speaks the protocol on fd 3/fd 4. The tests marked `browser` drive a real Chromium
when one is found (CARDEA_CHROMIUM, /usr/lib/chromium/chromium, chromium, google-chrome or
the macOS Chrome app) and are skipped with that reason otherwise.
"""

import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Iterator
from email.message import Message
from pathlib import Path
from typing import Any

import pytest

from cardea.runtime import preview_tool

ROOT = Path(__file__).resolve().parents[4]
TOOL = Path(preview_tool.__file__)
PNG = b"\x89PNG\r\n\x1a\n"

# A browser that speaks just enough of the DevTools protocol over fd 3 (in) and fd 4 (out),
# NUL-delimited, and logs every method it receives to $FAKE_LOG.
FAKE = r"""
import base64, json, os, sys
log = open(os.environ["FAKE_LOG"], "a")
assert "--remote-debugging-pipe" in sys.argv and "--no-proxy-server" in sys.argv
assert any(a.startswith("--user-data-dir=") for a in sys.argv)
height = int(os.environ.get("FAKE_HEIGHT", "3000"))
buffer = b""
def send(message):
    data = json.dumps(message).encode() + b"\0"
    # Split each frame in two writes: the reader must reassemble it.
    os.write(4, data[:7]); os.write(4, data[7:])
while True:
    chunk = os.read(3, 65536)
    if not chunk:
        break
    buffer += chunk
    while b"\0" in buffer:
        frame, _, buffer = buffer.partition(b"\0")
        m = json.loads(frame)
        method, params, sid = m["method"], m.get("params", {}), m.get("sessionId")
        log.write(json.dumps([method, params]) + "\n"); log.flush()
        result = {}
        if method == "Target.getTargets":
            result = {"targetInfos": [{"targetId": "T1", "type": "page"}]}
        elif method == "Target.attachToTarget":
            result = {"sessionId": "S1"}
        elif method == "Page.navigate":
            send({"method": "Network.requestWillBeSent", "sessionId": "S1",
                  "params": {"requestId": "r1", "request": {"url": "http://127.0.0.1/x.png"}}})
            send({"method": "Network.loadingFailed", "sessionId": "S1",
                  "params": {"requestId": "r1", "errorText": "net::ERR_FILE_NOT_FOUND"}})
            send({"method": "Runtime.exceptionThrown", "sessionId": "S1",
                  "params": {"exceptionDetails": {"exception": {"description": "Error: boom"}}}})
            send({"method": "Runtime.consoleAPICalled", "sessionId": "S1",
                  "params": {"type": "error", "args": [{"type": "string", "value": "bad"}]}})
            send({"method": "Runtime.consoleAPICalled", "sessionId": "OTHER",
                  "params": {"type": "error", "args": [{"type": "string", "value": "not ours"}]}})
            send({"method": "Page.loadEventFired", "sessionId": "S1", "params": {}})
            result = {"frameId": "F1"}
        elif method == "Runtime.evaluate":
            expression = params["expression"]
            if "querySelector" in expression and "#missing" in expression:
                result = {"result": {"type": "object", "value": None}}
            elif "getBoundingClientRect" in expression:
                result = {"result": {"type": "object", "value": [10, 20]}}
            elif expression == "throw":
                result = {"result": {}, "exceptionDetails": {"text": "Uncaught"}}
            else:
                result = {"result": {"type": "number", "value": 2}}
        elif method == "Page.getLayoutMetrics":
            result = {"cssContentSize": {"width": 1280, "height": height}}
        elif method == "Page.captureScreenshot":
            clip = json.dumps(params["clip"]).encode()
            result = {"data": base64.b64encode(b"\x89PNG\r\n\x1a\n" + clip).decode()}
        elif method == "Bad.method":
            send({"id": m["id"], "error": {"code": -32601, "message": "not found"}})
            continue
        elif method == "Browser.close":
            sys.exit(0)
        reply = {"id": m["id"], "result": result}
        if sid:
            reply["sessionId"] = sid
        send(reply)
"""


@pytest.fixture
def fake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """The stand-in browser on CARDEA_CHROMIUM; yields the log of methods it received."""
    script = tmp_path / "fake-chromium"
    script.write_text(f"#!{sys.executable}\n" + FAKE)
    script.chmod(0o755)
    log = tmp_path / "methods.log"
    log.touch()
    monkeypatch.setenv("CARDEA_CHROMIUM", str(script))
    monkeypatch.setenv("FAKE_LOG", str(log))
    yield log


def methods(log: Path) -> list[tuple[str, dict[str, object]]]:
    pairs = [json.loads(line) for line in log.read_text().splitlines()]
    return [(str(name), dict(params)) for name, params in pairs]


# The pipe


def test_frames_are_nul_delimited_json_and_reassembled_across_reads() -> None:
    to_r, to_w = os.pipe()
    from_r, from_w = os.pipe()
    pipe = preview_tool.Pipe(from_r, to_w)
    try:
        pipe.send({"id": 1, "method": "A.b", "params": {"x": "é"}})
        assert os.read(to_r, 1024) == b'{"id":1,"method":"A.b","params":{"x":"\\u00e9"}}\0'
        os.write(from_w, b'{"id": 1, "res')
        assert pipe.receive(0.05) is None  # half a frame is not a message
        os.write(from_w, b'ult": {}}\0{"method": "E.f"}\0{"id"')
        assert pipe.receive(1) == {"id": 1, "result": {}}
        assert pipe.receive(1) == {"method": "E.f"}
        assert pipe.receive(0.05) is None
        os.write(from_w, b"not json\0")
        with pytest.raises(preview_tool.ProtocolError, match="not JSON"):
            pipe.receive(1)
        os.close(from_w)
        with pytest.raises(preview_tool.ProtocolError, match="closed"):
            pipe.receive(1)
    finally:
        for fd in (to_r, to_w, from_r):
            os.close(fd)


def test_a_call_waits_for_its_own_answer_and_hands_events_on() -> None:
    to_r, to_w = os.pipe()
    from_r, from_w = os.pipe()
    seen: list[dict[str, object]] = []
    session = preview_tool.Session(preview_tool.Pipe(from_r, to_w), seen.append)
    session.session_id = "S1"
    os.write(from_w, b'{"method": "Page.loadEventFired", "sessionId": "S1"}\0')
    os.write(from_w, b'{"id": 1, "result": {"ok": true}, "sessionId": "S1"}\0')
    assert session.call("Page.enable") == {"ok": True}
    sent = json.loads(os.read(to_r, 1024).rstrip(b"\0"))
    assert sent == {"id": 1, "method": "Page.enable", "params": {}, "sessionId": "S1"}
    assert seen == [{"method": "Page.loadEventFired", "sessionId": "S1"}]
    os.write(from_w, b'{"id": 2, "error": {"message": "no such method"}}\0')
    with pytest.raises(preview_tool.ProtocolError, match="no such method"):
        session.call("X.y", browser=True)
    with pytest.raises(preview_tool.ProtocolError, match="no answer within"):
        session.call("Slow.call", timeout=0.1)
    for fd in (to_r, to_w, from_r, from_w):
        os.close(fd)


# The driver against the stand-in browser


def test_the_driver_runs_steps_in_order_and_reports_what_the_page_did(
    fake: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    page = tmp_path / "page.html"
    page.write_text("<button>Go</button>")
    monkeypatch.chdir(tmp_path)
    status = preview_tool.main(
        ["shot", str(page), "--width", "390", "--dark", "--click", "button",
         "--type", "input", "hello", "--press", "Enter", "--eval", "1 + 1", "--full",
         "--out", str(tmp_path / "out" / "page.png")]
    )  # fmt: skip
    printed = capsys.readouterr().out
    assert status == 0, printed
    calls = methods(fake)
    names = [name for name, _ in calls]
    # One tab: attach to the existing page target, then the page domains.
    assert names[:2] == ["Target.getTargets", "Target.attachToTarget"]
    metrics = dict(calls)["Emulation.setDeviceMetricsOverride"]
    assert metrics == {"width": 390, "height": 844, "deviceScaleFactor": 1, "mobile": True}
    media = dict(calls)["Emulation.setEmulatedMedia"]
    assert media == {"features": [{"name": "prefers-color-scheme", "value": "dark"}]}
    navigate = names.index("Page.navigate")
    order = [n for n in names[navigate:] if n.startswith(("Input.", "Page.capture"))]
    assert order == [
        "Input.dispatchMouseEvent",  # click: move, press, release
        "Input.dispatchMouseEvent",
        "Input.dispatchMouseEvent",
        "Input.insertText",  # type
        "Input.dispatchKeyEvent",  # press Enter: down, up
        "Input.dispatchKeyEvent",
        "Page.captureScreenshot",  # 3000 px at 390 wide: two equal tiles
        "Page.captureScreenshot",
    ]
    assert dict(calls)["Input.insertText"] == {"text": "hello"}
    assert names[-1] == "Browser.close"
    tiles = sorted((tmp_path / "out").glob("page-*.png"))
    assert [t.name for t in tiles] == ["page-1.png", "page-2.png"]
    clips = [json.loads(t.read_bytes()[len(PNG) :]) for t in tiles]
    assert clips == [
        {"x": 0, "y": 0, "width": 390, "height": 1500, "scale": 1.0},
        {"x": 0, "y": 1500, "width": 390, "height": 1500, "scale": 1.0},
    ]
    assert "eval: 2" in printed
    assert "console errors: 1\n  bad\n" in printed  # another session's message is not ours
    assert "uncaught exceptions: 1\n  Error: boom" in printed
    assert "failed requests: 1\n  net::ERR_FILE_NOT_FOUND http://127.0.0.1/x.png" in printed
    assert all(str(t) in printed for t in tiles)


def test_a_failed_step_still_takes_the_screenshot_and_exits_non_zero(
    fake: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    page = tmp_path / "page.html"
    page.write_text("<p>x</p>")
    monkeypatch.chdir(tmp_path)
    status = preview_tool.main(
        ["shot", str(page), "--timeout", "1", "--wait-for", "#missing", "--click", "button"]
    )
    printed = capsys.readouterr().out
    assert status == 1
    assert "step 1 (--wait-for) failed: no element matches '#missing'" in printed
    assert "Input.dispatchMouseEvent" not in [n for n, _ in methods(fake)]  # later steps skipped
    # The default output directory, kept out of git by the clone's own exclude file.
    assert (tmp_path / "artifacts" / "preview" / "page-1280.png").read_bytes().startswith(PNG)


def test_wide_pages_are_scaled_so_no_tile_edge_exceeds_the_limit(
    fake: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_HEIGHT", "900")
    page = tmp_path / "p.html"
    page.write_text("x")
    monkeypatch.chdir(tmp_path)
    assert preview_tool.main(["shot", str(page), "--width", "2000", "--out", "w.png"]) == 0
    clip = json.loads((tmp_path / "w.png").read_bytes()[len(PNG) :])
    assert clip["scale"] == pytest.approx(1568 / 2000)
    assert clip["width"] * clip["scale"] <= 1568


def test_the_browser_process_and_its_profile_are_gone_after_a_call(fake: Path) -> None:
    browser = preview_tool.Browser(os.environ["CARDEA_CHROMIUM"], step_timeout=5)
    profile, pid = Path(browser.profile), browser.process.pid
    assert profile.is_dir()
    with pytest.raises(preview_tool.ProtocolError, match="not found"):
        browser.call("Bad.method")
    browser.close()
    assert not profile.exists()
    assert browser.process.poll() is not None
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_no_browser_is_a_clear_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("CARDEA_CHROMIUM", str(tmp_path / "missing"))
    with pytest.raises(preview_tool.PreviewError, match="CARDEA_CHROMIUM"):
        preview_tool.find_browser()
    monkeypatch.delenv("CARDEA_CHROMIUM")
    monkeypatch.setattr(preview_tool, "BROWSERS", (str(tmp_path / "none"), "no-such-browser"))
    with pytest.raises(preview_tool.PreviewError, match="`chromium` package"):
        preview_tool.find_browser()


def test_options_are_checked() -> None:
    for args, message in (
        (["--width", "abc"], "--width"),
        (["--click"], "--click needs 1 value"),
        (["--type", "input"], "--type needs 2 values"),
        (["--wait", "soon"], "--wait takes milliseconds"),
        (["--bogus"], "unknown option"),
    ):
        with pytest.raises(preview_tool.PreviewError, match=message):
            preview_tool.parse(["/", *args], steps=True)
    with pytest.raises(preview_tool.PreviewError, match="unknown option --click"):
        preview_tool.parse(["a", "b", "--click", "x"], steps=False)  # compare takes no steps
    request = preview_tool.parse(["/", "--wait", "10", "--hover", "a", "--eval", "1"], steps=True)
    assert request.steps == [("wait", ["10"]), ("hover", ["a"]), ("eval", ["1"])]
    assert (request.width, request.height) == (1280, 800)


# The repository's declaration


def test_the_repository_declares_the_teams_dashboard_with_every_fixture() -> None:
    declared = preview_tool.declaration(ROOT)
    teams = declared["servers"]["teams"]
    found = dict(preview_tool.fixtures(ROOT, teams["fixtures"]))
    on_disk = sorted((ROOT / "deploy" / "team-kit").glob("dashboard.fixture*.json"))
    assert sorted(found.values()) == on_disk  # a new fixture file appears without an edit
    assert {"running", "paused", "stalled", "aerarium"} <= set(found)
    assert found["running"].name == "dashboard.fixture.json"
    argv = preview_tool.command(ROOT, teams, 4321)
    assert argv[0] == sys.executable and "4321" in argv
    assert f"paused={ROOT / 'deploy/team-kit/dashboard.fixture.paused.json'}" in argv
    assert "{fixtures}" not in argv
    routes = teams["routes"]
    assert "/" in routes and any(r.startswith("/member?") for r in routes)
    for team in found:
        assert f"/?team={team}" in routes
    assert (ROOT / declared["mocks"]).is_dir()


def test_fixture_names_come_from_the_glob_or_the_names_map(tmp_path: Path) -> None:
    for name in ("data.fixture.json", "data.fixture.big.json", "data.fixture-small.json", "x.json"):
        (tmp_path / name).write_text("{}")
    spec = {"glob": "data.fixture*.json", "names": {"data.fixture.json": "main"}}
    assert [n for n, _ in preview_tool.fixtures(tmp_path, spec)] == [
        "small",
        "big",
        "main",
    ]  # by file name
    assert preview_tool.fixtures(tmp_path, None) == []


def test_a_bad_declaration_is_refused(tmp_path: Path) -> None:
    (tmp_path / preview_tool.DECLARATION).write_text("{")
    with pytest.raises(preview_tool.PreviewError, match="not valid JSON"):
        preview_tool.declaration(tmp_path)
    (tmp_path / preview_tool.DECLARATION).write_text('{"servers": {"a": {"command": "x"}}}')
    with pytest.raises(preview_tool.PreviewError, match="needs a command"):
        preview_tool.declaration(tmp_path)
    assert preview_tool.declaration(tmp_path / "elsewhere") == {"servers": {}}


@pytest.mark.loopback
def test_serve_status_and_stop_run_the_declared_dashboard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A copy of what the declaration needs, outside git: the real dashboard and fixtures.
    shutil.copy(ROOT / preview_tool.DECLARATION, tmp_path)
    shutil.copytree(ROOT / "deploy" / "team-kit", tmp_path / "deploy" / "team-kit")
    monkeypatch.chdir(tmp_path)
    try:
        assert preview_tool.main(["serve"]) == 0
        url = capsys.readouterr().out.splitlines()[0].split(": ", 1)[1]
        assert url.startswith("http://127.0.0.1:")
        assert preview_tool.answers(url + "member?team=running&member=dev-team.dev.0")
        assert preview_tool.main(["serve"]) == 0  # already running: the same server
        assert "already running" in capsys.readouterr().out
        preview_tool.main(["status"])
        listed = capsys.readouterr().out
        assert f"teams: {url}" in listed and "fixture stalled" in listed
    finally:
        preview_tool.main(["stop"])
    assert "teams: stopped" in capsys.readouterr().out
    deadline = time.monotonic() + 5
    while preview_tool.answers(url) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert not preview_tool.answers(url)


# A real browser, when there is one


def real_browser() -> str:
    """A browser that starts and answers here, or a skip that says why not (env.try's
    toolchain has a Chromium on PATH that cannot start without its own libraries)."""
    try:
        binary = preview_tool.find_browser()
        preview_tool.Browser(binary, step_timeout=10).close()
    except preview_tool.PreviewError as missing:
        pytest.skip(f"no working browser for the real-browser tests: {missing}")
    return binary


PAGE = """<!doctype html><meta name="viewport" content="width=device-width">
<style>body { margin: 0; font: 16px sans-serif } @media (prefers-color-scheme: dark) {
body { background: #000; color: #fff } } .tall { height: 2400px }</style>
<button id="go" onclick="document.getElementById('out').textContent = 'clicked'">Go</button>
<input id="name"><p id="out">waiting</p><img src="missing.png"><div class="tall"></div>
<script>console.error("from the page"); setTimeout(() => { throw new Error("late") }, 0)</script>
"""


def test_a_real_browser_clicks_types_and_captures_a_full_page(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    binary = real_browser()
    monkeypatch.setenv("CARDEA_CHROMIUM", binary)
    page = tmp_path / "page.html"
    page.write_text(PAGE)
    monkeypatch.chdir(tmp_path)
    status = preview_tool.main(
        ["shot", str(page), "--width", "390", "--full", "--dark", "--click", "#go",
         "--type", "#name", "Ada", "--eval",
         "[document.getElementById('out').textContent, document.getElementById('name').value,"
         " getComputedStyle(document.body).backgroundColor, innerWidth]",
         "--out", "shots/page.png"]
    )  # fmt: skip
    printed = capsys.readouterr().out
    assert status == 0, printed
    assert 'eval: ["clicked", "Ada", "rgb(0, 0, 0)", 390]' in printed
    tiles = sorted((tmp_path / "shots").glob("page-*.png"))
    assert len(tiles) == 2  # about 2500 px tall at 390: two tiles under 1568 px each
    for tile in tiles:
        data = tile.read_bytes()
        assert data.startswith(PNG)
        width, height = int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
        assert width == 390 and height <= 1568
    assert "from the page" in printed
    assert "Error: late" in printed
    assert "missing.png" in printed.split("failed requests:")[1]


def test_a_real_browser_compares_two_images(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CARDEA_CHROMIUM", real_browser())
    monkeypatch.chdir(tmp_path)
    first, second = tmp_path / "a.html", tmp_path / "b.html"
    meta = '<meta name="viewport" content="width=device-width">'
    first.write_text(meta + "<body style='margin:0;background:#fff'><div style='height:300px'>")
    second.write_text(meta + "<body style='margin:0;background:#000'><div style='height:300px'>")
    assert preview_tool.main(["shot", str(first), "--width", "390", "--out", "a.png"]) == 0
    capsys.readouterr()
    status = preview_tool.main(["compare", "a.png", str(second), "--width", "390"])
    printed = capsys.readouterr().out
    assert status == 0, printed
    assert "100.0% of the overlapping 390x844 pixels differ" in printed
    shot = tmp_path / "artifacts" / "preview" / "compare-a-vs-b-390.png"
    assert shot.read_bytes().startswith(PNG)


@pytest.mark.loopback
def test_a_real_browser_shoots_the_teams_dashboard(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CARDEA_CHROMIUM", real_browser())
    shutil.copy(ROOT / preview_tool.DECLARATION, tmp_path)
    shutil.copytree(ROOT / "deploy" / "team-kit", tmp_path / "deploy" / "team-kit")
    monkeypatch.chdir(tmp_path)
    try:
        status = preview_tool.main(["shot", "/?team=running", "--full", "--wait-for", "h1"])
    finally:
        preview_tool.main(["stop"])
    printed = capsys.readouterr().out
    assert status == 0, printed
    assert "console errors: none" in printed and "uncaught exceptions: none" in printed
    assert "failed requests: none" in printed
    shots = list((tmp_path / "artifacts" / "preview").glob("team-running-1280*.png"))
    assert shots and all(s.read_bytes().startswith(PNG) for s in shots)


def test_a_browser_that_dies_at_start_is_reported_with_its_own_words(tmp_path: Path) -> None:
    script = tmp_path / "broken"
    script.write_text(f"#!{sys.executable}\nimport sys\nsys.exit('cannot open display')\n")
    script.chmod(0o755)
    with pytest.raises(preview_tool.PreviewError, match="did not start.*cannot open display"):
        preview_tool.Browser(str(script), step_timeout=5)


def test_the_repository_is_found_from_inside_it_or_from_the_workspace_home(
    tmp_path: Path,
) -> None:
    clone = tmp_path / "app"
    (clone / "web" / "pages").mkdir(parents=True)
    (clone / preview_tool.DECLARATION).write_text('{"servers": {}}')
    (tmp_path / "memory").mkdir()  # the workspace home holds other folders too
    assert preview_tool.repository(clone / "web" / "pages") == clone
    assert preview_tool.repository(tmp_path) == clone
    (tmp_path / "other").mkdir()
    (tmp_path / "other" / preview_tool.DECLARATION).write_text('{"servers": {}}')
    assert preview_tool.repository(tmp_path) == tmp_path  # two candidates: no guess


class _Opened:
    def __enter__(self) -> "_Opened":
        return self

    def __exit__(self, *exc: object) -> None:
        return None


def test_readiness_probe_never_uses_a_proxy_and_reads_any_http_answer_as_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import urllib.error
    import urllib.request

    seen: dict[str, Any] = {}

    class Opener:
        def __init__(self, outcome: Any) -> None:
            self.outcome = outcome

        def open(self, url: str, timeout: float) -> _Opened:
            seen["url"] = url
            if isinstance(self.outcome, BaseException):
                raise self.outcome
            return _Opened()

    def build(*handlers: urllib.request.BaseHandler) -> Opener:
        seen["handlers"] = handlers
        return Opener(seen["outcome"])

    monkeypatch.setattr(urllib.request, "build_opener", build)
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.invalid:3128")
    http403 = urllib.error.HTTPError("http://x/", 403, "no", Message(), None)
    for outcome, expected in ((None, True), (http403, True), (OSError("refused"), False)):
        seen["outcome"] = outcome
        assert preview_tool.answers("http://127.0.0.1:1/") is expected
    (handler,) = seen["handlers"]
    assert isinstance(handler, urllib.request.ProxyHandler)
    assert getattr(handler, "proxies", None) == {}


class _Process:
    pid = 4242

    def __init__(self, exits: int | None) -> None:
        self.exits = exits

    def poll(self) -> int | None:
        return self.exits


def test_start_records_a_server_once_its_probe_answers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    probes: list[str] = []

    def answers(url: str, timeout: float = 1.0) -> bool:
        probes.append(url)
        return len(probes) >= 3

    monkeypatch.setattr(preview_tool, "answers", answers)
    monkeypatch.setattr(preview_tool, "free_port", lambda: 5555)
    monkeypatch.setattr(preview_tool, "state_dir", lambda root: tmp_path)
    monkeypatch.setattr(preview_tool, "command", lambda root, server, port: ["server"])
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: _Process(None))
    recorded = preview_tool.start(tmp_path, "teams", {"ready": "/livez"})
    assert recorded["url"] == "http://127.0.0.1:5555/" and recorded["pid"] == 4242
    assert probes == ["http://127.0.0.1:5555/livez"] * 3
    assert json.loads((tmp_path / "teams.json").read_text())["port"] == 5555


def test_start_reports_a_server_that_exits_before_answering_with_its_log(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(preview_tool, "answers", lambda url, timeout=1.0: False)
    monkeypatch.setattr(preview_tool, "free_port", lambda: 5555)
    monkeypatch.setattr(preview_tool, "state_dir", lambda root: tmp_path)
    monkeypatch.setattr(preview_tool, "command", lambda root, server, port: ["server"])

    def popen(argv: list[str], **kw: Any) -> _Process:
        kw["stdout"].write(b"boom: bad config\n")
        return _Process(1)

    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setattr(os, "killpg", lambda pid, sig: None)
    with pytest.raises(preview_tool.PreviewError, match="(?s)did not start.*boom: bad config"):
        preview_tool.start(tmp_path, "teams", {})


@pytest.mark.loopback
def test_shots_takes_every_route_and_mock_at_every_declared_width(
    fake: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "docs" / "mocks").mkdir(parents=True)
    (tmp_path / "docs" / "mocks" / "x.html").write_text("<p>mock</p>")
    (tmp_path / "index.html").write_text("<p>home</p>")
    (tmp_path / preview_tool.DECLARATION).write_text(
        json.dumps(
            {
                "servers": {
                    "web": {
                        "command": ["{python}", "-m", "http.server", "{port}", "-b", "127.0.0.1"],
                        "routes": ["/", "/index.html"],
                    }
                },
                "mocks": "docs/mocks",
                "dark": True,
            }
        )
    )
    monkeypatch.chdir(tmp_path)
    try:
        status = preview_tool.main(["shots"])
    finally:
        preview_tool.main(["stop"])
    printed = capsys.readouterr().out
    assert status == 0, printed
    files = sorted(p.name for p in (tmp_path / "screenshots").glob("*.png"))
    # 3 targets x 2 default widths x light and dark = 12 shots, all within the file budget.
    assert len(files) == 12 and "screenshots: PASS" in printed
    assert any("-390-dark.png" in f for f in files) and any("-1280.png" in f for f in files)
    assert "0 failed, 0 skipped" in (tmp_path / "screenshots" / "index.txt").read_text()


@pytest.mark.loopback
def test_shots_stays_inside_the_artifact_budget_and_says_what_it_skipped(
    fake: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    routes = [f"/page{n}" for n in range(12)]
    (tmp_path / preview_tool.DECLARATION).write_text(
        json.dumps(
            {
                "servers": {
                    "web": {
                        "command": ["{python}", "-m", "http.server", "{port}", "-b", "127.0.0.1"],
                        "routes": routes,
                    }
                },
                "widths": [390, 1280],
            }
        )
    )
    monkeypatch.chdir(tmp_path)
    try:
        status = preview_tool.main(["shots", "--out", "shots"])
    finally:
        preview_tool.main(["stop"])
    printed = capsys.readouterr().out
    assert status == 0, printed  # the server answers 404 for these; the page is still shot
    assert len(list((tmp_path / "shots").glob("*.png"))) == preview_tool.SHOT_FILES
    assert printed.count("skipped (artifact budget)") == 24 - preview_tool.SHOT_FILES


def test_shots_without_anything_to_shoot_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / preview_tool.DECLARATION).write_text('{"widths": [390, 1280]}')
    monkeypatch.chdir(tmp_path)
    assert preview_tool.main(["shots"]) == 1
