"""D 統計診断（PLAN.md Phase 7）。棋譜を1局ずつ読ませず、Floodgateの棋譜を区分ごとに数えて偏りを探す。

弱点とする条件: 区分の局数が100局以上で、その区分の勝率が残りの局と違うことを Benjamini–Hochberg 法で偽発見率5%以下で確かめられ、かつ残りより低いこと。
LLM は弱点があるときだけ、集計表を読んで調査テーマにする（局数が足りないうちは呼ばない）。
"""

import glob
import math
import os
import re

from autoloop import fgname

MIN_GAMES = 100
FDR = 0.05


def parse_csa(path, me=None):
    """1局を読む。戻り値は区分を作るための辞書。自分の対局でなければ None。
    me を省くと、自分の登録名（古い my_engine と、版ごとの my_engine_<版名>）をすべて自分として扱う。名前を渡すと、その名前だけ。"""
    mine = fgname.is_me if me is None else (lambda n: n == me)
    with open(path, errors="replace") as f:
        text = f.read()
    black = re.search(r"^N\+(.*)$", text, re.M)
    white = re.search(r"^N-(.*)$", text, re.M)
    if not black or not white:
        return None
    if mine(black.group(1).strip()):
        side, opp = "先手", white.group(1).strip()
    elif mine(white.group(1).strip()):
        side, opp = "後手", black.group(1).strip()
    else:
        return None
    result = "win" if "#WIN" in text else "lose" if "#LOSE" in text else "draw" if "#DRAW" in text else None
    if result is None:
        return None
    sign = "+" if side == "先手" else "-"
    moves = re.findall(r"^([+-])\d{4}[A-Z]{2}(?:,T(\d+))?|^T(\d+)", text, re.M)
    plies = sum(1 for m in moves if m[0])
    # 自分の消費時間（Tが指し手の次の行にある形にも対応）
    used, last = 0, None
    for m in moves:
        if m[0]:
            last = m[0]
            if m[1]:
                used += int(m[1]) if last == sign else 0
        elif m[2] and last == sign:
            used += int(m[2])
    remain = 300 + 10 * (plies // 2) - used
    reason = re.search(r"^'#(\w+)|^%(\w+)", text, re.M)
    return {"result": result, "side": side, "opp": opp, "plies": plies, "remain": remain,
            "reason": (reason.group(1) or reason.group(2)) if reason else "?"}


def segments(g):
    """1局が属する区分の一覧。"""
    p = g["plies"]
    bin_p = "〜100手" if p < 100 else "100〜150手" if p < 150 else "150〜200手" if p < 200 else "200手〜"
    out = [f"手番:{g['side']}", f"手数:{bin_p}", f"時間:{'残り60秒未満' if g['remain'] < 60 else '残り60秒以上'}"]
    return out


def two_prop_p(w1, n1, w2, n2):
    """2つの勝率の差の検定（両側、合算した分散の正規近似）。残りの局の勝率にも誤差があるので2標本で比べる。"""
    pool = (w1 + w2) / (n1 + n2)
    se = math.sqrt(pool * (1 - pool) * (1 / n1 + 1 / n2))
    if se == 0:
        return 1.0
    return math.erfc(abs(w1 / n1 - w2 / n2) / se / math.sqrt(2))


def analyze(games):
    """戻り値: {'games', 'score', 'table': [区分ごとの行], 'weak': [弱点の行]}"""
    scored = [g for g in games if g["result"] != "draw"]
    wins = sum(g["result"] == "win" for g in scored)
    total = len(scored)
    table = {}
    for g in scored:
        for s in segments(g):
            t = table.setdefault(s, [0, 0])
            t[0] += g["result"] == "win"
            t[1] += 1
    rows = []
    for name, (w, n) in sorted(table.items()):
        rest_w, rest_n = wins - w, total - n
        row = {"segment": name, "games": n, "wins": w, "rate": round(w / n, 3), "rest_rate": round(rest_w / rest_n, 3) if rest_n else None, "p": None}
        if n >= MIN_GAMES and rest_n >= MIN_GAMES:
            row["p"] = two_prop_p(w, n, rest_w, rest_n)
        rows.append(row)
    # Benjamini–Hochberg 法（検定できた区分だけ）
    tested = sorted((r for r in rows if r["p"] is not None), key=lambda r: r["p"])
    cut = 0
    for i, r in enumerate(tested, 1):
        if r["p"] <= FDR * i / len(tested):
            cut = i
    weak = [r for r in tested[:cut] if r["rate"] < r["rest_rate"]]
    return {"games": total, "score": round(wins / total, 3) if total else None, "table": rows, "weak": weak}


def collect(root, me=None):
    games = []
    for p in glob.glob(os.path.join(root, "games", "*.csa")):
        g = parse_csa(p, me)
        if g:
            games.append(g)
    return games


# ---------------------------------------------------------------- 実測（調査役に渡す数字。弱点の判定はしない）
def _moves_with_time(text):
    """[(手番 '+'/'-', 消費秒), ...]。T が指し手と同じ行にある形と、次の行にある形の両方を読む。"""
    out = []
    for m in re.finditer(r"^([+-])\d{4}[A-Z]{2}(?:,T(\d+))?|^T(\d+)", text, re.M):
        if m.group(1):
            out.append([m.group(1), int(m.group(2) or 0)])
        elif m.group(3) and out:
            out[-1][1] = int(m.group(3))
    return out


def time_profile(root, me=None, total=300, inc=10):
    """Floodgateの棋譜から、時間の使い方と序盤の様子を数える。局数が少なくても数字だけ返す（断定は読む側がしない）。"""
    rows = []
    for p in glob.glob(os.path.join(root, "games", "*.csa")):
        g = parse_csa(p, me)
        if not g:
            continue
        with open(p, errors="replace") as f:
            mv = _moves_with_time(f.read())
        sign = "+" if g["side"] == "先手" else "-"
        mine = [(i + 1, t) for i, (s, t) in enumerate(mv) if s == sign]
        opp = [t for s, t in mv if s != sign]
        remain, low_at = total, None
        for ply, t in mine:
            remain -= t
            if remain < 30 and low_at is None:
                low_at = ply
            remain += inc
        rows.append({"result": g["result"], "side": g["side"], "plies": g["plies"],
                     "open": sum(t for ply, t in mine if ply <= 40), "mid": [t for ply, t in mine if 40 < ply <= 80],
                     "end": [t for ply, t in mine if ply > 80], "low_at": low_at, "opp_open": sum(opp[:20])})
    if not rows:
        return {"局数": 0}

    def wld(rs):
        return f"{sum(r['result'] == 'win' for r in rs)}勝{sum(r['result'] == 'lose' for r in rs)}敗{sum(r['result'] == 'draw' for r in rs)}分"

    def avg(xs):
        return round(sum(xs) / len(xs), 1) if xs else None

    lost = [r for r in rows if r["result"] == "lose"]
    won = [r for r in rows if r["result"] == "win"]
    booked = [r for r in rows if r["opp_open"] <= 5]
    return {
        "局数": len(rows), "成績": wld(rows),
        "先手": wld([r for r in rows if r["side"] == "先手"]), "後手": wld([r for r in rows if r["side"] == "後手"]),
        "自分が序盤40手までに使った秒（勝ち局の平均）": avg([r["open"] for r in won]),
        "自分が序盤40手までに使った秒（負け局の平均）": avg([r["open"] for r in lost]),
        "自分の1手の平均秒（41〜80手）": avg([t for r in rows for t in r["mid"]]),
        "自分の1手の平均秒（81手〜）": avg([t for r in rows for t in r["end"]]),
        "残り30秒を切った局の数（勝ち局）": f"{sum(r['low_at'] is not None for r in won)}/{len(won)}",
        "残り30秒を切った局の数（負け局）": f"{sum(r['low_at'] is not None for r in lost)}/{len(lost)}",
        "相手が最初の20手を合計5秒以内で指した局（定跡を使っていると思われる）": f"{len(booked)}局、こちらの成績 {wld(booked)}",
        "注": "局数が少ないうちは偶然の幅が大きい。時間が尽きたことと負けの因果の向きは、この数字からは分からない",
    }
