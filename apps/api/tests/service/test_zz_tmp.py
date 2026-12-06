import difflib
import subprocess
from pathlib import Path

import pytest

from cardea.service.schema import DOCUMENT, render


def sh(*cmd: str) -> str:
    done = subprocess.run(cmd, capture_output=True, text=True, cwd=Path(__file__).parents[2])
    return (done.stdout + done.stderr)[-3000:]


def test_openapi() -> None:
    old = DOCUMENT.read_text().splitlines(keepends=True)
    new = render().splitlines(keepends=True)
    pytest.fail("OPENAPI\n" + "".join(difflib.unified_diff(old, new, n=1)) + "\nEND")


def test_lint() -> None:
    pytest.fail("LINT\n" + sh("ruff", "check", "src", "tests") + sh("ruff", "format", "--diff", "src", "tests"))
