#!/usr/bin/env python3
"""候補のエンジンが定跡を本当に読めて、定跡の手を即座に返すかを確かめる（PLAN.md Phase 7「大きい施策を自動で流す」）。

やねうら王は、定跡ファイルが読めなくても「info string Error!」を出すだけで対局を続ける。
そのまま検定に進むと、定跡なしどうしの対局を十数時間回して「効果なし」と誤って記録するので、先にここで確かめる。

  .venv/bin/python tools/book_probe.py --engine work/e0001/cand --summary probe.json
  .venv/bin/python tools/book_probe.py --engine work/e0001/cand --summary probe.json --probes probes.json
終了コード: 0=合格、3=定跡が使われていない・読み込みが遅い・エラーが出た

--probes を渡さないときは、初期局面と▲7六歩のあとの2局面で確かめる（今までと同じ）。
--probes には、確かめる局面をグラフ本体が決めて渡す（序盤の局面を持たない定跡を、別の定跡に重ねて使うときのため）:
  {"probes": [{"name": "表示名", "position": "position sfen ...", "moves": ["定跡に入っている手", ...], "sample": false}, ...],
   "sample_pass": 0.6}
- sample が false の局面は、全部で定跡の手が即座に返ること
- sample が true の局面（定跡ファイルから抜いた局面）は、sample_pass の割合以上で定跡の手が即座に返ること
- moves があれば、返った手がその中にあることも確かめる
"""

import argparse
import json
import os
import queue
import subprocess
import sys
import threading
import time

READY_LIMIT = 30.0     # isready までの秒数の上限（対局クライアントの待ち時間より十分短く）
MOVE_LIMIT = 1.5       # 定跡の手が返るまでの秒数の上限
# 初期局面（先手番）と、▲7六歩のあと（後手番）。Floodgateは必ず初期局面から始まる
PROBES = (("先手番・初期局面", "position startpos"), ("後手番・▲7六歩のあと", "position startpos moves 7g7f"))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--engine", required=True, help="候補のフォルダ（YaneuraOu-NNUE と options.json）")
    ap.add_argument("--summary", required=True)
    ap.add_argument("--probes", help="確かめる局面のJSON（省くと初期局面と▲7六歩のあと）")
    args = ap.parse_args()
    probes, sample_pass = [{"name": n, "position": p} for n, p in PROBES], 1.0
    if args.probes:
        with open(args.probes) as f:
            spec = json.load(f)
        probes, sample_pass = spec["probes"], float(spec.get("sample_pass", 1.0))
    exe = os.path.join(args.engine, "YaneuraOu-NNUE")
    with open(os.path.join(args.engine, "options.json")) as f:
        options = json.load(f)
    p = subprocess.Popen([exe], cwd=args.engine, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
    lines = queue.Queue()
    threading.Thread(target=lambda: [lines.put(x.rstrip("\n")) for x in p.stdout] + [lines.put(None)], daemon=True).start()
    seen = []

    def send(cmd):
        p.stdin.write(cmd + "\n")
        p.stdin.flush()

    def until(token, timeout):
        end = time.time() + timeout
        while time.time() < end:
            try:
                line = lines.get(timeout=max(0.01, end - time.time()))
            except queue.Empty:
                break
            if line is None:
                return None
            seen.append(line)
            if line.startswith(token):
                return line
        return None

    res = {"ok": False, "problems": [], "probes": []}
    try:
        send("usi")
        if until("usiok", 30) is None:
            res["problems"].append("usiok が返らない")
        for k, v in {"Threads": "2", "USI_Hash": "256", **options}.items():
            send(f"setoption name {k} value {v}")
        t = time.time()
        send("isready")
        ready = until("readyok", 180)
        res["ready_seconds"] = round(time.time() - t, 1)
        if ready is None:
            res["problems"].append("readyok が返らない")
        elif res["ready_seconds"] > READY_LIMIT:
            res["problems"].append(f"準備に {res['ready_seconds']} 秒かかる（上限 {READY_LIMIT} 秒）")
        if ready is not None:
            send("usinewgame")
            sampled = []
            for pr in probes:
                name, pos, moves = str(pr["name"])[:60], pr["position"], pr.get("moves")
                send(pos)
                t = time.time()
                send("go btime 300000 wtime 300000 binc 10000 winc 10000")
                best = until("bestmove", 20)
                dt = round(time.time() - t, 2)
                if best is None:
                    send("stop")
                    best = until("bestmove", 10)
                problem = None
                if best is None or dt > MOVE_LIMIT or "resign" in (best or ""):
                    problem = f"{name}: 定跡の手が即座に返らない（{dt} 秒）"
                elif moves and (best.split() + ["", ""])[1] not in moves:
                    problem = f"{name}: 返った手 {best.split()[1][:8]} が定跡の手ではない"
                res["probes"].append({"局面": name, "秒": dt, "返事": (best or "")[:40], **({"合否": not problem} if args.probes else {})})
                if pr.get("sample"):
                    sampled.append(problem)
                elif problem:
                    res["problems"].append(problem)
            if sampled:
                # 定跡ファイルから抜いた局面。評価値の下限などの設定で一部が定跡から外れることがあるので、割合で見る
                hit = sum(1 for x in sampled if not x)
                res["sample"] = {"局面": len(sampled), "一致": hit, "基準": sample_pass}
                if hit < sample_pass * len(sampled):
                    res["problems"].append(f"定跡から抜いた {len(sampled)} 局面のうち、定跡の手が即座に返ったのは {hit} 局面（基準 {sample_pass:.0%}）。"
                                           f"例: {[x for x in sampled if x][:2]}")
        errors = [x[:200] for x in seen if "Error" in x or "error" in x.lower() and "info string" in x]
        if errors:
            res["problems"].append(f"エンジンがエラーを出した: {errors[:3]}")
        res["ok"] = not res["problems"]
    finally:
        try:
            send("quit")
            p.wait(timeout=10)
        except Exception:  # noqa: BLE001
            p.kill()
    with open(args.summary, "w") as f:
        json.dump(res, f, ensure_ascii=False, indent=1)
    print(json.dumps(res, ensure_ascii=False))
    sys.exit(0 if res["ok"] else 3)


if __name__ == "__main__":
    main()
