#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
比特浏览器（BitBrowser）+ Playwright CDP：Cloud Shell 半自动触发验证

流程（每个账号串行）：
  1. 通过比特本地 API 按 profile id 拉起浏览器，拿到 ws 地址
  2. Playwright connect_over_cdp 接管，打开 console.cloud.google.com
  3. 未登录则停在登录页，等你手动登录后按 Enter
  4. 点 Cloud Shell [>_]，等 Verify 弹窗并点 Verify
  5. 识别挑战类型，暂停等你人工完成，轮询成功信号
  6. 成功后记录状态，调 /browser/close 关闭，切下一个

前置：
  - 比特浏览器客户端已启动并登录，本地服务默认 http://127.0.0.1:54345
    （在 系统设置 → 本地接口 里确认端口，若改过用 --api 覆盖）
  - 已在比特里建好各账号 profile，代理/指纹在比特内部配好，脚本不再单独挂代理
  pip install playwright requests
  playwright install chromium

用法：
  # 单个：传比特里的窗口 id
  python bitbrowser_verify.py --profile-id xxxxxxxx

  # 批量：编辑 accounts.csv（列：name,browser_id）
  python bitbrowser_verify.py --csv accounts.csv --delay 30

  # 本地服务端口/地址非默认
  python bitbrowser_verify.py --profile-id xxx --api http://127.0.0.1:54345
"""

import argparse
import base64
import csv
import hashlib
import hmac
import json
import struct
import time
import uuid
from pathlib import Path

import requests
from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

try:
    import msvcrt
except ImportError:
    msvcrt = None

BASE_DIR = Path(__file__).resolve().parent
STATE_FILE = BASE_DIR / "verify_state.json"
LOG_DIR = BASE_DIR / "log"
QR_RESULT_FILE: Path | None = None

# 新建窗口时使用的代理
PROXY_TYPE = "socks5"
PROXY_HOST = "104.206.247.185"
PROXY_PORT = 443
PROXY_USER = "XHhWRFpfuJVP"
PROXY_PASS = "z4dMxnDGJW"


def remaining(deadline: float | None) -> float | None:
    if deadline is None:
        return None
    return max(0.0, deadline - time.time())


def wait_enter(prompt: str, timeout: float | None = None) -> bool:
    if timeout is not None and timeout <= 0:
        return False
    print(prompt, end="", flush=True)
    if msvcrt is None:
        try:
            input()
            return True
        except EOFError:
            return False
    end = time.time() + timeout if timeout is not None else None
    while end is None or time.time() < end:
        if msvcrt.kbhit():
            if msvcrt.getwch() in ("\r", "\n"):
                print()
                return True
        time.sleep(0.1)
    print("\n[!] 等待 Enter 超时，自动继续。")
    return False

# 成功信号
SUCCESS_MARKERS = [
    "身份验证成功", "验证成功", "verification successful",
    "account verified", "you're verified", "verified",
]

# 挑战类型识别
CHALLENGE_RULES = [
    ("device_confirm", ["是你本人", "是，继续", "verify it's you", "yes, it's me", "confirm it's you", "在你的手机上确认"]),
    ("qr_scan", ["扫描二维码", "scan the qr", "scan this qr", "使用您的手机扫描", "用手机扫描"]),
    ("sms_code", ["输入验证码", "短信验证码", "enter the code", "6 位", "six-digit", "send code", "发送验证码"]),
    ("face", ["人脸", "面部", "face", "scan your face", "录视频", "video"]),
    ("sms_send", ["发送此消息", "send this message", "without editing", "sms://"]),
]

CLOUD_SHELL_ICON_SELECTORS = [
    'button[aria-label*="Cloud Shell"]',
    'button[aria-label*="cloud shell"]',
    '[data-test-id="cloud-shell-button"]',
    '.cloud-shell-icon',
]
CONTINUE_BUTTON_SELECTORS = [
    '[role="dialog"] button:has-text("Continue")',
    '[role="dialog"] button:has-text("继续")',
    'button:has-text("Continue")',
    'button:has-text("继续")',
]
VERIFY_BUTTON_SELECTORS = [
    'button:has-text("Verify")',
    'button:has-text("验证")',
    'button:has-text("Verify your account")',
    'div[role="button"]:has-text("Verify")',
]


# ---------- 比特本地 API ----------
class BitBrowser:
    def __init__(self, api_base: str, api_key: str = "",
                 proxy_type: str = PROXY_TYPE, proxy_host: str = PROXY_HOST,
                 proxy_port: int = PROXY_PORT, proxy_user: str = PROXY_USER,
                 proxy_pass: str = PROXY_PASS):
        self.base = api_base.rstrip("/")
        self.api_key = api_key
        self.proxy_type = proxy_type
        self.proxy_host = proxy_host
        self.proxy_port = proxy_port
        self.proxy_user = proxy_user
        self.proxy_pass = proxy_pass

    def _post(self, path: str, body: dict | None = None) -> dict:
        headers = {}
        if self.api_key:
            headers["x-api-key"] = self.api_key
        r = requests.post(self.base + path, json=body or {}, headers=headers, timeout=15)
        # 非 2xx 时把比特返回的真实消息一并抛出，便于定位 403/404
        if r.status_code >= 400:
            detail = ""
            try:
                detail = r.text[:500]
            except Exception:
                pass
            raise RuntimeError(f"HTTP {r.status_code} {path}：{detail}")
        return r.json()

    def health(self) -> bool:
        try:
            return bool(self._post("/health"))
        except Exception as e:
            print(f"[!] 健康检查失败：{e}")
            return False

    def open(self, browser_id: str) -> str:
        """拉起窗口，返回 ws 地址。"""
        resp = self._post("/browser/open", {"id": browser_id})
        if not resp.get("success"):
            raise RuntimeError(f"打开窗口失败：{resp}")
        ws = resp["data"]["ws"]
        print(f"[*] 窗口已打开：{ws}")
        return ws

    def close(self, browser_id: str):
        try:
            self._post("/browser/close", {"id": browser_id})
            print(f"[*] 窗口 {browser_id} 已关闭")
        except Exception as e:
            print(f"[!] 关闭窗口异常（可忽略）：{e}")

    def create(self, name: str, proxy_type: str | None = None) -> str:
        """新建窗口，返回新窗口 id。
        7.1.5 起用 /browser/add，旧版回退 /browser/update。
        空指纹对象 {} 让比特随机生成指纹。失败抛异常，由调用方兜底。"""
        ptype = proxy_type if proxy_type is not None else self.proxy_type
        body = {
            "name": name,
            "userName": name,
            "password": "",
            "proxyMethod": 2,
            "proxyType": ptype,
            "browserFingerPrint": {},
        }
        if ptype != "noproxy":
            body.update({
                "host": self.proxy_host,
                "port": self.proxy_port,
                "proxyUserName": self.proxy_user,
                "proxyPassword": self.proxy_pass,
            })
        last_err = None
        for endpoint in ("/browser/add", "/browser/update"):
            try:
                resp = self._post(endpoint, body)
                if not resp.get("success"):
                    raise RuntimeError(f"{endpoint} 返回失败：{resp}")
                data = resp.get("data")
                if isinstance(data, list):
                    data = data[0] if data else {}
                data = data or {}
                bid = data.get("id") or data.get("browserId")
                if not bid:
                    raise RuntimeError(f"{endpoint} 成功但没拿到 id：{resp}")
                print(f"[*] 已新建窗口 [{name}] id={bid}（接口 {endpoint}）")
                return bid
            except Exception as e:
                last_err = e
                print(f"[!] {endpoint} 失败：{e}")
        raise RuntimeError(f"两个建窗口接口都失败：{last_err}")

    def list_by_name(self, name: str) -> list[dict]:
        resp = self._post("/browser/list", {"page": 0, "pageSize": 100, "name": name})
        if not resp.get("success"):
            print(f"[!] /browser/list 失败：{resp}")
            return []
        data = resp.get("data")
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            return data.get("list") or data.get("rows") or []
        return []


# ---------- 页面操作 ----------
def tfa_code(secret: str) -> str | None:
    """TOTP 密钥 -> 当前 6 位码（RFC 6238，标准库实现）。"""
    if not secret:
        return None
    try:
        s = secret.strip().replace(" ", "").replace("-", "").upper()
        s += "=" * ((-len(s)) % 8)
        key = base64.b32decode(s)
        counter = int(time.time()) // 30
        digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
        offset = digest[-1] & 0x0F
        value = (
            ((digest[offset] & 0x7F) << 24)
            | (digest[offset + 1] << 16)
            | (digest[offset + 2] << 8)
            | digest[offset + 3]
        )
        return f"{value % 1_000_000:06d}"
    except Exception as e:
        print(f"[!] TOTP 生成失败：{e}")
        return None


def google_login(page, email: str, password: str, tfa_secret: str,
                 deadline: float | None = None) -> bool:
    """自动填邮箱、密码、TOTP 码登录。遇到滑块/设备确认/二次验证则停下等人工。"""
    if not email:
        return False

    def visible(sel, t=5000):
        try:
            page.locator(sel).first.wait_for(state="visible", timeout=t)
            return True
        except PWTimeout:
            return False

    # 1. 邮箱页（新版 Google 邮箱框 type 常为 text，id=identifierId，aria-label=邮箱或电话号码）
    EMAIL_SEL = '#identifierId, input[type="email"], input[aria-label*="邮箱"], input[aria-label*="电话"], input[name="identifier"]'
    if visible(EMAIL_SEL, 10000):
        print(f"[*] 填邮箱：{email}")
        box = page.locator(EMAIL_SEL).first
        box.click()
        # 先清空再填一次，避免残留/重复
        box.fill("")
        box.fill(email)
        click_first(page, ['#identifierNext', 'button:has-text("Next")', 'button:has-text("下一步")'], timeout=4000)
        time.sleep(3)
    else:
        # 诊断：打印页面上所有可见 input 的 type/id/name/aria-label
        print(f"[!] 没找到邮箱输入框。当前 URL：{page.url}，标题：{page.title()}")
        try:
            inputs = page.locator('input')
            n = inputs.count()
            print(f"    页面共 {n} 个 input：")
            for i in range(min(n, 10)):
                it = inputs.nth(i)
                try:
                    print(f"      [{i}] type={it.get_attribute('type')} id={it.get_attribute('id')} "
                          f"name={it.get_attribute('name')} aria={it.get_attribute('aria-label')}")
                except Exception:
                    pass
        except Exception as e:
            print(f"    读取 input 列表失败：{e}")
        print("    请手动登录后按 Enter ...")
        wait_enter(">>> 登录完成后按 Enter：", remaining(deadline))
        return True

    # 2. 密码页
    if visible('input[type="password"]', 8000):
        print("[*] 填密码")
        pw_box = page.locator('input[type="password"]').first
        pw_box.click()
        pw_box.fill("")
        pw_box.fill(password)
        click_first(page, ['#passwordNext', 'button:has-text("Next")', 'button:has-text("下一步")'], timeout=4000)
        time.sleep(3)

    # 3. TOTP 验证码页（URL 含 challenge/totp；输入框常见：input[type=tel]、
    #    autocomplete=one-time-code、name=totpPin、id=totpPin；也可能是 6 个独立格子）
    if not tfa_secret:
        print("[*] 未配置 TFA，跳过 2FA 自动填码步骤。")
    TOTP_SEL = ('input[type="tel"], input[autocomplete="one-time-code"], '
                'input[name="totpPin"], input#totpPin, input[inputmode="numeric"], '
                'input[placeholder*="验证码"], input[placeholder*="code"]')
    # 先等 URL 进到 totp challenge 页
    for _ in range(10 if tfa_secret else 0):
        if "totp" in page.url:
            break
        time.sleep(1)

    filled_totp = not bool(tfa_secret)
    for _ in range(10 if tfa_secret else 0):
        if visible(TOTP_SEL, 3000):
            code = tfa_code(tfa_secret)
            if code:
                print(f"[*] 填 TOTP 码：{code}")
                # 统计匹配到几个框：单个大框直接填；多个格子逐格填
                boxes = page.locator(TOTP_SEL)
                n = boxes.count()
                print(f"[*] TOTP 输入框数量：{n}")
                if n >= 6:
                    for i, ch in enumerate(code):
                        boxes.nth(i).click()
                        boxes.nth(i).fill(ch)
                else:
                    tbox = boxes.first
                    tbox.click()
                    tbox.fill("")
                    tbox.fill(code)
                click_first(page, ['#totpNext', 'button:has-text("Next")', 'button:has-text("下一步")'], timeout=4000)
                time.sleep(3)
                filled_totp = True
                break
        # 兜底：选择器没命中时，找页面上除密码框外第一个可见的非隐藏输入框
        if not filled_totp:
            code = tfa_code(tfa_secret)
            if code:
                try:
                    all_inputs = page.locator('input:visible')
                    n_all = all_inputs.count()
                    for i in range(n_all):
                        it = all_inputs.nth(i)
                        t = (it.get_attribute('type') or "").lower()
                        if t in ("password", "hidden", "checkbox", "submit", "button"):
                            continue
                        print(f"[*] 兜底填入可见输入框 [{i}]：{code}")
                        it.click()
                        it.fill("")
                        it.fill(code)
                        click_first(page, ['#totpNext', 'button:has-text("Next")', 'button:has-text("下一步")'], timeout=4000)
                        time.sleep(3)
                        filled_totp = True
                        break
                except Exception as e:
                    print(f"[!] 兜底填框异常：{e}")
        time.sleep(1)

    if tfa_secret and not filled_totp:
        print(f"[!] 未定位到 TOTP 输入框。URL：{page.url}")
        try:
            inputs = page.locator('input')
            n = inputs.count()
            print(f"    页面共 {n} 个 input：")
            for i in range(min(n, 12)):
                it = inputs.nth(i)
                try:
                    print(f"      [{i}] type={it.get_attribute('type')} id={it.get_attribute('id')} "
                          f"name={it.get_attribute('name')} autocomplete={it.get_attribute('autocomplete')}")
                except Exception:
                    pass
        except Exception as e:
            print(f"    读取 input 列表失败：{e}")

    # 4. 登录后等待离开登录域；只有还卡在 signin/challenge 才算未完成
    #    （注意：TOTP 通过后可能仍短暂停在 accounts 域做跳转，需多等）
    for _ in range(15):
        if "accounts.google.com" not in page.url:
            break
        time.sleep(1)
    if "accounts.google.com" in page.url or "signin" in page.url or "challenge" in page.url:
        print("[!] 自动登录未完成（可能出现滑块 / 设备确认 / 选择验证方式 / 验证码错误）。")
        print(f"    当前 URL：{page.url}")
        try:
            text = page.inner_text("body", timeout=2000)
            print(f"    页面提示：{text[:300]}")
        except Exception:
            pass
        wait_secs = min(180, int(remaining(deadline) or 180))
        print(f"    请在浏览器里手动完成登录，脚本会自动检测并继续（最多等 {wait_secs} 秒）...")
        for _ in range(wait_secs):
            if ("accounts.google.com" not in page.url
                    and "signin" not in page.url
                    and "challenge" not in page.url):
                print("[*] 检测到登录已完成。")
                return True
            time.sleep(1)
        print("[!] 等待登录完成超时，继续尝试后续步骤。")
    return True


def find_qr_page(context):
    """找到 Google 二维码挑战页。"""
    for p in context.pages:
        try:
            if "challenge/iap/qrcode" in p.url:
                return p
        except Exception:
            continue
    return None


def decode_qr_png(png: bytes) -> str:
    """解码二维码图片字节，返回 Google 验证链接。"""
    try:
        import cv2
        import numpy as np
    except ImportError:
        return ""
    arr = np.frombuffer(png, dtype=np.uint8)
    img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if img is None:
        return ""
    try:
        import zxingcpp
        for result in zxingcpp.read_barcodes(cv2.cvtColor(img, cv2.COLOR_BGR2RGB)):
            text = result.text or ""
            if text and ("devicephoneverification" in text
                         or "accounts.google.com" in text):
                return text
    except Exception:
        pass
    detector = cv2.QRCodeDetector()
    for scale in (1, 2, 3):
        scaled = cv2.resize(img, None, fx=scale, fy=scale,
                            interpolation=cv2.INTER_CUBIC) if scale != 1 else img
        gray = cv2.cvtColor(scaled, cv2.COLOR_BGR2GRAY)
        for candidate in (scaled, gray):
            try:
                data, _, _ = detector.detectAndDecode(candidate)
                if data and ("devicephoneverification" in data
                             or "accounts.google.com" in data):
                    return data
                data_list, _, _ = detector.detectAndDecodeMulti(candidate)
                for item in data_list or []:
                    if item and ("devicephoneverification" in item
                                 or "accounts.google.com" in item):
                        return item
            except Exception:
                continue
    return ""


def decode_qr_src(src: str) -> str:
    """直接解码 data URL 图片，避免截图缩放/裁切导致识别失败。"""
    if not src.startswith("data:image"):
        return ""
    try:
        header, payload = src.split(",", 1)
        if ";base64" not in header:
            return ""
        return decode_qr_png(base64.b64decode(payload))
    except Exception:
        return ""


def fast_decode_qr_image(page) -> str:
    """快速检查页面上所有 data URL 图片，不依赖页面 URL 是否已切换。"""
    for frame in page.frames:
        try:
            srcs = frame.evaluate(
                """() => Array.from(document.querySelectorAll('img[src^="data:image"]')).map(e => e.src)"""
            )
        except Exception:
            continue
        for src in srcs or []:
            data = decode_qr_src(src)
            if data:
                return data
    return ""


def decode_qr_from_page(page, wait: int = 20) -> str:
    """等待并解析当前窗口里的二维码，返回二维码编码的 URL。缺少依赖时返回空。"""
    try:
        import cv2
        import numpy as np
    except ImportError:
        print("[!] 未安装 opencv-python，跳过二维码解析；如需解析请 pip install opencv-python")
        return ""

    selectors = [
        'img[src^="data:image/png;base64,"]',
        'img[src^="data:image"]',
        'img[src*="qr" i]',
        'img[alt*="QR" i]',
        'canvas',
        'svg[role="img"]',
        '.qrcode',
        '.qr-code',
        '[class*="qrcode" i]',
        '[data-test-id*="qr" i]',
        '[aria-label*="QR" i]',
        'img',
    ]
    try:
        from qr_capture import QR_SELECTORS
        selectors = QR_SELECTORS + [s for s in selectors if s not in QR_SELECTORS]
    except Exception:
        pass

    end = time.time() + wait
    while time.time() < end:
        pages = [page] + [p for p in page.context.pages if p is not page]
        for p in pages:
            for frame in p.frames:
                try:
                    srcs = frame.evaluate(
                        """() => Array.from(document.querySelectorAll('img[src^="data:image"]')).map(e => e.src)"""
                    )
                    for src in srcs:
                        data = decode_qr_src(src)
                        if data:
                            return data
                except Exception:
                    continue
        for p in pages:
            for frame in p.frames:
                for sel in selectors:
                    try:
                        locs = frame.locator(sel)
                        n = min(locs.count(), 20)
                        for i in range(n):
                            loc = locs.nth(i)
                            if not loc.is_visible():
                                continue
                            src = ""
                            try:
                                src = loc.get_attribute("src") or ""
                            except Exception:
                                pass
                            data = decode_qr_src(src)
                            if not data:
                                data = decode_qr_png(loc.screenshot())
                            if data:
                                return data
                    except Exception:
                        continue
                try:
                    data = decode_qr_png(frame.locator("body").first.screenshot())
                    if data:
                        return data
                except Exception:
                    continue
        time.sleep(1)
    return ""


def detect_challenge(page) -> str:
    try:
        body_text = page.inner_text("body", timeout=3000).lower()
    except PWTimeout:
        return "unknown"
    for ctype, keywords in CHALLENGE_RULES:
        for kw in keywords:
            if kw.lower() in body_text:
                return ctype
    return "unknown"


def check_success(page) -> bool:
    url = page.url.lower()
    if "cloudshell=true" in url:
        return True
    try:
        body_text = page.inner_text("body", timeout=2000).lower()
    except PWTimeout:
        body_text = ""
    if any(m.lower() in body_text for m in SUCCESS_MARKERS):
        return True
    for sel in ('[aria-label*="Cloud Shell"]', '.cloud-shell-frame', 'iframe[src*="shell"]'):
        try:
            if page.locator(sel).count():
                return True
        except Exception:
            pass
    return False


def goto_safe(page, url: str, retries: int = 3) -> bool:
    for i in range(retries):
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=30000)
            return True
        except Exception as e:
            if "interrupted by another navigation" in str(e) and i < retries - 1:
                time.sleep(3)
                continue
            print(f"[!] 跳转 {url} 失败：{e}")
            return False
    return False


def acct_already_signed_in(page) -> bool:
    """粗略判断控制台是否已登录：出现登录/Sign in 按钮视为未登录。"""
    try:
        body = page.inner_text("body", timeout=2000).lower()
    except PWTimeout:
        return False
    return "sign in" not in body and "登录" not in body


def click_first(page, selectors, timeout=5000) -> bool:
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            loc.wait_for(state="visible", timeout=timeout)
            loc.click()
            return True
        except PWTimeout:
            continue
    return False


def click_dialog_button(page, labels=("Continue", "继续")) -> bool:
    candidates = []
    for label in labels:
        candidates.append(lambda f, l=label: f.get_by_role("button", name=l, exact=True))
        candidates.append(lambda f, l=label: f.locator(f'[role="dialog"] button:has-text("{l}")'))
        candidates.append(lambda f, l=label: f.locator(f'[role="dialog"] [role="button"]:has-text("{l}")'))
        candidates.append(lambda f, l=label: f.locator(f'button:has-text("{l}")'))
        candidates.append(lambda f, l=label: f.locator(f'[role="button"]:has-text("{l}")'))
    for p in page.context.pages:
        for frame in p.frames:
            for make in candidates:
                try:
                    loc = make(frame)
                    if loc.count() and loc.first.is_visible():
                        loc.first.click(timeout=3000)
                        print(f"[*] 已点击 {labels[0]}（页面：{p.url}）")
                        return True
                except Exception:
                    continue
    return False


def click_continue(page) -> bool:
    return click_dialog_button(page, ("Continue", "继续"))


def load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {"accounts": {}}


def save_state(state: dict):
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def create_qr_result_file() -> Path:
    global QR_RESULT_FILE
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    name = f"qr_result_{stamp}_{uuid.uuid4().hex[:8]}.json"
    path = LOG_DIR / name
    path.write_text("{}", encoding="utf-8")
    QR_RESULT_FILE = path
    print(f"[*] 本次二维码结果文件：{path}")
    return path


def get_qr_result_file() -> Path:
    if QR_RESULT_FILE is None:
        return create_qr_result_file()
    return QR_RESULT_FILE


def load_qr_urls() -> dict:
    path = get_qr_result_file()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_qr_url(email: str, qr_url: str):
    if not email:
        return
    path = get_qr_result_file()
    data = load_qr_urls()
    data[email] = qr_url
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[*] 已写入 {path.name}：{email}")


def process_account(pw, bb: BitBrowser, name: str, browser_id: str,
                    email: str = "", password: str = "", tfa_secret: str = "",
                    deadline: float | None = None) -> str:
    ws = bb.open(browser_id)
    context = None
    try:
        browser = pw.chromium.connect_over_cdp(ws)
        context = browser.contexts[0]
        # 优先复用窗口里已有的标签页（用户看到的那个），避免 new_page() 开一个
        # 独立空标签导致操作作用在 about:blank 上
        pages = context.pages
        print(f"[*] 当前标签页数：{len(pages)}")
        for i, p in enumerate(pages):
            try:
                print(f"    标签[{i}] URL：{p.url}")
            except Exception:
                print(f"    标签[{i}] （读取失败）")
        # 优先选已经停在 Google 登录/账号页的标签，避免操作到工作台首页
        page = None
        for p in pages:
            try:
                if "accounts.google.com" in p.url or "google.com" in p.url:
                    page = p
                    break
            except Exception:
                continue
        if page is None:
            page = pages[0] if pages else context.new_page()
        page.bring_to_front()

        print(f"\n===== 账号 [{name}] (id={browser_id}) =====")
        print(f"[*] 当前页面：{page.url}")

        # 1. 直接进 Google 登录页（窗口本身能访问谷歌，无需先绕控制台）
        goto_safe(page, "https://accounts.google.com/signin")
        time.sleep(3)
        print(f"[*] 登录页 URL：{page.url}，标题：{page.title()}")

        # 2. 自动填邮箱/密码/TOTP，失败或遇滑块则停下等人工
        google_login(page, email, password, tfa_secret, deadline=deadline)

        # 登录成功并等 Google 跳转稳定后，再访问控制台
        wait_secs = min(180, int(remaining(deadline) or 180))
        for _ in range(wait_secs):
            url = page.url
            if ("accounts.google.com" not in url
                    and "signin" not in url
                    and "challenge" not in url):
                break
            time.sleep(1)

        last_url = ""
        stable = 0
        for _ in range(30):
            if page.url == last_url:
                stable += 1
                if stable >= 3:
                    break
            else:
                stable = 0
                last_url = page.url
            time.sleep(1)
        print(f"[*] 登录落地页：{page.url}")

        if "console.cloud.google.com" not in page.url:
            goto_safe(page, "https://console.cloud.google.com/")
        time.sleep(4)
        print(f"[*] 登录后控制台 URL：{page.url}")

        # 2. 唤起 Cloud Shell
        print("[*] 正在唤起 Cloud Shell ...")
        if not click_first(page, CLOUD_SHELL_ICON_SELECTORS, timeout=8000):
            print("[!] 没自动点到 Cloud Shell 图标。请手动点右上角 [>_]，然后按 Enter ...")
            wait_enter(">>> 已手动打开 Cloud Shell 后按 Enter：", remaining(deadline))
        time.sleep(3)

        print("[*] 点击 Cloud Shell 弹窗的 Continue（最多 10 秒）...")
        continue_clicked = False
        for i in range(10):
            if click_continue(page):
                continue_clicked = True
                break
            if i == 0:
                print(f"[!] 首轮没找到 Continue，当前页：{page.url}")
                try:
                    print(f"    页面文本：{page.inner_text('body', timeout=1500)[:300]}")
                except Exception:
                    pass
            time.sleep(1)
        if not continue_clicked:
            print("[!] 10 秒内没自动点到 Continue，若弹窗已出现请手动点；脚本继续等 Verify ...")
        time.sleep(3)

        # 3. 点 Verify
        print("[*] 等待 Verify your account 提示框（最多 5 秒）...")
        verify_clicked = False
        for i in range(5):
            if click_dialog_button(page, ("Verify", "验证")):
                verify_clicked = True
                break
            time.sleep(1)
        if not verify_clicked:
            print("[!] 5 秒内没自动点到 Verify，若弹窗已出现请手动点；脚本继续等待挑战 ...")

        # 3.5 点完 Verify 后，等 challenge/iap/qrcode 页面出现，再立刻解析
        save_qr_url(email, "")
        qr_url = ""
        qr_left = remaining(deadline)
        qr_budget = 20 if qr_left is None else min(20, qr_left)
        qr_deadline = time.time() + max(0, qr_budget)
        print(f"[*] 等待二维码页面打开（最多 {int(qr_budget)} 秒）...")
        qr_attempts = 0
        while time.time() < qr_deadline and qr_attempts < 2 and not qr_url:
            qr_started = time.time()
            for p in page.context.pages:
                qr_url = fast_decode_qr_image(p)
                if qr_url:
                    break
            if qr_url:
                print(f"[*] 二维码地址（耗时 {time.time() - qr_started:.1f} 秒）：{qr_url}")
                save_qr_url(email, qr_url)
                break
            qr_page = find_qr_page(page.context)
            if qr_page is None:
                time.sleep(0.2)
                continue
            qr_attempts += 1
            left = qr_deadline - time.time()
            qr_wait = min(3, int(left)) or 1
            print(f"[*] 已进入二维码页面，开始解析（第 {qr_attempts}/2 次，最多 {qr_wait} 秒）...")
            qr_url = decode_qr_from_page(qr_page, qr_wait)
            qr_elapsed = time.time() - qr_started
            if qr_url:
                print(f"[*] 二维码地址（耗时 {qr_elapsed:.1f} 秒）：{qr_url}")
                save_qr_url(email, qr_url)
                break
            print(f"[!] 第 {qr_attempts}/2 次未解析到二维码地址（耗时 {qr_elapsed:.1f} 秒）。")
            time.sleep(0.2)
        if not qr_url:
            print(f"[X] {int(qr_budget)} 秒内未发现二维码页面或二维码图片，进入下一个窗口。")
            return "qr_failed"

        # 4. 识别挑战，暂停人工
        challenge = detect_challenge(page)
        hints = {
            "device_confirm": "设备确认：用已登录同账号的手机 Google App / YouTube 点「是，是本人」。",
            "qr_scan": "扫码：用手机（同地区节点）Google App 相机扫码。",
            "sms_code": "短信收码：页面填手机号，收到 6 位码回填。",
            "face": "人脸：需真人完成，脚本无法代过。",
            "sms_send": "外发短信：按页面把固定短信发到 Google 号码（+86 成功率低，反复发会打风控）。",
            "unknown": "未识别挑战类型，自行查看页面完成验证。",
        }
        print(f"[*] 挑战类型：{challenge}")
        print(f"    {hints.get(challenge, '')}")
        poll_deadline = time.time() + 600
        if deadline is not None:
            poll_deadline = min(poll_deadline, deadline)
        wait_secs = max(0, int(poll_deadline - time.time()))
        print(f"[*] 浏览器保持打开。检测到 Cloud Shell 打开即视为完成，每 3 秒轮询（最多 {wait_secs} 秒，超时自动进入下一个）...")
        success = False
        while time.time() < poll_deadline:
            if check_success(page):
                success = True
                break
            time.sleep(3)

        if success:
            print(f"[OK] 账号 [{name}] 验证成功！")
            return "success"
        print(f"[TIMEOUT] 账号 [{name}] {wait_secs} 秒内未检测到成功信号，自动进入下一个账号。")
        return "pending"
    finally:
        print(f"[*] 账号 [{name}] 处理完成，窗口保持打开。")


def create_with_retry(bb, name: str, proxy_type: str, retries: int = 3) -> str:
    last = None
    for i in range(retries):
        try:
            return bb.create(name, proxy_type=proxy_type)
        except Exception as e:
            last = e
            if "请求频繁" in str(e) and i < retries - 1:
                wait = 5 * (i + 1)
                print(f"[!] 建窗请求频繁，{wait}s 后重试（{i + 1}/{retries}）...")
                time.sleep(wait)
                continue
            raise
    raise last


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--csv", help="账号 CSV，列：name,browser_id,email,password,tfa；browser_id 留空则自动新建窗口")
    ap.add_argument("--profile-id", help="单个比特窗口 id")
    ap.add_argument("--profile-name", help="按窗口名称模糊查 id（仅单个）")
    ap.add_argument("--api", default="http://127.0.0.1:54345", help="比特本地 API 地址")
    ap.add_argument("--api-key", default="", help="比特 Local API 的 x-api-key Token（开了鉴权必填）")
    ap.add_argument("--delay", type=int, default=0, help="账号间隔秒数，默认 0 表示完成一个立刻开下一个")
    ap.add_argument("--account-timeout", type=int, default=300,
                    help="单个账号最长处理秒数，超时自动进入下一个；0 表示不限制")
    proxy_switch = ap.add_mutually_exclusive_group()
    proxy_switch.add_argument("--proxy", dest="proxy_switch", action="store_const", const="on",
                              help="强制使用代理（默认使用）")
    proxy_switch.add_argument("--no-proxy", dest="proxy_switch", action="store_const", const="off",
                              help="不使用代理，新建窗口直连")
    ap.add_argument("--proxy-type", default=PROXY_TYPE, choices=["noproxy", "http", "https", "socks5", "ssh"],
                    help=f"代理类型，默认 {PROXY_TYPE}")
    ap.add_argument("--proxy-host", default=PROXY_HOST, help=f"代理主机，默认 {PROXY_HOST}")
    ap.add_argument("--proxy-port", type=int, default=PROXY_PORT, help=f"代理端口，默认 {PROXY_PORT}")
    ap.add_argument("--proxy-user", default=PROXY_USER, help="代理用户名")
    ap.add_argument("--proxy-pass", default=PROXY_PASS, help="代理密码")
    ap.add_argument("--list", action="store_true", help="只列出所有窗口 id 和名称，不跑验证")
    ap.add_argument("--auto-next", action="store_true", help="自动继续下一个账号，不等待按 Enter")
    ap.add_argument("--skip-success", action="store_true", help="跳过 verify_state.json 中已 success 的账号；默认不跳过，严格按 CSV 全部执行")
    ap.add_argument("--force", action="store_true", help=argparse.SUPPRESS)
    args = ap.parse_args()

    resolved_proxy_type = args.proxy_type
    if args.proxy_switch == "off":
        resolved_proxy_type = "noproxy"
    elif args.proxy_switch == "on" and resolved_proxy_type == "noproxy":
        resolved_proxy_type = PROXY_TYPE

    # 没传 --api-key 时，自动读同目录 api_key.txt
    # 内置兜底 key：文件被 BOM/空格/换行污染或读不到时直接用，避免反复手改文件
    FALLBACK_API_KEY = "1bbd6db2e2c342b9b4324d64acdbf5b5"
    if not args.api_key:
        kf = BASE_DIR / "api_key.txt"
        if kf.exists():
            # utf-8-sig 去掉可能的 BOM，再删掉所有空白字符，避免空格/换行/BOM 污染 key
            raw = kf.read_text(encoding="utf-8-sig")
            args.api_key = "".join(raw.split())
        # 文件 key 为空或长度异常（不是 32 位十六进制）就用兜底
        if len(args.api_key) != 32:
            args.api_key = FALLBACK_API_KEY

    bb = BitBrowser(args.api, args.api_key,
                    proxy_type=resolved_proxy_type,
                    proxy_host=args.proxy_host,
                    proxy_port=args.proxy_port,
                    proxy_user=args.proxy_user,
                    proxy_pass=args.proxy_pass)
    if args.api_key:
        k = args.api_key
        print(f"[*] 使用 x-api-key：{k[:4]}...{k[-4:]}（长度 {len(k)}）")
    if not bb.health():
        print("[X] 连不上比特本地服务，请确认客户端已启动、端口正确。")
        sys_exit(1)
    if resolved_proxy_type != "noproxy":
        print(f"[*] 新建窗口代理：{resolved_proxy_type} {args.proxy_host}:{args.proxy_port} 用户 {args.proxy_user}")
    else:
        print("[*] 新建窗口代理：关闭（直连）")

    if args.list:
        rows = bb.list_by_name("")
        print(f"共 {len(rows)} 个窗口：\n")
        for r in rows:
            print(f"  名称: {r.get('name','')}    id: {r.get('id','')}")
        print("\n把上面的 id 抄进 accounts_bitbrowser.csv 的 browser_id 列即可。")
        return

    accounts = []
    if args.csv:
        with open(args.csv, encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                accounts.append({
                    "name": row["name"].strip(),
                    "browser_id": row["browser_id"].strip(),
                    "email": (row.get("email") or "").strip(),
                    "password": (row.get("password") or "").strip(),
                    "tfa": (row.get("tfa") or "").strip(),
                })
    elif args.profile_id:
        accounts.append({"name": args.profile_id, "browser_id": args.profile_id,
                         "email": "", "password": "", "tfa": ""})
    elif args.profile_name:
        rows = bb.list_by_name(args.profile_name)
        if not rows:
            print(f"[X] 没找到名称含「{args.profile_name}」的窗口")
            sys_exit(1)
        for r in rows:
            accounts.append({"name": r.get("name", r["id"]), "browser_id": r["id"],
                             "email": "", "password": "", "tfa": ""})
    else:
        pid = input("输入比特窗口 id：").strip()
        accounts.append({"name": pid, "browser_id": pid,
                         "email": "", "password": "", "tfa": ""})

    state = load_state()
    print("[*] 本次账号顺序（严格按 CSV 行序）：")
    for idx, acct in enumerate(accounts, 1):
        print(f"    {idx}. {acct['name']}  {acct['email']}")

    with sync_playwright() as pw:
        for i, acct in enumerate(accounts):
            name = acct["name"]
            if args.skip_success and state["accounts"].get(name, {}).get("status") == "success":
                print(f"[skip] {name} 已成功，跳过。")
                continue
            # browser_id 留空 → 自动新建一个干净窗口
            bid = acct["browser_id"].strip()
            if not bid:
                print(f"[*] [{name}] 未指定窗口，自动新建 ...")
                try:
                    bid = create_with_retry(bb, name, resolved_proxy_type)
                    acct["browser_id"] = bid
                except Exception as e:
                    print(f"[X] [{name}] 自动建窗口失败：{e}")
                    print("    解决：① 重新登录比特客户端/刷新本地 API 登录态；② 套餐窗口额度不足则先释放或购买；③ 或在 CSV 填一个现成 browser_id 跳过新建。")
                    state["accounts"][name] = {
                        "status": "create_failed", "browser_id": "",
                        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    }
                    save_state(state)
                    if any(k in str(e) for k in ("已超过套餐窗口数", "Login out", "Login Expired", "请求频繁")):
                        print("[X] 登录态/配额/频率受限，停止后续账号，请先修复再重跑。")
                        break
                    continue
            if acct["email"]:
                save_qr_url(acct["email"], "")
            acct_deadline = (time.time() + args.account_timeout
                             if args.account_timeout > 0 else None)
            result = process_account(pw, bb, name, bid,
                                     acct["email"], acct["password"], acct["tfa"],
                                     deadline=acct_deadline)
            state["accounts"][name] = {
                "status": result, "browser_id": bid,
                "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
            save_state(state)
            if result == "qr_failed":
                print(f"[!] 账号 [{name}] 二维码解析失败 2 次，自动打开下一个窗口。")
                continue
            if i < len(accounts) - 1:
                if not args.auto_next:
                    if args.account_timeout > 0:
                        print(f"[*] 账号 [{name}] 处理完成，窗口保持打开。按 Enter 再新建/打开下一个；{args.account_timeout}s 内未按则自动继续。")
                    else:
                        print(f"[*] 账号 [{name}] 处理完成，窗口保持打开。按 Enter 再新建/打开下一个窗口；关闭程序即停止。")
                    wait_enter(">>> 继续下一个账号：", args.account_timeout if args.account_timeout > 0 else None)
                if args.delay > 0:
                    print(f"[*] 间隔 {args.delay}s ...")
                    time.sleep(args.delay)

    print("\n完成，状态见 verify_state.json")


def sys_exit(code: int):
    import sys
    sys.exit(code)


if __name__ == "__main__":
    create_qr_result_file()
    main()
#（注：内容由AI生成）
