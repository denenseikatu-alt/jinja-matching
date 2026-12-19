#!/usr/bin/env python3
"""YouTube の許可が切れたとき（invalid_grant など）に、許可を取り直す（2026-12-19 オーナー指示）。

鍵の値は画面にもログにも出さない。新しい鍵は ~/.video_env を書き換え、オーナーの Mac に戻すための
ファイル /mnt/user-data/outputs/reauth/video_secrets を作る（これを device_commit_files で
/Users/hiro/denen-automation/.video_secrets に書き戻し、書き戻したら消す）。

    python3 cloud/yt_reauth.py url          # 許可のページのアドレスを出す（オーナーに送る）
    python3 cloud/yt_reauth.py finish '<オーナーが貼った http://localhost:8765/?state=...&code=... のURL>'

url と finish は同じ作業場所（同じセッション）で続けて行う（途中の状態は ~/.yt_auth_pending.json）。
"""
from __future__ import annotations

import json
import os
import shlex
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
import yt_auth  # noqa: E402  ~/.video_env の YT_CLIENT_ID / YT_CLIENT_SECRET を読む

OUT = Path("/mnt/user-data/outputs/reauth/video_secrets")
ENV = Path.home() / ".video_env"


def need_client() -> None:
    if not (os.environ.get("YT_CLIENT_ID") and os.environ.get("YT_CLIENT_SECRET")):
        sys.exit("YT_CLIENT_ID / YT_CLIENT_SECRET がありません（Mac の鍵のファイルを取り込んで cloud/start.sh を実行してから）")


def finish(redirected: str) -> None:
    from google_auth_oauthlib.flow import Flow

    if not yt_auth.PENDING.is_file():
        sys.exit("先に `python3 cloud/yt_reauth.py url` を実行してください（同じセッションで）。")
    os.environ.setdefault("OAUTHLIB_INSECURE_TRANSPORT", "1")
    os.environ.setdefault("OAUTHLIB_RELAX_TOKEN_SCOPE", "1")
    pending = json.loads(yt_auth.PENDING.read_text(encoding="utf-8"))
    flow = Flow.from_client_config(yt_auth._client_config(), yt_auth.SCOPES,
                                   redirect_uri=yt_auth.REDIRECT_URI, state=pending["state"])
    flow.code_verifier = pending["verifier"]
    flow.fetch_token(authorization_response=redirected.strip())
    rt = flow.credentials.refresh_token
    if not rt:
        sys.exit("新しい許可が返りませんでした。`url` からやり直してください。")
    yt_auth.PENDING.unlink()
    cid, sec = os.environ["YT_CLIENT_ID"], os.environ["YT_CLIENT_SECRET"]
    lines = ["# 毎朝の動画づくり（jinja-matching の cloud/start.sh）用の YouTube の鍵。表示・コミットしないこと",
             f"export YT_CLIENT_ID={shlex.quote(cid)}",
             f"export YT_CLIENT_SECRET={shlex.quote(sec)}",
             f"export YT_REFRESH_TOKEN={shlex.quote(rt)}"]
    old = os.umask(0o077)
    try:
        OUT.parent.mkdir(parents=True, exist_ok=True)
        OUT.write_text("\n".join(lines) + "\n", encoding="utf-8")
        ENV.write_text("\n".join(lines[1:]) + "\nexport STYLE=talking\n", encoding="utf-8")
    finally:
        os.umask(old)
    os.environ["YT_REFRESH_TOKEN"] = rt
    print("新しい許可を作りました。次に device_commit_files で Mac の "
          "/Users/hiro/denen-automation/.video_secrets に書き戻し（force true）、"
          f"{OUT} を消してください。そのあと `python3 yt_auth.py check` で確かめます。")


def main() -> None:
    if len(sys.argv) >= 2 and sys.argv[1] == "url":
        need_client()
        yt_auth.cmd_url()
    elif len(sys.argv) >= 3 and sys.argv[1] == "finish":
        need_client()
        finish(sys.argv[2])
    else:
        print(__doc__)
        sys.exit(1)


if __name__ == "__main__":
    main()
