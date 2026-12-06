import difflib

from cardea.service.schema import DOCUMENT, render


def test_tmp() -> None:
    diff = "".join(
        difflib.unified_diff(DOCUMENT.read_text().splitlines(1), render().splitlines(1), n=1)
    )
    raise AssertionError("DIFFSTART\n" + diff + "\nDIFFEND")
