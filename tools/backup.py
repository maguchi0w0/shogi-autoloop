#!/usr/bin/env python3
"""自動ループの状態を毎日保存する（PLAN.md Phase 7 残りの実装計画 段階1）。

保存するもの:
  daily/<日付>/  台帳（SQLiteの整合した写し）、知見メモ、手入力の案、current の指す版
  champion/<版>/ チャンピオン（版ごとに1回だけ。中身は変わらない）
  git/<コミット>.bundle   ~/shogi。コミットが変わったときだけ作る
  git/yaneuraou-<コミット>.tar.gz  YaneuraOu（maguchi）のソース一式。履歴を浅く取得したリポジトリで、バンドルからは復元できないため

floodgate.json と Discord の Webhook は保存しない（秘密を増やさない）。

  .venv/bin/python tools/backup.py                # 保存
  .venv/bin/python tools/backup.py --verify       # 最新の保存から実際に復元できるかを確かめる
保存先は既定で ~/shogi-backup（SHOGI_BACKUP_DIR で変えられる）。同じディスクの場合、ディスク故障には効かない。
"""

import argparse
import datetime
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
DEST = os.environ.get("SHOGI_BACKUP_DIR", os.path.expanduser("~/shogi-backup"))
STATE = os.path.join(ROOT, "autoloop", "state")
KEEP_DAILY = 14
KEEP_BUNDLES = 5


def git(repo, *args):
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, check=True).stdout.strip()


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def bundle(repo, name, refs):
    os.makedirs(os.path.join(DEST, "git"), exist_ok=True)
    head = git(repo, "rev-parse", refs[0])
    tags = git(repo, "rev-list", "-1", "--tags") if git(repo, "tag", "-l") else ""
    out = os.path.join(DEST, "git", f"{name}-{head[:12]}-{tags[:8]}.bundle")
    if not os.path.exists(out):
        tmp = out + ".tmp"
        git(repo, "bundle", "create", tmp, *refs)
        os.replace(tmp, out)
    # 古いものを消す（新しい順に残す）
    olds = sorted((p for p in os.listdir(os.path.join(DEST, "git")) if p.startswith(name + "-")),
                  key=lambda p: os.path.getmtime(os.path.join(DEST, "git", p)), reverse=True)
    for p in olds[KEEP_BUNDLES:]:
        os.remove(os.path.join(DEST, "git", p))
    return out


def source_archive(repo, name, ref):
    os.makedirs(os.path.join(DEST, "git"), exist_ok=True)
    head = git(repo, "rev-parse", ref)
    out = os.path.join(DEST, "git", f"{name}-{head[:12]}.tar.gz")
    if not os.path.exists(out):
        tmp = out + ".tmp"
        git(repo, "archive", "--format=tar.gz", "-o", tmp, ref)
        os.replace(tmp, out)
    olds = sorted((p for p in os.listdir(os.path.join(DEST, "git")) if p.startswith(name + "-")),
                  key=lambda p: os.path.getmtime(os.path.join(DEST, "git", p)), reverse=True)
    for p in olds[KEEP_BUNDLES:]:
        os.remove(os.path.join(DEST, "git", p))
    return out


def backup():
    day = datetime.datetime.now().strftime("%Y%m%d")
    d = os.path.join(DEST, "daily", day)
    os.makedirs(d, exist_ok=True)
    # 台帳はループが動いたままでも整合した写しを取る
    src = sqlite3.connect(os.path.join(STATE, "loop.db"))
    dst = sqlite3.connect(os.path.join(d, "loop.db"))
    with dst:
        src.backup(dst)
    src.close()
    dst.close()
    for name in ("knowledge.md", "inbox.md", "floodgate_rating.jsonl", "floodgate_rating14.jsonl"):
        p = os.path.join(STATE, name)
        if os.path.exists(p):
            shutil.copy2(p, d)
    champ = os.path.join(ROOT, "champion")
    versions = sorted(v for v in os.listdir(champ) if v.startswith("v") and v[1:].isdigit())
    for v in versions:
        out = os.path.join(DEST, "champion", v)
        if not os.path.isdir(out):
            tmp = out + ".tmp"
            shutil.rmtree(tmp, ignore_errors=True)
            shutil.copytree(os.path.join(champ, v), tmp)
            os.replace(tmp, out)
    # meta.json は修復で更新されることがあるので、毎回写す
    for v in versions:
        shutil.copy2(os.path.join(champ, v, "meta.json"), os.path.join(DEST, "champion", v, "meta.json"))
    with open(os.path.join(d, "current.txt"), "w") as f:
        f.write(os.readlink(os.path.join(champ, "current")) + "\n")
    bundle(ROOT, "shogi", ["HEAD", "--tags"])
    source_archive(os.path.join(ROOT, "YaneuraOu"), "yaneuraou", "maguchi")
    days = sorted(os.listdir(os.path.join(DEST, "daily")), reverse=True)
    for old in days[KEEP_DAILY:]:
        shutil.rmtree(os.path.join(DEST, "daily", old), ignore_errors=True)
    return d


def verify():
    """最新の保存から、一時フォルダへ実際に復元して確かめる。問題の一覧を返す。"""
    problems = []
    day = sorted(os.listdir(os.path.join(DEST, "daily")))[-1]
    d = os.path.join(DEST, "daily", day)
    with tempfile.TemporaryDirectory() as t:
        db_copy = os.path.join(t, "loop.db")
        shutil.copy2(os.path.join(d, "loop.db"), db_copy)
        c = sqlite3.connect(db_copy)
        if c.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            problems.append("台帳の整合性検査に失敗")
        counts = {k: c.execute(f"SELECT COUNT(*) FROM {k}").fetchone()[0] for k in ("ideas", "experiments", "events")}
        c.close()
        if not counts["ideas"]:
            problems.append("台帳が空")
        print(f"台帳 {day}: {counts}")
        def newest(name):
            files = sorted((p for p in os.listdir(os.path.join(DEST, "git")) if p.startswith(name + "-")),
                           key=lambda p: os.path.getmtime(os.path.join(DEST, "git", p)))
            return os.path.join(DEST, "git", files[-1])
        out = os.path.join(t, "shogi")
        r = subprocess.run(["git", "clone", "-q", newest("shogi"), out], capture_output=True, text=True)
        if r.returncode != 0:
            problems.append(f"shogi の復元に失敗: {r.stderr[-200:]}")
        else:
            print(f"shogi: {git(out, 'log', '--oneline', '-1')[:70]}")
        out = os.path.join(t, "yaneuraou")
        os.makedirs(out)
        r = subprocess.run(["tar", "xzf", newest("yaneuraou"), "-C", out], capture_output=True, text=True)
        search = os.path.join(out, "source", "engine", "yaneuraou-engine", "yaneuraou-search.cpp")
        if r.returncode != 0 or not os.path.exists(search):
            problems.append(f"yaneuraou の復元に失敗: {r.stderr[-200:]}")
        else:
            print(f"yaneuraou: {os.path.basename(newest('yaneuraou'))}（探索のソースあり）")
    current = open(os.path.join(d, "current.txt")).read().strip()
    for v in sorted(os.listdir(os.path.join(DEST, "champion"))):
        base = os.path.join(DEST, "champion", v)
        with open(os.path.join(base, "meta.json")) as f:
            meta = json.load(f)
        for key, rel in (("binary_sha256", "YaneuraOu-NNUE"), ("eval_sha256", "eval/nn.bin")):
            if meta.get(key) and sha256(os.path.join(base, rel)) != meta[key]:
                problems.append(f"{v}/{rel} のハッシュが違う")
    if not os.path.isdir(os.path.join(DEST, "champion", current)):
        problems.append(f"current の {current} が保存されていない")
    print(f"current: {current}")
    return problems


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--verify", action="store_true")
    args = ap.parse_args()
    if args.verify:
        problems = verify()
        print("問題: " + ("; ".join(problems) if problems else "なし"))
        return 1 if problems else 0
    print(f"保存しました: {backup()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
