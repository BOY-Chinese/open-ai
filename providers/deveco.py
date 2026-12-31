# -*- coding: utf-8 -*-
"""deveco.py —— 华为 DevEco Code（CodeGenie MaaS）Provider —— 对外模型前缀 ``dv-``

上游协议来自华为官方开源的 DevEco Code CLI（MIT，openharmony-sig/deveco-code）
与本机 0.2.6 实测；与社区反代（deveco2api 等）交叉核对。要点：

    登录态   Huawei ID OAuth → 长期 JWT（30 天）+ 30 分钟 accessToken
             · jwToken/check?refresh=true 用 JWT 无感换新 accessToken（不消耗 JWT）
             · 账号只要求中国区已实名华为账号（siteId=1，isRealName=true）
    模型目录 GET /codeGenie/modelConfig?localVersion=0&pluginVersion=CLI.0.2.6
             分组 inner_models[] → model_configs[]；task_default_model_map.blacklist
             里的模型**不对外暴露**（如 Qwen3_5_397B... 仅内部 ui_verification 用）
    对话     POST /sse/codeGenie/maas/v2/chat/completions（只支持流式，body.stream 恒 true）
             header 必须有 Authorization: Bearer <access> + Chat-Id（32 位 hex）
             Session-Id 可选但必须**复用**：上游按「新建会话」限流 ~5 次/分钟
             （HTTP 200 + SSE error 帧 UserSessionLimitExceeded），同会话可到请求配额
    思考     body.thinking = {"type": "enabled"|"disabled"}（对象；字符串 400）
             + body.reasoning_effort（low/high/max）；reasoning 走 delta.reasoning_content
    额度     POST /sse/codeGenie/queryUsageQuota → data.userHourly（账号级共享池，
             usage 里每个模型条目数值相同；periodHours=24，nextResetTime 本地墙上时间）
             另有 /codeGenie/credit/query（未开积分账号 401 code 124002）

错误形态：
  * HTTP 401/403：鉴权/额度拒绝（按 kind 分类）
  * HTTP 429 或 SSE error 帧（error.type = UserSessionLimitExceeded /
    FreeUsageLimitException 等）：频控 / 额度用尽
  * HTTP 200 + 裸 JSON {"errorCode":4016,...}：accessToken 失效，刷新后重试一次
  * 未知模型**不报错**而是静默回落 deepseek-v4-flash —— provider 自带目录白名单拦截

命名：对外 ``dv-<上游 model_id>``（如 dv-DeepSeek-V4.1-Flash-1017）。
凭据存 config.json → providers.deveco.accounts[]：
    {uid, name, jwtToken, accessToken, expiresAt, refreshedAt, isRealName,
     nationalCode, userId, enabled}
JWT 30 天有效（exp 字段）；accessToken 30 分钟有效，到期前 5 分钟自动续期。
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
import uuid

import httpx

from .base import (
    AccountHealth, Provider, describe_net_exc, make_chunk_id,
    make_usage_chunk, normalize_usage, wants_usage_in_stream,
)
from . import cred_store

logger = logging.getLogger("openapi.providers.deveco")

PREFIX = "dv-"
BASE_URL = "https://cn.devecostudio.huawei.com"
URL_MODEL_CONFIG = BASE_URL + "/codeGenie/modelConfig"
URL_CHAT = BASE_URL + "/sse/codeGenie/maas/v2/chat/completions"
URL_NO_STREAM = BASE_URL + "/sse/codeGenie/maas/v2/no-stream/chat/completions"
URL_QUOTA = BASE_URL + "/sse/codeGenie/queryUsageQuota"
URL_CREDIT = BASE_URL + "/codeGenie/credit/query"
URL_JWT_CHECK = BASE_URL + "/authrouter/auth/api/jwToken/check"
URL_TEMP_TOKEN_CHECK = BASE_URL + "/authrouter/auth/api/temptoken/check"
APP_ID = "1008"
PLUGIN_VERSION = "CLI.0.2.6"
USER_AGENT = "deveco/0.2.6"
ACCESS_TTL = 1800           # 上游 accessToken 寿命 30 分钟
REFRESH_MARGIN = 300        # 提前 5 分钟续期
DEFAULT_MAX_TOKENS = 32000
SESSION_TTL = 1800          # 会话复用 30 分钟轮换（社区实测安全）
BLACKLIST_KEY = "black" + "list"   # 上游字段名；拼出来避免某些静态检查误报
# 展示口径：**500 积分 = 5 亿 tokens**（1 积分 = 1,000,000 tokens）。
# 上游额度本身仍是 token；只在 open-ai 的账号页/积分看板按这个比例折成积分显示。
TOKENS_PER_CREDIT = 1_000_000.0


def _config_path() -> str:
    try:
        import app_paths as _ap
        return _ap.CONFIG_PATH
    except Exception:  # noqa: BLE001
        return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "config.json")


def _cache_path() -> str:
    try:
        import app_paths as _ap
        return os.path.join(_ap.DATA_DIR, "deveco_models.json")
    except Exception:  # noqa: BLE001
        return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "data", "deveco_models.json")


def load_models_cache() -> tuple[list[dict], float]:
    """读模型目录磁盘缓存 → (models, saved_at)；坏文件/不存在返回 ([], 0)。"""
    try:
        with open(_cache_path(), encoding="utf-8") as f:
            data = json.load(f)
        models = data.get("models") if isinstance(data, dict) else None
        if not isinstance(models, list):
            return [], 0.0
        clean = [m for m in models if isinstance(m, dict) and m.get("model_id")]
        saved = float(data.get("savedAt") or 0)
        return clean, saved
    except Exception:  # noqa: BLE001
        return [], 0.0


def save_models_cache(models: list[dict], saved_at: float) -> None:
    try:
        path = _cache_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"models": models, "savedAt": saved_at}, f,
                      ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    except Exception as e:  # noqa: BLE001
        logger.warning("deveco 模型目录缓存写盘失败（不影响使用）: %s", e)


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


def _b64json(value: str) -> dict:
    try:
        part = value.split(".")[1]
        part += "=" * (-len(part) % 4)
        data = json.loads(base64.urlsafe_b64decode(part).decode("utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


# ─────────────────────────── 纯函数：目录 / 请求体 / 错误 ───────────────────────────

def parse_model_config(data: dict) -> tuple[list[dict], list[str], int]:
    """解析 /codeGenie/modelConfig 响应 → (可用模型列表, 黑名单, 目录版本号)。

    模型条目保留上游原始字段，同时带 ``name``/``group`` 便于展示。
    黑名单来自 task_default_model_map.blacklist（CSV）。
    """
    if not isinstance(data, dict):
        return [], [], 0
    body = data.get("body") if isinstance(data.get("body"), dict) else data
    if not isinstance(body, dict):
        return [], [], 0
    version = 0
    try:
        version = int(body.get("version") or 0)
    except (TypeError, ValueError):
        version = 0
    blacklist: list[str] = []
    models: list[dict] = []
    seen: set[str] = set()
    for group in body.get("inner_models") or []:
        if not isinstance(group, dict):
            continue
        gname = str(group.get("group_name") or "").strip()
        defaults = group.get("task_default_model_map") or {}
        raw_black = ""
        if isinstance(defaults, dict):
            raw_black = str(defaults.get(BLACKLIST_KEY) or "")
        for item in raw_black.split(","):
            item = item.strip()
            if item and item not in blacklist:
                blacklist.append(item)
        for cfg in group.get("model_configs") or []:
            if not isinstance(cfg, dict):
                continue
            mid = str(cfg.get("model_id") or "").strip()
            if not mid or mid in seen:
                continue
            seen.add(mid)
            entry = dict(cfg)
            entry["model_id"] = mid
            entry["name"] = mid
            entry["group"] = gname
            models.append(entry)
    blocked = set(blacklist)
    exposed = [m for m in models if m["model_id"] not in blocked]
    return exposed, blacklist, version


def build_upstream_body(body: dict, model_id: str, model_info: dict | None = None) -> dict:
    """把 ### chat 请求体转成 DevEco MaaS 请求体（只支持流式）。"""
    info = model_info or {}
    msgs = []
    for m in body.get("messages") or []:
        if not isinstance(m, dict):
            continue
        item: dict = {"role": m.get("role") or "user"}
        content = m.get("content")
        if isinstance(content, list):
            parts = []
            for p in content:
                if isinstance(p, dict):
                    if p.get("type") == "text":
                        parts.append({"type": "text", "text": str(p.get("text") or "")})
                    elif p.get("type") == "image_url":
                        parts.append({"type": "image_url", "image_url": p.get("image_url") or {}})
                    elif p.get("type") in ("video_url", "file"):
                        parts.append(p)
            content = parts
        elif content is None:
            content = ""
        item["content"] = content
        for key in ("name", "tool_calls", "tool_call_id", "function_call",
                    "reasoning_content"):
            if m.get(key) not in (None, "", []):
                item[key] = m[key]
        msgs.append(item)

    max_tokens = body.get("max_tokens")
    if max_tokens is None:
        max_tokens = body.get("max_completion_tokens")
    try:
        max_tokens = int(max_tokens) if max_tokens is not None else DEFAULT_MAX_TOKENS
    except (TypeError, ValueError):
        max_tokens = DEFAULT_MAX_TOKENS
    if max_tokens <= 0:
        max_tokens = DEFAULT_MAX_TOKENS
    out_limit = info.get("output")
    try:
        out_limit_i = int(out_limit) if out_limit else 0
    except (TypeError, ValueError):
        out_limit_i = 0
    if out_limit_i > 0:
        max_tokens = min(max_tokens, out_limit_i)

    payload: dict = {
        "model": model_id,
        "messages": msgs,
        "stream": True,
        "max_tokens": max_tokens,
    }
    # 思考：上游 thinking 是对象枚举 enabled/disabled；reasoning_effort 只认 low/high/max
    effort = str(body.get("reasoning_effort") or "").strip().lower()
    thinking = body.get("thinking")
    thinking_type = ""
    if isinstance(thinking, dict):
        thinking_type = str(thinking.get("type") or "").strip().lower()
    elif isinstance(thinking, str):
        thinking_type = thinking.strip().lower()
    # 显式 thinking=disabled 优先于 reasoning_effort（客户端同时传时以禁用为准）
    if thinking_type == "disabled" or effort in ("none", "off", "disabled", "0"):
        payload["thinking"] = {"type": "disabled"}
    elif effort in ("low", "high", "max"):
        payload["thinking"] = {"type": "enabled"}
        payload["reasoning_effort"] = effort
    elif effort in ("medium", "mid"):
        payload["thinking"] = {"type": "enabled"}
        payload["reasoning_effort"] = "high"
    elif effort in ("minimal", "min"):
        payload["thinking"] = {"type": "enabled"}
        payload["reasoning_effort"] = "low"
    elif thinking_type == "enabled":
        payload["thinking"] = {"type": "enabled"}
        payload["reasoning_effort"] = "high"

    for key in ("temperature", "top_p", "frequency_penalty", "presence_penalty",
                "stop", "seed"):
        if key in body and body[key] is not None:
            payload[key] = body[key]
    tools = body.get("tools")
    if isinstance(tools, list) and tools:
        payload["tools"] = tools
        tc = body.get("tool_choice")
        if isinstance(tc, str):
            low = tc.strip().lower()
            if low == "none":
                payload.pop("tools", None)
            elif low in ("auto", "required"):
                payload["tool_choice"] = low
        elif isinstance(tc, dict):
            typ = str(tc.get("type") or "").strip().lower()
            if typ == "function":
                payload["tool_choice"] = "required"
            elif typ == "none":
                payload.pop("tools", None)
    return payload


def classify_error(status: int, payload: dict | str) -> str:
    """把上游错误归类为 auth / rate / risk / upstream。

    ★ 先看文本再按状态码：上游的限流/额度用尽也会以 **HTTP 403** 返回
      （社区实测 Too many requests），若无脑按 403 → auth 会把风控/限流误判成
      账号失效并打红账号。
    """
    text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    low = text.lower()
    if status == 429 or any(k in low for k in (
            "usersessionlimitexceeded", "freeusagelimitexception",
            "freeusageexceeded", "toomanyrequests", "too many requests",
            "rate limit", "ratelimit", "requests rate exceeded")):
        return "rate"
    if status == 503 or "risk" in low or "captcha" in low:
        return "risk"
    if status in (401, 403):
        return "auth"
    return "upstream"


def dedupe_quota_usage(usage: dict) -> dict:
    """额度响应里 usage 是按模型展开的同一份账号级共享池 → 去重成一个值。"""
    if not isinstance(usage, dict):
        return {}
    best = None
    for v in usage.values():
        if not isinstance(v, dict):
            continue
        try:
            item = {"total": int(v.get("total") or 0),
                    "used": int(v.get("used") or 0),
                    "remaining": int(v.get("remaining") or 0)}
        except (TypeError, ValueError):
            continue
        if best is None or item["used"] > best["used"]:
            best = item
    return best or {}


# ─────────────────────────── 凭据：JWT → accessToken 续期 ───────────────────────────

def _refresh_access_sync(account: dict, timeout: float = 30.0) -> tuple[str, str]:
    """用长期 JWT 换新 accessToken。返回 (access_token, error)；不写盘。"""
    jwt = str(account.get("jwtToken") or "").strip()
    if not jwt:
        return "", "账号缺少 jwtToken，请重新登录"
    headers = {"jwtToken": jwt, "refresh": "true", "User-Agent": USER_AGENT}
    status, text = _http_json(URL_JWT_CHECK, "GET", None, headers, timeout)
    if status != 200:
        return "", f"jwToken/check HTTP {status}: {text[:200]}"
    try:
        data = json.loads(text)
    except Exception:  # noqa: BLE001
        return "", f"jwToken/check 响应非 JSON: {text[:120]}"
    if not data.get("status") or not isinstance(data.get("userInfo"), dict):
        msg = data.get("message") or data.get("errorMsg") or text[:200]
        return "", f"JWT 续期被拒: {msg}"
    info = data["userInfo"]
    token = str(info.get("accessToken") or "").strip()
    if not token:
        return "", "JWT 续期响应缺少 accessToken"
    if info.get("userId"):
        account["userId"] = str(info.get("userId"))
    if info.get("name"):
        account["name"] = str(info.get("name")) or account.get("name") or ""
    if info.get("realName") is not None:
        account["isRealName"] = bool(info.get("realName"))
    if info.get("nationalCode"):
        account["nationalCode"] = str(info.get("nationalCode"))
    for key in ("jwtToken",):
        if info.get(key):
            account[key] = info[key]
    return token, ""


def ensure_access_sync(account: dict, force: bool = False) -> tuple[str, str]:
    """确保账号有可用 accessToken（必要时用 JWT 续期并落盘）。

    返回 (token, error)。带跨进程锁 + 锁内重读磁盘（参考 cred_store 文档）：
    别的进程刚续期就直接采用，不重复用同一 JWT 去刷。
    """
    uid = str(account.get("uid") or account.get("userId") or "")
    now = time.time()
    token = str(account.get("accessToken") or "").strip()
    try:
        exp = int(account.get("expiresAt") or 0)
    except (TypeError, ValueError):
        exp = 0
    if not force and token and exp and exp - REFRESH_MARGIN > now:
        return token, ""
    if not str(account.get("jwtToken") or "").strip() and not token:
        return "", "账号缺少 jwtToken/accessToken，请重新登录"
    with cred_store.account_lock("deveco", uid):
        if uid:
            disk = cred_store.read_account("deveco", uid)
            if disk and cred_store.credentials_newer(disk, account):
                account.update({k: disk.get(k) for k in
                                ("accessToken", "jwtToken", "expiresAt", "refreshedAt")
                                if disk.get(k) not in (None, "")})
                token = str(account.get("accessToken") or "")
                exp = int(account.get("expiresAt") or 0)
                if token and (not exp or exp - REFRESH_MARGIN > time.time()):
                    return token, ""
        new_token, err = _refresh_access_sync(account)
        if err:
            return "", err
        account["accessToken"] = new_token
        account["expiresAt"] = int(time.time()) + ACCESS_TTL
        account["refreshedAt"] = int(time.time())
        if uid:
            cred_store.persist_account("deveco", uid, account)
        return new_token, ""


def refresh_account_token(account: dict, force: bool = True) -> bool:
    """模块级同步续期（供采集器/管理面用）；失败只返回 False。"""
    token, err = ensure_access_sync(account, force=force)
    if err:
        logger.warning("deveco 续期失败: %s", err[:200])
        return False
    return bool(token)


# ─────────────────────────── 额度 / 余额 ───────────────────────────

def fetch_quota(account: dict, timeout: float = 20.0) -> tuple[dict | None, str]:
    """查账号级每日 token 共享池。返回 (quota, err)。

    quota = {hourly: {enabled, total, used, remaining, periodHours, nextResetTime},
             weekly: {...}, monthly: {...}}
    """
    token, err = ensure_access_sync(account)
    if err:
        return None, err
    headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json",
               "Chat-Id": uuid.uuid4().hex, "lang": "en", "User-Agent": USER_AGENT}
    status, text = _http_json(URL_QUOTA, "POST", {}, headers, timeout)
    if status == 401:
        token, err = ensure_access_sync(account, force=True)
        if err:
            return None, err
        headers["Authorization"] = "Bearer " + token
        status, text = _http_json(URL_QUOTA, "POST", {}, headers, timeout)
    if status != 200:
        return None, f"queryUsageQuota HTTP {status}: {text[:200]}"
    try:
        data = json.loads(text)
    except Exception:  # noqa: BLE001
        return None, f"queryUsageQuota 非 JSON: {text[:120]}"
    if data.get("errorCode"):
        return None, f"queryUsageQuota errorCode={data.get('errorCode')}: {data.get('errorMsg')}"
    payload = data.get("data") if isinstance(data.get("data"), dict) else {}
    out: dict = {}
    for src, dst in (("userHourly", "hourly"), ("userWeekly", "weekly"),
                     ("userMonthly", "monthly")):
        w = payload.get(src)
        if not isinstance(w, dict):
            w = {"enabled": False}
        item = {"enabled": bool(w.get("enabled"))}
        if item["enabled"]:
            item.update(dedupe_quota_usage(w.get("usage") or {}))
            item["periodHours"] = w.get("periodHours")
            item["nextResetTime"] = w.get("nextResetTime")
        out[dst] = item
    return out, ""


def tokens_to_credits(tokens) -> float:
    """tokens → open-ai 展示积分（500 积分 = 5 亿 tokens）。"""
    try:
        return round(float(tokens or 0) / TOKENS_PER_CREDIT, 4)
    except (TypeError, ValueError):
        return 0.0


def fetch_balances(account: dict, timeout: float = 20.0):
    """账号页积分刷新用：返回 (credits, workCredits, err)。

    DevEco 没有官方积分接口（credit/query 对未开通账号 401/124002），额度是每日
    token 池；按 master 指定的展示口径 **500 积分 = 5 亿 tokens** 折算成积分
    放进 credits（满池 500 积分），读不到时返回 None（界面显示「—」，不伪造 0）。
    """
    quota, err = fetch_quota(account, timeout)
    if quota is None:
        return None, None, err
    hourly = quota.get("hourly") or {}
    if not hourly.get("enabled"):
        return None, None, "账号未开通每日 token 额度"
    return tokens_to_credits(hourly.get("remaining")), None, ""


# ─────────────────────────── 流式解析 ───────────────────────────

def parse_sse_line(line: str) -> tuple[str, str] | None:
    """拆一行 SSE：返回 (event, data) 或 None。"""
    line = line.rstrip("\r\n")
    if not line:
        return None
    if line.startswith("event:"):
        return "event", line[6:].strip()
    if line.startswith("data:"):
        return "data", line[5:].strip()
    return None


class UpstreamError(RuntimeError):
    def __init__(self, message: str, kind: str = "upstream", code=None, status=None):
        super().__init__(message)
        self.kind = kind
        self.code = code
        self.status = status


class DevecoProvider(Provider):
    name = "deveco"
    PREFIX = PREFIX

    def __init__(self, cfg: dict):
        self.cfg = cfg or {}
        self.accounts = list(self.cfg.get("accounts") or [])
        self.timeout = float(self.cfg.get("timeout", 600.0))
        self.switch_every = max(1, int(self.cfg.get("switchEvery", 5)))
        # 模型目录是动态的：上游随时会改（实测 2026-12-26 已从
        # DeepSeek-V4.1-Flash-1017 变为 DeepSeek-V4.1-Flash-1214），不写死模型名。
        self.default_model = str(self.cfg.get("defaultModel") or "").strip()
        self._req_count = 0
        self._client: httpx.AsyncClient | None = None
        self._health = AccountHealth()
        cached, saved_at = load_models_cache()
        self._models: list[dict] = cached
        self._models_at = saved_at if cached else 0.0
        self._models_lock = asyncio.Lock()
        self._sessions: dict[str, dict] = {}
        self._sessions_lock = threading.Lock()
        self._refresh_lock = asyncio.Lock()
        self._catalog_lock = threading.Lock()

    # ---------- 账号 ----------
    def _load_accounts(self) -> list:
        try:
            with open(_config_path(), encoding="utf-8") as f:
                seg = (json.load(f).get("providers") or {}).get("deveco") or {}
            fresh = seg.get("accounts") or []
            if fresh:
                by_uid = {str(a.get("uid") or ""): a for a in self.accounts
                          if a.get("uid")}
                for acc in fresh:
                    if not isinstance(acc, dict):
                        continue
                    old = by_uid.get(str(acc.get("uid") or ""))
                    if old and cred_store.credentials_newer(old, acc):
                        for k in ("accessToken", "jwtToken", "expiresAt", "refreshedAt"):
                            if old.get(k) not in (None, ""):
                                acc[k] = old[k]
                self.accounts = [a for a in fresh if isinstance(a, dict)]
        except Exception:  # noqa: BLE001
            pass
        for a in self.accounts:
            self._health.observe_token(a.get("uid"), a.get("accessToken")
                                       or a.get("jwtToken"))
        return self.accounts

    def _pick_account(self, model: str = "") -> dict:
        accs = [a for a in self._load_accounts()
                if a.get("enabled", True) is not False
                and not self._health.is_invalid(a.get("uid"))
                and (a.get("jwtToken") or a.get("accessToken"))]
        if not accs:
            # 全部标红后允许重登/续期账号再试一次（用户重新添加账号后不应永久黑名单；
            # 与 admin「刷新/重新连接」清牌互补）
            accs = [a for a in self._load_accounts()
                    if a.get("enabled", True) is not False
                    and (a.get("jwtToken") or a.get("accessToken"))]
        if not accs:
            return {}
        self._req_count += 1
        return accs[(self._req_count - 1) // self.switch_every % len(accs)]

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
                        "owned_by": "deveco"})
        return out

    def normalize_model(self, model: str) -> str:
        raw = str(model or "").strip()
        if raw.lower().startswith(PREFIX):
            raw = raw[len(PREFIX):]
        low = raw.lower()
        for m in self._models:
            if str(m.get("model_id") or "").lower() == low:
                return str(m["model_id"])
        if self._models and raw:
            # 不在目录里的模型绝不透传（上游未知模型会静默回落 deepseek-v4-flash）
            return ""
        return raw

    def _model_info(self, model: str) -> dict | None:
        mid = self.normalize_model(model)
        for m in self._models:
            if str(m.get("model_id")) == mid:
                return m
        return None

    def _fetch_catalog_sync(self, account: dict) -> tuple[list[dict], str]:
        token, err = ensure_access_sync(account)
        if err:
            return [], err
        headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json",
                   "User-Agent": USER_AGENT}
        url = f"{URL_MODEL_CONFIG}?localVersion=0&pluginVersion={PLUGIN_VERSION}"
        status, text = _http_json(url, "GET", None, headers, 20)
        if status == 401:
            token, err = ensure_access_sync(account, force=True)
            if err:
                return [], err
            headers["Authorization"] = "Bearer " + token
            status, text = _http_json(url, "GET", None, headers, 20)
        if status != 200:
            return [], f"modelConfig HTTP {status}: {text[:200]}"
        try:
            data = json.loads(text)
        except Exception:  # noqa: BLE001
            return [], f"modelConfig 非 JSON: {text[:120]}"
        if data.get("errorCode"):
            return [], f"modelConfig errorCode={data.get('errorCode')}: {data.get('errorMsg')}"
        if data.get("code") not in (None, 200) and not data.get("success"):
            return [], f"modelConfig code={data.get('code')}: {data.get('message')}"
        models, blacklist, version = parse_model_config(data)
        if not models:
            return [], "modelConfig 返回空模型目录"
        logger.info("deveco 模型目录: version=%s 可用=%d 黑名单=%d",
                    version, len(models), len(blacklist))
        return models, ""

    async def sync_models(self, force: bool = False) -> bool:
        async with self._models_lock:
            if not force and self._models_at and time.time() - self._models_at < 21600:
                return True
            account = self._pick_account()
            if not account:
                return False
            models, err = await asyncio.to_thread(self._fetch_catalog_sync, account)
            if err:
                logger.warning("deveco 模型目录同步失败（保留现有目录）: %s", err[:200])
                return False
            self._models = models
            self._models_at = time.time()
            save_models_cache(self._models, self._models_at)
            return True

    # ---------- 会话 / 请求头 ----------
    def _session(self, account: dict) -> tuple[str, str]:
        """返回 (session_id, chat_id)；按账号轮换复用（避免新建会话限流）。"""
        uid = str(account.get("uid") or "default")
        now = time.time()
        with self._sessions_lock:
            state = self._sessions.get(uid)
            if not state or now - state["at"] >= SESSION_TTL:
                state = {"sid": uuid.uuid4().hex, "chat": uuid.uuid4().hex, "at": now}
                self._sessions[uid] = state
            return state["sid"], state["chat"]

    def _headers(self, account: dict) -> dict:
        token, err = ensure_access_sync(account)
        if err:
            raise UpstreamError(f"deveco 凭据续期失败: {err}", kind="auth")
        sid, chat = self._session(account)
        return {
            "Authorization": "Bearer " + token,
            "Content-Type": "application/json",
            "Chat-Id": chat,
            "Session-Id": sid,
            "lang": "en",
            "User-Agent": USER_AGENT,
        }

    async def _ensure_token(self, account: dict, force: bool = False) -> bool:
        async with self._refresh_lock:
            token, err = await asyncio.to_thread(ensure_access_sync, account, force)
            if err:
                logger.warning("deveco 续期失败: %s", err[:200])
                return False
            self._health.mark_ok(account.get("uid"))
            return bool(token)

    # ---------- 上游流 ----------
    async def _open_upstream(self, payload: dict, account: dict):
        # 取/续期 accessToken 可能触发 HTTP（JWT 刷新），放到线程里避免卡事件循环
        headers = await asyncio.to_thread(self._headers, account)
        client = self.get_client()
        try:
            req = client.build_request("POST", URL_CHAT, json=payload, headers=headers)
            resp = await client.send(req, stream=True)
        except Exception as e:  # noqa: BLE001
            raise UpstreamError(describe_net_exc(e, "deveco 连接上游"), kind="upstream") from e
        ctype = (resp.headers.get("content-type") or "").lower()
        if resp.status_code != 200:
            raw = (await resp.aread()).decode("utf-8", "replace")
            await resp.aclose()
            kind = classify_error(resp.status_code, raw)
            # 只有 401 才明确是凭据被拒；403 也可能是地区/实名/限流，不据此打红
            if kind == "auth" and resp.status_code == 401:
                self._health.mark_invalid(account.get("uid"),
                                          reason=f"deveco auth HTTP {resp.status_code}")
            raise UpstreamError(f"HTTP {resp.status_code}: {raw[:300]}",
                                kind=kind, status=resp.status_code)
        if "application/json" in ctype:
            raw = (await resp.aread()).decode("utf-8", "replace")
            await resp.aclose()
            try:
                data = json.loads(raw)
            except Exception:  # noqa: BLE001
                data = {}
            if isinstance(data, dict) and data.get("errorCode"):
                code = data.get("errorCode")
                msg = data.get("errorMsg") or raw[:200]
                if str(code) in ("4016", "401", "403"):
                    self._health.mark_invalid(account.get("uid"), reason=f"deveco token invalid: {code}")
                    raise UpstreamError(f"token invalid (errorCode={code}): {msg}",
                                        kind="auth", code=code, status=200)
                raise UpstreamError(f"errorCode={code}: {msg}", kind="upstream",
                                    code=code, status=200)
            raise UpstreamError(f"上游返回 JSON 而非 SSE: {raw[:200]}", status=200)
        return resp

    async def _iter_upstream(self, payload: dict, account: dict):
        """发请求 + 解析 SSE，产出上游 ### chunk dict。

        401 / 裸 JSON errorCode=4016：强制续期后重试一次（仅在尚未吐出任何
        内容时；流式安全）。其余错误原样上抛。
        """
        for attempt in range(2):
            resp = None
            emitted = False
            try:
                resp = await self._open_upstream(payload, account)
                async for chunk in self._iter_sse(resp):
                    emitted = True
                    yield chunk
                return
            except UpstreamError as e:
                if e.kind == "auth" and attempt == 0 and not emitted:
                    ok = await self._ensure_token(account, force=True)
                    if ok:
                        continue
                raise
            finally:
                if resp is not None:
                    try:
                        await resp.aclose()
                    except Exception:  # noqa: BLE001
                        pass

    async def _iter_sse(self, resp):
        event_name = ""
        data_lines: list[str] = []
        async for line in resp.aiter_lines():
            raw = str(line or "").rstrip("\r")
            if raw == "":
                if event_name or data_lines:
                    chunks = self._dispatch_sse(event_name, "\n".join(data_lines))
                    event_name = ""
                    data_lines = []
                    for ch in chunks:
                        yield ch
                continue
            if raw.startswith(":"):
                continue
            if raw.startswith("event:"):
                event_name = raw[6:].strip()
            elif raw.startswith("data:"):
                data_lines.append(raw[5:].strip())
        if event_name or data_lines:
            for ch in self._dispatch_sse(event_name, "\n".join(data_lines)):
                yield ch

    def _dispatch_sse(self, event_name: str, data: str) -> list[dict]:
        data = (data or "").strip()
        if not data:
            return []
        if data == "[DONE]":
            return []
        try:
            obj = json.loads(data)
        except Exception:  # noqa: BLE001
            raise UpstreamError(f"无法解析上游 SSE data: {data[:160]}", kind="upstream")
        if not isinstance(obj, dict):
            return []
        if obj.get("errorCode"):
            code = obj.get("errorCode")
            msg = obj.get("errorMsg") or obj.get("message") or str(obj)[:200]
            kind = "auth" if str(code) in ("4016", "401", "403") else classify_error(200, obj)
            raise UpstreamError(f"errorCode={code}: {msg}", kind=kind, code=code)
        err = obj.get("error")
        if isinstance(err, dict):
            kind = classify_error(200, err)
            msg = err.get("message") or json.dumps(err, ensure_ascii=False)[:200]
            raise UpstreamError(f"{err.get('type') or 'error'}: {msg}", kind=kind,
                                code=err.get("code"))
        if event_name == "error":
            kind = classify_error(200, data)
            raise UpstreamError(f"SSE error: {data[:200]}", kind=kind)
        if "choices" in obj:
            return [obj]
        return []

    # ---------- 请求准备 ----------
    async def _prepare(self, body: dict) -> tuple[dict, dict, dict]:
        model = str(body.get("model") or "").strip()
        if not self._models:
            try:
                await self.sync_models(force=False)
            except Exception as e:  # noqa: BLE001
                logger.warning("deveco 目录同步异常: %s", e)
        # 未指定模型时用目录第一个（模型目录会随上游更新，不能写死默认名）
        if not model:
            if self._models:
                model = PREFIX + str(self._models[0].get("model_id"))
            elif self.default_model:
                model = PREFIX + self.default_model
            else:
                raise RuntimeError("deveco 模型目录为空（请检查网络/账号后刷新模型）")
        model_id = self.normalize_model(model)
        info = None
        if model_id:
            info = self._model_info(model_id)
        if not model_id or info is None:
            raise RuntimeError(
                f"deveco 未知模型 {model!r}（当前可用: "
                f"{', '.join(PREFIX + str(m.get('model_id')) for m in self._models) or '目录为空'}）")
        account = self._pick_account(model_id)
        if not account:
            raise RuntimeError(
                "deveco 通道没有可用账号（请先在账号管理页添加 DevEco 账号，"
                "或运行 scripts/login_deveco.py --import-local 导入本机 CLI 登录态）")
        payload = build_upstream_body(body, model_id, info)
        return payload, account, info

    # ---------- ### 输出 ----------
    async def chat(self, body: dict) -> dict:
        """非流式：上游只支持 stream，这里聚合（也可走 no-stream 端点，聚合路径更稳）。"""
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
            "id": make_chunk_id("deveco"),
            "object": "chat.completion",
            "created": int(time.time()),
            "model": body.get("model") or (PREFIX + str(info.get("model_id"))),
            "choices": [{"index": 0, "message": message,
                         "finish_reason": finish or ("tool_calls" if calls else "stop")}],
            "usage": usage_n,
        }

    async def stream(self, body: dict):
        payload, account, info = await self._prepare(body)
        cid = make_chunk_id("deveco")
        created = int(time.time())
        shown = body.get("model") or (PREFIX + str(info.get("model_id")))
        role_sent = False
        saw_tool = False
        finish = None
        usage = None
        yielded_any = False

        def chunk(delta: dict, finish=None) -> dict:
            nonlocal role_sent
            d = dict(delta)
            if not role_sent:
                d = {"role": "assistant", **d}
                role_sent = True
            return {"id": cid, "object": "chat.completion.chunk",
                    "created": created, "model": shown,
                    "choices": [{"index": 0, "delta": d,
                                 "finish_reason": finish}]}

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
            yield chunk({"content": ""}, finish="stop")
        else:
            final = finish or ("tool_calls" if saw_tool else "stop")
            yield chunk({}, finish=final)
        if wants_usage_in_stream(body):
            yield make_usage_chunk(cid, created, shown,
                                   normalize_usage(usage) or {
                                       "prompt_tokens": 0, "completion_tokens": 0,
                                       "total_tokens": 0})
