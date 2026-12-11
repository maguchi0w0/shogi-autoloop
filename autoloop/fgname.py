"""Floodgate での登録名（ログイン名）の決め方と、「自分の棋譜か」の判定。名前に関わる決まりはここだけに置く。

2026-11-16 から、登録名は 版ごとに my_engine_<版名>（例: v7-pgo を出すなら my_engine_v7）。それまでは my_engine。
Floodgate のレートは名前ごとに別々に付くので、版ごとに新しいレートになる。
秘密の trip（floodgate.json）はここでは扱わない。名前は秘密ではない。
棋譜ページ（kifu_page.html）の isMe も同じ決まりで書いてある。変えるときは両方を直す。
"""

import re

LEGACY_NAMES = ("my_engine",)     # 2026-11-15 までの名前（古い棋譜とレートの履歴）
PREFIX = "my_engine_"
# shogi-server の決まり（shogi_server/login.rb の good_identifier?: /\A[\w@\-\.]{1,32}\z/、Max_Identifier_Length = 32）。
# ここでは安全側に、英数字と _ と - だけを使う
MAX_LEN = 32


def version_label(version):
    """出す版の名前（例 "v7-pgo"）から、登録名に入れる版名（"v7"）を作る。使えない文字は _ に置き換える。"""
    v = str(version or "").strip()
    if v.endswith("-pgo"):
        v = v[:-len("-pgo")]
    return re.sub(r"[^A-Za-z0-9_-]", "_", v)


def login_name(version):
    """その版をFloodgateに出すときの登録名。作れない（版名が空、長すぎる）ときは ValueError。"""
    label = version_label(version)
    if not label.strip("_-"):
        raise ValueError(f"版名（{version!r}）から登録名を作れません")
    name = PREFIX + label
    if len(name) > MAX_LEN:
        raise ValueError(f"登録名 {name} が長すぎます（{len(name)}文字。Floodgateの上限は{MAX_LEN}文字）")
    return name


def is_me(name):
    """棋譜の N+ / N- の名前が自分か。古い名前は完全一致、新しい名前は接頭辞の前方一致で見る（部分一致では見ない）。"""
    name = str(name or "").strip()
    return name in LEGACY_NAMES or (name.startswith(PREFIX) and len(name) > len(PREFIX))


def csa_names(text):
    """CSA の棋譜の本文から (先手の名前, 後手の名前) を読む。無ければ None。"""
    b = re.search(r"^N\+(.*)$", text, re.M)
    w = re.search(r"^N-(.*)$", text, re.M)
    return (b.group(1).strip() if b else None), (w.group(1).strip() if w else None)


def my_sign(text):
    """CSA の棋譜の本文から、自分の手番（"+" か "-"）を返す。自分の棋譜でなければ None。"""
    black, white = csa_names(text)
    if is_me(black):
        return "+"
    if is_me(white):
        return "-"
    return None
