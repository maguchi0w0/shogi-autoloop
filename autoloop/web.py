#!/usr/bin/env python3
"""状況ページのウェブサーバー（読み取り専用、同じネットワーク内だけ）。

- 自動ループの状態（autoloop/state/loop.db）を読み取り専用で開き、JSON と1枚のページで見せる。書き込みはしない
- 同じネットワーク（プライベートアドレス）以外からの接続は 403 で断る。秘密（trip・Webhook・inbox.md）は出さない
- Floodgate の14日レート（rating/players-floodgate14-日付.yaml）を1時間ごとに読み、変わったら記録する。指したときだけ Discord に知らせる

使い方:
  .venv/bin/python autoloop/web.py                 # 0.0.0.0:8765 で待ち受ける（systemd のユーザーサービスから起動する）
  .venv/bin/python autoloop/web.py --port 8000
"""

import argparse
import datetime
import glob
import ipaddress
import json
import os
import re
import shutil
import sqlite3
import sys
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

from autoloop import fgname  # noqa: E402
from tools import notify  # noqa: E402

STATE = os.path.join(ROOT, "autoloop", "state")
DB_PATH = os.path.join(STATE, "loop.db")
RATING_LOG = os.path.join(STATE, "floodgate_rating14.jsonl")   # 14日レート（通算は floodgate_rating.jsonl に残してある）
PAGE = os.path.join(ROOT, "autoloop", "web_page.html")
KIFU_PAGE = os.path.join(ROOT, "autoloop", "kifu_page.html")
GRAPH_PAGE = os.path.join(ROOT, "autoloop", "graph_page.html")
GRAPH_LOG = os.path.join(ROOT, "logs", "autoloop", "graph.log")
CLAUDE_RUN_DIR = os.path.expanduser("~/.cache/shogi-autoloop/run")
GAMES = os.path.join(ROOT, "games")
# 14日レート。日付ごとのファイルが1日の中で更新される。日付が変わった直後でまだ無ければ前の日のを読む
PLAYERS14_URL = "https://wdoor.c.u-tokyo.ac.jp/shogi/x/rating/players-floodgate14-{date}.yaml"
ACTIVE_DAYS = 14            # 順位はこの日数以内に指したプレイヤーの中で数える（14日レートの対象と同じ）
RATING_INTERVAL = 3600
WATCH_STATE = os.path.join(STATE, "watch.json")
WATCH_INTERVAL = 120            # 見張りの間隔（秒）
WATCH_REMIND = 12 * 3600        # 止まったままなら、この間隔でもう一度知らせる


def log(msg):
    print(f"{datetime.datetime.now():%m-%d %H:%M:%S} {msg}", flush=True)


# ------------------------------------------------------------------ Floodgate のレート
def parse_players(text):
    """players.yaml を読む（形が決まっているので PyYAML なしで読む）。キーのハッシュは捨てる。"""
    players, cur = [], None
    for line in text.splitlines():
        if re.match(r"^    \S", line):
            cur = {}
            players.append(cur)
        elif cur is not None and (m := re.match(r"^      (\w+): '?(.*?)'?$", line)):
            k, v = m.groups()
            cur[k] = int(v) if re.fullmatch(r"-?\d+", v) else v
    return [p for p in players if "name" in p and "rate" in p]


def current_login():
    """いまの（最後にFloodgateに出したときの）登録名。ループが kv に残したものを読む。まだ無ければ None。"""
    try:
        c = db()
        try:
            return kv(c).get("floodgate_login")
        finally:
            c.close()
    except Exception:  # noqa: BLE001  DBが読めなくてもレートの取得は続ける
        return None


def my_names(current=None):
    """実際に使ったことのある登録名: 以前の名前、いまの登録名、手元の棋譜（自分が指した局だけが入っている）のファイル名にある自分の名前。
    接頭辞が同じ名前は誰でも登録できるので、レートの一覧から自分を選ぶときは、接頭辞だけでなくこの一覧にあるかも見る。"""
    names = set(fgname.LEGACY_NAMES) | ({current} if current else set())
    for p in glob.glob(os.path.join(GAMES, "*.csa")):
        parts = os.path.basename(p).split("+")   # wdoor+floodgate-300-10F+<先手>+<後手>+<日時>.csa（名前に + は使えない）
        if len(parts) >= 4:
            names.update(n for n in parts[-3:-1] if fgname.is_me(n))
    return names


def pick_me(players, current=None, known=None):
    """レートの一覧から自分を選ぶ。登録名は版ごとに変わる（レートも名前ごとに別々）ので、いまの登録名を優先し、
    まだ一覧に無ければ（15局ほど指すまで載らない）、自分の名前のうち最後に指したもの（直前の名前）を見る。
    known（使ったことのある名前）を渡すと、その中の名前だけを自分とする（同じ接頭辞を付けた他人を拾わない）。"""
    mine = [p for p in players if fgname.is_me(p["name"]) and (known is None or p["name"] == current or p["name"] in known)]
    return next((p for p in mine if p["name"] == current), None) or max(mine, key=lambda p: p.get("last_modified", ""), default=None)


def entry_name(h):
    """レートの履歴の1行が、どの登録名のものか。名前を記録する前（2026-11-15 まで）の行は my_engine。"""
    return h.get("name") or fgname.LEGACY_NAMES[0]


def rating_snapshot(players, current=None, known=None):
    now = datetime.datetime.now()
    active = [p for p in players
              if (now - datetime.datetime.strptime(p.get("last_modified", "2000-01-01 00:00:00"), "%Y-%m-%d %H:%M:%S")).days <= ACTIVE_DAYS]
    active.sort(key=lambda p: -p["rate"])
    me = pick_me(players, current, known)
    snap = {"ts": now.isoformat(timespec="seconds"), "found": me is not None, "login": current,
            "n_active": len(active), "top": [{"name": p["name"], "rate": p["rate"]} for p in active[:5]]}
    if me:
        snap.update(name=me["name"], rate=me["rate"], win=me.get("win"), loss=me.get("loss"), last_modified=me.get("last_modified"),
                    rank_active=1 + sum(1 for p in active if p["rate"] > me["rate"]))
    return snap


def read_rating_log():
    try:
        with open(RATING_LOG) as f:
            return [json.loads(line) for line in f if line.strip()]
    except OSError:
        return []


class RatingPoller(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True)
        self.latest = None          # 最新の取得結果（上位の顔ぶれ、レートの分布の位置）
        self.rates = {}             # 名前 → レート（対局一覧の相手の強さに使う）
        self.error = None
        self.modified = None
        self.url = None
        self.last_notified = None   # 最後に知らせたときの値（前回比はこれと比べる）

    def run(self):
        while True:
            try:
                self.poll()
                self.error = None
            except Exception as e:
                self.error = f"{type(e).__name__}: {e}"
                log(f"レートの取得に失敗: {self.error}")
            time.sleep(RATING_INTERVAL)

    def fetch(self):
        """今日の14日レートのファイルを読む。変わっていなければ None。"""
        today = datetime.date.today()
        for d in (today, today - datetime.timedelta(days=1)):
            url = PLAYERS14_URL.format(date=d.strftime("%Y%m%d"))
            headers = {"User-Agent": "shogi-status/1.0"}
            if self.modified and url == self.url:
                headers["If-Modified-Since"] = self.modified
            try:
                with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60) as r:
                    text = r.read().decode("utf-8", errors="replace")
                    self.url, self.modified = url, r.headers.get("Last-Modified")
                    return text
            except urllib.error.HTTPError as e:
                if e.code == 304:
                    return None
                if e.code != 404:
                    raise
        raise RuntimeError("今日と前の日の14日レートのファイルがありません")

    def poll(self):
        text = self.fetch()
        if text is None:
            return
        players = parse_players(text)
        # 14日レートには最近指した人しか載らないので、前に読んだ相手のレートは残しておく
        self.rates.update({p["name"]: p["rate"] for p in players})
        login = current_login()
        snap = rating_snapshot(players, login, my_names(login))
        snap["source_modified"] = self.modified
        self.latest = snap
        if not snap["found"]:
            return
        # レートは登録名ごとに別々なので、前回との比較は同じ名前の記録とだけする
        hist = read_rating_log()
        last = next((h for h in reversed(hist) if h.get("found") and entry_name(h) == snap["name"]), None)
        if last and (last.get("rate"), last.get("win"), last.get("loss")) == (snap["rate"], snap["win"], snap["loss"]):
            return
        with open(RATING_LOG, "a") as f:
            f.write(json.dumps({k: snap[k] for k in ("ts", "found", "name", "rate", "win", "loss", "last_modified", "rank_active", "n_active")},
                               ensure_ascii=False) + "\n")
        # レートは他の人の対局でも±数点ずつ動く。こちらが指していないときは記録だけして知らせない
        # 14日の枠から古い対局が抜けると勝敗数は減るので、最後に指した時刻で見分ける
        played = not last or last.get("last_modified") != snap["last_modified"]
        if not played:
            return
        prev = self.last_notified if self.last_notified and self.last_notified.get("name") == snap["name"] else last
        diff = f"（前回 {prev['rate']} から {snap['rate'] - prev['rate']:+d}）" if last else "（初めてレートが付きました）"
        self.last_notified = snap
        notify.send("Floodgateのレート更新",
                    f"{snap['name']}: {snap['rate']}{diff}\n{snap['win']}勝{snap['loss']}敗、"
                    f"直近{ACTIVE_DAYS}日に指した{snap['n_active']}人中 {snap['rank_active']}位（14日レート）",
                    app="将棋AI 状況ページ")


# ------------------------------------------------------------------ 状態の集め方
def db():
    c = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=5)
    c.row_factory = sqlite3.Row
    return c


def rows(c, sql, *args):
    return [dict(r) for r in c.execute(sql, args).fetchall()]


def kv(c):
    out = {}
    for r in c.execute("SELECT key, value FROM kv"):
        try:
            out[r["key"]] = json.loads(r["value"])
        except (TypeError, ValueError):
            out[r["key"]] = r["value"]
    return out


PROGRESS = re.compile(r"\[(\d+)/(\d+)\]\s+(\S+) vs (\S+): \+(\d+) -(\d+) =(\d+).*?Elo ([+-][\d.]+) \(95%: ([+-][\d.]+) 〜 ([+-][\d.]+)\)(.*)")


def running_matches():
    """10分以内に更新された対局ログの最後の進み具合を読む。"""
    out = []
    logs = glob.glob(os.path.join(ROOT, "logs", "*.log")) + glob.glob(os.path.join(ROOT, "work", "*", "*.log")) \
        + glob.glob(os.path.join(ROOT, "work", "*", "*", "*.log"))
    for p in logs:
        try:
            if time.time() - os.path.getmtime(p) > 600:
                continue
            with open(p, "rb") as f:
                f.seek(max(0, os.path.getsize(p) - 4000))
                tail = f.read().decode("utf-8", errors="replace")
        except OSError:
            continue
        found = [m for m in PROGRESS.finditer(tail)]
        if not found:
            continue
        m = found[-1]
        n, total, a, b, w, l, d, elo, lo, hi, rest = m.groups()
        out.append({"log": os.path.relpath(p, ROOT), "done": int(n), "total": int(total), "engine1": a, "engine2": b,
                    "win": int(w), "loss": int(l), "draw": int(d), "elo": float(elo), "elo_low": float(lo), "elo_high": float(hi),
                    "extra": rest.strip()[:120]})
    return out


def game_files():
    """棋譜のファイル（新しい順）。名前の末尾の日時で並べる。"""
    def when(p):
        m = re.search(r"\+(\d{14})\.csa$", p)
        return m.group(1) if m else ""
    return sorted(glob.glob(os.path.join(GAMES, "*.csa")), key=when, reverse=True)


def floodgate_games(rates, limit=50):
    out = []
    for p in game_files()[:limit]:
        try:
            with open(p, errors="replace") as f:
                text = f.read()
        except OSError:
            continue
        black = re.search(r"^N\+(.+)$", text, re.M)
        white = re.search(r"^N-(.+)$", text, re.M)
        black, white = (black.group(1) if black else "?"), (white.group(1) if white else "?")
        me_black = fgname.is_me(black)
        opp = white if me_black else black
        res = re.search(r"^'#(\S+) #(WIN|LOSE|DRAW|CENSORED)", text, re.M)
        when = re.search(r"\+(\d{14})\.csa$", p)
        out.append({"id": os.path.basename(p), "time": datetime.datetime.strptime(when.group(1), "%Y%m%d%H%M%S").isoformat() if when else None,
                    "side": "先手" if me_black else "後手", "me": black if me_black else white, "opponent": opp, "opponent_rate": rates.get(opp),
                    "result": res.group(2) if res else None, "reason": res.group(1) if res else None,
                    "moves": len(re.findall(r"^[+-]\d{4}[A-Z]{2}", text, re.M))})
    return out


# ------------------------------------------------------------------ いまの作業（プロセスとログから読む。ループ本体には手を入れない）
def processes():
    """全プロセスの (pid, ppid, 経過秒, 引数) 。/proc から読む。"""
    out = {}
    hz = os.sysconf("SC_CLK_TCK")
    with open("/proc/uptime") as f:
        uptime = float(f.read().split()[0])
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        try:
            with open(f"/proc/{d}/stat") as f:
                st = f.read().rsplit(")", 1)[1].split()
            with open(f"/proc/{d}/cmdline", "rb") as f:
                args = [a.decode(errors="replace") for a in f.read().split(b"\0") if a]
        except OSError:
            continue
        out[int(d)] = {"ppid": int(st[1]), "elapsed": uptime - int(st[19]) / hz, "args": args}
    return out


def descendants(procs, root):
    kids, todo = [], [root]
    while todo:
        p = todo.pop()
        for pid, x in procs.items():
            if x["ppid"] == p:
                kids.append(pid)
                todo.append(pid)
    return kids


def arg_after(args, flag):
    return args[args.index(flag) + 1] if flag in args and args.index(flag) + 1 < len(args) else None


def floodgate_client_state():
    """Floodgate のクライアントのログから、対局中か待ちか、相手、手数を読む。"""
    logs = sorted(glob.glob(os.path.join(ROOT, "logs", "floodgate-*.log")), key=os.path.getmtime)
    if not logs:
        return None
    with open(logs[-1], "rb") as f:
        f.seek(max(0, os.path.getsize(logs[-1]) - 60000))
        lines = f.read().decode("utf-8", errors="replace").splitlines()
    state = {"log": os.path.relpath(logs[-1], ROOT), "last_line_time": lines[-1][:8] if lines else None}
    start = max((i for i, l in enumerate(lines) if "< START:" in l), default=None)
    end = max((i for i, l in enumerate(lines) if "終局:" in l), default=None)
    total = next((l.split("通算", 1)[1].strip() for l in reversed(lines) if "通算" in l), None)
    state["total"] = total
    if start is not None and (end is None or start > end):
        names = {m.group(1): m.group(2) for l in lines[:start] for m in [re.search(r"< Name([+-]):(\S+)", l)] if m}
        state.update(status="playing", since=lines[start][:8], black=names.get("+"), white=names.get("-"),
                     moves=sum(1 for l in lines[start:] if re.search(r"< [+-]\d{4}[A-Z]{2},T", l)))
        ev = next((l.split("評価値", 1)[1].strip() for l in reversed(lines[start:]) if "評価値" in l), None)
        state["eval"] = ev
    else:
        state["status"] = "waiting"
        if end is not None:
            state["last_result"] = lines[end].split("終局:", 1)[1].strip()
    return state


def activity():
    procs = processes()
    graph = next((pid for pid, x in procs.items() if any(a.endswith("autoloop/graph.py") for a in x["args"]) and "run" in x["args"]), None)
    jobs = []
    if graph:
        for pid in descendants(procs, graph):
            x = procs[pid]
            a = x["args"]
            joined = " ".join(a[:3])
            if any(s.endswith("csa_client.py") for s in a):
                jobs.append({"kind": "floodgate", "pid": pid, "elapsed": x["elapsed"]})
            elif any(s.endswith("match.py") for s in a):
                jobs.append({"kind": "match", "pid": pid, "elapsed": x["elapsed"], "profile": arg_after(a, "--profile"),
                             "engine1": arg_after(a, "--name1"), "engine2": arg_after(a, "--name2"), "games": arg_after(a, "--games")})
            elif any(s.endswith("build_yaneuraou.sh") for s in a):
                jobs.append({"kind": "build", "pid": pid, "elapsed": x["elapsed"], "sanitize": "--sanitize" in a})
            elif "-p" in a and os.path.basename(a[0]).startswith("claude"):
                # 引数の指示文は出さない。作業場所の名前（= ノード名）と権限ファイルだけ
                try:
                    node = os.path.basename(os.readlink(f"/proc/{pid}/cwd"))
                except OSError:
                    node = None
                jobs.append({"kind": "llm", "pid": pid, "elapsed": x["elapsed"], "node": node,
                             "settings": os.path.basename(arg_after(a, "--settings") or ""), "model": arg_after(a, "--model")})
            elif "YaneuraOu" in joined:
                jobs.append({"kind": "engine", "pid": pid, "elapsed": x["elapsed"]})
    recent = []
    try:
        with open(GRAPH_LOG, "rb") as f:
            f.seek(max(0, os.path.getsize(GRAPH_LOG) - 20000))
            recent = [l for l in f.read().decode("utf-8", errors="replace").splitlines() if l.strip()][-40:]
    except OSError:
        pass
    return {"graph_pid": graph, "graph_elapsed": procs[graph]["elapsed"] if graph else None, "jobs": jobs,
            "floodgate_client": floodgate_client_state(), "recent": recent[::-1]}


def system_info():
    du = shutil.disk_usage(ROOT)
    temps = []
    for z in glob.glob("/sys/class/thermal/thermal_zone*/temp"):
        try:
            with open(z) as f:
                temps.append(int(f.read()) / 1000)
        except (OSError, ValueError):
            pass
    try:
        with open(os.path.join(STATE, "heartbeat")) as f:
            hb = f.read().strip()
    except OSError:
        hb = None
    return {"load": os.getloadavg(), "cpus": os.cpu_count(), "disk_free": du.free / du.total,
            "disk_free_tb": du.free / 1e12, "temp_max": max(temps) if temps else None, "heartbeat": hb,
            "stop_file": os.path.exists(os.path.join(ROOT, "autoloop", "STOP")),
            "floodgate_stop_file": os.path.exists(os.path.join(ROOT, "FLOODGATE_STOP"))}


def collect(poller):
    c = db()
    try:
        state = {
            "now": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
            "kv": {k: v for k, v in kv(c).items() if k != "schema_version"},
            "ideas": rows(c, "SELECT id, created, source_type, source_name, source_url, title, claim, evidence, target, route, "
                             "expected_elo, confidence, cost, priority, status, retries FROM ideas ORDER BY "
                             "CASE status WHEN 'in_progress' THEN 0 WHEN 'retry' THEN 1 WHEN 'new' THEN 2 ELSE 3 END, priority DESC"),
            "experiments": rows(c, "SELECT e.id, e.idea_id, e.created, e.updated, e.node, e.base_champion, e.result, e.reason, "
                                   "e.elo, e.elo_low, e.elo_high, e.conservative_elo, e.new_champion, i.title "
                                   "FROM experiments e LEFT JOIN ideas i ON i.id=e.idea_id ORDER BY e.created DESC LIMIT 200"),
            "champions": rows(c, "SELECT version, created, parent, experiment_id, conservative_elo FROM champions ORDER BY created"),
            "measurements": rows(c, "SELECT ts, kind, champion, opponent, games, elo, elo_low, elo_high FROM measurements ORDER BY ts"),
            "sources": rows(c, "SELECT name, last_crawled, tried, adopted FROM sources ORDER BY tried DESC"),
            "events": rows(c, "SELECT ts, kind, message FROM events ORDER BY id DESC LIMIT 100"),
        }
    finally:
        c.close()
    state["matches"] = running_matches()
    state["floodgate"] = {"history": read_rating_log(), "latest": poller.latest, "error": poller.error,
                          "games": floodgate_games(poller.rates)}
    state["system"] = system_info()
    return state


# ------------------------------------------------------------------ 見張り（止まっていたら Discord に知らせる）
def age(path):
    try:
        return time.time() - os.path.getmtime(path)
    except OSError:
        return None


def stall_checks():
    """いま当てはまる「止まっている」状態を {キー: (何分続いたら知らせるか, 文面)} で返す。"""
    found = {}
    a = activity()
    c = db()
    try:
        k = kv(c)
        waiting_cpu = rows(c, "SELECT id, node FROM experiments WHERE result IS NULL")
    finally:
        c.close()
    sysi = system_info()
    stop = sysi["stop_file"]
    mode = k.get("mode", "test")
    if stop:
        found["stop_file"] = (0, "停止ファイル（autoloop/STOP）があるので、自動ループは止まっています")
    elif not a["graph_pid"]:
        found["graph_down"] = (5, "グラフ本体（shogi-autoloop）が動いていません")
    else:
        hb = sysi["heartbeat"]
        if hb and (time.time() - datetime.datetime.fromisoformat(hb).timestamp()) > 600:
            found["heartbeat"] = (0, f"グラフ本体の生存信号が10分以上更新されていません（最後 {hb}）。固まっている可能性があります")
    if k.get("cpu_hold"):
        found["cpu_hold"] = (30, f"CPUの仕事が保留のままです: {k['cpu_hold']}")
    if k.get("llm_blocked"):
        found["llm_blocked"] = (0, f"LLMノードが止まっています: {k['llm_blocked']}")
    pause = k.get("llm_pause_until")
    if isinstance(pause, (int, float)) and pause - time.time() > 6 * 3600:
        found["llm_pause"] = (0, "利用上限のため、LLMノードが6時間以上待つ見込みです")
    for j in a["jobs"]:
        if j["kind"] == "llm" and j["elapsed"] > 45 * 60:
            found[f"llm_long:{j['pid']}"] = (0, f"Claude（ノード {j['node']}）が{int(j['elapsed'] // 60)}分動き続けています（制限は30分）")
    if a["graph_pid"] and mode == "floodgate":
        fc = a["floodgate_client"]
        if not any(j["kind"] == "floodgate" for j in a["jobs"]):
            found["floodgate_client"] = (10, "Floodgateモードなのに、Floodgateのクライアントが動いていません")
        elif fc and (age(os.path.join(ROOT, fc["log"])) or 0) > 75 * 60:
            found["floodgate_quiet"] = (0, "Floodgateのクライアントのログが75分以上更新されていません（対局は30分ごとに組まれます）")
    if a["graph_pid"] and mode == "test" and not k.get("cpu_hold"):
        cpu_busy = any(j["kind"] in ("match", "build") for j in a["jobs"])
        queued = [e["id"] for e in waiting_cpu if e["node"] in ("diffcheck", "build", "prepare", "smoke", "rebase_check", "stc", "mtc", "fg", "fetch", "ltc", "prod", "sanitize", "promote")]
        if queued and not cpu_busy:
            found["cpu_idle"] = (30, f"CPUの仕事を待っている実験（{', '.join(queued)}）があるのに、CPUが30分以上何もしていません")
    if any(j["kind"] == "match" for j in a["jobs"]) and not running_matches():
        found["match_quiet"] = (20, "対局が動いているはずなのに、進み具合のログが30分以上更新されていません")
    return found


class Watchdog(threading.Thread):
    """止まっている状態が一定時間続いたら Discord に知らせ、直ったらまた知らせる。状態は watch.json に残す。"""

    def __init__(self):
        super().__init__(daemon=True)
        self.error = None

    def load(self):
        try:
            with open(WATCH_STATE) as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def save(self, st):
        tmp = WATCH_STATE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(st, f, ensure_ascii=False, indent=1)
        os.replace(tmp, WATCH_STATE)

    def run(self):
        time.sleep(30)   # 起動直後はループ側の再起動などと重なりやすいので少し待つ
        while True:
            try:
                self.tick()
                self.error = None
            except Exception as e:
                self.error = f"{type(e).__name__}: {e}"
                log(f"見張りに失敗: {self.error}")
            time.sleep(WATCH_INTERVAL)

    def tick(self):
        st, found, t = self.load(), stall_checks(), time.time()
        for key, (minutes, msg) in found.items():
            x = st.setdefault(key, {"since": t})
            x["message"] = msg
            due = t - x["since"] >= minutes * 60
            if due and (not x.get("notified") or t - x["notified"] >= WATCH_REMIND):
                again = "（まだ続いています）" if x.get("notified") else ""
                notify.send("作業が止まっています" + again, f"{msg}\n続いている時間: {int((t - x['since']) // 60)}分\nhttp://localhost:8765/graph",
                            app="将棋AI 見張り")
                x["notified"] = t
                log(f"通知: {key}")
        for key in [k for k in st if k not in found]:
            x = st.pop(key)
            if x.get("notified"):
                notify.send("止まっていた作業が動き出しました", f"解消: {x.get('message', key)}\n止まっていた時間: {int((t - x['since']) // 60)}分",
                            app="将棋AI 見張り")
                log(f"解消の通知: {key}")
        self.save(st)


# ------------------------------------------------------------------ サーバー
PRIVATE = [ipaddress.ip_network(n) for n in ("127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "::1/128", "fe80::/10", "fc00::/7")]


class Handler(BaseHTTPRequestHandler):
    poller = None

    def log_message(self, fmt, *args):
        pass

    def send(self, code, body, ctype):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        ip = ipaddress.ip_address(self.client_address[0].removeprefix("::ffff:"))
        if not any(ip in n for n in PRIVATE):
            return self.send(403, "forbidden", "text/plain")
        path = self.path.split("?")[0]
        if path == "/":
            with open(PAGE, encoding="utf-8") as f:
                return self.send(200, f.read(), "text/html; charset=utf-8")
        if path == "/kifu":
            with open(KIFU_PAGE, encoding="utf-8") as f:
                return self.send(200, f.read(), "text/html; charset=utf-8")
        if path == "/graph":
            with open(GRAPH_PAGE, encoding="utf-8") as f:
                return self.send(200, f.read(), "text/html; charset=utf-8")
        if path == "/api/activity":
            try:
                c = db()
                try:
                    exps = rows(c, "SELECT e.id, e.node, e.updated, e.created, e.result, i.title, i.target, i.route FROM experiments e "
                                   "LEFT JOIN ideas i ON i.id=e.idea_id WHERE e.result IS NULL ORDER BY e.created")
                    k = kv(c)
                    counts = rows(c, "SELECT status, COUNT(*) AS n FROM ideas GROUP BY status")
                    done = rows(c, "SELECT result, COUNT(*) AS n FROM experiments WHERE result IS NOT NULL GROUP BY result")
                finally:
                    c.close()
                out = activity()
                out.update(experiments=exps, kv={x: k.get(x) for x in ("mode", "cpu_hold", "llm_blocked", "llm_pause_until", "floodgate_started",
                                                                      "floodgate_version", "floodgate_login", "research_last", "research_attempt", "yardstick_last",
                                                                      "digest_last", "floodgate_last_end")},
                           ideas=counts, results=done, matches=running_matches(), system=system_info(),
                           now=datetime.datetime.now().astimezone().isoformat(timespec="seconds"))
                return self.send(200, json.dumps(out, ensure_ascii=False, default=str), "application/json; charset=utf-8")
            except Exception as e:
                return self.send(500, json.dumps({"error": f"{type(e).__name__}: {e}"}, ensure_ascii=False), "application/json")
        if path == "/api/games":
            games = floodgate_games(self.poller.rates, limit=500)
            names = {g["opponent"] for g in games} | {g["me"] for g in games}
            rates = {n: self.poller.rates[n] for n in names if n in self.poller.rates}
            return self.send(200, json.dumps({"games": games, "rates": rates}, ensure_ascii=False), "application/json; charset=utf-8")
        if path == "/api/game":
            # 一覧にある名前だけを受け付ける（パスの指定でほかのファイルを読ませない）
            name = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get("id", [""])[0]
            files = {os.path.basename(p): p for p in game_files()}
            if name not in files:
                return self.send(404, "not found", "text/plain")
            with open(files[name], "rb") as f:
                return self.send(200, f.read(), "text/plain; charset=utf-8")
        if path == "/api/state":
            try:
                return self.send(200, json.dumps(collect(self.poller), ensure_ascii=False, default=str), "application/json; charset=utf-8")
            except Exception as e:
                return self.send(500, json.dumps({"error": f"{type(e).__name__}: {e}"}, ensure_ascii=False), "application/json")
        return self.send(404, "not found", "text/plain")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-rating", action="store_true", help="Floodgate のレートの取得と見張りをしない（試験用）")
    args = ap.parse_args()
    poller = RatingPoller()
    if not args.no_rating:
        poller.start()
    Handler.poller = poller
    watchdog = Watchdog()
    if not args.no_rating:
        watchdog.start()
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    log(f"状況ページ: http://{args.host}:{args.port}/")
    srv.serve_forever()


if __name__ == "__main__":
    main()
