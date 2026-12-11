#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
保存页面上的二维码，并支持点击“刷新/Refresh”后重新保存。

依赖：pip install playwright requests

用法：
  # 直接给 CDP ws 地址（比特浏览器 /browser/open 返回的 ws）
  python qr_capture.py --ws ws://127.0.0.1:xxxx/devtools/browser/xxxx --count 5

  # 或给比特窗口 id，脚本自己调本地 API 拿 ws
  python qr_capture.py --profile-id <窗口id> --count 5 --refresh

  # 自定义二维码 / 刷新按钮选择器
  python qr_capture.py --ws <ws> --qr-selector 'canvas.qr' --refresh-selector 'button:has-text("刷新")'
"""

import argparse
import time
from pathlib import Path

import requests
from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_OUT = BASE_DIR / "qrcodes"
DEFAULT_API = "http://127.0.0.1:54345"

QR_SELECTORS = [
    'img[src*="qr" i]',
    'img[alt*="QR" i]',
    'canvas',
    'svg[role="img"]',
    '.qrcode',
    '.qr-code',
    '[class*="qrcode" i]',
    '[data-test-id*="qr" i]',
    '[aria-label*="QR" i]',
]
REFRESH_SELECTORS = [
    'button:has-text("Refresh")',
    'button:has-text("刷新")',
    'button:has-text("重新生成")',
    '[aria-label*="Refresh" i]',
    '[aria-label*="刷新"]',
    '[data-test-id*="refresh" i]',
    'div[role="button"]:has-text("Refresh")',
    'div[role="button"]:has-text("刷新")',
]


def api_key() -> str:
    key_file = BASE_DIR / "api_key.txt"
    if key_file.exists():
        return "".join(key_file.read_text(encoding="utf-8-sig").split())
    return ""


def get_ws(profile_id: str, api_base: str) -> str:
    headers = {}
    key = api_key()
    if key:
        headers["x-api-key"] = key
    resp = requests.post(
        api_base.rstrip("/") + "/browser/open",
        json={"id": profile_id},
        headers=headers,
        timeout=15,
    )
    data = resp.json()
    if not data.get("success"):
        raise RuntimeError(f"打开比特窗口失败：{data}")
    return data["data"]["ws"]


def find_qr(page, selector: str | None):
    selectors = [selector] if selector else QR_SELECTORS
    for p in page.context.pages:
        for frame in p.frames:
            for sel in selectors:
                try:
                    loc = frame.locator(sel).first
                    if loc.count() and loc.is_visible():
                        return loc
                except Exception:
                    continue
    return None


def click_refresh(page, selector: str | None) -> bool:
    selectors = [selector] if selector else REFRESH_SELECTORS
    for p in page.context.pages:
        for frame in p.frames:
            for sel in selectors:
                try:
                    loc = frame.locator(sel).first
                    loc.wait_for(state="visible", timeout=1500)
                    loc.click()
                    print(f"[*] 已点击刷新按钮：{sel}")
                    return True
                except Exception:
                    continue
    return False


def pick_page(context):
    for p in context.pages:
        try:
            body = p.inner_text("body", timeout=1500)
        except Exception:
            continue
        if any(k in body.lower() for k in ("qr", "扫码", "二维码", "verify", "验证")):
            return p
    return context.pages[0] if context.pages else context.new_page()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ws", help="CDP ws 地址")
    ap.add_argument("--profile-id", help="比特窗口 id")
    ap.add_argument("--api", default=DEFAULT_API, help="比特本地 API 地址")
    ap.add_argument("--out-dir", default=str(DEFAULT_OUT), help="二维码保存目录")
    ap.add_argument("--count", type=int, default=5, help="保存几张，默认 5")
    ap.add_argument("--interval", type=float, default=2.0, help="每轮间隔秒数，默认 2")
    ap.add_argument("--refresh", action="store_true", help="每轮先点刷新按钮再保存")
    ap.add_argument("--qr-selector", help="自定义二维码元素选择器")
    ap.add_argument("--refresh-selector", help="自定义刷新按钮选择器")
    args = ap.parse_args()

    if not args.ws and not args.profile_id:
        print("[X] 请传 --ws 或 --profile-id")
        return

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as pw:
        ws = args.ws or get_ws(args.profile_id, args.api)
        print(f"[*] 连接 CDP：{ws}")
        browser = pw.chromium.connect_over_cdp(ws)
        context = browser.contexts[0]
        page = pick_page(context)
        print(f"[*] 当前页面：{page.url}")

        for i in range(args.count):
            if args.refresh:
                click_refresh(page, args.refresh_selector)
                time.sleep(args.interval)

            qr = find_qr(page, args.qr_selector)
            stamp = time.strftime("%Y%m%d_%H%M%S")
            path = out_dir / f"qr_{i + 1:02d}_{stamp}.png"
            if qr:
                qr.screenshot(path=str(path))
                print(f"[OK] 已保存二维码：{path}")
            else:
                page.screenshot(path=str(path), full_page=True)
                print(f"[!] 没找到二维码元素，已保存整页截图：{path}")
                try:
                    print(f"    页面文本：{page.inner_text('body', timeout=1500)[:300]}")
                except Exception:
                    pass

            if i < args.count - 1 and not args.refresh:
                time.sleep(args.interval)

    print(f"\n完成，目录：{out_dir}")


if __name__ == "__main__":
    main()
