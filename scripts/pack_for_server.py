# -*- coding: utf-8 -*-
"""
pack_for_server.py
------------------
Builds a clean, self-contained `upload_to_server/` folder (and `upload_to_server.zip`)
excluding PDFs, __pycache__, temporary outputs, and converting `.sh` scripts to Unix LF line endings.

Usage:
    python scripts/pack_for_server.py
"""

from __future__ import annotations

import os
import shutil
import zipfile

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TARGET_DIR = os.path.join(ROOT_DIR, "upload_to_server")
ZIP_PATH = os.path.join(ROOT_DIR, "upload_to_server.zip")

INCLUDE_FILES = [
    "README.md",
    "SERVER_GUIDE.md",
    "requirements_server.txt",
]

INCLUDE_DIRS = [
    "tx_agent_env",
    "scripts",
    "tests",
    "data/mock_retail",
    "data/generated_splits",
]


def copy_clean_file(src: str, dst: str) -> None:
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    # Force Unix LF line endings on shell scripts and python files so Linux bash never chokes on \r
    if src.endswith((".sh", ".py", ".txt", ".md", ".json")):
        with open(src, "r", encoding="utf-8") as f:
            content = f.read().replace("\r\n", "\n")
        with open(dst, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)
    else:
        shutil.copy2(src, dst)


def main() -> None:
    if os.path.exists(TARGET_DIR):
        shutil.rmtree(TARGET_DIR)
    os.makedirs(TARGET_DIR, exist_ok=True)

    copied_files = 0
    for rel in INCLUDE_FILES:
        src = os.path.join(ROOT_DIR, rel)
        if os.path.exists(src):
            copy_clean_file(src, os.path.join(TARGET_DIR, rel))
            copied_files += 1

    for rel_dir in INCLUDE_DIRS:
        src_dir = os.path.join(ROOT_DIR, rel_dir)
        if not os.path.exists(src_dir):
            continue
        for root, dirs, files in os.walk(src_dir):
            dirs[:] = [d for d in dirs if d != "__pycache__" and not d.startswith(".")]
            for fn in files:
                if fn.endswith(".pyc"):
                    continue
                full_src = os.path.join(root, fn)
                rel_path = os.path.relpath(full_src, ROOT_DIR)
                full_dst = os.path.join(TARGET_DIR, rel_path)
                copy_clean_file(full_src, full_dst)
                copied_files += 1

    # Also build a compressed zip archive for fast web upload (e.g. AutoDL / JupyterLab)
    if os.path.exists(ZIP_PATH):
        os.remove(ZIP_PATH)
    with zipfile.ZipFile(ZIP_PATH, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for root, _dirs, files in os.walk(TARGET_DIR):
            for fn in files:
                full_p = os.path.join(root, fn)
                arcname = os.path.relpath(full_p, ROOT_DIR)
                zf.write(full_p, arcname)

    print(f"[OK] Packed {copied_files} clean files into:")
    print(f"     Folder: {TARGET_DIR}")
    print(f"     Zip   : {ZIP_PATH}")


if __name__ == "__main__":
    main()
