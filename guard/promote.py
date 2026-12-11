"""7 採用: 合格した候補を新しいチャンピオンの版にする（PLAN.md Phase 7、メタループが触れない領域）。

champion/v<N>/ に実行ファイル・評価関数・USIオプション・来歴をまとめ、champion/current を付け替える。
コードを変えた実験は、やねうら王の maguchi ブランチに取り込み、タグ champion-v<N> を付ける。
"""

import datetime
import hashlib
import json
import os
import shutil
import subprocess

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
CHAMP = os.path.join(ROOT, "champion")
YANE = os.path.join(ROOT, "YaneuraOu")


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def current_version():
    return os.readlink(os.path.join(CHAMP, "current"))


def next_version():
    nums = [int(d[1:]) for d in os.listdir(CHAMP) if d.startswith("v") and d[1:].isdigit()]
    return f"v{max(nums) + 1}"


def git(*args, cwd=YANE):
    return subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, check=True).stdout.strip()


def book_of(options_path):
    """options.json に定跡の設定があれば、その置き場所と名前を返す（来歴に残す）。無ければ「なし」。"""
    with open(options_path) as f:
        o = json.load(f)
    if str(o.get("USI_OwnBook", "false")).lower() != "true" or o.get("BookFile", "no_book") == "no_book":
        return "なし"
    book = {"dir": o.get("BookDir", "book"), "file": o.get("BookFile")}
    try:   # 取得元と中身の sha256（Floodgateに出す前の照合と、取り直すときに使う）
        with open(os.path.join(book["dir"], "SOURCE.json")) as f:
            src = json.load(f)
        book.update(url=src.get("url"), db_sha256=src.get("db_sha256"))
        if isinstance(src.get("layers"), list):   # 重ねた定跡: 各層の取得元と中身も残す（取り直すときに使う）
            book["layers"] = [{k: x.get(k) for k in ("url", "file", "db_sha256")} for x in src["layers"]]
    except (OSError, ValueError, AttributeError):
        pass
    return book


def promote(candidate_dir, experiment_id, branch=None, note=""):
    """candidate_dir（YaneuraOu-NNUE・eval/・options.json がある）を新しい版にする。戻り値: 版の名前。"""
    parent = current_version()
    ver = next_version()
    dst = os.path.join(CHAMP, ver)
    os.makedirs(os.path.join(dst, "eval"))
    shutil.copy2(os.path.join(candidate_dir, "YaneuraOu-NNUE"), dst)
    # 評価関数のフォルダは丸ごと写す（NAGISA_V3 は progress.bin も要る）
    src_eval = os.path.realpath(os.path.join(candidate_dir, "eval"))
    for name in os.listdir(src_eval):
        shutil.copy2(os.path.join(src_eval, name), os.path.join(dst, "eval", name))
    shutil.copy2(os.path.join(candidate_dir, "options.json"), dst)
    commit = None
    if branch:
        # コードを変えた実験: maguchi に取り込んでタグを付ける（maguchi はこの関数以外では動かさない）
        git("merge", "--ff-only", branch)
        commit = git("rev-parse", "HEAD")
        git("tag", f"champion-{ver}")
    meta = {
        "version": ver, "parent": parent, "experiment": experiment_id,
        "created": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
        "yaneuraou_commit": commit or json.load(open(os.path.join(CHAMP, parent, "meta.json"))).get("yaneuraou_commit"),
        "binary_sha256": sha256(os.path.join(dst, "YaneuraOu-NNUE")),
        "eval_sha256": sha256(os.path.join(dst, "eval", "nn.bin")),
        "book": book_of(os.path.join(dst, "options.json")), "note": note,
    }
    with open(os.path.join(dst, "meta.json"), "w") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)
    tmp = os.path.join(CHAMP, "current.tmp")
    if os.path.lexists(tmp):
        os.remove(tmp)
    os.symlink(ver, tmp)
    os.replace(tmp, os.path.join(CHAMP, "current"))  # 付け替えは一度に
    return ver


def point_floodgate_to_current(target=None):
    """Floodgateモードに入るときに、Floodgateに出す版を current（または同じ探索のPGO版 target）に合わせる。"""
    ver = target or current_version()
    tmp = os.path.join(CHAMP, "floodgate-engine.tmp")
    if os.path.lexists(tmp):
        os.remove(tmp)
    os.symlink(ver, tmp)
    os.replace(tmp, os.path.join(CHAMP, "floodgate-engine"))
    return ver
