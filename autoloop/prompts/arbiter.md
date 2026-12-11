# 相互レビュー（{kind}）: 判定役
## やること
審査役の結果をまとめて判定する。1体でも critical を出していれば approve にしない。
- approve: 進めてよい
- fix: 指摘を直せば見込みがある（直すことを書く）
- reject: 見込みが薄い

## 審査の対象
{input}

## 審査の結果
{reviews}

## 返すJSON
```json
{"verdict": "approve|fix|reject", "reason": "理由（300字以内）", "fixes": ["直すこと"]}
```
