import difflib

from cardea.service.schema import DOCUMENT, render


def test_tmpdiff() -> None:
    d = list(difflib.unified_diff(DOCUMENT.read_text().splitlines(), render().splitlines(), lineterm="", n=1))
    assert not d, "\n".join(d[:60])
