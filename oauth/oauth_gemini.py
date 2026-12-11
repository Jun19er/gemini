#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
用 OAuth / 服务账号访问 Gemini API，替代“脚本自动填 Gmail 密码 + TOTP”。

依赖：
    pip install google-auth google-auth-oauthlib requests

准备（OAuth 用户授权方式）：
  1. 在 Google Cloud Console 创建 OAuth 客户端 ID，类型选“桌面应用”。
  2. 下载 client_secret.json，放到本目录（或运行时用 --client-secrets 指定）。
  3. 如果 OAuth 应用处于“测试”状态，把要登录的 Gmail 加为测试用户。

用法：
  # 给单个账号做一次授权（浏览器里手动登录/同意，token 存到 tokens/）
  python oauth_gemini.py --setup --email you@gmail.com

  # 给 CSV 里所有邮箱依次授权（已有 token 的跳过）
  python oauth_gemini.py --setup --csv ../accounts_bitbrowser.csv

  # 用已授权账号调用 Gemini
  python oauth_gemini.py --email you@gmail.com --prompt "你好"

  # 更推荐：服务账号，完全不需要浏览器登录，也不会触发账号风控
  python oauth_gemini.py --service-account key.json --prompt "你好"
"""

import argparse
import json
import sys
from pathlib import Path

try:
    import requests
    from google.auth.transport.requests import Request
    from google.oauth2 import service_account
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
except ImportError as e:
    print(f"[X] 缺少依赖：{e}")
    print('    请运行：pip install google-auth google-auth-oauthlib requests')
    sys.exit(1)

BASE_DIR = Path(__file__).resolve().parent
TOKEN_DIR = BASE_DIR / "tokens"
DEFAULT_CLIENT_SECRET = BASE_DIR / "client_secret.json"
DEFAULT_CSV = BASE_DIR.parent / "accounts_bitbrowser.csv"
SCOPES = ["https://www.googleapis.com/auth/cloud-platform"]
API_BASE = "https://generativelanguage.googleapis.com/v1beta"
DEFAULT_MODEL = "gemini-2.0-flash"


def token_path(email: str) -> Path:
    return TOKEN_DIR / f"{email}.json"


def load_user_creds(email: str):
    path = token_path(email)
    if not path.exists():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    return Credentials(
        token=data.get("token"),
        refresh_token=data.get("refresh_token"),
        token_uri=data.get("token_uri", "https://oauth2.googleapis.com/token"),
        client_id=data.get("client_id"),
        client_secret=data.get("client_secret"),
        scopes=data.get("scopes", SCOPES),
    )


def save_user_creds(email: str, creds) -> None:
    TOKEN_DIR.mkdir(parents=True, exist_ok=True)
    data = {
        "token": creds.token,
        "refresh_token": creds.refresh_token,
        "token_uri": creds.token_uri,
        "client_id": creds.client_id,
        "client_secret": creds.client_secret,
        "scopes": list(creds.scopes or SCOPES),
    }
    token_path(email).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[*] token 已保存：{token_path(email)}")


def setup_oauth(email: str, client_secret: Path) -> bool:
    if not client_secret.exists():
        print(f"[X] 找不到 OAuth 客户端配置：{client_secret}")
        print("    请把 client_secret.json 放到本目录，或用 --client-secrets 指定。")
        return False
    print(f"\n===== OAuth 授权：{email} =====")
    print("[*] 接下来会打开浏览器，请手动登录该 Google 账号并同意授权。")
    flow = InstalledAppFlow.from_client_secrets_file(str(client_secret), SCOPES)
    creds = flow.run_local_server(port=0, prompt="consent")
    save_user_creds(email, creds)
    print(f"[OK] {email} 授权完成。")
    return True


def setup_from_csv(csv_path: Path, client_secret: Path) -> None:
    import csv
    with csv_path.open(encoding="utf-8-sig", newline="") as f:
        emails = [r["email"].strip() for r in csv.DictReader(f) if r.get("email", "").strip()]
    print(f"[*] CSV 中共 {len(emails)} 个邮箱。")
    for email in emails:
        if load_user_creds(email):
            print(f"[skip] {email} 已有 token，跳过。")
            continue
        setup_oauth(email, client_secret)


def get_token(creds) -> str:
    if creds.expired and creds.refresh_token:
        print("[*] token 已过期，正在刷新 ...")
        creds.refresh(Request())
    return creds.token


def service_account_creds(key_path: Path):
    if not key_path.exists():
        print(f"[X] 找不到服务账号 key：{key_path}")
        return None
    return service_account.Credentials.from_service_account_file(str(key_path), scopes=SCOPES)


def call_gemini(creds, prompt: str, model: str = DEFAULT_MODEL) -> None:
    token = get_token(creds)
    url = f"{API_BASE}/models/{model}:generateContent"
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.7},
    }
    resp = requests.post(
        url,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        json=payload,
        timeout=60,
    )
    if resp.status_code >= 400:
        print(f"[X] Gemini API 失败 HTTP {resp.status_code}：{resp.text[:500]}")
        return
    data = resp.json()
    try:
        text = data["candidates"][0]["content"]["parts"][0]["text"]
        print("\n----- Gemini -----\n" + text)
    except (KeyError, IndexError):
        print(json.dumps(data, ensure_ascii=False, indent=2))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--setup", action="store_true", help="只做 OAuth 授权并保存 token")
    ap.add_argument("--email", help="要授权/使用的 Gmail")
    ap.add_argument("--csv", help="批量授权：从 CSV 的 email 列读取")
    ap.add_argument("--client-secrets", default=str(DEFAULT_CLIENT_SECRET), help="OAuth 客户端配置 json")
    ap.add_argument("--service-account", help="服务账号 key.json，使用此模式时不需要 OAuth 登录")
    ap.add_argument("--prompt", help="要发送给 Gemini 的问题；不传则只做授权/不调用")
    ap.add_argument("--model", default=DEFAULT_MODEL, help=f"Gemini 模型，默认 {DEFAULT_MODEL}")
    args = ap.parse_args()

    if args.setup:
        if args.csv:
            setup_from_csv(Path(args.csv), Path(args.client_secrets))
        elif args.email:
            setup_oauth(args.email, Path(args.client_secrets))
        else:
            print(f"[*] 未指定 --email/--csv，默认使用 {DEFAULT_CSV}")
            setup_from_csv(DEFAULT_CSV, Path(args.client_secrets))
        return

    if not args.prompt:
        print("[X] 请传 --prompt，或加 --setup 只做授权。")
        return

    if args.service_account:
        creds = service_account_creds(Path(args.service_account))
        if creds:
            call_gemini(creds, args.prompt, args.model)
        return

    if not args.email:
        print("[X] 请传 --email，或用 --service-account。")
        return
    creds = load_user_creds(args.email)
    if not creds:
        print(f"[X] {args.email} 尚未授权，请先运行：")
        print(f"    python {Path(__file__).name} --setup --email {args.email}")
        return
    call_gemini(creds, args.prompt, args.model)

    if creds.refresh_token and creds.token != json.loads(token_path(args.email).read_text(encoding="utf-8")).get("token"):
        save_user_creds(args.email, creds)


if __name__ == "__main__":
    main()
