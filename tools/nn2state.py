#!/usr/bin/env python3
"""halfKP256 の nn.bin を、BulletOu の学習を始められる state.bin に変換する（L4 追加学習の入口）。

BulletOu は --initial-state で state.bin からしか学習を始められず、水匠5のような nn.bin は読めない。
BulletOu の書き出し（write_cuda_cpp_nnue_nn_bin）の式をそのまま逆にする。
  l0b, l0w: i16 / 127    l1b: i32 / (127*64)    l1w, l2w, outw: i8 / 64（出力ごとの並びを入力ごとの並びへ）
  l2b, outb: i32 / (127*64)
最適化の状態（momentum など）は書かない。BulletOu はゼロから始める。

  .venv/bin/python tools/nn2state.py champion/v2/eval/nn.bin out/state.bin
  .venv/bin/python tools/nn2state.py --check champion/v2/eval/nn.bin   # 変換して戻すと元と同じか確かめる
"""

import argparse
import struct
import sys

import numpy as np

INPUTS, L1, L2, L3 = 125388, 256, 32, 32
QA, QB = 127, 64


def parse(path):
    """nn.bin を読む。戻り値: (先頭部分の情報, 整数の重みの辞書)"""
    with open(path, "rb") as f:
        data = f.read()
    version, net_hash, n = struct.unpack("<III", data[:12])
    arch = data[12:12 + n].decode()
    if "HalfKP" not in arch or "256x2" not in arch:
        raise SystemExit(f"halfKP256 ではない: {arch}")
    off = 12 + n
    ft_hash = data[off:off + 4]
    off += 4

    def take(dtype, count):
        nonlocal off
        a = np.frombuffer(data, dtype=dtype, count=count, offset=off)
        off += a.nbytes
        return a

    q = {"l0b": take("<i2", L1), "l0w": take("<i2", INPUTS * L1)}
    layer_hash = data[off:off + 4]
    off += 4
    q["l1b"] = take("<i4", L2)
    q["l1w"] = take("i1", L2 * 2 * L1)
    q["l2b"] = take("<i4", L3)
    q["l2w"] = take("i1", L3 * L2)
    q["outb"] = take("<i4", 1)
    q["outw"] = take("i1", L3)
    if off != len(data):
        raise SystemExit(f"大きさが合わない: 読んだ {off} / {len(data)} バイト")
    return {"head": data[:12 + n], "ft_hash": ft_hash, "layer_hash": layer_hash}, q


def to_float(q):
    """整数の重みを、BulletOu の学習用の並びの実数にする。"""
    t = {}
    t["l0b"] = q["l0b"] / QA
    t["l0w"] = q["l0w"] / QA
    t["l1b"] = q["l1b"] / (QA * QB)
    # nn.bin は出力ごと（出力×入力）、state.bin は入力ごと（入力×出力）
    t["l1w"] = q["l1w"].reshape(L2, L1 * 2).T.ravel() / QB
    t["l2b"] = q["l2b"] / (QA * QB)
    t["l2w"] = q["l2w"].reshape(L3, L2).T.ravel() / QB
    t["outb"] = q["outb"] / (QA * QB)
    t["outw"] = q["outw"].astype(np.float64) / QB
    return {k: v.astype("<f4") for k, v in t.items()}


def from_float(t):
    """to_float の逆（確認用）。BulletOu の書き出しと同じ丸め。"""
    r = lambda a, s: np.round(a.astype(np.float64) * s)
    q = {}
    q["l0b"] = r(t["l0b"], QA).astype("<i2")
    q["l0w"] = r(t["l0w"], QA).astype("<i2")
    q["l1b"] = r(t["l1b"], QA * QB).astype("<i4")
    q["l1w"] = r(t["l1w"].reshape(L1 * 2, L2).T.ravel(), QB).astype("i1")
    q["l2b"] = r(t["l2b"], QA * QB).astype("<i4")
    q["l2w"] = r(t["l2w"].reshape(L2, L3).T.ravel(), QB).astype("i1")
    q["outb"] = r(t["outb"], QA * QB).astype("<i4")
    q["outw"] = r(t["outw"], QB).astype("i1")
    return q


def write_state(path, t):
    def record(f, name, a):
        f.write(name.encode() + b"\n")
        f.write(struct.pack("<Q", a.size))
        f.write(a.tobytes())

    with open(path, "wb") as f:
        record(f, "meta/state_backend/cuda-cpp", np.array([1.0], dtype="<f4"))
        for k in ("l0w", "l0b", "l1w", "l1b", "l2w", "l2b", "outw", "outb"):
            record(f, f"nnue/weights/{k}", t[k])


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--check", action="store_true", help="変換して戻すと元と同じかを確かめる")
    ap.add_argument("nn_bin")
    ap.add_argument("state_bin", nargs="?")
    args = ap.parse_args()
    _, q = parse(args.nn_bin)
    t = to_float(q)
    if args.check:
        back = from_float(t)
        bad = {k: int((back[k] != q[k]).sum()) for k in q}
        print(f"元と違う重みの数: {bad}")
        return 1 if any(bad.values()) else 0
    if not args.state_bin:
        ap.error("state_bin が必要")
    write_state(args.state_bin, t)
    print(f"書きました: {args.state_bin}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
