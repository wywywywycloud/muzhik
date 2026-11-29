"""Run the offline suite against the exact files staged for commit."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile


def main():
    root = Path(subprocess.check_output(
        ["git", "rev-parse", "--show-toplevel"], encoding="utf-8"
    ).strip())
    with tempfile.TemporaryDirectory(prefix="muzhik-commit-") as tmp:
        tree = Path(tmp)
        subprocess.run(["git", "checkout-index", "--all", f"--prefix={tree.as_posix()}/"],
                       cwd=root, check=True)
        env = {**os.environ, "PYTHONPATH": str(tree / "src")}
        return subprocess.run([sys.executable, "-m", "pytest", "-q", "tests"],
                              cwd=tree, env=env).returncode


if __name__ == "__main__":
    sys.exit(main())
