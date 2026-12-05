import difflib
import subprocess

from cardea.service.error_codes import DOCUMENT, render


def sh(*cmd: str) -> str:
    done = subprocess.run(cmd, capture_output=True, text=True, check=False)
    return done.stdout + done.stderr


def test_debug() -> None:
    diff = "\n".join(
        difflib.unified_diff(DOCUMENT.read_text().splitlines(), render().splitlines(), lineterm="", n=0)
    )
    fmt = sh("uv", "run", "ruff", "format", "--diff", "src", "tests")
    chk = sh("uv", "run", "ruff", "check", "src", "tests")
    run = sh(
        "uv", "run", "pytest", "-q", "--tb=short", "-p", "no:cacheprovider", "-n", "3",
        "tests/service/test_board.py",
    )
    assert False, "\n##DIFF\n" + diff[-1200:] + "\n##FMT\n" + fmt[-2500:] + "\n##CHK\n" + chk[-800:] + "\n##RUN\n" + run[-2500:]
