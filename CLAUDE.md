# 将棋AI 自動強化ループ

## 言語
- ユーザーへの返信・説明・ドキュメント・コメントは日本語で書く。

## 参照
- 使い方と再現手順: [README.md](README.md)
- 設計と決定の記録: [PLAN.md](PLAN.md)（Phase 7 が自動ループの設計）
- 常駐の起動と停止: [deploy/README.md](deploy/README.md)

## 決まり
- `floodgate.json`（trip）と `config/discord_webhook.url` は読まない・表示しない・コミットしない。
- 評価関数・定跡・学習済みモデルはコミットもアップロードもしない（再配布が禁じられたものがある）。
- `guard/`・`config/claude/`・`config/match_profiles.json` など、監督役が守るファイルを変えるときは、先にユーザーに確かめる。
  変えたあとは `.venv/bin/python guard/supervisor.py --write-manifest` で一覧を作り直す。
- 採用の判定は対局の統計（`guard/judge.py`）だけで行う。LLM の意見で採用しない。
- Floodgate への接続と、常駐サービスの起動は、ユーザーの了承を得てから行う。
