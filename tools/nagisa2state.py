#!/usr/bin/env python3
"""NAGISA_V3 の形式（SFNN HalfKA_hm2 1024x2-15-64、進行度8区分）の nn.bin と、BulletOu の state.bin を変換する（L4 追加学習の入口と出口）。

入口: nn.bin の整数の重みを、BulletOu の書き出し（write_cuda_cpp_sfnn_nn_bin_format）の逆で実数にする。
  l0b, l0w: i16 / 127    l1b, l2b, l3b: i32 / (127*64)    l1w, l2w, l3w: i8 / 64
  ファイルの並びと学習の並びは同じ（層スタック×出力×入力）。詰め物の列だけ落とす。
  NAGISA の nn.bin は9層あるが、進行度が選ぶのは0〜7だけなので、9層目は学習に渡さない。
出口: BulletOu が書く nn.bin は8層なので、やねうら王（9層のビルド）で読めるように、最後の層を写して9層にする。

評価関数ファイルは再配布禁止。変換の結果も同じ扱いで、コミットも公開もしない。

  .venv/bin/python tools/nagisa2state.py champion/v3/eval/nn.bin out/state.bin
  .venv/bin/python tools/nagisa2state.py --check champion/v3/eval/nn.bin      # 変換して戻すと元と同じか確かめる
  .venv/bin/python tools/nagisa2state.py --pad trained/nn.bin out/nn.bin      # 8層の nn.bin を9層にする
  .venv/bin/python tools/nagisa2state.py --compare a/nn.bin b/nn.bin          # 8層分の重みが同じか比べる
"""

import argparse
import struct
import sys

import numpy as np

INPUTS, FT, H1, H2 = 73305, 1024, 16, 64   # H1 は 15 + 飛び越し1
L2_IN, L2_PAD = 30, 32
STACKS = 8
QA, QB = 127, 64
MAGIC = b"COMPRESSED_LEB128"
STACK_BYTES = 4 + H1 * 4 + H1 * FT + H2 * 4 + H2 * L2_PAD + 4 + H2   # ハッシュ + l1b + l1w + l2b + l2w + l3b + l3w


def decode_leb128(data):
    """符号付きLEB128の並びを i16 の配列にする（1値ずつ読むと遅いので、値の切れ目をまとめて求める）。"""
    b = np.frombuffer(data, dtype=np.uint8)
    ends = np.flatnonzero((b & 0x80) == 0)
    starts = np.concatenate(([0], ends[:-1] + 1))
    lengths = ends - starts + 1
    if len(ends) == 0 or ends[-1] != len(b) - 1 or lengths.max() > 3:
        raise SystemExit("LEB128 の並びがおかしい")
    v = (b[starts] & 0x7f).astype(np.int32)
    for i in (1, 2):
        m = lengths > i
        v[m] |= (b[starts[m] + i] & 0x7f).astype(np.int32) << (7 * i)
    neg = (b[ends] & 0x40) != 0
    v[neg] -= 1 << (7 * lengths[neg]).astype(np.int32)
    return v.astype(np.int16)


def parse(path):
    """nn.bin を読む。戻り値: (先頭の説明, 整数の重みの辞書, 層スタックの数)"""
    with open(path, "rb") as f:
        data = f.read()
    _, _, n = struct.unpack("<III", data[:12])
    arch = data[12:12 + n].decode()
    if "HalfKA_hm2" not in arch or f"{INPUTS}->{FT}x2" not in arch:
        raise SystemExit(f"NAGISA の形式ではない: {arch}")
    off = 12 + n + 4

    def leb(count):
        nonlocal off
        if data[off:off + len(MAGIC)] != MAGIC:
            raise SystemExit(f"LEB128 の印が無い: {off} バイト目")
        off += len(MAGIC)
        size = struct.unpack("<I", data[off:off + 4])[0]
        off += 4
        a = decode_leb128(data[off:off + size])
        off += size
        if len(a) != count:
            raise SystemExit(f"個数が合わない: {len(a)} / {count}")
        return a

    q = {"l0b": leb(FT), "l0w": leb(INPUTS * FT)}
    left = len(data) - off
    if left % STACK_BYTES:
        raise SystemExit(f"層スタックの大きさが合わない: 残り {left} バイト")
    stacks = left // STACK_BYTES
    if stacks < STACKS:
        raise SystemExit(f"層スタックが足りない: {stacks}")

    def take(dtype, count):
        nonlocal off
        a = np.frombuffer(data, dtype=dtype, count=count, offset=off)
        off += a.nbytes
        return a

    parts = {k: [] for k in ("l1b", "l1w", "l2b", "l2w", "l3b", "l3w")}
    for _ in range(stacks):
        off += 4
        parts["l1b"].append(take("<i4", H1))
        parts["l1w"].append(take("i1", H1 * FT))
        parts["l2b"].append(take("<i4", H2))
        parts["l2w"].append(take("i1", H2 * L2_PAD).reshape(H2, L2_PAD)[:, :L2_IN].ravel())
        parts["l3b"].append(take("<i4", 1))
        parts["l3w"].append(take("i1", H2))
    for k, v in parts.items():
        q[k] = np.concatenate(v[:STACKS])
    return arch, q, stacks


def to_float(q):
    scale = {"l0b": QA, "l0w": QA, "l1b": QA * QB, "l2b": QA * QB, "l3b": QA * QB, "l1w": QB, "l2w": QB, "l3w": QB}
    return {k: (v / scale[k]).astype("<f4") for k, v in q.items()}


def from_float(t):
    """to_float の逆（確認用）。BulletOu の書き出しと同じ丸め。"""
    r = lambda a, s: np.round(a.astype(np.float64) * s)
    q = {k: r(t[k], QA).astype("<i2") for k in ("l0b", "l0w")}
    q.update({k: r(t[k], QA * QB).astype("<i4") for k in ("l1b", "l2b", "l3b")})
    q.update({k: r(t[k], QB).astype("i1") for k in ("l1w", "l2w", "l3w")})
    return q


def write_state(path, t):
    def record(f, name, a):
        f.write(name.encode() + b"\n")
        f.write(struct.pack("<Q", a.size))
        f.write(a.tobytes())

    with open(path, "wb") as f:
        record(f, "meta/state_backend/cuda-cpp", np.array([1.0], dtype="<f4"))
        for k in ("l0w", "l0b", "l1w", "l1b", "l2w", "l2b", "l3w", "l3b"):
            record(f, f"nnue/weights/{k}", t[k])


def pad(src, dst):
    """8層の nn.bin の最後の層を写して9層にする。9層目は選ばれないので、強さには関係しない。"""
    with open(src, "rb") as f:
        data = f.read()
    _, _, stacks = parse(src)
    if stacks != STACKS:
        raise SystemExit(f"8層の nn.bin ではない: {stacks}")
    with open(dst, "wb") as f:
        f.write(data)
        f.write(data[-STACK_BYTES:])


def diff_counts(a, b):
    return {k: int((a[k] != b[k]).sum()) for k in a}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--check", action="store_true", help="変換して戻すと元と同じかを確かめる")
    ap.add_argument("--pad", action="store_true", help="8層の nn.bin を9層にする")
    ap.add_argument("--compare", action="store_true", help="2つの nn.bin の8層分の重みを比べる")
    ap.add_argument("src")
    ap.add_argument("dst", nargs="?")
    args = ap.parse_args()
    if args.pad:
        pad(args.src, args.dst)
        print(f"書きました: {args.dst}")
        return 0
    if args.compare:
        bad = diff_counts(parse(args.src)[1], parse(args.dst)[1])
        print(f"違う重みの数: {bad}")
        return 1 if any(bad.values()) else 0
    _, q, stacks = parse(args.src)
    t = to_float(q)
    if args.check:
        bad = diff_counts(from_float(t), q)
        print(f"層スタック {stacks}、元と違う重みの数: {bad}")
        return 1 if any(bad.values()) else 0
    if not args.dst:
        ap.error("state.bin が必要")
    write_state(args.dst, t)
    print(f"書きました: {args.dst}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
