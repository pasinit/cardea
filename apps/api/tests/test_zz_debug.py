import difflib
import subprocess

from cardea.service.error_codes import DOCUMENT, render


def sh(*cmd: str) -> str:
    done = subprocess.run(cmd, capture_output=True, text=True, check=False)
    return done.stdout + done.stderr


def test_debug() -> None:
    old, new = DOCUMENT.read_text().splitlines(), render().splitlines()
    diff = "\n".join(difflib.unified_diff(old, new, lineterm="", n=0))
    fmt = sh("uv", "run", "ruff", "format", "--diff", "src", "tests/service", "tests/hosts")
    raise AssertionError("\n##DIFF\n" + diff[-2200:] + "\n##FMT\n" + fmt[-3800:])
