"""build_zip.py - 打包 ctrip-train-grab 技能为可分发的 zip。

用法：
  python build_zip.py            # 版本号从 SKILL.md frontmatter 读取
  python build_zip.py --out D:/somewhere

排除：__pycache__、*.pyc、临时文件（_*.txt）、.git
"""

from __future__ import annotations

import argparse
import os
import re
import zipfile

SKILL_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SKILL_NAME = os.path.basename(SKILL_DIR)
EXCLUDE_DIRS = {"__pycache__", ".git"}
EXCLUDE_SUFFIX = (".pyc", ".pyo", ".log", ".zip")


def read_version() -> str:
    md = os.path.join(SKILL_DIR, "SKILL.md")
    with open(md, encoding="utf-8") as f:
        head = f.read(2000)
    m = re.search(r"^version:\s*(\S+)\s*$", head, re.M)
    return m.group(1) if m else "0.0.0"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=None, help="输出目录，默认当前工作目录")
    args = ap.parse_args()

    ver = read_version()
    out_dir = os.path.abspath(args.out or os.getcwd())
    os.makedirs(out_dir, exist_ok=True)
    zip_path = os.path.join(out_dir, f"{SKILL_NAME}-v{ver}.zip")

    files: list[str] = []
    for root, dirs, names in os.walk(SKILL_DIR):
        dirs[:] = [d for d in dirs if d not in EXCLUDE_DIRS]
        for n in sorted(names):
            if n.endswith(EXCLUDE_SUFFIX) or n.startswith("_") and n.endswith(".txt"):
                continue
            files.append(os.path.join(root, n))

    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
        for p in files:
            arc = os.path.join(SKILL_NAME, os.path.relpath(p, SKILL_DIR)).replace("\\", "/")
            z.write(p, arc)

    size = os.path.getsize(zip_path)
    print(f"{zip_path}  ({size / 1024:.1f} KB, {len(files)} files, v{ver})")
    for p in files:
        print("  +", os.path.relpath(p, SKILL_DIR).replace("\\", "/"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
