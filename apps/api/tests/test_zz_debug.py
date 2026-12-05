import subprocess
from pathlib import Path


def test_debug() -> None:
    root = Path(__file__).resolve().parents[1]
    done = subprocess.run(
        ["uv", "run", "ruff", "format", "--no-cache", "--diff", "src", "tests"],
        capture_output=True,
        text=True,
        check=False,
        cwd=root,
    )
    raise AssertionError("\n##FMT\n" + (done.stdout + done.stderr)[-5000:])
