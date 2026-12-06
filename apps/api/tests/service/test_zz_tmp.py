import difflib

from cardea.service.schema import DOCUMENT, render


def test_tmp() -> None:
    old = DOCUMENT.read_text().splitlines(keepends=True)
    new = render().splitlines(keepends=True)
    diff = "".join(difflib.unified_diff(old, new, n=1))
    raise AssertionError("DIFFSTART\n" + diff + "\nDIFFEND")
