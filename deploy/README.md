# 自動ループの起動と停止

```
mkdir -p ~/.config/systemd/user logs/autoloop
ln -sf ~/shogi-autoloop/deploy/systemd/shogi-autoloop.service ~/shogi-autoloop/deploy/systemd/shogi-guard.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now shogi-guard shogi-autoloop
```

- 止める: `touch ~/shogi-autoloop/autoloop/STOP`（次の区切りで止まる）。Floodgateだけ止める: `touch ~/shogi-autoloop/FLOODGATE_STOP`
- 再開: STOP を消して `systemctl --user start shogi-autoloop`
- 新しいコードへの入れ替え: `touch ~/shogi-autoloop/autoloop/RESTART`（走っている対局が終わってから、自動で起動し直す。`systemctl restart` は対局を捨てる）
- 状態: `~/shogi-autoloop/loop_status.html` をブラウザで開く。または `.venv/bin/python autoloop/graph.py status`
- ログ: `logs/autoloop/graph.log`、`logs/autoloop/guard.log`、Claudeの入出力は `logs/autoloop/claude/`
- ログアウトしても動かし続けるには `loginctl enable-linger`
- プロジェクトを止める: `touch ~/shogi-autoloop/autoloop/PROJECT_STOP`（新しいジョブを始めなくなる。消すと再開）
- バックアップ: 毎日 `~/shogi-backup` へ。確認は `.venv/bin/python tools/backup.py --verify`

## サンドボックス（bwrap）を systemd の下で動かす（最初に1回、ユーザーが行う）

Ubuntu 24.04以降は、AppArmorが非特権ユーザー名前空間を制限しています。そのため systemd から起動したループの中では、bwrap がサンドボックスを作れません（ビルドが `bwrap: loopback: Failed RTM_NEWADDR` で落ちる）。bwrap だけに許可を出すプロファイルを置きます。

```
sudo cp ~/shogi-autoloop/deploy/apparmor/bwrap /etc/apparmor.d/bwrap
sudo apparmor_parser -r /etc/apparmor.d/bwrap
systemd-run --user --wait --pipe -q bwrap --ro-bind / / --unshare-net -- true && echo OK
```

- ループは10分ごとにサンドボックスが作れるかを確かめます。作れない間はCPUの仕事を止めて通知し、作れるようになると自動で再開します
- 許可するのは `/usr/bin/bwrap` からの名前空間の作成だけです（Ubuntu 23.10より前の既定と同じ）

## 状況ページ

既定ではこのPCからだけ見られる（`http://localhost:8765/`）。同じネットワークのほかのPCから見るときは、`shogi-web.service` の ExecStart に `--host 0.0.0.0` を足し、下の `ufw` の行を実行する。

```
ln -sf ~/shogi-autoloop/deploy/systemd/shogi-web.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now shogi-web
sudo ufw allow from <自分のLAN>/24 to any port 8765 proto tcp   # ファイアウォールの穴あけ（ユーザーが行う）
```

- 見る: `http://<このPCのアドレス>:8765/`（このPCのアドレスが変わったら `ip -4 -br addr` で確認）
- 読み取り専用。プライベートアドレス以外からの接続は断る。Floodgate のレートを1時間ごとに読み、変わったら Discord に知らせる
- ログ: `logs/autoloop/web.log`、レートの記録: `autoloop/state/floodgate_rating.jsonl`
