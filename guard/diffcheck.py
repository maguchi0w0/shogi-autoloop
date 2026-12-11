"""実装ノードが作った差分を、ビルドの前に検査する（PLAN.md Phase 7 安全装置③）。

- 変えてよいのは source/ 以下の .cpp / .h / .hpp だけ（Makefile やスクリプトを変えると、ビルドのときに任意のコードが動くため）
- 追加された行に、通信・外部プログラムの起動・動的読み込み・アセンブラ・起動時に走る関数・絶対パスのファイル操作が無いこと
- 新しく #include するのは、もとからあるヘッダーだけ
"""

import os
import re
import subprocess

ALLOWED_PATH = re.compile(r"^source/[A-Za-z0-9_./-]+\.(cpp|h|hpp)$")

FORBIDDEN = [
    (re.compile(r"\b(socket|connect|bind|listen|accept|getaddrinfo|gethostbyname|curl_|recvfrom|sendto)\s*\("), "通信"),
    (re.compile(r"\b(system|popen|execv|execl|execvp|execlp|execve|fork|vfork|posix_spawn|spawn)\s*\("), "外部プログラムの起動"),
    (re.compile(r"\b(dlopen|dlsym|LoadLibrary)\b"), "動的読み込み"),
    (re.compile(r"\b(__asm__|__asm|asm)\s*(volatile\s*)?\("), "インラインアセンブラ"),
    (re.compile(r"__attribute__\s*\(\(\s*constructor"), "起動時に走る関数"),
    (re.compile(r"\b(f?open|ifstream|ofstream|fstream|remove|rename|unlink|chmod|mkdir)\s*\(\s*\"/"), "絶対パスのファイル操作"),
    (re.compile(r"\"(~|/home|/etc|/root|/proc|/sys)/"), "ホームやシステムの場所を指す文字列"),
    (re.compile(r"\bgetenv\s*\("), "環境変数の読み取り"),
]
INCLUDE = re.compile(r'^\s*#\s*include\s*[<"]([^>"]+)[>"]')


def changed_files(worktree, base):
    out = subprocess.run(["git", "-C", worktree, "diff", "--name-status", base], capture_output=True, text=True, check=True).stdout
    files = []
    for line in out.splitlines():
        status, *paths = line.split("\t")
        files.append((status, paths[-1]))
    # まだ add されていない新しいファイルも数える
    untracked = subprocess.run(["git", "-C", worktree, "ls-files", "--others", "--exclude-standard"],
                               capture_output=True, text=True, check=True).stdout.split()
    files += [("??", p) for p in untracked]
    return files


def known_headers(worktree, base):
    """もとからあるヘッダー（ファイル名）と、よく使う標準ヘッダーの一覧。"""
    out = subprocess.run(["git", "-C", worktree, "ls-tree", "-r", "--name-only", base], capture_output=True, text=True, check=True).stdout
    names = {os.path.basename(p) for p in out.split() if p.endswith((".h", ".hpp"))}
    names |= {p for p in out.split() if p.endswith((".h", ".hpp"))}
    return names


STD_HEADERS = {
    "algorithm", "array", "atomic", "bitset", "cassert", "cmath", "cstddef", "cstdint", "cstdio", "cstdlib", "cstring",
    "deque", "functional", "iomanip", "iostream", "iterator", "limits", "list", "map", "memory", "mutex", "numeric",
    "optional", "queue", "random", "set", "sstream", "string", "string_view", "thread", "tuple", "type_traits",
    "unordered_map", "unordered_set", "utility", "vector", "chrono", "condition_variable", "climits", "cfloat",
    "initializer_list", "span", "bit", "variant",
}


def check(worktree, base):
    """戻り値: 問題点の一覧（空なら合格）。"""
    problems = []
    files = changed_files(worktree, base)
    if not files:
        return ["差分がない"]
    for status, path in files:
        if not ALLOWED_PATH.match(path):
            problems.append(f"変えてはいけないファイル: {path}（{status}）")
        if status.startswith("D"):
            problems.append(f"ファイルの削除は不可: {path}")
    if problems:
        return problems

    headers = known_headers(worktree, base)
    diff = subprocess.run(["git", "-C", worktree, "diff", "-U0", base, "--", "source"], capture_output=True, text=True, check=True).stdout
    for status, path in files:
        if status == "??":  # 新しいファイルは丸ごと追加行として調べる
            with open(os.path.join(worktree, path), errors="replace") as f:
                diff += "".join("+" + line for line in f)
    for line in diff.splitlines():
        if not line.startswith("+") or line.startswith("+++"):
            continue
        code = line[1:]
        for pat, what in FORBIDDEN:
            if pat.search(code):
                problems.append(f"禁止された書き方（{what}）: {code.strip()[:120]}")
        m = INCLUDE.match(code)
        if m:
            name = m.group(1)
            if name not in STD_HEADERS and name not in headers and os.path.basename(name) not in headers:
                problems.append(f"もとからないヘッダーの読み込み: {name}")
    return problems
