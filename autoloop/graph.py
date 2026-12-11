#!/usr/bin/env python3
"""自動強化ループのグラフ本体（PLAN.md Phase 7）。

1つのプロセスで動き、数秒ごとに tick() で次の仕事を決める。
- CPUを使う仕事（ビルド・対局・物差し・ガントレット）は同時に1つだけ
- LLMの仕事（調査・設計・実装・要約）は同時に1つだけ。対局の間に次の案の設計・実装を進める（B3）
- 状態はすべて SQLite（autoloop/state/loop.db）にあり、どこで止まっても続きから再開できる

この版で動くもの: 外側ループ（R1 情報収集・S 自主発案・手入力・R2 抽出・R3 優先順位）、
内側ループ（1 選択〜8 記録。L1=USIオプションの変更、L2=定数のSPSA調整、L3=探索コードの変更）、物差し、Floodgateモード、M 監視。
まだ動かさないもの（台帳に記録だけする）: L0・L4・L5、プロジェクト枠、G のふかうら王、D 統計診断、メタループ。

使い方:
  .venv/bin/python autoloop/graph.py run        # 常駐（systemd のユーザーサービスから起動する）
  .venv/bin/python autoloop/graph.py status     # 今の状態を表示
  SHOGI_FAKE=1 SHOGI_AUTOLOOP_DB=/tmp/x/loop.db SHOGI_AUTOLOOP_STATE=/tmp/x/state SHOGI_AUTOLOOP_WORK=/tmp/x/work ... run --ticks 200
                                                # 偽のエンジンと偽のClaudeで空回し（B5）。3つとも別の場所にしないと動かない
"""

import argparse
import datetime
import glob
import json
import os
import random
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
import traceback
import types

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

from autoloop import assets, diagnose, fgname  # noqa: E402
from autoloop.db import DB, now  # noqa: E402
from autoloop.meta import PROMPT_NAMES, MetaLoop  # noqa: E402
from autoloop.project import ProjectTrack  # noqa: E402
from guard import claude_runner, diffcheck, judge, promote, sandbox  # noqa: E402
from tools import notify as notifier  # noqa: E402

FAKE = os.environ.get("SHOGI_FAKE") == "1"
PY = os.path.join(ROOT, ".venv", "bin", "python")
# 空回しのときは本番の状態と作業場所を汚さないよう、別の場所を使う
STATE = os.environ.get("SHOGI_AUTOLOOP_STATE", os.path.join(ROOT, "autoloop", "state"))
WORK = os.environ.get("SHOGI_AUTOLOOP_WORK", os.path.join(ROOT, "work"))
PROMPTS = os.path.join(ROOT, "autoloop", "prompts")
STOP_FILE = os.path.join(ROOT, "autoloop", "STOP")
RESTART_FILE = os.path.join(ROOT, "autoloop", "RESTART")   # 置くと、仕事の切れ目で新しいコードに入れ替える
RESTART_EXIT = 75   # systemd の Restart=on-failure で起動し直してもらう終了コード
FLOODGATE_STOP = os.path.join(ROOT, "FLOODGATE_STOP")
if FAKE:
    # 空回しは本番の合図ファイルを読まない・消さない（2026-11-11: 空回しが本番用の RESTART を消した）
    STOP_FILE, RESTART_FILE, FLOODGATE_STOP = (os.path.join(STATE, n) for n in ("STOP", "RESTART", "FLOODGATE_STOP"))
INBOX = os.path.join(STATE, "inbox.md")
KNOWLEDGE = os.path.join(STATE, "knowledge.md")
# 経路 fg（本番寄りの検定）の開始局面: 初期局面と、そこから2手の代表的な局面。定跡の効果が出るように浅い局面から始める
OPENINGS = os.path.join(ROOT, "positions", "start_sfens_opening.txt")
LOG_DIR = os.path.join(ROOT, "logs", "autoloop")

CFG = {
    "refill_threshold": 10,          # 未着手がこれを切ったら補充
    "research_interval_days": 7,     # 週1回の差分巡回
    "max_inflight": 2,               # 同時に進める実験（1つが対局中、もう1つを準備）
    "max_fix": 3,                    # 実装のやり直しの上限
    "max_reimpl": 2,                 # 土台の更新で載せ直せなかったとき、新しい土台に実装し直す回数の上限
    "yardstick_interval_days": 7,
    "yardstick_games": 20000,
    "spsa_pairs_per_param": 1500,    # 5b SPSA の組数（1組2局）。定数の数に比例させ、下限と上限で抑える
    "spsa_min_pairs": 4000,
    "spsa_max_pairs": 12000,         # 24,000局。stc で約4時間
    "spsa_max_params": 8,
    "gauntlet_every": 10,            # 採用10件ごと
    "gauntlet_past_games": 5000,
    "gauntlet_lookback": 10,         # 相手にする過去のチャンピオン（この版数だけ前。無ければ v1）
    "gauntlet_dl_games": 1000,       # ふかうら王＋dlshogi（4局同時で約9時間）。多様な相手での確認で、ずれの判定には使わない
    # Floodgateには、かなり強くなったときだけ出して戦績を確かめる（ふだんはローカルの検定を優先。2026-11-04 変更）
    "floodgate_elo_trigger": 50.0,   # 前回Floodgateに出した版から、採用の保守値の合計でこれだけ伸びたら
    "floodgate_min_gap_days": 3,     # 前回のFloodgateモードの終わりから最低これだけ空ける
    "floodgate_days": 4.0,           # 1日・約40局ではレートの誤差が±120（1σ）。4日・約160局で±60（2026-11-17 変更）
    "floodgate_games": 200,
    "big_refill_threshold": 2,       # 大きい施策（経路 fg）の未着手がこれを切ったら、その種類の案を補充する
    "parked_notify_elo": 8.0,        # 自動で流せない案（手動・プロジェクト待ち）のうち、見込みElo×確からしさがこれ以上なら人に知らせる
    "floodgate_ponder": True,        # 相手の手番中も先読みする（tools/csa_client.py --ponder）
    "disk_warn": 0.20,
    "disk_stop": 0.10,
    "llm_retry_minutes": 30,         # 利用上限のときの再試行の間隔
    # CPUの仕事（対局・ビルド・学習）の作業フォルダに、この分数だけ何も書かれなければ「進んでいない」と知らせる。
    # 対局は1局ごと、ビルドと学習は途中経過を書く。実測の最大は、検定で約3分、検出ビルドの bench で22分
    "stall_minutes": 60,
    # 本番条件の確認（300秒+10秒、1局ずつ）は、正常でも1局が終わるまで何も書かない。上限は 300秒×2 + 10秒×320手 で約63分、実測の最大は66分
    "stall_minutes_prod": 90,
    "stall_repeat_hours": 6,         # 進まないままのとき、知らせ直す間隔
}


def log(msg):
    print(f"{datetime.datetime.now():%m-%d %H:%M:%S} {msg}", flush=True)


def notify(title, body="", files=()):
    """デスクトップ通知と Discord（tools/notify.py）。送れなくても止まらない。空回しでは送らない。"""
    if FAKE:
        log(f"通知（空回しなので送らない）: {title} {body}")
        return
    notifier.send(title, body, files, app="将棋AI 自動ループ")


def days_since(ts):
    if not ts:
        return 1e9
    t = datetime.datetime.fromisoformat(ts)
    return (datetime.datetime.now(datetime.timezone.utc) - t).total_seconds() / 86400


# 6b（本番条件の確認）を採用の前に省いてよいのは、このファイルの中だけの変更で、時間・スレッド・入出力に触れていないもの
PROD_SKIP_FILES = ("yaneuraou-search.cpp", "yaneuraou-search.h", "movepick.cpp", "movepick.h", "history.h")
# 語の途中でも拾う（totalTime、mainThread、stopOnPonderhit、check_time など）。余分に拾うぶんには、確認を1回多く行うだけ
PROD_SENSITIVE = re.compile(r"time|ponder|thread|limits|elapsed|optimum|maximum|callsCnt|increaseDepth|fallingEval|BestMoveChanges|"
                            r"bestMoveInstability|nodesEffort|main_manager|now\s*\(|sleep|chrono|NetworkDelay|sync_|cout|\bcin\b|hash|"
                            r"nodes_searched|options", re.I)

SANDBOX_HOLD = "サンドボックス（bwrap）が作れない。AppArmorの設定を直すと自動で再開する（deploy/README.md）"


def sandbox_works():
    """bwrapのサンドボックスが作れるか。systemdの下ではAppArmorの非特権ユーザー名前空間の制限で失敗することがある。"""
    if FAKE:
        return True
    try:
        return sandbox.run(["true"], timeout=60) == 0
    except OSError:
        return False


# 実験の options に書いてはいけないUSIオプション（機械・通信・持ち時間の縮尺・対局の決まり・評価関数と定跡の置き場所）。
# 候補だけスレッドを増やして勝つ、本番の通信の余裕を上書きして時間切れになる、といったことを防ぐ。
# 定跡の置き場所（BookDir / BookFile / USI_OwnBook）は、資産を取得したときにグラフ本体だけが決める
OPTION_DENY = frozenset(("Threads", "USI_Hash", "NetworkDelay", "NetworkDelay2", "MinimumThinkingTime", "RoundUpToFullSecond",
                         "USI_Ponder", "Stochastic_Ponder", "EvalDir", "BookDir", "BookFile", "USI_OwnBook", "BookOnTheFly",
                         "MaxMovesToDraw", "EnteringKingRule", "ResignValue", "NumaPolicy", "DebugLogFile", "MultiPV",
                         "DepthLimit", "NodesLimit", "WriteDebugLog", "GenerateAllLegalMoves"))
# 定跡の資産を使うときの土台の値（設計役の値で上書きできる）。既定値のままだと16手目までしか使わず、手数つきの一致になる
BOOK_BASE = {"IgnoreBookPly": "true", "BookMoves": "999", "BookDepthLimit": "0", "FlippedBook": "true"}
# 定跡を使わない対局（短時間の検定・SPSA・物差し・ガントレット）で、定跡つきのチャンピオンの設定を打ち消す
NO_BOOK = ("USI_OwnBook=false", "BookFile=no_book")
# 定跡の確認（tools/book_probe.py）で、いちばん上の層から抜いて確かめる局面の数と、合格にする一致の割合。
# 抜いた局面は「その定跡に実際に入っている局面」だが、設計役が足した設定（評価値の下限 BookEvalBlackLimit / BookEvalWhiteLimit、
# BookIgnoreRate など）で一部は定跡の手を指さずに探索に入る。全部の一致を求めると設定の違いで落ちるので、6割で合格にする。
# 定跡が読めていない・重ね方を間違えたときは0割になるので、6割でも見分けられる
PROBE_SAMPLES = 10
PROBE_SAMPLE_PASS = 0.6
# 定跡つきどうしの fg の検定の開始局面（チャンピオンの定跡の木を歩いて作る）。
# 初期局面からだと、両方が同じ定跡の筋を即指しで繰り返すので、定跡の中の違う局面から始めて、進行を散らす
BOOK_START_COUNT = 1000       # 作る局面の数（match.py は対局数の半分だけ、重複なしで選ぶ。fg は上限1,200局で600局面）
BOOK_START_PLIES = (8, 24)    # 初期局面から進める手数の範囲
BOOK_START_DIFF = 10          # 最善の手との評価値の差がこれ以下の手から選ぶ（差を広げると形勢の偏った局面が混ざり、定跡からも早く外れる。
#                               新ペタショックでは 10 で1,000局面が1秒以内に集まり、0 だと46局面しか作れない）
BOOK_STAT_POSITIONS = 300     # 「定跡が続く手数」を数える局面の数（目安なので全部は数えない）
REACH_GAMES_MIN = 30          # 実戦の棋譜がこれ以上あって、新しい層の局面を通った局が0なら、重ねても何も変わらないので検定しない
REACH_GAMES_MAX = 300         # 数える棋譜の上限（新しいものから）
BOOK_FOLLOW_MAX = 160         # 定跡をたどる手数の上限（千日手の筋で回り続けないように）
_OPTION_TABLE = {}


def book_start_positions(book_dir, seed, limits, want=BOOK_START_COUNT):
    """定跡の木を初期局面から歩いて、開始局面（手数つきの sfen）を重複なしで作る。乱数の種が同じなら同じ結果になる。
    採るのは「定跡に入っていて、土台の設定（評価値の下限 limits）でも定跡の手を指せる局面」だけ。
    定跡の手を指した直後の局面が定跡に無いことが多く（新ペタショックで4割）、そこから始めると最初の手から探索になるため。"""
    import cshogi   # 局面を進めるのに使う（.venv に入っている）
    rng = random.Random(seed)
    out = {}
    with assets.Book(book_dir) as book:
        for _ in range(want * 30):
            if len(out) >= want:
                break
            n = rng.randint(*BOOK_START_PLIES)
            b = cshogi.Board()
            last_ok = None
            while True:
                hit = book.find(b.sfen())
                if not hit:
                    break
                best = max(v for _m, v in hit[1])
                if best < limits["b" if b.turn == cshogi.BLACK else "w"]:
                    break
                last_ok = (b.sfen(), b.move_number - 1)
                if b.move_number - 1 >= n:
                    break
                m = b.move_from_usi(rng.choice([m for m, v in hit[1] if v >= best - BOOK_START_DIFF]))
                if not b.is_legal(m):
                    break
                b.push(m)
            if last_ok and last_ok[1] >= BOOK_START_PLIES[0]:
                out.setdefault(last_ok[0], None)
    return list(out)


def book_reach(book_dir, new_layers, games_dir=None):
    """Floodgateの実戦の棋譜のうち、新しく重ねる層の局面を一度でも通った局の数を数える。戻り値: {'games', 'reached'}。
    途中の局面からしか効かない定跡は、実戦でその局面まで進まなければ何も変えない。検定（十数時間）の前に、届くかどうかを見る"""
    import glob
    import cshogi
    from cshogi import CSA
    files = [os.path.join(book_dir, x) for x in assets.book_layers(book_dir)][:new_layers]
    games = reached = 0
    with assets.Book(files=files) as book:
        # 新しいものから数える。ファイル名は <先手>+<後手>+<日時>.csa なので、名前の順ではなく末尾の日時の順に並べる
        # （名前の順だと、登録名が変わったときに自分が先手の局の並びが変わり、上限を超えた分の落ち方が偏る）
        paths = sorted(glob.glob(os.path.join(games_dir or os.path.join(ROOT, "games"), "*.csa")),
                       key=lambda x: (os.path.basename(x).rsplit("+", 1)[-1], x))
        for path in paths[-REACH_GAMES_MAX:]:
            try:
                k = CSA.Parser.parse_file(path)[0]
                if not any(fgname.is_me(x) for x in k.names):   # 自分の棋譜だけ（古い名前と、版ごとの名前）
                    continue
                b = cshogi.Board(k.sfen)
                hit = False
                for m in k.moves:
                    if book.find(b.sfen()):
                        hit = True
                        break
                    b.push(m)
            except Exception:  # noqa: BLE001  読めない棋譜は数えない
                continue
            games += 1
            reached += hit
    return {"games": games, "reached": reached}


def floodgate_engine_state(link):
    """Floodgateに出す版のリンク（champion/floodgate-engine）から、(いま出ている版, 異常のときに戻る版 または None) を読む。
    戻る版の決め方は tools/csa_client.py の rollback と同じ（meta.json の parent。そのフォルダが無ければ戻れない）。"""
    real = os.path.realpath(link)
    if not os.path.isdir(real):
        return None, None
    try:
        with open(os.path.join(real, "meta.json")) as f:
            parent = json.load(f).get("parent")
    except (OSError, ValueError):
        parent = None
    if not parent or not os.path.isdir(os.path.join(os.path.dirname(real), str(parent))):
        parent = None
    return os.path.basename(real), parent


def book_limits(options):
    """定跡の手を指す評価値の下限（手番の側から見た値。先手番・後手番）。やねうら王の既定値は 0 と -140。"""
    def num(k, default):
        try:
            return int(options.get(k, default))
        except (TypeError, ValueError):
            return default
    return {"b": num("BookEvalBlackLimit", 0), "w": num("BookEvalWhiteLimit", -140)}


def book_follow(book, sfen, limits, new_layers=0):
    """sfen から、定跡の最善の手をたどれる手数を数える。戻り値: (続いた手数, 新しい層の手に初めて入るまでの手数 または None)。
    実際の対局は、2つのエンジンが別々の定跡と設定で交互に指すので、これは目安。"""
    import cshogi
    b = cshogi.Board(sfen)
    plies, first_new = 0, None
    while plies < BOOK_FOLLOW_MAX:
        hit = book.find(b.sfen())
        if not hit:
            break
        move, value = max(hit[1], key=lambda x: x[1])
        if value < limits["b" if b.turn == cshogi.BLACK else "w"]:
            break
        m = b.move_from_usi(move)
        if not b.is_legal(m):
            break
        if first_new is None and hit[0] < new_layers:
            first_new = plies
        b.push(m)
        plies += 1
    return plies, first_new


def book_use(jsonl, name, book_dir, new_layers=0):
    """fg の棋譜から、name（候補）が定跡の手を指した手数と、新しい層の手を指した局の割合を数える。読めなければ None。
    定跡の木を歩いた目安（book_start_stats）と違い、探索で進んだあとに定跡の局面へ合流した分も数に入る。"""
    import cshogi
    try:
        games = plies = new_plies = new_games = 0
        with assets.Book(book_dir) as book, open(jsonl) as f:
            for line in f:
                g = json.loads(line)
                side = cshogi.BLACK if g.get("black") == name else cshogi.WHITE
                b = cshogi.Board(g["sfen"])
                games += 1
                used_new = 0
                for mv in g.get("moves", []):
                    if b.turn == side:
                        hit = book.find(b.sfen())
                        if hit and mv in [m for m, _v in hit[1]]:
                            plies += 1
                            used_new += hit[0] < new_layers
                    b.push(b.move_from_usi(mv))
                new_plies += used_new
                new_games += used_new > 0
        if not games:
            return None
        return {"games": games, "book_plies": round(plies / games, 1), "new_layer_games": round(new_games / games, 3),
                "new_layer_plies": round(new_plies / games, 2)}
    except Exception:  # noqa: BLE001  数えられなくても検定の結果は変えない
        return None


def book_start_stats(positions, base_dir, base_options, cand_dir, cand_options, new_layers):
    """開始局面について、定跡が続く手数（土台・候補）と、候補が新しい層の手に入る割合を数える（重ねた定跡がどれだけ使われるかの目安）。"""
    step = max(1, len(positions) // BOOK_STAT_POSITIONS)
    some = positions[::step][:BOOK_STAT_POSITIONS]
    with assets.Book(base_dir) as base, assets.Book(cand_dir) as cand:
        bl, cl = book_limits(base_options), book_limits(cand_options)
        base_plies = [book_follow(base, x, bl)[0] for x in some]
        cand_res = [book_follow(cand, x, cl, new_layers) for x in some]
    n = max(1, len(some))
    entered = [f for _p, f in cand_res if f is not None]
    return {"counted": len(some), "base_plies": round(sum(base_plies) / n, 1), "cand_plies": round(sum(p for p, _f in cand_res) / n, 1),
            "new_layer_rate": round(len(entered) / n, 3),
            "new_layer_after": round(sum(entered) / len(entered), 1) if entered else None}


def engine_option_table(exe):
    """エンジンの `usi` の返事から、オプションの型と範囲を読む。{名前: {'type', 'min', 'max', 'vars'}}。読めなければ None。"""
    exe = os.path.abspath(exe)
    if exe in _OPTION_TABLE:
        return _OPTION_TABLE[exe]
    try:
        r = subprocess.run([exe], input="usi\nquit\n", capture_output=True, text=True, timeout=30, cwd=os.path.dirname(exe))
    except (OSError, subprocess.SubprocessError):
        return None
    table = {}
    for line in r.stdout.splitlines():
        m = re.match(r"option name (\S+) type (\S+)(.*)", line)
        if not m:
            continue
        rest = m.group(3)
        lo, hi = re.search(r" min (-?\d+)", rest), re.search(r" max (-?\d+)", rest)
        table[m.group(1)] = {"type": m.group(2), "min": int(lo.group(1)) if lo else None, "max": int(hi.group(1)) if hi else None,
                             "vars": re.findall(r" var (\S+)", rest)}
    if table:
        _OPTION_TABLE[exe] = table
    return table or None


def clean_options(options, table):
    """設計役が書いた options を確かめて、エンジンに送る文字列にそろえる。戻り値: (options, 問題の説明 または None)。"""
    out = {}
    for k, v in (options or {}).items():
        k = str(k)
        v = ("true" if v else "false") if isinstance(v, bool) else str(v).strip()
        if k in OPTION_DENY:
            return None, f"実験では変えられないオプション: {k}"
        if not re.fullmatch(r"[A-Za-z0-9_]{1,40}", k) or not re.fullmatch(r"[A-Za-z0-9_.+-]{1,40}", v):
            return None, f"オプションの名前か値の形がおかしい: {k[:40]}"
        if table is not None:
            t = table.get(k)
            if t is None:
                return None, f"エンジンにないオプション: {k}"
            if t["type"] == "check":
                v = v.lower()
                if v not in ("true", "false"):
                    return None, f"{k} は true / false で書く"
            elif t["type"] == "spin":
                if not re.fullmatch(r"-?\d+", v) or not (t["min"] is None or t["min"] <= int(v)) or not (t["max"] is None or int(v) <= t["max"]):
                    return None, f"{k} の値 {v} が範囲（{t['min']}〜{t['max']}）にない"
            elif t["type"] == "combo" and v not in t["vars"]:
                return None, f"{k} の値 {v} が選択肢にない"
        out[k] = v
    return out, None


def quote_url(url):
    """通知に載せるURL。Web由来の文字列なので、リンクにならない形にして長さを切る。"""
    return "`" + re.sub(r"[^A-Za-z0-9._/:-]", "", str(url).replace("https://", "").replace("http://", ""))[:120] + "`"


def fg_lines(jsonl, plies=40):
    """fg の棋譜から、同じ進行への偏りを数える。戻り値: {'games', 'lines', 'top3'（上位3つの進行が占める割合）}。読めなければ None。"""
    try:
        heads = {}
        with open(jsonl) as f:
            for line in f:
                g = json.loads(line)
                key = (g.get("sfen"), tuple(g.get("moves", [])[:plies]))
                heads[key] = heads.get(key, 0) + 1
        n = sum(heads.values())
        if not n:
            return None
        return {"games": n, "lines": len(heads), "top3": round(sum(sorted(heads.values(), reverse=True)[:3]) / n, 2)}
    except (OSError, ValueError):
        return None


def spsa_moved(params, values):
    """SPSAの結果が、どれか1つの定数でも既定値から意味のある幅（範囲の1/20。tools/spsa.py の最後のずらし幅）だけ動いたか。"""
    for p in params:
        step = max(1.0, (p["max"] - p["min"]) / 20)
        if abs(float(values.get(p["name"], p["default"])) - p["default"]) >= step:
            return True
    return False


def commit_worktree(worktree, message):
    """実験の変更を作業コピーのブランチにコミットする（土台の更新時のrebaseと、採用時の取り込みに必要）。"""
    subprocess.run(["git", "-C", worktree, "add", "-u", "source"], check=True, capture_output=True)
    if subprocess.run(["git", "-C", worktree, "diff", "--cached", "--quiet"]).returncode != 0:
        subprocess.run(["git", "-C", worktree, "commit", "-q", "-m", message], check=True, capture_output=True)


def branch_ahead_of_maguchi(branch):
    yane = os.path.join(ROOT, "YaneuraOu")
    r = subprocess.run(["git", "-C", yane, "rev-list", "--left-right", "--count", f"maguchi...{branch}"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        return False
    behind, ahead = (int(x) for x in r.stdout.split())
    return behind == 0 and ahead > 0


def check_tunables(tunables, code):
    """設計が返した「調整する定数」を確かめる。戻り値: (定数の一覧, 問題)。コードの定数は spsa_ で始める決まり。"""
    out = []
    for t in tunables or []:
        name, lo, default, hi = t.get("name"), t.get("min"), t.get("default"), t.get("max")
        if not (isinstance(name, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name)):
            return [], f"名前が不正: {name}"
        if code and not name.startswith("spsa_"):
            return [], f"コードの定数は spsa_ で始める: {name}"
        if not all(isinstance(v, int) and not isinstance(v, bool) for v in (lo, default, hi)) or not lo <= default <= hi or lo == hi:
            return [], f"範囲が不正: {t}"
        out.append({"name": name, "default": default, "min": lo, "max": hi})
    if len(out) > CFG["spsa_max_params"]:
        return [], f"定数が多すぎる（{len(out)}個、上限{CFG['spsa_max_params']}個）"
    if len({t["name"] for t in out}) != len(out):
        return [], "定数の名前が重複している"
    return out, None


def finalize_tunables(worktree, base, values):
    """`int spsa_x = 1;` を `constexpr int spsa_x = 値;` に変え、TUNE の行を消す。戻り値: 問題（無ければ None）。"""
    names = subprocess.run(["git", "-C", worktree, "diff", "--name-only", base, "--", "source"],
                           capture_output=True, text=True, check=True).stdout.split()
    texts = {}
    for rel in names:
        with open(os.path.join(worktree, rel), encoding="utf-8", errors="surrogateescape") as f:
            texts[rel] = f.read()
    for name, value in values.items():
        decl = re.compile(rf"^([ \t]*)int[ \t]+{name}[ \t]*=[ \t]*-?\d+[ \t]*;", re.M)
        tune = re.compile(rf"^[ \t]*TUNE\([^\n]*\b{name}\b[^\n]*\);[ \t]*\r?\n", re.M)
        n_decl = sum(len(decl.findall(t)) for t in texts.values())
        n_tune = sum(len(tune.findall(t)) for t in texts.values())
        if n_decl != 1 or n_tune != 1:
            return f"{name}: 宣言 {n_decl} 個、TUNE {n_tune} 行（どちらも1つのはず）"
        for rel, t in texts.items():
            t = decl.sub(lambda m: f"{m.group(1)}constexpr int {name} = {value};", t)
            texts[rel] = tune.sub("", t)
    for rel, t in texts.items():
        with open(os.path.join(worktree, rel), "w", encoding="utf-8", errors="surrogateescape") as f:
            f.write(t)
    return None


def read_prompt(name, **kw):
    with open(os.path.join(PROMPTS, "common.md")) as f:
        common = f.read()
    # メタループが試用中の指示文があれば、そちらを使う（許可した指示文だけ。common.md は常に元のまま）
    override = os.path.join(STATE, "overrides", "prompts", f"{name}.md")
    path = override if name in PROMPT_NAMES and os.path.exists(override) else os.path.join(PROMPTS, f"{name}.md")
    with open(path) as f:
        body = f.read()
    for k, v in kw.items():
        body = body.replace("{" + k + "}", v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, indent=1))
    return common + "\n\n" + body


def newest_mtime(dirs, depth=3):
    """フォルダの中（depth 段まで）でいちばん新しい更新時刻。何も無ければ 0。"""
    best = 0.0
    todo = [(d, 0) for d in dirs]
    while todo:
        d, lv = todo.pop()
        try:
            with os.scandir(d) as it:
                for e in it:
                    try:
                        best = max(best, e.stat(follow_symlinks=False).st_mtime)
                        if lv + 1 < depth and e.is_dir(follow_symlinks=False):
                            todo.append((e.path, lv + 1))
                    except OSError:
                        pass
        except OSError:
            pass
    return best


class Job(threading.Thread):
    """時間のかかる仕事を裏で走らせる。終わったら result か error が入る。"""

    def __init__(self, kind, label, fn):
        super().__init__(daemon=True)
        self.kind, self.label, self.fn = kind, label, fn
        self.result = self.error = None
        self.started = time.time()

    def run(self):
        try:
            self.result = self.fn()
        except BaseException as e:  # noqa: BLE001
            self.error = e
            self.trace = traceback.format_exc()


class Loop:
    def __init__(self, db):
        self.db = db
        self.cpu = None    # 実行中のCPUの仕事
        self.llm = None    # 実行中のLLMの仕事
        self.floodgate = None  # Floodgateクライアントのプロセス
        self.project = ProjectTrack(types.SimpleNamespace(
            db=db, ROOT=ROOT, WORK=WORK, STATE=STATE, PY=PY, FAKE=FAKE, sandbox=sandbox, ClaudeError=claude_runner.ClaudeError,
            notify=notify, now=now, days_since=days_since, read_prompt=read_prompt, call_json=self.call_json,
            write_ctx=self.write_ctx, history=self.history,
            current_version=(lambda: promote.current_version()) if not FAKE else (lambda: "v1")))
        self.meta = MetaLoop(types.SimpleNamespace(
            db=db, STATE=STATE, PROMPTS=PROMPTS, CFG=CFG, notify=notify, now=now, days_since=days_since, read_prompt=read_prompt,
            call_json=self.call_json, write_ctx=self.write_ctx, history=self.history, add_ideas=self.add_ideas, ClaudeError=claude_runner.ClaudeError,
            days_ago=lambda d: (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=d)).isoformat()))
        self.meta.load_overrides()
        os.makedirs(LOG_DIR, exist_ok=True)
        os.makedirs(os.path.join(STATE, "ctx"), exist_ok=True)
        os.makedirs(os.path.join(STATE, "experiments"), exist_ok=True)
        if not os.path.exists(KNOWLEDGE):
            with open(KNOWLEDGE, "w") as f:
                f.write("# 知見メモ（8 記録が追記する）\n")
        if not os.path.exists(INBOX):
            with open(INBOX, "w") as f:
                f.write("<!-- ここに案（URLや一言）を書くと、次の巡回でR2が台帳に入れます。取り込んだら消えます -->\n")
            os.chmod(INBOX, 0o600)
        if not self.db.one("SELECT * FROM champions WHERE version='v1'"):
            with self.db.tx() as c:
                c.execute("INSERT INTO champions(version,created,parent,experiment_id,conservative_elo) VALUES('v1',?,NULL,NULL,0)", (now(),))

    # ------------------------------------------------------------------ 全体
    def tick(self):
        with open(os.path.join(STATE, "heartbeat"), "w") as f:
            f.write(now())
        if os.path.exists(STOP_FILE):
            return "stop"
        if not self.housekeeping():
            return "stop"
        self.collect_jobs()
        self.stall_check()
        if not FAKE:
            self.write_status_page()
            self.daily_digest()
        mode = self.db.get("mode", "test")
        # 予約再起動: 新しい仕事を始めず、走っている仕事の終わりを待つ（Floodgateモードの間は待たない）
        if os.path.exists(RESTART_FILE) and mode == "test":
            if self.cpu is None and self.llm is None:
                os.remove(RESTART_FILE)
                return "restart"
            return "ok"
        if mode == "floodgate":
            self.floodgate_tick()
        elif self.cpu is None:
            self.schedule_cpu()
        if self.llm is None and not self.db.get("llm_blocked") and time.time() >= self.db.get("llm_pause_until", 0):
            self.schedule_llm()
        return "ok"

    def housekeeping(self):
        st = os.statvfs(ROOT)
        free = st.f_bavail / st.f_blocks
        if free < CFG["disk_stop"]:
            self.db.event("stop", f"ディスクの空きが{free:.0%}しかないので止める")
            notify("自動ループを止めました", "ディスクの空きが足りません")
            return False
        if free < CFG["disk_warn"] and days_since(self.db.get("disk_warned")) > 1:
            self.db.set("disk_warned", now())
            notify("ディスクの空きが少なくなっています", f"残り {free:.0%}")
        # サンドボックスが作れるか（10分ごと）。作れないとビルドと対局がすべて落ちるので、CPUの仕事を止めて通知する
        if days_since(self.db.get("sandbox_checked")) > 1 / 144:
            self.db.set("sandbox_checked", now())
            self.check_sandbox()
        # メタループの試用の評価（1時間ごと）
        if days_since(self.db.get("meta_trial_checked")) > 1 / 24:
            self.db.set("meta_trial_checked", now())
            self.meta.check_trial()
        # バックアップ（1日1回。止まらないように別のスレッドで動かす）
        if not FAKE and days_since(self.db.get("backup_last")) > 1:
            self.db.set("backup_last", now())
            threading.Thread(target=self.run_backup, daemon=True).start()
        # 認証方法の確認（1時間ごと）。サブスクリプション以外ならLLMノードを止める
        if not FAKE and days_since(self.db.get("auth_checked")) > 1 / 24:
            self.db.set("auth_checked", now())
            try:
                claude_runner.require_subscription()
                if self.db.get("llm_blocked"):
                    self.db.set("llm_blocked", None)
                    self.db.event("llm", "認証が戻ったのでLLMノードを再開する")
            except claude_runner.ClaudeError as e:
                if not self.db.get("llm_blocked"):
                    self.db.set("llm_blocked", str(e))
                    self.db.event("llm_blocked", str(e))
                    notify("LLMノードを止めました", str(e))
        return True

    def run_backup(self):
        r = subprocess.run([PY, os.path.join(ROOT, "tools", "backup.py")], capture_output=True, text=True, timeout=3600)
        if r.returncode != 0:
            self.db.event("backup", f"バックアップに失敗: {r.stderr[-300:]}")
            notify("バックアップに失敗しました", r.stderr[-300:])
        else:
            self.db.event("backup", r.stdout.strip()[-200:])

    def check_sandbox(self):
        ok = sandbox_works()
        if not ok and not self.db.get("cpu_hold"):
            self.db.set("cpu_hold", SANDBOX_HOLD)
            self.db.event("cpu_hold", SANDBOX_HOLD)
            notify("CPUの仕事を止めました", SANDBOX_HOLD)
        elif ok and self.db.get("cpu_hold") == SANDBOX_HOLD:
            self.db.set("cpu_hold", None)
            self.db.event("cpu_hold", "サンドボックスが作れるようになったので再開する")
        return ok

    def collect_jobs(self):
        for attr in ("cpu", "llm"):
            job = getattr(self, attr)
            if job is None or job.is_alive():
                continue
            setattr(self, attr, None)
            if job.error is not None:
                self.on_job_error(job)
            else:
                log(f"完了: {job.label}")

    def job_dirs(self, job):
        """仕事が途中経過を書くフォルダ。ほかの仕事（LLMの実装役など）の書き込みで「進んでいる」と見えないよう、その仕事のフォルダだけを見る。"""
        import glob
        parts = job.label.split(":")
        if parts[0] == "exp" and len(parts) > 1:
            return [os.path.join(WORK, parts[1])]
        if parts[0] in ("yardstick", "gauntlet"):
            return [os.path.join(WORK, parts[0])]
        if parts[0] in ("release", "project"):
            return glob.glob(os.path.join(WORK, f"{parts[0]}-*")) or [WORK]
        return [WORK]

    def stall_check(self):
        """CPUの仕事が長く進んでいなければ知らせる（2026-11-13 に機械の不調で対局が止まり、誰も気づかなかった）。
        止めたりやり直したりはしない（原因が機械の側だと、やり直しても進まない）。知らせるだけ。"""
        job = self.cpu
        st = getattr(self, "_stall", None) or {"label": None, "checked": 0.0, "warned": 0.0}
        self._stall = st
        if job is None or job.label != st["label"]:
            st.update(label=job.label if job else None, warned=0.0, checked=0.0)
        if job is None or FAKE or time.time() - st["checked"] < 300:
            return
        st["checked"] = time.time()
        last = max(job.started, newest_mtime(self.job_dirs(job)))
        idle = time.time() - last
        prod = job.label == "release" or (job.label.startswith("exp:") and job.label.endswith(":prod"))
        if idle < CFG["stall_minutes_prod" if prod else "stall_minutes"] * 60:
            if st["warned"]:
                st["warned"] = 0.0
                self.db.event("stall", f"{job.label}: 進み始めた")
                notify("CPUの仕事が進み始めました", f"{job.label}: 途中経過の書き込みが再開しました")
            return
        if time.time() - st["warned"] < CFG["stall_repeat_hours"] * 3600:
            return
        st["warned"] = time.time()
        hours = (time.time() - job.started) / 3600
        self.db.event("stall", f"{job.label}: {idle / 60:.0f}分、途中経過が書かれていない（開始から {hours:.1f} 時間）")
        notify("CPUの仕事が進んでいません", f"{job.label}: 作業フォルダに {idle / 60:.0f} 分、途中経過が書かれていません（開始から {hours:.1f} 時間）。\n"
                                            "機械の不調（カーネルの警告、過熱、ディスク）か、対局プロセスの固まりが考えられます。自動では止めません")

    def on_job_error(self, job):
        e = job.error
        if isinstance(e, claude_runner.ClaudeError):
            if e.kind == "limit":
                until = time.time() + CFG["llm_retry_minutes"] * 60
                self.db.set("llm_pause_until", until)
                self.db.event("llm_limit", f"利用上限のため{CFG['llm_retry_minutes']}分待つ: {job.label}")
                return
            if e.kind in ("auth", "billing"):
                self.db.set("llm_blocked", str(e))
                self.db.event("llm_blocked", str(e))
                notify("LLMノードを止めました", str(e))
                return
        self.db.event("job_error", f"{job.label}: {e}", trace=getattr(job, "trace", "")[-3000:])
        log(f"失敗: {job.label}: {e}")
        if job.label.startswith("project:"):
            p = self.project.current()
            if p:
                p["data"]["errors"] = p["data"].get("errors", 0) + 1
                self.project.save(p)
                if p["data"]["errors"] >= 3:
                    self.project.end(p, "aborted", f"同じプロジェクトで3回失敗: {e}")
            return
        m = re.match(r"exp:(e\d+):(\w+)", job.label)
        if m:
            exp = self.db.experiment(m.group(1))
            if exp and exp["node"].endswith("_running"):
                exp["node"] = m.group(2)
                self.db.update_experiment(exp["id"], node=m.group(2))
            if exp:
                errs = exp["data"].get("errors", 0) + 1
                exp["data"]["errors"] = errs
                if errs >= 3:
                    self.finish(exp, "error", f"同じ実験で3回失敗: {e}")
                else:
                    self.db.update_experiment(exp["id"], data=exp["data"])

    # ------------------------------------------------------------------ CPUの割り当て
    def schedule_cpu(self):
        # 較正などで手動の対局が走っている間は、CPUの仕事を始めない（kv の cpu_hold に理由を書く）
        if self.db.get("cpu_hold"):
            return
        # 定期の測定は実験より先に行う（実験はほぼ常に待っているので、後回しだと順番が来ない）
        # 0) 物差し（週1回）
        if days_since(self.db.get("yardstick_last")) > CFG["yardstick_interval_days"]:
            self.cpu = Job("cpu", "yardstick", self.run_yardstick)
            self.cpu.start()
            return
        # 1) ガントレット（採用10件ごと、または採用があったあとFloodgateモードに入る前）
        adopted = self.db.get("adopted_since_gauntlet", 0) or 0
        # 人の指示で入るとき（floodgate_force）は待たせない。ガントレットは次の機会に回す（ふかうら王との対局だけで約9時間かかる）
        if adopted >= CFG["gauntlet_every"] or (adopted > 0 and not self.db.get("floodgate_force") and self.should_enter_floodgate()):
            self.cpu = Job("cpu", "gauntlet", self.run_gauntlet)
            self.cpu.start()
            return
        # 2) かなり強くなったときは、実験の次の段より先にFloodgateで戦績を確かめる（先に出す版を作る）
        if self.should_enter_floodgate():
            if self.db.get("release_version") != (promote.current_version() if not FAKE else "-"):
                self.cpu = Job("cpu", "release", self.run_release)
                self.cpu.start()
                return
            self.enter_floodgate()
            return
        # 3) プロジェクトの教師生成・学習（実験と交互に、1日の半分まで）
        waiting = [e for e in self.active_experiments() if e["node"] in CPU_NODES]
        fn = self.project.cpu_job(bool(waiting))
        if fn:
            self.cpu = Job("cpu", "project:cpu", fn)
            self.cpu.start()
            return
        # 4) 対局・ビルドを待っている実験（古い順）
        if waiting:
            self.start_cpu(waiting[0])
            return

    def active_experiments(self):
        rows = self.db.q("SELECT id FROM experiments WHERE node NOT IN ('done') ORDER BY created")
        return [self.db.experiment(r["id"]) for r in rows]

    # ------------------------------------------------------------------ LLMの割り当て
    def schedule_llm(self):
        # 1) 設計・実装を待っている実験
        for exp in self.active_experiments():
            if exp["node"] in LLM_NODES:
                self.start_llm_for(exp)
                return
        # 統計診断（Floodgateモードのあと1回。弱点があるときだけLLMを呼ぶ）
        if self.db.get("diagnose_pending"):
            self.db.set("diagnose_pending", False)
            self.llm = Job("llm", "diagnose", self.run_diagnose)
            self.llm.start()
            return
        # 2) プロジェクトの判定・レビュー・計画
        fn = self.project.llm_job()
        if fn:
            self.llm = Job("llm", "project:llm", fn)
            self.llm.start()
            return
        # 3) 次の実験を準備する
        inflight = len(self.active_experiments())
        # 1日の実験数の上限は置かない（2026-11-28 ユーザーの指示で廃止。上限に届いてCPUが約10時間空いた）。
        # 歯止めは、同時に進める数（max_inflight）、同じ実験の失敗3回での打ち切り、サブスクの使用量の上限での待ち
        if inflight < CFG["max_inflight"]:
            idea = self.select_idea()
            if idea:
                self.new_experiment(idea)
                return
        # 4) 外側ループ（調査）
        # 外から集めた通常経路の案の残りで数える（自前の案や中間条件の案が多く残っていても、補充が止まらないように）
        untried = self.outside_untried()
        inbox_has = self.inbox_text() != ""
        due = days_since(self.db.get("research_last")) > CFG["research_interval_days"]
        # 補充は6時間に1回まで（新しい案が見つからないときに調査を繰り返さない）
        # 前回の補充で外からの案が増えなかったときは、次まで2日あける
        # 大きい施策（定跡・設定。経路 fg）の在庫も見る。探索の案が残っていても、こちらが尽きたら補充する
        big_low = self.big_untried() < CFG["big_refill_threshold"]
        refill = (untried < CFG["refill_threshold"] or big_low) and days_since(self.db.get("research_attempt")) > (self.db.get("refill_wait_days") or 0.25)
        if refill or due or inbox_has:
            self.db.set("research_attempt", now())
            self.llm = Job("llm", "outer:research", lambda: self.run_research(refill, big=refill and big_low))
            self.llm.start()
            return
        # 5) メタループ（週1回の確認。停滞したときだけLLMを使う）
        fn = self.meta.llm_job()
        if fn:
            self.llm = Job("llm", "meta", fn)
            self.llm.start()

    # ------------------------------------------------------------------ 外側ループ
    def outside_untried(self):
        """外から集めた、通常経路でまだ試していない案の数（補充の判断に使う）。"""
        return self.db.one("SELECT COUNT(*) AS n FROM ideas WHERE status IN ('new','retry') AND scale='normal' "
                           "AND target IN ('L1','L2','L3') AND route='normal' AND source_type!='self'")["n"]

    def inbox_text(self):
        try:
            with open(INBOX) as f:
                text = re.sub(r"<!--.*?-->", "", f.read(), flags=re.S).strip()
            return text
        except OSError:
            return ""

    def call(self, node, prompt, settings, model, **kw):
        if FAKE:
            return fake_claude(node, prompt)
        r = claude_runner.run(node, prompt, settings, model=model, log_dir=os.path.join(LOG_DIR, "claude"), **kw)
        return r

    def parse(self, r, key):
        """返答からJSONを取り出す。形が違えば1回だけやり直させる（B2）。"""
        try:
            data = claude_runner.extract_json(r["text"])
            if key in data:
                return data
        except (ValueError, json.JSONDecodeError):
            pass
        raise ValueError(f"返答のJSONの形が違う（{key} がない）: {r['text'][-300:]}")

    def call_json(self, node, prompt, settings, model, key, **kw):
        try:
            return self.parse(self.call(node, prompt, settings, model, **kw), key)
        except ValueError as e:
            self.db.event("llm_retry", f"{node}: {e}")
            prompt2 = prompt + "\n\n（前回の返答はJSONの形が違った。指定の形のJSONだけを ```json で返すこと）"
            return self.parse(self.call(node, prompt2, settings, model, **kw), key)

    def big_untried(self):
        """大きい施策（経路 fg: 定跡・設定）で、まだ試していない案の数。"""
        return self.db.one("SELECT COUNT(*) AS n FROM ideas WHERE status IN ('new','retry') AND scale='normal' "
                           "AND (route='fg' OR target='L5')")["n"]

    def flowable(self):
        """自動で流せる未着手の案の数（補充で増えたかの判断に使う）。"""
        return self.db.one("SELECT COUNT(*) AS n FROM ideas WHERE status IN ('new','retry') AND source_type!='self'")["n"]

    def run_research(self, refill, big=False):
        existing = [r["title"] for r in self.db.q("SELECT title FROM ideas ORDER BY id DESC LIMIT 300")]
        sources = self.db.q("SELECT * FROM sources")
        notes = []
        first = self.db.get("research_last") is None
        kind = "初回の棚卸し（過去の蓄積をまとめて調べる）" if first else ("補充（テーマを決めて深く）" if refill else "週1回の差分巡回（前回以降の新しい分だけ）")
        if big and not first:
            kind = ("補充（大きい施策）: 見る先の5番と6番を深く調べる。コードを書かずに入れられる公開物（定跡ファイル、評価関数）と設定（定跡の使い方、"
                    "引き分けの評価、持ち時間の配分）、Floodgate上位の構成。以前から公開されているものも対象にする")
        inp = {"調査の種類": kind, "前回の巡回": self.db.get("research_last"), "情報源ごとの記録": sources,
               "テーマ": self.db.get("research_themes", []), "既存の題": existing[:150],
               "Floodgateの実測": self.floodgate_profile()}
        r1 = self.call_json("R1", read_prompt("research", input=inp), "node-research.json", "opus", "notes",
                            max_turns=60, timeout=3600)
        notes += r1["notes"]
        if refill or first:
            ctx = self.write_ctx("S", history=self.history(), ideas=existing)
            s = self.call_json("S", read_prompt("self_ideas", yaneuraou_src=os.path.join(ROOT, "YaneuraOu", "source"), ctx=ctx),
                               "node-readonly.json", "opus", "notes", max_turns=60, timeout=3600,
                               add_dirs=[os.path.join(ROOT, "YaneuraOu", "source"), ctx])
            for n in s["notes"]:
                n["source_name"] = "self"
            notes += s["notes"]
        inbox = self.inbox_text()
        if inbox:
            notes.append({"source_name": "user", "url": "", "title": "ユーザーの手入力", "summary": inbox[:4000],
                          "claim": "", "evidence": "reported", "date": ""})
        if not notes:
            self.db.set("research_last", now())
            if refill:
                self.db.set("refill_wait_days", 2.0)
            return 0
        r2 = self.call_json("R2", read_prompt("extract", input=notes, existing=existing[:300]), "node-readonly.json",
                            "sonnet", "ideas", max_turns=10, timeout=1800)
        before = self.flowable()
        added = self.add_ideas(r2["ideas"])
        if refill:
            self.db.set("refill_wait_days", 0.25 if self.flowable() > before else 2.0)
        if inbox:
            with open(INBOX, "w") as f:
                f.write("<!-- ここに案（URLや一言）を書くと、次の巡回でR2が台帳に入れます。取り込んだら消えます -->\n")
        self.db.set("research_last", now())
        self.db.event("research", f"{kind}: メモ{len(notes)}件から台帳に{added}件追加")
        return added

    def floodgate_profile(self):
        """調査役に渡す、Floodgateでの実戦の数字（時間の使い方、先後別の成績など）。読めなければ空。"""
        try:
            return diagnose.time_profile(ROOT)
        except Exception as e:  # noqa: BLE001  数字が無くても調査は止めない
            return {"読めなかった": str(e)[:200]}

    def add_ideas(self, ideas):
        added = 0
        parked = []
        with self.db.tx() as c:
            for i in ideas:
                # R1の自由文は長さを制限してから台帳に入れる（Web由来の文章への対策）
                title = str(i.get("title", ""))[:120]
                if not title:
                    continue
                fp = str(i.get("fingerprint") or title)[:120].lower()
                if c.execute("SELECT 1 FROM ideas WHERE fingerprint=?", (fp,)).fetchone():
                    continue
                target = i.get("target", "L3") if i.get("target") in ("L0", "L1", "L2", "L3", "L4", "L5") else "L3"
                scale = "large" if i.get("scale") == "large" else "normal"
                route = i.get("route") if i.get("route") in ("normal", "timepar", "l0", "fg") else "normal"
                if target == "L5" and scale == "normal":
                    route = "fg"         # 定跡は初期局面から指さないと効果が出ない
                if route == "fg" and target not in ("L1", "L5"):
                    route = "timepar"    # fg はコードを変えない案（設定と定跡）の経路。コードの案は中間条件で測る
                status = "new"
                if scale == "large":
                    status = "project"   # プロジェクト枠（この版ではまだ動かさない）
                elif target == "L0" and route == "l0" and i.get("source_type") != "bug":
                    status = "new"       # 探索を変えない高速化。ベンチで判定する
                elif target not in ("L1", "L2", "L3", "L5"):
                    status = "manual"    # L0の残り（設定やビルドの変更）・L4（自動では動かさない）
                src_type = i.get("source_type") if i.get("source_type") in ("web", "self", "user", "bug") else "web"
                if i.get("source_name") == "self":
                    src_type = "self"
                if i.get("source_name") == "user":
                    src_type = "user"
                c.execute("""INSERT INTO ideas(created,source_type,source_name,source_url,title,claim,evidence,target,scale,route,
                             applicability,license,expected_elo,confidence,cost,status,fingerprint,payload)
                             VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                          (now(), src_type, str(i.get("source_name", ""))[:40], str(i.get("source_url", ""))[:400], title,
                           str(i.get("claim", ""))[:1000], i.get("evidence", "reported"), target, scale, route,
                           str(i.get("applicability", ""))[:1000], i.get("license", "idea-only"),
                           float(i.get("expected_elo") or 0), float(i.get("confidence") or 0.2),
                           float(i.get("cost_hours") or 8), status, fp, json.dumps(i, ensure_ascii=False)[:6000]))
                added += 1
                # 自動で流せない案が、見込みの大きいまま黙って止まらないようにする
                auto_project = status == "project" and target == "L4"   # プロジェクト枠が自動で拾う
                if status in ("manual", "project") and not auto_project and float(i.get("expected_elo") or 0) * float(i.get("confidence") or 0.2) >= CFG["parked_notify_elo"]:
                    parked.append(f"{title}（{target}、見込み {float(i.get('expected_elo') or 0):+.0f}、{'プロジェクト待ち' if status == 'project' else '手動'}）")
        self.rank()
        if parked:
            self.db.event("ideas", f"人の判断が要る大きい案: {parked}")
            notify("人の判断が要る大きい案があります", "自動では進めない案です:\n" + "\n".join(parked[:8]))
        return added

    def rank(self):
        """R3 優先順位付け: 期待値 =（見込みElo×確からしさ）÷ 費用 × 情報源の採用率の補正。"""
        src = {r["name"]: r for r in self.db.q("SELECT * FROM sources")}
        with self.db.tx() as c:
            for i in c.execute("SELECT * FROM ideas WHERE status IN ('new','retry')").fetchall():
                s = src.get(i["source_name"] or i["source_type"]) or {"tried": 0, "adopted": 0}
                rate = (s["adopted"] + 1) / (s["tried"] + 4) * 4          # 試した数が少ないうちは1に近い
                bonus = {"user": 2.0, "bug": 10.0, "self": 0.5}.get(i["source_type"], 1.0)
                if i["route"] == "timepar":
                    bonus *= 0.5   # 中間条件の検定は重い
                p = max(i["expected_elo"], 0.1) * max(i["confidence"], 0.05) / max(i["cost"], 1.0) * rate * bonus
                c.execute("UPDATE ideas SET priority=? WHERE id=?", (p, i["id"]))

    def select_idea(self):
        return self.db.one("SELECT * FROM ideas WHERE status IN ('new','retry') AND scale='normal' AND (target IN ('L1','L2','L3','L5') OR (target='L0' AND route='l0' AND source_type!='bug')) "
                           "ORDER BY priority DESC, id LIMIT 1")

    def history(self, n=60):
        rows = self.db.q("SELECT e.id, e.result, e.reason, e.elo, i.title, i.target FROM experiments e "
                         "LEFT JOIN ideas i ON i.id=e.idea_id WHERE e.node='done' ORDER BY e.created DESC LIMIT ?", n)
        return rows

    def write_ctx(self, name, **files):
        d = os.path.join(STATE, "ctx", f"{name}-{int(time.time())}")
        os.makedirs(d, exist_ok=True)
        for k, v in files.items():
            with open(os.path.join(d, f"{k}.json"), "w") as f:
                json.dump(v, f, ensure_ascii=False, indent=1)
        shutil.copy(KNOWLEDGE, os.path.join(d, "knowledge.md"))
        return d

    # ------------------------------------------------------------------ 内側ループ
    @staticmethod
    def route_of(idea):
        """実験の経路。定跡（L5）は台帳の route が古い形でも fg で測る（add_ideas と同じ決まり）。"""
        return "fg" if idea["target"] == "L5" and idea["scale"] == "normal" else idea["route"]

    def new_experiment(self, idea):
        eid = self.db.new_experiment_id()
        champ = promote.current_version()
        with self.db.tx() as c:
            c.execute("INSERT INTO experiments(id,idea_id,created,updated,node,base_champion,data) VALUES(?,?,?,?,?,?,?)",
                      (eid, idea["id"], now(), now(), "design", champ, json.dumps({"route": self.route_of(idea), "fix": 0})))
            c.execute("UPDATE ideas SET status='in_progress' WHERE id=?", (idea["id"],))
            c.execute("INSERT INTO sources(name,tried,adopted) VALUES(?,1,0) ON CONFLICT(name) DO UPDATE SET tried=tried+1",
                      (idea["source_name"] or idea["source_type"],))
        self.db.event("experiment", f"{eid} を開始: {idea['title']}")
        log(f"{eid} を開始: {idea['title']}")

    def start_llm_for(self, exp):
        node = exp["node"]
        fn = {"design": self.node_design, "implement": self.node_implement, "record": self.node_record}[node]
        self.db.update_experiment(exp["id"], node=node + "_running")   # 先に印を付けてから始める（速く終わったときに上書きしないように）
        self.llm = Job("llm", f"exp:{exp['id']}:{node}", lambda: fn(exp))
        self.llm.start()

    def start_cpu(self, exp):
        node = exp["node"]
        fn = getattr(self, "node_" + node)
        self.db.update_experiment(exp["id"], node=node + "_running")
        self.cpu = Job("cpu", f"exp:{exp['id']}:{node}", lambda: fn(exp))
        self.cpu.start()

    def goto(self, exp, node, **data):
        exp["data"].update(data)
        self.db.update_experiment(exp["id"], node=node, data=exp["data"])

    def idea(self, exp):
        return self.db.one("SELECT * FROM ideas WHERE id=?", exp["idea_id"])

    def exp_dir(self, exp):
        d = os.path.join(WORK, exp["id"])
        os.makedirs(d, exist_ok=True)
        return d

    # 2 移植の設計
    def node_design(self, exp):
        idea = self.idea(exp)
        ctx = self.write_ctx(f"{exp['id']}-design", history=self.history())
        stock = os.path.join(ROOT, "deps", "stockfish")
        add = [os.path.join(ROOT, "YaneuraOu", "source"), ctx] + ([stock] if os.path.isdir(stock) else [])
        inp = {k: idea[k] for k in ("title", "claim", "source_url", "target", "route", "applicability", "license")}
        try:
            inp["asset_url"] = str(json.loads(idea["payload"] or "{}").get("asset_url") or "")[:400]
        except ValueError:
            inp["asset_url"] = ""
        d = self.call_json("design", read_prompt("design", input=inp, yaneuraou_src=os.path.join(ROOT, "YaneuraOu", "source"),
                                                 stockfish_src=stock if os.path.isdir(stock) else "（まだ無い）", ctx=ctx),
                           "node-readonly.json", "opus", "portable", max_turns=60, timeout=3600, add_dirs=add)
        if not d.get("portable"):
            return self.finish(exp, "not_portable", str(d.get("reason", ""))[:500])
        fg = exp["data"].get("route") == "fg"
        is_options = d.get("kind") == "options" or idea["target"] in ("L1", "L5") or fg
        if fg:
            d["tunables"] = []   # fg では SPSA（1手0.1秒）を使わない
        asset = d.get("asset") if isinstance(d.get("asset"), dict) and d["asset"].get("url") else None
        if asset and not fg:
            return self.finish(exp, "not_portable", "資産（定跡）を使う案は fg 経路でしか測れない")
        if asset and (asset.get("kind") != "book" or not assets.allowed(asset["url"])):
            # 取得してよい場所にない・定跡以外（評価関数など）。自動では入れず、人が確かめる
            notify("人の確認が要る資産", f"{exp['id']} {idea['title'][:80]}: 種類 {str(asset.get('kind'))[:20]}、取得元 {quote_url(asset.get('url'))}\n"
                                         "決めた取得元ではないか、定跡以外なので、自動では入れません。詳しくは状況ページで")
            return self.finish(exp, "manual", f"自動で取得できない資産: {quote_url(asset.get('url'))}")
        tunables, problem = check_tunables(d.get("tunables"), code=not is_options)
        if problem:
            return self.finish(exp, "not_portable", f"調整する定数の指定がおかしい: {problem}")
        if idea["target"] == "L2" and not tunables:
            return self.finish(exp, "not_portable", "L2なのに調整する定数が無い")
        tune = {"tunables": tunables, "tune_first": idea["target"] == "L2"}
        if is_options:
            raw = {k: v for k, v in (d.get("options") or {}).items()
                   if not (asset and k in ("BookDir", "BookFile", "USI_OwnBook", "BookOnTheFly"))}   # 定跡の置き場所は取得のあとでグラフ本体が決める
            table = None if FAKE else engine_option_table(os.path.join(ROOT, "champion", exp["base_champion"], "YaneuraOu-NNUE"))
            opts, problem = clean_options(raw, table)
            if not problem:
                problem = next((f"調整できないオプション: {t['name']}" for t in tunables or []
                                if t["name"] in OPTION_DENY or (table is not None and (
                                    t["name"] not in table or table[t["name"]]["type"] != "spin"
                                    or (table[t["name"]]["min"] is not None and t["min"] < table[t["name"]]["min"])
                                    or (table[t["name"]]["max"] is not None and t["max"] > table[t["name"]]["max"])))), None)
            if problem:
                return self.finish(exp, "not_portable", f"オプションの指定を受け付けられない: {problem}")
            if asset:
                opts = {**BOOK_BASE, **opts}
                return self.goto(exp, "fetch", design=d, options=opts, kind="options", asset=asset, **tune)
            if not opts and not tunables:
                return self.finish(exp, "not_portable", "オプションの変更として設計されたが、値が無い")
            return self.goto(exp, "prepare", design=d, options=opts, kind="options", **tune)
        self.make_worktree(exp)
        return self.goto(exp, "implement", design=d, kind="code", **tune)

    def make_worktree(self, exp):
        wt = os.path.join(self.exp_dir(exp), "YaneuraOu")
        if FAKE:
            os.makedirs(wt, exist_ok=True)
            return
        branch = f"exp/{exp['id']}"
        if not os.path.isdir(wt):
            subprocess.run(["git", "-C", os.path.join(ROOT, "YaneuraOu"), "worktree", "add", "-B", branch, wt, "maguchi"],
                           check=True, capture_output=True)
        base = subprocess.run(["git", "-C", wt, "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
        exp["data"].update(worktree=wt, branch=branch, base_commit=base)

    # 3 実装
    def node_implement(self, exp):
        data = exp["data"]
        wt = os.path.join(self.exp_dir(exp), "YaneuraOu")
        fix = ""
        if data.get("fix_message"):
            fix = "\n## 直すこと（前回の試みの結果）\n" + data["fix_message"][-6000:]
        if data.get("reimpl") and not data.get("fix_message"):   # 土台を戻した直後の回だけ
            fix += ("\n## 注意\n設計のあとで土台が新しいチャンピオンに変わった。作業コピーは新しい土台に戻してあり、変更はまだ何も入っていない。"
                    "設計の行番号や前後のコードはずれていることがあるので、今のファイルを読んで、設計と同じ変更を入れる。\n")
        ctx = self.write_ctx(f"{exp['id']}-impl", design=data["design"])
        stock = os.path.join(ROOT, "deps", "stockfish")
        add = [os.path.join(wt, "source"), ctx] + ([stock] if os.path.isdir(stock) else [])
        r = self.call("implement", read_prompt("implement", input=data["design"], worktree=wt, fix=fix),
                      "node-implement.json", "opus", max_turns=80, timeout=3600, add_dirs=add,
                      resume=data.get("impl_session") if data.get("fix_message") else None)
        try:
            res = self.parse(r, "done")
        except ValueError:
            res = {"done": True, "summary": r["text"][-500:]}
        return self.goto(exp, "diffcheck", impl=res, impl_session=r.get("session_id"), fix_message=None)

    def fix_or_reject(self, exp, message):
        data = exp["data"]
        data["fix"] = data.get("fix", 0) + 1
        if data["fix"] > CFG["max_fix"]:
            return self.finish(exp, "rejected", "実装を3回直しても検査・ビルドを通らなかった: " + message[-300:])
        return self.goto(exp, "implement", fix_message=message)

    # 4 差分検査とビルド
    def node_diffcheck(self, exp):
        if FAKE:
            return self.goto(exp, "build")
        data = exp["data"]
        problems = diffcheck.check(data["worktree"], data["base_commit"])
        if problems:
            self.db.event("diffcheck", f"{exp['id']}: 不合格", problems=problems)
            return self.fix_or_reject(exp, "差分の検査で不合格になった。次を直すこと:\n" + "\n".join(problems))
        diff = subprocess.run(["git", "-C", data["worktree"], "diff", data["base_commit"]], capture_output=True, text=True).stdout
        os.makedirs(os.path.join(STATE, "experiments", exp["id"]), exist_ok=True)
        with open(os.path.join(STATE, "experiments", exp["id"], "diff.patch"), "w") as f:
            f.write(diff)
        commit_worktree(data["worktree"], f"{exp['id']}: {self.idea(exp)['title']}")
        return self.goto(exp, "build")

    def candidate_from(self, exp, binary, options_delta=None):
        """候補のフォルダ（実行ファイル・評価関数・options.json）を作る。"""
        champ = os.path.join(ROOT, "champion", exp["base_champion"])
        cand = os.path.join(self.exp_dir(exp), "cand")
        if os.path.isdir(cand):
            shutil.rmtree(cand)
        os.makedirs(cand)
        shutil.copy2(binary, os.path.join(cand, "YaneuraOu-NNUE"))
        os.symlink(os.path.join(os.path.realpath(champ), "eval"), os.path.join(cand, "eval"))
        with open(os.path.join(champ, "options.json")) as f:
            opts = json.load(f)
        opts.update(options_delta or {})
        with open(os.path.join(cand, "options.json"), "w") as f:
            json.dump(opts, f, ensure_ascii=False, indent=1)
        return cand

    def node_build(self, exp):
        d = self.exp_dir(exp)
        out = os.path.join(d, "bin", "YaneuraOu-NNUE")
        logf = os.path.join(d, "build.log")
        if FAKE:
            os.makedirs(os.path.dirname(out), exist_ok=True)
            shutil.copy2(os.path.join(ROOT, "champion", exp["base_champion"], "YaneuraOu-NNUE"), out)
            rc = 0
        else:
            open(logf, "w").close()
            rc = sandbox.run([os.path.join(ROOT, "tools", "build_yaneuraou.sh"), "--src", exp["data"]["worktree"], "--out", out],
                             writable=[d], timeout=3600, log=logf)
        if rc != 0:
            with open(logf, errors="replace") as f:
                tail = f.read()[-5000:]
            # サンドボックス自体が作れないのは実装の問題ではないので、やり直しに数えずにこの段で待つ
            if "bwrap:" in tail and not self.check_sandbox():
                return self.goto(exp, "build")
            return self.fix_or_reject(exp, f"ビルドに失敗した（終了コード {rc}）。エラーの末尾:\n{tail}")
        self.candidate_from(exp, out)
        return self.goto(exp, "smoke")

    # 資産（定跡ファイル）の取得。LLMノードではなくグラフ本体が、決めた場所からだけ取得する
    def node_fetch(self, exp):
        a = exp["data"]["asset"]
        opts = exp["data"]["options"]
        title = self.idea(exp)["title"][:80]
        mode = a.get("mode") if a.get("mode") in ("replace", "overlay") else None
        base_book = self.champion_book(exp["base_champion"])
        if FAKE:
            if mode == "overlay" and not base_book:
                return self.finish(exp, "manual", "重ねる土台の定跡が無い（空回し）")
            opts.update({"USI_OwnBook": "true", "BookFile": assets.BOOK_NAME, "BookOnTheFly": "true"})
            return self.goto(exp, "prepare", book_layered=mode == "overlay")
        try:
            got = assets.fetch_book(a["url"], a.get("member") or None, a.get("license", ""))
        except assets.AssetRetry as e:
            # 通信の失敗は案の良し悪しではない。少し待ってやり直し、3回だめなら人に任せる
            tries = exp["data"].get("fetch_tries", 0) + 1
            if tries < 3:
                time.sleep(300)
                return self.goto(exp, "fetch", fetch_tries=tries)
            notify("資産を取得できませんでした", f"{exp['id']} {title}: {e}（3回試した）")
            return self.finish(exp, "manual", f"資産を取得できなかった（通信）: {e}")
        except assets.AssetError as e:
            return self.finish(exp, "rejected", f"資産を取得できなかった: {e}")
        if not got.get("cached"):
            self.db.event("asset", f"{exp['id']}: 定跡を取得した（{got['file']}、{got['positions']}局面、{got['bytes'] // (1 << 20)}MB）",
                          url=a["url"], sha256=got["sha256"], db_sha256=got["db_sha256"])
            notify("定跡ファイルを取得しました", f"{exp['id']} {title}: {got['file']}（{got['positions']}局面）\n取得元 {quote_url(a['url'])}")
        # 序盤の局面を持たない定跡（途中の局面からしか効かないもの）は、単体ではFloodgate（必ず初期局面から始まる）で一度も引かれない。
        # チャンピオンの定跡の上に重ねて使う（やねうら王は番号つきの user_book1-000.db … を先に引き、無い局面だけ user_book1.db を引く）
        book_dir, layered, new_layers = got["dir"], None, 1
        try:
            has_start = assets.covers_start(got["dir"])
        except (OSError, assets.AssetError) as e:
            return self.park_book(exp, f"取得した定跡を引けない: {e}")
        if mode == "overlay" or not has_start:
            why = "初期局面を含まない" if not has_start else "設計の指定"
            if not base_book or not os.path.isabs(base_book) or not os.path.exists(os.path.join(base_book, "SOURCE.json")):
                return self.park_book(exp, f"定跡（{got['file']}）は{why}ので別の定跡に重ねて使うものだが、土台の {exp['base_champion']} に重ねられる定跡が無い")
            try:
                if got["db_sha256"] in [x.get("db_sha256") for x in assets.layer_info(base_book)]:
                    return self.finish(exp, "rejected", f"この定跡は、土台の {exp['base_champion']} がすでに使っている")
                layered = assets.layer_books(got["dir"], base_book)
                problem = assets.verify(layered["dir"])   # 土台の定跡も、取得したときのままであること
                if not problem and not assets.covers_start(layered["dir"]):
                    problem = "重ねても初期局面が入っていない"
            except (OSError, ValueError, KeyError, assets.AssetError) as e:
                problem = str(e)
            if problem:
                return self.park_book(exp, f"定跡を重ねられなかった: {problem}")
            book_dir, new_layers = layered["dir"], len(layered["layers"]) - len(assets.layer_info(base_book))
            try:
                reach = book_reach(book_dir, new_layers)
            except Exception as e:  # noqa: BLE001  数えられないときは、今までどおり検定に進む
                reach = {"games": 0, "reached": 0, "error": f"{type(e).__name__}: {str(e)[:120]}"}
            exp["data"]["book_reach"] = reach
            if reach["games"] >= REACH_GAMES_MIN and reach["reached"] == 0:
                return self.finish(exp, "rejected", f"重ねても実戦で届かない: 定跡（{got['file']}）の局面を通った局が、Floodgateの実戦 {reach['games']} 局のうち0局。"
                                                    "序盤を進める定跡（土台）と筋がつながっていないので、検定しても差が出ない。土台の定跡や指す戦型が変わったら試し直す")
            self.db.event("asset", f"{exp['id']}: 定跡を重ねた（{why}。上から {' → '.join(str(x['file']) for x in layered['layers'])}）。"
                                   f"実戦 {reach['games']} 局のうち新しい層の局面を通ったのは {reach['reached']} 局",
                          dir=layered["dir"], db_sha256=layered["db_sha256"], layers=[x["db_sha256"] for x in layered["layers"]])
            if not layered.get("cached"):
                notify("定跡を重ねました", f"{exp['id']} {title}: {got['file']}（{got['positions']}局面）は{why}ので、"
                                           f"{exp['base_champion']} の定跡の上に重ねて使います（{len(layered['layers'])}層。先に新しい定跡を引き、無い局面は今までの定跡を引く）")
        # 読み込みで待たないよう、必要な局面だけファイルから引く設定に固定する（丸ごと読むと準備に十数秒と約2.5GB）
        opts.update({"BookDir": book_dir, "BookFile": assets.BOOK_NAME, "USI_OwnBook": "true", "BookOnTheFly": "true"})
        return self.goto(exp, "prepare", asset_file=got["file"], book_layered=bool(layered), book_new_layers=new_layers)

    def park_book(self, exp, reason):
        """定跡の準備ができなかった。強さの判定ではないので、案を棄却にせず「手動」にして人に知らせる。"""
        notify("定跡の準備ができませんでした", f"{exp['id']} {self.idea(exp)['title'][:80]}: {reason[:400]}\n案は「手動」にしました（棄却ではありません）。詳しくは状況ページで")
        return self.finish(exp, "manual", reason)

    def node_prepare(self, exp):
        champ = os.path.join(ROOT, "champion", exp["base_champion"], "YaneuraOu-NNUE")
        self.candidate_from(exp, champ, exp["data"]["options"])
        return self.goto(exp, "smoke")

    # プロジェクトで学習した評価関数の候補を作る（実行ファイルはチャンピオンのまま）
    def node_prepare_eval(self, exp):
        if FAKE:
            return self.goto(exp, "smoke")
        champ = os.path.join(ROOT, "champion", exp["base_champion"], "YaneuraOu-NNUE")
        cand = self.candidate_from(exp, champ)
        new_eval = os.path.join(self.exp_dir(exp), "eval_cand")
        os.makedirs(new_eval, exist_ok=True)
        champ_eval = os.path.join(ROOT, "champion", exp["base_champion"], "eval")
        if os.path.exists(os.path.join(champ_eval, "progress.bin")):
            # NAGISA_V3: 学習の結果は8層なので9層にする。進行度の分類器は学習しないので、チャンピオンのものを使う
            subprocess.run([PY, os.path.join(ROOT, "tools", "nagisa2state.py"), "--pad", exp["data"]["eval_src"], os.path.join(new_eval, "nn.bin")],
                           check=True, capture_output=True)
            shutil.copy2(os.path.join(champ_eval, "progress.bin"), new_eval)
        else:
            shutil.copy2(exp["data"]["eval_src"], os.path.join(new_eval, "nn.bin"))
        link = os.path.join(cand, "eval")
        os.remove(link)
        os.symlink(new_eval, link)
        return self.goto(exp, "smoke")

    # 対局（サンドボックスの中で match.py を動かす）
    def match(self, exp, profile, tag, **over):
        d = self.exp_dir(exp)
        summary = os.path.join(d, f"{tag}.json")
        if FAKE:
            return fake_summary(profile, over)
        cmd = [PY, os.path.join(ROOT, "tools", "match.py"), "--profile", profile,
               "--engine1", os.path.join(d, "cand"), "--name1", exp["id"],
               "--engine2", os.path.join(ROOT, "champion", exp["base_champion"]), "--name2", exp["base_champion"],
               "--out", os.path.join(d, f"{tag}.jsonl"), "--summary", summary]
        if exp["data"].get("route") == "fg":
            # 序盤の設定が効くよう、どの対局も浅い局面から始める。定跡つきどうしの検定は、定跡の木から作った局面を使う（本番条件の確認は今までどおり）
            over = {"positions": OPENINGS if profile == "prod_check" else self.fg_positions(exp), **over}
        elif profile != "prod_check":
            # 探索や評価の差を測る対局では定跡を切る（定跡つきのチャンピオンが土台でも、測るものが変わらないように）
            for o in NO_BOOK:
                cmd += ["--opt1", o, "--opt2", o]
        for k, v in over.items():
            cmd += [f"--{k.replace('_', '-')}", str(v)]
        rc = sandbox.run(cmd, writable=[d], workdir=ROOT, log=os.path.join(d, f"{tag}.log"), timeout=7 * 86400)
        if rc != 0 or not os.path.exists(summary):
            raise RuntimeError(f"{profile} の対局が異常終了（終了コード {rc}）")
        with open(summary) as f:
            s = json.load(f)
        os.makedirs(os.path.join(STATE, "experiments", exp["id"]), exist_ok=True)
        shutil.copy2(summary, os.path.join(STATE, "experiments", exp["id"], f"{tag}.json"))
        return s

    def node_smoke(self, exp):
        if exp["data"].get("route") == "fg":
            problem = self.book_probe(exp)
            if problem:
                return self.park_book(exp, f"定跡の確認で不合格: {problem}")
            s = self.match(exp, "fg", "smoke", games=4, sprt="", concurrency=2)   # 持ち時間つきで、初期局面から指せることを確かめる
            if not FAKE and s.get("games", 0) < 4:
                raise RuntimeError(f"スモーク対局が {s.get('games')} 局しか終わらなかった")
        else:
            s = self.match(exp, "stc", "smoke", games=8, sprt="", concurrency=4)
        if judge.bad_games(s):
            msg = f"スモーク対局で時間切れ・反則・異常: {s['reasons']}"
            if exp["data"].get("kind") == "code":
                return self.fix_or_reject(exp, msg)
            return self.finish(exp, "rejected", msg)
        return self.goto(exp, "rebase_check")

    def book_probe(self, exp):
        """定跡を使う候補が、定跡を読めて即座に指すかを確かめる（tools/book_probe.py）。問題があれば説明、無ければ None。
        確かめる局面はここで決めて渡す: 初期局面と▲7六歩のあと（全部で合格）と、いちばん上の層から抜いた局面（PROBE_SAMPLE_PASS 以上で合格）。"""
        opts = exp["data"].get("options", {})
        if FAKE or str(opts.get("USI_OwnBook", "")).lower() != "true":
            return None
        d = self.exp_dir(exp)
        try:
            files = assets.book_layers(opts["BookDir"])
            if not assets.covers_start(opts["BookDir"]):
                return "定跡が初期局面を含まない（Floodgateは必ず初期局面から始まるので、一度も引かれない）"
            probes = [{"name": "先手番・初期局面", "position": "position startpos"},
                      {"name": "後手番・▲7六歩のあと", "position": "position startpos moves 7g7f"}]
            # 重ねたときは、新しい層だけにある局面で確かめる（土台の定跡が答えても合格にならないように）
            lower = files[max(1, int(exp["data"].get("book_new_layers") or 1)):] if exp["data"].get("book_layered") else []
            picked = assets.samples(files[0], PROBE_SAMPLES, exclude=lower)
        except (OSError, KeyError, assets.AssetError) as e:
            return f"定跡ファイルを引けない: {e}"
        if exp["data"].get("book_layered") and len(picked) < PROBE_SAMPLES // 2:
            return f"重ねた層から、確認に使える局面を抜けなかった（{len(picked)}局面）"
        for i, x in enumerate(picked):
            probes.append({"name": f"上の層から抜いた局面{i + 1}（{'先' if x['turn'] == 'b' else '後'}手番、評価値 {x['value']}）",
                           "position": "position sfen " + x["sfen"], "moves": x["moves"], "sample": True})
        spec, summary = os.path.join(d, "probes.json"), os.path.join(d, "probe.json")
        with open(spec, "w") as f:
            json.dump({"probes": probes, "sample_pass": PROBE_SAMPLE_PASS}, f, ensure_ascii=False, indent=1)
        if os.path.exists(summary):
            os.remove(summary)
        rc = sandbox.run([PY, os.path.join(ROOT, "tools", "book_probe.py"), "--engine", os.path.join(d, "cand"), "--summary", summary, "--probes", spec],
                         writable=[d], workdir=ROOT, log=os.path.join(d, "probe.log"), timeout=900)
        if rc not in (0, 3) or not os.path.exists(summary):
            raise RuntimeError(f"定跡の確認が異常終了（終了コード {rc}）")
        with open(summary) as f:
            res = json.load(f)
        exp["data"]["book_probe"] = {"layers": len(files), "sample": res.get("sample"), "ready_seconds": res.get("ready_seconds")}
        return None if rc == 0 else "; ".join(res.get("problems", []))[:600]

    def fg_positions(self, exp):
        """fg の検定（スモークを含む）の開始局面のファイルを返す。
        土台のチャンピオンも候補も定跡を使うときは、初期局面からだと両方が同じ筋を即指しで繰り返すので、
        チャンピオンの定跡の木を歩いて作った局面を使う（実験フォルダに読み取り専用で置く）。作れなければ今までの局面集。"""
        if FAKE:
            return OPENINGS
        base = exp["base_champion"]
        d = self.exp_dir(exp)
        path = os.path.join(d, f"fg_positions-{base}.txt")
        if os.path.exists(path) and (exp["data"].get("fg_start") or {}).get("file") == path:
            return path   # 作成済み（スモークと本番の検定、再起動のあとで同じ局面を使う）
        try:
            with open(os.path.join(ROOT, "champion", base, "options.json")) as f:
                base_opts = json.load(f)
            with open(os.path.join(d, "cand", "options.json")) as f:
                cand_opts = json.load(f)
            base_book, cand_book = self.champion_book(base), cand_opts.get("BookDir")
            if not (base_book and cand_book and str(cand_opts.get("USI_OwnBook", "false")).lower() == "true"
                    and os.path.isabs(base_book) and os.path.isabs(cand_book)):
                return OPENINGS   # どちらかが定跡を使わない。今までどおり初期局面から
            same = {k: v for k, v in base_opts.items() if k.startswith("Book") and k != "BookDir"} == \
                   {k: v for k, v in cand_opts.items() if k.startswith("Book") and k != "BookDir"}
            if not (exp["data"].get("book_layered") and same):
                # 定跡を置き換える案と、手の選び方の設定を変える案は、候補が初期局面から自分の定跡で指す筋そのものが測りたい差。
                # チャンピオンの定跡の木から作った局面で始めると、その差が検定に出ず候補に不利になるので、今までの局面集で測る
                if not (exp["data"].get("fg_start") or {}).get("reason"):
                    exp["data"]["fg_start"] = {"file": None, "reason": "定跡の置き換え・設定の変更なので、初期局面から測る"}
                    self.db.update_experiment(exp["id"], data=exp["data"])
                    self.db.event("experiment", f"{exp['id']}: 定跡の置き換え・設定を変える案なので、開始局面は今までの局面集（初期局面と2手目）を使う")
                return OPENINGS
            with open(os.path.join(ROOT, "config", "match_profiles.json")) as f:
                need = (int(json.load(f)["fg"]["games"]) + 1) // 2   # match.py は対局数の半分の局面を、重複なしで選ぶ
            t = time.time()
            positions = book_start_positions(base_book, f"{exp['id']}:{base}", book_limits(base_opts))
            info = {"positions": len(positions), "plies": list(BOOK_START_PLIES), "diff": BOOK_START_DIFF, "book": base_book}
            if len(positions) < need:
                info["file"] = None
                self.db.event("experiment", f"{exp['id']}: 定跡の木から作れた開始局面が {len(positions)}（必要 {need}）なので、今までの局面集を使う")
                exp["data"]["fg_start"] = info
                self.db.update_experiment(exp["id"], data=exp["data"])
                return OPENINGS
            new_layers = int(exp["data"].get("book_new_layers") or 0) if exp["data"].get("book_layered") else 0
            info.update(book_start_stats(positions, base_book, base_opts, cand_book, cand_opts, new_layers), file=path,
                        seconds=round(time.time() - t, 1))
            tmp = path + ".tmp"
            with open(tmp, "w") as f:
                f.write("".join(f"sfen {x}\n" for x in positions))
            os.chmod(tmp, stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
            os.replace(tmp, path)
        except Exception as e:  # noqa: BLE001  開始局面が作れなくても検定は止めない（今までの局面集で測る）
            self.db.event("experiment", f"{exp['id']}: 定跡の木から開始局面を作れなかったので、今までの局面集を使う: {type(e).__name__}: {str(e)[:200]}")
            return OPENINGS
        exp["data"]["fg_start"] = info
        self.db.update_experiment(exp["id"], data=exp["data"])
        layer = ""
        if new_layers:   # 定跡の手だけをたどった目安。探索で進んだあとに合流する分は、検定のあとで棋譜から数える（fg_book_use）
            layer = f"。定跡をたどるだけで新しい層の手に入るのは {info['new_layer_rate']:.0%}" + (
                f"（平均 {info['new_layer_after']} 手後）" if info["new_layer_after"] is not None else "")
        self.db.event("experiment", f"{exp['id']}: 開始局面を {base} の定跡の木から {len(positions)} 局面作った（{BOOK_START_PLIES[0]}〜{BOOK_START_PLIES[1]}手目）。"
                                    f"定跡が続く手数は平均で土台 {info['base_plies']} → 候補 {info['cand_plies']}{layer}", **info)
        return path

    def node_rebase_check(self, exp):
        """対局の前に、土台のチャンピオンが今も current か確かめる。変わっていたら作り直す（B3）。"""
        cur = promote.current_version()
        data = exp["data"]
        if exp["base_champion"] == cur:
            first = self.first_test(exp)
            if data.get("tune_first") and not data.get("tuned"):
                first = "spsa"
            return self.goto(exp, data.pop("after_build", None) or first)
        data.pop("after_build", None)   # 土台が変わったので、検定は最初からやり直す
        self.db.update_experiment(exp["id"], base_champion=cur, elo=None, elo_low=None, elo_high=None)
        for name in ("stc", "mtc", "fg", "ltc"):   # 前の土台での結果を、今の結果として記録役に渡さない
            old = os.path.join(WORK, exp["id"], f"{name}.json")
            if os.path.exists(old):
                os.replace(old, old + ".oldbase")
        exp["base_champion"] = cur
        if exp["data"].get("kind") == "options":
            # 資産（定跡）を使う案は、新しい土台の定跡に重ね直す（取得済みなので取り直さない）
            return self.goto(exp, "fetch" if exp["data"].get("asset") else "prepare")
        if exp["data"].get("kind") == "eval":
            return self.goto(exp, "prepare_eval")
        if FAKE:
            return self.goto(exp, "build")
        r = subprocess.run(["git", "-C", exp["data"]["worktree"], "rebase", "maguchi"], capture_output=True, text=True)
        base = subprocess.run(["git", "-C", "YaneuraOu", "rev-parse", "maguchi"], cwd=ROOT, capture_output=True, text=True).stdout.strip()
        if r.returncode != 0:
            wt = exp["data"]["worktree"]
            subprocess.run(["git", "-C", wt, "rebase", "--abort"], capture_output=True)
            self.db.event("rebase", f"{exp['id']}: 差分を新しい土台（{cur}）に載せられなかった", stderr=(r.stdout + r.stderr)[-2000:])
            # 衝突は実験の中身の良し悪しではない。同じ設計のまま、新しい土台に実装し直す（1つの実験で2回まで）
            reimpl = data.get("reimpl", 0) + 1
            reset = subprocess.run(["git", "-C", wt, "reset", "--hard", "maguchi"], capture_output=True, text=True)
            if reimpl > CFG["max_reimpl"] or reset.returncode != 0 or not base:
                return self.finish(exp, "rejected", "チャンピオンが更新され、差分を新しい土台に載せられなかった", retry=True)
            for k in ("tuned", "tuned_values", "finalized", "impl_session", "sprt", "conservative"):
                data.pop(k, None)
            return self.goto(exp, "implement", base_commit=base, reimpl=reimpl, fix=0, fix_message=None)
        return self.goto(exp, "build", base_commit=base)

    def first_test(self, exp):
        return {"timepar": "mtc", "l0": "l0bench", "fg": "fg"}.get(exp["data"].get("route"), "stc")

    # 5 短時間SPRT ／ 時間・並列の経路の中間条件SPRT
    def node_stc(self, exp):
        return self._sprt(exp, "stc")

    def node_mtc(self, exp):
        return self._sprt(exp, "mtc")

    # 5f 本番寄りの検定（定跡・設定。初期局面から 30秒+1秒・4スレッド）。合格したら安全弁を省いて本番条件の確認へ
    def node_fg(self, exp):
        return self._sprt(exp, "fg")

    def _sprt(self, exp, profile):
        s = self.match(exp, profile, profile)
        if not FAKE and s.get("games", 0) < 20 and not (s.get("sprt") or {}).get("decision"):
            raise RuntimeError(f"{profile} の対局がほとんど終わらなかった（{s.get('games')}局）")
        res = judge.fg_result(s) if profile == "fg" else judge.sprt_result(s)
        if res == "incomplete" and not FAKE:
            raise RuntimeError(f"fg の対局が結論の出ないまま途中で止まった（{s.get('games')}局）")
        self.db.update_experiment(exp["id"], elo=s.get("elo"), elo_low=s.get("elo_low"), elo_high=s.get("elo_high"))
        data = exp["data"]
        if profile == "fg" and not FAKE and str(data.get("options", {}).get("USI_OwnBook", "")).lower() == "true":
            # 候補の定跡が実戦でどれだけ使われたかを棋譜から数える（不合格のときも、理由を見分けられるように残す）
            new_layers = int(data.get("book_new_layers") or 0) if data.get("book_layered") else 0
            use = book_use(os.path.join(self.exp_dir(exp), "fg.jsonl"), exp["id"], data["options"].get("BookDir"), new_layers)
            if use:
                data["fg_book_use"] = use
                self.db.update_experiment(exp["id"], data=data)
                self.db.event("experiment", f"{exp['id']}: fg で候補が定跡の手を指したのは1局あたり {use['book_plies']} 手"
                              + (f"。新しい層の手を指した局は {use['new_layer_games']:.0%}（1局あたり {use['new_layer_plies']} 手）" if new_layers else ""), **use)
        if res == "pass":
            data.update(sprt=s.get("sprt"), conservative=judge.conservative_elo(s))
            if profile == "fg":
                # fg の値は「前の版との自己対局（初期局面から、30秒+1秒）」での値。短時間の検定の尺度とは別なので、
                # 保守値の合計（ガントレットのずれの判定、Floodgateに出す+50）には入れず、別に残す
                data.update(conservative=0.0, fg_elo=s.get("elo"), fg_lines=fg_lines(os.path.join(self.exp_dir(exp), "fg.jsonl")))
            # TUNEのままの実験は、定数を固定して作り直してから次へ進む
            nxt = "prod" if profile == "fg" else "ltc"   # fg は条件が安全弁とほぼ同じなので、安全弁を省く
            if data.get("tunables") and data.get("kind") == "code" and not data.get("finalized"):
                return self.goto(exp, "finalize", after_build=nxt)
            return self.goto(exp, nxt)
        # 5b: 弱くはないが強さも示せなかった。調整できる定数があれば、SPSAで合わせて5をもう1回だけ
        if profile != "fg" and data.get("tunables") and not data.get("tuned") and res in ("near_miss", "fail") and judge.spsa_eligible(s):
            self.db.event("experiment", f"{exp['id']}: 5b SPSAへ（推定Elo {s.get('elo') or 0:+.1f}）")
            return self.goto(exp, "spsa", pre_spsa={"profile": profile, "result": res, "elo": s.get("elo") or 0.0})
        if res == "near_miss":
            return self.finish(exp, "near_miss", f"{profile}: 上限局数まで結論が出ず、推定Elo {s.get('elo'):+.1f}")
        return self.finish(exp, "rejected", f"{profile}: {res}（推定Elo {s.get('elo') or 0:+.1f}）")

    def nobook_dir(self, cand):
        """SPSA用: 候補の options.json に定跡の設定があれば、それを切った写しのフォルダを返す（spsa.py は options.json をそのまま使うため）。"""
        with open(os.path.join(cand, "options.json")) as f:
            opts = json.load(f)
        if str(opts.get("USI_OwnBook", "false")).lower() != "true":
            return cand
        out = cand + "-nobook"
        shutil.rmtree(out, ignore_errors=True)
        os.makedirs(out)
        for name in ("YaneuraOu-NNUE", "eval"):
            os.symlink(os.path.realpath(os.path.join(cand, name)), os.path.join(out, name))
        with open(os.path.join(out, "options.json"), "w") as f:
            json.dump({**opts, "USI_OwnBook": "false", "BookFile": "no_book"}, f, ensure_ascii=False, indent=1)
        return out

    # 5b SPSA調整（値は候補を作るだけ。採用の判定はこのあとの5で行う）
    def node_spsa(self, exp):
        data = exp["data"]
        params = data["tunables"]
        if FAKE:
            values = {p["name"]: p["default"] for p in params}
        else:
            d = self.exp_dir(exp)
            with open(os.path.join(d, "spsa_params.json"), "w") as f:
                json.dump(params, f, ensure_ascii=False)
            pairs = max(CFG["spsa_min_pairs"], min(CFG["spsa_max_pairs"], CFG["spsa_pairs_per_param"] * len(params)))
            summary = os.path.join(d, "spsa.json")
            cmd = [PY, os.path.join(ROOT, "tools", "spsa.py"), "--engine", self.nobook_dir(os.path.join(d, "cand")), "--pairs", str(pairs),
                   "--params", os.path.join(d, "spsa_params.json"), "--summary", summary]
            rc = sandbox.run(cmd, writable=[d], workdir=ROOT, log=os.path.join(d, "spsa.log"), timeout=3 * 86400)
            if rc == 3:
                msg = "定数がUSIオプションとして見えていない（TUNE の書き方を確かめる）"
                return self.fix_or_reject(exp, msg) if data.get("kind") == "code" else self.finish(exp, "rejected", msg)
            if rc == 4:
                return self.finish(exp, "rejected", "SPSAの対局で反則・異常が出た")
            if rc != 0:
                raise RuntimeError(f"SPSAが異常終了（終了コード {rc}）")
            with open(summary) as f:
                values = json.load(f)["values"]
            os.makedirs(os.path.join(STATE, "experiments", exp["id"]), exist_ok=True)
            shutil.copy2(summary, os.path.join(STATE, "experiments", exp["id"], "spsa.json"))
        self.db.event("experiment", f"{exp['id']}: SPSAの結果 {values}")
        if not FAKE and not spsa_moved(params, values):
            # 動いた幅が雑音の範囲（SPSAの最後のずらし幅より小さい）。既定値の候補と実質同じなので、対局をやり直さない
            prev = data.get("pre_spsa")
            if prev:
                why = f"{prev['profile']}: 推定Elo {prev['elo']:+.1f}。SPSAでも定数は動かなかった（{values}）"
                return self.finish(exp, "near_miss" if prev["result"] == "near_miss" else "rejected", why)
            return self.finish(exp, "rejected", f"SPSAで定数が動かなかった（{values}）。今の値のままで、検定はしていない")
        return self.goto(exp, "finalize", tuned=True, tuned_values=values, after_build=self.first_test(exp))

    # 定数を固定する（コードの実験は TUNE を外してコミットし、作り直す）
    def node_finalize(self, exp):
        data = exp["data"]
        values = data.get("tuned_values") or {p["name"]: p["default"] for p in data["tunables"]}
        if data.get("kind") == "options":
            data["options"].update({k: str(v) for k, v in values.items()})
            return self.goto(exp, "prepare", finalized=True)
        if FAKE:
            return self.goto(exp, "diffcheck", finalized=True)
        problem = finalize_tunables(data["worktree"], data["base_commit"], values)
        if problem:
            return self.finish(exp, "rejected", f"定数を固定できなかった: {problem}")
        commit_worktree(data["worktree"], f"{exp['id']}: 定数を固定 {values}")
        return self.goto(exp, "diffcheck", finalized=True)

    # 6 本番相当の安全弁
    def node_ltc(self, exp):
        s = self.match(exp, "ltc_prod", "ltc")
        res = judge.safe_valve(s)
        if res != "pass":
            return self.finish(exp, "rejected", f"本番相当の安全弁: {res}（推定Elo {s.get('elo') or 0:+.1f}、{s.get('reasons')}）")
        if self.needs_prod_check(exp):
            return self.goto(exp, "prod", ltc_elo=s.get("elo"))
        self.db.event("experiment", f"{exp['id']}: 本番条件の確認は省く（探索の中だけの変更。Floodgateに出す版を作るときに確かめる）")
        return self.goto(exp, "sanitize", ltc_elo=s.get("elo"), prod_skipped=True)

    def needs_prod_check(self, exp):
        """6b を採用の前に行うか。時間の使い方・スレッド・入出力に触れうる変更だけ行う。
        探索の中だけの変更は省き、Floodgateに出す版を作るとき（run_release）にまとめて確かめる。"""
        data = exp["data"]
        if FAKE or data.get("kind") != "code" or data.get("route") == "timepar":
            return True
        r = subprocess.run(["git", "-C", data["worktree"], "diff", "--name-only", "maguchi"], capture_output=True, text=True)
        files = [f for f in r.stdout.split() if f]
        if r.returncode != 0 or not files or any(os.path.basename(f) not in PROD_SKIP_FILES for f in files):
            return True
        d = subprocess.run(["git", "-C", data["worktree"], "diff", "-U0", "maguchi"], capture_output=True, text=True)
        changed = [line[1:] for line in d.stdout.splitlines() if line[:1] in "+-" and not line.startswith(("+++", "---"))]
        return d.returncode != 0 or any(PROD_SENSITIVE.search(line) for line in changed)

    # 6b 本番条件の確認（全コアを使う）
    def base_moved(self, exp):
        """検定のあとでチャンピオンが変わったか。変わっていたら、古い土台の候補を採用しないよう作り直しへ戻す。"""
        if FAKE or promote.current_version() == exp["base_champion"]:
            return False
        self.db.event("experiment", f"{exp['id']}: 検定のあとでチャンピオンが変わったので、新しい土台で作り直す")
        self.goto(exp, "rebase_check")
        return True

    def node_prod(self, exp):
        if self.base_moved(exp):
            return None
        s = self.match(exp, "prod_check", "prod")
        if judge.prod_check(s) != "pass":
            return self.finish(exp, "rejected", f"本番条件の確認で時間切れ・反則・異常: {s.get('reasons')}")
        return self.goto(exp, "sanitize" if exp["data"].get("kind") == "code" else "promote")

    # 7 採用の前の検出ビルド検査
    def node_sanitize(self, exp):
        if FAKE:
            return self.goto(exp, "promote")
        d = self.exp_dir(exp)
        out = os.path.join(d, "san", "YaneuraOu-NNUE")
        logf = os.path.join(d, "sanitize.log")
        open(logf, "w").close()
        rc = sandbox.run([os.path.join(ROOT, "tools", "build_yaneuraou.sh"), "--sanitize", "--src", exp["data"]["worktree"], "--out", out],
                         writable=[d], timeout=3600, log=logf)
        if rc != 0:
            return self.finish(exp, "rejected", "検出ビルドに失敗した")
        os.symlink(os.path.join(d, "cand", "eval"), os.path.join(d, "san", "eval"))
        script = "usi\nsetoption name Threads value 2\nisready\nbench 64 2 13 default depth\nquit\n"
        runner = os.path.join(d, "san", "run.sh")
        with open(runner, "w") as f:
            f.write(f"#!/bin/sh\ncd {os.path.join(d, 'san')}\nprintf '{script.encode('unicode_escape').decode()}' | ./YaneuraOu-NNUE\n")
        os.chmod(runner, 0o755)
        rc = sandbox.run([runner], writable=[d], timeout=3600, log=logf)
        with open(logf, errors="replace") as f:
            text = f.read()
        if rc != 0 or "AddressSanitizer" in text or "runtime error:" in text or "UndefinedBehaviorSanitizer" in text:
            return self.finish(exp, "rejected", "検出ビルドで異常を検出: " + text[-800:])
        return self.goto(exp, "promote")

    # 7 採用（CPUを使わないが、順番を守るためCPUの仕事として扱う）
    def node_promote(self, exp):
        d = self.exp_dir(exp)
        if self.base_moved(exp):
            return None
        if FAKE:
            ver = f"fake-{exp['id']}"
        else:
            # コードの実験は、ブランチに変更のコミットがあることを確かめる（無いと採用しても土台のソースに残らない）
            if exp["data"].get("kind") == "code" and not branch_ahead_of_maguchi(exp["data"]["branch"]):
                notify("採用を止めました", f"{exp['id']}: ブランチが maguchi より先に進んでいません")
                return self.finish(exp, "error", "ブランチに maguchi へ取り込める変更がないので採用しない")
            ver = promote.promote(os.path.join(d, "cand"), exp["id"],
                                  branch=exp["data"].get("branch") if exp["data"].get("kind") == "code" else None,
                                  note=self.idea(exp)["title"])
        cons = exp["data"].get("conservative") or 0
        how = f"保守値 {cons:+.1f} Elo"
        if exp["data"].get("route") == "fg":
            lines = exp["data"].get("fg_lines") or {}
            start = "定跡の木から作った局面" if (exp["data"].get("fg_start") or {}).get("file") else "初期局面"
            how = (f"前の版との自己対局（{start}から、30秒+1秒）で {exp['data'].get('fg_elo') or 0:+.0f} Elo。"
                   f"進行は{lines.get('lines', '?')}通り、上位3つで{int((lines.get('top3') or 0) * 100)}%。Floodgateでの効果は未確認")
        with self.db.tx() as c:
            c.execute("INSERT OR REPLACE INTO champions(version,created,parent,experiment_id,conservative_elo) VALUES(?,?,?,?,?)",
                      (ver, now(), exp["base_champion"], exp["id"], cons))
            # 再挑戦: チャンピオンが変わったので、惜しかった棄却を台帳に戻す（1案1回まで）
            c.execute("UPDATE ideas SET status='retry', retries=retries+1 WHERE status='near_miss' AND retries < 1")
        self.db.set("adopted_since_floodgate", (self.db.get("adopted_since_floodgate", 0.0) or 0) + cons)
        self.db.set("adopted_since_gauntlet", (self.db.get("adopted_since_gauntlet", 0) or 0) + 1)
        if exp["data"].get("route") == "fg":
            self.db.set("floodgate_due", True)   # 定跡・設定の採用は実戦でしか確かめきれないので、+50を待たずに次の機会に出す
        notify("新しいチャンピオン", f"{ver}: {self.idea(exp)['title']}（{how}）")
        return self.finish(exp, "adopted", f"{ver} として採用", new_champion=ver)

    # 8 記録
    def finish(self, exp, result, reason, new_champion=None, retry=False):
        idea_status = {"adopted": "adopted", "rejected": "rejected", "near_miss": "near_miss",
                       "not_portable": "not_portable", "error": "rejected", "manual": "manual"}[result]
        if retry:
            idea_status = "retry"
        with self.db.tx() as c:
            c.execute("UPDATE ideas SET status=? WHERE id=?", (idea_status, exp["idea_id"]))
            i = c.execute("SELECT source_name, source_type FROM ideas WHERE id=?", (exp["idea_id"],)).fetchone()
            if result == "adopted":
                c.execute("UPDATE sources SET adopted=adopted+1 WHERE name=?", (i["source_name"] or i["source_type"],))
            if retry or result == "manual":
                # 測れずにやり直しへ戻す実験・人に任せた実験は、情報源の「試した数」に数えない（やり直しでもう一度数えるため）
                c.execute("UPDATE sources SET tried=MAX(tried-1,0) WHERE name=?", (i["source_name"] or i["source_type"],))
        self.db.update_experiment(exp["id"], node="record", result=result, reason=reason[:2000], new_champion=new_champion,
                                  conservative_elo=exp["data"].get("conservative") if result == "adopted" else None)
        self.db.event("experiment", f"{exp['id']}: {result} — {reason[:200]}")
        log(f"{exp['id']}: {result} — {reason[:200]}")
        self.rank()
        self.project.on_experiment_finished(exp, result, reason)

    def node_record(self, exp):
        exp = self.db.experiment(exp["id"])
        idea = self.idea(exp)
        inp = {"題": idea["title"], "主張": idea["claim"], "対象": idea["target"], "結果": exp["result"], "理由": exp["reason"],
               "推定Elo": exp["elo"], "検定": self.test_summaries(exp),
               "設計": (exp["data"].get("design") or {}).get("plan", "")[:1500]}
        try:
            r = self.call_json("record", read_prompt("record", input=inp), "node-readonly.json", "sonnet", "lesson",
                               max_turns=3, timeout=600)
            lesson = str(r["lesson"])[:600]
        except Exception as e:  # noqa: BLE001  要約に失敗しても記録は止めない
            lesson = f"（要約に失敗: {e}）"
        with open(KNOWLEDGE, "a") as f:
            f.write(f"\n- {exp['id']} {idea['title']} → {exp['result']}（{exp['reason'][:120]}）: {lesson}\n")
        self.cleanup(exp)
        self.db.update_experiment(exp["id"], node="done")

    def test_summaries(self, exp):
        """記録役に渡す検定の要約（局数と95%の範囲）。結果のファイルが残っているものだけ。"""
        out = []
        for name in ("stc", "mtc", "fg", "ltc"):
            try:
                with open(os.path.join(WORK, exp["id"], f"{name}.json")) as f:
                    s = json.load(f)
            except (OSError, ValueError):
                continue
            if s.get("elo") is None:
                continue
            out.append({"条件": s.get("profile") or name, "役割": "安全弁（弱くなっていないことの確認）" if name == "ltc" else "強くなったかの判定",
                        "局数": s.get("games"), "推定Elo": round(s["elo"], 1),
                        "95%の範囲": [round(s.get("elo_low") or 0, 1), round(s.get("elo_high") or 0, 1)]})
        return out

    def cleanup(self, exp):
        """作業コピーと中間ファイルを消し、差分と要約だけを残す（ディスク対策）。"""
        d = os.path.join(WORK, exp["id"])
        wt = exp["data"].get("worktree")
        if wt and os.path.isdir(wt) and not FAKE:
            subprocess.run(["git", "-C", os.path.join(ROOT, "YaneuraOu"), "worktree", "remove", "--force", wt], capture_output=True)
            if exp["result"] != "adopted" and exp["data"].get("branch"):
                subprocess.run(["git", "-C", os.path.join(ROOT, "YaneuraOu"), "branch", "-D", exp["data"]["branch"]], capture_output=True)
        if os.path.isdir(d):
            for name in os.listdir(d):
                p = os.path.join(d, name)
                if name.endswith((".json", ".log")):
                    continue
                if name.endswith(".jsonl"):
                    subprocess.run(["gzip", "-f", p], capture_output=True)
                    continue
                shutil.rmtree(p, ignore_errors=True) if os.path.isdir(p) and not os.path.islink(p) else os.remove(p)

    # ------------------------------------------------------------------ 物差し
    def run_yardstick(self):
        cur = promote.current_version()
        d = os.path.join(WORK, "yardstick")
        os.makedirs(d, exist_ok=True)
        tag = datetime.datetime.now().strftime("%Y%m%d")
        summary = os.path.join(d, f"{tag}.json")
        if FAKE:
            s = fake_summary("stc", {"games": CFG["yardstick_games"]})
        else:
            cmd = [PY, os.path.join(ROOT, "tools", "match.py"), "--profile", "stc", "--sprt", "", "--games", str(CFG["yardstick_games"]),
                   "--engine1", os.path.join(ROOT, "champion", cur), "--name1", cur,
                   "--engine2", os.path.join(ROOT, "anchors", "suisho5"), "--name2", "anchor-suisho5",
                   "--out", os.path.join(d, f"{tag}.jsonl"), "--summary", summary]
            for o in NO_BOOK:   # 物差しは探索と評価の強さを測る。定跡つきの版でも条件を変えない
                cmd += ["--opt1", o, "--opt2", o]
            rc = sandbox.run(cmd, writable=[d], workdir=ROOT, log=os.path.join(d, f"{tag}.log"), timeout=2 * 86400)
            if rc != 0:
                raise RuntimeError(f"物差しの対局が異常終了（{rc}）")
            with open(summary) as f:
                s = json.load(f)
        self.record_measurement("yardstick", cur, "anchor-suisho5", s)
        self.db.set("yardstick_last", now())
        prev = self.db.q("SELECT elo FROM measurements WHERE kind='yardstick' ORDER BY id DESC LIMIT 1 OFFSET 1")
        diff = f"（前回から {s['elo'] - prev[0]['elo']:+.1f}）" if prev and prev[0]["elo"] is not None and s.get("elo") is not None else ""
        notify("物差しの結果", f"{cur} 対 もとの水匠5: {s.get('games')}局 Elo {s.get('elo') or 0:+.1f}"
               f" [{s.get('elo_low') or 0:+.1f}, {s.get('elo_high') or 0:+.1f}]{diff}")
        return s.get("elo")

    # G ガントレット
    def gauntlet_opponent(self, cur):
        """過去のチャンピオンの中で、gauntlet_lookback 版前（無ければ v1）を返す。"""
        num = int(cur[1:])
        return f"v{max(1, num - CFG['gauntlet_lookback'])}"

    def run_gauntlet(self):
        cur = promote.current_version()
        opp = self.gauntlet_opponent(cur)
        d = os.path.join(WORK, "gauntlet")
        os.makedirs(d, exist_ok=True)
        tag = datetime.datetime.now().strftime("%Y%m%d-%H%M")
        if opp != cur:
            summary = os.path.join(d, f"{tag}-past.json")
            if FAKE:
                s = fake_summary("stc", {"games": CFG["gauntlet_past_games"]})
            else:
                cmd = [PY, os.path.join(ROOT, "tools", "match.py"), "--profile", "stc", "--sprt", "", "--games", str(CFG["gauntlet_past_games"]),
                       "--engine1", os.path.join(ROOT, "champion", cur), "--name1", cur,
                       "--engine2", os.path.join(ROOT, "champion", opp), "--name2", opp,
                       "--out", os.path.join(d, f"{tag}-past.jsonl"), "--summary", summary]
                for o in NO_BOOK:
                    cmd += ["--opt1", o, "--opt2", o]
                rc = sandbox.run(cmd, writable=[d], workdir=ROOT, log=os.path.join(d, f"{tag}-past.log"), timeout=2 * 86400)
                if rc != 0:
                    raise RuntimeError(f"ガントレットの対局が異常終了（{rc}）")
                with open(summary) as f:
                    s = json.load(f)
            self.record_measurement("gauntlet", cur, opp, s)
            # 比べる相手より後に採用された分の、保守値の合計
            newer = [r for r in self.db.q("SELECT version, conservative_elo FROM champions")
                     if re.fullmatch(r"v\d+", r["version"]) and int(r["version"][1:]) > int(opp[1:])]
            total = sum(r["conservative_elo"] or 0 for r in newer)
            drift = judge.gauntlet_drift(s.get("elo_high") or 0, total)
            self.db.set("gauntlet_drift", {"champion": cur, "opponent": opp, "elo_high": s.get("elo_high"), "sum": total} if drift else None)
            msg = f"{cur} 対 {opp}: {s.get('games')}局 Elo {s.get('elo') or 0:+.1f} [{s.get('elo_low') or 0:+.1f}, {s.get('elo_high') or 0:+.1f}]、採用の保守値の合計 {total:+.1f}"
            if drift:
                self.db.event("gauntlet", f"ずれを検出: {msg}")
            notify("ガントレットでずれを検出" if drift else "ガントレットの結果", msg)
        if not FAKE:
            self.run_gauntlet_dl(cur, d, tag)
        self.db.set("adopted_since_gauntlet", 0)

    def run_gauntlet_dl(self, cur, d, tag):
        """ふかうら王＋dlshogi（ローカルの比較のみ）。結果は見るだけで、判定には使わない。
        GPUが見えないとふかうら王が動かないので、サンドボックスの外で動かす（どちらも検査を通った実行ファイル）。"""
        deep = os.path.join(ROOT, "YaneuraOu", "bin-deep", "FukauraOu-TRT")
        if not os.path.exists(deep):
            self.db.event("gauntlet", "ふかうら王が無いので飛ばした")
            return
        summary = os.path.join(d, f"{tag}-dl.json")
        cmd = [PY, os.path.join(ROOT, "tools", "match.py"), "--engine1", os.path.join(ROOT, "champion", cur), "--name1", cur,
               "--opt1", "Threads=4", "--opt1", "USI_Hash=1024", "--opt1", NO_BOOK[0], "--opt1", NO_BOOK[1],
               "--engine2", deep, "--name2", "dlshogi-dr2",
               "--opt2", "UCT_Threads=2", "--opt2", "DNN_Batch_Size=64", "--opt2", "USI_OwnBook=false",
               "--games", str(CFG["gauntlet_dl_games"]), "--byoyomi", "1000", "--concurrency", "4",
               "--out", os.path.join(d, f"{tag}-dl.jsonl"), "--summary", summary]
        with open(os.path.join(d, f"{tag}-dl.log"), "a") as log_f:
            r = subprocess.run(cmd, cwd=ROOT, stdout=log_f, stderr=subprocess.STDOUT, timeout=3 * 86400)
        if r.returncode != 0 or not os.path.exists(summary):
            self.db.event("gauntlet", f"ふかうら王との対局が異常終了（{r.returncode}）")
            notify("ガントレット", f"ふかうら王との対局が異常終了（{r.returncode}）")
            return
        with open(summary) as f:
            s = json.load(f)
        self.record_measurement("gauntlet_dl", cur, "dlshogi-dr2", s)
        notify("ガントレットの結果", f"{cur} 対 ふかうら王＋dlshogi: {s.get('games')}局 Elo {s.get('elo') or 0:+.1f} "
               f"[{s.get('elo_low') or 0:+.1f}, {s.get('elo_high') or 0:+.1f}]")

    def record_measurement(self, kind, champ, opp, s):
        with self.db.tx() as c:
            c.execute("INSERT INTO measurements(ts,kind,champion,opponent,games,elo,elo_low,elo_high,data) VALUES(?,?,?,?,?,?,?,?,?)",
                      (now(), kind, champ, opp, s.get("games"), s.get("elo"), s.get("elo_low"), s.get("elo_high"),
                       json.dumps({k: s.get(k) for k in ("penta", "reasons", "by_class")}, ensure_ascii=False)))
        self.db.event(kind, f"{champ} 対 {opp}: {s.get('games')}局 Elo {s.get('elo') or 0:+.1f}")

    # ------------------------------------------------------------------ Floodgateモード
    def should_enter_floodgate(self):
        if os.path.exists(FLOODGATE_STOP) or self.db.get("floodgate_disabled"):
            return False
        if not FAKE and self.db.get("release_check_failed") == promote.current_version():
            return False   # 出す版の本番条件の確認に通っていない
        if self.db.get("floodgate_force"):
            return self.floodgate_name_ready() and self.floodgate_book_ready()    # 人の指示で一度だけ入る（伸びと間隔の条件を見ない）。入ったら消える
        # 定期的には出さない。採用の積み上げが大きいときだけ
        gain = self.db.get("adopted_since_floodgate", 0.0) or 0.0
        due = gain >= CFG["floodgate_elo_trigger"] or bool(self.db.get("floodgate_due"))
        if not (due and days_since(self.db.get("floodgate_last_end")) > CFG["floodgate_min_gap_days"]):
            return False
        return self.floodgate_name_ready() and self.floodgate_book_ready()

    def floodgate_login_for(self, version):
        """その版をFloodgateに出すときの登録名（my_engine_<版名>）。決まりに合う名前を作れなければ None（版ごとに一度だけ知らせる）。"""
        try:
            return fgname.login_name(version)
        except ValueError as e:
            if self.db.get("floodgate_name_notified") != version:
                self.db.set("floodgate_name_notified", version)
                self.db.event("floodgate", f"Floodgateモードに入らない: {e}")
                notify("Floodgateに出せません", f"{e}\nこの版ではFloodgateモードに入りません")
            return None

    def floodgate_name_ready(self):
        return self.floodgate_login_for("fake" if FAKE else promote.current_version()) is not None

    def floodgate_book_ready(self):
        """定跡つきの版を出すとき、定跡ファイルがあるかを確かめる（無いと、エンジンは黙って定跡なしで指す）。"""
        if FAKE:
            return True
        ver = promote.current_version()
        book = self.champion_book(ver)
        if not book or not assets.missing(book):   # 重ねた定跡は、全部の層があること
            return True
        if self.db.get("book_missing_notified") != ver:
            self.db.set("book_missing_notified", ver)
            self.db.event("floodgate", f"{ver}: 定跡ファイルが無いので Floodgate に出さない（{book}）")
            notify("定跡ファイルがありません", f"{ver} は定跡を使う版ですが、定跡ファイルが見つかりません。Floodgateには出しません（{book}）")
        return False

    def bench(self, engine_dir, cpu, d, tag):
        """benchを1回流す。戻り値: (ノード数, NPS)。探索が同じなら1スレッドのノード数は完全に一致する。"""
        with open(os.path.join(engine_dir, "options.json")) as f:
            fv = json.load(f).get("FV_SCALE")
        cmds = "usi\\nsetoption name Threads value 1\\n" + (f"setoption name FV_SCALE value {fv}\\n" if fv else "") + "isready\\nbench 64 1 15 default depth\\nquit\\n"
        runner = os.path.join(d, f"bench-{tag}.sh")
        with open(runner, "w") as f:
            f.write(f"#!/bin/sh\nprintf '{cmds}' | taskset -c {cpu} {os.path.join(os.path.realpath(engine_dir), 'YaneuraOu-NNUE')}\n")
        os.chmod(runner, 0o755)
        logf = os.path.join(d, f"bench-{tag}.log")
        if os.path.exists(logf):
            os.remove(logf)
        rc = sandbox.run([runner], writable=[d], timeout=1800, log=logf)
        with open(logf, errors="replace") as f:
            text = f.read()
        nodes = re.search(r"Nodes searched\s*:\s*(\d+)", text)
        nps = re.search(r"Nodes/second\s*:\s*(\d+)", text)
        if rc != 0 or not nodes or not nps:
            raise RuntimeError(f"benchが異常終了（{rc}）: {text[-200:]}")
        return int(nodes.group(1)), int(nps.group(1))

    def compare_speed(self, cand_dir, base_dir, d):
        """大小のコアで交互にbenchを流す。戻り値: (候補のノード数, 土台のノード数, 速さの比の一覧)。"""
        ratios, nc, nb = [], None, None
        for cpu in (7, 2):
            for i in range(3):
                nb, b = self.bench(base_dir, cpu, d, f"base-{cpu}-{i}")
                nc, c = self.bench(cand_dir, cpu, d, f"cand-{cpu}-{i}")
                ratios.append(c / b)
        return nc, nb, ratios

    # L0 探索を変えない高速化（対局せず、benchで判定する）
    def node_l0bench(self, exp):
        d = self.exp_dir(exp)
        if FAKE:
            return self.goto(exp, "sanitize", conservative=0.0)
        base = os.path.join(ROOT, "champion", exp["base_champion"])
        nc, nb, ratios = self.compare_speed(os.path.join(d, "cand"), base, d)
        res = judge.l0_result(nc, nb, ratios)
        speed = sorted(ratios)[len(ratios) // 2]
        if res != "pass":
            return self.finish(exp, "rejected", f"L0: {res}（ノード数 {nc} / {nb}、速さ {speed:.3f} 倍）")
        self.db.event("experiment", f"{exp['id']}: L0 合格（速さ {speed:.3f} 倍）")
        return self.goto(exp, "sanitize", conservative=0.0, l0_speed=speed)

    # Floodgateに出す版を作る（探索が同じPGOビルド）。検定は通常ビルドどうしで比べるので、PGOはここだけで使う
    def run_release(self):
        if FAKE:
            self.db.set("release_version", "-")
            return None
        ver = promote.current_version()
        try:
            target = self.build_release(ver)
        except Exception as e:  # noqa: BLE001  PGOが無くてもFloodgateには出られる
            target = None
            self.db.event("release", f"{ver}: PGO版を作れなかったので通常版で出す: {e}")
            notify("PGO版を作れませんでした", f"{ver} は通常版でFloodgateに出します: {e}")
        # Floodgateに出す版（PGO版、無ければ通常版）を、本番と同じ条件で確かめる。採用のときに省いた分もここで見る
        kind, bad = self.release_prod_check(target or ver, ver)
        if kind == "infra":
            # 対局そのものができなかった（サンドボックスなど）。エンジンの異常とは限らないので、3回まではやり直す
            n = (self.db.get("release_check_errors") or 0) + 1
            self.db.set("release_check_errors", n)
            if n < 3:
                self.check_sandbox()
                raise RuntimeError(f"出す版の本番条件の確認ができなかった（{n}回目）: {bad}")
        self.db.set("release_check_errors", 0)
        self.db.set("release_check_failed", ver if bad else None)
        if bad:
            self.db.event("release", f"{target or ver}: 本番条件の確認で時間切れ・反則・異常（{bad}）。この版はFloodgateに出さない")
            notify("Floodgateに出す版の確認で異常", f"{target or ver}: {bad}。この版はFloodgateに出しません")
        self.db.set("release_target", target)
        self.db.set("release_version", ver)
        return target

    def release_prod_check(self, name, ver):
        """戻り値: (種類, 内容)。種類は None（合格）/ "bad"（時間切れ・反則・異常）/ "infra"（対局ができなかった）。"""
        d = os.path.join(WORK, f"release-{ver}")
        os.makedirs(d, exist_ok=True)
        summary = os.path.join(d, "prod.json")
        cmd = [PY, os.path.join(ROOT, "tools", "match.py"), "--profile", "prod_check",
               "--engine1", os.path.join(ROOT, "champion", name), "--name1", name,
               "--engine2", os.path.join(ROOT, "champion", ver), "--name2", ver + "-base",
               "--out", os.path.join(d, "prod.jsonl"), "--summary", summary]
        book = self.champion_book(ver)
        if book:
            problem = assets.verify(book)
            if not problem:   # 採用したときの中身（来歴の sha256）とも照合する
                try:
                    with open(os.path.join(ROOT, "champion", ver, "meta.json")) as f:
                        meta_book = json.load(f).get("book")
                    want = meta_book.get("db_sha256") if isinstance(meta_book, dict) else None
                    with open(os.path.join(book, "SOURCE.json")) as f:
                        have = json.load(f).get("db_sha256")
                    if want and want != have:
                        problem = "定跡が、採用したときのものと違う"
                except (OSError, ValueError, AttributeError):
                    pass
            if problem:
                return "bad", f"定跡: {problem}（{book}）"
            cmd += ["--positions", OPENINGS]   # 定跡を引く動きも本番条件で確かめる
        rc = sandbox.run(cmd, writable=[d], workdir=ROOT, log=os.path.join(d, "prod.log"), timeout=86400)
        if rc != 0 or not os.path.exists(summary):
            return "infra", f"対局が異常終了（終了コード {rc}）"
        with open(summary) as f:
            s = json.load(f)
        return (None, None) if judge.prod_check(s) == "pass" else ("bad", str(s.get("reasons")))

    def champion_book(self, ver):
        """その版が定跡を使うなら、定跡のフォルダを返す。使わなければ None。"""
        try:
            with open(os.path.join(ROOT, "champion", ver, "options.json")) as f:
                o = json.load(f)
        except (OSError, ValueError):
            return None
        return o.get("BookDir") if str(o.get("USI_OwnBook", "false")).lower() == "true" and o.get("BookDir") else None

    def build_release(self, ver):
        champ = os.path.join(ROOT, "champion", ver)
        with open(os.path.join(champ, "meta.json")) as f:
            meta = json.load(f)
        d = os.path.join(WORK, f"release-{ver}")
        wt = os.path.join(d, "YaneuraOu")
        yane = os.path.join(ROOT, "YaneuraOu")
        if os.path.isdir(wt):
            subprocess.run(["git", "-C", yane, "worktree", "remove", "--force", wt], capture_output=True)
        os.makedirs(d, exist_ok=True)
        subprocess.run(["git", "-C", yane, "worktree", "add", "-q", "--detach", wt, meta["yaneuraou_commit"]], check=True, capture_output=True)
        try:
            out = os.path.join(d, "cand", "YaneuraOu-NNUE")
            os.makedirs(os.path.dirname(out), exist_ok=True)
            rc = sandbox.run([os.path.join(ROOT, "tools", "build_yaneuraou.sh"), "--src", wt, "--out", out, "--pgo", os.path.join(champ, "eval")],
                             writable=[d], timeout=3600, log=os.path.join(d, "build.log"))
            if rc != 0:
                raise RuntimeError(f"ビルドの失敗（{rc}）")
            cand = os.path.dirname(out)
            os.symlink(os.path.realpath(os.path.join(champ, "eval")), os.path.join(cand, "eval"))
            shutil.copy2(os.path.join(champ, "options.json"), cand)
            nc, nb, ratios = self.compare_speed(cand, champ, d)
            res = judge.l0_result(nc, nb, ratios)
            speed = sorted(ratios)[len(ratios) // 2]
            if res != "pass":
                raise RuntimeError(f"{res}（ノード数 {nc} / {nb}、速さ {speed:.3f} 倍）")
            target = f"{ver}-pgo"
            dst = os.path.join(ROOT, "champion", target)
            shutil.rmtree(dst, ignore_errors=True)
            os.makedirs(dst)
            shutil.copy2(out, dst)
            os.symlink(os.path.join("..", ver, "eval"), os.path.join(dst, "eval"))
            shutil.copy2(os.path.join(champ, "options.json"), dst)
            with open(os.path.join(dst, "meta.json"), "w") as f:
                json.dump({**meta, "version": target, "pgo": True, "speed": speed, "binary_sha256": promote.sha256(os.path.join(dst, "YaneuraOu-NNUE"))},
                          f, ensure_ascii=False, indent=2)
            self.db.event("release", f"{target} を作った（ノード数 {nc} で同じ、速さ {speed:.3f} 倍）")
            return target
        finally:
            subprocess.run(["git", "-C", yane, "worktree", "remove", "--force", wt], capture_output=True)

    def enter_floodgate(self):
        # 空回しでは本物のリンクに触れない
        # 登録名は版ごとに変える（my_engine_<版名>）。作れなければ、リンクに触れる前にやめる
        target = "fake" if FAKE else (self.db.get("release_target") or promote.current_version())
        login = self.floodgate_login_for(target)
        if not login:
            return
        ver = "fake" if FAKE else promote.point_floodgate_to_current(self.db.get("release_target"))
        started = now()
        self.db.set("floodgate_login", login)   # 再起動のあと続きを始めるときも、同じ名前で入る
        # この名前がどのモードのものかを残す。名前を版ごとにする前のコードに戻して入ったモードの続きで、前の版の名前を使わないため
        self.db.set("floodgate_login_started", started)
        self.db.set("mode", "floodgate")
        self.db.set("floodgate_started", started)
        self.db.set("floodgate_version", ver)
        self.db.set("adopted_since_floodgate", 0.0)
        self.db.set("floodgate_force", None)
        self.db.set("floodgate_due", None)
        self.db.event("floodgate", f"Floodgateモードに入る（{ver}、登録名 {login}）")
        notify("Floodgateモード", f"{ver} でFloodgateに参加します（登録名 {login}）。レートは名前ごとに付くので、この版のレートは新しく付きます")
        log(f"Floodgateモードに入る（{ver}、登録名 {login}）")
        self.start_floodgate_client()

    def start_floodgate_client(self):
        if FAKE:
            self.floodgate = "fake"
            return
        # 登録名は floodgate.json を書き換えずに --name で渡す（trip は今までどおり floodgate.json のもの）。
        # 名前が無いのは、名前を版ごとにする前のコードで入ったモードの続き。そのときは設定ファイルの名前のまま
        self.sync_floodgate_rollback()
        login, rollback_login = self.floodgate_client_names()
        logf = open(os.path.join(ROOT, "logs", f"floodgate-{datetime.datetime.now():%Y%m%d-%H%M%S}.log"), "a")
        self.floodgate = subprocess.Popen(
            [PY, os.path.join(ROOT, "tools", "csa_client.py"), "--config", os.path.join(ROOT, "floodgate.json"),
             "--engine-dir", os.path.join(ROOT, "champion", "floodgate-engine"), "--games", str(CFG["floodgate_games"]),
             "--stop-file", FLOODGATE_STOP] + (["--ponder"] if CFG["floodgate_ponder"] else []) + (["--name", login] if login else [])
            + (["--rollback-name", rollback_login] if rollback_login else []),
            cwd=ROOT, stdout=logf, stderr=subprocess.STDOUT, start_new_session=True)

    def floodgate_login_now(self):
        """いまのFloodgateモードの登録名。このモードに入るときに決めたものでなければ None（古いコードで入ったモードに、前の版の名前を使わない）。"""
        login = self.db.get("floodgate_login")
        if not login or self.db.get("floodgate_login_started") != self.db.get("floodgate_started"):
            return None
        return login

    def floodgate_client_names(self):
        """csa_client に渡す (登録名, 異常で直前の版に戻したあとの登録名)。どちらも、無ければ None（その引数を付けない）。
        登録名に版が入っているので、csa_client が直前の版に戻したら、その版の名前でログインし直させる（戻した版の結果を前の版のレートに混ぜない）。"""
        login = self.floodgate_login_now()
        if not login:
            return None, None
        parent = floodgate_engine_state(os.path.join(ROOT, "champion", "floodgate-engine"))[1]
        try:
            return login, (fgname.login_name(parent) if parent else None)
        except ValueError:
            return login, None   # 戻る版の名前を作れないときは、名前を変えずに続ける

    def sync_floodgate_rollback(self):
        """csa_client が異常で直前の版に戻していたら（リンクの先が変わる）、台帳の版と登録名を合わせて知らせる。"""
        if FAKE or not self.floodgate_login_now():
            return
        ver = floodgate_engine_state(os.path.join(ROOT, "champion", "floodgate-engine"))[0]
        was = self.db.get("floodgate_version")
        if not ver or ver == was:
            return
        try:
            login = fgname.login_name(ver)
        except ValueError:
            login = self.db.get("floodgate_login")   # csa_client も名前を変えていない
        self.db.set("floodgate_version", ver)
        self.db.set("floodgate_login", login)
        self.db.event("floodgate", f"Floodgateに出す版が {was} から {ver} に戻った（異常の検出による。登録名 {login}）")
        notify("Floodgateに出す版が戻りました", f"時間切れ・反則・エンジンの異常を検出して、{was} から {ver} に戻しました。以後は登録名 {login} で指します")
        log(f"Floodgateに出す版が {was} から {ver} に戻った（登録名 {login}）")

    def floodgate_tick(self):
        started = self.db.get("floodgate_started")
        self.sync_floodgate_rollback()
        alive = isinstance(self.floodgate, subprocess.Popen) and self.floodgate.poll() is None
        if self.floodgate is None and not FAKE:
            # 再起動直後: クライアントがいなければ続きを始める
            if days_since(started) < CFG["floodgate_days"]:
                self.start_floodgate_client()
                return
        if alive and days_since(started) >= CFG["floodgate_days"]:
            open(FLOODGATE_STOP, "w").close()   # 対局の切れ目で止まる
            return
        if alive:
            return
        if os.path.exists(FLOODGATE_STOP) and not self.db.get("floodgate_user_stop"):
            os.remove(FLOODGATE_STOP)
        self.floodgate = None
        self.db.set("mode", "test")
        self.db.set("floodgate_last_end", now())
        self.monitor_floodgate(started)
        self.db.event("floodgate", "Floodgateモードを終える")
        log("Floodgateモードを終える")

    def run_diagnose(self):
        res = diagnose.analyze(diagnose.collect(ROOT))
        with open(os.path.join(STATE, "diagnosis.json"), "w") as f:
            json.dump(res, f, ensure_ascii=False, indent=1)
        self.db.event("diagnose", f"{res['games']}局を集計、弱点 {len(res['weak'])} 区分")
        if not res["weak"]:
            return
        r = self.call_json("D", read_prompt("diagnose", input=res), "node-readonly.json", "sonnet", "themes", max_turns=3, timeout=900)
        themes = [str(t)[:100] for t in r.get("themes", [])][:3]
        self.db.set("research_themes", themes)
        notify("統計診断で弱点が見つかりました", f"{[w['segment'] for w in res['weak']]}\n{str(r.get('summary', ''))[:300]}")

    def monitor_floodgate(self, since):
        """M 監視: この期間の棋譜を数え、時間切れ・反則・異常を不具合として台帳に入れる。"""
        if FAKE:
            return
        t0 = datetime.datetime.fromisoformat(since).timestamp()
        games = [p for p in glob.glob(os.path.join(ROOT, "games", "*.csa")) if os.path.getmtime(p) >= t0]
        bad = 0
        wld = {"#WIN": 0, "#LOSE": 0, "#DRAW": 0}
        for p in games:
            with open(p, errors="replace") as f:
                text = f.read()
            m = re.search(r"^'#\S+ (#WIN|#LOSE|#DRAW)", text, re.M)
            if m:
                wld[m.group(1)] += 1
            me = fgname.my_sign(text) or "-"   # 自分の手番（古い名前の棋譜も、版ごとの名前の棋譜も）
            if re.search(r"^#(TIME_UP|ILLEGAL_MOVE)", text, re.M):
                moves = re.findall(r"^([+-])\d{4}[A-Z]{2}", text, re.M)
                # 最後に指したのが相手なら、反則・時間切れは自分の手番で起きた
                if not moves or moves[-1] != me:
                    bad += 1
        self.record_measurement("floodgate", self.db.get("floodgate_version"), "floodgate",
                                {"games": len(games), "reasons": {"bad": bad}})
        if bad:
            self.add_ideas([{"title": f"Floodgateで時間切れ・反則が{bad}局", "claim": "M 監視が検出した不具合",
                             "source_name": "monitor", "source_type": "bug", "target": "L0", "route": "l0",
                             "evidence": "verified", "expected_elo": 20, "confidence": 0.9, "cost_hours": 2,
                             "fingerprint": f"bug-floodgate-{now()}"}])
            notify("Floodgateで不具合", f"時間切れ・反則が{bad}局ありました")
        self.db.set("diagnose_pending", True)
        login = self.floodgate_login_now()
        notify("Floodgateモードを終えました",
               f"{self.db.get('floodgate_version')}{f'（登録名 {login}）' if login else ''}: {len(games)}局 {wld['#WIN']}勝{wld['#LOSE']}敗{wld['#DRAW']}分"
               f"（時間切れ・反則 {bad}局）\nレートは Floodgate の公表値で確認する（取得は未実装）")

    # ------------------------------------------------------------------ 状態
    def daily_digest(self):
        """1日1回のまとめを Discord に送る。詳しくは状況ページ（web.py）で見るので添付はしない。"""
        last = self.db.get("digest_last")
        if last is None:
            self.db.set("digest_last", now())   # 起動直後は送らない
            return
        if days_since(last) < 1:
            return
        self.db.set("digest_last", now())
        rows = self.db.q("SELECT message FROM events WHERE kind='experiment' AND ts > ?", last)
        count = {}
        for r in rows:
            m = re.match(r"\S+: (\w+)", r["message"])
            if m:
                count[m.group(1)] = count.get(m.group(1), 0) + 1
        names = {"adopted": "採用", "rejected": "棄却", "near_miss": "惜しい", "not_portable": "移植不可", "error": "エラー"}
        done = "、".join(f"{names.get(k, k)} {v}" for k, v in count.items()) or "なし"
        st = self.status()
        body = (f"終わった実験: {done}\nチャンピオン: {st['champion']}　モード: {st['mode']}"
                + (f"\nLLMノード停止中: {st['llm_blocked']}" if st["llm_blocked"] else ""))
        notify("自動ループの1日のまとめ", body + "\nhttp://localhost:8765/")

    def write_status_page(self):
        """loop_status.html（ローカルで開く状態ページ）を書く。10分ごと。"""
        if time.time() - getattr(self, "_status_written", 0) < 600:
            return
        self._status_written = time.time()
        import html as h
        st = self.status()
        meas = self.db.q("SELECT ts, kind, champion, opponent, games, elo, elo_low, elo_high FROM measurements ORDER BY id DESC LIMIT 20")
        champs = self.db.q("SELECT version, created, parent, experiment_id, conservative_elo FROM champions ORDER BY created")
        ideas = self.db.q("SELECT id, title, target, route, status, round(priority,3) AS priority, source_name FROM ideas "
                          "WHERE status IN ('new','retry','in_progress') ORDER BY priority DESC LIMIT 20")
        exps = self.db.q("SELECT e.id, e.node, e.result, e.elo, e.reason, i.title FROM experiments e LEFT JOIN ideas i ON i.id=e.idea_id "
                         "ORDER BY e.created DESC LIMIT 30")

        def table(rows):
            if not rows:
                return "<p>なし</p>"
            cols = list(rows[0])
            head = "".join(f"<th>{h.escape(c)}</th>" for c in cols)
            body = "".join("<tr>" + "".join(f"<td>{h.escape(str(r[c]) if r[c] is not None else '')}</td>" for c in cols) + "</tr>"
                           for r in rows)
            return f"<div class=t><table><tr>{head}</tr>{body}</table></div>"
        page = f"""<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width">
<title>自動ループの状態</title><meta http-equiv=refresh content=600>
<style>body{{font-family:system-ui,sans-serif;margin:16px;background:#f6f7f4;color:#1d2420}}h2{{margin-top:28px}}
.t{{overflow-x:auto}}table{{border-collapse:collapse;font-size:13px}}td,th{{border-bottom:1px solid #d9ded8;padding:4px 8px;text-align:left;vertical-align:top}}
th{{color:#5d6862;font-weight:500}}.k{{display:inline-block;margin-right:18px}}</style>
<h1>自動ループの状態</h1><p>更新 {h.escape(now())}（UTC）</p>
<p><span class=k>モード: <b>{h.escape(st['mode'])}</b></span><span class=k>チャンピオン: <b>{h.escape(st['champion'])}</b></span>
<span class=k>LLMノード: <b>{h.escape('停止中: ' + st['llm_blocked'] if st['llm_blocked'] else '動作中')}</b></span></p>
<h2>計測（物差し・ガントレット・Floodgate）</h2>{table(meas)}
<h2>チャンピオンの履歴</h2>{table(champs)}
<h2>実験</h2>{table(exps)}
<h2>台帳（上位）</h2>{table(ideas)}
<h2>台帳の内訳</h2>{table(st['ideas'])}
<h2>出来事</h2>{table(st['events'])}
"""
        tmp = os.path.join(ROOT, "loop_status.html.tmp")
        with open(tmp, "w") as f:
            f.write(page)
        os.replace(tmp, os.path.join(ROOT, "loop_status.html"))

    def status(self):
        out = {
            "mode": self.db.get("mode", "test"),
            "champion": promote.current_version() if not FAKE else "-",
            "ideas": self.db.q("SELECT status, COUNT(*) AS n FROM ideas GROUP BY status"),
            "experiments": self.db.q("SELECT id, node, result, elo, reason FROM experiments ORDER BY created DESC LIMIT 10"),
            "events": self.db.q("SELECT ts, kind, message FROM events ORDER BY id DESC LIMIT 15"),
            "llm_blocked": self.db.get("llm_blocked"),
            "projects": self.db.q("SELECT id, idea_id, state, stage, updated FROM projects ORDER BY id DESC LIMIT 5"),
        }
        return out


CPU_NODES = ("build", "fetch", "prepare", "prepare_eval", "smoke", "rebase_check", "stc", "mtc", "fg", "l0bench", "spsa", "finalize", "ltc", "prod", "sanitize", "promote", "diffcheck")
LLM_NODES = ("design", "implement", "record")


# ---------------------------------------------------------------------- 空回し用（B5）
def fake_summary(profile, over):
    games = int(over.get("games") or {"stc": 3000, "mtc": 2000, "fg": 400, "ltc_prod": 900, "prod_check": 6}.get(profile, 100))
    elo = random.gauss(1.0, 6.0)
    decision = None
    if profile in ("stc", "mtc", "fg") and over.get("sprt", "x") != "":
        decision = "H1" if elo > 4 else ("H0" if elo < 2 else None)
    return {"games": games, "elo": elo, "elo_low": elo - 5, "elo_high": elo + 5, "reasons": {"checkmate": games},
            "sprt": {"decision": decision} if decision is not None or profile in ("stc", "mtc", "fg") else None}


def fake_claude(node, prompt):
    time.sleep(0.01)
    if node in ("R1", "S"):
        n = random.randint(2, 6)
        return {"text": "```json\n" + json.dumps({"notes": [{"source_name": "stockfish" if node == "R1" else "self",
                "url": f"https://example.org/{random.random()}", "title": f"案{random.random():.4f}", "summary": "x",
                "claim": "+1", "evidence": "reported", "date": ""} for _ in range(n)]}) + "\n```", "session_id": "s"}
    if node == "R2":
        notes = json.loads(prompt.split("## メモ")[1].split("## 既存の題")[0])
        return {"text": "```json\n" + json.dumps({"ideas": [{"title": n["title"], "claim": "x", "source_name": n["source_name"],
                "source_url": n["url"], "evidence": "reported", "target": random.choice(["L1", "L2", "L3", "L3", "L4", "L5"]),
                "scale": "normal", "route": random.choice(["normal", "normal", "timepar", "fg"]), "applicability": "", "license": "GPL",
                "expected_elo": 2, "confidence": 0.3, "cost_hours": 6, "fingerprint": n["title"]} for n in notes]}) + "\n```",
                "session_id": "s"}
    if node == "design":
        kind = random.choice(["code", "options"])
        if '"route": "fg"' in prompt:
            return {"text": "```json\n" + json.dumps({"portable": True, "reason": "", "kind": "options", "tunables": [],
                    "options": {"BookMoves": "999"}, "files": [], "plan": "p", "risk": "",
                    "asset": random.choice([None, {"kind": "book", "url": assets.ASSET_ALLOW[0] + "x/y.7z", "license": "MIT"},
                                            {"kind": "book", "url": assets.ASSET_ALLOW[0] + "x/z.7z", "license": "MIT", "mode": "overlay"},
                                            {"kind": "book", "url": "https://example.org/x.zip", "license": "?"}])}) + "\n```",
                    "session_id": "s"}
        tunables = [{"name": "spsa_fake" if kind == "code" else "FV_SCALE", "default": 24, "min": 8, "max": 40}]
        return {"text": "```json\n" + json.dumps({"portable": random.random() > 0.15, "reason": "", "kind": kind,
                "tunables": tunables if "L2" in prompt or random.random() < 0.4 else [],
                "options": {"FV_SCALE": "25"} if kind == "options" else {}, "files": [], "plan": "p", "risk": ""}) + "\n```",
                "session_id": "s"}
    if node == "X2":
        return {"text": "```json\n" + json.dumps({"diagnosis": "偽", "evidence": [], "alternatives": []}) + "\n```", "session_id": "s"}
    if node == "X3":
        return {"text": "```json\n" + json.dumps(os.environ.get("SHOGI_FAKE_X3") and json.loads(os.environ["SHOGI_FAKE_X3"]) or
                {"type": "param", "changes": {"max_inflight": 3}, "reason": "偽", "expected_effect": "偽"}) + "\n```", "session_id": "s"}
    if node == "P1":
        return {"text": "```json\n" + json.dumps({"decision": "start", "reason": "偽", "days": 7}) + "\n```", "session_id": "s"}
    if node == "P2":
        return {"text": "```json\n" + json.dumps({"stages": [{"name": "a", "gensfen_positions": 2000000, "nodes": 100000, "lr": 0.0001, "max_epochs": 2},
                                                              {"name": "b", "gensfen_positions": 2000000, "nodes": 100000, "lr": 0.0001, "max_epochs": 2}],
                                                  "abort_after_failures": 2, "reason": "偽"}) + "\n```", "session_id": "s"}
    if node.startswith("review-"):
        return {"text": "```json\n" + json.dumps({"severity": "ok", "findings": [], "summary": "偽"}) + "\n```", "session_id": "s"}
    if node.startswith("arbiter-"):
        return {"text": "```json\n" + json.dumps({"verdict": "approve", "reason": "偽", "fixes": []}) + "\n```", "session_id": "s"}
    if node == "implement":
        return {"text": "```json\n{\"done\": true, \"summary\": \"ok\", \"files\": []}\n```", "session_id": "s"}
    return {"text": "```json\n{\"lesson\": \"偽の教訓\"}\n```", "session_id": "s"}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["run", "status", "seed-yardstick"])
    ap.add_argument("--summary", help="seed-yardstick: 物差しとして記録する match.py の結果JSON")
    ap.add_argument("--ticks", type=int, default=0, help="空回しの回数（0なら止めるまで）")
    ap.add_argument("--interval", type=float, default=5.0)
    args = ap.parse_args()
    if FAKE and not all(os.environ.get(k) for k in ("SHOGI_AUTOLOOP_DB", "SHOGI_AUTOLOOP_STATE", "SHOGI_AUTOLOOP_WORK")):
        # 既定の場所のまま空回しすると、本番の知見メモや作業フォルダに偽の結果が混ざる
        sys.exit("空回しは SHOGI_AUTOLOOP_DB / SHOGI_AUTOLOOP_STATE / SHOGI_AUTOLOOP_WORK を別の場所にして動かす")
    db = DB()
    loop = Loop(db)
    if args.cmd == "seed-yardstick":
        with open(args.summary) as f:
            s = json.load(f)
        loop.record_measurement("yardstick", "v1", "anchor-suisho5", s)
        db.set("yardstick_last", now())
        print(f"物差しの初回を記録: {s.get('games')}局 Elo {s.get('elo'):+.1f}")
        return
    if args.cmd == "status":
        print(json.dumps(loop.status(), ensure_ascii=False, indent=1, default=str))
        return
    db.event("start", "グラフ本体を起動")
    log("グラフ本体を起動")
    # 前回の途中で止まった「_running」のノードは、もう一度やり直す（各ノードは二重に実行しても壊れない）
    for r in db.q("SELECT id, node FROM experiments WHERE node LIKE '%_running'"):
        db.update_experiment(r["id"], node=r["node"].removesuffix("_running"))
    n = 0
    while True:
        state = loop.tick()
        if state == "stop":
            db.event("stop", "STOPファイルなどで停止")
            log("停止します")
            break
        if state == "restart":
            db.event("restart", "予約再起動: 新しいコードに入れ替える")
            log("予約再起動します")
            sys.exit(RESTART_EXIT)
        n += 1
        if args.ticks and n >= args.ticks:
            break
        time.sleep(args.interval)


if __name__ == "__main__":
    main()
