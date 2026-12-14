"""Build the Windows Go Studio application with its bundled Qt runtime."""

from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).resolve().parent


def main():
    if sys.platform != "win32":
        raise SystemExit("Run this build on Windows.")
    build = ROOT / ".llmboard" / "desktop-build"
    output = ROOT / "dist" / "GoStudio"
    for directory in (build, output):
        if directory.resolve() != directory:
            raise SystemExit(f"Build path must reside directly in the workspace: {directory}")

    venv = build / "venv"
    runner = venv / "Scripts" / "python.exe"
    if not runner.exists():
        subprocess.run([sys.executable, "-m", "venv", str(venv)], cwd=ROOT, check=True)
    subprocess.run([str(runner), "-m", "pip", "install", "-r", "desktop-requirements.txt"],
                   cwd=ROOT, check=True)

    subprocess.run([
        str(runner), "-m", "PyInstaller", "--noconfirm", "--onedir", "--windowed",
        "--name", "GoStudio", "--distpath", str(output.parent),
        "--workpath", str(build / "work"), "--specpath", str(build),
        "--icon", str(ROOT / "desktop-assets" / "go-studio.ico"),
        "--add-data", f"{ROOT / 'web'};web",
        "--add-data", f"{ROOT / 'desktop-assets'};desktop-assets",
        "--add-data", f"{ROOT / 'skills'};skills",
        "--add-data", f"{ROOT / 'benchmarks'};benchmarks",
        "--add-data", f"{ROOT / 'go-knowledge'};go-knowledge",
        "desktop.py",
    ], cwd=ROOT, check=True)
    print(output / "GoStudio.exe")


if __name__ == "__main__":
    main()
