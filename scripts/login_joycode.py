#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""JoyCode 登录助手（浏览器登录）

用法::

    python scripts/login_joycode.py
    python scripts/login_joycode.py --timeout 600 --browser chrome
    python scripts/login_joycode.py --print-only

链路（JoyCode Desktop 0.8.18 ``dist/main.js`` 同一套登录协议）::

  1. GET https://joycode-api.jd.com/api/saas/user/v2/userInfo（空 ptKey）取 loginUrl
  2. 本地 ``127.0.0.1`` 随机端口起回环回调服务，生成随机 ``authKey``
  3. 打开官方登录页（``ideAppName=JoyCode``、``fromIde=ide``、``redirect=0``、
     ``authPort``、``authKey``，另带 ``tenant``/``jcid`` 则一并携带）
  4. 用户在浏览器用京东账号登录/扫码；登录页回跳
     ``http://127.0.0.1:<port>/?pt_key=...&loginType=...&tenant=...&isColor=...&base_url=...``
  5. 校验 ``authKey`` / ``authPort`` / ``ideAppName`` / ``fromIde`` 后，
     调 ``joycode_userInfo`` 补齐 userId/tenant/orgFullName 等
  6. 调 ``points_grant`` 发放 JoyCode 免费团队套餐/积分（桌面端登录后同款动作）
  7. 写 ``providers.joycode.accounts[]``（同 uid 覆盖）

浏览器复用 ``pw_login``：Chrome for Testing → Chrome → Edge 依次降级，每次全新
profile、重新打开一个新窗口，不带上一次登录态。**不再读取本机 ~/.joycode/auth.json**，
登录阶段也不需要本机已安装/已登录 JoyCode 客户端。但**新账号必须先用官方 JoyCode
客户端发一条对话激活模型权限**，否则调用会报 ``AI_GRAY_ACCESS_DENIED``。上游令牌
刷新协议未验证；pt_key 失效时重新运行本脚本做一次浏览器登录即可。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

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
from providers import joycode as jc  # noqa: E402

SEG_KEY = "joycode"
LOG_PATH = os.path.join(LOGS_DIR, "login_joycode.log")
LOGIN_BOOTSTRAP_URL = "https://joycode-api.jd.com/api/saas/user/v2/userInfo"
DEFAULT_LOGIN_URL = "https://joycode.jd.com/portal/login"
CALLBACK_HOST = "127.0.0.1"
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
              "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


def log(msg: str) -> None:
    line = f'[{time.strftime("%H:%M:%S")}] {msg}'
    print(line, flush=True)
    try:
        os.makedirs(LOGS_DIR, exist_ok=True)
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:  # noqa: BLE001
        pass


def parse_args(argv: list[str] | None = None) -> dict:
    argv = list(argv or [])
    opts = {"timeout": 600.0, "browser": "", "print_only": False,
            "reuse_profile": False, "removed_local_import": ""}
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in ("--import-local", "--home"):
            # 旧的本机登录态读取入口已归档；明确报错，避免误以为还在导入 auth.json
            opts["removed_local_import"] = a
            i += 2 if a == "--home" and i + 1 < len(argv) else 1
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
    """按 uid 覆盖写回 providers.joycode.accounts[]；保留 enabled / remark / 设备标识。"""
    cfg = _load_config()
    prov = cfg.setdefault("providers", {})
    seg = prov.setdefault(SEG_KEY, {
        "enabled": True,
        "timeout": 600,
        "switchEvery": 5,
    })
    seg.setdefault("enabled", True)
    seg.setdefault("timeout", 600)
    seg.setdefault("switchEvery", 5)
    accs = seg.setdefault("accounts", [])
    uid = str(account.get("uid") or "")
    for i, old in enumerate(accs):
        if str(old.get("uid") or "") == uid:
            merged = dict(account)
            for k in ("enabled", "remark"):
                if k in old:
                    merged[k] = old[k]
            # 浏览器登录每次会生成新的设备标识；同账号重登沿用旧值，避免无意义漂移。
            if old.get("installationId"):
                merged["installationId"] = old["installationId"]
            accs[i] = merged
            _save_config(cfg)
            return len(accs), False
    accs.append(dict(account))
    _save_config(cfg)
    return len(accs), True


# ─────────────────────────── 登录 URL / 回环回调 ───────────────────────────

def _is_http_url(value: str) -> bool:
    try:
        u = urllib.parse.urlparse(str(value))
        return (u.scheme in ("http", "https") and bool(u.hostname)
                and not u.username and not u.password)
    except Exception:  # noqa: BLE001
        return False


def fetch_login_bootstrap(timeout: float = 20.0) -> tuple[str, str, str]:
    """用空 ptKey 请求登录初始化接口，返回 (loginUrl, tenant, error)。

    桌面端同样先请求这个接口拿动态登录页；失败时回退到默认登录页即可，
    登录本身仍可由浏览器完成。
    """
    req = urllib.request.Request(
        LOGIN_BOOTSTRAP_URL,
        headers={"ptKey": "", "loginType": "", "Accept": "application/json",
                 "User-Agent": USER_AGENT},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
        data = json.loads(body)
        inner = data.get("data") if isinstance(data, dict) else None
        login_url = str((inner or {}).get("loginUrl") or "")
        tenant = str((inner or {}).get("tenant") or "").strip()
        if not _is_http_url(login_url):
            login_url = DEFAULT_LOGIN_URL
        return login_url, tenant, ""
    except Exception as e:  # noqa: BLE001
        return DEFAULT_LOGIN_URL, "", f"{type(e).__name__}: {e}"[:200]


def resolve_jcid() -> str:
    """按桌面端算法从 MachineGuid/machine-id 派生 jcid；取不到就不带。"""
    try:
        value = ""
        platform = ""
        source = ""
        if sys.platform == "win32":
            import winreg

            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                r"SOFTWARE\Microsoft\Cryptography") as key:
                value, _kind = winreg.QueryValueEx(key, "MachineGuid")
            platform, source = "win32", "windows-machineguid"
        elif sys.platform == "linux":
            for path in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
                try:
                    with open(path, encoding="utf-8") as f:
                        value = f.read().strip()
                    if value:
                        break
                except OSError:
                    continue
            platform, source = "linux", "linux-machine-id"
        else:
            return ""
        value = str(value).strip().lower()
        if not value:
            return ""
        material = f"joycoder-ide:jcid:v1:{platform}:{source}:{value}"
        return hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]
    except Exception:  # noqa: BLE001
        return ""


def build_login_url(base_url: str, port: int, auth_key: str,
                    tenant: str = "", jcid: str = "") -> str:
    """拼官方登录页 URL：只附加回环回调参数，不伪造客户端身份。"""
    parsed = urllib.parse.urlparse(str(base_url))
    query = dict(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True))
    query.update({
        "ideAppName": "JoyCode",
        "fromIde": "ide",
        "redirect": "0",
        "authPort": str(port),
        "authKey": str(auth_key),
    })
    if tenant:
        query["tenant"] = tenant
    if jcid:
        query["jcid"] = jcid
    return urllib.parse.urlunparse(
        parsed._replace(query=urllib.parse.urlencode(query)))


class _CallbackState:
    def __init__(self, auth_key: str):
        self.auth_key = auth_key
        self.port = 0
        self.result: dict | None = None
        self.event = threading.Event()


def validate_callback(params: dict, auth_key: str, port: int) -> tuple[bool, str]:
    """与桌面端 M0e 回调校验同口径：authKey/authPort/ideAppName/fromIde。"""
    got_key = str(params.get("authKey") or "")
    if not hmac.compare_digest(got_key, str(auth_key)):
        return False, "authKey 不匹配"
    got_port = params.get("authPort")
    if got_port not in (None, "", str(port)):
        return False, "authPort 不匹配"
    got_client = params.get("ideAppName")
    if got_client not in (None, "", "JoyCode"):
        return False, "ideAppName 不匹配"
    got_source = params.get("fromIde")
    if got_source not in (None, "", "ide"):
        return False, "fromIde 不匹配"
    if not str(params.get("pt_key") or "").strip():
        return False, "缺少 pt_key"
    return True, ""


def _success_html() -> str:
    return ("<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>"
            "<title>登录成功 · JoyCode</title></head>"
            "<body style='font-family:system-ui,sans-serif;padding:40px'>"
            "<h1>登录成功</h1><p>可以关闭此页面，回到 open-ai 查看账号。</p>"
            "</body></html>")


def _make_handler(state: _CallbackState):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):  # noqa: A003
            pass

        def _send_html(self, status: int, html: str) -> None:
            data = html.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path not in ("/", ""):
                self.send_error(404)
                return
            raw = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
            params = {k: (v[0] if v else "") for k, v in raw.items()}
            ok, reason = validate_callback(params, state.auth_key, state.port)
            if not ok:
                log(f"[回调] 已拒绝: {reason}")
                self._send_html(400, "<html><meta charset='utf-8'>"
                                     "<body>无效的登录回调</body></html>")
                return
            state.result = params
            state.event.set()
            log("[回调] 已收到京东账号登录凭据")
            self._send_html(200, _success_html())

    return Handler


# ─────────────────────────── 账号构造 / 身份校验 ───────────────────────────

def _safe_base_url(value: object) -> str:
    try:
        u = urllib.parse.urlparse(str(value or ""))
        host = (u.hostname or "").lower()
        if (u.scheme not in ("http", "https") or not host
                or u.username or u.password):
            return ""
        if host != "jd.com" and not host.endswith(".jd.com"):
            return ""
        return str(value).rstrip("/")
    except Exception:  # noqa: BLE001
        return ""


def build_account(callback: dict, identity: dict | None = None,
                  installation_id: str = "") -> dict:
    """把回调参数与 joycode_userInfo 响应合并成 open-ai 账号。"""
    cb = callback or {}
    info = identity or {}
    pt_key = str(cb.get("pt_key") or "").strip()
    if not pt_key:
        raise ValueError("缺少 pt_key")
    if str(cb.get("isColor") or "").lower() != "true":
        raise ValueError("当前登录不是彩网关模式（isColor!=true），本通道暂不支持")

    user_id = str(info.get("userId") or cb.get("userId")
                  or info.get("jdCloudAccountId") or "").strip()
    if not user_id:
        raise ValueError("joycode_userInfo 未返回 userId")
    login_type = str(cb.get("loginType") or cb.get("login_type")
                     or info.get("loginType") or "PIN_JD_CLOUD").strip()
    tenant = str(info.get("tenant") or cb.get("tenant") or "").strip()
    base_url = (_safe_base_url(info.get("colorBaseUrl"))
                or _safe_base_url(cb.get("base_url"))
                or jc.DEFAULT_COLOR_BASE_URL)
    name = str(info.get("realName") or info.get("userName")
               or cb.get("realName") or cb.get("userName")
               or user_id).strip()
    org = str(info.get("orgFullName") or cb.get("orgFullName") or "JD").strip() or "JD"
    account = {
        "uid": user_id,
        "name": name,
        "ptKey": pt_key,
        "tenant": tenant,
        "loginType": login_type,
        "userId": user_id,
        "orgFullName": org,
        "colorBaseUrl": base_url,
        "installationId": installation_id or str(uuid.uuid4()),
        "clientVersion": jc.DEFAULT_CLIENT_VERSION,
        "ideVersion": jc.DEFAULT_IDE_VERSION,
        "source": "browser-login",
    }
    erp = str(info.get("erp") or "").strip()
    if erp:
        account["erp"] = erp
    return account


def grant_free_package(account: dict) -> tuple[bool, str]:
    """登录后触发 points_grant 发免费团队套餐；失败只告警，不阻断账号写入。"""
    granted, err = jc.grant_points(account)
    if granted:
        log("[套餐] 已发放/确认免费团队套餐（points_grant）")
    else:
        log(f"[警告] 免费团队套餐发放未成功: {err}；账号仍会保存，可重新登录重试")
    return granted, err


# ─────────────────────────── 浏览器登录主流程 ───────────────────────────

def login_browser(opts: dict) -> int:
    log("=" * 60)
    log("  JoyCode（京东）登录助手 —— 浏览器登录")
    log(f"  写回位置: config.json → providers.{SEG_KEY}.accounts[]")
    log("=" * 60)

    auth_key = secrets.token_hex(24)
    login_url, bootstrap_tenant, bootstrap_err = fetch_login_bootstrap()
    if bootstrap_err:
        log(f"[警告] 登录初始化接口失败，回退默认登录页: {bootstrap_err}")
    state = _CallbackState(auth_key)
    try:
        server = ThreadingHTTPServer((CALLBACK_HOST, 0), _make_handler(state))
    except OSError as e:
        log(f"[失败] 无法启动本地回调服务: {e}")
        return 1
    server.daemon_threads = True
    port = int(server.server_address[1])
    state.port = port
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    auth_url = build_login_url(login_url, port, auth_key,
                               tenant=bootstrap_tenant, jcid=resolve_jcid())
    log(f"[授权] 本地回调端口: {port}（仅 127.0.0.1）")
    log(f"[授权] 已在浏览器打开 JoyCode 官方登录页；请用京东账号登录或扫码")

    pw = ctx = None
    page = None
    if opts["print_only"]:
        log(f"[授权] 请手工在浏览器打开: {auth_url}")
    else:
        try:
            pw_login.ensure_browsers_path()
            from playwright.sync_api import sync_playwright
            pw = sync_playwright().start()
            ctx, _name = pw_login.launch_browser(
                pw, opts["browser"], opts["reuse_profile"],
                root=pw_login.profile_root("joycode", DATA_DIR), log=log)
            page = pw_login.first_page(ctx, auth_url, log=log)
            if page is None:
                log("[警告] 打不开官方登录页，改为只等待回调")
                log(f"       如浏览器未打开，请手工复制此链接: {auth_url}")
        except Exception as e:  # noqa: BLE001
            log(f"[警告] 浏览器无法启动（改为只等待回调）: {e}")
            log(pw_login.browsers_hint())
            log(f"       如浏览器未打开，请手工复制此链接: {auth_url}")
            page = None

    deadline = time.time() + opts["timeout"]
    closed_reported = False
    try:
        while time.time() < deadline and not state.event.is_set():
            if page is not None and not pw_login.tick(page, 1000):
                if not closed_reported:
                    log("[提示] 浏览器窗口已关闭，继续等待回调直至超时 …")
                    closed_reported = True
                page = None
            elif page is None:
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
        log(f"[失败] {int(opts['timeout'])} 秒内未收到登录回调")
        log("  1) 确认浏览器里已走到京东账号登录/扫码的最后一步")
        log("  2) 账号需要有 JoyCode（京东云）访问权限")
        log(f"  3) 回调地址必须可达本机 127.0.0.1:{port}"
            "（远程/容器/跨 WSL 运行需端口转发）")
        return 1

    # 先用回调参数构造临时账号，再调 joycode_userInfo 验证并补身份字段。
    try:
        pk = str(cb.get("pt_key") or "").strip()
        if not pk:
            raise ValueError("回调缺少 pt_key")
        if str(cb.get("isColor") or "").lower() != "true":
            raise ValueError("当前登录不是彩网关模式（isColor!=true），本通道暂不支持")
        probe = {
            "ptKey": pk,
            "tenant": str(cb.get("tenant") or bootstrap_tenant or ""),
            "loginType": str(cb.get("loginType") or cb.get("login_type")
                             or "PIN_JD_CLOUD"),
            "colorBaseUrl": (_safe_base_url(cb.get("base_url"))
                             or jc.DEFAULT_COLOR_BASE_URL),
        }
        identity, err = jc.fetch_identity(probe)
        if err or not identity:
            log(f"[失败] 用户信息验证未通过: {err or '空响应'}")
            log("  请重新点击登录；若持续失败，检查账号权限/网络后重试")
            return 1
        account = build_account(cb, identity)
    except Exception as e:  # noqa: BLE001
        log(f"[失败] 组装账号失败: {e}")
        return 1

    log(f"[校验] 用户信息 OK: uid={account.get('uid')}"
        f" tenant={account.get('tenant') or '-'}"
        f" loginType={account.get('loginType') or '-'}")
    # 桌面端登录后会调 points_grant 发免费团队套餐；不调则新账号没有套餐、
    # 积分页显示为空（2026-12-30 实测）。失败只告警，不影响账号写入。
    grant_free_package(account)
    total, added = upsert_account(account)
    log(f"[成功] 账号 {account['uid']}（{account['name']}）已"
        f"{'新增' if added else '更新'}，joycode 通道共 {total} 个账号")
    log("[激活] 新账号首次使用前，请先用官方 JoyCode 客户端发一条对话激活模型权限；"
        "否则调用会报 AI_GRAY_ACCESS_DENIED")
    log("[提示] 回到 open-ai 账号管理页点「刷新账号」或重启网关后即可使用 jc-* 模型")
    return 0


def main(argv: list[str] | None = None) -> int:
    opts = parse_args(argv if argv is not None else sys.argv[1:])
    if opts.get("removed_local_import"):
        log(f"[失败] {opts['removed_local_import']} 已移除：JoyCode 登录只支持浏览器登录")
        log("       请直接运行脚本，或从账号管理页点击「添加账号 → JoyCode」")
        return 2
    return login_browser(opts)


if __name__ == "__main__":
    raise SystemExit(main())
