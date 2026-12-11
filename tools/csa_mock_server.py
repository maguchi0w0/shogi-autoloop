#!/usr/bin/env python3
"""csa_client.py の動作確認用の最小CSAサーバ。

2人がログインしたら平手で1局対局させ、指し手の中継・消費時間(秒単位、切り捨て)・
フィッシャールールの時間加算・時間切れ・投了・入玉宣言・最大手数だけを扱う。合法手判定はしない。

  .venv/bin/python tools/csa_mock_server.py --port 4081 --total 60 --inc 2
"""

import argparse
import socket
import threading
import time

INITIAL = """P1-KY-KE-GI-KI-OU-KI-GI-KE-KY
P2 * -HI *  *  *  *  * -KA *
P3-FU-FU-FU-FU-FU-FU-FU-FU-FU
P4 *  *  *  *  *  *  *  *  *
P5 *  *  *  *  *  *  *  *  *
P6 *  *  *  *  *  *  *  *  *
P7+FU+FU+FU+FU+FU+FU+FU+FU+FU
P8 * +KA *  *  *  *  * +HI *
P9+KY+KE+GI+KI+OU+KI+GI+KE+KY
+"""


class Player:
    def __init__(self, sock):
        self.sock = sock
        self.file = sock.makefile("r", encoding="utf-8", newline="\n")
        self.name = None

    def send(self, line):
        self.sock.sendall((line + "\n").encode())

    def recv(self):
        while True:
            line = self.file.readline()
            if not line:
                raise ConnectionError("client closed")
            line = line.rstrip("\r\n")
            if line:  # 空行はキープアライブ
                return line


def run_game(players, args):
    black, white = players
    gid = f"mock-{int(time.time())}"
    for p, turn in ((black, "+"), (white, "-")):
        p.send("BEGIN Game_Summary")
        for line in [
            "Protocol_Version:1.2", "Protocol_Mode:Server", "Format:Shogi 1.0",
            f"Game_ID:{gid}", f"Name+:{black.name}", f"Name-:{white.name}",
            f"Your_Turn:{turn}", "Rematch_On_Draw:NO", "To_Move:+", f"Max_Moves:{args.max_moves}",
            "BEGIN Time", "Time_Unit:1sec", f"Total_Time:{args.total}", "Byoyomi:0",
            f"Increment:{args.inc}", "END Time",
            "BEGIN Position", *INITIAL.split("\n"), "END Position",
        ]:
            p.send(line)
        p.send("END Game_Summary")
    for p in players:
        assert p.recv() == "AGREE"
    for p in players:
        p.send(f"START:{gid}")

    remain = {"+": args.total, "-": args.total}
    sides = {"+": black, "-": white}
    turn, moves = "+", 0

    def finish(reason, winner):
        for sign, p in sides.items():
            p.send(reason)
            p.send("#DRAW" if winner is None else ("#WIN" if sign == winner else "#LOSE"))
        print(f"終局 {reason} 勝者 {winner} {moves}手", flush=True)

    while True:
        mover, other = turn, "-" if turn == "+" else "+"
        p = sides[mover]
        start = time.time()
        p.sock.settimeout(remain[mover] + 3)
        try:
            line = p.recv()
        except socket.timeout:
            return finish("#TIME_UP", other)
        used = int(time.time() - start)
        if used > remain[mover]:
            return finish("#TIME_UP", other)
        remain[mover] += args.inc - used
        if line == "%TORYO":
            for q in players:
                q.send(f"%TORYO,T{used}")
            return finish("#RESIGN", other)
        if line == "%KACHI":
            return finish("#JISHOGI", mover)
        mv = line.split(",")[0]
        if not (len(mv) == 7 and mv[0] == mover):
            return finish("#ILLEGAL_MOVE", other)
        for q in players:
            q.send(f"{mv},T{used}")
        moves += 1
        print(f"{moves:3d} {mv} T{used}  残り +{remain['+']} -{remain['-']}", flush=True)
        if moves >= args.max_moves:
            return finish("#MAX_MOVES", None)
        turn = other


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=4081)
    ap.add_argument("--total", type=int, default=60)
    ap.add_argument("--inc", type=int, default=2)
    ap.add_argument("--max-moves", type=int, default=256)
    args = ap.parse_args()

    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", args.port))
    srv.listen()
    print(f"listening on 127.0.0.1:{args.port}", flush=True)
    players = []
    while len(players) < 2:
        sock, _ = srv.accept()
        p = Player(sock)
        login = p.recv().split()
        p.name = login[1]
        p.send(f"LOGIN:{p.name} OK")
        players.append(p)
        print(f"login {p.name}", flush=True)
    run_game(players, args)
    for p in players:
        try:
            p.recv()  # LOGOUT
            p.send("LOGOUT:completed")
        except Exception:
            pass
        p.sock.close()


if __name__ == "__main__":
    main()
