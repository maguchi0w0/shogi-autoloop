#!/usr/bin/env python3
"""棋譜再生盤(kifu_viewer.html)を作る。見本として表示するCSA棋譜を1つ埋め込む。

  .venv/bin/python tools/build_kifu_viewer.py games/<棋譜>.csa
"""

import argparse
import html
import os

HERE = os.path.dirname(os.path.abspath(__file__))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("csa", help="見本として埋め込むCSA棋譜")
    ap.add_argument("--my-name", default="my_engine", help="この名前（または版ごとの登録名 my_engine_<版名>）が後手なら、盤を反転して自分を手前に表示する")
    ap.add_argument("--out", default=os.path.join(HERE, "..", "kifu_viewer.html"))
    args = ap.parse_args()

    with open(os.path.join(HERE, "kifu_viewer_template.html")) as f:
        template = f.read()
    with open(args.csa) as f:
        csa = f.read()
    if "</script" in csa.lower():
        raise SystemExit("棋譜に </script が含まれているため埋め込めません")

    page = template.replace("%%SAMPLE_CSA%%", csa).replace("%%MY_NAME%%", html.escape(args.my_name, quote=True))
    with open(args.out, "w") as f:
        f.write(page)
    print(f"作成しました: {os.path.normpath(args.out)}")


if __name__ == "__main__":
    main()
