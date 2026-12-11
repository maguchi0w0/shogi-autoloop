# 将棋AI 自動強化ループ

将棋エンジン「[やねうら王](https://github.com/yaneurao/YaneuraOu)」を、生成AI（Claude Code）と Python のグラフで約1か月改良し続けたときのソースコードです。

進行役は Python です。LLM は「調べる・設計する・実装する」ノードとして `claude -p` で呼ばれ、決まった形の JSON を返します。次にどこへ進むかと、改良を採用するかどうかは、Python が対局の統計（SPRT）を見て決めます。

```
【外側ループ】 Web調査・自主発案・人のメモ ─▶ 抽出 ─▶ 台帳（優先順位）
                   (LLM)                    (LLM)     (Python)
                                                         │
【内側ループ】 選ぶ ─▶ 設計 ─▶ 実装 ─▶ 検査・ビルド ─▶ SPRT ─▶ 念押し ─▶ 採用 ─▶ 記録
             (Python)  (LLM)   (LLM)     (Python)    (Python) (Python) (Python)  (LLM)
```

## 中身

| 場所 | 役割 |
|---|---|
| `autoloop/` | グラフ本体（`graph.py`）、台帳（SQLite）、LLM への指示文（`prompts/`）、状況ページ |
| `guard/` | 守る側。`claude` の起動ラッパー、サンドボックス、差分検査、採用の判定、監督役 |
| `tools/` | 自動対局（`match.py`）、定数の自動調整（`spsa.py`）、Floodgate のクライアント、ビルドなど |
| `config/` | 対局条件と、LLM ノードごとの権限（`claude/node-*.json`） |
| `externals/` | やねうら王などに加えた改造のパッチ |
| `deploy/` | systemd で常駐させる設定 |
| `PLAN.md` | 設計と決定の記録。Claude に読ませる設計書を兼ねる |

## 含めていないもの

次のものは、再配布できない、または秘密なので入っていません。各自で用意してください。

- **評価関数**: 下の手順で配布元から取得します。NAGISA_V3 / V4 は再配布が禁じられています。変換や追加学習をした結果も公開しないでください
- **定跡、dlshogi の学習済みモデル**: それぞれの配布元の条件に従ってください
- **やねうら王・BulletOu・YOSC の本体**: 公式リポジトリから取得し、パッチを当てます
- **Floodgate のパスワード（trip）、Discord の Webhook の URL**
- 実験の台帳、棋譜、実行ファイル

## 必要なもの

- Linux。開発に使ったのは NVIDIA GB10（ARM 20コア、メモリ121GB、Ubuntu）の1台だけで、**ほかの環境での動作は確かめていません**
- Python 3.12、g++、make、git、bubblewrap（`bwrap`）、7z を展開できる道具
- Claude Code の CLI。`claude.ai` のサブスクリプションでログインしておきます（API キーでの認証だと、課金を避けるために止まる作りです）
- GPU は、評価関数の追加学習と、ふかうら王との対局を使うときだけ必要です

対局条件（`config/match_profiles.json`）は20コアの前提です。コア数が違うときは `concurrency` と `Threads` を変えてください。

## 再現手順

Claude Code でこのフォルダを開き、「README の再現手順を、確かめながら1つずつ進めて」と頼んでも進められます。

### 1. 取得と Python の環境

```bash
git clone https://github.com/maguchi0w0/shogi-autoloop.git
cd shogi-autoloop
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python tools/setup_local.py paths
```

`setup_local.py paths` は、権限ファイルなどの中の `__SHOGI_ROOT__` を、clone した場所の絶対パスに書き換えます。

`cshogi` のビルドには Python の開発用ヘッダー（`python3-dev`）が要ります。

### 2. やねうら王を取得してビルド

```bash
git clone https://github.com/yaneurao/YaneuraOu.git YaneuraOu
git -C YaneuraOu switch -c maguchi 58f5935a37b1c24bf6aeafe969fc141d8eda1632
git -C YaneuraOu am "$PWD"/externals/yaneuraou-patches/*.patch
tools/build_yaneuraou.sh --out work/init/bin/YaneuraOu-NNUE
```

- 3行目のパッチを当てると、ループが育てた v12 の探索部から始まります。0から育て直すなら飛ばしてください
- ARM 以外の CPU では、環境変数 `SHOGI_TARGET_CPU` を指定します（例: `SHOGI_TARGET_CPU=AVX2 tools/build_yaneuraou.sh ...`）
- `maguchi` というブランチ名はコードの中で決め打ちなので、変えないでください

### 3. 評価関数を置き、最初のチャンピオンを作る

まず[水匠5](https://github.com/yaneurao/YaneuraOu/releases/tag/suisho5)（`Suisho5.7z`）で動かすのが簡単です。展開した `nn.bin` のあるフォルダを渡します。

```bash
.venv/bin/python tools/setup_local.py champion --engine work/init/bin/YaneuraOu-NNUE --eval-dir <nn.binのあるフォルダ> --fv-scale 24
.venv/bin/python guard/supervisor.py --write-manifest
```

できた版 `champion/v1` を凍結したものが、強さの物差し `anchors/suisho5` になります。

記事の v3 以降と同じ構成にするには、次の2つを変えてから手順2のビルドからやり直します。

- [NAGISA_V3](https://github.com/keinoda/YaneuraOu/releases/tag/nagisa-v3) の配布ページの条件を読み、`eval/nn.bin` と `eval/progress.bin` を取り出す
- `config/engine_edition` を `nagisa` にし、`--fv-scale 28` を指定する（パッチの 0003 が必要）

`autoloop/prompts/common.md` には、NAGISA_V3 と ARM 20コアの環境だと書いてあります。**自分の構成に合わせて書き直してください。** LLM はこれを前提に設計します。

### 4. 対局で確かめる

```bash
.venv/bin/python tools/match.py --profile stc --sprt "" --games 200 --engine1 champion/v1 --engine2 anchors/suisho5
```

中身が同じ2つの対局なので、Elo の差の範囲が0を含めば正常です。

### 5. 空回しでグラフを確かめる

偽のエンジンと偽の Claude で、グラフ全体が進むかを見ます。LLM の利用枠は使いません。

```bash
T=$(mktemp -d) && SHOGI_FAKE=1 SHOGI_AUTOLOOP_DB=$T/loop.db SHOGI_AUTOLOOP_STATE=$T/state SHOGI_AUTOLOOP_WORK=$T/work .venv/bin/python autoloop/graph.py run --ticks 200 --interval 0.1
```

続けて、Claude の CLI と権限ファイルが想定どおりに効くかを確かめます（短い呼び出しを数回します）。

```bash
.venv/bin/python tests/check_claude_cli.py
```

### 6. 本番を動かす

```bash
git clone https://github.com/official-stockfish/Stockfish.git deps/stockfish
mkdir -p logs/autoloop
.venv/bin/python autoloop/graph.py run
```

常駐させる方法、止め方、サンドボックスの設定は [deploy/README.md](deploy/README.md) にあります。止めるときは `touch autoloop/STOP` です。

**動かす前に知っておくこと**

- 対局で全コアを使い続けます。1件の検定に数時間から十数時間かかります
- サブスクリプションの利用枠を、上限まで使うことがあります。追加利用（usage credits）が無効になっていることと、Anthropic の利用規約を、自分で確かめてください
- LLM が書いたコードをビルドして実行します。`bwrap` のサンドボックスと差分検査を通しますが、安全を保証するものではありません

### 7. Floodgate に出す（任意）

`autoloop/fgname.py` の `PREFIX` と、`autoloop/kifu_page.html` の同じ名前（`my_engine_`）を、自分の登録名に変えます。`floodgate.json` の形は `tools/csa_client.py` の冒頭にあります。このファイルは権限を600にし、コミットしないでください。

**ループは、前回出した版から +50 Elo 以上伸びると自動で Floodgate に接続します。** 出したくないときは `touch FLOODGATE_STOP` を先に置いてください。

### 通知（任意）

Discord の Webhook の URL を `config/discord_webhook.url`（権限600）に書くと、採用や停止を知らせます。無ければ送りません。

## 手元と違うところ

公開にあたり、手元のコードから次を変えています。

- PC のパス、LAN のアドレス、Floodgate の登録名を、目印や仮の名前に置き換えた
- 状況ページは、既定で自分の PC からだけ見えるようにした
- `tools/setup_local.py` と、`SHOGI_TARGET_CPU` の指定を足した
- `PLAN.md` から、公開に向かない一部の節を除いた。日付や経緯は当時のまま

## ライセンス

このリポジトリは [GPL-3.0](LICENSE) です。やねうら王（GPL-3.0）の改造を含み、探索部の改造には [Stockfish](https://github.com/official-stockfish/Stockfish)（GPL-3.0）を参考にしたものがあります。

次のものは、元のライセンスに従います。

- `externals/BulletOu-*.patch`: [BulletOu](https://github.com/yaneurao/BulletOu)（MIT、`licenses/BulletOu-MIT.txt`）への修正
- `positions/start_sfens_ply24.txt`: [やねうら王互角局面集2025](https://github.com/yaneurao/YaneuraOu/releases/tag/BalancedPositions2025)（MIT）

土台のソフト、評価関数、定跡を公開してくださっている作者の皆さんに感謝します。
