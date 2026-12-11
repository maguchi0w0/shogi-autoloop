# 外部リポジトリ

やねうら王・BulletOu・YOSC は上位リポジトリには入れず、それぞれの git で管理する（`.gitignore` で除外）。

- 自分の改造は各リポジトリの **`maguchi` ブランチ**にコミットする
- `lock.txt`: 「名前 取得元URL 基準コミット」。基準コミット＝改造前の公式のコミット
- `yaneuraou-patches/`: 基準コミットから v12 までの改造16件（`git format-patch`）。番号順に、
  0002=v2、0003=NAGISA_V3の形式への対応（v3）、0004以降=自動ループが採用した変更
- `BulletOu-0001-*.patch`: ARM（aarch64）でビルドするための修正
- 自動ループの実験は `YaneuraOu` の worktree（`/work/` 以下、git管理外）で行い、採用されたら `maguchi` ブランチに取り込んでタグを付ける。ブランチ名はコードの中で決め打ちなので変えない

## 作り直す手順

```
git clone https://github.com/yaneurao/YaneuraOu.git YaneuraOu
git -C YaneuraOu switch -c maguchi 58f5935a37b1c24bf6aeafe969fc141d8eda1632

# v12 の探索部から始めるとき（0から育て直すなら、この行は飛ばす）
git -C YaneuraOu am "$PWD"/externals/yaneuraou-patches/*.patch

# 評価関数の追加学習（L4）も使うときだけ
git clone https://github.com/yaneurao/BulletOu.git BulletOu
git -C BulletOu switch -c maguchi cbc71ddf010746453752148518add124163bb3e9
git -C BulletOu am "$PWD"/externals/BulletOu-*.patch
git clone https://github.com/yaneurao/YaneuraOu-ScriptCollection.git YOSC
git -C YOSC switch -c maguchi 4776f771f70d1b9e6d3a84cf064f36433de340eb
```

設定ファイルは `config/` に置き、各リポジトリ側からはシンボリックリンクで参照する:

| 実体 | リンク |
|---|---|
| `config/bulletou-settings-smoke.json` | `BulletOu/bulletou-settings-smoke.json` |
| `config/gensfen-settings.json5` | `YOSC/GenSfen/settings/gensfen-settings.json5` |
| `config/gensfen-engine_options.txt` | `YaneuraOu/gensfen/engine_options.txt` |

ビルド方法は `PLAN.md` の Phase 0・3・5 を参照。
