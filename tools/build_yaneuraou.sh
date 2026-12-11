#!/usr/bin/env bash
# やねうら王をGB10（aarch64）向けにビルドする。自動ループのビルドノードもこれを使う。
# ほかのCPUでは環境変数 SHOGI_TARGET_CPU を指定する（例: AVX2、ZEN3。やねうら王の Makefile の TARGET_CPU の値）。
#
# 使い方:
#   tools/build_yaneuraou.sh --out <出力ファイル> [--src <やねうら王のフォルダ>] [--edition nnue|material|deep] [--jobs N] [--sanitize] [--pgo <評価関数のフォルダ>]
#
#   --src     既定は ~/shogi/YaneuraOu。実験では work/<実験ID>/YaneuraOu（worktree）を渡す
#   --edition 既定は config/engine_edition の中身（無ければ nnue）。nnue=水匠5の形式 / nagisa=NAGISA_V3の形式 / material / deep
#   --out     できた実行ファイルの置き場所（例: work/exp001/bin/YaneuraOu-NNUE）
#   --sanitize AddressSanitizer＋UBSan を入れた検査用ビルド（採用前の検査に使う。中間ファイルは別の場所）
#   --pgo     プロファイルに基づく最適化ビルド（Floodgateに出す版を作る。benchを1回流して統計を取り、作り直す）
#
# 中間ファイルは <src>/obj/<edition>/ に分けて置くので、エディションを切り替えても clean は不要。
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SRC="$ROOT/YaneuraOu"
EDITION="$(cat "$ROOT/config/engine_edition" 2>/dev/null || echo nnue)"
OUT=""
JOBS="$(nproc)"
SANITIZE=""
PGO_EVAL=""

while [ $# -gt 0 ]; do
  case "$1" in
    --src) SRC="$2"; shift 2 ;;
    --edition) EDITION="$2"; shift 2 ;;
    --out) OUT="$2"; shift 2 ;;
    --jobs) JOBS="$2"; shift 2 ;;
    --sanitize) SANITIZE=1; shift ;;
    --pgo) PGO_EVAL="$(cd "$2" && pwd)"; shift 2 ;;
    *) echo "不明な引数: $1" >&2; exit 2 ;;
  esac
done
[ -n "$OUT" ] || { echo "--out が必要です" >&2; exit 2; }

SRC="$(cd "$SRC" && pwd)"
OUT="$(mkdir -p "$(dirname "$OUT")" && cd "$(dirname "$OUT")" && pwd)/$(basename "$OUT")"

T="$ROOT/deps/tensorrt/root/usr"
EXTRA_CPPFLAGS="-flax-vector-conversions"
EXTRA_LDFLAGS=""
case "$EDITION" in
  nnue)     ED=YANEURAOU_ENGINE_NNUE ;;
  # NAGISA_V3: 進行度8区分で層を選ぶ。nn.bin は9層持つので1層足す。評価関数は別に置く（再配布禁止なのでgitに入れない）
  nagisa)   ED=YANEURAOU_ENGINE_SFNN_halfkahm2_1024_15_64_progress8
            export NNUE_SFNN_EXTRA_LAYER_STACKS=1
            export PATH="$ROOT/.venv/bin:$PATH" ;;
  # NAGISA_V4: V3と同じ作りで、入力側の幅が2304（V3は1024）。進行度のファイルはV3と同じ
  nagisa4)  ED=YANEURAOU_ENGINE_SFNN_halfkahm2_2304_15_64_progress8
            export NNUE_SFNN_EXTRA_LAYER_STACKS=1
            export PATH="$ROOT/.venv/bin:$PATH" ;;
  material) ED=YANEURAOU_ENGINE_MATERIAL ;;
  deep)     ED=YANEURAOU_ENGINE_DEEP_TENSOR_RT_UBUNTU
            EXTRA_CPPFLAGS="$EXTRA_CPPFLAGS -I$T/include/aarch64-linux-gnu"
            # TensorRTが libnvinfer_builder_resource を dlopen するので RUNPATH ではなく RPATH にする
            EXTRA_LDFLAGS="-L$T/lib/aarch64-linux-gnu -Wl,--disable-new-dtags,-rpath,$T/lib/aarch64-linux-gnu"
            export PATH="/usr/local/cuda/bin:$PATH"
            export NVCC_APPEND_FLAGS='-gencode arch=compute_121,code=sm_121' ;;
  *) echo "不明なエディション: $EDITION" >&2; exit 2 ;;
esac

BUILD="$SRC/obj/$EDITION${SANITIZE:+-sanitize}${PGO_EVAL:+-pgo}"
if [ -n "$SANITIZE" ]; then
  EXTRA_CPPFLAGS="$EXTRA_CPPFLAGS -fsanitize=address,undefined -fno-omit-frame-pointer -g"
  EXTRA_LDFLAGS="$EXTRA_LDFLAGS -fsanitize=address,undefined"
fi
mkdir -p "$BUILD"
build() {
  make -C "$SRC/source" -j"$JOBS" tournament \
    TARGET_CPU="${SHOGI_TARGET_CPU:-ARMV8_DOTPROD}" YANEURAOU_EDITION="$ED" COMPILER=g++ \
    OBJDIR="$BUILD" TARGETDIR="$BUILD" \
    EXTRA_CPPFLAGS="$EXTRA_CPPFLAGS $1" EXTRA_LDFLAGS="$EXTRA_LDFLAGS $2"
}
if [ -n "$PGO_EVAL" ]; then
  find "$BUILD" -type f -delete
  build "-fprofile-generate -fprofile-update=single" "-fprofile-generate"
  # 中間ファイルのフォルダには eval/ があるので、別のフォルダから流す（統計は実行ファイルの場所によらず中間ファイルの横に書かれる）
  RUN="$BUILD/pgo-run"
  mkdir -p "$RUN"
  cp "$BUILD/YaneuraOu-by-gcc" "$RUN/engine"
  ln -sfn "$PGO_EVAL" "$RUN/eval"
  printf 'usi\nsetoption name Threads value 1\nisready\nbench 64 1 15 default depth\nquit\n' | "$RUN/engine" > "$RUN/bench.log" 2>&1 || true
  grep -q "Nodes searched" "$RUN/bench.log" || { echo "PGOのbenchが完走しなかった:" >&2; tail -3 "$RUN/bench.log" >&2; exit 1; }
  find "$BUILD" -name '*.o' -delete
  rm -f "$BUILD/YaneuraOu-by-gcc"
  build "-fprofile-use -fprofile-correction -Wno-missing-profile" "-fprofile-use"
else
  build "" ""
fi

cp "$BUILD/YaneuraOu-by-gcc" "$OUT"
echo "ビルド完了: $OUT"
