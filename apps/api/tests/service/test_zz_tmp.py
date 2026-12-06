import difflib
import json

import pytest

from cardea.service import error_codes
from cardea.service.schema import DOCUMENT, render


def test_a() -> None:
    old = error_codes.DOCUMENT.read_text().splitlines(keepends=True)
    new = error_codes.render().splitlines(keepends=True)
    codes = "".join(difflib.unified_diff(old, new, n=0))[:3000]
    a = json.loads(DOCUMENT.read_text())
    b = json.loads(render())
    out = []
    for key in b["paths"]:
        if key not in a["paths"]:
            for method, op in b["paths"][key].items():
                op["responses"] = {k: v for k, v in op["responses"].items() if k in ("200", "404")}
                out.append(f"PATH {key} {method} " + json.dumps(op, separators=(",", ":")))
    for key, val in b["components"]["schemas"].items():
        if a["components"]["schemas"].get(key) != val:
            out.append(f"SCHEMA {key} " + json.dumps(val, separators=(",", ":")))
    pytest.fail("CODES\n" + codes + "\n" + "\n".join(out) + "\nEND")
