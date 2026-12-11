"""メタループ（X1〜X5、XR）: 改善が停滞したら、グラフ自身を改良する（PLAN.md Phase 7）。

X1 停滞の検知（固定の物差し） → X2 診断 → X3 改良案 → XR 相互レビュー → X4 検証 → X5 適用と試用（悪ければ切り戻す）。
最初の版で自動適用するのは、許可した範囲のパラメータと指示文だけ。コードの変更は人に提案する（LLMにコードの書き込み権限を渡さない）。
触れない領域: 物差し、採用の統計判定（guard/）、安全装置、権限、common.md・相互レビューの指示文。
"""

import json
import os
import re
import shutil

from autoloop import review

CHECK_DAYS = 7
MIN_GAP_DAYS = 14        # 実行は2週間に1回まで
TRIAL_DAYS = 14
WINDOW_WEEKS = 4
STAGNATION_ELO = 15.0    # 直近4週間の物差しの伸びがこれ未満なら停滞
MAX_FIX = 2
ERROR_LIMIT = 20         # 試用中に、適用前の1日あたりの何倍もの異常が出たら切り戻すときの最低件数

# 変えてよいパラメータ: キー → (最小, 最大)
PARAM_LIMITS = {
    "max_inflight": (1, 4), "refill_threshold": (5, 30), "research_interval_days": (2, 14),
    "max_fix": (1, 5), "spsa_pairs_per_param": (500, 4000), "spsa_min_pairs": (2000, 12000), "spsa_max_pairs": (4000, 24000),
}
PROMPT_NAMES = ("research", "self_ideas", "extract", "design", "implement", "record")

XR_ROLES = (
    ("根拠の審査", "fable", "指標が診断を本当に支えているか。ほかの説明（偶然・自然な頭打ち）はないか。期待する効果の大きさは現実的かを、生データで確かめ直す。"),
    ("反証役", "opus", "わざと穴を探す。採点を甘くして伸びたように見せていないか、触れない領域に間接的に影響しないか、ほかのノードへの副作用、元に戻せるかを確かめる。"),
    ("実装の審査", "opus", "変更の正しさを確かめる。指示文なら、指示が曖昧でないか、ほかのノードの前提と矛盾しないか。パラメータなら、値の影響が見積もりと合うかを確かめる。"),
)


def stagnation(measurements):
    """X1。measurements は物差しの結果（新しい順）。戻り値: 停滞の情報、または None。"""
    rows = [m for m in measurements if m.get("elo") is not None]
    if len(rows) < WINDOW_WEEKS + 1:
        return None  # 比べるだけの週数がない
    new, old = rows[0], rows[WINDOW_WEEKS]
    gain = new["elo"] - old["elo"]
    se = lambda m: (m["elo_high"] - m["elo_low"]) / (2 * 1.96)
    low = gain - 1.96 * (se(new) ** 2 + se(old) ** 2) ** 0.5
    if gain >= STAGNATION_ELO and low > 0:
        return None
    return {"gain": round(gain, 1), "low95": round(low, 1), "from": old["ts"], "to": new["ts"]}


def check_change(x, placeholders_of, limits=PARAM_LIMITS, names=PROMPT_NAMES):
    """X4 の前半: 提案が許された範囲かを機械で確かめる。問題があれば文字列で返す。"""
    t = x.get("type")
    if t == "param":
        changes = x.get("changes") or {}
        if len(changes) != 1:
            return "1回に変えるのは1つだけ"
        for k, v in changes.items():
            if k not in limits:
                return f"変えてはいけないパラメータ: {k}"
            lo, hi = limits[k]
            if not (isinstance(v, (int, float)) and not isinstance(v, bool) and lo <= v <= hi):
                return f"{k} の範囲外（{lo}〜{hi}）: {v}"
        return None
    if t == "prompt":
        name, text = x.get("prompt_name"), x.get("prompt_text")
        if name not in names:
            return f"変えてはいけない指示文: {name}"
        if not isinstance(text, str) or len(text) < 50 or len(text) > 20000:
            return "指示文の長さがおかしい"
        missing = placeholders_of(name) - set(re.findall(r"\{[a-z_]+\}", text))
        if missing:
            return f"差し込み記号が消えている: {sorted(missing)}"
        return None
    if t == "strategy":
        i = x.get("idea") or {}
        return None if i.get("title") and i.get("claim") else "案に title と claim が無い"
    if t == "structure":
        return None if x.get("proposal") else "提案の内容が無い"
    return f"不明な種類: {t}"


class MetaLoop:
    def __init__(self, env):
        self.env = env
        self.db = env.db
        self.dir = os.path.join(env.STATE, "meta")
        self.prompt_dir = os.path.join(env.STATE, "overrides", "prompts")
        self.params_path = os.path.join(env.STATE, "overrides", "params.json")

    # ------------------------------------------------------------------ 上書きの読み書き（起動時と適用時）
    def load_overrides(self):
        """許可した範囲のものだけを CFG に反映する（ファイルが書き換えられていても範囲外は無視する）。"""
        try:
            with open(self.params_path) as f:
                params = json.load(f)
        except (OSError, ValueError):
            params = {}
        for k, v in params.items():
            if k in PARAM_LIMITS and PARAM_LIMITS[k][0] <= v <= PARAM_LIMITS[k][1]:
                self.env.CFG[k] = v

    def write_params(self, params):
        os.makedirs(os.path.dirname(self.params_path), exist_ok=True)
        tmp = self.params_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(params, f, ensure_ascii=False, indent=1)
        os.replace(tmp, self.params_path)

    def placeholders_of(self, name):
        with open(os.path.join(self.env.PROMPTS, f"{name}.md")) as f:
            return set(re.findall(r"\{[a-z_]+\}", re.sub(r"```json.*?```", "", f.read(), flags=re.S)))

    # ------------------------------------------------------------------ 動かすかどうか
    def yardsticks(self):
        return self.db.q("SELECT ts, champion, games, elo, elo_low, elo_high FROM measurements WHERE kind='yardstick' ORDER BY id DESC LIMIT 12")

    def llm_job(self):
        ds = self.env.days_since
        if self.db.get("meta_trial"):
            return None
        if ds(self.db.get("meta_check")) < CHECK_DAYS or ds(self.db.get("meta_last_run")) < MIN_GAP_DAYS:
            return None
        self.db.set("meta_check", self.env.now())
        s = stagnation(self.yardsticks())
        self.db.event("meta", f"停滞の確認: {s or '停滞なし（または週数が足りない）'}")
        if not s:
            return None
        return lambda: self.run(s)

    # ------------------------------------------------------------------ X2 → X3 → XR → X4 → X5
    def materials(self, stag):
        return {"stagnation": stag, "yardstick": self.yardsticks(), "history": self.env.history(100),
                "sources": self.db.q("SELECT * FROM sources"),
                "ideas": self.db.q("SELECT status, target, COUNT(*) AS n FROM ideas GROUP BY status, target"),
                "experiments": self.db.q("SELECT result, COUNT(*) AS n FROM experiments GROUP BY result"),
                "errors": self.db.q("SELECT kind, COUNT(*) AS n FROM events GROUP BY kind")}

    def run(self, stag):
        env = self.env
        self.db.set("meta_last_run", env.now())
        mats = self.materials(stag)
        ctx = env.write_ctx("meta", **mats)
        d = env.call_json("X2", env.read_prompt("x2", ctx=ctx, input=stag), "node-readonly.json", "opus", "diagnosis", max_turns=30, timeout=2400)
        limits = {"parameters": {k: {"range": v, "now": env.CFG.get(k)} for k, v in PARAM_LIMITS.items()}, "prompts": list(PROMPT_NAMES)}
        fixes = None
        for attempt in range(MAX_FIX + 1):
            inp = {"診断": d, **({"前回のレビューで直すこと": fixes} if fixes else {})}
            x = env.call_json("X3", env.read_prompt("x3", ctx=ctx, input=inp, limits=limits), "node-readonly.json", "opus", "type", max_turns=30, timeout=2400)
            problem = check_change(x, self.placeholders_of)
            if problem:
                fixes = f"機械の確認で不合格: {problem}"
                self.db.event("meta", f"X3 の案が不合格: {problem}")
                continue
            res = review.panel(env, env.call_json, "グラフの改良（XR）", {"診断": d, "改良案": x}, mats, XR_ROLES, "xr")
            self.db.event("meta", f"XR: {res['verdict']} — {res['reason'][:200]}")
            if res["verdict"] == "approve":
                return self.apply(x, d, stag)
            if res["verdict"] == "reject":
                env.notify("メタループ: 改良案は却下されました", res["reason"][:400])
                return None
            fixes = res["fixes"] or res["reason"]
        env.notify("メタループ: 改良案がまとまりませんでした", str(fixes)[:400])
        return None

    def apply(self, x, diagnosis, stag):
        env = self.env
        t = x["type"]
        record = {"at": env.now(), "change": x, "diagnosis": diagnosis, "stagnation": stag}
        os.makedirs(self.dir, exist_ok=True)
        with open(os.path.join(self.dir, f"applied-{env.now().replace(':', '')}.json"), "w") as f:
            json.dump(record, f, ensure_ascii=False, indent=1)
        if t == "structure":
            env.notify("メタループからの提案（コードの変更）", f"{x['proposal'][:600]}\n理由: {str(x.get('reason', ''))[:300]}")
            return None
        if t == "strategy":
            env.add_ideas([{**x["idea"], "source_name": "meta", "source_type": "self", "scale": "large",
                            "target": x["idea"].get("target", "L4"), "route": "normal", "evidence": "reported"}])
            env.notify("メタループ: 大きな転換を提案しました", f"{x['idea']['title']}（P1とPRの判定に進みます）")
            return None
        # パラメータと指示文は試用する（切り戻せるように、前の状態を覚えておく）
        trial = {"at": env.now(), "type": t, "baseline": self.metrics(), "errors_before": self.error_rate()}
        if t == "param":
            try:
                with open(self.params_path) as f:
                    params = json.load(f)
            except (OSError, ValueError):
                params = {}
            trial["previous"] = {k: params.get(k) for k in x["changes"]}
            trial["previous_cfg"] = {k: env.CFG.get(k) for k in x["changes"]}
            params.update(x["changes"])
            self.write_params(params)
            env.CFG.update(x["changes"])
        else:
            name = x["prompt_name"]
            os.makedirs(self.prompt_dir, exist_ok=True)
            path = os.path.join(self.prompt_dir, f"{name}.md")
            trial["prompt_name"] = name
            trial["had_override"] = os.path.exists(path)
            if trial["had_override"]:
                shutil.copy2(path, path + ".prev")
            with open(path, "w") as f:
                f.write(x["prompt_text"])
        self.db.set("meta_trial", trial)
        self.db.event("meta", f"X5: 試用を始める（{t}）: {str(x.get('reason', ''))[:200]}")
        env.notify("メタループ: 改良を試用します", f"種類 {t}: {str(x.get('reason', ''))[:300]}\n{TRIAL_DAYS}日試し、悪ければ自動で戻します。")

    def rollback(self, trial, why):
        env = self.env
        if trial["type"] == "param":
            try:
                with open(self.params_path) as f:
                    params = json.load(f)
            except (OSError, ValueError):
                params = {}
            for k, v in trial["previous"].items():
                if v is None:
                    params.pop(k, None)
                else:
                    params[k] = v
            self.write_params(params)
            env.CFG.update(trial["previous_cfg"])
        else:
            path = os.path.join(self.prompt_dir, f"{trial['prompt_name']}.md")
            if trial["had_override"]:
                os.replace(path + ".prev", path)
            elif os.path.exists(path):
                os.remove(path)
        self.db.set("meta_trial", None)
        self.db.event("meta", f"X5: 切り戻した（{why}）")
        env.notify("メタループ: 改良を元に戻しました", why)

    # ------------------------------------------------------------------ 試用の評価（毎日）
    def metrics(self):
        """試用の前後で比べる指標: 物差しの最新値と、直近14日の採用の率。"""
        ys = [y for y in self.yardsticks() if y.get("elo") is not None]
        since = self.env.days_ago(TRIAL_DAYS)
        rows = self.db.q("SELECT result FROM experiments WHERE created >= ? AND result IS NOT NULL", since)
        adopted = sum(r["result"] == "adopted" for r in rows)
        return {"yardstick": ys[0]["elo"] if ys else None, "experiments": len(rows), "adopted": adopted}

    def error_rate(self):
        n = self.db.one("SELECT COUNT(*) AS n FROM events WHERE kind='job_error' AND ts >= ?", self.env.days_ago(14))["n"]
        return n / 14

    def check_trial(self):
        trial = self.db.get("meta_trial")
        if not trial:
            return
        ds = self.env.days_since
        # 見張り: 適用後に異常が急に増えたら、待たずに戻す
        n = self.db.one("SELECT COUNT(*) AS n FROM events WHERE kind='job_error' AND ts >= ?", trial["at"])["n"]
        days = max(ds(trial["at"]), 1 / 24)
        if n >= ERROR_LIMIT and n / days > 3 * max(trial["errors_before"], 1):
            return self.rollback(trial, f"適用後に異常が {n} 件出た（前は1日あたり {trial['errors_before']:.1f} 件）")
        if ds(trial["at"]) < TRIAL_DAYS:
            return
        now, base = self.metrics(), trial["baseline"]
        worse = []
        if now["yardstick"] is not None and base["yardstick"] is not None and now["yardstick"] < base["yardstick"] - 5:
            worse.append(f"物差し {base['yardstick']:+.1f} → {now['yardstick']:+.1f}")
        rate = lambda m: m["adopted"] / m["experiments"] if m["experiments"] else None
        if rate(base) is not None and rate(now) is None:
            worse.append("試用中に終わった実験が1件も無い")
        elif rate(now) is not None and rate(base) is not None and rate(now) < rate(base):
            worse.append(f"採用率 {rate(base):.0%} → {rate(now):.0%}")
        if worse:
            return self.rollback(trial, "試用の結果が前より悪い: " + "、".join(worse))
        self.db.set("meta_trial", None)
        self.db.event("meta", f"X5: 試用の結果は問題なしなので確定する（{now}）")
        self.env.notify("メタループ: 改良を確定しました", f"{base} → {now}")
