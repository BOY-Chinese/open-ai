#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
DevEco Code（华为 CodeGenie）登录助手
=====================================
用法::

    python scripts/login_deveco.py                    # 浏览器华为账号 OAuth 授权
    python scripts/login_deveco.py --print-only       # 只打印授权链接（手工在浏览器打开）
    python scripts/login_deveco.py --import-local     # 复用本机 DevEco Code CLI 已登录态（免浏览器）
    python scripts/login_deveco.py --import-local --home "C:\\Users\\Lenovo"
    python scripts/login_deveco.py --timeout 600 --browser chrome

链路（逆向自 DevEco Code CLI 0.2.6 / 社区反代，见 providers/deveco.py）::

  1. 本地 127.0.0.1 回调服务（10101 / 34567–34570 中挑空闲端口）
  2. 拼授权页 URL：``{base}/console/DevEcoIDE/apply?port=<port>&appid=1008&code=<随机 hex>``
     浏览器打开，用户用**中国大陆已实名**华为账号登录并授权
  3. 回调带 ``code`` / ``tempToken`` / ``siteId``（必须 siteId=1）
  4. ``GET /authrouter/auth/api/temptoken/check?tempToken=...&site=CN&version=1.0.0&appid=1008``
     响应体是**裸 JWT 文本**（长期凭据，约 30 天）
  5. ``GET /authrouter/auth/api/jwToken/check``（头 jwtToken + refresh:true）换 30 分钟
     accessToken（落盘 auth 字段；后续由 provider 自动续期）

写回位置：``providers.deveco.accounts[]``，同 uid 覆盖更新。
--import-local 读取本机已登录 CLI 的加密凭据（双层 AES-256-GCM）：
    <home>/.config/deveco/{token.dek, token.enc, keys/kek-*.bin}
    <home>/.local/share/deveco/auth.json
只读源文件，不修改 CLI 凭据；只把结果写进 open-ai 的 config.json。
"""
import base64
import json
import os
import socket
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# ★ 打包态 (open-ai-task.exe) 里 __file__ 指向 _MEI 临时目录, 不能拿它当根;
#   优先用 app_paths(安装根)。只有源码态直接 `python scripts/login_*.py` 时
#   才需要先用 __file__ 把仓库根补进 sys.path —— 该用法放在 except 里,
#   满足 check_frozen_paths.py 的门禁。
try:
    import app_paths as _ap
    _ap.ensure_direct_connect()   # 忽略环境变量里失效的代理 (见 app_paths)
except Exception:  # 源码态
    _HERE = os.path.dirname(os.path.abspath(__file__))
    _ROOT = os.path.dirname(_HERE)
    for _p in (_ROOT, _HERE):
        if _p not in sys.path:
            sys.path.insert(0, _p)
    import app_paths as _ap
    _ap.ensure_direct_connect()

_ROOT = _ap.ROOT
_HERE = _ap.SCRIPTS_DIR
for _p in (_ROOT, _HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)
CONFIG_PATH = _ap.CONFIG_PATH
LOGS_DIR = _ap.LOGS_DIR
DATA_DIR = _ap.DATA_DIR

import pw_login  # noqa: E402
from providers import deveco as dv  # noqa: E402

LOG_PATH = os.path.join(LOGS_DIR, "login_deveco.log")
SEG_KEY = "deveco"
CALLBACK_PORTS = (10101, 34567, 34568, 34569, 34570)
BASE_URL = dv.BASE_URL


def log(msg: str) -> None:
    line = f'[{time.strftime("%H:%M:%S")}] {msg}'
    print(line, flush=True)
    try:
        os.makedirs(LOGS_DIR, exist_ok=True)
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:  # noqa: BLE001
        pass


def parse_args(argv: list[str]) -> dict:
    opts = {"import_local": False, "home": "", "timeout": 600.0,
            "browser": "", "print_only": False, "reuse_profile": False}
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--import-local":
            opts["import_local"] = True
            i += 1
        elif a == "--home" and i + 1 < len(argv):
            opts["home"] = argv[i + 1].strip()
            i += 2
        elif a == "--timeout" and i + 1 < len(argv):
            try:
                opts["timeout"] = max(30.0, float(argv[i + 1]))
            except ValueError:
                pass
            i += 2
        elif a == "--browser" and i + 1 < len(argv):
            opts["browser"] = argv[i + 1].strip().lower()
            i += 2
        elif a == "--print-only":
            opts["print_only"] = True
            i += 1
        elif a == "--reuse-profile":
            opts["reuse_profile"] = True
            i += 1
        else:
            i += 1
    return opts


# ─────────────────────────── config.json 读写 ───────────────────────────

def _load_config() -> dict:
    try:
        import api_store  # type: ignore
        return api_store.load_config()
    except Exception as e:  # noqa: BLE001
        log(f"[警告] api_store 读取失败（{e}），改用直接读文件")
        with open(CONFIG_PATH, encoding="utf-8") as f:
            return json.load(f)


def _save_config(cfg: dict) -> None:
    try:
        import api_store  # type: ignore
        if not api_store.save_config(cfg):
            raise RuntimeError("api_store.save_config 被守卫拒绝")
        return
    except ImportError:
        pass
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, CONFIG_PATH)


def upsert_account(account: dict) -> tuple[int, bool]:
    """按 uid 覆盖写回 providers.deveco.accounts[]；保留 enabled / remark 等用户字段。"""
    cfg = _load_config()
    prov = cfg.setdefault("providers", {})
    seg = prov.setdefault(SEG_KEY, {
        "enabled": True,
        "timeout": 600,
        "switchEvery": 5,
    })
    seg.setdefault("enabled", True)
    accs = seg.setdefault("accounts", [])
    uid = str(account.get("uid") or "")
    for i, old in enumerate(accs):
        if str(old.get("uid") or "") == uid:
            merged = dict(account)
            for k in ("enabled", "remark"):
                if k in old:
                    merged[k] = old[k]
            accs[i] = merged
            _save_config(cfg)
            return len(accs), False
    accs.append(dict(account))
    _save_config(cfg)
    return len(accs), True


# ─────────────────────────── 本机 CLI 登录态导入 ───────────────────────────

def _decrypt_cli_credentials(home: str) -> tuple[str, dict]:
    """读取本机 DevEco Code CLI 加密登录态，返回 (jwt, auth_json_deveco 段)。"""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    home_path = Path(os.path.expanduser(home)) if home else Path(os.path.expanduser("~"))
    cfg_dir = home_path / ".config" / "deveco"
    data_dir = home_path / ".local" / "share" / "deveco"
    dek_wrap = json.loads((cfg_dir / "token.dek").read_text(encoding="utf-8"))
    kek_path = cfg_dir / "keys" / (str(dek_wrap.get("kekId") or "kek-v1") + ".bin")
    kek = kek_path.read_bytes()
    if len(kek) != 32:
        raise RuntimeError(f"KEK 长度异常: {len(kek)}")
    cic = AESGCM(kek)
    wrapped = (base64.b64decode(dek_wrap["encryptedDek"])
               + base64.b64decode(dek_wrap["authTag"]))
    dek = cic.decrypt(base64.b64decode(dek_wrap["iv"]), wrapped, None)
    if len(dek) != 32:
        raise RuntimeError(f"DEK 长度异常: {len(dek)}")

    def dec_blob(blob: dict) -> str:
        c = AESGCM(dek)
        return c.decrypt(base64.b64decode(blob["iv"]),
                         base64.b64decode(blob["ciphertext"])
                         + base64.b64decode(blob["authTag"]), None).decode("utf-8")

    token_blob = json.loads((cfg_dir / "token.enc").read_text(encoding="utf-8"))
    jwt = dec_blob(token_blob).strip()
    if jwt.count(".") != 2:
        raise RuntimeError("token.enc 解密结果不是 JWT")
    auth_path = data_dir / "auth.json"
    auth_seg: dict = {}
    if auth_path.exists():
        try:
            auth_seg = (json.loads(auth_path.read_text(encoding="utf-8"))
                        .get("deveco") or {})
        except Exception:  # noqa: BLE001
            auth_seg = {}
    return jwt, auth_seg


def import_local(opts: dict) -> int:
    log("[本机导入] 读取 DevEco Code CLI 加密登录态（只读，不修改 CLI 凭据）")
    try:
        jwt, auth_seg = _decrypt_cli_credentials(opts["home"])
    except Exception as e:  # noqa: BLE001
        log(f"[失败] 解包本机凭据失败: {e}")
        log("       请确认本机已安装并登录 DevEco Code CLI（deveco auth login），或改用浏览器登录")
        return 1
    claims = dv._b64json(jwt)
    uid = str(claims.get("userId") or "")
    account = {
        "uid": uid,
        "name": str(claims.get("nickName") or claims.get("userName") or uid or "DevEco 账号"),
        "userId": uid,
        "jwtToken": jwt,
        "accessToken": "",
        "expiresAt": 0,
        "refreshedAt": 0,
        "isRealName": bool(claims.get("isRealName")),
        "nationalCode": str(claims.get("nationalCode") or "CN"),
        "source": "cli-import",
    }
    # 复用 auth.json 里尚未过期的 accessToken（若磁盘上有）
    try:
        exp_ms = int(auth_seg.get("expires") or 0)
        if exp_ms and exp_ms / 1000 - 60 > time.time() and auth_seg.get("access"):
            token_blob = {"iv": auth_seg["access"]["iv"],
                          "ciphertext": auth_seg["access"]["ciphertext"],
                          "authTag": auth_seg["access"]["authTag"]}
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM
            # 重新走一遍 DEK（简单起见调用解密函数）
            home_path = Path(os.path.expanduser(opts["home"])) if opts["home"] else Path.home()
            cfg_dir = home_path / ".config" / "deveco"
            dek_wrap = json.loads((cfg_dir / "token.dek").read_text(encoding="utf-8"))
            kek = (cfg_dir / "keys" / (str(dek_wrap.get("kekId") or "kek-v1") + ".bin")).read_bytes()
            dek = AESGCM(kek).decrypt(base64.b64decode(dek_wrap["iv"]),
                                      base64.b64decode(dek_wrap["encryptedDek"])
                                      + base64.b64decode(dek_wrap["authTag"]), None)
            token = AESGCM(dek).decrypt(base64.b64decode(token_blob["iv"]),
                                        base64.b64decode(token_blob["ciphertext"])
                                        + base64.b64decode(token_blob["authTag"]), None).decode()
            account["accessToken"] = token
            account["expiresAt"] = int(exp_ms / 1000)
            account["refreshedAt"] = int(time.time())
            log("[本机导入] 复用本机尚未过期的 accessToken")
    except Exception:  # noqa: BLE001
        pass
    if not account["accessToken"]:
        token, err = dv.ensure_access_sync(account, force=True)
        if err:
            log(f"[失败] 用本机 JWT 换取 accessToken 失败: {err}")
            return 1
        account["accessToken"] = token
        log("[本机导入] 已用 JWT 换取新的 accessToken")
    if not account["uid"]:
        try:
            token, err = dv.ensure_access_sync(account, force=False)
            log("[本机导入] 无法从 JWT 解析 userId，使用 accessToken 校验账号")
        except Exception:  # noqa: BLE001
            pass
    if not account["uid"]:
        log("[失败] JWT 里没有 userId，无法确定账号标识")
        return 1
    # 用 jwToken/check(refresh=false) 拿 nickname/实名等，失败不阻断
    try:
        status, text = dv._http_json(dv.URL_JWT_CHECK, "GET", None,
                                     {"jwtToken": jwt, "refresh": "false",
                                      "User-Agent": dv.USER_AGENT}, 20)
        if status == 200:
            data = json.loads(text)
            info = data.get("userInfo") or {}
            if info.get("name"):
                account["name"] = str(info.get("name"))
            if info.get("nickName"):
                account["name"] = str(info.get("nickName"))
            if info.get("realName") is not None:
                account["isRealName"] = bool(info.get("realName"))
            if info.get("nationalCode"):
                account["nationalCode"] = str(info.get("nationalCode"))
    except Exception:  # noqa: BLE001
        pass
    total, added = upsert_account(account)
    log(f"[成功] 账号 {account['uid']}（{account['name']}，实名={account['isRealName']}）"
        f"已{'新增' if added else '更新'}，deveco 通道共 {total} 个账号")
    if not account.get("isRealName"):
        log("[警告] 账号资料显示未实名：内置模型可能被上游 403/429（需中国大陆已实名华为账号）")
    log("[提示] 回到 open-ai 账号管理页点「刷新账号」或重启网关后即可使用 dv-* 模型")
    return 0


# ─────────────────────────── 浏览器 OAuth ───────────────────────────

class _CallbackState:
    def __init__(self, expected_code: str):
        self.expected_code = expected_code
        self.result: dict | None = None
        self.event = threading.Event()


def _pick_port() -> int:
    for port in CALLBACK_PORTS:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("127.0.0.1", port))
            return port
        except OSError:
            continue
        finally:
            s.close()
    raise RuntimeError(f"所有回调端口均被占用: {CALLBACK_PORTS}")


def _make_handler(state: _CallbackState):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):  # noqa: A003
            pass

        def _collect(self, body: str = "") -> dict:
            parsed = urllib.parse.urlparse(self.path)
            src = (urllib.parse.parse_qs(body, keep_blank_values=True)
                   if body and body.strip()
                   else urllib.parse.parse_qs(parsed.query, keep_blank_values=True))
            return {k: (v[0] if v else "") for k, v in src.items()}

        def _handle(self, body: str = "") -> None:
            params = self._collect(body)
            if params.get("code") != state.expected_code:
                msg = b"<html><meta charset='utf-8'><body>Waiting for authorization...</body></html>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(msg)
                return
            state.result = params
            state.event.set()
            html = ("<html><meta charset='utf-8'><body><h2>DevEco Code 授权已收到</h2>"
                    "<p>可以关闭本页面，回到 open-ai 查看登录结果。</p></body></html>")
            data = html.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):  # noqa: N802
            self._handle()

        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length", 0) or 0)
            body = self.rfile.read(length).decode("utf-8", "ignore") if length else ""
            self._handle(body)

    return Handler


def login_browser(opts: dict) -> int:
    log("=" * 60)
    log("  DevEco Code（华为 CodeGenie）登录助手")
    log(f"  写回位置: config.json → providers.{SEG_KEY}.accounts[]")
    log("=" * 60)
    expected_code = uuid.uuid4().hex
    port = _pick_port()
    state = _CallbackState(expected_code)
    server = ThreadingHTTPServer(("127.0.0.1", port), _make_handler(state))
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    query = urllib.parse.urlencode({"port": str(port), "appid": dv.APP_ID, "code": expected_code})
    auth_url = f"{BASE_URL}/console/DevEcoIDE/apply?{query}"
    log(f"[授权] 本地回调端口: {port}")
    log(f"[授权] 请在浏览器打开并用华为账号登录授权: {auth_url}")
    log("[授权] 要求：中国大陆已实名华为账号（siteId=1）")

    pw = ctx = None
    page = None
    if not opts["print_only"]:
        try:
            pw_login.ensure_browsers_path()
            from playwright.sync_api import sync_playwright
            pw = sync_playwright().start()
            ctx, _name = pw_login.launch_browser(
                pw, opts["browser"], opts["reuse_profile"],
                root=pw_login.profile_root("deveco", DATA_DIR), log=log)
            page = pw_login.first_page(ctx, auth_url, log=log)
            if page is None:
                log("[警告] 打不开授权页，改为只等待回调（请手工在浏览器打开上面的链接）")
        except Exception as e:  # noqa: BLE001
            log(f"[警告] 浏览器无法启动（改为只等待回调）: {e}")
            log(pw_login.browsers_hint())
            page = None

    deadline = time.time() + opts["timeout"]
    try:
        while time.time() < deadline and not state.event.is_set():
            if page is not None and not pw_login.tick(page, 1000):
                log("[提示] 浏览器窗口已关闭，继续等待回调直至超时 …")
                page = None
            else:
                time.sleep(0.2)
    finally:
        try:
            server.shutdown()
            server.server_close()
        except Exception:  # noqa: BLE001
            pass
        if ctx is not None:
            pw_login.close_quietly(ctx)
        if pw is not None:
            try:
                pw.stop()
            except Exception:  # noqa: BLE001
                pass

    cb = state.result or {}
    if not cb:
        log(f"[失败] {int(opts['timeout'])} 秒内未收到授权回调")
        log("  1) 确认浏览器里已走到「授权/同意」最后一步")
        log("  2) 账号必须是中国大陆实名华为账号（授权页需选择正确的账号）")
        log(f"  3) 回调地址必须可达本机 127.0.0.1:{port}（远程/容器跑需端口转发）")
        return 1
    if cb.get("quit") in ("true", "access_denied"):
        log("[失败] 用户在浏览器中取消了授权")
        return 1
    if str(cb.get("siteId") or "") != "1":
        log(f"[失败] 账号区域不支持: siteId={cb.get('siteId')!r}（仅支持中国大陆 siteId=1）")
        return 1
    temp_token = str(cb.get("tempToken") or "").split("&")[0]
    if not temp_token:
        log("[失败] 回调里没有 tempToken")
        return 1
    log("[回调] 收到授权，正在用 tempToken 换取长期 JWT …")
    q = urllib.parse.urlencode({"tempToken": temp_token, "site": "CN",
                                "version": "1.0.0", "appid": dv.APP_ID})
    status, text = dv._http_json(f"{dv.URL_TEMP_TOKEN_CHECK}?{q}", "GET", None,
                                 {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                                "AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
                                  "Accept-Language": "zh-CN"}, 30)
    if status != 200:
        log(f"[失败] tempToken 换 JWT 失败: HTTP {status}: {text[:300]}")
        return 1
    jwt = text.strip().strip('"')
    if jwt.count(".") != 2:
        log(f"[失败] tempToken 换 JWT 返回格式异常: {text[:200]}")
        return 1
    claims = dv._b64json(jwt)
    account = {
        "uid": str(claims.get("userId") or ""),
        "name": str(claims.get("nickName") or claims.get("userName")
                    or claims.get("userId") or "DevEco 账号"),
        "userId": str(claims.get("userId") or ""),
        "jwtToken": jwt,
        "isRealName": bool(claims.get("isRealName")),
        "nationalCode": str(claims.get("nationalCode") or "CN"),
        "source": "oauth",
    }
    token, err = dv.ensure_access_sync(account, force=True)
    if err:
        log(f"[失败] 用 JWT 换取 accessToken 失败: {err}")
        return 1
    account["accessToken"] = token
    if not account["uid"]:
        log("[失败] JWT 缺少 userId")
        return 1
    total, added = upsert_account(account)
    log(f"[成功] 账号 {account['uid']}（{account['name']}，实名={account['isRealName']}）"
        f"已{'新增' if added else '更新'}，deveco 通道共 {total} 个账号")
    if not account["isRealName"]:
        log("[警告] 账号未实名：内置模型可能被上游 403/429")
    log("[提示] 回到 open-ai 账号管理页点「刷新账号」或重启网关后即可使用 dv-* 模型")
    return 0


def main() -> int:
    opts = parse_args(sys.argv[1:])
    if opts["import_local"]:
        return import_local(opts)
    return login_browser(opts)


if __name__ == "__main__":
    sys.exit(main())
