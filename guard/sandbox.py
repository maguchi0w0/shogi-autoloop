"""実験のビルドと対局を、bwrap(bubblewrap)のサンドボックスの中で動かす。

- ネットワークなし
- ファイルシステムは読み取り専用。書き込めるのは引数で渡した場所だけ
- 秘密になりうる場所（~/.ssh、~/.claude、~/.config など、floodgate.json）は空にして見えなくする

実験のコード（LLMが書いたもの）が差分検査をすり抜けても、外へ出たり秘密を読んだりできないようにするため。
"""

import os
import subprocess

HOME = os.path.expanduser("~")
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

# 中身を空のtmpfsで隠すディレクトリ（存在するものだけ）
HIDDEN_DIRS = [
    os.path.join(HOME, d) for d in (
        ".ssh", ".claude", ".config", ".gnupg", ".local/share/keyrings", ".mozilla", ".aws", ".docker",
    )
]
# /dev/null で覆って読めなくするファイル（存在するものだけ）
HIDDEN_FILES = [
    os.path.join(ROOT, "floodgate.json"),
    os.path.join(HOME, ".git-credentials"),
    os.path.join(HOME, ".netrc"),
    os.path.join(HOME, ".claude.json"),
]


def bwrap_args(writable=(), workdir=None):
    args = [
        "bwrap",
        "--ro-bind", "/", "/",
        "--dev", "/dev",
        "--proc", "/proc",
        "--tmpfs", "/tmp",
        "--unshare-net",
        "--unshare-pid",
        "--unshare-ipc",
        "--die-with-parent",
        "--new-session",
    ]
    for d in HIDDEN_DIRS:
        if os.path.isdir(d):
            args += ["--tmpfs", d]
    for f in HIDDEN_FILES:
        if os.path.exists(f):
            args += ["--ro-bind", "/dev/null", f]
    for w in writable:
        w = os.path.abspath(w)
        os.makedirs(w, exist_ok=True)
        args += ["--bind", w, w]
    if workdir:
        args += ["--chdir", os.path.abspath(workdir)]
    return args


def run(cmd, writable=(), workdir=None, timeout=None, log=None, env=None):
    """cmd をサンドボックスの中で実行する。戻り値は終了コード（時間切れは -9）。"""
    full = bwrap_args(writable, workdir) + ["--"] + list(cmd)
    out = open(log, "a") if log else subprocess.DEVNULL
    try:
        p = subprocess.Popen(full, stdout=out, stderr=subprocess.STDOUT, env=env, start_new_session=True)
        try:
            return p.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(p.pid, 9)
            p.wait()
            return -9
    finally:
        if log:
            out.close()
