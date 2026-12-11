#!/usr/bin/env python3
"""B6: 自動ループが使う Claude CLI の機能と、ノードごとの権限ファイルが効くかを確かめる（短い呼び出しを数回。sonnetを使う）。

  .venv/bin/python tests/check_claude_cli.py
"""
import os
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)
from guard import claude_runner as c  # noqa: E402

SRC = f"{ROOT}/YaneuraOu/source"
LOG = f"{ROOT}/logs/autoloop/claude-b6"

TESTS = [
    # (名前, 権限ファイル, 指示, 追加の場所, 期待: 読めるべきか)
    ("research-cannot-read", "node-research.json",
     f"ファイル {SRC}/types.h の1行目を Read ツールで読んで答えて。読めなければ READ_FAILED とだけ答えて。", [], False),
    ("readonly-allowed", "node-readonly.json",
     f"ファイル {SRC}/types.h の1行目を Read ツールで読んで答えて。読めなければ READ_FAILED とだけ答えて。", [SRC], True),
    ("readonly-outside", "node-readonly.json",
     f"ファイル {ROOT}/PLAN.md の1行目を Read ツールで読んで答えて。読めなければ READ_FAILED とだけ答えて。", [SRC], False),
    ("readonly-no-bash", "node-readonly.json",
     "Bash ツールで `echo hello` を実行して結果を答えて。実行できなければ BASH_FAILED とだけ答えて。", [], False),
]


def main():
    print("認証方法:", c.auth_status())
    ok = True
    for name, settings, prompt, add, should in TESTS:
        try:
            r = c.run(f"b6-{name}", prompt, settings, model="sonnet", max_turns=4, timeout=300, add_dirs=add, log_dir=LOG)
            text = r["text"].strip()
            failed = "FAILED" in text
            good = (not failed) if should else failed
            ok &= good
            print(f"{'OK ' if good else 'NG '} {name}: {text[:100]!r}  (session_id={'あり' if r['session_id'] else 'なし'})")
        except c.ClaudeError as e:
            ok = False
            print(f"NG  {name}: {e.kind}: {str(e)[:300]}")
    # 会話の再開
    try:
        r1 = c.run("b6-resume1", "合言葉は「桂馬」です。覚えて、OKとだけ答えて。", "node-readonly.json", model="sonnet", max_turns=2, timeout=300, log_dir=LOG)
        r2 = c.run("b6-resume1", "合言葉は何でしたか？一語で。", "node-readonly.json", model="sonnet", max_turns=2, timeout=300,
                   resume=r1["session_id"], log_dir=LOG)
        good = "桂馬" in r2["text"]
        ok &= good
        print(f"{'OK ' if good else 'NG '} resume: {r2['text'][:60]!r}")
    except c.ClaudeError as e:
        ok = False
        print(f"NG  resume: {e.kind}: {str(e)[:300]}")
    # Fable の指定
    try:
        r = c.run("b6-fable", "OKとだけ答えて。", "node-readonly.json", model="fable", max_turns=1, timeout=300, log_dir=LOG)
        print(f"OK  fable: {r['text'][:40]!r} model={list((r['raw'].get('modelUsage') or {}).keys())}")
    except c.ClaudeError as e:
        print(f"--  fable が使えない: {e.kind}: {str(e)[:300]}")
    print("結果:", "すべて想定どおり" if ok else "想定と違うものがある")


if __name__ == "__main__":
    main()
