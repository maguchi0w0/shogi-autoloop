# R2 アイデア抽出
## やること
下の「メモ」を1件ずつ、台帳の形に整える。台帳に既にある題（「既存の題」）と同じ内容のもの、やねうら王に既に入っているとメモから分かるものは除く。
ユーザーの手入力（source_name が user）は優先度を高めにする。

各項目の決め方:
- target: L0=環境と設定（ビルド最適化・規定の整合）、L1=USIオプションだけの変更、L2=探索パラメータの自動調整、L3=探索コードの変更、L4=評価関数の学習、L5=定跡
- scale: 数日以上かかる・構成を大きく変えるなら "large"（プロジェクト枠）。それ以外 "normal"
- route: 検定の経路。
  - "fg": 定跡（L5）と、初期局面から本番に近い持ち時間で指さないと効果が出ないUSIオプションの変更（定跡の設定、引き分けの評価、持ち時間の配分の設定）。コードを変えない案に使う。候補とチャンピオンを30秒+1秒・4スレッドで初期局面から対局させて判定する（+20未満の効果は通りにくいので、小さい調整には向かない）
  - "timepar": 時間管理・並列探索・Hash など、1スレッド・1手0.1秒では差が出ない**コードの変更**
  - "l0": L0。ほかは "normal"
- asset_url: 公開されている定跡ファイルを使う案なら、直接取得できるURL（メモにあるものだけ。推測で作らない）。無ければ空
- license: Stockfish・やねうら王由来は "GPL"（コードを使ってよい）。それ以外でライセンスが不明・非互換なら "idea-only"（考え方だけ使う）
- expected_elo: **Floodgate（300秒+10秒、いろいろな相手）で期待できるレートの伸び**。自己対局の短い検定で出るEloではない。チェスの値や、条件の違う公表値はそのまま使わず控えめにする。定跡・評価関数・時間の使い方のような大きい単位の変更は、根拠があれば数十になってよい。探索の小さな改良は1〜3が普通
- confidence: 0〜1。cost_hours: 1件の検定までの見込み時間（"fg" は 12〜24 が目安）
- fingerprint: 重複判定用の短い英語のキー（例 "sf-lmr-reduction-history-2024"）

## メモ
{input}

## 既存の題
{existing}

## 返すJSON
```json
{"ideas": [
  {"title": "", "claim": "", "source_name": "", "source_url": "", "source_type": "web|self|user",
   "evidence": "verified|reported|hypothesis", "target": "L3", "scale": "normal", "route": "normal",
   "applicability": "将棋に当てはまるか・注意点", "license": "GPL|idea-only",
   "expected_elo": 1.0, "confidence": 0.3, "cost_hours": 8, "fingerprint": "", "asset_url": ""}
]}
```
