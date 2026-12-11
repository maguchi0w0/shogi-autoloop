"""採用の統計判定（PLAN.md Phase 7、メタループが触れない領域）。

match.py の --summary が書く JSON を受け取り、合否を返す。基準の数値はここだけに置く。
"""

# 5 短時間SPRT / 時間・並列の経路の中間条件SPRT は match.py の中で打ち切りまで行う。ここではその結論を読む
STC_SPRT = "0,5,0.05,0.05"
# 二段判定の粗い基準（2026-11-04 追加）。対局の途中でこちらがH0になったら見込みなしとして打ち切る（match.py --sprt-screen）
STC_SCREEN = "-3,7,0.05,0.05"
MTC_SPRT = "0,10,0.05,0.05"

# 6 本番相当の安全弁（固定900局）
SAFE_VALVE_GAMES = 900
SAFE_VALVE_MIN_ELO = -10.0
# 時間切れは1敗としてEloに含めて判定する（2026-11-06 変更）。候補の時間切れがこの局数以上なら棄却する
# （今の発生率は1,800局に1局ほど。900局で3局以上は偶然では約1.4%）
SAFE_VALVE_MAX_TIME_LOSSES = 3

# 5b SPSA に進める下限（これより弱い変更は、定数を合わせても見込みが薄い）
SPSA_MIN_ELO = -3.0

# L0: 探索が同じ（benchのノード数が一致）で、中央値でこれだけ速くなれば合格。対局はしない
L0_MIN_SPEEDUP = 1.01

# 惜しかった棄却: 上限局数まで結論が出ず、推定Eloが正
NEAR_MISS_MIN_ELO = 0.0

BAD_REASONS = ("time_loss", "illegal", "error")


def bad_games(summary):
    return sum(n for k, n in summary.get("reasons", {}).items() if k.startswith(BAD_REASONS))


def spsa_eligible(summary):
    """5b: 弱くはないが強さも示せなかった（推定Eloが SPSA_MIN_ELO 以上）ときだけ、定数の調整に進む。"""
    return summary.get("elo") is not None and summary["elo"] >= SPSA_MIN_ELO


def l0_result(nodes_cand, nodes_base, ratios):
    """戻り値: 'pass' / 'fail_nodes'（探索が変わった）/ 'fail_speed'。ratios は 候補のNPS÷土台のNPS の一覧。"""
    if not nodes_cand or nodes_cand != nodes_base:
        return "fail_nodes"
    r = sorted(ratios)
    return "pass" if r and r[len(r) // 2] >= L0_MIN_SPEEDUP else "fail_speed"


def fatal_games(summary):
    """反則・クラッシュなど、探索の変更で起きるはずがない局の数。"""
    return sum(n for k, n in summary.get("reasons", {}).items() if k.startswith(("illegal", "error")))


def candidate_time_losses(summary):
    """候補（engine1）の時間切れの局数。"""
    return (summary.get("time_losses") or {}).get("engine1", 0)


def sprt_result(summary):
    """戻り値: 'pass' / 'fail' / 'near_miss' / 'fail_bad'（時間切れ・反則・異常があった）"""
    if bad_games(summary):
        return "fail_bad"
    s = summary.get("sprt") or {}
    if s.get("decision") == "H1":
        return "pass"
    if s.get("decision") is None and (summary.get("elo") or 0) > NEAR_MISS_MIN_ELO:
        return "near_miss"
    return "fail"


# 5f 本番寄りの検定（定跡・設定。初期局面から 30秒+1秒・4スレッドの SPRT、2026-11-11 追加）
FG_SPRT = "0,30,0.05,0.05"
FG_GAMES = 1200


def fg_result(summary):
    """5f: 戻り値 'pass' / 'fail' / 'fail_bad' / 'incomplete'（結論が出ないまま上限よりずっと手前で対局が止まった。測れていない）。
    持ち時間つきの対局なので、時間切れの扱いは安全弁と同じにする（時間切れは1敗としてEloに含み、候補の時間切れが多いときだけ棄却）。
    上限局数まで結論が出なかったものは不合格にする（惜しい棄却として再挑戦に回さない。大きい効果を速く通すための検定）。"""
    if fatal_games(summary) or candidate_time_losses(summary) >= SAFE_VALVE_MAX_TIME_LOSSES:
        return "fail_bad"
    decision = (summary.get("sprt") or {}).get("decision")
    if decision is None and summary.get("games", 0) < FG_GAMES * 0.95:
        return "incomplete"
    return "pass" if decision == "H1" else "fail"


def safe_valve(summary):
    """6: 戻り値 'pass' / 'fail' / 'fail_bad'"""
    if fatal_games(summary) or candidate_time_losses(summary) >= SAFE_VALVE_MAX_TIME_LOSSES:
        return "fail_bad"
    if summary.get("games", 0) < SAFE_VALVE_GAMES * 0.95:
        return "fail"  # 途中で止まった
    return "pass" if (summary.get("elo") is not None and summary["elo"] >= SAFE_VALVE_MIN_ELO) else "fail"


def prod_check(summary):
    """6b: 時間切れ・反則・異常が1局もなければ合格。"""
    return "pass" if summary.get("games", 0) > 0 and not bad_games(summary) else "fail"


def conservative_elo(summary, elo0=0.0):
    """SPRTで合格して止まった実験の推定Eloは上振れする（勝者の呪い）ので、elo0との平均を保守値として使う。"""
    e = summary.get("elo")
    return None if e is None else (e + elo0) / 2


def gauntlet_drift(measured_high95, conservative_sum):
    """G: 実測の95%上限が、保守値の合計の半分を下回ったら「ずれ」。"""
    return conservative_sum > 0 and measured_high95 < conservative_sum / 2
