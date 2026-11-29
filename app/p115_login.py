"""Interactive 115 login helper.

Run inside the container:

    docker exec -it <container> python -m app.p115_login

It supports both authentication modes of this service:

* ``--open``   (default when ``P115_AUTH=open``): scan the QR code printed in the
  terminal with the 115 app.  The resulting ``access_token`` / ``refresh_token``
  pair is written to ``P115_TOKEN_FILE`` and refreshed automatically later.
* ``--cookie`` (default when ``P115_AUTH=cookie``): scan the QR code and write a
  fresh cookie file to ``P115_COOKIE_FILE``.

The service itself never opens a browser; this helper is the only place that
needs the interactive QR scan.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

from .core.p115 import OpenTokens, TokenStore


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, "").strip() or default


def _login_open(args: argparse.Namespace) -> int:
    app_id = args.app_id or int(_env("P115_APP_ID", "0") or 0)

    # Directly save a token pair obtained elsewhere (e.g. https://api.oplist.org/).
    # Refreshing only needs the refresh_token, so the app_id is optional here.
    if args.access_token:
        if not args.refresh_token:
            print("--access-token 需要同时提供 --refresh-token", file=sys.stderr)
            return 2
        path = Path(args.token_file or _env("P115_TOKEN_FILE", "/data/state/p115-token.json"))
        TokenStore(path).save(
            OpenTokens(
                app_id=app_id,
                access_token=args.access_token,
                refresh_token=args.refresh_token,
                expires_at=0,
            )
        )
        print(f"已保存 access_token/refresh_token 到 {path}（首次调用时会自动刷新）")
        return 0

    if app_id <= 0:
        print(
            "缺少 P115_APP_ID。请在 115 开放平台创建应用后，把 client_id 填入环境变量；\n"
            "或在 https://api.oplist.org/ 获取令牌后用 --access-token/--refresh-token 保存。",
            file=sys.stderr,
        )
        return 2

    from p115client import P115OpenClient, check_response

    client = P115OpenClient(
        access_token="",
        refresh_token=args.refresh_token,
        app_id=app_id,
        console_qrcode=True,
    )
    print("请用 115 App 扫描下方二维码完成授权……", flush=True)
    resp = client.refresh_access_token()
    check_response(resp)
    data = resp.get("data") or {}
    access = str(data.get("access_token") or getattr(client, "access_token", ""))
    refresh = str(data.get("refresh_token") or getattr(client, "refresh_token", ""))
    if not access:
        print("授权失败：115 没有返回 access_token", file=sys.stderr)
        return 1
    try:
        expires_in = int(data.get("expires_in") or 7200)
    except (TypeError, ValueError):
        expires_in = 7200
    path = Path(
        args.token_file
        or _env("P115_TOKEN_FILE", "/data/state/p115-token.json")
    )
    TokenStore(path).save(
        OpenTokens(
            app_id=app_id,
            access_token=access,
            refresh_token=refresh,
            expires_at=time.time() + expires_in,
        )
    )
    print(f"授权成功，令牌已保存到 {path}")
    return 0


def _login_cookie(args: argparse.Namespace) -> int:
    from p115client import P115Client

    path = Path(
        args.cookie_file
        or _env("P115_COOKIE_FILE", "/data/state/115-cookies.txt")
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    client = P115Client(path)
    client.login(app="web", console_qrcode=True)
    try:
        client._write_cookies()
    except Exception:
        pass
    if not path.exists() or path.stat().st_size <= 20:
        print(f"登录似乎没有写入 cookie 文件：{path}", file=sys.stderr)
        return 1
    print(f"cookie 已更新：{path}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="115 登录助手（扫码）")
    parser.add_argument(
        "--open",
        dest="mode",
        action="store_const",
        const="open",
        help="使用 115 开放平台 access_token",
    )
    parser.add_argument(
        "--cookie",
        dest="mode",
        action="store_const",
        const="cookie",
        help="使用网页 cookie",
    )
    parser.add_argument("--app-id", type=int, default=0, help="115 开放平台 client_id")
    parser.add_argument("--token-file", default="", help="令牌保存路径")
    parser.add_argument("--cookie-file", default="", help="cookie 保存路径")
    parser.add_argument(
        "--access-token",
        default="",
        help="已有 access_token 时直接保存（配合 --refresh-token）",
    )
    parser.add_argument("--refresh-token", default="", help="已有 refresh_token 时直接保存")
    args = parser.parse_args(argv)

    mode = args.mode or (_env("P115_AUTH", "cookie").lower() or "cookie")
    try:
        if mode == "open":
            return _login_open(args)
        return _login_cookie(args)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
