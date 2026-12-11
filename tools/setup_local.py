#!/usr/bin/env python3
"""clone した場所に合わせて設定を書き換え、最初のチャンピオンと物差しを作る。

  # 1. 設定ファイルの中の __SHOGI_ROOT__ を、このフォルダの絶対パスに置き換える（何度実行してもよい）
  .venv/bin/python tools/setup_local.py paths

  # 2. ビルドした実行ファイルと評価関数から champion/v1 と anchors/suisho5 を作る（既にあれば何もせずに止まる）
  .venv/bin/python tools/setup_local.py champion --engine work/init/bin/YaneuraOu-NNUE --eval-dir <nn.bin のあるフォルダ> --fv-scale 24

どちらも、終わったら guard/supervisor.py --write-manifest で監督役の一覧を作り直す。
"""

import argparse
import datetime
import glob
import json
import os
import shutil
import subprocess
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)
from guard.promote import sha256  # noqa: E402

MARK = "__SHOGI_ROOT__"
FILES = ["config/claude/*.json", "config/*.json", "config/*.json5", "deploy/systemd/*.service"]


def paths():
    n = 0
    for pat in FILES:
        for p in sorted(glob.glob(os.path.join(ROOT, pat))):
            with open(p, encoding="utf-8") as f:
                s = f.read()
            if MARK in s:
                with open(p, "w", encoding="utf-8") as f:
                    f.write(s.replace(MARK, ROOT))
                print("書き換えました:", os.path.relpath(p, ROOT))
                n += 1
    print(f"{n}ファイル")


def champion(args):
    v1, anchor = os.path.join(ROOT, "champion", "v1"), os.path.join(ROOT, "anchors", "suisho5")
    for d in (v1, anchor):
        if os.path.exists(d):
            sys.exit(f"{d} が既にあるので止めます")
    nn = os.path.join(args.eval_dir, "nn.bin")
    if not os.path.isfile(nn):
        sys.exit(f"{nn} がありません")
    os.makedirs(os.path.join(v1, "eval"))
    shutil.copy2(args.engine, os.path.join(v1, "YaneuraOu-NNUE"))
    for name in ("nn.bin", "progress.bin"):   # progress.bin は NAGISA の形式だけが使う
        src = os.path.join(args.eval_dir, name)
        if os.path.isfile(src):
            shutil.copy2(src, os.path.join(v1, "eval", name))
    with open(os.path.join(v1, "options.json"), "w") as f:
        json.dump({"FV_SCALE": str(args.fv_scale)}, f)
    commit = subprocess.run(["git", "-C", os.path.join(ROOT, "YaneuraOu"), "rev-parse", "HEAD"],
                            capture_output=True, text=True, check=True).stdout.strip()
    with open(os.path.join(v1, "meta.json"), "w") as f:
        json.dump({"version": "v1", "created": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
                   "yaneuraou_branch": "maguchi", "yaneuraou_commit": commit,
                   "binary_sha256": sha256(os.path.join(v1, "YaneuraOu-NNUE")), "eval_sha256": sha256(nn),
                   "book": "なし", "experiment": None, "note": "初代チャンピオン"}, f, ensure_ascii=False, indent=2)
    shutil.copytree(v1, anchor)   # 物差し: 最初の版を凍結したもの
    for base, _, names in os.walk(anchor):
        for name in names:
            p = os.path.join(base, name)
            os.chmod(p, 0o555 if name == "YaneuraOu-NNUE" else 0o444)
    for link in ("current", "floodgate-engine"):
        os.symlink("v1", os.path.join(ROOT, "champion", link))
    print("champion/v1 と anchors/suisho5 を作りました")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("paths")
    c = sub.add_parser("champion")
    c.add_argument("--engine", required=True)
    c.add_argument("--eval-dir", required=True)
    c.add_argument("--fv-scale", type=int, default=24, help="水匠5は24、NAGISA_V3は28")
    args = ap.parse_args()
    paths() if args.cmd == "paths" else champion(args)


if __name__ == "__main__":
    main()
