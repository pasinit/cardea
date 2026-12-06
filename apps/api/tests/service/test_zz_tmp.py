import difflib
import subprocess
from pathlib import Path


def test_tmp() -> None:
    root = Path(__file__).resolve().parents[4]
    new = subprocess.run(
        ["python", "-m", "cardea.service.schema"], capture_output=True, text=True, cwd=root
    ).stdout
    old = (root / "packages" / "kernel-openapi.json").read_text()
    diff = "".join(difflib.unified_diff(old.splitlines(1), new.splitlines(1), n=3))
    raise AssertionError("DIFFSTART\n" + diff + "\nDIFFEND")
