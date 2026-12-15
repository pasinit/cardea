import importlib.util
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parents[4]


def load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("docssite", ROOT / "packaging" / "docssite.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_site_builds_without_external_loads(tmp_path: Path) -> None:
    assert load().build(ROOT, tmp_path) == []
    assert (tmp_path / "index.html").is_file()
    assert (tmp_path / "site" / "editions.html").is_file()


def test_external_loads_are_found() -> None:
    docssite = load()
    assert docssite.external_loads('<img src="https://x.example/a.png">')
    assert docssite.external_loads("<style>@import 'a.css'</style>")
    assert not docssite.external_loads("<pre>@import</pre><a href='https://x.example'>x</a>")


def test_links_between_pages_are_rewritten() -> None:
    docssite = load()
    _, body = docssite.render("[a](b.md) [c](../gone.md)", "x.md", {"x.md", "b.md"})
    assert 'href="b.html"' in body and "gone" not in body.replace("c</p>", "")
