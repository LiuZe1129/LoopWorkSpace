"""Prepare a read-only Windows Python distribution for Harness AppContainers."""

import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


def prepare(destination: Path) -> None:
    source = Path(sys.base_prefix)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        staged = Path(tmp) / "tools"
        staged.mkdir()
        for file in [source / "python.exe", *source.glob("*.dll"), source / "LICENSE.txt"]:
            shutil.copy2(file, staged)
        shutil.copytree(source / "DLLs", staged / "DLLs")
        shutil.copytree(source / "Lib", staged / "Lib", ignore=shutil.ignore_patterns(
            "site-packages", "__pycache__", "test", "tests"))
        # This tree contains only redistributable runtime files, never host credentials.
        subprocess.run([str(Path(os.environ["SystemRoot"]) / "System32/icacls.exe"),
                        str(staged), "/grant", "*S-1-15-2-1:(OI)(CI)RX"], check=True)
        staged.rename(destination)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path, nargs="?", default=Path("bin/windows-tools"))
    prepare(parser.parse_args().destination)
