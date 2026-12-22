"""Build a lightweight standalone EDITH.exe with PyInstaller.

Only the tiny local pieces are bundled (Tkinter UI, psutil, PyAudio for mic
capture, pywin32 SAPI). Heavy ML packages (torch, whisper, numpy, ...) are
excluded: speech-to-text reuses the locally cached Whisper model through the
system Python worker process, so the exe stays ~12 MB.

  python build.py             # default: one-folder dist\\EDITH\\EDITH.exe (fast start)
  python build.py --onefile   # single-file dist\\EDITH.exe (slower first start)
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent

EXCLUDES = [
    # Heavy ML / unrelated packages
    "torch", "torchvision", "whisper", "numpy", "scipy", "pandas", "matplotlib",
    "customtkinter", "onnxruntime", "onnx", "sounddevice", "openai_whisper",
    "speech_recognition", "PIL", "Pillow", "cv2", "keyboard", "pyautogui",
    "pyperclip", "pyttsx3", "pywinauto",
    # Transitive bloat that is never imported at runtime
    "botocore", "boto3", "s3transfer", "cryptography", "pydantic", "pydantic_core",
    "bcrypt", "zstandard", "jiter", "dateutil", "urllib3", "requests",
    "Pythonwin", "pywin", "win32ui", "win32print", "win32clipboard", "win32pdh",
    "win32service", "win32serviceutil", "win32comext",
    # Test/dev tooling
    "tkinter.test", "unittest", "pytest", "IPython", "notebook", "PyQt5", "PySide6",
]


def main() -> int:
    onefile = "--onefile" in sys.argv
    icon = ROOT / "assets" / "edith.ico"
    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean",
        "--onefile" if onefile else "--onedir",
        "--windowed",
        "--name", "EDITH",
        f"--icon={icon}",
        f"--add-data={ROOT / 'assets'};assets",
        # Imported lazily for instant SAPI speech; make sure it is bundled.
        "--hidden-import=win32com.client", "--hidden-import=pythoncom",
        "--hidden-import=pywintypes",
    ]
    cmd += [f"--exclude-module={m}" for m in EXCLUDES]
    cmd.append(str(ROOT / "edith.py"))

    print(f"Building EDITH.exe ({'onefile' if onefile else 'onedir'}) ...")
    res = subprocess.run(cmd, cwd=str(ROOT))
    if res.returncode != 0:
        print("Build failed.")
        return res.returncode

    if onefile:
        exe = ROOT / "dist" / "EDITH.exe"
        if exe.exists():
            print(f"\n[OK] {exe}  ({exe.stat().st_size / (1024 * 1024):.1f} MB)")
    else:
        folder = ROOT / "dist" / "EDITH"
        exe = folder / "EDITH.exe"
        if folder.exists():
            total = sum(p.stat().st_size for p in folder.rglob("*") if p.is_file())
            print(f"\n[OK] {exe}  (folder total {total / (1024 * 1024):.1f} MB)")

    # Keep the source tree clean: PyInstaller work dir/spec are disposable.
    work = ROOT / "build"
    if work.exists():
        shutil.rmtree(work, ignore_errors=True)
    spec = ROOT / "EDITH.spec"
    if spec.exists():
        spec.unlink()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
