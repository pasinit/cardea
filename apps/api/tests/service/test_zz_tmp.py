import difflib

import pytest

from cardea.service import error_codes
from cardea.service.schema import DOCUMENT, render


def diff(old: str, new: str) -> str:
    lines = difflib.unified_diff(
        old.splitlines(keepends=True), new.splitlines(keepends=True), n=2
    )
    return "".join(lines)[:9000]


def test_a_codes() -> None:
    new = error_codes.render()
    pytest.fail("CODES\n" + diff(error_codes.DOCUMENT.read_text(), new) + "\nEND")


def test_b_openapi() -> None:
    pytest.fail("OPENAPI\n" + diff(DOCUMENT.read_text(), render()) + "\nEND")
