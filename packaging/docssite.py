"""Build the static docs site from docs/ (the `docs` scenario of env.try; `make docs-site`).

    python3 packaging/docssite.py [--root DIR] [--out DIR]

Every Markdown file under docs/ (and a few root files, EXTRA) becomes one HTML page under
`--out` (default `site`) with a shared navigation, one inline stylesheet and no script. A link
to another built page is rewritten to its `.html`; a link to a file that is not part of the
site is kept as plain text. The build fails if a page loads anything from another host
(`src`, `<link>`, `url()`, `@import`) or if a required page is missing. It needs only the
standard library and no network. The last line is `docs-site: PASS` or `docs-site: FAIL`.
"""

import argparse
import html
import posixpath
import re
import sys
from pathlib import Path

EXTRA = ("SECURITY.md", "design.md", "LICENSE")
REQUIRED = ("README.md", "site/concepts.md", "quickstart.md", "operations.md", "site/security.md",
            "site/editions.md", "site/demo.md")
SKIP_PARTS = ("mocks", "acceptance")
CSS = (
    "body{font:16px/1.55 system-ui,sans-serif;margin:0;color:#1b1f24;background:#fff}"
    "nav{background:#f3f4f6;padding:.6rem 1rem;display:flex;flex-wrap:wrap;gap:1rem}"
    "main{max-width:52rem;margin:0 auto;padding:1rem}"
    "a{color:#0b5cad}pre,code{background:#f3f4f6;font-family:ui-monospace,monospace}"
    "pre{padding:.7rem;overflow-x:auto}table{border-collapse:collapse;display:block;overflow-x:auto}"
    "td,th{border:1px solid #c9ccd1;padding:.25rem .5rem}"
    "@media(prefers-color-scheme:dark){body{background:#14161a;color:#e6e8eb}"
    "nav,pre,code{background:#232830}a{color:#7db7f2}td,th{border-color:#444}}"
)
NAV = (("index.html", "Home"), ("site/concepts.html", "Concepts"),
       ("quickstart.html", "Quickstart"),
       ("operations.html", "Operations"), ("site/security.html", "Security model"),
       ("site/demo.html", "Demo team"), ("site/editions.html", "Licence and editions"))


def sources(root: Path) -> dict[str, Path]:
    """Page path (posix, relative to the site) -> source file."""
    pages: dict[str, Path] = {}
    docs = root / "docs"
    for path in sorted(docs.rglob("*.md")):
        rel = path.relative_to(docs)
        if rel.parts[0] in SKIP_PARTS:
            continue
        pages[rel.as_posix()] = path
    for name in EXTRA:
        if (root / name).is_file():
            pages["root/" + name] = root / name
    return pages


def target(page: str) -> str:
    return "index.html" if page == "README.md" else re.sub(r"\.md$", "", page) + (
        "" if page.endswith("LICENSE") else ".html"
    )


def inline(text: str, page: str, known: set[str]) -> str:
    out = html.escape(text, quote=False)
    out = re.sub(r"`([^`]+)`", lambda m: f"<code>{m.group(1)}</code>", out)
    out = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", out)

    def link(m: re.Match[str]) -> str:
        label, href = m.group(1), html.unescape(m.group(2)).strip()
        if re.match(r"[a-z][a-z0-9+.-]*:", href):
            return label if not href.startswith(("http:", "https:")) else (
                f'<a href="{html.escape(href)}" rel="noopener">{label}</a>')
        path, _, frag = href.partition("#")
        if not path:
            return f'<a href="#{html.escape(frag)}">{label}</a>'
        base = posixpath.dirname(page)
        resolved = posixpath.normpath(posixpath.join(base, path))
        if resolved.startswith(".."):  # leaves docs/: a root file
            resolved = "root/" + posixpath.basename(resolved)
        if resolved in known:
            rel = posixpath.relpath(target(resolved), posixpath.dirname(target(page)) or ".")
            anchor = "#" + html.escape(frag) if frag else ""
            return f'<a href="{html.escape(rel)}{anchor}">{label}</a>'
        return label

    return re.sub(r"\[([^\]]+)\]\(([^)]+)\)", link, out)


def render(md: str, page: str, known: set[str]) -> tuple[str, str]:
    """(title, body html) of one Markdown source."""
    body: list[str] = []
    title = ""
    lines = md.splitlines()
    i = 0
    para: list[str] = []

    def flush() -> None:
        if para:
            body.append("<p>" + inline(" ".join(para), page, known) + "</p>")
            para.clear()

    while i < len(lines):
        line = lines[i]
        if line.startswith("```"):
            flush()
            code = []
            i += 1
            while i < len(lines) and not lines[i].startswith("```"):
                code.append(lines[i])
                i += 1
            body.append("<pre>" + html.escape("\n".join(code)) + "</pre>")
        elif m := re.match(r"(#{1,6})\s+(.*)", line):
            flush()
            n = len(m.group(1))
            title = title or m.group(2)
            body.append(f"<h{n}>{inline(m.group(2), page, known)}</h{n}>")
        elif re.match(r"\s*[-*]\s+", line):
            flush()
            items = []
            while i < len(lines) and re.match(r"\s*[-*]\s+", lines[i]):
                items.append(re.sub(r"^\s*[-*]\s+", "", lines[i]))
                i += 1
            lis = "".join(f"<li>{inline(t, page, known)}</li>" for t in items)
            body.append("<ul>" + lis + "</ul>")
            continue
        elif line.startswith("|"):
            flush()
            rows = []
            while i < len(lines) and lines[i].startswith("|"):
                if not re.match(r"^\|[\s:|-]+\|?$", lines[i]):
                    rows.append([c.strip() for c in lines[i].strip().strip("|").split("|")])
                i += 1
            tag = "th"
            out = []
            for row in rows:
                cells = "".join(f"<{tag}>{inline(c, page, known)}</{tag}>" for c in row)
                out.append("<tr>" + cells + "</tr>")
                tag = "td"
            body.append("<table>" + "".join(out) + "</table>")
            continue
        elif not line.strip():
            flush()
        else:
            para.append(line.strip())
        i += 1
    flush()
    return title or page, "\n".join(body)


def external_loads(doc: str) -> list[str]:
    doc = re.sub(r"<(pre|code)>.*?</\1>", "", doc, flags=re.S)
    found = re.findall(r"""(?:src|srcset|data)\s*=\s*["']?\s*(?:https?:)?//[^"'\s>]+""", doc)
    found += re.findall(r"<link\b[^>]*>", doc)
    found += re.findall(r"url\(\s*[\"']?(?:https?:)?//[^)]*\)|@import", doc)
    return found


def build(root: Path, out: Path) -> list[str]:
    pages = sources(root)
    problems = [f"missing page: docs/{r}" for r in REQUIRED if r not in pages]
    known = set(pages)
    for page, path in pages.items():
        text = path.read_text(encoding="utf-8")
        depth = target(page).count("/")
        up = "../" * depth
        if page == "root/LICENSE":
            title, content = "Licence", "<pre>" + html.escape(text) + "</pre>"
        else:
            title, content = render(text, page, known)
        nav = "".join(f'<a href="{up}{h}">{html.escape(t)}</a>' for h, t in NAV)
        doc = (
            f'<!doctype html><html lang="en"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1">'
            f"<title>{html.escape(title)} - Cardea</title><style>{CSS}</style></head>"
            f"<body><nav>{nav}</nav><main>{content}</main></body></html>"
        )
        for bad in external_loads(doc):
            problems.append(f"{page}: external load {bad[:80]}")
        dest = out / target(page)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(doc, encoding="utf-8")
    print(f"docs-site: {len(pages)} pages in {out}")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, default=Path("."))
    parser.add_argument("--out", type=Path, default=Path("site"))
    args = parser.parse_args(argv)
    problems = build(args.root, args.out)
    for p in problems:
        print(p)
    print("docs-site: FAIL" if problems else "docs-site: PASS")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
