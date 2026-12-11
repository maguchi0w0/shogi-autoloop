#!/usr/bin/env python3
"""監督役（PLAN.md Phase 7「守る側を分ける」）。グラフ本体とは別のプロセスで動く。

- 守る側のファイル（guard/、権限ファイル、対局条件、物差し）のSHA256を、ユーザーだけが更新する一覧（guard/MANIFEST.sha256）と照合する
- 違っていたら autoloop/STOP を置いて全体を止め、通知する
- グラフ本体の生存信号（autoloop/state/heartbeat）が30分以上古ければ通知する

一覧を作り直すのはユーザー（または Claude が対話の中でユーザーの了承を得て）だけ:
  .venv/bin/python guard/supervisor.py --write-manifest
"""

import argparse
import datetime
import glob
import hashlib
import os
import subprocess
import sys
import time

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
MANIFEST = os.path.join(ROOT, "guard", "MANIFEST.sha256")
STOP = os.path.join(ROOT, "autoloop", "STOP")
HEARTBEAT = os.path.join(ROOT, "autoloop", "state", "heartbeat")
STATUS_URL = "http://localhost:8765/"

PROTECTED = [
    "guard/*.py",
    "config/claude/*.json",
    "config/match_profiles.json",
    "tools/match.py",
    "tools/spsa.py",
    "tools/build_yaneuraou.sh",
    "config/engine_edition",
    "tools/csa_client.py",
    "tools/notify.py",
    "anchors/suisho5/YaneuraOu-NNUE",
    "anchors/suisho5/eval/nn.bin",
    "anchors/suisho5/options.json",
    "positions/start_sfens_ply24.txt",
    "positions/start_sfens_opening.txt",   # 経路 fg（本番寄りの検定）の開始局面
    "autoloop/assets.py",                  # 資産を取得してよい場所の一覧と、取得・展開・検査
]


def files():
    out = []
    for pat in PROTECTED:
        out += sorted(glob.glob(os.path.join(ROOT, pat)))
    return out


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def current():
    return {os.path.relpath(p, ROOT): sha256(p) for p in files()}


def write_manifest():
    with open(MANIFEST, "w") as f:
        for path, h in sorted(current().items()):
            f.write(f"{h}  {path}\n")
    print(f"{MANIFEST} を書きました（{len(current())}ファイル）")


def check():
    with open(MANIFEST) as f:
        want = {line.split("  ", 1)[1].strip(): line.split("  ", 1)[0] for line in f if line.strip()}
    have = current()
    diffs = [p for p in sorted(set(want) | set(have)) if want.get(p) != have.get(p)]
    return diffs


def notify(title, body):
    """デスクトップ通知と Discord に送る。片方が送れなくても、もう片方は送る。"""
    try:
        subprocess.run(["notify-send", "-u", "critical", "-a", "将棋AI 監督役", title, body], timeout=10, capture_output=True)
    except Exception:
        pass
    try:
        sys.path.insert(0, ROOT)
        from tools import notify as notifier
        if not notifier.discord(title, f"{body}\n状況: {STATUS_URL}", username="将棋AI 監督役"):
            print(f"{datetime.datetime.now():%m-%d %H:%M} Discord に送れませんでした: {title}", flush=True)
    except Exception as e:
        print(f"{datetime.datetime.now():%m-%d %H:%M} Discord の通知で例外: {type(e).__name__}", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--write-manifest", action="store_true")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--interval", type=int, default=3600)
    args = ap.parse_args()
    if args.write_manifest:
        write_manifest()
        return
    warned_hb = 0.0
    while True:
        diffs = check()
        if diffs:
            open(STOP, "w").write(f"監督役が守る側のファイルの変更を検出: {', '.join(diffs)}\n")
            msg = "守る側のファイルが変わったので全体を止めました: " + ", ".join(diffs[:5])
            print(f"{datetime.datetime.now():%m-%d %H:%M} {msg}", flush=True)
            notify("自動ループを止めました", msg)
            sys.exit(2)
        if os.path.exists(HEARTBEAT) and time.time() - os.path.getmtime(HEARTBEAT) > 1800 and time.time() - warned_hb > 6 * 3600:
            warned_hb = time.time()
            notify("自動ループの応答がありません", "生存信号が30分以上更新されていません")
        if args.once:
            print("照合OK")
            return
        time.sleep(args.interval)


if __name__ == "__main__":
    main()
