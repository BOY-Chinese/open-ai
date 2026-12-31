# -*- coding: utf-8 -*-
"""joycode.py —— 京东 JoyCode（JoyCoder 桌面/CLI）Provider —— 对外模型前缀 ``jc-``

协议来自本机 JoyCode Desktop 0.8.18 的实测与 ``app.asar`` 内 ``dist/main.js``
（2026-12-26 调研，见工作区 ``docs/JoyCode反代可行性调研-20261226.md``）：

    网关   POST https://api-ai.jd.com/api?appid=joycode_ide&functionId=<fn>&t=<ms>&sign=<hmac>
    签名   HMAC-SHA256(内置公开常量, 按 key 排序的非空 {appid, functionId, t} 用 & 拼接)
    头     ptkey / logintype / tenant；以及 X-JoyCode-Caller: IDE、
           X-JoyCode-IDE-Version: 0.7.0
    灰色准入  本账号必须另带桌面端每轮注入的正文身份/会话元数据
           （client=JoyCode Desktop、userId、orgFullName、language=UNKNOWN、
             sessionId/conversationId/turnId、deviceId、client_metadata 等）。
           缺少时同一个账号会收到 HTTP 200 裸 JSON 的 AI_GRAY_ACCESS_DENIED，
           即使 ptKey、租户、签名全部正确。随机 UUID 的会话/轮次 ID 也能通过。
    目录   POST ?functionId=joycode_modelList  body {}
    对话   POST ?functionId=chat_completions   （OpenAI Chat Completions；SSE）
    积分   POST ?functionId=get_newpoint_ide  body {} → data.usageItems[]
           （seat-package 套餐积分，含 used/total/remain）
    发放   POST ?functionId=points_grant  body {}
           （桌面端在登录/每日首条消息时调用，发放免费团队套餐/积分）

凭据只存 open-ai 的 config.json → providers.joycode.accounts[]：
    {uid, name, ptKey, tenant, loginType, userId, orgFullName, colorBaseUrl,
     installationId, clientVersion, ideVersion, enabled}
账号由 scripts/login_joycode.py 的浏览器登录流程写入（官方登录页 + 本地回环回调），
不再读取本机 ``~/.joycode/auth.json``。上游令牌刷新协议未验证，因此不写回客户端文件。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

import httpx

from .base import (
    AccountHealth, Provider, describe_net_exc, make_chunk_id,
    make_usage_chunk, normalize_usage, wants_usage_in_stream,
)

logger = logging.getLogger("openapi.providers.joycode")

PREFIX = "jc-"
DEFAULT_COLOR_BASE_URL = "https://api-ai.jd.com"
APPID = "joycode_ide"
SIGN_KEY = "0691a3f0b37b4a85aeb63ad0fc7db3ed"
CLIENT = "JoyCode Desktop"
DEFAULT_CLIENT_VERSION = "0.8.18"
DEFAULT_IDE_VERSION = "0.7.0"
SESSION_TTL = 1800
CATALOG_TTL = 6 * 3600
DEFAULT_RETRY_ATTEMPTS = 5          # 瞬时错误：首次 + 4 次重试
DEFAULT_RETRY_DELAY = 1.0           # 瞬时错误基础间隔（秒），逐次翻倍
DEFAULT_RATE_RETRY_ATTEMPTS = 5     # 限流 429：首次 + 4 次重试
DEFAULT_RATE_RETRY_DELAY = 5.0      # 限流重试基础间隔（秒），逐次翻倍
DEFAULT_GRAY_RETRY_ATTEMPTS = 3     # 灰拒：首次 + 2 次重试（实测下一请求可恢复）
DEFAULT_GRAY_RETRY_DELAY = 5.0      # 灰拒重试基础间隔（秒），逐次翻倍
DEFAULT_GRAY_COOLDOWN = 600.0       # 账号灰拒冷却（秒）：冷却期内优先选其它账号
MAX_RETRY_DELAY = 60.0              # 单次退避上限（秒）


def is_transient_error(exc: "UpstreamError") -> bool:
    """上游「模型服务调用失败」类瞬时 400：可安全重发。

    2026-12-28 实测：JoyCode 会以 HTTP 200 SSE 的 error 帧返回
    ``{"error":{"code":"400","message":"模型服务调用失败"}}``，同一请求
    重新发送通常即成功；桌面端用户点「继续」也是同义操作。
    只认这类业务错误，401/403/灰拒/参数错误不重试。
    """
    if getattr(exc, "kind", "") != "upstream":
        return False
    code = str(getattr(exc, "code", "") or "")
    if code and code not in ("400", "500", "502", "503", "504"):
        return False
    text = str(exc)
    low = text.lower()
    return ("模型服务调用失败" in text or "model service call failed" in low
            or "an error occurred while processing your request" in low)


def is_rate_limit_error(exc: "UpstreamError") -> bool:
    """上游限流（SSE error 帧 code=429 / 「请稍后再试」或 HTTP 429）。"""
    if getattr(exc, "kind", "") == "rate":
        return True
    code = str(getattr(exc, "code", "") or "")
    if code in ("429", "1051"):
        return True
    text = str(exc)
    low = text.lower()
    return ("请稍后再试" in text or "稍后重试" in text
            or "rate limit" in low or "too many requests" in low)


def is_gray_denied_error(exc: "UpstreamError") -> bool:
    """上游灰拒（AI_GRAY_ACCESS_DENIED）。

    文档上通常是缺少桌面身份元数据；但 2026-12-29 实测同一账号同一请求
    在灰拒 20 秒后即成功，说明上游灰度门也会瞬时误拒，值得有限重试。
    """
    if getattr(exc, "kind", "") == "gray":
        return True
    text = str(exc)
    low = text.lower()
    return "ai_gray_access_denied" in low or "访问受限" in text


def backoff_delay(base: float, retry_no: int, cap: float = MAX_RETRY_DELAY) -> float:
    """第 retry_no 次重试前的等待秒数（retry_no 从 0 开始）：base * 2^retry_no。"""
    try:
        base = max(0.0, float(base or 0.0))
    except (TypeError, ValueError):
        base = 0.0
    if base <= 0:
        return 0.0
    return min(base * (2 ** max(0, int(retry_no))), cap)


def rotate_turn(payload: dict) -> dict:
    """给重试的请求换一个 turnId（保留同一 sessionId），避免上游按轮次缓存失败。"""
    new = dict(payload or {})
    turn = uuid7()
    new["turnId"] = turn
    cm = dict(new.get("client_metadata") or {})
    cm["turn_id"] = turn
    raw_meta = cm.get("x-codex-turn-metadata")
    if isinstance(raw_meta, str) and raw_meta:
        try:
            meta = json.loads(raw_meta)
        except Exception:  # noqa: BLE001
            meta = {}
        if isinstance(meta, dict):
            meta["turn_id"] = turn
            if meta.get("root_turn_id") == payload.get("turnId"):
                meta["root_turn_id"] = turn
            cm["x-codex-turn-metadata"] = json.dumps(meta, ensure_ascii=False)
    new["client_metadata"] = cm
    return new
# 支持 chat_completions 的 adapterType；responses / anthropic 类模型当前不接。
CHAT_ADAPTER_TYPES = ("", "openai_chat", "chat")


def _data_path() -> str:
    try:
        import app_paths as _ap
        return os.path.join(_ap.DATA_DIR, "joycode_models.json")
    except Exception:  # noqa: BLE001
        return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "data", "joycode_models.json")


def load_models_cache() -> tuple[list[dict], float]:
    try:
        with open(_data_path(), encoding="utf-8") as f:
            data = json.load(f)
        models = data.get("models") if isinstance(data, dict) else None
        if not isinstance(models, list):
            return [], 0.0
        clean = [m for m in models if isinstance(m, dict) and m.get("model_id")]
        return clean, float(data.get("savedAt") or 0)
    except Exception:  # noqa: BLE001
        return [], 0.0


def save_models_cache(models: list[dict], saved_at: float) -> None:
    try:
        path = _data_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"models": models, "savedAt": saved_at}, f,
                      ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    except Exception as e:  # noqa: BLE001
        logger.warning("joycode 模型目录缓存写盘失败（不影响使用）: %s", e)


def _http_json(url: str, method: str, body: dict | None, headers: dict,
               timeout: float = 30.0) -> tuple[int, str]:
    raw = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=raw, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        try:
            text = exc.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            text = ""
        return exc.code, text
    except Exception as exc:  # noqa: BLE001
        return 0, str(exc)


# ─────────────────────────── 纯函数：签名 / 请求体 / 目录 / 错误 ───────────────────────────

def sign_query(function_id: str, t_ms: int | None = None,
               extra: dict | None = None, sign_key: str = SIGN_KEY) -> dict:
    """生成彩网关签名参数（与桌面端 sn() 一致）。"""
    import hmac
    import hashlib

    params = {"appid": APPID, "functionId": function_id,
              "t": str(t_ms if t_ms is not None else int(time.time() * 1000))}
    if extra:
        params.update({str(k): str(v) for k, v in extra.items() if v not in (None, "")})
    material = "&".join(str(v) for _, v in sorted(params.items()) if v not in (None, ""))
    params["sign"] = hmac.new(str(sign_key).encode(), material.encode(),
                              hashlib.sha256).hexdigest()
    return params


def gateway_url(account: dict, function_id: str, t_ms: int | None = None) -> str:
    base = str(account.get("colorBaseUrl") or DEFAULT_COLOR_BASE_URL).rstrip("/")
    query = urllib.parse.urlencode(sorted(sign_query(function_id, t_ms).items()))
    return f"{base}/api?{query}"


def gateway_headers(account: dict, extra: dict | None = None) -> dict:
    tenant = str(account.get("tenant") or "")
    headers = {
        "accept": "*/*",
        "content-type": "application/json",
        "ptkey": str(account.get("ptKey") or ""),
        "logintype": str(account.get("loginType") or "PIN_JD_CLOUD"),
        "X-JoyCode-Caller": "IDE",
        "X-JoyCode-IDE-Version": str(account.get("ideVersion") or DEFAULT_IDE_VERSION),
        "originator": "joycode-desktop",
    }
    if tenant:
        headers["tenant"] = urllib.parse.quote(tenant)
    if extra:
        headers.update(extra)
    return headers


def parse_model_list(data: dict) -> list[dict]:
    """解析 joycode_modelList → 只保留支持 chat_completions 的模型。"""
    if not isinstance(data, dict):
        return []
    if data.get("code") not in (0, "0", None):
        raise RuntimeError(f"joycode_modelList code={data.get('code')}: {data.get('msg')}")
    items = data.get("data")
    if not isinstance(items, list):
        return []
    out, seen = [], set()
    for item in items:
        if not isinstance(item, dict):
            continue
        mid = str(item.get("chatApiModel") or item.get("model") or "").strip()
        if not mid or mid in seen:
            continue
        ext = item.get("extJson") if isinstance(item.get("extJson"), dict) else {}
        adapter = str(ext.get("adapterType") or "").strip()
        if adapter and adapter not in CHAT_ADAPTER_TYPES:
            # 当前账号目录全是 chat；GPT/Claude 类模型需要 responses/anthropic
            # 协议，本 provider 暂不暴露，避免请求被上游按未知协议拒绝。
            continue
        seen.add(mid)
        out.append({
            "model_id": mid,
            "name": mid,
            "adapterType": adapter or "chat",
            "context_window": item.get("maxTotalTokens") or ext.get("maxTotalTokens"),
            "reasoning": bool(ext.get("reasoning")),
            "raw": item,
        })
    return out


def apply_account_identity(payload: dict, account: dict, session_id: str,
                           turn_id: str | None = None) -> dict:
    """把 JoyCode 桌面端的身份/会话元数据写入 payload（原地更新并返回）。

    build_upstream_body 首次构建时调用；灰拒换号重试时也调用它，保证换号后的
    userId/tenant/deviceId/session/turn 全部与新账号一致。
    """
    session_id = str(session_id)
    turn = str(turn_id or uuid7())
    tenant = str(account.get("tenant") or "")
    user_id = str(account.get("userId") or account.get("uid") or "")
    org = str(account.get("orgFullName") or "JD")
    device_id = str(account.get("installationId") or uuid.uuid4())
    window_id = uuid7()
    context_window_id = uuid7()
    workspace = f"C:\\Users\\{user_id or 'user'}\\.joycode\\projectless\\joycode-{session_id[:8]}"
    turn_meta = json.dumps({
        "installation_id": device_id,
        "session_id": session_id,
        "thread_id": session_id,
        "turn_id": turn,
        "root_turn_id": turn,
        "window_id": window_id,
        "window_number": 1,
        "context_window_id": context_window_id,
        "request_kind": "turn",
        "thread_source": "user",
        "workspaces": {workspace: {}},
    }, ensure_ascii=False)
    payload.update({
        "client": CLIENT,
        "clientVersion": str(account.get("clientVersion") or DEFAULT_CLIENT_VERSION),
        "loginType": str(account.get("loginType") or "PIN_JD_CLOUD"),
        "tenant": tenant,
        "erp": str(account.get("erp") or ""),
        "userId": user_id,
        "orgFullName": org,
        "language": "UNKNOWN",
        "sessionId": session_id,
        "gitRepository": "",
        "gitBranch": "",
        "projectName": workspace.rsplit("\\", 1)[-1],
        "osName": "Windows",
        "deviceId": device_id,
        "client_metadata": {
            "installation_id": device_id,
            "session_id": session_id,
            "thread_id": session_id,
            "turn_id": turn,
            "window_id": window_id,
            "window_number": 1,
            "context_window_id": context_window_id,
            "x-codex-installation-id": device_id,
            "x-codex-window-id": window_id,
            "x-codex-turn-metadata": turn_meta,
            "request_kind": "turn",
            "thread_source": "user",
        },
        "conversationId": session_id,
        "turnId": turn,
        "requestKind": "turn",
        "autoModel": False,
    })
    return payload


def build_upstream_body(body: dict, model_id: str, account: dict, session_id: str,
                        turn_id: str | None = None) -> dict:
    """复制 OpenAI Chat 请求并注入 JoyCode 桌面端的身份/会话元数据。"""
    payload = {k: v for k, v in (body or {}).items()
               if k not in ("stream", "stream_options")}
    payload["model"] = model_id
    payload["stream"] = True
    return apply_account_identity(payload, account, session_id, turn_id)


def classify_error(status: int, payload: dict | str | None) -> str:
    """错误分类：auth / gray / rate / risk / upstream。

    上游业务错误有顶层 ``{"code","message"}`` 与 SSE 帧
    ``{"error":{"code","message"}}`` 两种形态；业务码 429 / 消息「请稍后再试」
    都属于限流，不能当成普通 upstream。
    """
    text = json.dumps(payload, ensure_ascii=False) if isinstance(payload, dict) else str(payload or "")
    low = text.lower()
    if "ai_gray_access_denied" in low or "访问受限" in text:
        return "gray"
    err = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(err, dict):
        code = str(err.get("code") or err.get("type") or "")
    elif isinstance(payload, dict):
        code = str(payload.get("code") or "")
    else:
        code = ""
    hay = f"{low} {code.lower()}"
    if status == 429 or code == "429" or "请稍后再试" in text or "稍后重试" in text:
        return "rate"
    if status in (401, 403):
        if any(k in hay for k in ("too many", "rate limit", "频率", "1051")):
            return "rate"
        return "auth"
    if status >= 500:
        return "risk"
    if (any(k in hay for k in ("1051", "tpm", "速率过快", "rate limit", "too many"))
            or code in ("1060", "9003", "9033", "insufficient_quota", "credits_exhausted")):
        return "rate"
    return "upstream"


def parse_credits_payload(data: dict) -> dict | None:
    """解析 get_newpoint_ide → {used,total,remain,title,items}；无效返回 None。"""
    if not isinstance(data, dict) or data.get("code") not in (0, "0"):
        return None
    body = data.get("data")
    if not isinstance(body, dict):
        return None
    items = body.get("usageItems")
    if not isinstance(items, list):
        return None
    chosen = None
    for item in items:
        if not isinstance(item, dict):
            continue
        if item.get("id") == "seat-package" or item.get("title") == "套餐积分":
            chosen = item
            break
    if chosen is None and items and isinstance(items[0], dict):
        chosen = items[0]

    def _num(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    if chosen is not None:
        used, total, remain = _num(chosen.get("used")), _num(chosen.get("total")), _num(chosen.get("remain"))
        if remain is None and total is not None and used is not None:
            remain = max(0.0, total - used)
        return {
            "used": used, "total": total, "remain": remain,
            "title": str(chosen.get("title") or ""),
            "items": [it for it in items if isinstance(it, dict)],
        }
    return {"used": None, "total": None, "remain": None, "title": "", "items": []}


def _uuid() -> str:
    return uuid7()


def uuid7() -> str:
    """生成带当前毫秒时间戳前缀的 UUIDv7。

    2026-12-30 实测：上游灰度门已不再接受纯随机 UUIDv4 作 sessionId/turnId
    （同一账号同一请求会回 AI_GRAY_ACCESS_DENIED），而官方桌面端 Codex 内核
    使用 UUIDv7；改成 v7 后同一请求立即成功。不要退回 uuid.uuid4()。
    """
    b = bytearray(os.urandom(16))
    b[0:6] = int(time.time() * 1000).to_bytes(6, "big")
    b[6] = (b[6] & 0x0F) | 0x70
    b[8] = (b[8] & 0x3F) | 0x80
    return str(uuid.UUID(bytes=bytes(b)))


# ─────────────────────────── 同步/异步上游封装 ───────────────────────────

def fetch_catalog(account: dict) -> tuple[list[dict], str]:
    if not account.get("ptKey"):
        return [], "缺少 ptKey"
    url = gateway_url(account, "joycode_modelList")
    status, text = _http_json(url, "POST", {}, gateway_headers(account), 30)
    if status != 200:
        return [], f"joycode_modelList HTTP {status}: {text[:200]}"
    try:
        data = json.loads(text)
    except Exception:  # noqa: BLE001
        return [], f"joycode_modelList 非 JSON: {text[:120]}"
    try:
        models = parse_model_list(data)
    except Exception as e:  # noqa: BLE001
        return [], str(e)
    if not models:
        return [], "joycode_modelList 返回空模型目录"
    return models, ""


def fetch_identity(account: dict, timeout: float = 30.0) -> tuple[dict | None, str]:
    """调用 joycode_userInfo 校验凭据并取账号身份字段。

    只返回反代需要的白名单字段，**不把响应里的 ptKey/userTicket 带出去**。
    浏览器登录拿到 pt_key 后用它补 userId/tenant/orgFullName 等。
    """
    if not account.get("ptKey"):
        return None, "缺少 ptKey"
    url = gateway_url(account, "joycode_userInfo")
    status, text = _http_json(url, "POST", {}, gateway_headers(account), timeout)
    if status != 200:
        return None, f"joycode_userInfo HTTP {status}"
    try:
        data = json.loads(text)
    except Exception:  # noqa: BLE001
        return None, "joycode_userInfo 非 JSON"
    if not isinstance(data, dict) or data.get("code") not in (0, "0"):
        msg = data.get("msg") if isinstance(data, dict) else ""
        return None, f"joycode_userInfo 被拒绝: {str(msg or '')[:120]}"
    body = data.get("data")
    if not isinstance(body, dict):
        return None, "joycode_userInfo 响应缺少 data"
    fields = ("userId", "erp", "loginType", "tenant", "orgFullName",
              "realName", "userName", "colorBaseUrl", "masterBaseUrl",
              "jdCloudAccountId")
    return {k: str(body.get(k) or "") for k in fields}, ""


def parse_grant_response(data: object) -> tuple[bool, str]:
    """校验 points_grant 响应（与桌面端 Mjt 同口径：顶层/嵌套 code 均须为 0）。"""
    current = data
    for _ in range(2):
        if not isinstance(current, dict):
            return False, "points_grant 响应格式无效"
        if current.get("code") not in (0, "0"):
            msg = current.get("msg") or current.get("message") or ""
            return False, f"points_grant 业务失败: {str(msg)[:120]}"
        nested = current.get("data")
        if not isinstance(nested, dict) or "code" not in nested:
            return True, ""
        current = nested
    return False, "points_grant 响应格式无效"


def grant_points(account: dict, timeout: float = 15.0) -> tuple[bool, str]:
    """调用 points_grant 发放 JoyCode 免费团队套餐/积分。

    桌面端在登录后（以及每日首条消息时）自动调用；浏览器登录如果只做了
    userInfo 认证而不调用这里，新账号可能没有套餐、积分页显示为空。
    重复调用是安全的（上游按账号/自然日幂等处理），失败也不应阻断登录。
    """
    if not account.get("ptKey"):
        return False, "缺少 ptKey"
    url = gateway_url(account, "points_grant")
    status, text = _http_json(url, "POST", {}, gateway_headers(account), timeout)
    if status != 200:
        return False, f"points_grant HTTP {status}"
    try:
        data = json.loads(text)
    except Exception:  # noqa: BLE001
        return False, "points_grant 非 JSON"
    return parse_grant_response(data)


def fetch_credits(account: dict) -> tuple[dict | None, str]:
    if not account.get("ptKey"):
        return None, "缺少 ptKey"
    url = gateway_url(account, "get_newpoint_ide")
    status, text = _http_json(url, "POST", {}, gateway_headers(account), 30)
    if status != 200:
        return None, f"get_newpoint_ide HTTP {status}: {text[:200]}"
    try:
        data = json.loads(text)
    except Exception:  # noqa: BLE001
        return None, f"get_newpoint_ide 非 JSON: {text[:120]}"
    parsed = parse_credits_payload(data)
    if not parsed:
        return None, f"get_newpoint_ide 无效响应: {str(data.get('msg') or text)[:120]}"
    return parsed, ""


def fetch_balances(account: dict, timeout: float = 20.0):
    """账号页积分：返回 (credits, workCredits, err)。"""
    parsed, err = fetch_credits(account)
    if parsed is None:
        return None, None, err
    if parsed.get("remain") is None:
        return None, None, "积分响应里没有 remain"
    return float(parsed["remain"]), None, err


def usage_used(account: dict) -> tuple[float | None, str]:
    """配额采集：套餐积分累计已用（used）。"""
    parsed, err = fetch_credits(account)
    if parsed is None:
        return None, err
    if parsed.get("used") is None:
        return None, "积分响应里没有 used"
    return float(parsed["used"]), ""


class UpstreamError(RuntimeError):
    def __init__(self, message: str, kind: str = "upstream", code=None, status=None):
        super().__init__(message)
        self.kind = kind
        self.code = code
        self.status = status


class JoyCodeProvider(Provider):
    name = "joycode"
    PREFIX = PREFIX

    def __init__(self, cfg: dict):
        self.cfg = cfg or {}
        self.accounts = list(self.cfg.get("accounts") or [])
        self.timeout = float(self.cfg.get("timeout", 600.0))
        self.switch_every = max(1, int(self.cfg.get("switchEvery", 5)))
        self.retry_attempts = max(1, int(self.cfg.get(
            "retryAttempts", DEFAULT_RETRY_ATTEMPTS)))
        self.retry_delay = max(0.0, float(self.cfg.get(
            "retryDelay", DEFAULT_RETRY_DELAY)))
        self.rate_retry_attempts = max(1, int(self.cfg.get(
            "rateRetryAttempts", DEFAULT_RATE_RETRY_ATTEMPTS)))
        self.rate_retry_delay = max(0.0, float(self.cfg.get(
            "rateRetryDelay", DEFAULT_RATE_RETRY_DELAY)))
        self.gray_retry_attempts = max(1, int(self.cfg.get(
            "grayRetryAttempts", DEFAULT_GRAY_RETRY_ATTEMPTS)))
        self.gray_retry_delay = max(0.0, float(self.cfg.get(
            "grayRetryDelay", DEFAULT_GRAY_RETRY_DELAY)))
        self.gray_cooldown = max(0.0, float(self.cfg.get(
            "grayCooldown", DEFAULT_GRAY_COOLDOWN)))
        self.default_model = str(self.cfg.get("defaultModel") or "").strip()
        self._req_count = 0
        self._gray_until: dict[str, float] = {}
        self._client: httpx.AsyncClient | None = None
        self._health = AccountHealth()
        cached, saved_at = load_models_cache()
        self._models = cached
        self._models_at = saved_at if cached else 0.0
        self._models_lock = asyncio.Lock()
        self._sessions: dict[str, dict] = {}
        self._sessions_lock = threading.Lock()

    # ---------- 账号 ----------
    def _load_accounts(self) -> list:
        try:
            with open(self._config_path(), encoding="utf-8") as f:
                seg = (json.load(f).get("providers") or {}).get("joycode") or {}
            fresh = seg.get("accounts") or []
            if fresh:
                self.accounts = [a for a in fresh if isinstance(a, dict)]
        except Exception:  # noqa: BLE001
            pass
        for a in self.accounts:
            self._health.observe_token(a.get("uid"), a.get("ptKey"))
        return self.accounts

    @staticmethod
    def _config_path() -> str:
        try:
            import app_paths as _ap
            return _ap.CONFIG_PATH
        except Exception:  # noqa: BLE001
            return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                "config.json")

    def _pick_account(self, model: str = "", exclude_uid: str | None = None) -> dict:
        accs = [a for a in self._load_accounts()
                if a.get("enabled", True) is not False
                and not self._health.is_invalid(a.get("uid"))
                and a.get("ptKey")]
        if not accs:
            accs = [a for a in self._load_accounts()
                    if a.get("enabled", True) is not False and a.get("ptKey")]
        if not accs:
            return {}
        now = time.time()
        fresh = [a for a in accs
                 if self._gray_until.get(str(a.get("uid") or ""), 0.0) <= now]
        pool = fresh or accs
        if exclude_uid:
            others = [a for a in pool
                      if str(a.get("uid") or "") != str(exclude_uid)]
            if not others:
                others = [a for a in accs
                          if str(a.get("uid") or "") != str(exclude_uid)]
            if others:
                pool = others
        self._req_count += 1
        return pool[(self._req_count - 1) // self.switch_every % len(pool)]

    def _mark_gray(self, account: dict) -> None:
        uid = str(account.get("uid") or account.get("userId") or "")
        if uid and self.gray_cooldown > 0:
            self._gray_until[uid] = time.time() + self.gray_cooldown

    def get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(self.timeout, connect=30.0),
                follow_redirects=False,
                limits=httpx.Limits(max_connections=8, max_keepalive_connections=4))
        return self._client

    async def close(self):
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def clear_account_runtime(self, uid=None) -> int:
        return self._health.clear_invalid(uid)

    # ---------- 模型 ----------
    def list_models(self) -> list[dict]:
        out, seen = [], set()
        for m in self._models:
            mid = PREFIX + str(m.get("model_id") or "")
            if mid == PREFIX or mid in seen:
                continue
            seen.add(mid)
            out.append({"id": mid, "object": "model", "created": 0,
                        "owned_by": "joycode"})
        return out

    def normalize_model(self, model: str) -> str:
        raw = str(model or "").strip()
        if raw.lower().startswith(PREFIX):
            raw = raw[len(PREFIX):]
        elif raw.lower().startswith("joycode-"):
            raw = raw[len("joycode-"):]
        low = raw.lower()
        for m in self._models:
            if str(m.get("model_id") or "").lower() == low:
                return str(m["model_id"])
        if self._models and raw:
            return ""
        return raw

    def _model_info(self, model: str) -> dict | None:
        mid = self.normalize_model(model)
        for m in self._models:
            if str(m.get("model_id")) == mid:
                return m
        return None

    def _fetch_catalog_sync(self, account: dict) -> tuple[list[dict], str]:
        return fetch_catalog(account)

    async def sync_models(self, force: bool = False) -> bool:
        async with self._models_lock:
            if not force and self._models_at and time.time() - self._models_at < CATALOG_TTL:
                return True
            account = self._pick_account()
            if not account:
                return False
            models, err = await asyncio.to_thread(self._fetch_catalog_sync, account)
            if err:
                logger.warning("joycode 模型目录同步失败（保留现有目录）: %s", err[:200])
                return False
            self._models = models
            self._models_at = time.time()
            save_models_cache(self._models, self._models_at)
            return True

    # ---------- 会话 / 请求头 ----------
    def _session(self, account: dict) -> tuple[str, str]:
        uid = str(account.get("uid") or account.get("userId") or "default")
        now = time.time()
        with self._sessions_lock:
            state = self._sessions.get(uid)
            if not state or now - state["at"] >= SESSION_TTL:
                state = {"sid": _uuid(), "at": now}
                self._sessions[uid] = state
            return state["sid"], _uuid()

    def _headers(self, account: dict) -> dict:
        return gateway_headers(account, {"x-ms-client-request-id": _uuid()})

    # ---------- 上游流 ----------
    async def _open_upstream(self, payload: dict, account: dict):
        client = self.get_client()
        try:
            req = client.build_request("POST", gateway_url(account, "chat_completions"),
                                       json=payload, headers=self._headers(account))
            resp = await client.send(req, stream=True)
        except Exception as e:  # noqa: BLE001
            raise UpstreamError(describe_net_exc(e, "joycode 连接上游"), kind="upstream") from e
        ctype = (resp.headers.get("content-type") or "").lower()
        if resp.status_code != 200:
            raw = (await resp.aread()).decode("utf-8", "replace")
            await resp.aclose()
            kind = classify_error(resp.status_code, raw)
            if kind == "auth":
                self._health.mark_invalid(account.get("uid"),
                                          reason=f"joycode auth HTTP {resp.status_code}")
            raise UpstreamError(f"HTTP {resp.status_code}: {raw[:300]}",
                                kind=kind, status=resp.status_code)
        if "application/json" in ctype:
            raw = (await resp.aread()).decode("utf-8", "replace")
            await resp.aclose()
            try:
                data = json.loads(raw)
            except Exception:  # noqa: BLE001
                data = {}
            if isinstance(data, dict) and data.get("error"):
                err = data.get("error")
                code = err.get("code") if isinstance(err, dict) else None
                msg = (err.get("message") if isinstance(err, dict) else str(err)) or raw[:200]
                kind = classify_error(200, data)
                if kind == "auth":
                    self._health.mark_invalid(account.get("uid"),
                                              reason=f"joycode token invalid: {code}")
                raise UpstreamError(f"{code or 'error'}: {msg}", kind=kind, code=code, status=200)
            raise UpstreamError(f"上游返回 JSON 而非 SSE: {raw[:200]}", status=200)
        return resp

    async def _iter_sse(self, resp):
        data_lines: list[str] = []
        async for line in resp.aiter_lines():
            raw = str(line or "").rstrip("\r")
            if raw == "":
                if data_lines:
                    for ch in self._dispatch_sse("\n".join(data_lines)):
                        yield ch
                    data_lines = []
                continue
            if raw.startswith(":"):
                continue
            if raw.startswith("event:"):
                continue
            if raw.startswith("data:"):
                data_lines.append(raw[5:].strip())
            else:
                # 2026-12 实测：灰色拒绝/部分错误会以 content-type text/event-stream
                # 但**不带 data: 前缀**的裸 JSON 行返回；按 data 处理才能抛出错误。
                data_lines.append(raw.strip())
        if data_lines:
            for ch in self._dispatch_sse("\n".join(data_lines)):
                yield ch

    def _dispatch_sse(self, data: str) -> list[dict]:
        data = (data or "").strip()
        if not data:
            return []
        if data == "[DONE]":
            return []
        while data.startswith("data:"):
            data = data[5:].strip()
        try:
            obj = json.loads(data)
        except Exception:  # noqa: BLE001
            raise UpstreamError(f"无法解析上游 SSE data: {data[:160]}", kind="upstream")
        if not isinstance(obj, dict):
            return []
        err = obj.get("error")
        if isinstance(err, dict):
            kind = classify_error(200, obj)
            msg = err.get("message") or json.dumps(err, ensure_ascii=False)[:200]
            raise UpstreamError(f"{err.get('code') or err.get('type') or 'error'}: {msg}",
                                kind=kind, code=err.get("code"))
        if "choices" in obj:
            return [obj]
        return []

    async def _iter_upstream(self, payload: dict, account: dict):
        """发请求并解析 SSE；在未向客户端吐出任何 chunk 前自动重试。

        三类错误各有独立预算，退避逐次翻倍（换新 turnId、保留同一 sessionId）：
        - 「模型服务调用失败」等瞬时错误：retryAttempts / retryDelay（默认 5 次、1s 起）；
        - 上游限流（429 / 「请稍后再试」）：rateRetryAttempts / rateRetryDelay
          （默认 5 次、5s 起，覆盖实测 30~40s 的限流窗口）；
        - AI_GRAY_ACCESS_DENIED 灰拒：grayRetryAttempts / grayRetryDelay
          （默认 3 次、5s 起）。先给当前账号打 grayCooldown（默认 600s）冷却，
          重试时优先换另一个账号并重建身份/会话元数据；没有其它账号才换 turnId
          重试同号。灰拒常是账号未开通模型权限，换号比原号硬重试更有效。
        一旦已经向客户端吐出过任何 chunk 就不再重试，避免半截流重复输出。
        """
        current = payload
        transient_left = self.retry_attempts - 1
        transient_no = 0
        rate_left = self.rate_retry_attempts - 1
        rate_no = 0
        gray_left = self.gray_retry_attempts - 1
        gray_no = 0
        while True:
            resp = None
            emitted = False
            try:
                resp = await self._open_upstream(current, account)
                async for chunk in self._iter_sse(resp):
                    emitted = True
                    yield chunk
                return
            except UpstreamError as e:
                if emitted:
                    raise
                next_account = None
                if is_gray_denied_error(e):
                    self._mark_gray(account)
                if is_rate_limit_error(e) and rate_left > 0:
                    label = "限流"
                    delay = backoff_delay(self.rate_retry_delay, rate_no)
                    rate_left -= 1
                    rate_no += 1
                    total, used = self.rate_retry_attempts, rate_no
                elif is_gray_denied_error(e) and gray_left > 0:
                    label = "灰拒"
                    delay = backoff_delay(self.gray_retry_delay, gray_no)
                    gray_left -= 1
                    gray_no += 1
                    total, used = self.gray_retry_attempts, gray_no
                    next_account = self._pick_account(
                        exclude_uid=account.get("uid"))
                elif is_transient_error(e) and transient_left > 0:
                    label = "瞬时错误"
                    delay = backoff_delay(self.retry_delay, transient_no)
                    transient_left -= 1
                    transient_no += 1
                    total, used = self.retry_attempts, transient_no
                else:
                    raise
                switched = bool(next_account) and str(
                    next_account.get("uid") or "") != str(account.get("uid") or "")
                logger.warning(
                    "joycode 上游%s，%.1f 秒后重试 %d/%d（%s）: %s",
                    label, delay, used, total - 1,
                    f"换号 → {next_account.get('name') or next_account.get('uid')}"
                    if switched else "换 turnId", e)
                if delay:
                    await asyncio.sleep(delay)
                if switched:
                    account = next_account
                    sid, tid = self._session(account)
                    current = apply_account_identity(
                        dict(current), account, sid, tid)
                else:
                    current = rotate_turn(current)
            finally:
                if resp is not None:
                    try:
                        await resp.aclose()
                    except Exception:  # noqa: BLE001
                        pass

    # ---------- 请求准备 ----------
    async def _prepare(self, body: dict) -> tuple[dict, dict, dict]:
        model = str(body.get("model") or "").strip()
        if not self._models:
            try:
                await self.sync_models(force=False)
            except Exception as e:  # noqa: BLE001
                logger.warning("joycode 目录同步异常: %s", e)
        if not model:
            if self._models:
                model = PREFIX + str(self._models[0].get("model_id"))
            elif self.default_model:
                model = PREFIX + self.default_model
            else:
                raise RuntimeError("joycode 模型目录为空（请检查账号/网络后刷新模型）")
        model_id = self.normalize_model(model)
        info = self._model_info(model_id) if model_id else None
        if not model_id or info is None:
            raise RuntimeError(
                f"joycode 未知模型 {model!r}（当前可用: "
                f"{', '.join(PREFIX + str(m.get('model_id')) for m in self._models) or '目录为空'}）")
        account = self._pick_account(model_id)
        if not account:
            raise RuntimeError(
                "joycode 通道没有可用账号（请先在账号管理页通过浏览器登录添加 JoyCode 账号，"
                "或运行 scripts/login_joycode.py）")
        sid, tid = self._session(account)
        payload = build_upstream_body(body, model_id, account, sid, tid)
        return payload, account, info

    # ---------- 对外输出 ----------
    async def chat(self, body: dict) -> dict:
        payload, account, info = await self._prepare(body)
        content_parts, reasoning_parts = [], []
        tool_map: dict[int, dict] = {}
        usage = None
        finish = None
        async for obj in self._iter_upstream(payload, account):
            if obj.get("usage"):
                usage = obj.get("usage")
            choices = obj.get("choices") or []
            if not choices:
                continue
            choice = choices[0] if isinstance(choices[0], dict) else {}
            delta = choice.get("delta") or {}
            if isinstance(delta.get("content"), str):
                content_parts.append(delta["content"])
            if isinstance(delta.get("reasoning_content"), str):
                reasoning_parts.append(delta["reasoning_content"])
            for tc in delta.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                idx = int(tc.get("index") or 0)
                entry = tool_map.setdefault(idx, {"id": "", "type": "function",
                                                  "function": {"name": "", "arguments": ""}})
                if tc.get("id"):
                    entry["id"] = tc["id"]
                if tc.get("type"):
                    entry["type"] = tc["type"]
                fn = tc.get("function") or {}
                if fn.get("name"):
                    entry["function"]["name"] += fn["name"]
                if fn.get("arguments"):
                    entry["function"]["arguments"] += fn["arguments"]
            if choice.get("finish_reason"):
                finish = choice["finish_reason"]
        content = "".join(content_parts)
        reasoning = "".join(reasoning_parts)
        calls = [tool_map[i] for i in sorted(tool_map)] or None
        message: dict = {"role": "assistant", "content": content}
        if reasoning:
            message["reasoning_content"] = reasoning
        if calls:
            message["tool_calls"] = calls
        usage_n = normalize_usage(usage) or {
            "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        self._health.mark_ok(account.get("uid"))
        return {
            "id": make_chunk_id("joycode"),
            "object": "chat.completion",
            "created": int(time.time()),
            "model": body.get("model") or (PREFIX + str(info.get("model_id"))),
            "choices": [{"index": 0, "message": message,
                         "finish_reason": finish or ("tool_calls" if calls else "stop")}],
            "usage": usage_n,
        }

    async def stream(self, body: dict):
        payload, account, info = await self._prepare(body)
        cid = make_chunk_id("joycode")
        created = int(time.time())
        shown = body.get("model") or (PREFIX + str(info.get("model_id")))
        role_sent = False
        saw_tool = False
        finish = None
        usage = None
        yielded_any = False

        def chunk(delta: dict, finish_reason=None) -> dict:
            nonlocal role_sent
            d = dict(delta)
            if not role_sent:
                d = {"role": "assistant", **d}
                role_sent = True
            return {"id": cid, "object": "chat.completion.chunk",
                    "created": created, "model": shown,
                    "choices": [{"index": 0, "delta": d,
                                 "finish_reason": finish_reason}]}

        async for obj in self._iter_upstream(payload, account):
            if obj.get("usage"):
                usage = obj.get("usage")
            choices = obj.get("choices") or []
            if not choices:
                continue
            choice = choices[0] if isinstance(choices[0], dict) else {}
            delta = choice.get("delta") or {}
            out: dict = {}
            if isinstance(delta.get("content"), str) and delta["content"]:
                out["content"] = delta["content"]
            if isinstance(delta.get("reasoning_content"), str) and delta["reasoning_content"]:
                out["reasoning_content"] = delta["reasoning_content"]
            if delta.get("tool_calls"):
                out["tool_calls"] = delta["tool_calls"]
                saw_tool = True
            if out:
                yield chunk(out)
                yielded_any = True
            if choice.get("finish_reason"):
                finish = choice["finish_reason"]
        self._health.mark_ok(account.get("uid"))
        if not yielded_any:
            yield chunk({"content": ""}, finish_reason="stop")
        else:
            yield chunk({}, finish_reason=finish or ("tool_calls" if saw_tool else "stop"))
        if wants_usage_in_stream(body):
            yield make_usage_chunk(cid, created, shown,
                                   normalize_usage(usage) or {
                                       "prompt_tokens": 0, "completion_tokens": 0,
                                       "total_tokens": 0})
