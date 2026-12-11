"""LLMノードを `claude -p` で動かす起動ラッパー（PLAN.md Phase 7、メタループが触れない領域）。

- 料金がかからないように: APIキー系の環境変数を消し、起動前に認証方法が claude.ai（サブスクリプション）であることを確かめる
- 権限: ノードごとの設定ファイル（config/claude/node-*.json）を --settings で渡し、~/shogi の外の作業用ディレクトリで起動する
  （プロジェクトの .claude/settings.json の許可が混ざらないように）
- 暴走しないように: 手数の上限・壁時計の時間制限・出力サイズの上限
- エラーを「上限」「認証」「その他」に分ける。認証切れは呼び出し側で止めて通知する
"""

import json
import os
import re
import shutil
import subprocess
import time

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
RUN_DIR = os.path.expanduser("~/.cache/shogi-autoloop/run")

# 料金につながる、または認証を差し替えてしまう環境変数（PLAN.md「料金がかからないようにする仕組み」）
SCRUB_ENV = (
    "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "CLAUDE_CODE_OAUTH_TOKEN",
    "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY",
    "AWS_BEARER_TOKEN_BEDROCK", "ANTHROPIC_VERTEX_PROJECT_ID",
)
MODELS = {"fable": "claude-fable-5-2", "opus": "claude-opus-5-5", "sonnet": "claude-sonnet-5-5"}
MAX_OUTPUT = 2_000_000

LIMIT_PAT = re.compile(r"(session limit|weekly limit|usage limit|rate limit|limit reached|resets? at)", re.I)
AUTH_PAT = re.compile(r"(login expired|please run /login|not logged in|invalid api key|authentication|oauth token)", re.I)


class ClaudeError(Exception):
    def __init__(self, kind, message):
        super().__init__(message)
        self.kind = kind  # 'limit' / 'auth' / 'billing' / 'timeout' / 'other'


def claude_bin():
    for p in (os.environ.get("SHOGI_CLAUDE_BIN"), os.path.expanduser("~/.local/bin/claude"), shutil.which("claude")):
        if p and os.path.exists(p):
            return p
    raise ClaudeError("auth", "単体の Claude Code CLI が見つからない（インストールとログインが必要）")


def clean_env():
    env = {k: v for k, v in os.environ.items() if k not in SCRUB_ENV and not k.startswith("CLAUDE_CODE_") and k != "CLAUDECODE"}
    env["DISABLE_AUTOUPDATER"] = "1"
    return env


def auth_status():
    """認証方法を返す。サブスクリプションなら 'claude.ai'。"""
    r = subprocess.run([claude_bin(), "auth", "status"], capture_output=True, text=True, env=clean_env(), timeout=60)
    try:
        return json.loads(r.stdout).get("authMethod", "none")
    except (json.JSONDecodeError, AttributeError):
        return "unknown"


def require_subscription():
    method = auth_status()
    if method != "claude.ai":
        raise ClaudeError("billing", f"認証方法が {method} で、サブスクリプション（claude.ai）ではない。料金がかかるおそれがあるので止める")


def extract_json(text):
    """返答の中のJSONを取り出す（```json ... ``` か、最初の { から最後の } まで）。"""
    m = re.search(r"```json\s*(\{.*?\})\s*```", text, re.S)
    raw = m.group(1) if m else text[text.find("{"): text.rfind("}") + 1]
    return json.loads(raw)


def run(node, prompt, settings, model="opus", max_turns=30, timeout=1800, add_dirs=(), resume=None, log_dir=None):
    """claude -p を1回実行する。戻り値: {'text', 'session_id', 'cost_usd', 'raw'}。失敗は ClaudeError。"""
    require_subscription()
    os.makedirs(RUN_DIR, exist_ok=True)
    workdir = os.path.join(RUN_DIR, node)
    os.makedirs(workdir, exist_ok=True)
    cmd = [claude_bin(), "-p", prompt,
           "--settings", os.path.join(ROOT, "config", "claude", settings),
           "--model", MODELS.get(model, model),
           "--output-format", "json",
           # 読み込む設定はユーザー設定だけ（プロジェクトの .claude/settings.json の許可を混ぜない）。MCPサーバーも使わない
           "--setting-sources", "user", "--strict-mcp-config",
           "--max-turns", str(max_turns)]
    for d in add_dirs:
        cmd += ["--add-dir", os.path.abspath(d)]
    if resume:
        cmd += ["--resume", resume]
    started = time.time()
    p = subprocess.Popen(cmd, cwd=workdir, env=clean_env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         text=True, start_new_session=True)
    try:
        out, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(p.pid, 9)
        p.communicate()
        raise ClaudeError("timeout", f"{node}: {timeout}秒で終わらなかった")
    out = out[:MAX_OUTPUT]
    if log_dir:
        os.makedirs(log_dir, exist_ok=True)
        with open(os.path.join(log_dir, f"{node}-{int(started)}.json"), "w") as f:
            f.write(out)
        if err:
            with open(os.path.join(log_dir, f"{node}-{int(started)}.stderr"), "w") as f:
                f.write(err[:MAX_OUTPUT])
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        text = (out + err)[-2000:]
        kind = "limit" if LIMIT_PAT.search(text) else "auth" if AUTH_PAT.search(text) else "other"
        raise ClaudeError(kind, f"{node}: JSONでない出力（終了コード {p.returncode}）: {text[-500:]}")
    text = data.get("result") or ""
    if data.get("is_error") or p.returncode != 0:
        msg = f"{text} {err}"[-2000:]
        kind = "limit" if LIMIT_PAT.search(msg) else "auth" if AUTH_PAT.search(msg) else "other"
        raise ClaudeError(kind, f"{node}: {msg[-500:]}")
    return {"text": text, "session_id": data.get("session_id"), "cost_usd": data.get("total_cost_usd"), "raw": data}
