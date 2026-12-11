#!/usr/bin/env python3
"""5b SPSA: 探索の定数を自己対局で調整する（PLAN.md Phase 7）。

同じ実行ファイルの2つのエンジンに、定数を +cΔ と -cΔ だけずらした値を渡して2局1組で指し、
勝った側の方向へ定数を動かす。USIオプションとして見えている整数の定数だけを扱う
（探索コードの定数は TUNE() でオプションにしておく）。

ここで出した値は採用の根拠にしない。値を固定したあと、5 の SPRT で強くなったかを判定する。
係数の決め方は fishtest と同じ（c_end=範囲の1/20、r_end=0.002、γ=0.101、α=0.602、A=組数の1/10）。

  .venv/bin/python tools/spsa.py --engine work/e0012/cand --params params.json --pairs 6000 --summary spsa.json

params.json: [{"name": "spsa_x", "default": 100, "min": 0, "max": 200}, ...]
途中経過を --summary に書いておき、同じ指定で起動し直すと続きから再開する。
終了コード: 0=完了 / 3=オプションが無い / 4=反則・異常が多い
"""

import argparse
import json
import os
import random
import sys
import threading
import time
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from match import Engine, EngineError, core_groups, load_profile, play_game, resolve_engine  # noqa: E402

GAMMA = 0.101
ALPHA = 0.602
R_END = 0.002
MAX_ERRORS = 3


class Spsa:
    """定数の現在値と更新。複数のスレッドから呼ぶので、値の読み書きはロックの中で行う。"""

    def __init__(self, params, pairs, rng, resume=None):
        self.params = params
        self.pairs = pairs
        self.rng = rng
        self.lock = threading.Lock()
        self.theta = {p["name"]: float(p["default"]) for p in params}
        self.k = 0
        self.history = []
        if resume:
            self.theta = {k: float(v) for k, v in resume["theta"].items()}
            self.k = resume["pairs_done"]
            self.history = resume.get("history", [])
        self.A = 0.1 * pairs
        self.c_end = {p["name"]: max(1.0, (p["max"] - p["min"]) / 20) for p in params}

    def c(self, name, k):
        return self.c_end[name] * self.pairs ** GAMMA / (k + 1) ** GAMMA

    def r(self, name, k):
        a_end = R_END * self.c_end[name] ** 2
        a = a_end * (self.A + self.pairs) ** ALPHA
        return a / (self.A + k + 1) ** ALPHA / self.c(name, k) ** 2

    def clip(self, p, value):
        return min(max(value, p["min"]), p["max"])

    def perturb(self):
        """次の組の Δ と、両エンジンに渡す整数の値を返す。"""
        with self.lock:
            k = self.k
            delta = {p["name"]: self.rng.choice((-1, 1)) for p in self.params}
            plus, minus = {}, {}
            for p in self.params:
                n = p["name"]
                step = self.c(n, k) * delta[n]
                plus[n] = int(round(self.clip(p, self.theta[n] + step)))
                minus[n] = int(round(self.clip(p, self.theta[n] - step)))
            return k, delta, plus, minus

    def update(self, k, delta, result):
        """result: + 側から見た (勝ち - 負け)。-2〜+2。"""
        with self.lock:
            for p in self.params:
                n = p["name"]
                self.theta[n] = self.clip(p, self.theta[n] + self.r(n, k) * self.c(n, k) * result * delta[n])
            self.k += 1
            return self.k

    def values(self):
        with self.lock:
            return {p["name"]: int(round(self.theta[p["name"]])) for p in self.params}


def validate(params):
    if not params:
        raise SystemExit("--params が空")
    for p in params:
        if not (isinstance(p.get("default"), int) and isinstance(p.get("min"), int) and isinstance(p.get("max"), int)):
            raise SystemExit(f"default/min/max は整数: {p}")
        if not p["min"] <= p["default"] <= p["max"] or p["min"] == p["max"]:
            raise SystemExit(f"範囲がおかしい: {p}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--profile", default="stc", help="config/match_profiles.json の条件名（1手の秒読みの条件）")
    ap.add_argument("--engine", required=True, help="候補のフォルダ（実行ファイル・eval・options.json）")
    ap.add_argument("--params", required=True)
    ap.add_argument("--pairs", type=int, required=True, help="組数（1組2局）")
    ap.add_argument("--concurrency", type=int, default=None)
    ap.add_argument("--positions", default=os.path.join(os.path.dirname(__file__), "..", "positions", "start_sfens_ply24.txt"))
    ap.add_argument("--maxply", type=int, default=320)
    ap.add_argument("--seed", type=int, default=None)
    ap.add_argument("--summary", required=True)
    args = ap.parse_args()

    profile = load_profile(args.profile)
    with open(args.params) as f:
        params = json.load(f)
    validate(params)
    path, champ_opts = resolve_engine(args.engine)
    base_opts = {**profile.get("options", {}), **champ_opts}
    threads = int(base_opts.get("Threads", 1))
    concurrency = args.concurrency or profile.get("concurrency", 20)
    groups = core_groups(threads)
    if not groups:
        raise SystemExit("コアの組が作れない")
    play = types.SimpleNamespace(tc=profile.get("tc"), clock=profile.get("clock", "exact"), nodes=0,
                                 byoyomi=profile.get("byoyomi", 100), maxply=args.maxply)

    resume = None
    if os.path.exists(args.summary):
        with open(args.summary) as f:
            resume = json.load(f)
        if resume.get("done") or resume.get("pairs") != args.pairs or sorted(resume["theta"]) != sorted(p["name"] for p in params):
            resume = None
    rng = random.Random(args.seed)
    spsa = Spsa(params, args.pairs, rng, resume)
    with open(args.positions) as f:
        positions = [line.strip().removeprefix("sfen ").strip() for line in f if line.strip()]

    stats = {"w": 0, "l": 0, "d": 0, "errors": 0, "illegal": 0}
    if resume:
        stats.update(resume.get("stats", {}))
    lock = threading.Lock()
    stop = threading.Event()
    fatal = []
    started = time.time()

    def write_summary(done=False):
        tmp = args.summary + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"pairs": args.pairs, "pairs_done": spsa.k, "done": done, "theta": spsa.theta, "values": spsa.values(),
                       "defaults": {p["name"]: p["default"] for p in params}, "stats": stats, "history": spsa.history,
                       "seconds": round(time.time() - started)}, f, ensure_ascii=False, indent=1)
        os.replace(tmp, args.summary)

    def start_engines(cpus):
        names = {p["name"]: p["default"] for p in params}
        opts = {**base_opts, **{k: str(v) for k, v in names.items()}}
        return Engine(path, opts, "plus", cpus), Engine(path, opts, "minus", cpus)

    def worker(cpus):
        engines = None
        try:
            while not stop.is_set():
                if spsa.k >= args.pairs:
                    return
                if engines is None:
                    engines = start_engines(cpus)
                plus_e, minus_e = engines
                k, delta, plus, minus = spsa.perturb()
                for e, vals in ((plus_e, plus), (minus_e, minus)):
                    for name, v in vals.items():
                        e.send(f"setoption name {name} value {v}")
                sfen = rng.choice(positions)
                result = 0
                broken = False
                for plus_black in (True, False):
                    black, white = (plus_e, minus_e) if plus_black else (minus_e, plus_e)
                    winner, reason, _, _ = play_game(black, white, sfen, play)
                    plus_side = "b" if plus_black else "w"
                    with lock:
                        if winner is None:
                            stats["d"] += 1
                        elif winner == plus_side:
                            stats["w"] += 1
                            result += 1
                        else:
                            stats["l"] += 1
                            result -= 1
                        if reason.startswith("illegal"):
                            stats["illegal"] += 1
                        if reason.startswith(("error", "time_loss")):
                            stats["errors"] += 1
                            broken = True
                        if stats["illegal"] or stats["errors"] > MAX_ERRORS:
                            fatal.append(reason)
                            stop.set()
                    for e, side in ((plus_e, plus_side), (minus_e, "w" if plus_black else "b")):
                        e.gameover("draw" if winner is None else ("win" if winner == side else "lose"))
                    if broken:
                        break
                if broken:
                    # 例外で終わった局のあとはエンジンの状態が分からないので起動し直す。この組は更新に使わない
                    plus_e.quit()
                    minus_e.quit()
                    engines = None
                    continue
                done = spsa.update(k, delta, result)
                if done % 100 == 0 or done == args.pairs:
                    with lock:
                        if done % max(1, args.pairs // 20) == 0:
                            spsa.history.append({"pairs": done, "values": spsa.values()})
                        write_summary()
                    print(f"[{done}/{args.pairs}] {spsa.values()} +{stats['w']} -{stats['l']} ={stats['d']}", flush=True)
        except EngineError as e:
            with lock:
                fatal.append(str(e))
                stop.set()
        finally:
            if engines:
                for e in engines:
                    e.quit()

    # 先に1回起動して、定数がオプションとして見えているか確かめる（見えていなければ調整できない）
    try:
        for e in start_engines(groups[0][1]):
            e.quit()
    except EngineError as e:
        print(f"エンジンにオプションが無い: {e}", file=sys.stderr)
        return 3

    threads_list = [threading.Thread(target=worker, args=(groups[i % len(groups)][1],)) for i in range(concurrency)]
    for t in threads_list:
        t.start()
    for t in threads_list:
        t.join()
    if fatal:
        write_summary()
        print(f"止めました: {fatal[:3]}", file=sys.stderr)
        return 4
    write_summary(done=True)
    print(f"最終 {spsa.values()}（初期値 { {p['name']: p['default'] for p in params} }）")
    print(f"所要時間: {round(time.time() - started)}秒")
    return 0


if __name__ == "__main__":
    sys.exit(main())
