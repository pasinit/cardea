"""TEMPORARY: diagnose cardea-preview on the CI runner's headless Chrome (removed before merge)."""

import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "apps" / "api" / "src"))
from cardea.runtime import preview_tool as pt  # noqa: E402

PAGE = """<!doctype html><meta name="viewport" content="width=device-width">
<button id="go" onclick="document.getElementById('out').textContent='clicked'">Go</button>
<p id="out">waiting</p><div style="height:2400px"></div>"""

for name in ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable"):
    path = shutil.which(name)
    if path:
        real = os.path.realpath(path)
        try:
            version = subprocess.run([path, "--version"], capture_output=True, text=True,
                                     timeout=20).stdout.strip()
        except Exception as error:  # noqa: BLE001
            version = repr(error)
        print(f"{name}: {path} -> {real}: {version}", flush=True)

base = list(pt.FLAGS)
variants = {
    "baseline": base,
    "no-in-process-gpu": [f for f in base if f != "--in-process-gpu"],
    "no-disable-gpu": [f for f in base if f not in ("--disable-gpu", "--in-process-gpu")],
    "minimal": ["--headless", "--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage",
                "--no-first-run", "--no-zygote", "--remote-debugging-pipe"],
    "minimal-zygote": ["--headless", "--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage",
                       "--no-first-run", "--remote-debugging-pipe"],
    "no-features": [f for f in base if not f.startswith(("--disable-features",
                                                          "--renderer-process-limit"))],
}
scratch = Path(tempfile.mkdtemp())
page = scratch / "p.html"
page.write_text(PAGE)
os.chdir(scratch)
binary = pt.find_browser()
print("find_browser:", binary, flush=True)
for label, flags in variants.items():
    pt.FLAGS = tuple(flags)
    began = time.monotonic()
    status = pt.main(["shot", str(page), "--timeout", "8", "--click", "#go", "--eval",
                      "document.getElementById('out').textContent", "--full",
                      "--out", f"{label}.png"])
    print(f"== {label}: status {status} in {time.monotonic() - began:.1f}s", flush=True)
