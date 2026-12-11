"""プロジェクト枠（P1〜P4）: 1回の実験に収まらない大きな改善。最初の道具は L4（評価関数の追加学習）。

P1 開始の判定 → P2 段階計画 → PR 相互レビュー（計画ごと審査する）→ P3 教師生成と学習 → P4 候補を内側ループの5→6→採用へ。
教師生成と学習は検定と時間で分ける（1日の半分まで、実験の切れ目で入れ替える）。
規則（スクリプトが確認し、LLMの判定より優先）: 同時に1つまで、全工程で14日まで、dlshogiは教師にしない、打ち切り条件は必須、
最初の段階は小さく試す、案を登録したあとの物差しが取れてから判定を始める。
autoloop/PROJECT_STOP を置くと、プロジェクトのLLMとジョブを新たに始めない。
"""

import datetime
import json
import math
import os
import re
import shutil
import subprocess
import time

from autoloop import review

MAX_DAYS = 14
RECHECK_DAYS = 14            # 保留にした案を見直す間隔
CHUNK_HOURS = 6              # 教師生成の1回の長さ（実験と入れ替えられるように分ける）
CPU_HOURS_PER_DAY = 12       # 1日に使うCPUの上限
DEFAULT_RATE = 2.6e7 / 86400 # 全コア・10万ノードの局面/秒（実測で置き換える）
MAX_FIX = 2                  # PR の「修正」で P1 に戻す回数
SUPERBATCH = 1_000_000
PILOT_MAX_POSITIONS = 30_000_000   # 最初の段階の上限（本格的に作る前に、小さく試して関門にする）
TEST_DAYS_PER_STAGE = 2.0          # 候補1件の検定にかかる日数の見込み（実験と交互に動かすとき）

PR_ROLES = (
    ("根拠の審査", "fable", "見込みEloと根拠は妥当か。ほかの大型案や内側ループを続けるのと比べて本当に優先すべきか。ほかの説明や楽観がないかを確かめる。"),
    ("反証役", "opus", "わざと穴を探す。失敗の筋書き、資源の取り合い、ライセンス、打ち切り条件が甘くないかを確かめる。"),
    ("実現性の審査", "opus", "このPC（GB10、CUDA 13、メモリ121GB、20コア）と手元の道具（gensfen、BulletOuでの追加学習）で本当にできるか。期間の見積もりは妥当かを確かめる。"),
)


class ProjectTrack:
    def __init__(self, env):
        self.env = env
        self.db = env.db
        self.stop_file = os.path.join(env.ROOT, "autoloop", "PROJECT_STOP")

    # ------------------------------------------------------------------ 状態
    def current(self):
        r = self.db.one("SELECT * FROM projects WHERE state NOT IN ('done','aborted','rejected') ORDER BY id LIMIT 1")
        if not r:
            return None
        p = dict(r)
        p["data"] = json.loads(p["data"] or "{}")
        return p

    def save(self, p, **fields):
        p.update(fields)
        with self.db.tx() as c:
            c.execute("UPDATE projects SET state=?, stage=?, updated=?, data=? WHERE id=?",
                      (p["state"], p["stage"], self.env.now(), json.dumps(p["data"], ensure_ascii=False), p["id"]))

    def end(self, p, state, reason):
        adopted = p["data"].get("adopted", 0)
        with self.db.tx() as c:
            c.execute("UPDATE ideas SET status=? WHERE id=?", ("adopted" if adopted else "rejected", p["idea_id"]))
        p["data"]["end_reason"] = reason[:1000]
        self.save(p, state=state)
        self.db.event("project", f"プロジェクト{p['id']}を終える（{state}）: {reason[:200]}")
        self.env.notify("プロジェクトの終了", f"{p['data'].get('title', '')}: {state}。採用 {adopted} 件。{reason[:300]}")

    def paused(self):
        return os.path.exists(self.stop_file)

    def dir(self, p):
        d = os.path.join(self.env.WORK, f"project-{p['id']}")
        os.makedirs(d, exist_ok=True)
        return d

    # ------------------------------------------------------------------ 案の選択（規則はここで先に確かめる）
    def next_idea(self):
        checked = self.db.get("project_checked") or {}
        rows = self.db.q("SELECT * FROM ideas WHERE status='project' AND target='L4' "
                         "ORDER BY expected_elo*confidence/MAX(cost,1) DESC, id")
        for i in rows:
            if self.env.days_since(checked.get(str(i["id"]))) < RECHECK_DAYS:
                continue
            if "dlshogi" in f"{i['title']} {i['claim']}".lower():
                self.finish_idea(i["id"], "rejected", "規則: dlshogi は教師にしない")
                continue
            return i
        return None

    def finish_idea(self, idea_id, status, reason):
        with self.db.tx() as c:
            c.execute("UPDATE ideas SET status=? WHERE id=?", (status, idea_id))
        self.db.event("project", f"案{idea_id}: {status}（{reason[:200]}）")

    def create(self, idea):
        with self.db.tx() as c:
            c.execute("INSERT INTO projects(idea_id,created,updated,state,stage,data) VALUES(?,?,?,?,?,?)",
                      (idea["id"], self.env.now(), self.env.now(), "p1", 0,
                       json.dumps({"title": idea["title"], "fix": 0, "positions": 0, "failures": 0}, ensure_ascii=False)))
            c.execute("UPDATE ideas SET status='in_progress' WHERE id=?", (idea["id"],))
        return self.current()

    # ------------------------------------------------------------------ LLMの仕事
    def yardstick_ready(self, idea):
        """案を登録したあとの物差しがあるか（土台の強さを測ってから判定する）。"""
        y = self.db.one("SELECT ts FROM measurements WHERE kind='yardstick' ORDER BY id DESC LIMIT 1")
        return bool(y) and y["ts"] > idea["created"]

    def llm_job(self):
        """次にLLMで行うプロジェクトの仕事（関数）を返す。無ければ None。"""
        if self.paused():
            return None
        p = self.current()
        if p is None:
            idea = self.next_idea()
            if idea is None or not self.yardstick_ready(idea):
                return None
            p = self.create(idea)
        fn = {"p1": self.run_p1, "pr": self.run_pr, "p2": self.run_p2}.get(p["state"])
        return (lambda: fn(p)) if fn else None

    def materials(self):
        return {
            "history": self.env.history(),
            "yardstick": self.db.q("SELECT ts, champion, games, elo, elo_low, elo_high FROM measurements WHERE kind='yardstick' ORDER BY id DESC LIMIT 8"),
            "projects": [{**dict(r), "data": json.loads(r["data"] or "{}")} for r in self.db.q("SELECT * FROM projects ORDER BY id DESC LIMIT 5")],
            "evidence": self.evidence(),
        }

    def evidence(self):
        """道具の実測記録。審査役は読むだけでこのPCを確かめられないので、記録を資料として渡す。"""
        with open(os.path.join(self.env.ROOT, "autoloop", "evidence", "l4.md")) as f:
            return f.read()

    def idea_input(self, p):
        i = self.db.one("SELECT * FROM ideas WHERE id=?", p["idea_id"])
        return {k: i[k] for k in ("title", "claim", "source_url", "target", "applicability", "license", "expected_elo", "confidence", "cost")}

    def run_p1(self, p):
        ctx = self.env.write_ctx(f"project-{p['id']}-p1", **self.materials())
        inp = self.idea_input(p)
        r = self.env.call_json("P1", self.env.read_prompt("p1", ctx=ctx, input=inp), "node-readonly.json", "opus", "decision",
                               max_turns=30, timeout=2400)
        p["data"]["p1"] = r
        decision = r.get("decision")
        days = r.get("days") or 0
        if decision == "start" and not (isinstance(days, (int, float)) and 0 < days <= MAX_DAYS):
            decision, r["reason"] = "hold", f"規則: 期間は{MAX_DAYS}日まで（{days}日）。{r.get('reason', '')}"
        if decision == "start":
            return self.save(p, state="p2")
        checked = self.db.get("project_checked") or {}
        checked[str(p["idea_id"])] = self.env.now()
        self.db.set("project_checked", checked)
        self.finish_idea(p["idea_id"], "project" if decision == "hold" else "rejected", str(r.get("reason", "")))
        p["data"]["end_reason"] = str(r.get("reason", ""))[:1000]
        self.save(p, state="rejected")

    def run_pr(self, p):
        target = {"案": self.idea_input(p), "P1の判定": p["data"]["p1"], "段階計画": p["data"]["plan"],
                  "候補の判定基準と道具の実測": "資料の evidence を見る"}
        res = review.panel(self.env, self.env.call_json, "プロジェクトの開始（PR）", target, self.materials(), PR_ROLES, f"pr-{p['id']}")
        p["data"]["pr"] = {"verdict": res["verdict"], "reason": res["reason"]}
        self.db.event("project", f"プロジェクト{p['id']}のPR: {res['verdict']} — {res['reason'][:200]}")
        if res["verdict"] == "approve":
            self.env.notify("プロジェクトを開始します", f"{p['data']['title']}\n{str(p['data']['plan'].get('reason', ''))[:300]}")
            p["data"]["deadline"] = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=MAX_DAYS)).isoformat(timespec="seconds")
            return self.save(p, state="gensfen", stage=0)
        if res["verdict"] == "fix" and p["data"]["fix"] < MAX_FIX:
            p["data"]["fix"] += 1
            p["data"]["pr_fixes"] = res["fixes"] or res["reason"]
            return self.save(p, state="p2")   # 直せるのは計画なので、P2に戻す
        checked = self.db.get("project_checked") or {}
        checked[str(p["idea_id"])] = self.env.now()
        self.db.set("project_checked", checked)
        self.finish_idea(p["idea_id"], "project", f"PRで不承認: {res['reason']}")
        p["data"]["end_reason"] = res["reason"]
        self.save(p, state="rejected")

    def run_p2(self, p):
        ctx = self.env.write_ctx(f"project-{p['id']}-p2", **self.materials())
        inp = {"案": self.idea_input(p), "P1の判定": p["data"]["p1"]}
        if p["data"].get("pr_fixes"):
            inp["前の計画"] = p["data"].get("plan")
            inp["レビューで直すこと"] = p["data"]["pr_fixes"]
        last = None
        for attempt in range(2):
            prompt = self.env.read_prompt("p2", ctx=ctx, input=inp if last is None else {**inp, "前回の計画の問題": last})
            r = self.env.call_json("P2", prompt, "node-readonly.json", "opus", "stages", max_turns=30, timeout=2400)
            last = check_plan(r)
            if last is None:
                p["data"]["plan"] = r
                self.db.event("project", f"プロジェクト{p['id']}の計画: {len(r['stages'])}段階 — {str(r.get('reason', ''))[:200]}")
                return self.save(p, state="pr")
        self.end(p, "aborted", f"計画が規則を満たさなかった: {last}")

    # ------------------------------------------------------------------ CPUの仕事
    def cpu_used_today(self):
        u = self.db.get("project_cpu") or {}
        return u.get("hours", 0.0) if u.get("day") == datetime.date.today().isoformat() else 0.0

    def add_cpu(self, seconds):
        today = datetime.date.today().isoformat()
        u = self.db.get("project_cpu") or {}
        hours = (u.get("hours", 0.0) if u.get("day") == today else 0.0) + seconds / 3600
        self.db.set("project_cpu", {"day": today, "hours": hours})

    def cpu_job(self, experiments_waiting):
        """次にCPUで行うプロジェクトの仕事を返す。実験と交互に動かし、1日の上限を超えない（実験が無ければ上限なし）。"""
        if self.paused():
            return None
        p = self.current()
        if p is None or p["state"] not in ("gensfen", "train", "test"):
            return None
        if p["data"].get("deadline") and self.env.days_since(p["data"]["deadline"]) > 0:
            self.end(p, "done" if p["data"].get("adopted") else "aborted", f"期限（{MAX_DAYS}日）に達した")
            return None
        if experiments_waiting:
            if self.cpu_used_today() >= CPU_HOURS_PER_DAY or self.db.get("project_last_cpu"):
                self.db.set("project_last_cpu", False)
                return None
        self.db.set("project_last_cpu", True)
        return lambda: {"gensfen": self.run_gensfen, "train": self.run_train, "test": self.run_test}[p["state"]](p)

    def stage(self, p):
        return p["data"]["plan"]["stages"][p["stage"]]

    def prepare_gen(self, p, nodes):
        """教師生成のフォルダを作る: チャンピオンの実行ファイル・評価関数・設定（gensfen は今のフォルダの settings/ を読む）。"""
        env = self.env
        d = os.path.join(self.dir(p), "gen")
        eng = os.path.join(d, "engine")
        for sub in ("settings", "kif", os.path.join("log", "engine")):
            os.makedirs(os.path.join(d, sub), exist_ok=True)
        os.makedirs(eng, exist_ok=True)
        ver = env.current_version()
        champ = os.path.join(env.ROOT, "champion", ver)
        shutil.copy2(os.path.join(champ, "YaneuraOu-NNUE"), eng)
        link = os.path.join(eng, "eval")
        if os.path.lexists(link):
            os.remove(link)
        os.symlink(os.path.realpath(os.path.join(champ, "eval")), link)
        with open(os.path.join(env.ROOT, "config", "gensfen-engine_options.txt")) as f:
            lines = [line for line in f.read().splitlines() if line.strip()]
        with open(os.path.join(champ, "options.json")) as f:
            opts = json.load(f)
        # 教師は探索の結果で作る。定跡つきのチャンピオンでも定跡を切る（定跡に当たると探索せずに手を返すため）
        opts = {**opts, "USI_OwnBook": "false", "BookFile": "no_book"}
        lines = [line for line in lines if line.split()[0] not in opts] + [f"{k} {v}" for k, v in opts.items()]
        with open(os.path.join(eng, "engine_options.txt"), "w") as f:
            f.write("\n".join(lines) + "\n")
        settings = {"START_SFENS_PATH": os.path.join(env.ROOT, "positions", "start_sfens_ply24.txt"), "MAX_GAME_PLY": 320, "NODES": nodes,
                    "ENGINE_SETTING": [{"path": os.path.join(eng, "YaneuraOu-NNUE"), "name": ver, "multi": os.cpu_count()}]}
        with open(os.path.join(d, "settings", "gensfen-settings.json5"), "w") as f:
            json.dump(settings, f, indent=1)
        return d

    def run_gensfen(self, p):
        env = self.env
        st = self.stage(p)
        done = p["data"].get("stage_positions", 0)
        remain = st["gensfen_positions"] - done
        rate = p["data"].get("rate") or DEFAULT_RATE * 100000 / st["nodes"]
        n = max(1000, min(remain, int(rate * CHUNK_HOURS * 3600)))
        if env.FAKE:
            p["data"]["stage_positions"] = done + n
        else:
            d = self.prepare_gen(p, st["nodes"])
            t0 = time.time()
            rc = env.sandbox.run([env.PY, os.path.join(env.ROOT, "YOSC", "GenSfen", "gensfen.py"), "--positions", str(n), "--nodes", str(st["nodes"])],
                                 writable=[d], workdir=d, log=os.path.join(d, "gensfen.log"), timeout=(CHUNK_HOURS + 2) * 3600)
            elapsed = time.time() - t0
            self.add_cpu(elapsed)
            if rc != 0:
                raise RuntimeError(f"教師生成が異常終了（{rc}）")
            p["data"]["stage_positions"] = done + n
            p["data"]["positions"] = p["data"].get("positions", 0) + n
            p["data"]["rate"] = n / max(elapsed, 1)
        self.db.event("project", f"プロジェクト{p['id']}: 教師 {p['data']['stage_positions']:,}/{st['gensfen_positions']:,} 局面")
        if p["data"]["stage_positions"] >= st["gensfen_positions"]:
            p["data"]["stage_positions"] = 0
            return self.save(p, state="train")
        self.save(p)

    def run_train(self, p):
        env = self.env
        st = self.stage(p)
        if env.FAKE:
            return self.save(p, state="test")
        d = self.dir(p)
        run = os.path.join(d, f"stage{p['stage']}")
        shutil.rmtree(run, ignore_errors=True)
        os.makedirs(run)
        ver = env.current_version()
        champ = os.path.join(env.ROOT, "champion", ver)
        state = os.path.join(run, "init-state.bin")
        tool, arch, extra = train_format(champ)
        subprocess.run([env.PY, os.path.join(env.ROOT, "tools", tool), os.path.join(champ, "eval", "nn.bin"), state], check=True, capture_output=True)
        with open(os.path.join(champ, "options.json")) as f:
            fv = float(json.load(f).get("FV_SCALE", 24))
        total = p["data"]["positions"]
        settings = {"arch": arch, "teacher": os.path.join(d, "gen", "kif"), "output_folder": os.path.join(run, "ckpt"),
                    "ft_factorizer": False, "wrm_nnue2score": round(8128 / fv, 2), "fv_scale": fv,
                    "lr": st["lr"], "lr_min": st["lr"] / 10, "lr_schedule": "cos",
                    "positions_per_superbatch": SUPERBATCH, "superbatches": max(1, math.ceil(total * st["max_epochs"] / SUPERBATCH)),
                    "max_epochs": 1, "save_rate": 0, "tag": f"project{p['id']}-stage{p['stage']}", **extra}
        conf = os.path.join(run, "settings.json")
        with open(conf, "w") as f:
            json.dump(settings, f, indent=1)
        t0 = time.time()
        # GPUが見えないと動かないので、サンドボックスの外で動かす（BulletOu は手元で作った学習器で、LLMの書いたコードは含まない）
        with open(os.path.join(run, "train.log"), "w") as logf:
            r = subprocess.run([os.path.join(env.ROOT, "BulletOu", "target", "release", "examples", "bulletou"),
                                "--settings-file", conf, "--initial-state", state],
                               cwd=os.path.join(env.ROOT, "BulletOu"), stdout=logf, stderr=subprocess.STDOUT, timeout=2 * 86400, start_new_session=True)
        self.add_cpu(time.time() - t0)
        os.remove(state)
        if r.returncode != 0:
            raise RuntimeError(f"学習が異常終了（{r.returncode}）: {os.path.join(run, 'train.log')}")
        nets = sorted(q for q in glob_nn(os.path.join(run, "ckpt")))
        if not nets:
            raise RuntimeError("学習の結果の nn.bin が無い")
        p["data"]["net"] = nets[-1]
        self.db.event("project", f"プロジェクト{p['id']}: 段階{p['stage'] + 1}の学習が終わった（{total:,} 局面）")
        self.save(p, state="test")

    def run_test(self, p):
        """P4: 候補を内側ループの実験として検定にかける。結論は on_experiment_finished で受け取る。"""
        env = self.env
        eid = self.db.new_experiment_id()
        data = {"route": "normal", "fix": 0, "kind": "eval", "project": p["id"], "eval_src": p["data"].get("net")}
        with self.db.tx() as c:
            c.execute("INSERT INTO experiments(id,idea_id,created,updated,node,base_champion,data) VALUES(?,?,?,?,?,?,?)",
                      (eid, p["idea_id"], env.now(), env.now(), "prepare_eval", env.current_version(), json.dumps(data, ensure_ascii=False)))
        self.db.event("experiment", f"{eid} を開始: プロジェクト{p['id']} 段階{p['stage'] + 1}の候補")
        self.save(p, state="testing")

    def on_experiment_finished(self, exp, result, reason):
        """finish() から呼ばれる。段階の結論で、次の段階へ進むか打ち切るかを決める。"""
        pid = exp["data"].get("project")
        if not pid:
            return
        r = self.db.one("SELECT * FROM projects WHERE id=?", pid)
        if not r or r["state"] != "testing":
            return
        p = dict(r)
        p["data"] = json.loads(p["data"] or "{}")
        with self.db.tx() as c:
            c.execute("UPDATE ideas SET status='in_progress' WHERE id=?", (p["idea_id"],))   # 案はプロジェクトが終わるまで開いたまま
        if result == "adopted":
            p["data"]["adopted"] = p["data"].get("adopted", 0) + 1
            p["data"]["failures"] = 0
        elif result == "rejected":
            p["data"]["failures"] = p["data"].get("failures", 0) + 1
        self.env.notify("プロジェクトの段階の結果", f"{p['data']['title']} 段階{p['stage'] + 1}: {result}（{reason[:200]}）")
        limit = p["data"]["plan"].get("abort_after_failures", 1)
        if p["data"]["failures"] >= limit:
            return self.end(p, "aborted", f"候補が{limit}回続けて棄却された")
        if p["stage"] + 1 >= len(p["data"]["plan"]["stages"]):
            return self.end(p, "done", "全段階が終わった")
        p["data"].pop("net", None)
        self.save(p, state="gensfen", stage=p["stage"] + 1)


def train_format(champ):
    """チャンピオンの評価関数の形式に合う、変換ツール・BulletOu の形式名・追加の設定を返す。"""
    if os.path.exists(os.path.join(champ, "eval", "progress.bin")):
        # NAGISA_V3: 進行度の分類器は固定で、値のネットワークだけを学習する
        return "nagisa2state.py", "SFNN_halfkahm2_1024_15_64_progress8", {
            "sfnn_l1_factorizer": "none", "sfnn_progress_bin": os.path.join(champ, "eval", "progress.bin")}
    return "nn2state.py", "NNUE_halfkp_256x2_32_32", {}


def glob_nn(root):
    """保存された nn.bin（番号のフォルダの中のもの）を返す。"""
    out = []
    for base, _, files in os.walk(root):
        if "nn.bin" in files and re.fullmatch(r"\d+", os.path.basename(base)):
            out.append(os.path.join(base, "nn.bin"))
    return out


def check_plan(r):
    """段階計画が規則を満たすか。問題があれば文字列で返す。"""
    stages = r.get("stages")
    if not isinstance(stages, list) or not 1 <= len(stages) <= 4:
        return "段階は1〜4個"
    days = 0.0
    for s in stages:
        pos, nodes, lr, ep = s.get("gensfen_positions"), s.get("nodes"), s.get("lr"), s.get("max_epochs")
        if not (isinstance(pos, int) and 1_000_000 <= pos <= 200_000_000):
            return f"gensfen_positions が範囲外: {pos}"
        if not (isinstance(nodes, int) and 20_000 <= nodes <= 500_000):
            return f"nodes が範囲外: {nodes}"
        if not (isinstance(lr, (int, float)) and 1e-6 <= lr <= 5e-4):
            return f"lr が範囲外: {lr}"
        if not (isinstance(ep, int) and 1 <= ep <= 4):
            return f"max_epochs が範囲外: {ep}"
        days += pos / (1.3e7 * 100000 / nodes) + TEST_DAYS_PER_STAGE
    if stages[0]["gensfen_positions"] > PILOT_MAX_POSITIONS:
        return f"最初の段階は小さく試す（{PILOT_MAX_POSITIONS:,}局面まで）"
    if days > MAX_DAYS:
        return f"教師の生成と候補の検定で約{days:.0f}日かかる（{MAX_DAYS}日まで）"
    a = r.get("abort_after_failures")
    if not (isinstance(a, int) and a >= 1):
        return "abort_after_failures は1以上の整数"
    return None
