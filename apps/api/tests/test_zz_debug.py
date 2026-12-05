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
        "tests/service/test_board.py", "tests/service/test_openapi.py",
        "tests/service/test_team_schema.py", "tests/hosts/test_m2_completion.py",
        "tests/runtime/test_delegation.py",
    )
    assert False, "\n##DIFF\n" + diff[-1500:] + "\n##FMT\n" + fmt[-3000:] + "\n##CHK\n" + chk[-1500:] + "\n##RUN\n" + run[-4500:]
