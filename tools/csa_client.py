#!/usr/bin/env python3
"""USIエンジンをCSAプロトコルの対局サーバ(Floodgateなど)につなぐクライアント。

1局ごとにログインし直し、--games 局(0なら無限)指したら終了する。
設定はJSONファイルで渡す(パスワード/tripを含むのでリポジトリには置かない)。

  .venv/bin/python tools/csa_client.py --config floodgate.json
  .venv/bin/python tools/csa_client.py --config floodgate.json --ponder   # 相手の手番中も先読みする
  .venv/bin/python tools/csa_client.py --config floodgate.json --name my_engine_v2   # 設定ファイルの name の代わりにこの名前でログインする
  ... --name my_engine_v2 --rollback-name my_engine_v1   # 異常で直前の版に戻したあとは、この名前でログインする

設定ファイルの例:
  {
    "host": "wdoor.c.u-tokyo.ac.jp", "port": 4081,
    "name": "my_engine", "password": "floodgate-300-10F,<trip>",
    "engine": "YaneuraOu/bin/YaneuraOu-NNUE",
    "options": {"FV_SCALE": "24", "Threads": "18", "USI_Hash": "8192"}
  }
"""

import argparse
import datetime
import json
import os
import queue
import re
import socket
import sys
import threading
import time

import shogi

sys.path.insert(0, os.path.dirname(__file__))
from match import Engine, EngineError, resolve_engine  # noqa: E402

CSA_PIECES = ["", "FU", "KY", "KE", "GI", "KI", "KA", "HI", "OU", "TO", "NY", "NK", "NG", "UM", "RY"]
SFEN_PIECES = {name: shogi.PIECE_SYMBOLS[i] for i, name in enumerate(CSA_PIECES) if name}
HAND_ORDER = ["HI", "KA", "KI", "GI", "KE", "KY", "FU"]
PROMOTE = {"FU": "TO", "KY": "NY", "KE": "NK", "GI": "NG", "KA": "UM", "HI": "RY"}

# サーバ側の通信遅延に備えた余裕。やねうら王の既定値に近い値にしておく。
CLIENT_OPTIONS = {
    "NetworkDelay": "120",
    "NetworkDelay2": "1120",
    "MinimumThinkingTime": "2000",
    "RoundUpToFullSecond": "true",
}


def log(msg):
    print(f"{datetime.datetime.now():%H:%M:%S} {msg}", flush=True)


# ---- 局面・指し手の変換 ----

def csa_square_to_usi(sq):
    return f"{sq[0]}{'abcdefghi'[int(sq[1]) - 1]}"


def usi_square_to_csa(sq):
    return f"{sq[0]}{'abcdefghi'.index(sq[1]) + 1}"


def csa_position_to_sfen(lines):
    """Game_Summary の Position 部分(P1〜P9, P+, P-, 手番)をSFENにする。"""
    rows = {}
    hands = {"+": {}, "-": {}}
    turn = "+"
    for line in lines:
        if len(line) >= 2 and line[0] == "P" and line[1] in "123456789":
            cells = [line[2 + i * 3: 5 + i * 3] for i in range(9)]
            rows[int(line[1])] = cells
        elif line.startswith(("P+", "P-")):
            color = line[1]
            body = line[2:]
            for i in range(0, len(body), 4):
                sq, piece = body[i:i + 2], body[i + 2:i + 4]
                if piece == "AL":
                    raise ValueError("P+00AL 形式は未対応")
                if sq != "00":
                    raise ValueError(f"盤上の駒配置 {line} は未対応")
                hands[color][piece] = hands[color].get(piece, 0) + 1
        elif line in ("+", "-"):
            turn = line
        elif line == "PI":
            return shogi.STARTING_SFEN

    board_parts = []
    for rank in range(1, 10):
        out, empty = "", 0
        for cell in rows[rank]:
            if cell.strip() in ("*", ""):
                empty += 1
                continue
            if empty:
                out += str(empty)
                empty = 0
            sym = SFEN_PIECES[cell[1:3]]
            out += sym.upper() if cell[0] == "+" else sym
        if empty:
            out += str(empty)
        board_parts.append(out)

    hand = ""
    for color in "+-":
        for piece in HAND_ORDER:
            n = hands[color].get(piece, 0)
            if n:
                sym = SFEN_PIECES[piece]
                hand += (str(n) if n > 1 else "") + (sym.upper() if color == "+" else sym)
    return f"{'/'.join(board_parts)} {'b' if turn == '+' else 'w'} {hand or '-'} 1"


def csa_move_to_usi(board, csa):
    """'+7776FU' → '7g7f'。成りかどうかは盤上の駒と移動後の駒種を比べて決める。"""
    frm, to, piece = csa[1:3], csa[3:5], csa[5:7]
    if frm == "00":
        return f"{SFEN_PIECES[piece].upper()}*{csa_square_to_usi(to)}"
    usi_from = csa_square_to_usi(frm)
    before = board.piece_type_at(shogi.SQUARE_NAMES.index(usi_from))
    promote = CSA_PIECES[before] != piece
    return f"{usi_from}{csa_square_to_usi(to)}{'+' if promote else ''}"


def usi_move_to_csa(board, usi):
    """'7g7f' → '+7776FU'。boardは指す前の局面。"""
    sign = "+" if board.turn == shogi.BLACK else "-"
    move = shogi.Move.from_usi(usi)
    if move.drop_piece_type:
        return f"{sign}00{usi_square_to_csa(usi[2:4])}{CSA_PIECES[move.drop_piece_type]}"
    name = CSA_PIECES[board.piece_type_at(move.from_square)]
    if move.promotion:
        name = PROMOTE[name]
    return f"{sign}{usi_square_to_csa(usi[0:2])}{usi_square_to_csa(usi[2:4])}{name}"


# ---- サーバとの通信 ----

class Connection:
    def __init__(self, host, port, keepalive):
        self.sock = socket.create_connection((host, port), timeout=30)
        self.sock.settimeout(None)
        self.lines = queue.Queue()
        self.lock = threading.Lock()
        self.last_send = time.time()
        self.closed = False
        threading.Thread(target=self._reader, daemon=True).start()
        threading.Thread(target=self._keepalive, args=(keepalive,), daemon=True).start()

    def _reader(self):
        buf = b""
        try:
            while True:
                data = self.sock.recv(4096)
                if not data:
                    break
                buf += data
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    line = line.decode("utf-8", "replace").rstrip("\r")
                    if line:
                        self.lines.put(line)
        except OSError:
            pass
        self.closed = True
        self.lines.put(None)

    def _keepalive(self, interval):
        # CSAプロトコルでは空行がキープアライブ。30秒以上の間隔をあけて送る。
        while not self.closed:
            time.sleep(5)
            if time.time() - self.last_send >= interval:
                try:
                    self.send("", quiet=True)
                except OSError:
                    return

    def send(self, line, quiet=False):
        with self.lock:
            self.sock.sendall((line + "\n").encode())
            self.last_send = time.time()
        if not quiet:
            log(f"> {line if not line.startswith('LOGIN') else 'LOGIN ...'}")

    def recv(self, timeout=None):
        try:
            line = self.lines.get(timeout=timeout)
        except queue.Empty:
            return ""
        if line is None:
            raise ConnectionError("server closed connection")
        return line

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


def parse_summary(conn):
    """BEGIN Game_Summary 〜 END Game_Summary を読む。"""
    summary = {"position": [], "moves": []}
    section = None
    while True:
        line = conn.recv()
        log(f"< {line}")
        if line == "END Game_Summary":
            return summary
        if line.startswith("BEGIN "):
            section = line[6:]
            continue
        if line.startswith("END "):
            section = None
            continue
        if section == "Position":
            if line[0] in "+-" and len(line) >= 7 and line[1].isdigit():
                summary["moves"].append(line)  # 途中局面からの再開
            else:
                summary["position"].append(line)
        elif ":" in line:
            k, _, v = line.partition(":")
            summary.setdefault(section or "", {})[k] = v
        summary.setdefault("raw", []).append(line)


# ---- 探索の開始と結果の受け取り（先読みのために、開始と待ちを分ける） ----

def start_search(engine, sfen, moves, go_cmd):
    engine.send(f"position sfen {sfen}" + (" moves " + " ".join(moves) if moves else ""))
    engine.send(go_cmd)


def wait_best(engine, timeout):
    """bestmove を待つ。戻り値: (指し手, 予想する相手の手か None, 評価値の文字列か None)。"""
    lines = engine._until("bestmove", timeout)
    score = None
    for line in reversed(lines):
        if line.startswith("info") and " score " in line:
            t = line.split()
            i = t.index("score")
            score = f"{t[i + 1]} {t[i + 2]}"
            break
    t = lines[-1].split()
    guess = t[3] if len(t) >= 4 and t[2] == "ponder" else None
    return t[1], guess, score


def stop_ponder(engine):
    """先読みをやめさせ、その bestmove を読み捨てる。"""
    try:
        engine.send("stop")
        engine._until("bestmove", 15)
    except EngineError as e:
        log(f"先読みを止められなかった: {e}")
        engine.failed = True


def legal_usi(board, usi):
    try:
        return shogi.Move.from_usi(usi) in board.legal_moves
    except (ValueError, IndexError, KeyError):
        return False


def play_one_game(cfg, engine, ponder=False):
    pondering, hit = None, False   # finally から見えるように先に置く
    conn = Connection(cfg["host"], cfg.get("port", 4081), cfg.get("keepalive", 40))
    try:
        conn.send(f"LOGIN {cfg['name']} {cfg['password']}")
        line = conn.recv(timeout=30)
        log(f"< {line}")
        if not line.endswith(" OK"):
            raise ConnectionError(f"login failed: {line}")

        log("対局待ち...")
        while True:
            line = conn.recv()
            if line == "BEGIN Game_Summary":
                break
            log(f"< {line}")
        s = parse_summary(conn)
        info, times = s.get("", {}), s.get("Time", {})
        my_sign = info["Your_Turn"]
        game_id = info.get("Game_ID", "unknown")
        unit = times.get("Time_Unit", "1sec")
        scale = {"1sec": 1000, "1min": 60000}.get(unit, 1)
        if unit.endswith("msec"):
            scale = 1
        total = int(times.get("Total_Time", 0)) * scale
        byoyomi = int(times.get("Byoyomi", 0)) * scale
        increment = int(times.get("Increment", 0)) * scale
        remain = {"+": total, "-": total}

        start_sfen = csa_position_to_sfen(s["position"])
        board = shogi.Board(start_sfen)
        usi_moves = []
        for m in s["moves"]:
            mv, _, t = m.partition(",T")
            usi = csa_move_to_usi(board, mv)
            board.push_usi(usi)
            usi_moves.append(usi)
            remain[mv[0]] -= int(t or 0) * scale - increment

        log(f"対局 {game_id}: {info.get('Name+')} vs {info.get('Name-')}  手番 {my_sign}  "
            f"持ち時間 {total // 1000}秒 秒読み {byoyomi // 1000}秒 加算 {increment // 1000}秒")
        # Floodgateの規定（B8、2026-11-03 初局のGame_Summaryで確認: Max_Moves:512、Declaration:Jishogi 1.1）をエンジンに伝える
        max_moves = int(info.get("Max_Moves") or times.get("Max_Moves") or 0)
        if max_moves:
            engine.send(f"setoption name MaxMovesToDraw value {max_moves}")
        if str(info.get("Declaration", "")).startswith("Jishogi"):
            engine.send("setoption name EnteringKingRule value CSARule27")  # CSAの入玉宣言法（27点法）
        engine.new_game()
        conn.send("AGREE")
        while True:
            line = conn.recv()
            log(f"< {line}")
            if line.startswith("START"):
                break
            if line.startswith("REJECT"):
                return None

        record = [f"N+{info.get('Name+')}", f"N-{info.get('Name-')}", f"$EVENT:{game_id}"] + s["position"]
        result = None
        pending_eval = None  # 自分の手のエコーが来たら棋譜に書く評価値
        sent = False         # 自分の手を送って、サーバからのエコーを待っている
        guess = None         # エンジンが予想した相手の手（エコーのあとで先読みを始める）
        pondering = None     # 先読み中の相手の手
        hit = False          # 予想が当たって ponderhit を送った（bestmove を待つだけ）
        hits = misses = 0

        def go_cmd(prefix="go"):
            return (f"{prefix} btime {max(remain['+'], 0)} wtime {max(remain['-'], 0)}"
                    + (f" byoyomi {byoyomi}" if byoyomi else "")
                    + (f" binc {increment} winc {increment}" if increment else ""))

        while True:
            side = "+" if board.turn == shogi.BLACK else "-"
            if side == my_sign and not sent:
                try:
                    if engine.failed:
                        # 先読みを止められなかったエンジンには、次の go を送らない（古い bestmove を自分の手として送らないため）
                        raise EngineError("先読みの停止に失敗したあとなので使わない")
                    if not hit:
                        start_search(engine, start_sfen, usi_moves, go_cmd())
                    best, guess, score = wait_best(engine, (remain[side] + byoyomi + increment) / 1000 + 30)
                except EngineError as e:
                    log(f"エンジン異常: {e}  投了します")
                    engine.failed = True
                    best, guess, score = "resign", None, None
                hit = False
                sent = True
                if best == "resign":
                    conn.send("%TORYO")
                elif best == "win":
                    conn.send("%KACHI")
                else:
                    conn.send(usi_move_to_csa(board, best))
                    if score:
                        log(f"  評価値 {score}")
                        pending_eval = score_to_black_cp(score, my_sign)

            # サーバから手(自分の手のエコーを含む)か終局の通知を待つ
            line = conn.recv()
            log(f"< {line}")
            if line[0] in "+-" and len(line) >= 7 and line[1].isdigit():
                mv, _, t = line.partition(",T")
                used = int(t or 0) * scale
                remain[mv[0]] += increment - used
                usi = csa_move_to_usi(board, mv)
                board.push_usi(usi)
                usi_moves.append(usi)
                record.append(line.split(",")[0])
                record.append(f"T{t}")
                if mv[0] == my_sign and pending_eval is not None:
                    record.append(f"'** {pending_eval}")
                    pending_eval = None
                if mv[0] == my_sign:
                    sent = False
                    # 自分の手が盤に入った。予想した相手の手を指した局面で、相手の手番のあいだ先読みする
                    if ponder and guess and not engine.failed and legal_usi(board, guess):
                        try:
                            start_search(engine, start_sfen, usi_moves + [guess], go_cmd("go ponder"))
                            pondering = guess
                        except EngineError as e:
                            log(f"先読みを始められなかった: {e}")
                            engine.failed = True
                    guess = None
                elif pondering:
                    if usi == pondering:
                        try:
                            engine.send("ponderhit")
                            hit = True
                            hits += 1
                        except EngineError as e:
                            log(f"エンジン異常: {e}")
                            engine.failed = True
                    else:
                        stop_ponder(engine)
                        misses += 1
                    pondering = None
            elif line.startswith("%"):
                record.append(line.split(",")[0])
            elif line.startswith("#"):
                if pondering or hit:
                    stop_ponder(engine)
                    pondering, hit = None, False
                # '#RESIGN' などの理由の後に '#WIN' / '#LOSE' / '#DRAW' / '#CENSORED' が来る
                reasons = [line]
                while line not in ("#WIN", "#LOSE", "#DRAW", "#CENSORED"):
                    line = conn.recv()
                    log(f"< {line}")
                    if line.startswith("%"):
                        record.append(line.split(",")[0])
                    else:
                        reasons.append(line)
                result = line
                record.append(f"'{' '.join(reasons)}")
                break

        engine.gameover({"#WIN": "win", "#LOSE": "lose"}.get(result, "draw"))
        engine.last_reasons = reasons
        try:
            conn.send("LOGOUT")
        except OSError:
            pass
        save_record(cfg, game_id, record)
        log(f"終局: {result}  ({len(usi_moves)}手)" + (f"  先読み: 当たり {hits} 外れ {misses}" if ponder else ""))
        return result
    finally:
        if pondering or hit:
            # 通信が切れたときなど、先読みを動かしたまま抜けない
            stop_ponder(engine)
        conn.close()


MATE_CP = 30000


def score_to_black_cp(score, my_sign):
    """USIの 'cp 30' / 'mate 5' / 'mate -3'(手番側から見た値) を先手から見た評価値にする。
    詰みは ±30000 で表す。棋譜には "'** 値" のコメント行として残す。"""
    kind, value = score.split()
    if kind == "mate":
        v = -MATE_CP if value.startswith("-") else MATE_CP
    else:
        v = int(value)
    return v if my_sign == "+" else -v


def save_record(cfg, game_id, record):
    out_dir = cfg.get("record_dir", "games")
    os.makedirs(out_dir, exist_ok=True)
    safe = "".join(c if c.isalnum() or c in "-_+" else "_" for c in game_id)
    with open(os.path.join(out_dir, f"{safe}.csa"), "w") as f:
        f.write("V2.2\n" + "\n".join(record) + "\n")


def start_engine(cfg, engine_dir, ponder=False):
    """エンジンを起動する。engine_dir（champion/floodgate-engine など）があれば、設定ファイルの engine より優先する。"""
    if engine_dir:
        path, champ_opts = resolve_engine(os.path.realpath(engine_dir))
    else:
        path, champ_opts = cfg["engine"], {}
    # 通信遅延の余裕 → 設定ファイルの options（スレッド数・Hash など）→ チャンピオンの options.json の順に上書き
    options = {**CLIENT_OPTIONS, **cfg.get("options", {}), **champ_opts}
    if ponder:
        options["USI_Ponder"] = "true"   # 先読みが当たる前提の時間配分にする（やねうら王の timeman）
    engine = Engine(path, options, os.path.basename(os.path.dirname(path)) if engine_dir else os.path.basename(path))
    engine.failed = False
    engine.last_reasons = []
    log(f"エンジン起動: {os.path.realpath(path)}")
    return engine


def healthy(engine):
    """isready が10秒以内に返るか。"""
    try:
        engine.send("isready")
        engine._until("readyok", 10)
        return True
    except EngineError:
        return False


def rollback(engine_dir):
    """Floodgateに出す版を、直前のチャンピオン（meta.json の parent）に戻す。戻せたら版の名前を返す。"""
    if not engine_dir:
        return None
    real = os.path.realpath(engine_dir)
    try:
        with open(os.path.join(real, "meta.json")) as f:
            parent = json.load(f).get("parent")
    except (OSError, ValueError):
        return None
    if not parent or not os.path.isdir(os.path.join(os.path.dirname(real), parent)):
        return None
    tmp = engine_dir + ".tmp"
    if os.path.lexists(tmp):
        os.remove(tmp)
    os.symlink(parent, tmp)
    os.replace(tmp, engine_dir)
    return parent


def check_name(name, what="--name"):
    """ログインする名前が、サーバが受け付ける形かを確かめる（shogi-server の login.rb の good_identifier?）。だめなら接続せずに終わる。"""
    if not isinstance(name, str) or not re.fullmatch(r"[\w@.-]{1,32}", name, re.A):
        raise SystemExit(f"{what} {name!r} はサーバが受け付けない名前です（英数字と _ - @ . で32文字まで）")
    return name


def load_config(path, name=None):
    """設定ファイルを読む。name を渡すと、設定ファイルの name の代わりに使う（設定ファイルは書き換えない）。
    空の名前は「省いた」とは見なさず、断る（黙って設定ファイルの名前でログインしないように）。"""
    with open(path) as f:
        cfg = json.load(f)
    if name is not None:
        cfg["name"] = check_name(name)
    return cfg


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", required=True)
    ap.add_argument("--games", type=int, default=1, help="指す局数。0なら止めるまで続ける")
    ap.add_argument("--engine-dir", default=None,
                    help="チャンピオンのフォルダ（例 champion/floodgate-engine）。設定ファイルの engine より優先")
    ap.add_argument("--stop-file", default=None, help="このファイルがあれば、対局の切れ目で止まる")
    ap.add_argument("--max-losing-streak", type=int, default=10, help="この数だけ続けて負けたら止めて知らせる")
    ap.add_argument("--ponder", action="store_true", help="相手の手番中に、予想した手の先を読む（go ponder / ponderhit）")
    ap.add_argument("--name", default=None, help="ログインする名前。省くと設定ファイルの name。パスワード（trip）は設定ファイルのまま")
    ap.add_argument("--rollback-name", default=None,
                    help="異常で直前のチャンピオンに戻したあとにログインする名前（名前に版を入れているとき、戻した版の名前にする）。省くと名前は変えない")
    args = ap.parse_args()

    cfg = load_config(args.config, args.name)
    if args.rollback_name is not None:
        check_name(args.rollback_name, "--rollback-name")
    log(f"ログイン名: {cfg['name']}")
    engine = start_engine(cfg, args.engine_dir, args.ponder)

    played, stats, streak, incidents = 0, {}, 0, 0
    exit_code = 0
    try:
        while args.games == 0 or played < args.games:
            if args.stop_file and os.path.exists(args.stop_file):
                log(f"{args.stop_file} があるので止めます")
                break
            if not healthy(engine):
                log("エンジンが応答しないので起動し直します")
                engine.quit()
                engine = start_engine(cfg, args.engine_dir, args.ponder)
            try:
                result = play_one_game(cfg, engine, args.ponder)
            except (ConnectionError, OSError) as e:
                log(f"通信エラー: {e}  30秒後に再接続します")
                time.sleep(30)
                continue
            if result is None:
                continue
            played += 1
            stats[result] = stats.get(result, 0) + 1
            log(f"通算 {played}局: {stats}")
            # 回路遮断: 自分の時間切れ・反則・エンジンの異常
            reasons = " ".join(engine.last_reasons)
            incident = engine.failed or (result == "#LOSE" and ("#TIME_UP" in reasons or "#ILLEGAL_MOVE" in reasons))
            if incident:
                incidents += 1
                log(f"異常を検出（{reasons or 'エンジンの異常'}）: {incidents}回目")
                prev = rollback(args.engine_dir) if incidents == 1 else None
                if prev:
                    log(f"直前のチャンピオン {prev} に戻して続けます")
                    if args.rollback_name is not None and args.rollback_name != cfg["name"]:
                        # 名前に版を入れているので、戻した版の結果が前の版の名前（レート）に混ざらないようにする。対局ごとにログインし直すので次の局から効く
                        cfg["name"] = args.rollback_name
                        log(f"ログイン名を {cfg['name']} に変えます")
                    engine.quit()
                    engine = start_engine(cfg, args.engine_dir, args.ponder)
                else:
                    log("異常が続いた（または戻す版が無い）ので止めます")
                    exit_code = 3
                    break
            elif engine.failed is False and not healthy(engine):
                engine.quit()
                engine = start_engine(cfg, args.engine_dir, args.ponder)
            streak = streak + 1 if result == "#LOSE" else 0
            if streak >= args.max_losing_streak:
                log(f"{streak}連敗したので止めます")
                exit_code = 4
                break
            time.sleep(cfg.get("interval", 5))
    except KeyboardInterrupt:
        log("中断しました")
    finally:
        engine.quit()
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
