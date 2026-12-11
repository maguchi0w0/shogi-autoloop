# S 自主発案
## やること
公開情報にない改良案を考える。材料は次のとおり（Read/Grep/Glob で読める）:
- やねうら王のソース: {yaneuraou_src}
- 入力フォルダ: {ctx}（実験履歴 history.json、知見メモ knowledge.md、台帳の題 ideas.json）

案の種類:
- アブレーション（既存の枝刈り・延長などを1つ外す。チェス由来で将棋では効いていないかもしれないもの）
- 調整されていない定数の振り直し（探索パラメータ）
- 将棋特有の仮説（入玉、持ち駒、王手の連続、千日手）
- 惜しかった棄却（history.json の result が near_miss）の組み合わせ

最大8件。既にある案・既に試した案と同じものは挙げない。根拠が弱いことは evidence を "hypothesis" にして正直に書く。

## 返すJSON
```json
{"notes": [
  {"source_name": "self", "url": "", "title": "短い題", "summary": "何をどう変えるか、どのファイルのどこか（300字以内）",
   "claim": "期待する効果と理由", "evidence": "hypothesis", "date": ""}
]}
```
