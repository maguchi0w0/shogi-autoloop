# 2 移植の設計
## やること
台帳の案（下の「案」）を、やねうら王にどう入れるかを決める。コードはまだ書かない。
- やねうら王のソース（読み取り専用）: {yaneuraou_src}
- Stockfish のソース（あれば、読み取り専用）: {stockfish_src}
- 入力フォルダ: {ctx}（知見メモ knowledge.md、実験履歴 history.json）

確かめること:
1. その変更はやねうら王に既に入っていないか（入っていれば portable=false、理由「既に入っている」）
2. チェスと将棋の違い（持ち駒、王手の多さ、入玉、千日手）で意味が変わる部分
3. ライセンス: GPL互換でない出典はコードを写さず、考え方だけを使う
4. 変更が USI オプションの値だけで済むなら kind="options" とし、options に新しい値を書く（例 {"FV_SCALE": "26"}）。
   コードの変更が要るなら kind="code" とし、変更するファイル（source/ 以下の .cpp/.h のみ。Makefile は不可）と手順を plan に具体的に書く

   - 案の route が "fg" のとき（定跡、引き分けの評価、持ち時間の配分の設定など）は、必ず kind="options" とする。コードは変えない。tunables は書かない。
     エンジンが持っているオプションの名前と値の範囲は、ソースの usi_option.cpp・book/book.cpp・engine/yaneuraou-engine/ で確かめる。持ち時間の検定は 30秒+1秒・4スレッドで行う
   - 公開されている定跡ファイルを使う案は、asset に取得元を書く。ファイルはグラフ本体が取得して置き、BookDir・BookFile・USI_OwnBook=true・BookOnTheFly=true を自動で設定するので、options にこの4つは書かない。
     土台として IgnoreBookPly=true、BookMoves=999、BookDepthLimit=0、FlippedBook=true が入る。options には、これと違う値にしたいものと、
     手の選び方（BookEvalDiff、BookEvalBlackLimit、BookEvalWhiteLimit、BookIgnoreRate、NarrowBook など）を、配布元の勧める値をもとに必ず書く。
     取得できるのは `https://github.com/yaneurao/YaneuraOu/releases/download/` と `https://github.com/keinoda/YaneuraOu/releases/download/` で始まるURLの .zip / .7z / .db だけ。それ以外の場所にしかない資産は、asset に書いたうえで reason にその旨を書く（人が確かめる）。
     定跡の使い方は asset の mode で決まる:
     - "replace": チャンピオンの定跡の代わりに、この定跡だけを使う。初期局面から入っている定跡に使う
     - "overlay": チャンピオンが今使っている定跡の上に重ねる。新しい定跡にある局面は新しい定跡の手を指し、無い局面は今までの定跡の手を指す。
       途中の局面からの定跡（特定の戦型だけを深く掘ったもの、序盤を別の定跡で進める前提のもの）に使う
     - 省くと自動: 初期局面を含む定跡は "replace"、含まない定跡は "overlay" として扱う。
       初期局面を含まない定跡は、"replace" と書いても自動でチャンピオンの定跡に重ねる（Floodgateは必ず初期局面から始まり、単体では一度も引かれないため）
     重ねる仕組み: やねうら王は、BookFile が user_book1.db のとき、同じ BookDir の user_book1-000.db、user_book1-001.db … を番号順に先に引き、
     どれにも無い局面だけ user_book1.db を引く（book/book.cpp の get_book_names・find_in_books。オプションは無く、ファイルを置くだけ）。
     グラフ本体が新しいフォルダにこの名前でリンクを並べる（ファイルは結合も改変もしない）ので、options に書くことは無い。
     手の選び方の設定（BookEvalDiff など）は全部の層に同じ値が効く。チャンピオンの値を引き継ぐので、変えたいものだけ書く。
     チャンピオンが定跡を使っていないときに重ねる案は、自動では進まず人に回る。配布元の説明を読み、定跡がどの局面から始まるかを plan に書く
     options に書けないもの（書くと受け付けない）: Threads、USI_Hash、NetworkDelay、NetworkDelay2、MinimumThinkingTime、RoundUpToFullSecond、USI_Ponder、EvalDir、MaxMovesToDraw など、機械・通信・対局の決まりに関わるもの。値は文字列で、true / false は小文字で書く。
     license には再配布の可否を書く。Floodgateでの対局に使えない条件のものは portable=false とする
5. target が L0 の案は「探索を変えない高速化」だけを扱う。指し手や探索ノード数が1つでも変わる変更は portable=false とする（対局せず、benchのノード数の一致と速さで判定するため）
6. 調整する定数（tunables）: 定数の良い値がはっきりしないときは、SPSA（自己対局による自動調整）に任せる。
   - target が L2 の案は必ず tunables を書く。案が挙げる定数と、それと組になる定数を1〜8個選ぶ
   - L3 の案でも、変更の効きが定数の値に左右されるなら書いてよい（差が出なかったときだけ調整する）
   - 各定数に name・default（今の値）・min・max を整数で書く。範囲は今の値の前後に、意味のある幅でとる（0〜2倍が目安）
   - 探索コードの定数は name を `spsa_` で始める。plan には次の形で書き換えるよう指示する:
     yaneuraou-search.cpp の `%%TUNE_DECLARATION%%` の行の直後に、定数ごとに次の2行を置き（1行に1定数）、使う場所をこの変数に変える
     ```
     int spsa_名前 = 今の値;
     TUNE(SetRange(min, max), spsa_名前);
     ```
   - 既存のUSIオプション（FV_SCALE など）を調整するときは kind="options" とし、name はオプション名のままにする

## 案
{input}

## 返すJSON
asset は、公開の定跡ファイルを使う案のときだけ書く（使わないなら省く）。
```json
{"portable": true, "reason": "", "kind": "code|options", "options": {},
 "tunables": [{"name": "spsa_ttpv_reduction", "default": 1013, "min": 0, "max": 2000}],
 "asset": {"kind": "book", "url": "", "member": "書庫の中で使う .db の名前（1つだけなら空）", "mode": "replace|overlay（省くと自動）", "license": ""},
 "files": ["source/engine/yaneuraou-engine/yaneuraou-search.cpp"],
 "plan": "実装の手順（実装ノードがこれだけ読めば作業できる具体さで）", "risk": "壊しうる点"}
```
