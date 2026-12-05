import subprocess
from pathlib import Path


def test_debug() -> None:
    root = Path(__file__).resolve().parents[1]
    done = subprocess.run(
        ["uv", "run", "mypy", "src", "tests"],
        capture_output=True,
        text=True,
        check=False,
        cwd=root,
    )
    raise AssertionError("\n##MYPY\n" + (done.stdout + done.stderr)[-3500:])
