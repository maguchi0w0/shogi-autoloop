# shogi-autoloop

生成AI（Claude Code）に将棋エンジンの改良案を探させ、実装させ、対局で強くなったものだけを採用する。これを自動で繰り返すプログラムです。

改良の対象は、オープンソースの将棋エンジン「[やねうら王](https://github.com/yaneurao/YaneuraOu)」です。

## 特徴

- **進行役は Python です。** LLM は「調べる」「設計する」「実装する」などの決まった仕事だけを受け持ち、結果を JSON で返します。次に何をするかは Python が決めます
- **採用するかどうかは対局で決めます。** いまの最新版と数百〜数万局を指し、統計検定（SPRT）に通った変更だけを取り込みます。LLM の「強くなったはず」という意見では採用しません
- **LLM にできることを絞っています。** Web を見るノードは手元のファイルを読めず、コードを書くノードはコマンドを実行できません。書かれたコードは、ネットワークのないサンドボックスの中でビルドして対局させます
- **途中で止まっても続きから再開します。** 状態はすべて SQLite に保存します

## 仕組み

2つのループが同時に動きます。

```mermaid
flowchart LR
  subgraph outer[案を集めるループ]
    R[Web調査<br>LLM] --> X[案の整理<br>LLM]
    S[自主発案<br>LLM] --> X
    X --> L[(案の台帳<br>Python)]
  end
  subgraph inner[1件ずつ試すループ]
    P[選ぶ<br>Python] --> D[設計<br>LLM]
    D --> I[実装<br>LLM]
    I --> B[検査・ビルド<br>Python]
    B -->|失敗| I
    B --> T[対局で検定<br>Python]
    T -->|合格| V[長い持ち時間で確認<br>Python]
    V -->|合格| A[採用<br>Python]
    T -->|不合格| K[記録<br>LLM]
    V -->|不合格| K
    A --> K
  end
  L --> P
```

改良がたまると、コンピュータ将棋の対局サーバー [Floodgate](http://wdoor.c.u-tokyo.ac.jp/shogi/) に参加して、ほかのソフトとの対局で強さを確かめることもできます。

## 約1か月動かした結果

ARM の小型 PC（NVIDIA GB10）1台で動かしました。

| 項目 | 結果 |
|---|---|
| 実験 | 93件（採用10件、棄却52件、設計の段階で見送り25件、その他6件） |
| 強さの変化 | 開始時の版と比べて +238 Elo（100局で約80勝にあたる差）。このうち +124 は、人が評価関数を差し替えた分 |
| Floodgate の順位 | 最高5位（106ソフト中）。最後の版は14位（104ソフト中） |

強さの変化は、最後から2番目の版を、短い持ち時間で開始時の版と2万局対局させて測った値です。土台のやねうら王、評価関数、定跡は、ほかの作者の方の成果です。

## 動かすのに必要なもの

- Linux と Python 3.12
- `g++`、`make`、`git`、`python3-dev`、`bubblewrap`、7z を展開できるソフト
- [Claude Code](https://code.claude.com/docs) の CLI と、Claude のサブスクリプション（API キーでの認証では、意図しない課金を避けるため動きません）
- できれば20コア程度の CPU。対局を並べて数をこなすので、コアが少ないほど1件の検定に時間がかかります

> [!NOTE]
> 動作を確かめたのは ARM の Linux 1台だけです。x86 の CPU でも動くように CPU の種類を指定できますが、未確認です。

## 試す

手順を Claude Code に任せることもできます。clone したフォルダで Claude Code を開き、「README の手順を、確かめながら1つずつ進めて」と頼んでください。

### 1. 準備

```bash
git clone https://github.com/maguchi0w0/shogi-autoloop.git
cd shogi-autoloop
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python tools/setup_local.py paths
```

最後の行は、設定ファイルの中の `__SHOGI_ROOT__` を、clone した場所のパスに書き換えます。

### 2. やねうら王をビルドする

```bash
git clone https://github.com/yaneurao/YaneuraOu.git YaneuraOu
git -C YaneuraOu switch -c maguchi 58f5935a37b1c24bf6aeafe969fc141d8eda1632
git -C YaneuraOu am "$PWD"/externals/yaneuraou-patches/*.patch
tools/build_yaneuraou.sh --out work/init/bin/YaneuraOu-NNUE
```

- `git am` の行は、このプログラムが見つけた改良を当てます。改良前のやねうら王から始めたいときは飛ばしてください
- x86 の CPU では、ビルドの行の前に `SHOGI_TARGET_CPU=AVX2` のように付けます。値はやねうら王の `Makefile` の `TARGET_CPU` から選びます
- ブランチ名 `maguchi` はプログラムが参照するので、変えないでください

### 3. 評価関数を用意する

評価関数は、局面の良し悪しを点数にするデータです。このリポジトリには含まれていません。

[水匠5](https://github.com/yaneurao/YaneuraOu/releases/tag/suisho5) の `Suisho5.7z` をダウンロードして展開し、`nn.bin` のあるフォルダを指定します。

```bash
.venv/bin/python tools/setup_local.py champion --engine work/init/bin/YaneuraOu-NNUE --eval-dir <nn.binのあるフォルダ> --fv-scale 24
.venv/bin/python guard/supervisor.py --write-manifest
```

これで最初の版 `champion/v1` と、強さを測る基準 `anchors/suisho5` ができます。

### 4. 動作を確かめる

同じエンジンどうしを対局させます。Elo の差の範囲に0が入っていれば正常です。

```bash
.venv/bin/python tools/match.py --profile stc --sprt "" --games 200 --engine1 champion/v1 --engine2 anchors/suisho5
```

次に、偽のエンジンと偽の LLM で、ループ全体を空回しします。Claude の利用枠は使いません。

```bash
T=$(mktemp -d) && SHOGI_FAKE=1 SHOGI_AUTOLOOP_DB=$T/loop.db SHOGI_AUTOLOOP_STATE=$T/state SHOGI_AUTOLOOP_WORK=$T/work .venv/bin/python autoloop/graph.py run --ticks 200 --interval 0.1
```

最後に、LLM の権限の制限が効いているかを確かめます。Claude を数回呼び出します。

```bash
.venv/bin/python tests/check_claude_cli.py
```

### 5. 自分の環境に合わせる

- `autoloop/prompts/common.md`: LLM に伝える前提（CPU と評価関数の種類）です。ARM の20コアと NAGISA_V3 という評価関数の前提で書かれているので、**必ず自分の環境に書き換えてください**
- `config/match_profiles.json`: 同時に指す局数（`concurrency`）とスレッド数（`Threads`）です。20コア向けの値なので、コア数に合わせて変えます

変えたあとは、`guard/supervisor.py --write-manifest` をもう一度実行します。採用の基準などが知らないうちに書き換わっていないかを、この一覧で見張っています。

### 6. ループを動かす

> [!WARNING]
> - すべてのコアを使って対局し続けます
> - Claude の利用枠を上限まで使うことがあります。追加利用（usage credits）の設定と、Anthropic の利用規約を先に確かめてください
> - LLM が書いたコードを手元でビルドして実行します。サンドボックスと差分検査を通しますが、安全を保証するものではありません
> - 改良がたまると、自動で Floodgate に接続しようとします。参加しないときは、先に `touch FLOODGATE_STOP` を実行してください

```bash
git clone https://github.com/official-stockfish/Stockfish.git deps/stockfish
mkdir -p logs/autoloop
.venv/bin/python autoloop/graph.py run
```

止めるときは、別のターミナルで `touch autoloop/STOP` を実行します。常駐させる方法は [deploy/README.md](deploy/README.md) にあります。

状況は、次のコマンドを動かして `http://localhost:8765/` で見られます。

```bash
.venv/bin/python autoloop/web.py
```

## そのほかの設定

<details>
<summary>Floodgate に参加する</summary>

1. `autoloop/fgname.py` の `PREFIX` と、`autoloop/kifu_page.html` の `ME_PREFIX` を、自分の登録名に変えます（初期値は `my_engine_`）
2. `FLOODGATE_STOP` を置いていれば消します
3. `tools/csa_client.py` の冒頭の例を見て `floodgate.json` を作り、`chmod 600 floodgate.json` を実行します。パスワードを含むので、公開しないでください

</details>

<details>
<summary>Discord に通知する</summary>

Webhook の URL を `config/discord_webhook.url` に書き、権限を600にします。採用や停止が通知されます。

</details>

<details>
<summary>NAGISA_V3 の評価関数を使う</summary>

上の結果は、途中から [NAGISA_V3](https://github.com/keinoda/YaneuraOu/releases/tag/nagisa-v3) の評価関数を使ったものです。配布ページの条件を確かめてから、次のようにします。再配布は禁じられています。

1. 配布ファイルから `eval/nn.bin` と `eval/progress.bin` を取り出す
2. `config/engine_edition` の中身を `nagisa` に変える
3. 手順2のパッチを当てた状態でビルドし直し、手順3を `--fv-scale 28` で行う（すでに `champion/` と `anchors/` があるときは、先に消す）

</details>

## ファイルの構成

| 場所 | 内容 |
|---|---|
| `autoloop/` | ループの本体、LLM への指示文（`prompts/`）、状況ページ |
| `guard/` | 採用の判定、サンドボックス、差分検査、Claude の呼び出し |
| `tools/` | 自動対局、定数の自動調整、ビルド、Floodgate のクライアント |
| `config/` | 対局の条件と、LLM の権限 |
| `externals/` | やねうら王と BulletOu（評価関数の学習ソフト）に当てるパッチ |
| `positions/` | 対局の開始局面 |
| `deploy/` | systemd で常駐させる設定 |
| `PLAN.md` | 開発中の設計メモ。検討の経緯や、今は使っていない案も残っています |

## ライセンス

[GPL-3.0](LICENSE) です。やねうら王（GPL-3.0）の改造を含み、探索の改良には [Stockfish](https://github.com/official-stockfish/Stockfish)（GPL-3.0）を参考にしたものがあります。

次のものは MIT ライセンスです（`licenses/`）。

- `externals/BulletOu-*.patch`: [BulletOu](https://github.com/yaneurao/BulletOu) への修正
- `positions/start_sfens_ply24.txt`: [やねうら王互角局面集2025](https://github.com/yaneurao/YaneuraOu/releases/tag/BalancedPositions2025)

## 謝辞

やねうら王、BulletOu、水匠、NAGISA、Stockfish をはじめ、ソフトやデータを公開されている作者の皆さんに感謝します。
