#!/usr/bin/env python3
"""USIエンジン同士の自己対局で強さの差(Elo)を測る。

互角局面集から開始局面を選び、同じ局面で先後を入れ替えた2局を1組として対局させる。

持ち時間は秒読み(--byoyomi)、フィッシャー(--tc 300+10)、ノード数(--nodes)から選ぶ。
--sprt を付けると、結論が出た時点で打ち切る(2局1組のペンタノミアルで判定)。
--profile で config/match_profiles.json の条件(stc / ltc_prod / prod_check)をまとめて使える。

例:
  .venv/bin/python tools/match.py \
      --engine1 YaneuraOu/bin/YaneuraOu-NNUE --opt1 FV_SCALE=24 \
      --engine2 YaneuraOu/bin/YaneuraOu-NNUE --opt2 FV_SCALE=16 \
      --games 200 --byoyomi 200 --concurrency 16

  # 本番相当SPRT(フィッシャー30秒+1秒・4スレッド)。結果をJSONにも書く
  .venv/bin/python tools/match.py --profile ltc_prod \
      --engine1 work/exp001/bin/YaneuraOu-NNUE --name1 exp001 \
      --engine2 YaneuraOu/bin/YaneuraOu-NNUE --name2 champion --summary work/exp001/ltc.json
"""

import argparse
import datetime
import json
import math
import os
import queue
import random
import signal
import subprocess
import sys
import threading
import time

import shogi

# 短い持ち時間で正しく対局させるための既定値。エンジンが持っているオプションだけ送る。
DEFAULT_OPTIONS = {
    "USI_Ponder": "false",
    "USI_Hash": "256",
    "Threads": "1",
    "NetworkDelay": "0",
    "NetworkDelay2": "0",
    "MinimumThinkingTime": "1",
    "RoundUpToFullSecond": "false",
    "USI_OwnBook": "false",
    "BookFile": "no_book",
    "MaxMovesToDraw": "0",
    "ResignValue": "99999",
}


class EngineError(Exception):
    pass


class Engine:
    def __init__(self, path, options, name, cpus=None):
        self.path = os.path.abspath(path)
        self.name = name
        self.proc = subprocess.Popen(
            [self.path],
            cwd=os.path.dirname(self.path),  # eval/ や book/ をエンジンの場所から読む
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
            start_new_session=True,  # 終了時にプロセスグループごと止められるように
        )
        if cpus:
            # 探索スレッドは後から作られるので、起動直後に固定すれば全スレッドに引き継がれる
            os.sched_setaffinity(self.proc.pid, cpus)
        self.lines = queue.Queue()
        threading.Thread(target=self._reader, daemon=True).start()

        self.send("usi")
        available = set()
        for line in self._until("usiok", 30):
            if line.startswith("option name "):
                available.add(line.split()[2])
        merged = {**DEFAULT_OPTIONS, **options}
        for key, value in merged.items():
            if key in available:
                self.send(f"setoption name {key} value {value}")
            elif key in options:
                raise EngineError(f"{name}: unknown option {key}")
        self.send("isready")
        self._until("readyok", 120)

    def _reader(self):
        for line in self.proc.stdout:
            self.lines.put(line.rstrip("\n"))
        self.lines.put(None)

    def _until(self, token, timeout):
        """tokenで始まる行が来るまで読み、それまでの行を返す。"""
        deadline = time.time() + timeout
        got = []
        while True:
            remain = deadline - time.time()
            if remain <= 0:
                raise EngineError(f"{self.name}: timeout waiting for {token}")
            try:
                line = self.lines.get(timeout=remain)
            except queue.Empty:
                raise EngineError(f"{self.name}: timeout waiting for {token}")
            if line is None:
                raise EngineError(f"{self.name}: process exited")
            got.append(line)
            if line.startswith(token):
                return got

    def send(self, cmd):
        try:
            self.proc.stdin.write(cmd + "\n")
            self.proc.stdin.flush()
        except (BrokenPipeError, OSError):
            raise EngineError(f"{self.name}: process exited")

    def new_game(self):
        self.send("isready")
        self._until("readyok", 60)
        self.send("usinewgame")

    def go(self, sfen, moves, go_cmd, timeout):
        pos = f"position sfen {sfen}"
        if moves:
            pos += " moves " + " ".join(moves)
        self.send(pos)
        self.send(go_cmd)
        lines = self._until("bestmove", timeout)
        score = None
        for line in reversed(lines):
            if line.startswith("info") and " score " in line:
                t = line.split()
                i = t.index("score")
                score = f"{t[i + 1]} {t[i + 2]}"
                break
        return lines[-1].split()[1], score

    def gameover(self, result):
        try:
            self.send(f"gameover {result}")
        except EngineError:
            pass

    def quit(self):
        try:
            self.send("quit")
            self.proc.wait(timeout=5)
        except Exception:
            try:
                os.killpg(self.proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


def repetition_result(history, in_check):
    """4回目の同一局面になったときの結果。連続王手の千日手は王手をかけ続けた側の負け。

    history[k], in_check[k] は k 手指した後の局面とその手番側が王手されているか。
    戻り値: 'draw' / 'last_mover_loses' / 'other_loses'
    """
    n = len(history) - 1
    first = history.index(history[n])
    if all(in_check[k] for k in range(n, first, -2)):
        return "last_mover_loses"
    if all(in_check[k] for k in range(n - 1, first, -2)):
        return "other_loses"
    return "draw"


def parse_tc(text):
    """'300+10' → (300000, 10000) ミリ秒。"""
    base, _, inc = text.partition("+")
    return int(float(base) * 1000), int(float(inc or 0) * 1000)


def play_game(black, white, sfen, args):
    """1局指す。戻り値: (winner 'b'/'w'/None, 理由, 指し手リスト, 1手ごとの消費時間ms)"""
    board = shogi.Board(sfen)
    # 開始局面の手番が後手なら white が先に指す。black/white は「開始局面での先手/後手」。
    engines = {shogi.BLACK: black, shogi.WHITE: white}
    for e in (black, white):
        e.new_game()

    # フィッシャーのときだけ残り時間を管理する。
    # clock=exact はミリ秒単位、clock=csa はFloodgateと同じく1秒未満を切り捨てて数える。
    remain = None
    if args.tc:
        base, inc = parse_tc(args.tc)
        remain = {shogi.BLACK: base, shogi.WHITE: base}

    moves = []
    used = []
    history = [board.zobrist_hash()]
    in_check = [board.is_check()]
    color_name = {shogi.BLACK: "b", shogi.WHITE: "w"}

    while True:
        side = board.turn
        other = color_name[side ^ 1]
        engine = engines[side]
        if args.nodes:
            go_cmd, timeout = f"go nodes {args.nodes}", 600
        elif remain is not None:
            go_cmd = f"go btime {remain[shogi.BLACK]} wtime {remain[shogi.WHITE]} binc {inc} winc {inc}"
            timeout = (remain[side] + inc) / 1000 + 10
        else:
            go_cmd = f"go btime 0 wtime 0 byoyomi {args.byoyomi}"
            timeout = args.byoyomi / 1000 + 10
        t0 = time.monotonic()
        try:
            move, _ = engine.go(sfen, moves, go_cmd, timeout)
        except EngineError as e:
            if remain is not None and "timeout" in str(e):
                return other, "time_loss(no_reply)", moves, used
            return other, f"error({e})", moves, used
        elapsed = int((time.monotonic() - t0) * 1000)
        if remain is not None:
            spent = elapsed if args.clock == "exact" else elapsed // 1000 * 1000
            if spent > remain[side]:
                used.append(elapsed)
                return other, f"time_loss({elapsed}ms/{remain[side]}ms)", moves, used
            remain[side] += inc - spent
        used.append(elapsed)

        if move == "resign":
            return other, "resign", moves, used
        if move == "win":
            return color_name[side], "declare_win", moves, used

        try:
            usi_move = shogi.Move.from_usi(move)
        except ValueError:
            return other, f"illegal({move})", moves, used
        if usi_move not in board.legal_moves:
            return other, f"illegal({move})", moves, used

        board.push(usi_move)
        moves.append(move)
        history.append(board.zobrist_hash())
        in_check.append(board.is_check())

        if board.is_checkmate():
            return color_name[side], "checkmate", moves, used
        if history.count(history[-1]) >= 4:
            r = repetition_result(history, in_check)
            if r == "draw":
                return None, "repetition", moves, used
            loser = side if r == "last_mover_loses" else side ^ 1
            return color_name[loser ^ 1], "perpetual_check", moves, used
        if len(moves) >= args.maxply:
            return None, "maxply", moves, used


def elo_stats(w, l, d):
    n = w + l + d
    if n == 0:
        return None
    s = (w + d / 2) / n
    var = (w * (1 - s) ** 2 + l * (0 - s) ** 2 + d * (0.5 - s) ** 2) / n
    se = math.sqrt(var / n)

    elo = to_elo(s)
    lo, hi = to_elo(s - 1.96 * se), to_elo(s + 1.96 * se)
    los = 0.5 * (1 + math.erf((w - l) / math.sqrt(2 * (w + l)))) if w + l else 0.5
    return s, elo, lo, hi, los


def to_elo(x):
    x = min(max(x, 1e-6), 1 - 1e-6)
    return -400 * math.log10(1 / x - 1)


def penta_stats(penta):
    """2局1組の得点(0, 0.25, 0.5, 0.75, 1)の度数からElo推定。戻り値: (Elo, 95%下限, 上限, 1組あたりの平均と分散)"""
    n = sum(penta)
    if n == 0:
        return None
    scores = [0, 0.25, 0.5, 0.75, 1]
    mu = sum(p * s for p, s in zip(penta, scores)) / n
    var = sum(p * (s - mu) ** 2 for p, s in zip(penta, scores)) / n
    se = math.sqrt(var / n)
    return to_elo(mu), to_elo(mu - 1.96 * se), to_elo(mu + 1.96 * se), mu, var


def sprt_llr(penta, elo0, elo1):
    """ペンタノミアルのSPRTの対数尤度比(正規近似。fishtestやcutechessと同じ考え方)。"""
    st = penta_stats(penta)
    if st is None:
        return 0.0
    _, _, _, mu, var = st
    n = sum(penta)
    if var <= 0:
        var = 1e-3  # 全組が同じ得点のときの0割りよけ
    s0 = 1 / (1 + 10 ** (-elo0 / 400))
    s1 = 1 / (1 + 10 ** (-elo1 / 400))
    return n * (s1 - s0) * (2 * mu - s0 - s1) / (2 * var)


def load_profile(name):
    path = os.path.join(os.path.dirname(__file__), "..", "config", "match_profiles.json")
    with open(path) as f:
        profiles = json.load(f)
    if name not in profiles:
        raise SystemExit(f"プロファイル {name} がありません: {', '.join(k for k in profiles if not k.startswith('_'))}")
    return {k: v for k, v in profiles[name].items() if not k.startswith("_")}


def cpu_classes():
    """最大クロックの同じCPUをまとめる。GB10では大コア(3.9GHz)10個と小コア(2.8GHz)10個に分かれる。速い順に返す。"""
    groups = {}
    for cpu in sorted(os.sched_getaffinity(0)):
        try:
            with open(f"/sys/devices/system/cpu/cpu{cpu}/cpufreq/cpuinfo_max_freq") as f:
                freq = int(f.read())
        except OSError:
            freq = 0
        groups.setdefault(freq, []).append(cpu)
    names = ["big", "little"] + [f"class{i}" for i in range(2, 10)]
    return [(names[i], cpus) for i, (_, cpus) in enumerate(sorted(groups.items(), reverse=True))]


def core_groups(threads):
    """1局ぶん(両エンジン共用)のコアの組を作る。組の中は同じ種類のコアだけ。戻り値: [(種類, [cpu,...]), ...]"""
    out = []
    for name, cpus in cpu_classes():
        for i in range(0, len(cpus) - threads + 1, threads):
            out.append((name, cpus[i:i + threads]))
    # 大小のコアが交互に割り当たるよう並べ替える
    by = {}
    for g in out:
        by.setdefault(g[0], []).append(g)
    mixed = []
    while any(by.values()):
        for name in list(by):
            if by[name]:
                mixed.append(by[name].pop(0))
    return mixed


def resolve_engine(path):
    """チャンピオンのフォルダ(champion/v1 など)なら、中の実行ファイルと options.json を返す。"""
    if not os.path.isdir(path):
        return path, {}
    exe = os.path.join(path, "YaneuraOu-NNUE")
    opts = {}
    if os.path.exists(os.path.join(path, "options.json")):
        with open(os.path.join(path, "options.json")) as f:
            opts = json.load(f)
    return exe, opts


def parse_opts(items):
    opts = {}
    for item in items or []:
        k, _, v = item.partition("=")
        opts[k] = v
    return opts


def main():
    # --profile を先に読み、その値を既定値にしてから残りを解釈する(コマンドラインが優先)
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--profile")
    profile_name = pre.parse_known_args()[0].profile
    profile = load_profile(profile_name) if profile_name else {}

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--profile", help="config/match_profiles.json の条件名(stc / ltc_prod / prod_check)")
    ap.add_argument("--engine1", required=True)
    ap.add_argument("--engine2", required=True)
    ap.add_argument("--opt1", action="append", help="engine1のUSIオプション NAME=VALUE (複数可)")
    ap.add_argument("--opt2", action="append", help="engine2のUSIオプション NAME=VALUE (複数可)")
    ap.add_argument("--name1", default="engine1")
    ap.add_argument("--name2", default="engine2")
    ap.add_argument("--games", type=int, default=100, help="対局数(偶数に切り上げ)。--sprt のときは上限")
    ap.add_argument("--byoyomi", type=int, default=200, help="1手の秒読み(ミリ秒)")
    ap.add_argument("--tc", default=None, help="フィッシャーの持ち時間 '持ち時間秒+加算秒' (例 300+10)。指定時は秒読みより優先")
    ap.add_argument("--clock", choices=["exact", "csa"], default="exact",
                    help="フィッシャーの時計。csa はFloodgateと同じく1秒未満を切り捨てて数える")
    ap.add_argument("--nodes", type=int, default=0, help="指定時は1手のノード数で対局")
    ap.add_argument("--sprt", default=None, help="'elo0,elo1,alpha,beta' (例 0,5,0.05,0.05)。結論が出たら打ち切る")
    ap.add_argument("--sprt-screen", default=None,
                    help="二段判定の粗い基準 'elo0,elo1,alpha,beta' (例 -3,7,0.05,0.05)。--sprt と一緒に使い、"
                         "こちらがH0になったら見込みなしとして打ち切る(H1になっても打ち切らず --sprt の結論まで続ける)")
    ap.add_argument("--sprt-min-games", type=int, default=100,
                    help="SPRTの判定を始める最小局数。少数の組では分散が小さく見積もられ、LLRが暴れるため")
    ap.add_argument("--concurrency", type=int, default=os.cpu_count() // 2)
    ap.add_argument("--pin", choices=["auto", "none"], default="auto",
                    help="auto: 1局の両エンジンを同じ種類のコアの組に固定する(大小のコアの速さの差で結果がぶれないように)")
    ap.add_argument("--positions", default=os.path.join(os.path.dirname(__file__), "..", "positions", "start_sfens_ply24.txt"))
    ap.add_argument("--maxply", type=int, default=320, help="開始局面からこの手数で引き分け")
    ap.add_argument("--seed", type=int, default=None)
    ap.add_argument("--out", default=None, help="棋譜の出力先(JSONL)。既定は matches/ 以下")
    ap.add_argument("--summary", default=None, help="結果のまとめをJSONで書き出す先")
    profile_options = profile.pop("options", {})
    ap.set_defaults(**profile)
    args = ap.parse_args()

    sprt = None
    if args.sprt:
        elo0, elo1, alpha, beta = (float(x) for x in args.sprt.split(","))
        sprt = {"elo0": elo0, "elo1": elo1, "alpha": alpha, "beta": beta,
                "lower": math.log(beta / (1 - alpha)), "upper": math.log((1 - beta) / alpha)}
    screen = None
    if sprt and args.sprt_screen:
        elo0, elo1, alpha, beta = (float(x) for x in args.sprt_screen.split(","))
        screen = {"elo0": elo0, "elo1": elo1, "alpha": alpha, "beta": beta,
                  "lower": math.log(beta / (1 - alpha)), "upper": math.log((1 - beta) / alpha)}

    with open(args.positions) as f:
        positions = [line.strip().removeprefix("sfen ").strip() for line in f if line.strip()]
    rng = random.Random(args.seed)
    pairs = (args.games + 1) // 2
    openings = rng.sample(positions, pairs)

    if args.out is None:
        os.makedirs("matches", exist_ok=True)
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        args.out = os.path.join("matches", f"{stamp}_{args.name1}_vs_{args.name2}.jsonl")

    # プロファイルの共通オプション → チャンピオンの options.json → エンジンごとの --opt の順に上書き
    path1, champ1 = resolve_engine(args.engine1)
    path2, champ2 = resolve_engine(args.engine2)
    opts1 = {**profile_options, **champ1, **parse_opts(args.opt1)}
    opts2 = {**profile_options, **champ2, **parse_opts(args.opt2)}
    jobs = queue.Queue()
    for i, sfen in enumerate(openings):
        jobs.put((i, sfen))  # 先後を入れ替えた2局を同じワーカー(同じコアの組)で指す
    total = pairs * 2

    groups = [(None, None)]
    if args.pin == "auto":
        threads = max(int(opts1.get("Threads", DEFAULT_OPTIONS["Threads"])), int(opts2.get("Threads", DEFAULT_OPTIONS["Threads"])))
        groups = core_groups(threads)
        if args.concurrency > len(groups):
            print(f"注意: {threads}スレッドのコアの組は{len(groups)}個なので、同時対局数を{args.concurrency}から{len(groups)}に減らします",
                  file=sys.stderr, flush=True)
            args.concurrency = len(groups)

    lock = threading.Lock()
    stop = threading.Event()
    stats = {"w": 0, "l": 0, "d": 0, "reasons": {}, "done": 0,
             "penta": [0, 0, 0, 0, 0],  # 1組(2局)でのengine1の得点 0, 0.5, 1, 1.5, 2 の度数
             "pending": {}, "llr": 0.0, "decision": None, "screen_llr": 0.0, "screened": False,
             "time_losses": {"engine1": 0, "engine2": 0},
             "by_class": {}}  # コアの種類ごとの engine1 の [勝, 負, 分]
    out = open(args.out, "w")
    started = time.time()

    def summary():
        r = elo_stats(stats["w"], stats["l"], stats["d"])
        p = penta_stats(stats["penta"])
        return {
            "engine1": args.name1, "engine2": args.name2, "profile": args.profile,
            "tc": args.tc, "byoyomi": None if args.tc or args.nodes else args.byoyomi, "nodes": args.nodes or None,
            "clock": args.clock if args.tc else None, "options1": opts1, "options2": opts2,
            "games": stats["done"], "wins": stats["w"], "losses": stats["l"], "draws": stats["d"],
            "score": r[0] if r else None,
            "elo": p[0] if p else None, "elo_low": p[1] if p else None, "elo_high": p[2] if p else None,
            "penta": stats["penta"], "reasons": stats["reasons"], "by_class": stats["by_class"],
            "time_losses": stats["time_losses"],
            "sprt": None if not sprt else {**sprt, "llr": stats["llr"], "decision": stats["decision"],
                                           "screen": None if not screen else {**screen, "llr": stats["screen_llr"]},
                                           "screened": stats["screened"]},
            "seconds": round(time.time() - started), "record": args.out,
        }

    def report(final=False):
        r = elo_stats(stats["w"], stats["l"], stats["d"])
        if not r:
            return
        s = r[0]
        p = penta_stats(stats["penta"])
        prefix = "最終" if final else f"[{stats['done']}/{total}]"
        line = f"{prefix} {args.name1} vs {args.name2}: +{stats['w']} -{stats['l']} ={stats['d']}  勝率 {s:.3f}"
        if p:
            line += f"  Elo {p[0]:+.1f} (95%: {p[1]:+.1f} 〜 {p[2]:+.1f})"
        if sprt:
            line += f"  LLR {stats['llr']:+.2f} [{sprt['lower']:.2f}, {sprt['upper']:.2f}]"
        if screen:
            line += f"  粗LLR {stats['screen_llr']:+.2f}"
        print(line, flush=True)

    def record(idx, sfen, e1_black, cls, winner, reason, moves, used):
        """1局の結果を集計する。打ち切り後に終わった局なら False を返す。"""
        e1_side = "b" if e1_black else "w"
        result = "draw" if winner is None else ("win" if winner == e1_side else "lose")
        with lock:
            if stop.is_set():
                return False  # 打ち切り後に終わった局は数えない
            key = reason.split("(")[0]
            stats[{"win": "w", "lose": "l", "draw": "d"}[result]] += 1
            stats["reasons"][key] = stats["reasons"].get(key, 0) + 1
            stats["done"] += 1
            if key == "time_loss":
                stats["time_losses"]["engine1" if result == "lose" else "engine2"] += 1
            if cls:
                c = stats["by_class"].setdefault(cls, [0, 0, 0])
                c[{"win": 0, "lose": 1, "draw": 2}[result]] += 1
            score = {"win": 2, "draw": 1, "lose": 0}[result]  # 半点を整数で数える
            if idx in stats["pending"]:
                stats["penta"][stats["pending"].pop(idx) + score] += 1
                if sprt:
                    stats["llr"] = sprt_llr(stats["penta"], sprt["elo0"], sprt["elo1"])
                    if screen:
                        stats["screen_llr"] = sprt_llr(stats["penta"], screen["elo0"], screen["elo1"])
                    if 2 * sum(stats["penta"]) < args.sprt_min_games:
                        pass
                    elif stats["llr"] >= sprt["upper"]:
                        stats["decision"] = "H1"
                    elif stats["llr"] <= sprt["lower"]:
                        stats["decision"] = "H0"
                    elif screen and stats["screen_llr"] <= screen["lower"]:
                        stats["decision"] = "H0"   # 粗い基準で見込みなし。本来の基準の結論を待たずに打ち切る
                        stats["screened"] = True
                    if stats["decision"]:
                        stop.set()
            else:
                stats["pending"][idx] = score
            rec_extra = {"load": os.getloadavg()} if key == "time_loss" else {}  # 原因を追えるように負荷を残す
            out.write(json.dumps({
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), **rec_extra,
                "opening": idx, "sfen": sfen,
                "black": args.name1 if e1_black else args.name2,
                "white": args.name2 if e1_black else args.name1,
                "winner": winner, "reason": reason, "result_for_engine1": result,
                "cores": cls, "moves": moves, "time_ms": used,
            }, ensure_ascii=False) + "\n")
            out.flush()
            if reason.startswith(("error", "illegal", "time_loss")):
                print(f"warning: game {idx} {reason}", file=sys.stderr, flush=True)
            if stats["done"] % 10 == 0 or stop.is_set():
                report()
        return True

    def worker(cls, cpus):
        e1 = Engine(path1, opts1, args.name1, cpus)
        e2 = Engine(path2, opts2, args.name2, cpus)
        try:
            while not stop.is_set():
                try:
                    idx, sfen = jobs.get_nowait()
                except queue.Empty:
                    return
                for e1_black in (True, False):  # engine1 が開始局面の先手側 → 後手側
                    black, white = (e1, e2) if e1_black else (e2, e1)
                    winner, reason, moves, used = play_game(black, white, sfen, args)
                    e1_side = "b" if e1_black else "w"
                    for e, side in ((e1, e1_side), (e2, "w" if e1_black else "b")):
                        e.gameover("draw" if winner is None else ("win" if winner == side else "lose"))
                    if not record(idx, sfen, e1_black, cls, winner, reason, moves, used):
                        return
                    # 例外で終わった局のあとはエンジンの状態が分からないので起動し直す
                    if reason.startswith(("error", "time_loss")):
                        e1.quit()
                        e2.quit()
                        e1 = Engine(path1, opts1, args.name1, cpus)
                        e2 = Engine(path2, opts2, args.name2, cpus)
        finally:
            e1.quit()
            e2.quit()

    n = min(args.concurrency, pairs)
    threads = [threading.Thread(target=worker, args=groups[i % len(groups)]) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    out.close()

    report(final=True)
    if sprt:
        verdict = {"H1": "H1を採択(強い)", "H0": "H0を採択(差なし・弱い)", None: "上限局数まで結論なし"}[stats["decision"]]
        if stats["screened"]:
            verdict += f"（粗い基準 [{screen['elo0']:g}, {screen['elo1']:g}] で打ち切り）"
        print(f"SPRT [{sprt['elo0']:g}, {sprt['elo1']:g}]: {verdict}")
    print(f"終局理由: {stats['reasons']}")
    if stats["by_class"]:
        parts = []
        for cls, (w, l, d) in sorted(stats["by_class"].items()):
            r = elo_stats(w, l, d)
            parts.append(f"{cls} +{w} -{l} ={d}" + (f" Elo {r[1]:+.1f}" if r else ""))
        print("コアの種類別: " + " / ".join(parts))
    print(f"所要時間: {time.time() - started:.0f}秒  棋譜: {args.out}")
    if args.summary:
        os.makedirs(os.path.dirname(os.path.abspath(args.summary)), exist_ok=True)
        with open(args.summary, "w") as f:
            json.dump(summary(), f, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    main()
