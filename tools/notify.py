#!/usr/bin/env python3
"""通知: デスクトップ通知と Discord（Webhook）に送る。

- Webhook の URL は config/discord_webhook.url（権限600、git に入れない）。無ければ Discord には送らない
- 送れなくても例外は出さない（自動ループを止めないため）。成功したら True
- 秘密（Floodgate の trip、Webhook の URL）は本文に入れない。呼び出し側も入れないこと

使い方（対話中の Claude からの報告にも使う）:
  .venv/bin/python tools/notify.py "題名" "本文" [--file 報告.html ...]
"""

import argparse
import json
import mimetypes
import os
import subprocess
import sys
import urllib.request
import uuid

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
WEBHOOK_FILE = os.path.join(ROOT, "config", "discord_webhook.url")
MAX_CONTENT = 2000                 # Discord の本文の上限
MAX_FILE = 10 * 1024 * 1024        # 添付1つの上限（Webhook の既定）


def desktop(title, body="", app="将棋AI"):
    try:
        subprocess.run(["notify-send", "-a", app, title, body], timeout=10, capture_output=True)
    except Exception:
        pass


def discord(title, body="", files=(), username="将棋AI"):
    try:
        with open(WEBHOOK_FILE) as f:
            url = f.read().strip()
    except OSError:
        return False
    content = f"**{title}**" + (f"\n{body}" if body else "")
    if len(content) > MAX_CONTENT:
        content = content[:MAX_CONTENT - 20] + "\n…（省略）"
    payload = {"username": username, "content": content}
    files = [p for p in files if os.path.isfile(p) and os.path.getsize(p) <= MAX_FILE][:10]
    boundary = uuid.uuid4().hex
    parts = [(f'--{boundary}\r\nContent-Disposition: form-data; name="payload_json"\r\n'
              f"Content-Type: application/json\r\n\r\n").encode() + json.dumps(payload, ensure_ascii=False).encode() + b"\r\n"]
    for i, p in enumerate(files):
        ctype = mimetypes.guess_type(p)[0] or "application/octet-stream"
        with open(p, "rb") as f:
            data = f.read()
        parts.append((f'--{boundary}\r\nContent-Disposition: form-data; name="files[{i}]"; filename="{os.path.basename(p)}"\r\n'
                      f"Content-Type: {ctype}\r\n\r\n").encode() + data + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    req = urllib.request.Request(url, data=b"".join(parts), method="POST",
                                 headers={"Content-Type": f"multipart/form-data; boundary={boundary}",
                                          "User-Agent": "shogi-notify/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return 200 <= r.status < 300
    except Exception as e:
        # URL を含みうるので、例外の文面はそのまま出さない
        print(f"Discord への通知に失敗: {type(e).__name__} {getattr(e, 'code', '')}", file=sys.stderr)
        return False


def send(title, body="", files=(), app="将棋AI"):
    """デスクトップと Discord の両方に送る。Discord に届いたら True。"""
    desktop(title, body, app)
    return discord(title, body, files, username=app)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("title")
    ap.add_argument("body", nargs="?", default="")
    ap.add_argument("--file", action="append", default=[], help="添付するファイル（HTMLの報告など）。複数可")
    ap.add_argument("--app", default="将棋AI", help="送り主の名前")
    args = ap.parse_args()
    sys.exit(0 if send(args.title, args.body, args.file, args.app) else 1)


if __name__ == "__main__":
    main()
