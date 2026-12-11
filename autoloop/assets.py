"""資産の取得（PLAN.md Phase 7「大きい施策を自動で流す」）。

設計役（LLM）が書いたURLから、公開されている定跡ファイルを取得して assets/ に置く。
取得と展開はグラフ本体（このファイル）が行い、LLMノードには書き込みもネットワークも増やさない。

守ること:
- 取得元は ASSET_ALLOW で始まるURLだけ。転送先も決めたホストだけ。
- 大きさに上限を置く。展開では、書庫の中のフォルダ構成を使わず、決めた拡張子のファイルだけを名前だけにして置く。
- assets/ は git にもバックアップにも入れない（再配布が禁じられたものがある）。
"""

import hashlib
import http.client
import json
import os
import re
import shutil
import stat
import urllib.error
import urllib.parse
import urllib.request
import zipfile

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
ASSETS = os.environ.get("SHOGI_ASSETS", os.path.join(ROOT, "assets"))

# 取得してよい場所（GitHub の配布物。持ち主ごとに決める）。増やすときは人が決める
ASSET_ALLOW = (
    "https://github.com/yaneurao/YaneuraOu/releases/download/",
    "https://github.com/keinoda/YaneuraOu/releases/download/",
)
REDIRECT_HOSTS = ("github.com", "objects.githubusercontent.com", "release-assets.githubusercontent.com")
MAX_DOWNLOAD = 2 << 30      # 書庫の大きさの上限（2GB）
MAX_EXTRACT = 24 << 30      # 展開後の合計の上限（24GB）
KEEP_EXT = (".db", ".txt", ".md")
BOOK_NAME = "user_book1.db"   # エンジンの BookFile の選択肢にある名前でリンクを作る


class AssetError(Exception):
    pass


class AssetRetry(AssetError):
    """通信の失敗など、時間をおけば直りそうなもの。"""


def allowed(url):
    """取得してよいURLか。https で、決めた場所から始まり、余計な部品（.. や問い合わせ文字列）が無いこと。"""
    if not isinstance(url, str) or len(url) > 400:
        return False
    u = urllib.parse.urlsplit(url)
    if u.scheme != "https" or u.query or u.fragment or "@" in u.netloc or ".." in u.path or "%" in u.path or "\\" in u.path:
        return False
    return any(url.startswith(p) for p in ASSET_ALLOW)


class _Redirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        u = urllib.parse.urlsplit(newurl)
        if u.scheme != "https" or u.hostname not in REDIRECT_HOSTS:
            raise AssetError(f"決めていない場所への転送: {u.hostname}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _download(url, dst):
    opener = urllib.request.build_opener(_Redirect)
    req = urllib.request.Request(url, headers={"User-Agent": "asset-fetch"})
    h = hashlib.sha256()
    size = 0
    try:
        with opener.open(req, timeout=120) as r, open(dst, "wb") as f:
            expect = r.headers.get("Content-Length")
            while True:
                b = r.read(1 << 20)
                if not b:
                    break
                size += len(b)
                if size > MAX_DOWNLOAD:
                    raise AssetError("書庫が上限（2GB）より大きい")
                h.update(b)
                f.write(b)
    except urllib.error.HTTPError as e:
        if e.code in (404, 410, 403):
            raise AssetError(f"取得できない（HTTP {e.code}）") from e
        raise AssetRetry(f"取得に失敗（HTTP {e.code}）") from e
    except (OSError, EOFError, http.client.HTTPException) as e:   # URLError・時間切れ・切断
        raise AssetRetry(f"取得に失敗（{type(e).__name__}: {str(e)[:120]}）") from e
    if expect and expect.isdigit() and int(expect) != size:   # 途中で切れても read は例外を出さない
        raise AssetRetry(f"取得が途中で切れた（{size}/{expect} バイト）")
    return h.hexdigest(), size


def _wanted(name):
    base = os.path.basename(name.replace("\\", "/"))
    return base if base and not base.startswith(".") and base.lower().endswith(KEEP_EXT) else None


def _place(out, base):
    """展開先の名前。フォルダ構成を捨てて置くので、同じ名前の .db が2つあるとどちらを使うか決められない。"""
    dst = os.path.join(out, base)
    if base.lower().endswith(".db") and os.path.lexists(dst):
        raise AssetError(f"書庫の中に同じ名前の定跡が2つある: {base[:80]}")
    return dst


def _extract_zip(path, out):
    total = 0
    with zipfile.ZipFile(path) as z:
        for info in z.infolist():
            base = _wanted(info.filename)
            if info.is_dir() or not base or (info.external_attr >> 16) & 0o170000 == 0o120000:   # リンクは置かない
                continue
            total += info.file_size
            if total > MAX_EXTRACT:
                raise AssetError("展開後の大きさが上限を超える")
            with z.open(info) as src, open(_place(out, base), "wb") as dst:
                shutil.copyfileobj(src, dst, 1 << 20)


def _extract_7z(path, out):
    import py7zr   # 7z の書庫のときだけ使う
    tmp = os.path.join(out, ".x")
    os.makedirs(tmp)
    try:
        with py7zr.SevenZipFile(path) as z:
            entries = [e for e in z.list() if not e.is_directory and _wanted(e.filename)]
            for e in entries:
                if e.filename.startswith(("/", "\\")) or ".." in e.filename.replace("\\", "/").split("/"):
                    raise AssetError(f"書庫の中の名前がおかしい: {e.filename[:80]}")
            if sum(e.uncompressed or 0 for e in entries) > MAX_EXTRACT:
                raise AssetError("展開後の大きさが上限を超える")
            if entries:
                z.extract(path=tmp, targets=[e.filename for e in entries])
        for base_dir, _dirs, files in os.walk(tmp):
            for name in files:
                p = os.path.join(base_dir, name)
                if os.path.islink(p) or not os.path.isfile(p) or not _wanted(name):
                    continue
                os.replace(p, _place(out, name))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


_SFEN = re.compile(rb"sfen [1-9a-zA-Z+/]{10,120} [bw] [0-9a-zA-Z-]{1,40} \d{1,4}\s*$")
_MOVE = re.compile(rb"[1-9a-zA-Z*+]{4,6} [1-9a-zA-Z*+]{3,6}( -?\d{1,6}( \d{1,5}( \d{1,12})?)?)?\s*$")   # 評価値・深さ・回数は省ける


def check_db(path):
    """定跡ファイル（やねうら王のテキスト形式）を1回なめて、行の形を確かめる。戻り値: (sha256, 局面数)。
    Floodgateではサンドボックスの外のエンジンがこのファイルを読むので、決まった形の行だけで出来ていることを確かめておく。"""
    h = hashlib.sha256()
    positions = 0
    with open(path, "rb") as f:
        first = f.readline(600)
        h.update(first)
        if not first.startswith(b"#YANEURAOU-DB"):
            raise AssetError("やねうら王の定跡ファイルの形式ではない")
        prev, n = b"", 1
        while True:
            line = f.readline(400)   # 改行の無い巨大な行を丸ごと読まない
            if not line:
                break
            n += 1
            h.update(line)
            if len(line) >= 400 and not line.endswith(b"\n"):
                raise AssetError(f"定跡ファイルの {n} 行目が長すぎる")
            if line[:5] == b"sfen ":
                positions += 1
                ok = len(line) < 300 and _SFEN.match(line)
                # 必要な局面だけファイルから引く設定（BookOnTheFly）は、局面が文字列の順に並んでいる前提で二分探索する
                key = line[5:].rstrip().rsplit(b" ", 1)[0]
                if ok and key < prev:
                    raise AssetError(f"定跡ファイルの {n} 行目で局面の並び順が崩れている（この形ではファイルから引けない）")
                prev = key
            else:
                ok = len(line) < 100 and (_MOVE.match(line) or not line.strip() or line[:1] == b"#" or line[:2] == b"//")
            if not ok:
                raise AssetError(f"定跡ファイルの {n} 行目が決まった形ではない")
    if positions < 100:
        raise AssetError(f"定跡の局面が少なすぎる（{positions}）")
    return h.hexdigest(), positions


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def verify(book_dir):
    """取得済みの定跡が、取得したときのままかを確かめる。問題があれば文字列、無ければ None。
    重ねたフォルダ（SOURCE.json に layers がある）は、全部の層の中身を確かめる。"""
    try:
        with open(os.path.join(book_dir, "SOURCE.json")) as f:
            info = json.load(f)
        layers = info.get("layers")
        if isinstance(layers, list):
            problem = missing(book_dir)
            if problem:
                return problem
            for path, layer in zip(book_layers(book_dir), layers):
                if _sha256(path) != layer.get("db_sha256"):
                    return f"定跡ファイルの中身が取得したときと違う（{os.path.basename(path)}）"
            return None if _layered_sha(layers) == info.get("db_sha256") else "重ねた定跡の記録（SOURCE.json）が合わない"
        path = os.path.join(book_dir, BOOK_NAME)
        if not os.path.isfile(path):
            return "定跡ファイルが無い"
        return None if _sha256(path) == info.get("db_sha256") else "定跡ファイルの中身が取得したときと違う"
    except (OSError, ValueError, AttributeError) as e:
        return f"定跡の確認ができない: {e}"


def _rmtree(path):
    shutil.rmtree(path, ignore_errors=True)


def fetch_book(url, member=None, license_note=""):
    """定跡の書庫を取得して展開する。戻り値: {'dir', 'file', 'sha256', 'bytes', 'cached'}。
    同じURLを取得済みなら、取得し直さない。問題があれば AssetError。"""
    if not allowed(url):
        raise AssetError("取得してよい場所のURLではない")
    want = os.path.basename(str(member).replace("\\", "/")) if member else None
    # 書庫の中のどの .db を使うかで置き場所を分ける（同じURLでも別の定跡。採用済みの版が指すフォルダは書き換えない）
    out = os.path.join(ASSETS, "books", hashlib.sha256((url + ("\n" + want if want else "")).encode()).hexdigest()[:16])
    src_json = os.path.join(out, "SOURCE.json")
    if os.path.exists(src_json) and os.path.exists(os.path.join(out, BOOK_NAME)):
        try:
            with open(src_json) as f:
                info = json.load(f)
            if all(k in info for k in ("file", "db_sha256", "positions", "bytes", "sha256")):
                return {**info, "dir": out, "cached": True}
        except (OSError, ValueError):
            pass   # 書きかけで止まったなど。取得し直す
    _rmtree(out)
    os.makedirs(out)
    try:
        arc = os.path.join(out, ".archive")
        digest, size = _download(url, arc)
        low = urllib.parse.urlsplit(url).path.lower()
        if low.endswith(".zip"):
            _extract_zip(arc, out)
        elif low.endswith(".7z"):
            _extract_7z(arc, out)
        elif low.endswith(".db"):
            os.replace(arc, os.path.join(out, os.path.basename(low)))
        else:
            raise AssetError("扱える形式（.zip / .7z / .db）ではない")
        if os.path.exists(arc):
            os.remove(arc)
        dbs = sorted((n for n in os.listdir(out) if n.lower().endswith(".db")), key=lambda n: -os.path.getsize(os.path.join(out, n)))
        pick = want if want in dbs else (dbs[0] if len(dbs) == 1 and not want else None)
        if not pick:
            raise AssetError(f"使う定跡ファイル（.db）が決まらない（指定 {want}、書庫の中身 {dbs[:5]}）。複数あるときは member に名前を書く")
        db_sha, positions = check_db(os.path.join(out, pick))
        if pick != BOOK_NAME:
            if os.path.lexists(os.path.join(out, BOOK_NAME)):   # 書庫に同じ名前の別のファイルがあった
                os.replace(os.path.join(out, BOOK_NAME), os.path.join(out, "other-" + BOOK_NAME))
            os.symlink(pick, os.path.join(out, BOOK_NAME))
        for n in os.listdir(out):   # 取得したあとで書き換わらないようにする
            q = os.path.join(out, n)
            if os.path.isfile(q) and not os.path.islink(q):
                os.chmod(q, stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
        info = {"url": url, "sha256": digest, "bytes": size, "file": pick, "db_sha256": db_sha, "positions": positions,
                "license": str(license_note)[:300], "note": "git にもバックアップにも入れない。再配布しない"}
        with open(src_json + ".tmp", "w") as f:
            json.dump(info, f, ensure_ascii=False, indent=1)
        os.replace(src_json + ".tmp", src_json)   # これが置かれて初めて「取得済み」になる
        return {**info, "dir": out, "cached": False}
    except AssetError:
        _rmtree(out)
        raise
    except Exception as e:  # noqa: BLE001  壊れた書庫など。呼ぶ側が種類を気にしなくて済むよう包む
        _rmtree(out)
        raise AssetError(f"展開または確認に失敗（{type(e).__name__}: {str(e)[:160]}）") from e


# ---------------------------------------------------------------------- 定跡を引く・重ねる（2026-11-12）
# やねうら王は、BookFile が user_book1.db のとき、同じフォルダの user_book1-000.db、user_book1-001.db … を
# 番号順に先に引き、どれにも無い局面だけ user_book1.db を引く（book.cpp の get_book_names / find_in_books）。
# 序盤の局面を持たない定跡（途中の局面からしか効かないもの）は、この仕組みで土台の定跡の上に重ねて使う。
# ファイルは結合も改変もせず、新しいフォルダにシンボリックリンクを並べるだけにする。

START_SFEN = "lnsgkgsnl/1r5b1/ppppppppp/9/9/9/PPPPPPPPP/1B5R1/LNSGKGSNL b - 1"
MAX_LAYERS = 8                 # 重ねる層の上限（引くたびに層の数だけファイルを探すので、増やしすぎない）
SAMPLE_VALUE = (100, 800)      # samples が選ぶ局面の、最善手の評価値の範囲（手番の側から見た値）。
#                                低いと設計役が付けた評価値の下限（BookEvalBlackLimit など）で定跡から外れ、高すぎるのは終盤の特殊な局面なので避ける
_HAND_ORDER = "RBGSNLPrbgsnlp"  # 定跡ファイル（やねうら王の出力）の持ち駒の並び: 飛角金銀桂香歩、先手が先
_RANKS = "abcdefghi"


def sfen_key(sfen):
    """局面の sfen（頭の "sfen " や末尾の手数は付いていてもよい）を、定跡ファイルを引くときの形（盤・手番・持ち駒の bytes）にする。
    持ち駒は定跡ファイルの書き方に並べ直す。check_db が確かめている並び順は、この形のバイト順。"""
    if isinstance(sfen, bytes):
        sfen = sfen.decode("ascii")
    p = sfen.split()
    if p and p[0] == "sfen":
        p = p[1:]
    if len(p) < 3 or p[1] not in ("b", "w"):
        raise AssetError(f"sfen の形ではない: {sfen[:80]}")
    hand = p[2]
    if hand != "-":
        counts = {}
        for n, c in re.findall(r"(\d*)([A-Za-z])", hand):
            counts[c] = counts.get(c, 0) + int(n or 1)
        hand = "".join((str(counts[c]) if counts[c] > 1 else "") + c for c in _HAND_ORDER if c in counts) or "-"
    return f"{p[0]} {p[1]} {hand}".encode("ascii")


def flip_key(key):
    """先後を入れ替えた局面（盤を180度回し、駒の持ち主と手番を入れ替える）。FlippedBook=true のエンジンは、この形でも定跡を引く。"""
    board, turn, hand = sfen_key(key).decode("ascii").split(" ")
    rows = ["".join(t.swapcase() for t in reversed(re.findall(r"\+?[A-Za-z]|\d", row))) for row in reversed(board.split("/"))]
    return sfen_key(f"{'/'.join(rows)} {'w' if turn == 'b' else 'b'} {hand.swapcase()}")


def flip_move(move):
    """USI の手を、先後を入れ替えた盤での手にする（7g7f → 3c3d、P*5e → P*5e）。"""
    def sq(s):
        return str(10 - int(s[0])) + _RANKS[8 - _RANKS.index(s[1])]
    if move[1:2] == "*":
        return move[:2] + sq(move[2:4])
    return sq(move[0:2]) + sq(move[2:4]) + move[4:]


def _line_key(line):
    return line[5:].rstrip().rsplit(b" ", 1)[0]


def _read_moves(f):
    """sfen の行の直後から、次の局面の手前までの手を読む。戻り値: [(手, 評価値), ...]（ファイルに書かれた順）。"""
    moves = []
    while True:
        line = f.readline(400)
        if not line or line[:5] == b"sfen ":
            return moves
        p = line.split()
        if len(p) >= 1 and line[:1] != b"#" and line[:2] != b"//":
            try:
                moves.append((p[0].decode("ascii"), int(p[2]) if len(p) >= 3 else 0))
            except ValueError:
                pass


def _next_entry(f, pos):
    """pos 以降で最初に始まる局面の行を探す。戻り値: (行の先頭の位置, 行)。無ければ (None, None)。読み位置は行の直後。"""
    if pos > 0:
        f.seek(pos - 1)
        f.readline(400)   # pos が行の先頭なら直前の改行だけを読み、途中なら行の残りを読み飛ばす
    else:
        f.seek(0)
    while True:
        at = f.tell()
        line = f.readline(400)
        if not line:
            return None, None
        if line[:5] == b"sfen ":
            return at, line


def _find(f, size, key):
    """局面の並んだ .db（開いたファイル）を二分探索して、key の局面の手を返す。無ければ None。"""
    lo, hi = 0, size
    while lo < hi:
        mid = (lo + hi) // 2
        at, line = _next_entry(f, mid)
        if at is None or at >= hi:
            hi = mid
            continue
        k = _line_key(line)
        if k < key:
            lo = at + len(line)
        elif k > key:
            hi = mid
        else:
            return _read_moves(f)
    return None


def book_layers(book_dir):
    """エンジンが引く順に並べた定跡ファイルの一覧（番号つきが先、最後に user_book1.db）。エンジンと同じく、番号が途切れたところで止める。"""
    stem = BOOK_NAME[:-3]
    out = []
    while len(out) < 1000:
        p = os.path.join(book_dir, f"{stem}-{len(out):03d}.db")
        if not os.path.exists(p):
            break
        out.append(p)
    return out + [os.path.join(book_dir, BOOK_NAME)]


class Book:
    """定跡のフォルダ（重ねたものを含む）か .db の一覧を、エンジンと同じ順に引く。読むだけで、ファイルは変えない。"""

    def __init__(self, book_dir=None, files=None, flipped=True):
        self.paths = list(files) if files is not None else book_layers(book_dir)
        self.flipped = flipped
        self.files = [(open(p, "rb"), os.path.getsize(p)) for p in self.paths]
        self.cache = {}

    def close(self):
        for f, _size in self.files:
            f.close()
        self.files = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def find(self, sfen):
        """戻り値: (層の番号, [(手, 評価値), ...]) または None。層の番号は引く順（0 がいちばん上）。
        反転した局面で見つかったときは、手を元の向きに直して返す。"""
        key = sfen_key(sfen)
        if key in self.cache:
            return self.cache[key]
        hit = None
        flipped = flip_key(key) if self.flipped else None
        for i, (f, size) in enumerate(self.files):   # エンジンは、1つの層を素の向き・反転の順に引いてから次の層へ進む
            moves = _find(f, size, key)
            if not moves and flipped is not None:
                moves = _find(f, size, flipped)
                moves = [(flip_move(m), v) for m, v in moves] if moves else None
            if moves:
                hit = (i, moves)
                break
        if len(self.cache) < 500000:
            self.cache[key] = hit
        return hit


def has_position(db, sfen, flipped=True):
    """並んだ .db に、その局面（flipped=True なら先後を入れ替えた形も）が入っているか。"""
    with Book(files=[db], flipped=flipped) as b:
        return b.find(sfen) is not None


def covers_start(book_dir):
    """重ねた全部の層を通して、初期局面が入っているか（Floodgateは必ず初期局面から始まる）。"""
    with Book(book_dir) as b:
        return b.find(START_SFEN) is not None


def samples(db, n, exclude=()):
    """確認用に、その .db に実際に入っている局面と手を、決まった方法で n 個まで抜く。
    ファイルを等間隔に見て、最善手の評価値が SAMPLE_VALUE の範囲の局面を、先手番・後手番が半分ずつになるように選ぶ。
    exclude に .db を渡すと、そこにもある局面を避ける（重ねた層だけにある局面で確かめるため）。
    戻り値: [{'sfen': 手数つきの sfen, 'turn', 'value', 'best': 最善の評価値の手, 'moves': 全部の手}, ...]"""
    size = os.path.getsize(db)
    quota = {b"b": (n + 1) // 2, b"w": n // 2}
    out, seen = [], set()
    tries = max(n, 1) * 200 + 1
    step = 7919 if tries % 7919 else 7907   # 素数ずつ飛ばして、ファイルの全体から散らして見る（同じ並びの近所ばかりにしない）
    with open(db, "rb") as f, Book(files=list(exclude)) as other:
        for i in range(tries):
            if len(out) >= n:
                break
            at, line = _next_entry(f, size * (2 * (i * step % tries) + 1) // (2 * tries))
            if at is None:
                continue
            key = _line_key(line)
            turn = key.split(b" ")[1]
            moves = _read_moves(f)
            if not moves or key in seen or quota.get(turn, 0) <= 0:
                continue
            best = max(v for _m, v in moves)
            if not SAMPLE_VALUE[0] <= best <= SAMPLE_VALUE[1] or other.find(key) is not None:
                continue
            seen.add(key)
            quota[turn] -= 1
            ply = line.rstrip().rsplit(b" ", 1)[1]
            out.append({"sfen": f"{key.decode('ascii')} {max(1, int(ply))}", "turn": turn.decode("ascii"), "value": best,
                        "best": [m for m, v in moves if v == best], "moves": [m for m, _v in moves]})
    return out


def layer_info(book_dir):
    """フォルダの層の一覧（引く順）。層の無い今までのフォルダは1層として返す。
    各要素: {'dir', 'file', 'url', 'db_sha256', 'positions', 'license'}"""
    with open(os.path.join(book_dir, "SOURCE.json")) as f:
        info = json.load(f)
    if isinstance(info.get("layers"), list):
        return [dict(x) for x in info["layers"]]
    return [{"dir": os.path.abspath(book_dir), "file": info["file"], "url": info.get("url"), "db_sha256": info["db_sha256"],
             "positions": info.get("positions"), "license": info.get("license", "")}]


def _layered_sha(layers):
    """重ねた定跡の全体を表す値。各層の中身の sha256 と順番から決まる。"""
    return hashlib.sha256(("layers\n" + "\n".join(str(x.get("db_sha256")) for x in layers)).encode()).hexdigest()


def missing(book_dir):
    """定跡のフォルダに、エンジンが読むはずのファイルが揃っているか（中身は読まない）。問題があれば文字列、無ければ None。"""
    try:
        with open(os.path.join(book_dir, "SOURCE.json")) as f:
            layers = json.load(f).get("layers")
    except (OSError, ValueError, AttributeError):
        layers = None   # 記録が読めないときは、今までと同じくファイルの有無だけを見る
    files = book_layers(book_dir)
    if isinstance(layers, list) and len(files) != len(layers):
        return f"重ねた定跡の層の数が記録と違う（{len(files)} / {len(layers)}）"
    lost = [os.path.basename(p) for p in files if not os.path.isfile(p)]
    return f"定跡ファイルが無い（{'、'.join(lost)}）" if lost else None


def layer_books(over_dir, base_dir):
    """over_dir の定跡を base_dir の定跡の上に重ねたフォルダを作る。戻り値: SOURCE.json の中身に 'dir' と 'cached' を足したもの。
    どちらかが既に重ねたフォルダなら、その層を順に並べ直す（番号を振り直す）。同じ組み合わせを作成済みなら作り直さない。"""
    try:
        layers = layer_info(over_dir) + layer_info(base_dir)
    except (OSError, ValueError, KeyError, AttributeError) as e:
        raise AssetError(f"重ねる定跡の記録（SOURCE.json）が読めない: {e}") from e
    shas = [x.get("db_sha256") for x in layers]
    if len(set(shas)) != len(shas):
        raise AssetError("同じ定跡を二重に重ねようとした")
    if len(layers) > MAX_LAYERS:
        raise AssetError(f"重ねる層が多すぎる（{len(layers)}、上限 {MAX_LAYERS}）")
    targets = [os.path.realpath(os.path.join(x["dir"], x["file"])) for x in layers]
    for t in targets:
        if not os.path.isfile(t):
            raise AssetError(f"重ねる定跡ファイルが無い: {t}")
    digest = _layered_sha(layers)
    out = os.path.join(ASSETS, "books", digest[:16])
    src_json = os.path.join(out, "SOURCE.json")
    if os.path.lexists(out):
        try:
            with open(src_json) as f:
                info = json.load(f)
        except (OSError, ValueError):
            info = None   # 書きかけで止まったなど。作り直す
        if isinstance(info, dict) and not isinstance(info.get("layers"), list):
            raise AssetError(f"重ねた定跡の置き場所に別のものがある: {out}")   # 取得した定跡のフォルダは消さない
        if isinstance(info, dict) and info.get("db_sha256") == digest and missing(out) is None \
                and [os.path.realpath(p) for p in book_layers(out)] == targets:
            return {**info, "dir": out, "cached": True}
        _rmtree(out)
    os.makedirs(out)
    try:
        stem = BOOK_NAME[:-3]
        for i, t in enumerate(targets):
            os.symlink(t, os.path.join(out, BOOK_NAME if i == len(targets) - 1 else f"{stem}-{i:03d}.db"))
        info = {"url": "重ねた定跡（上から）: " + " + ".join(str(x.get("url")) for x in layers), "file": BOOK_NAME, "db_sha256": digest,
                "positions": sum(int(x.get("positions") or 0) for x in layers), "layers": layers,
                "license": " ／ ".join(str(x.get("license") or "") for x in layers)[:600],
                "note": "git にもバックアップにも入れない。再配布しない。番号つきの定跡が先に引かれ、無い局面だけ user_book1.db を引く"}
        with open(src_json + ".tmp", "w") as f:
            json.dump(info, f, ensure_ascii=False, indent=1)
        os.replace(src_json + ".tmp", src_json)   # これが置かれて初めて「作成済み」になる
        return {**info, "dir": out, "cached": False}
    except OSError as e:
        _rmtree(out)
        raise AssetError(f"重ねた定跡のフォルダを作れない: {e}") from e
