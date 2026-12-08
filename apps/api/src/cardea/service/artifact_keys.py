"""Keys of artifact claims (ADR-044): their normal form, their bounds and the conflict rule.

Pure functions, no store: the kernel uses them to accept a claim and to answer a list, and a
confined `vcs` worker uses them to compare the paths of a change with the claims the kernel
put in its context. Four kinds of key:

- `path`: a POSIX path relative to a repository's root. A trailing `/` claims the whole
  subtree, including the directory's own name; otherwise one file, which need not exist.
- `branch`: a branch name; `change`: a pull-request number; `name`: a free name.

A path key is refused rather than corrected: a claim must name what the repository will
contain, and a silently rewritten key would claim something else. Path keys must be NFC (a
changed path is NFC-folded before it is compared, so a decomposed spelling of a claimed path
conflicts instead of slipping past it). Only paths compare by segments (`apps/web` does not
contain `apps/webhooks`); the other kinds conflict only when equal.
"""

import re
import unicodedata
from typing import Literal

Kind = Literal["path", "branch", "change", "name"]
KINDS: tuple[Kind, ...] = ("path", "branch", "change", "name")
# Kinds that belong to a repository alias; a `name` is free inside the namespace.
REPOSITORY_KINDS = frozenset({"path", "branch", "change"})
MAX_PATH_BYTES = 512
MAX_BRANCH = 200
ALIAS = re.compile(r"^[a-z][a-z0-9-]{0,63}$")
# The branch rule of the `vcs` package (without its group prefix, which only it knows).
BRANCH = re.compile(r"^[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*$")
# The identifier rule, plus `/` so that a name can read like `api:/v1/tasks`.
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
CHANGE = re.compile(r"^[1-9][0-9]{0,9}$")


class KeyRefused(ValueError):
    """A key (or a repository) that cannot be claimed; the message says why."""


def repository_alias(kind: str, repository: object) -> str:
    """The repository a claim of `kind` belongs to: an alias, or `""` for a name."""
    if kind not in REPOSITORY_KINDS:
        if repository not in (None, ""):
            raise KeyRefused("A name claim belongs to the namespace, not to a repository")
        return ""
    if not isinstance(repository, str) or not ALIAS.fullmatch(repository):
        raise KeyRefused(f"A {kind} claim needs the alias of a repository")
    return repository


def normalize(kind: str, key: object) -> str:
    """The stored form of a key, or `KeyRefused`."""
    if kind == "path":
        return _path(key)
    if kind == "branch":
        if (
            not isinstance(key, str)
            or len(key) > MAX_BRANCH
            or not BRANCH.fullmatch(key)
            or ".." in key
            or key.endswith((".lock", "."))
        ):
            raise KeyRefused("Not a branch name this kernel accepts")
        return key
    if kind == "change":
        text = str(key) if isinstance(key, int) and not isinstance(key, bool) else key
        if not isinstance(text, str) or not CHANGE.fullmatch(text):
            raise KeyRefused("A change is a positive pull-request number")
        return text
    if kind == "name":
        if not isinstance(key, str) or not NAME.fullmatch(key):
            raise KeyRefused(
                "A name starts with a letter or digit and holds at most 128 of "
                "letters, digits and . _ : / -"
            )
        return key
    raise KeyRefused(f"Unknown kind {kind!r}; use one of {', '.join(KINDS)}")


def _path(key: object) -> str:
    if not isinstance(key, str) or not key:
        raise KeyRefused("A path is a non-empty string")
    try:
        size = len(key.encode("utf-8"))
    except UnicodeEncodeError:
        raise KeyRefused("A path is valid Unicode text") from None
    if size > MAX_PATH_BYTES:
        raise KeyRefused(f"A path is at most {MAX_PATH_BYTES} bytes")
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in key):
        raise KeyRefused("A path holds no control characters")
    if unicodedata.normalize("NFC", key) != key:
        raise KeyRefused("A path must be NFC-normalised")
    if key.startswith("/"):
        raise KeyRefused("A path is relative to the repository root, without a leading /")
    for segment in key.removesuffix("/").split("/"):
        if segment == "":
            raise KeyRefused("A path has no empty segments")
        if segment in (".", ".."):
            raise KeyRefused("A path has no . or .. segments")
    return key


def _segments(path: str) -> tuple[str, ...]:
    return tuple(path.removesuffix("/").split("/"))


def changed(path: str) -> str:
    """A path a change touches, as it is compared: NFC-folded, and never a subtree."""
    return unicodedata.normalize("NFC", path).rstrip("/")


def within(root: str, path: str) -> bool:
    """Whether `path`, one file or subtree, lies inside the subtree `root` names (a path key
    with a trailing `/`), the directory's own name included."""
    return root.endswith("/") and _segments(path)[: len(_segments(root))] == _segments(root)


def paths_overlap(first: str, second: str) -> bool:
    """The path conflict rule: equal keys, or one is a subtree holding the other."""
    if first == second:
        return True
    return within(first, second) or within(second, first)


def overlaps(kind: str, first: str, second: str) -> bool:
    """Whether two claims of one kind in one repository conflict."""
    return paths_overlap(first, second) if kind == "path" else first == second
