"""The owner's queue and notices name no team's workflow (ADR-046 acceptance 6).

Every name comes from a collection's `turn` block, so these modules hold none of a team's
roles, collections, state names, operations or title patterns. The scan reads string
constants (not docstrings) and identifiers. `mock_version` and `mock_url` are the response
contract's field names, not a team's vocabulary, and pass because the scan reads whole words.
"""

import ast
import re
from pathlib import Path

import pytest

SERVICE = Path(__file__).resolve().parents[2] / "src" / "cardea" / "service"
MODULES = ("needs_owner.py", "owner_notice.py")
NAMES = ("work", "decisions", "tl", "pe", "ux", "dev", "merger", "mock")
# A team's state names. `approved` is also in the decision titles, so a state is a constant
# that is one of them, bare or quoted (in SQL), not a word in prose.
STATES = ("in_progress", "in_review", "approved", "done", "cancelled")
WORD = re.compile(rf"(?<!\w)({'|'.join(NAMES)})(?!\w)", re.IGNORECASE)


def strings(tree: ast.AST) -> list[str]:
    """The string constants of a module, docstrings left out."""
    docstrings = {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Module | ast.FunctionDef | ast.ClassDef | ast.AsyncFunctionDef)
        and node.body
        and isinstance(node.body[0], ast.Expr)
        and isinstance(node.body[0].value, ast.Constant)
    }
    return [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and id(node) not in docstrings
    ]


def identifiers(tree: ast.AST) -> list[str]:
    """The names a module defines or binds. Attributes are left out: they are fields of the
    configuration model (`decisions_collection`), which is where the names live."""
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            found.append(node.id)
        elif isinstance(node, ast.arg):
            found.append(node.arg)
        elif isinstance(node, ast.FunctionDef | ast.ClassDef):
            found.append(node.name)
    return found


def violations(source: str) -> list[str]:
    tree = ast.parse(source)
    found: list[str] = []
    for text in strings(tree):
        if WORD.search(text) or "vcs." in text:
            found.append(f"string {text!r}")
        if re.fullmatch(r"\s*owner\s*", text) or re.search(r"""['"]owner['"]""", text):
            found.append(f"string {text!r}")
        for state in STATES:
            if re.fullmatch(rf"\s*{state}\s*", text) or re.search(rf"""['"]{state}['"]""", text):
                found.append(f"state {text!r}")
    for name in identifiers(tree):
        if set(name.lower().split("_")) & set(NAMES):
            found.append(f"identifier {name}")
    return found


@pytest.mark.parametrize("module", MODULES)
def test_the_module_names_no_role_collection_operation_or_title(module: str) -> None:
    assert violations((SERVICE / module).read_text()) == []


def test_the_scan_finds_what_it_looks_for() -> None:
    planted = (
        '"""A docstring may say work and owner."""\n'
        "MOCK_TITLE = 1\n"
        "sql = \"SELECT 1 FROM records WHERE collection='work'\"\n"
        "role = 'owner'\n"
        "turn = {'waiting_on': 'tl'}\n"
        "op = 'vcs.review'\n"
        "title = 'Mock approved'\n"
        "states = ('in_progress', 'done')\n"
        "sql = \"AND state NOT IN ('done','cancelled')\"\n"
        "fine = ('mock_version', 'the owner', 'Owner answer: x', 'owner_decision')\n"
        "titles = (f'{label} approved: {record_id}', 'done with it')\n"
    )
    found = violations(planted)
    assert len(found) == 10, found
    assert not violations("def f(owner: str) -> str:\n    return 'owner_notice'\n")
