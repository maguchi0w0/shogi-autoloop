"""相互レビュー（PR と XR で共用、PLAN.md Phase 7）。

審査役が新しい文脈で独立に審査し、判定役がまとめる。権限は読むだけ（node-readonly.json）。
Fable が使えないときは Opus で代え、通知する。結果はすべて autoloop/state/meta/ に残す。
"""

import json
import os
import time

SEVERITIES = ("ok", "minor", "critical")


def panel(env, call_json, kind, target, materials, roles, log_name):
    """戻り値: {'verdict': 'approve'|'fix'|'reject', 'reason', 'fixes', 'reviews'}"""
    ctx = env.write_ctx(f"review-{log_name}", **materials)
    reviews = []
    for name, model, role in roles:
        prompt = env.read_prompt("review", kind=kind, role_name=name, role=role, ctx=ctx, input=target)
        r = with_fallback(env, call_json, f"review-{log_name}", prompt, model, "severity")
        sev = r.get("severity") if r.get("severity") in SEVERITIES else "critical"  # 形が違えば安全側に倒す
        reviews.append({"role": name, "model": model, "severity": sev, "findings": r.get("findings", []), "summary": r.get("summary", "")})
    prompt = env.read_prompt("arbiter", kind=kind, input=target, reviews=reviews)
    a = with_fallback(env, call_json, f"arbiter-{log_name}", prompt, "fable", "verdict")
    verdict = a.get("verdict") if a.get("verdict") in ("approve", "fix", "reject") else "reject"
    # 1体でも重大な問題を挙げたら承認しない（判定役の答えより優先する）
    if verdict == "approve" and any(r["severity"] == "critical" for r in reviews):
        verdict = "fix"
    result = {"verdict": verdict, "reason": str(a.get("reason", ""))[:1000], "fixes": a.get("fixes", []), "reviews": reviews}
    d = os.path.join(env.STATE, "meta")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, f"{log_name}-{int(time.time())}.json"), "w") as f:
        json.dump({"kind": kind, "target": target, **result}, f, ensure_ascii=False, indent=1)
    return result


def with_fallback(env, call_json, node, prompt, model, key):
    try:
        return call_json(node, prompt, "node-readonly.json", model, key, max_turns=30, timeout=2400)
    except env.ClaudeError as e:
        # Fable だけが上限に当たったときも Opus で代える（上限で全体を待たせない。Opus も上限なら、そこで上限として扱われる）
        if model != "fable" or e.kind not in ("other", "limit"):
            raise
        if e.kind == "limit":
            # 先に Opus で行い、できたときだけ知らせる（Opus も上限なら、そのまま上限として待つ。待つたびに通知しない）
            r = call_json(node, prompt, "node-readonly.json", "opus", key, max_turns=30, timeout=2400)
            env.db.event("llm", f"Fable が上限だったので Opus で代えた: {node}")
            env.notify("Fable が上限でした", f"{node} を Opus で行いました")
            return r
        env.db.event("llm", f"Fable が使えないので Opus で代える: {e}")
        env.notify("Fable が使えませんでした", f"{node} を Opus で行います: {str(e)[:200]}")
        return call_json(node, prompt, "node-readonly.json", "opus", key, max_turns=30, timeout=2400)
