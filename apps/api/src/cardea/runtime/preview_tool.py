"""cardea-preview: see a UI change in seconds, inside the workspace (ADR-037 amendment 2026-12-05).

usage:
  cardea-preview serve [NAME]     start the repository's preview server(s) on a free loopback
                                  port from this checkout; prints each URL and its routes
  cardea-preview restart [NAME]   stop and start again (after a change to server code)
  cardea-preview stop [NAME]      stop the preview server(s) this checkout started
  cardea-preview status           servers, routes and mock pages the repository declares
  cardea-preview shot TARGET [STEP...] [OPTIONS]
                                  open TARGET in headless Chromium, run the steps in order,
                                  then save a PNG screenshot and print its path(s), the page's
                                  console errors, uncaught exceptions and failed requests
  cardea-preview shots [--out DIR]
                                  shoot every declared route (and every mock page) full page at
                                  each declared width, as `env.try`'s built-in screenshots
                                  scenario does; see below
  cardea-preview compare A B [--width N] [--dark] [--no-diff] [--out FILE]
                                  A and B rendered full page at the same width, side by side
                                  (stacked at desktop widths), with a difference view (black
                                  where the two are identical) and the share of pixels that
                                  differ

TARGET (and A, B): a route of a preview server (`/`, `/?team=paused`; the server named by
--server, else the first declared one, started if it is not running), a file (an HTML page
such as docs/mocks/x.html, or a PNG/JPEG/GIF/WebP/SVG image), or an http(s):// URL on
127.0.0.1. Only loopback is reachable.

shot options (steps run in the order given):
  --width N        viewport width in CSS px (default 1280; 390 for a phone)
  --height N       viewport height (default 844 at phone widths, 800 otherwise)
  --full           the whole page, cut into tiles of at most 1568 px on the long edge
  --dark           prefers-color-scheme: dark
  --server NAME    which declared server a route belongs to
  --out FILE       where to write the PNG (default ./artifacts/preview/<name>.png)
  --timeout S      per-step timeout in seconds (default 15)
  --wait MS        step: wait MS milliseconds
  --wait-for SEL   step: wait until a CSS selector matches
  --click SEL      step: click the element's centre (scrolled into view)
  --hover SEL      step: move the mouse over the element
  --type SEL TEXT  step: focus the element and type TEXT
  --press KEY      step: press a key (Enter, Tab, Escape, ArrowDown, a, ...)
  --eval JS        step: evaluate JS in the page and print the result

Open the PNGs with your file-reading tool to see them. A failed step stops the steps that
follow, still takes the screenshot and exits 1. The browser is started for each call and
closed after it; its profile lives in a temporary directory that is removed.

The repository declares its servers in `cardea-preview.json` at its root:

  {"servers": {"NAME": {"command": ["{python}", "app.py", "--port", "{port}", "{fixtures}"],
                        "fixtures": {"glob": "data/fixture*.json", "arg": "{name}={path}",
                                     "names": {"fixture.json": "default"}},
                        "ready": "/", "routes": ["/", "/?team=x"]}},
   "mocks": "docs/mocks",
   "widths": [390, 1280], "dark": false}

`shots` (and the `screenshots` scenario kind of env.try) takes `widths` (CSS px, default 390
and 1280) and `dark` (also shoot with prefers-color-scheme: dark, default false) from the
file, starts every server on the loopback, and writes one PNG per mock page and width (these
first), then per route and width, to --out (default `screenshots`) plus `index.txt`, within
env.try's artifact limits (16 files, 512 KiB each, 2 MiB in all; what does not fit is listed as skipped).

`{python}` is this Python, `{port}` the free port, `{root}` the checkout, `{fixtures}` one
argument per file matching the glob (sorted; NAME is the file name without the glob's
literal prefix and suffix, or from `names`). CARDEA_CHROMIUM overrides the browser path.

Standard library only: the workspace has no package index. Chromium is driven over the
DevTools protocol on a pipe (`--remote-debugging-pipe`: fd 3 in, fd 4 out, one JSON message
per NUL-terminated frame).
"""

import base64
import contextlib
import fcntl
import fnmatch
import hashlib
import html
import json
import os
import re
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

DECLARATION = "cardea-preview.json"
STATE = "cardea-preview"
OUT = Path("artifacts") / "preview"
BROWSERS = (
    "/usr/lib/chromium/chromium",
    "chromium",
    "chromium-browser",
    "google-chrome",
    "google-chrome-stable",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
)
# The long edge of one screenshot tile: a model sees an image up to about this size whole.
TILE = 1568
MAX_PAGE = 12000
PHONE = 600
STEP_TIMEOUT = 15.0
LAUNCH_TIMEOUT = 20.0
CALL_DEADLINE = 180.0
SERVER_START = 20.0
IMAGES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg"}
REPORTED = 20
# One tab, one renderer, no extensions, no caches to speak of, nothing beyond loopback: the
# browser shares the session's memory budget (ADR-037 amendment 2026-12-05).
FLAGS = (
    "--headless",
    "--no-sandbox",  # the session's own sandbox confines it; Chromium's cannot nest inside
    "--disable-gpu",
    "--disable-dev-shm-usage",
    "--no-first-run",
    "--no-default-browser-check",
    "--no-zygote",
    "--remote-debugging-pipe",
    "--disable-extensions",
    "--disable-background-networking",
    "--disable-component-update",
    "--disable-default-apps",
    "--disable-sync",
    "--disable-breakpad",
    "--disable-crash-reporter",
    "--disable-features=site-per-process,IsolateOrigins,Translate,MediaRouter,"
    "OptimizationHints,AutofillServerCommunication,CalculateNativeWinOcclusion",
    "--renderer-process-limit=1",
    # Not --in-process-gpu: it saves a process, but Chromium 158 on Linux then never produces
    # a frame, so input, layout metrics and screenshots hang (seen on the CI runner).
    "--disk-cache-size=1048576",
    "--media-cache-size=1048576",
    "--mute-audio",
    "--hide-scrollbars",
    "--no-proxy-server",
    "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1, EXCLUDE localhost",
    "--js-flags=--max-old-space-size=192",
)
KEYS: dict[str, tuple[str, str, int, str]] = {
    "Enter": ("Enter", "Enter", 13, "\r"),
    "Tab": ("Tab", "Tab", 9, ""),
    "Escape": ("Escape", "Escape", 27, ""),
    "Backspace": ("Backspace", "Backspace", 8, ""),
    "Delete": ("Delete", "Delete", 46, ""),
    "Space": (" ", "Space", 32, " "),
    "ArrowUp": ("ArrowUp", "ArrowUp", 38, ""),
    "ArrowDown": ("ArrowDown", "ArrowDown", 40, ""),
    "ArrowLeft": ("ArrowLeft", "ArrowLeft", 37, ""),
    "ArrowRight": ("ArrowRight", "ArrowRight", 39, ""),
    "Home": ("Home", "Home", 36, ""),
    "End": ("End", "End", 35, ""),
    "PageUp": ("PageUp", "PageUp", 33, ""),
    "PageDown": ("PageDown", "PageDown", 34, ""),
}


class PreviewError(Exception):
    """A problem to report on one line; the command exits non-zero."""


class ProtocolError(PreviewError):
    """The browser answered a command with an error, closed its pipe or timed out."""


# --- the DevTools protocol over a pipe --------------------------------------------------


class Pipe:
    """NUL-delimited JSON messages over two file descriptors (Chromium's
    `--remote-debugging-pipe`): `write_fd` is the browser's fd 3, `read_fd` its fd 4."""

    def __init__(self, read_fd: int, write_fd: int) -> None:
        self.read_fd = read_fd
        self.write_fd = write_fd
        self.buffer = b""
        self.closed = False

    def send(self, message: dict[str, Any]) -> None:
        data = json.dumps(message, separators=(",", ":")).encode() + b"\0"
        try:
            while data:
                data = data[os.write(self.write_fd, data) :]
        except OSError as error:
            raise ProtocolError(f"browser pipe closed ({error.strerror})") from None

    def receive(self, timeout: float) -> dict[str, Any] | None:
        """The next message, or None when none arrived within `timeout` seconds."""
        deadline = time.monotonic() + timeout
        while b"\0" not in self.buffer:
            if self.closed:
                raise ProtocolError("browser closed its pipe")
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            ready, _, _ = select.select([self.read_fd], [], [], left)
            if not ready:
                return None
            chunk = os.read(self.read_fd, 1 << 20)
            if not chunk:
                self.closed = True
            self.buffer += chunk
        frame, _, self.buffer = self.buffer.partition(b"\0")
        try:
            message = json.loads(frame)
        except ValueError:
            raise ProtocolError("browser sent a frame that is not JSON") from None
        if not isinstance(message, dict):
            raise ProtocolError("browser sent a frame that is not an object")
        return message


class Session:
    """Commands and events of one DevTools connection; `session_id` targets a page."""

    def __init__(self, pipe: Pipe, on_event: Callable[[dict[str, Any]], None]) -> None:
        self.pipe = pipe
        self.on_event = on_event
        self.next_id = 0
        self.session_id: str | None = None

    def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        timeout: float = STEP_TIMEOUT,
        browser: bool = False,
    ) -> dict[str, Any]:
        self.next_id += 1
        ident = self.next_id
        message: dict[str, Any] = {"id": ident, "method": method, "params": params or {}}
        if self.session_id and not browser:
            message["sessionId"] = self.session_id
        self.pipe.send(message)
        deadline = time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            reply = self.pipe.receive(left) if left > 0 else None
            if reply is None:
                raise ProtocolError(f"{method}: no answer within {timeout:.0f}s")
            if reply.get("id") == ident:
                if "error" in reply:
                    error = reply["error"]
                    raise ProtocolError(f"{method}: {error.get('message', error)}")
                result = reply.get("result", {})
                return result if isinstance(result, dict) else {}
            if "method" in reply:
                self.on_event(reply)

    def pump(self, seconds: float) -> None:
        """Handle events for `seconds`."""
        deadline = time.monotonic() + seconds
        while (left := deadline - time.monotonic()) > 0:
            message = self.pipe.receive(left)
            if message is not None and "method" in message:
                self.on_event(message)


def make_pipes() -> tuple[tuple[int, int], tuple[int, int]]:
    """(browser reads, we write) and (we read, browser writes), each fd numbered 10 or more
    so that placing them at 3 and 4 in the child cannot clobber one another."""
    pairs = []
    for _ in range(2):
        low = os.pipe()
        high = tuple(fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, 10) for fd in low)
        for fd in low:
            os.close(fd)
        pairs.append((high[0], high[1]))
    return pairs[0], pairs[1]


def find_browser() -> str:
    override = os.environ.get("CARDEA_CHROMIUM")
    if override:
        if Path(override).is_file() and os.access(override, os.X_OK):
            return override
        raise PreviewError(f"CARDEA_CHROMIUM={override} is not an executable file")
    for name in BROWSERS:
        path = name if name.startswith("/") else shutil.which(name)
        if path and Path(path).is_file() and os.access(path, os.X_OK):
            return path
    raise PreviewError(
        "no Chromium found (looked for /usr/lib/chromium/chromium, chromium, google-chrome): "
        "the host needs Debian's `chromium` package, or set CARDEA_CHROMIUM to a browser"
    )


def group_memory(pgid: int) -> int:
    """Bytes the browser's processes use now. On Linux their summed anonymous and shared
    memory (proportional set size, shared pages counted once): what a memory limit holds
    against them, as mapped files are reclaimable page cache. Elsewhere their summed RSS
    from `ps`, an overestimate."""
    proc = Path("/proc")
    if (proc / "self" / "smaps_rollup").exists():
        total = 0
        for entry in proc.iterdir():
            if not entry.name.isdigit():
                continue
            try:
                fields = (entry / "stat").read_text().rsplit(")", 1)[1].split()
                if int(fields[2]) != pgid:
                    continue
                rollup = dict(
                    (line.split(":")[0], int(line.split()[1]) * 1024)
                    for line in (entry / "smaps_rollup").read_text().splitlines()[1:]
                )
                if "Pss_Anon" in rollup:
                    total += rollup["Pss_Anon"] + rollup.get("Pss_Shmem", 0)
                else:
                    total += rollup.get("Pss", 0)
            except (OSError, ValueError, IndexError):
                continue
        return total
    try:
        listing = subprocess.run(
            ["ps", "-A", "-o", "pgid=,rss="], capture_output=True, text=True, timeout=5
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return 0
    return sum(
        int(rss) * 1024
        for group, rss in (line.split() for line in listing.splitlines() if line.strip())
        if group == str(pgid)
    )


# Page scripts; SELECTOR is replaced by a JSON string.
CENTRE = (
    "(() => {const e = document.querySelector(SELECTOR); if (!e) return null;"
    " e.scrollIntoView({block: 'center', inline: 'center'});"
    " const r = e.getBoundingClientRect();"
    " return [r.x + r.width / 2, r.y + r.height / 2]})()"
)
FOCUS = (
    "(() => {const e = document.querySelector(SELECTOR); if (!e) return false; e.focus();"
    " if ('selectionStart' in e && typeof e.value === 'string') {try {"
    " e.selectionStart = e.selectionEnd = e.value.length} catch (x) {}} return true})()"
)


class Browser:
    """One headless Chromium with one tab, for one command; `close` ends every process."""

    def __init__(self, binary: str, step_timeout: float = STEP_TIMEOUT) -> None:
        self.step_timeout = step_timeout
        self.profile = tempfile.mkdtemp(prefix="cardea-preview-")
        (to_browser_r, to_browser_w), (from_browser_r, from_browser_w) = make_pipes()

        def place() -> None:  # in the child, before exec: the browser's fd 3 and fd 4
            os.dup2(to_browser_r, 3)
            os.dup2(from_browser_w, 4)

        errors = open(Path(self.profile) / "stderr.log", "wb")  # noqa: SIM115 (closed below)
        try:
            self.process = subprocess.Popen(
                [binary, *FLAGS, f"--user-data-dir={self.profile}", "about:blank"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=errors,
                close_fds=False,  # our other descriptors are close-on-exec (PEP 446)
                preexec_fn=place,
                start_new_session=True,
            )
        except OSError as error:
            shutil.rmtree(self.profile, ignore_errors=True)
            raise PreviewError(f"could not start {binary}: {error.strerror}") from None
        finally:
            errors.close()
            os.close(to_browser_r)
            os.close(from_browser_w)
        self.pipe = Pipe(from_browser_r, to_browser_w)
        self.session = Session(self.pipe, self.event)
        self.peak = 0
        self.sampled = 0.0
        self.console: list[str] = []
        self.exceptions: list[str] = []
        self.failed: list[str] = []
        self.inflight: dict[str, str] = {}
        self.urls: dict[str, str] = {}
        self.loaded = False
        self.navigating = False
        try:
            self.attach()
        except ProtocolError as error:
            log = Path(self.profile) / "stderr.log"
            said = log.read_text(errors="replace")[-800:] if log.is_file() else ""
            self.close()
            raise PreviewError(f"the browser did not start ({error}): {said.strip()}") from None
        except BaseException:
            self.close()
            raise

    def attach(self) -> None:
        targets = self.session.call("Target.getTargets", timeout=LAUNCH_TIMEOUT, browser=True).get(
            "targetInfos", []
        )
        page = next((t for t in targets if t.get("type") == "page"), None)
        if page is None:
            page = self.session.call("Target.createTarget", {"url": "about:blank"}, browser=True)
        attached = self.session.call(
            "Target.attachToTarget", {"targetId": page["targetId"], "flatten": True}, browser=True
        )
        self.session.session_id = attached["sessionId"]
        for domain in ("Page", "Runtime", "Network", "Log"):
            self.session.call(f"{domain}.enable")
        self.session.call("Network.setCacheDisabled", {"cacheDisabled": True})

    def event(self, message: dict[str, Any]) -> None:
        method, params = message.get("method", ""), message.get("params", {})
        if message.get("sessionId") != self.session.session_id:
            return
        if method == "Runtime.consoleAPICalled" and params.get("type") in ("error", "assert"):
            text = " ".join(_remote_text(a) for a in params.get("args", []))
            self.console.append(text[:500])
        elif method == "Runtime.exceptionThrown":
            details = params.get("exceptionDetails", {})
            exception = details.get("exception", {})
            text = exception.get("description") or details.get("text", "exception")
            self.exceptions.append(str(text)[:800])
        elif method == "Log.entryAdded":
            entry = params.get("entry", {})
            if entry.get("level") == "error" and entry.get("source") not in ("network", "console"):
                self.console.append(f"[{entry.get('source')}] {entry.get('text', '')}"[:500])
        elif method == "Network.requestWillBeSent":
            ident = params.get("requestId", "")
            url = params.get("request", {}).get("url", "")
            self.urls[ident] = url
            if not url.startswith("data:"):
                self.inflight[ident] = url
        elif method == "Network.responseReceived":
            response = params.get("response", {})
            if int(response.get("status", 0)) >= 400:
                self.failed.append(f"{response.get('status')} {response.get('url', '')}"[:300])
        elif method in ("Network.loadingFinished", "Network.loadingFailed"):
            url = self.inflight.pop(params.get("requestId", ""), None)
            if method == "Network.loadingFailed" and not params.get("canceled"):
                where = url or self.urls.get(params.get("requestId", ""), "")
                self.failed.append(f"{params.get('errorText', 'failed')} {where}"[:300])
        elif method == "Page.loadEventFired":
            self.loaded = True
        elif method == "Page.frameStartedLoading":
            self.navigating = True
        elif method == "Page.frameStoppedLoading":
            self.navigating = False
        now = time.monotonic()
        if now - self.sampled > 0.25:
            self.sample()

    def sample(self) -> None:
        self.sampled = time.monotonic()
        self.peak = max(self.peak, group_memory(self.process.pid))

    def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        return self.session.call(method, params, timeout=self.step_timeout)

    def settle(self, quiet: float = 0.3, cap: float = 5.0) -> None:
        """Wait until a started navigation has loaded and no request has been in flight for
        `quiet` seconds, at most `cap` seconds."""
        deadline = time.monotonic() + cap
        calm_since = time.monotonic()
        while time.monotonic() < deadline:
            self.session.pump(0.05)
            if self.inflight or self.navigating:
                calm_since = time.monotonic()
            elif time.monotonic() - calm_since >= quiet:
                return

    def viewport(self, width: int, height: int, dark: bool) -> None:
        self.call(
            "Emulation.setDeviceMetricsOverride",
            {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": width < PHONE},
        )
        scheme = "dark" if dark else "light"
        self.call(
            "Emulation.setEmulatedMedia",
            {"features": [{"name": "prefers-color-scheme", "value": scheme}]},
        )

    def open(self, url: str) -> None:
        self.loaded = False
        self.inflight.clear()
        result = self.call("Page.navigate", {"url": url})
        if result.get("errorText"):
            raise PreviewError(f"could not open {url}: {result['errorText']}")
        deadline = time.monotonic() + self.step_timeout
        while not self.loaded:
            if time.monotonic() > deadline:
                raise PreviewError(f"{url} did not finish loading in {self.step_timeout:.0f}s")
            self.session.pump(0.05)
        self.settle()

    def evaluate(self, expression: str) -> Any:
        result = self.call(
            "Runtime.evaluate",
            {"expression": expression, "awaitPromise": True, "returnByValue": True},
        )
        if "exceptionDetails" in result:
            details = result["exceptionDetails"]
            text = details.get("exception", {}).get("description") or details.get("text")
            raise PreviewError(f"script error: {str(text)[:300]}")
        return result.get("result", {}).get("value")

    def centre(self, selector: str) -> tuple[float, float]:
        script = CENTRE.replace("SELECTOR", json.dumps(selector))
        deadline = time.monotonic() + self.step_timeout
        while True:
            found = self.evaluate(script)
            if found:
                return float(found[0]), float(found[1])
            if time.monotonic() > deadline:
                raise PreviewError(f"no element matches {selector!r}")
            self.session.pump(0.1)

    def mouse(self, kind: str, x: float, y: float, clicks: int = 0) -> None:
        params: dict[str, Any] = {"type": kind, "x": x, "y": y}
        if kind != "mouseMoved":
            params |= {"button": "left", "clickCount": clicks, "buttons": 1}
        self.call("Input.dispatchMouseEvent", params)

    def step(self, kind: str, args: list[str]) -> str:
        """Run one step; returns what to print about it (empty for nothing)."""
        if kind == "wait":
            self.session.pump(int(args[0]) / 1000)
        elif kind == "wait-for":
            self.centre(args[0])
        elif kind in ("click", "hover"):
            x, y = self.centre(args[0])
            self.mouse("mouseMoved", x, y)
            if kind == "click":
                self.mouse("mousePressed", x, y, 1)
                self.mouse("mouseReleased", x, y, 1)
        elif kind == "type":
            focused = self.evaluate(FOCUS.replace("SELECTOR", json.dumps(args[0])))
            if not focused:
                raise PreviewError(f"no element matches {args[0]!r}")
            self.call("Input.insertText", {"text": args[1]})
        elif kind == "press":
            self.press(args[0])
        elif kind == "eval":
            value = self.evaluate(args[0])
            return "eval: " + json.dumps(value)[:2000]
        self.settle()
        return ""

    def press(self, name: str) -> None:
        if name in KEYS:
            key, code, number, text = KEYS[name]
        elif len(name) == 1:
            key, code, number, text = name, "", ord(name.upper()), name
        else:
            raise PreviewError(f"unknown key {name!r}: use one of {', '.join(KEYS)} or a character")
        down: dict[str, Any] = {
            "type": "keyDown" if text else "rawKeyDown",
            "key": key,
            "code": code,
            "windowsVirtualKeyCode": number,
        }
        if text:
            down["text"] = text
        self.call("Input.dispatchKeyEvent", down)
        self.call(
            "Input.dispatchKeyEvent",
            {"type": "keyUp", "key": key, "code": code, "windowsVirtualKeyCode": number},
        )

    def measure(self) -> tuple[int, int]:
        metrics = self.call("Page.getLayoutMetrics")
        size = metrics.get("cssContentSize") or metrics.get("contentSize") or {}
        return int(size.get("width", 0)), int(size.get("height", 0))

    def capture(self, x: int, y: int, width: int, height: int, scale: float) -> bytes:
        shot = self.call(
            "Page.captureScreenshot",
            {
                "format": "png",
                "captureBeyondViewport": True,
                "clip": {"x": x, "y": y, "width": width, "height": height, "scale": scale},
            },
        )
        return base64.b64decode(shot["data"])

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self.sample()
        with contextlib.suppress(Exception):
            self.session.session_id = None
            self.pipe.send({"id": 0, "method": "Browser.close", "params": {}})
            self.process.wait(timeout=3)
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(self.process.pid, signal.SIGKILL)
        with contextlib.suppress(subprocess.TimeoutExpired):
            self.process.wait(timeout=5)
        for fd in (self.pipe.read_fd, self.pipe.write_fd):
            with contextlib.suppress(OSError):
                os.close(fd)
        shutil.rmtree(self.profile, ignore_errors=True)


def _remote_text(arg: dict[str, Any]) -> str:
    if "value" in arg:
        return str(arg["value"])
    return str(arg.get("description") or arg.get("type", ""))


# --- the repository's declaration and its servers ----------------------------------------


def repository(start: Path | None = None) -> Path:
    """The checkout's root: the nearest directory upwards holding the declaration, else
    git's top level, else the one repository below the current directory that declares
    servers (the workspace's home holds the clones), else the current directory."""
    here = (start or Path.cwd()).resolve()
    for folder in (here, *here.parents):
        if (folder / DECLARATION).is_file():
            return folder
    found = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=here,
        capture_output=True,
        text=True,
        check=False,
    )
    if found.returncode == 0:
        return Path(found.stdout.strip())
    below = [path.parent for path in here.glob(f"*/{DECLARATION}") if path.is_file()]
    return below[0] if len(below) == 1 else here


def declaration(root: Path) -> dict[str, Any]:
    path = root / DECLARATION
    if not path.is_file():
        return {"servers": {}}
    try:
        declared = json.loads(path.read_text())
    except ValueError as error:
        raise PreviewError(f"{DECLARATION}: not valid JSON ({error})") from None
    if not isinstance(declared, dict) or not isinstance(declared.get("servers", {}), dict):
        raise PreviewError(f'{DECLARATION}: expected {{"servers": {{NAME: {{...}}}}}}')
    for name, server in declared.get("servers", {}).items():
        command = server.get("command") if isinstance(server, dict) else None
        if not (isinstance(command, list) and command and all(isinstance(a, str) for a in command)):
            raise PreviewError(f"{DECLARATION}: server {name!r} needs a command (list of strings)")
    declared.setdefault("servers", {})
    return declared


def fixtures(root: Path, spec: dict[str, Any] | None) -> list[tuple[str, Path]]:
    """(name, path) for every file matching the declared glob, sorted by file name."""
    if not spec:
        return []
    pattern = str(spec["glob"])
    folder, _, file_glob = pattern.rpartition("/")
    prefix, _, rest = file_glob.partition("*")
    suffix = rest.rpartition("*")[2] if "*" in rest else rest
    names = spec.get("names") or {}
    found = []
    for path in sorted((root / folder).glob(file_glob)):
        if not path.is_file() or not fnmatch.fnmatch(path.name, file_glob):
            continue
        middle = path.name[len(prefix) : len(path.name) - len(suffix) or None].strip(".-_")
        name = names.get(path.name) or middle or path.stem
        found.append((name, path))
    return found


def command(root: Path, server: dict[str, Any], port: int) -> list[str]:
    values = {"{python}": sys.executable, "{port}": str(port), "{root}": str(root)}
    spec = server.get("fixtures")
    argument = str((spec or {}).get("arg", "{path}"))
    out: list[str] = []
    for part in server["command"]:
        if part == "{fixtures}":
            out += [
                argument.replace("{name}", name).replace("{path}", str(path))
                for name, path in fixtures(root, spec)
            ]
            continue
        for key, value in values.items():
            part = part.replace(key, value)
        out.append(part)
    return out


def state_dir(root: Path) -> Path:
    """Where this checkout's running servers are recorded: inside its git directory, so it
    is never committed (a scratch directory when the root is not a git checkout)."""
    found = subprocess.run(
        ["git", "rev-parse", "--git-path", STATE],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    if found.returncode == 0:
        folder = (root / found.stdout.strip()).resolve()
    else:
        digest = hashlib.sha256(str(root).encode()).hexdigest()[:16]
        folder = Path(tempfile.gettempdir()) / f"{STATE}-{digest}"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def answers(url: str, timeout: float = 1.0) -> bool:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=timeout):
            return True
    except urllib.error.HTTPError:
        return True
    except OSError:
        return False


def running(root: Path, name: str) -> dict[str, Any] | None:
    """The recorded server `name`, if its process is alive and still answers."""
    path = state_dir(root) / f"{name}.json"
    try:
        recorded = json.loads(path.read_text())
        os.kill(int(recorded["pid"]), 0)
    except (OSError, ValueError, KeyError):
        path.unlink(missing_ok=True)
        return None
    if not answers(recorded["url"] + recorded.get("ready", "/").lstrip("/")):
        return None
    return dict(recorded)


def start(root: Path, name: str, server: dict[str, Any]) -> dict[str, Any]:
    port = free_port()
    argv = command(root, server, port)
    log = state_dir(root) / f"{name}.log"
    with log.open("wb") as output:
        process = subprocess.Popen(
            argv,
            cwd=root,
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    url = f"http://127.0.0.1:{port}/"
    ready = str(server.get("ready", "/"))
    deadline = time.monotonic() + SERVER_START
    while not answers(url + ready.lstrip("/"), timeout=0.5):
        if process.poll() is not None or time.monotonic() > deadline:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            tail = log.read_text(errors="replace")[-1500:]
            raise PreviewError(f"server {name!r} did not start:\n{tail}")
        time.sleep(0.1)
    recorded = {"name": name, "pid": process.pid, "port": port, "url": url, "ready": ready}
    (state_dir(root) / f"{name}.json").write_text(json.dumps(recorded))
    return recorded


def stop(root: Path, name: str) -> bool:
    path = state_dir(root) / f"{name}.json"
    try:
        pid = int(json.loads(path.read_text())["pid"])
    except (OSError, ValueError, KeyError):
        return False
    path.unlink(missing_ok=True)
    # Only the process group this tool started (its own session) is signalled.
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, signal.SIGTERM)
        for _ in range(30):
            os.kill(pid, 0)
            time.sleep(0.1)
        os.killpg(pid, signal.SIGKILL)
    return True


def chosen(declared: dict[str, Any], name: str | None) -> list[str]:
    servers = list(declared["servers"])
    if name is None:
        return servers
    if name not in declared["servers"]:
        raise PreviewError(f"no server {name!r} in {DECLARATION} (declared: {servers or 'none'})")
    return [name]


def ensure(root: Path, declared: dict[str, Any], name: str | None) -> dict[str, Any]:
    """The running server for a route, started if needed."""
    names = chosen(declared, name)
    if not names:
        raise PreviewError(f"a route needs a server, and {root / DECLARATION} declares none")
    found = running(root, names[0])
    if found is None:
        found = start(root, names[0], declared["servers"][names[0]])
        print(f"started {names[0]} at {found['url']}", file=sys.stderr)
    return found


# --- commands ---------------------------------------------------------------------------


def serve(args: list[str], restart: bool = False) -> int:
    root = repository()
    declared = declaration(root)
    names = chosen(declared, args[0] if args else None)
    if not names:
        raise PreviewError(f"{root / DECLARATION} declares no server")
    for name in names:
        server = declared["servers"][name]
        if restart:
            stop(root, name)
        found = running(root, name)
        note = " (already running; `cardea-preview restart` after server-code changes)"
        if found is None:
            found, note = start(root, name, server), ""
        print(f"{name}: {found['url']}{note}")
        for route in server.get("routes", []):
            print(f"  {found['url'].rstrip('/')}{route}")
    return 0


def stop_command(args: list[str]) -> int:
    root = repository()
    declared = declaration(root)
    for name in chosen(declared, args[0] if args else None):
        print(f"{name}: {'stopped' if stop(root, name) else 'not running'}")
    return 0


def status(_: list[str]) -> int:
    root = repository()
    declared = declaration(root)
    print(f"repository: {root} ({DECLARATION}: {'yes' if declared['servers'] else 'none'})")
    for name, server in declared["servers"].items():
        found = running(root, name)
        print(f"{name}: {found['url'] if found else 'stopped'}")
        for route in server.get("routes", []):
            print(f"  route {route}")
        for fixture, path in fixtures(root, server.get("fixtures")):
            print(f"  fixture {fixture} = {path.relative_to(root)}")
    mocks = declared.get("mocks")
    if mocks and (root / mocks).is_dir():
        for page in sorted((root / mocks).glob("*.htm*")):
            print(f"mock {page.relative_to(root)}")
    return 0


class Request:
    """A parsed `shot` or `compare` command line."""

    def __init__(self) -> None:
        self.targets: list[str] = []
        self.steps: list[tuple[str, list[str]]] = []
        self.width = 1280
        self.height = 0
        self.full = False
        self.dark = False
        self.diff = True
        self.server: str | None = None
        self.out: Path | None = None
        self.timeout = STEP_TIMEOUT


ARITY = {"wait": 1, "wait-for": 1, "click": 1, "hover": 1, "type": 2, "press": 1, "eval": 1}


def parse(args: list[str], steps: bool) -> Request:
    request = Request()
    index = 0

    def take(count: int, option: str) -> list[str]:
        nonlocal index
        values = args[index + 1 : index + 1 + count]
        if len(values) < count:
            raise PreviewError(f"{option} needs {count} value{'s' if count > 1 else ''}")
        index += count
        return values

    while index < len(args):
        token = args[index]
        option = token[2:] if token.startswith("--") else ""
        if option in ("width", "height"):
            value = take(1, token)[0]
            if not value.isdigit() or not 100 <= int(value) <= 4000:
                raise PreviewError(f"{token} takes a number of CSS px from 100 to 4000")
            setattr(request, option, int(value))
        elif option in ("full", "dark"):
            setattr(request, option, True)
        elif option == "no-diff":
            request.diff = False
        elif option == "server":
            request.server = take(1, token)[0]
        elif option == "out":
            request.out = Path(take(1, token)[0])
        elif option == "timeout":
            value = take(1, token)[0]
            try:
                request.timeout = max(1.0, min(float(value), 120.0))
            except ValueError:
                raise PreviewError("--timeout takes seconds") from None
        elif steps and option in ARITY:
            values = take(ARITY[option], token)
            if option == "wait" and not values[0].isdigit():
                raise PreviewError("--wait takes milliseconds")
            request.steps.append((option, values))
        elif token.startswith("--"):
            raise PreviewError(f"unknown option {token} (see cardea-preview --help)")
        else:
            request.targets.append(token)
        index += 1
    if not request.height:
        request.height = 844 if request.width < PHONE else 800
    return request


def resolve(target: str, root: Path, declared: dict[str, Any], server: str | None) -> str:
    """A URL the browser can open for a route, a file or a loopback URL."""
    if re.match(r"^(https?|file)://", target):
        return target
    path = Path(target)
    if path.is_file():
        return path.resolve().as_uri()
    if target.startswith(("/", "?")):
        base = str(ensure(root, declared, server)["url"]).rstrip("/")
        return base + "/" + target.lstrip("/")
    raise PreviewError(f"{target}: not a file, a route (starting with /) or a URL")


def slug(target: str) -> str:
    if Path(target).is_file():
        return Path(target).stem
    cleaned = re.sub(r"^https?://[^/]+", "", target)
    cleaned = re.sub(r"[^A-Za-z0-9]+", "-", cleaned).strip("-")
    return cleaned[:60] or "root"


def output_path(request: Request, name: str) -> Path:
    if request.out is not None:
        request.out.parent.mkdir(parents=True, exist_ok=True)
        return request.out
    folder = OUT
    folder.mkdir(parents=True, exist_ok=True)
    exclude_outputs()
    return folder / f"{name}.png"


def exclude_outputs() -> None:
    """Keep ./artifacts/preview/ out of `git status` and commits, via the clone's own
    .git/info/exclude (never the repository's .gitignore)."""
    found = subprocess.run(
        ["git", "rev-parse", "--git-path", "info/exclude"],
        capture_output=True,
        text=True,
        check=False,
    )
    if found.returncode:
        return
    path = Path(found.stdout.strip())
    line = f"{OUT.as_posix()}/"
    with contextlib.suppress(OSError):
        present = path.read_text().splitlines() if path.is_file() else []
        if line not in present:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a") as handle:
                handle.write(f"\n{line}\n")


def screenshot(browser: Browser, request: Request, target: Path) -> list[Path]:
    """The viewport, or with `full` the whole page in tiles; returns the files written."""
    width, height = request.width, request.height
    content_width, content_height = browser.measure()
    if request.full:
        height = min(max(content_height, request.height), MAX_PAGE)
    scale = min(1.0, TILE / width)
    # Equal tiles, none taller than the long edge allows: no sliver at the end.
    count = -(-height // int(TILE / scale))
    tall = -(-height // count)
    tiles = [(top, min(tall, height - top)) for top in range(0, height, tall)]
    written = []
    for number, (top, rows) in enumerate(tiles, 1):
        path = target if len(tiles) == 1 else target.with_name(f"{target.stem}-{number}.png")
        path.write_bytes(browser.capture(0, top, width, rows, scale))
        written.append(path)
    notes = []
    if content_width > width:
        notes.append(f"HORIZONTAL OVERFLOW: content is {content_width}px wide at {width}px")
    if request.full and content_height > MAX_PAGE:
        notes.append(f"page is {content_height}px tall; captured the first {MAX_PAGE}px")
    for note in notes:
        print(note)
    return written


def report(browser: Browser) -> int:
    problems = 0
    for title, items in (
        ("console errors", browser.console),
        ("uncaught exceptions", browser.exceptions),
        ("failed requests", browser.failed),
    ):
        unique = list(dict.fromkeys(items))
        problems += len(unique)
        print(f"{title}: {len(unique) or 'none'}")
        for item in unique[:REPORTED]:
            print(f"  {item}")
        if len(unique) > REPORTED:
            print(f"  ... {len(unique) - REPORTED} more")
    print(f"browser memory peak: {browser.peak / 2**20:.0f} MiB")
    return problems


@contextlib.contextmanager
def browser_for(request: Request) -> Iterator[Browser]:
    started = Browser(find_browser(), request.timeout)
    previous = signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    alarm = signal.signal(signal.SIGALRM, lambda *_: sys.exit("cardea-preview: call deadline"))
    signal.alarm(int(CALL_DEADLINE))
    try:
        yield started
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, alarm)
        signal.signal(signal.SIGTERM, previous)
        started.close()


def shot(args: list[str]) -> int:
    request = parse(args, steps=True)
    if len(request.targets) != 1:
        raise PreviewError("usage: cardea-preview shot TARGET [STEP...] [OPTIONS]")
    root = repository()
    declared = declaration(root)
    url = resolve(request.targets[0], root, declared, request.server)
    name = f"{slug(request.targets[0])}-{request.width}{'-dark' if request.dark else ''}"
    target = output_path(request, name)
    failed = ""
    with browser_for(request) as browser:
        browser.viewport(request.width, request.height, request.dark)
        browser.open(url)
        for number, (kind, values) in enumerate(request.steps, 1):
            try:
                said = browser.step(kind, values)
            except PreviewError as error:
                failed = f"step {number} (--{kind}) failed: {error}"
                print(failed)
                break
            if said:
                print(said)
        print(f"page: {url}")
        for path in screenshot(browser, request, target):
            print(f"screenshot: {path}")
        report(browser)
    return 1 if failed else 0


COMPARE = """<!doctype html><meta charset="utf-8"><title>compare</title>
<style>
body {{ margin: 0; padding: 12px; font: 14px/1.3 sans-serif; background: #fff; color: #111; }}
.row {{ display: flex; flex-direction: {direction}; gap: 12px; align-items: flex-start; }}
figure {{ margin: 0; }}
figcaption {{ font-weight: 600; margin: 0 0 6px; overflow-wrap: anywhere; width: {width}px; }}
img {{ display: block; width: {width}px; outline: 1px solid #888; }}
.diff {{ position: relative; }}
.diff img + img {{ position: absolute; left: 0; top: 0; mix-blend-mode: difference; }}
#score {{ margin: 0 0 10px; font-weight: 600; }}
</style>
<p id="score">measuring...</p>
<div class="row">
<figure><figcaption>A: {a_label}</figcaption><img id="a" src="{a}"></figure>
<figure><figcaption>B: {b_label}</figcaption><img id="b" src="{b}"></figure>
{diff}
</div>
<script>
async function score() {{
  const a = document.getElementById("a"), b = document.getElementById("b");
  await Promise.all([a, b].map((i) => i.decode().catch(() => null)));
  const w = Math.min(a.naturalWidth, b.naturalWidth);
  const h = Math.min(a.naturalHeight, b.naturalHeight);
  const pixels = (img) => {{
    const c = document.createElement("canvas"); c.width = w; c.height = h;
    const x = c.getContext("2d"); x.drawImage(img, 0, 0); return x.getImageData(0, 0, w, h).data;
  }};
  const p = pixels(a), q = pixels(b);
  let changed = 0;
  for (let i = 0; i < p.length; i += 4) {{
    const d = Math.abs(p[i] - q[i]) + Math.abs(p[i + 1] - q[i + 1])
      + Math.abs(p[i + 2] - q[i + 2]);
    if (d > 24) changed++;
  }}
  const share = w * h ? (100 * changed / (w * h)) : 100;
  const text = `A ${{a.naturalWidth}}x${{a.naturalHeight}},`
    + ` B ${{b.naturalWidth}}x${{b.naturalHeight}};`
    + ` ${{share.toFixed(1)}}% of the overlapping ${{w}}x${{h}} pixels differ`;
  document.getElementById("score").textContent = text;
  return text;
}}
</script>
"""
DIFF = (
    '<figure><figcaption>difference (black = identical)</figcaption><div class="diff">'
    '<img src="{a}"><img src="{b}"></div></figure>'
)


def image_of(
    browser: Browser, request: Request, target: str, root: Path, declared: dict[str, Any]
) -> tuple[bytes, str]:
    """PNG (or other image) bytes and a MIME type for one side of a comparison."""
    path = Path(target)
    if path.is_file() and path.suffix.lower() in IMAGES:
        kind = {".jpg": "jpeg", ".svg": "svg+xml"}.get(path.suffix.lower(), path.suffix[1:])
        return path.read_bytes(), f"image/{kind}"
    browser.viewport(request.width, request.height, request.dark)
    browser.open(resolve(target, root, declared, request.server))
    _, content_height = browser.measure()
    height = min(max(content_height, request.height), MAX_PAGE) if request.full else request.height
    return browser.capture(0, 0, request.width, height, 1.0), "image/png"


def compare(args: list[str]) -> int:
    request = parse(args, steps=False)
    if len(request.targets) != 2:
        raise PreviewError("usage: cardea-preview compare A B [--width N] [--dark] [--no-diff]")
    request.full = True
    root = repository()
    declared = declaration(root)
    a_target, b_target = request.targets
    name = f"compare-{slug(a_target)}-vs-{slug(b_target)}-{request.width}"
    target = output_path(request, name)
    with browser_for(request) as browser:
        sides = [image_of(browser, request, t, root, declared) for t in request.targets]
        a, b = (f"data:{kind};base64,{base64.b64encode(data).decode()}" for data, kind in sides)
        # Phone widths side by side; desktop widths one above the other, each at its own
        # width, so no tile has to be scaled down to unreadable text.
        stacked = request.width >= PHONE
        panels = 1 if stacked else (3 if request.diff else 2)
        wide = Request()
        wide.width, wide.height, wide.full = (
            24 + panels * request.width + (panels - 1) * 12,
            800,
            True,
        )
        page = COMPARE.format(
            width=request.width,
            direction="column" if stacked else "row",
            a=a,
            b=b,
            a_label=html.escape(a_target),
            b_label=html.escape(b_target),
            diff=DIFF.format(a=a, b=b) if request.diff else "",
        )
        with tempfile.TemporaryDirectory(prefix="cardea-compare-") as scratch:
            built = Path(scratch) / "compare.html"
            built.write_text(page)
            browser.console.clear()
            browser.failed.clear()
            browser.viewport(wide.width, wide.height, False)
            browser.open(built.as_uri())
            print(browser.evaluate("score()"))
            for path in screenshot(browser, wide, target):
                print(f"screenshot: {path}")
        report(browser)
    return 0


SHOT_FILES = 15  # env.try keeps 16 artifacts; one is index.txt
SHOT_EACH = 512 * 1024
SHOT_TOTAL = 2 * 1024 * 1024
SHOT_SCALES = (1.0, 0.75, 0.5, 0.35, 0.25)
SHOT_HEIGHT = 10000
DEFAULT_WIDTHS = (390, 1280)


def fit(data: bytes, limit: int) -> bytes:
    """`data` re-encoded as a 256-colour PNG when it is over `limit` and Pillow is there."""
    if len(data) <= limit:
        return data
    try:
        import io

        from PIL import Image
    except ImportError:
        return data
    image = Image.open(io.BytesIO(data)).convert("RGB").quantize(256)
    out = io.BytesIO()
    image.save(out, format="PNG", optimize=True)
    return out.getvalue()


def widths_of(declared: dict[str, Any]) -> list[int]:
    value = declared.get("widths", list(DEFAULT_WIDTHS))
    if not (isinstance(value, list) and value and all(isinstance(w, int) for w in value)):
        raise PreviewError(f"{DECLARATION}: widths is a list of CSS px, such as [390, 1280]")
    if not all(100 <= w <= 4000 for w in value):
        raise PreviewError(f"{DECLARATION}: a width is from 100 to 4000 CSS px")
    return list(dict.fromkeys(value))


def shots(args: list[str]) -> int:
    """Every declared route and mock page at every declared width, into one directory."""
    out = Path("screenshots")
    if args[:1] == ["--out"] and len(args) == 2:
        out = Path(args[1])
    elif args:
        raise PreviewError("usage: cardea-preview shots [--out DIR]")
    root = repository()
    declared = declaration(root)
    widths = widths_of(declared)
    modes = [False, True] if declared.get("dark") is True else [False]
    targets: list[tuple[str, str | None]] = []  # (route or file, server)
    mocks = declared.get("mocks")
    if mocks and (root / str(mocks)).is_dir():  # the approved designs first: reviewers compare
        targets += [(str(p), None) for p in sorted((root / str(mocks)).glob("*.htm*"))]
    for name, server in declared["servers"].items():
        targets += [(str(route), name) for route in server.get("routes", [])]
    if not targets:
        raise PreviewError(f"{DECLARATION} declares no route and {mocks or 'docs/mocks'} no page")
    out.mkdir(parents=True, exist_ok=True)
    jobs = [(t, s, w, d) for t, s in targets for w in widths for d in modes]
    lines: list[str] = []
    taken = used = 0
    failed = 0
    request = Request()
    with browser_for(request) as browser:
        for number, (target, server, width, dark) in enumerate(jobs):
            label = f"{Path(target).relative_to(root) if server is None else target}"
            label += f" at {width}px{' dark' if dark else ''}"
            left = len(jobs) - number
            if taken >= SHOT_FILES or SHOT_TOTAL - used < 4096:
                lines.append(f"skipped (artifact budget): {label}")
                continue
            share = min(SHOT_EACH, (SHOT_TOTAL - used) // min(left, SHOT_FILES - taken))
            name = f"{taken + 1:02d}-{slug(target)}-{width}{'-dark' if dark else ''}.png"
            try:
                url = resolve(target, root, declared, server)
                browser.console.clear()
                browser.exceptions.clear()
                browser.failed.clear()
                browser.viewport(width, 844 if width < PHONE else 800, dark)
                browser.open(url)
                content_width, content_height = browser.measure()
                height = min(max(content_height, 800), SHOT_HEIGHT)
                data = b""
                for scale in SHOT_SCALES:
                    data = fit(browser.capture(0, 0, width, height, scale), share)
                    if len(data) <= share:
                        break
                else:
                    raise PreviewError(f"{len(data)} bytes, over its {share} byte share")
            except PreviewError as error:
                failed += 1
                lines.append(f"FAILED {label}: {error}")
                continue
            (out / name).write_bytes(data)
            taken += 1
            used += len(data)
            notes = ""
            if content_width > width:
                notes += f"; HORIZONTAL OVERFLOW: content is {content_width}px wide"
            if content_height > SHOT_HEIGHT:
                notes += f"; page is {content_height}px tall, first {SHOT_HEIGHT}px shown"
            problems = [*browser.console, *browser.exceptions, *browser.failed]
            if problems:
                notes += f"; {len(problems)} console/request problems: {problems[0][:120]}"
            lines.append(f"{name}: {label}, {len(data) // 1024} KiB{notes}")
    for server in declared["servers"]:
        stop(root, server)
    summary = f"{taken} screenshots, {failed} failed, {len(jobs) - taken - failed} skipped"
    (out / "index.txt").write_text("\n".join([*lines, summary]) + "\n")
    print("\n".join([*lines, summary]))
    print(f"screenshots: {'FAIL' if failed else 'PASS'}")
    return 1 if failed else 0


COMMANDS: dict[str, Callable[[list[str]], int]] = {
    "serve": serve,
    "restart": lambda args: serve(args, restart=True),
    "stop": stop_command,
    "status": status,
    "shot": shot,
    "shots": shots,
    "compare": compare,
}


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help", "help") or args[0] not in COMMANDS:
        print(__doc__)
        return 0 if args and args[0] in ("-h", "--help", "help") else 2
    try:
        return COMMANDS[args[0]](args[1:])
    except PreviewError as error:
        print(f"cardea-preview: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
