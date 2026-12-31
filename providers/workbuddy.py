# -*- coding: utf-8 -*-
"""WorkBuddy Provider — 腾讯 copilot.tencent.com 内置 DeepSeek (逆向)

移植自 workbuddy内置deepseek代理/proxy.py (WorkBuddy 5.3.12 抓包逆向)。
与 open-api 网关的 Provider 接口对齐, 使用 httpx 异步实现。

模型命名: workbuddy-<上游模型名>, 例如:
  workbuddy-deepseek-v4-flash / workbuddy-deepseek-v4-pro

特性:
  * 上游仅支持流式(400: Non-stream not supported), 代理内部永远 stream=true,
    非流式请求由本 provider 聚合 SSE 后返回。
  * token 过期自动刷新(accessToken -> refreshToken), 请求遇 401 自动重试一次。
  * 支持 reasoning_content(思维链) / tools / tool_calls。
"""
import asyncio
import base64
import itertools
import json
import logging
import os
import re
import time
import uuid

import httpx

from providers.base import (
    AccountHealth, Provider, describe_net_exc, make_chunk_id,
    make_usage_chunk, normalize_usage, wants_usage_in_stream,
)
from prompt_sanitizer import sanitize_messages
from providers import cred_store

# 每次 _pick_account 都从 config.json 实时读取启用状态
# ★ 打包态 __file__ 指向解包临时目录, 相对路径会读错 config —— 钉死安装根。
try:
    import app_paths as _ap
    _WB_CONFIG_PATH = _ap.CONFIG_PATH
except Exception:  # 源码态: __file__ 是绝对路径, 兜底安全
    _ap = None          # 供 _REJECT_LOG 的 getattr 兜底
    _WB_CONFIG_PATH = os.path.normpath(os.path.join(os.path.dirname(__file__), '..', 'config.json'))

logger = logging.getLogger("openapi.workbuddy")

UPSTREAM_HOST = "copilot.tencent.com"
UPSTREAM_CHAT_PATH = "/v2/chat/completions"
UPSTREAM_REFRESH_PATH = "/v2/plugin/auth/token/refresh"
USER_AGENT = "WorkBuddy/5.3.12 WorkBuddy/5.3.12 CLI/2.115.0"

# 被上游拒绝时落盘请求体（2026-10-27 新增，见 _dump_rejected 注释）
try:
    _REJECT_LOG_DIR = _ap.LOGS_DIR  # type: ignore[union-attr]
except Exception:  # 源码态: __file__ 是绝对路径, 兜底安全
    _REJECT_LOG_DIR = os.path.join(os.path.dirname(__file__), '..', 'logs')
_REJECT_LOG = os.path.join(_REJECT_LOG_DIR, "rejected_bodies.jsonl")
_REJECT_LOG_MAX = 4 * 1024 * 1024      # 单文件上限 4 MB
_REJECT_BODY_MAX = 800 * 1024          # 单条 body 最多记 800 KB


def _dump_rejected(status: int, err_text: str, up_body: dict) -> None:
    """把被上游拒绝的请求体落盘, 供下次定位「渠道校验」的指纹句。

    ★ 为什么需要（2026-10-27 实录）：这次只修好产品名屏蔽是不够的 ——
      上游黑名单里还有 DSH 系统提示词的**整句**，而 `err_text[:300]` 把
      displayTips 截断、日志里又没有请求体，只能靠猜。真因是
      dsh-file-reference 提示词前两句（见 prompt_sanitizer 文档）。
      下次同类问题：看本文件里 body.messages 的 system/tool 段，逐句二分。
    """
    try:
        rec = {
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "status": status,
            "err": (err_text or "")[:4000],
            "body": up_body,
        }
        line = json.dumps(rec, ensure_ascii=False)
        if len(line) > _REJECT_BODY_MAX:
            rec["body"] = {
                "model": up_body.get("model"),
                "truncated": True,
                "messages": [
                    {"role": m.get("role"),
                     "len": len(json.dumps(m, ensure_ascii=False))}
                    for m in (up_body.get("messages") or [])
                ],
            }
            line = json.dumps(rec, ensure_ascii=False)
        try:
            if os.path.getsize(_REJECT_LOG) > _REJECT_LOG_MAX:
                os.replace(_REJECT_LOG,
                           _REJECT_LOG + "." + time.strftime("%Y%m%d-%H%M%S"))
        except OSError:
            pass
        with open(_REJECT_LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:  # noqa: BLE001
        # 落盘失败绝不影响主流程（日志目录只读等）
        logger.debug("rejected_bodies 落盘失败", exc_info=True)

# 客户端叫法(workbuddy- 前缀) -> 上游模型名 (与 workbuddy内置deepseek代理/proxy.py 同步)
MODEL_ALIASES = {
    "deepseek-chat": "deepseek-v4-flash",
    "deepseek-reasoner": "deepseek-v4-flash",
    "deepseek-v4-flash": "deepseek-v4-flash",
    "deepseek-v4-pro": "deepseek-v4-pro",
    "auto": "deepseek-v4-flash",
    # 腾讯网关其他内置模型（/v3/config 抓包确认可用, 以 cli agent models 为准）
    "hy3": "hy3",
    "hy3-x": "hy3-x",
    "hy4": "hy4-preview",
    "hy4-preview": "hy4-preview",
    "hy4-preview-x": "hy4-preview-x",
    "glm-5.3": "glm-5.3",
    "glm-5.3-flash": "glm-5.3-flash",
    "glm-5.2": "glm-5.2",
    "glm-5.1": "glm-5.1",
    "glm-5v-turbo": "glm-5v-turbo",
    "minimax-m3": "minimax-m3",
    "kimi-k3-1": "kimi-k3-1",
    "kimi-k2.7": "kimi-k2.7",
    "kimi-k2.6": "kimi-k2.6",
    # WorkBuddy 自定义模型 id（models.json 里注册的名字）
    "wb-deepseek-v4-flash": "deepseek-v4-flash",
    "wb-deepseek-v4-pro": "deepseek-v4-pro",
    "wb-hy3": "hy3",
    "wb-hy3-x": "hy3-x",
    "wb-hy4": "hy4-preview",
    "wb-glm-5.3": "glm-5.3",
    "wb-glm-5.3-flash": "glm-5.3-flash",
}


def _strip_prefix(model: str) -> str:
    """去掉模型名里的 workbuddy- / custom-local: 前缀, 得到上游模型名。"""
    m = (model or "").strip()
    for prefix in ("workbuddy-", "custom-local:"):
        if m.startswith(prefix):
            m = m[len(prefix):]
    return m


# ---- 动态模型目录落盘缓存 (2026-11-02 P3) --------------------------------
# ★ 为什么需要（2026-11-02 事故实锤）：
#   13:46:22 每日登录流程调 /v1/admin/reload-providers → 6 个 provider 实例
#   **全部重建**，新实例的 `_upstream_models` 与动态别名是空的；而 reload 里
#   **没有**跟着做模型刷新，下一次自动刷新要等 MODEL_REFRESH_INTERVAL=86400s。
#   于是新实例只用静态 MODEL_ALIASES 归一化，未登记的 `wb-deepseek-v4.1-flash`
#   把本地展示前缀原样发给腾讯 → `HTTP 400 code=11102 service info not found`
#   （15:26:15 起 master 撞报，日志 5 波同因）。
#   缓存让实例**一出生就有完整目录与别名**，网络失败/尚未刷新时也不退化。
#   按 cfg_key 分键，workbuddy 与 workbuddy_intl 互不污染。
_UPSTREAM_CACHE_NAME = "upstream_models.json"
_UPSTREAM_CACHE_MAX = 512              # 单通道模型名上限（上游实测 16~60）


def _upstream_cache_path() -> str:
    """动态模型目录缓存路径。

    ★ 发布版适配：`__file__` 只能出现在 except 兜底分支里
    （打包态指向 _MEI 临时目录，installer/check_frozen_paths.py 门禁会拦）。
    """
    try:
        data_dir = _ap.DATA_DIR  # type: ignore[union-attr]
    except Exception:  # 源码态兜底
        data_dir = os.path.join(os.path.dirname(__file__), '..', 'data')
    return os.path.join(data_dir, _UPSTREAM_CACHE_NAME)


def _load_upstream_cache(cfg_key: str) -> tuple[list[str], float]:
    """读回本通道上次成功拉取的上游模型名。

    任何异常（文件不存在/JSON 损坏/权限）都只当作「没有缓存」，绝不抛出去 ——
    provider 构造期抛异常会让整个网关起不来，比模型名不全严重得多。
    """
    path = _upstream_cache_path()
    try:
        with open(path, encoding="utf-8") as f:
            blob = json.load(f)
    except FileNotFoundError:
        return [], 0.0
    except Exception as e:  # noqa: BLE001
        logger.warning("workbuddy 模型缓存读取失败(忽略, 用静态表): %s: %s", path, e)
        return [], 0.0
    rec = (blob or {}).get(cfg_key) or {}
    models = [str(m) for m in (rec.get("models") or [])
              if isinstance(m, (str, int))][: _UPSTREAM_CACHE_MAX]
    try:
        ts = float(rec.get("ts") or 0.0)
    except Exception:  # noqa: BLE001
        ts = 0.0
    return models, ts


def _save_upstream_cache(cfg_key: str, models: list[str], ts: float) -> bool:
    """原子写回本通道的模型名（临时文件 + os.replace，避免半截文件）。"""
    path = _upstream_cache_path()
    blob: dict = {}
    try:
        with open(path, encoding="utf-8") as f:
            loaded = json.load(f)
        if isinstance(loaded, dict):
            blob = loaded
    except Exception:  # noqa: BLE001
        pass                           # 读不到就整份重建，本通道马上覆盖写入
    blob[cfg_key] = {"models": list(models)[: _UPSTREAM_CACHE_MAX], "ts": ts,
                     "savedAt": time.strftime("%Y-%m-%d %H:%M:%S")}
    tmp = path + ".tmp"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(blob, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)          # 原子替换: 任何时刻磁盘上都是完整文件
        return True
    except Exception as e:  # noqa: BLE001
        logger.warning("workbuddy 模型缓存写入失败(不影响本次刷新): %s: %s", path, e)
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:  # noqa: BLE001
            pass
        return False


# ★ P2 (2026-11-02): 本地**展示前缀**绝不许原样发给上游。
#   目录对外统一成 `wb-<上游名>` (见 _model_ids)，上游却只认裸的 `<上游名>`。
#   别名缺失时旧实现 `return raw` 会把 `wb-deepseek-v4.1-flash` 直接发出去，
#   腾讯回 `HTTP 400 {"code":11102,"msg":"model [wb-deepseek-v4.1-flash]
#   service info not found"}` —— 2026-11-02 实测：同一请求换裸名
#   `deepseek-v4.1-flash` 正常出字，386ms 快速失败(没进模型)，且上游
#   /v3/config 里该模型仍在列 —— 与内容/屏蔽词无关，纯粹是我们自己拼错名字。
LOCAL_DISPLAY_PREFIXES = ("wb-",)
# 上游真名里唯一以 `wb-` 开头者 (实测 /v3/config 60 个模型名)：
# 无脑剥前缀会把它改坏成 `lite`，必须点名保留。
UPSTREAM_NAMES_KEEPING_WB_PREFIX = ("wb-lite",)


def normalize_model_name(model: str, default_model: str,
                         aliases: dict | None = None,
                         local_prefixes: tuple = LOCAL_DISPLAY_PREFIXES) -> str:
    """把请求里的模型名归一化为上游认识的名字。

    aliases: 实例级模型映射 (config.json providers.<name>.models 与
    refresh_models() 动态拉到的上游目录合并进 MODEL_ALIASES 后的结果)，
    便于在配置层增删模型而不改代码。

    查找顺序 (每一步都**先认表**，所以 `wb-lite` 这种上游真名不会被误剥):
      1. 原名命中表  → 直接用映射值；
      2. 剥掉 `workbuddy-` / `custom-local:` 后命中表 → 用映射值；
      3. `wb-` 前缀 + 剥完命中表 → 用映射值；
      4. ★ 兜底: 表里查不到时，剥掉本地展示前缀把**裸的 upstream 名**发出去
         (而不是带着 `wb-` 去撞 11102)。若目录本身是空的 (例如 reload-providers
         之后还没刷过模型)，这一步就是自愈通道；上游若仍不认，报回来的名字
         也是干净的裸名，不会误导成「模型被下线/被屏蔽」。
    """
    table = aliases if aliases is not None else MODEL_ALIASES
    raw = _strip_prefix(model)
    if raw in table:
        return table[raw]
    if raw.startswith("wb-"):
        stripped = raw[3:]
        if stripped in table:
            return table[stripped]
    for pfx in local_prefixes:
        if not raw.startswith(pfx):
            continue
        cand = raw[len(pfx):]
        if not cand:
            break
        if cand in table:
            return table[cand]
        if raw in UPSTREAM_NAMES_KEEPING_WB_PREFIX:
            break                     # 上游真名，别再剥
        logger.warning(
            "workbuddy 模型 %r 不在别名表(%d 条)，剥掉本地展示前缀 %r 按裸名 %r 发上游；"
            "若上游仍报 11102 则该模型确实不存在，或动态目录还没刷回来",
            raw, len(table), pfx, cand)
        return cand
    return raw or default_model


def _content_to_text(content) -> str:
    if isinstance(content, list):
        parts = []
        for seg in content:
            if isinstance(seg, dict) and seg.get("type") == "text":
                parts.append(seg.get("text", ""))
        return "\n".join(p for p in parts if p)
    return str(content or "")


def _jwt_exp(token: str) -> int:
    try:
        payload_b64 = token.split(".")[1]
        payload_b64 += "=" * (-len(payload_b64) % 4)
        payload = json.loads(base64.urlsafe_b64decode(payload_b64))
        return int(payload.get("exp", 0))
    except Exception:
        return 0

def _wb_credentials_newer(a: dict, b: dict) -> bool:
    """workbuddy 侧凭据新旧：先比 JWT 的 exp，再退回 refreshedAt / expiresAt。

    workbuddy 账号本来不存 expiresAt（有效期藏在 accessToken 的 JWT 里），
    续期后我们会补写 expiresAt/refreshedAt —— 老账号两者都没有时按「不比它新」
    处理（宁可多续期一次，也不要把旧凭据当新的用）。
    """
    ea = _jwt_exp(a.get("accessToken") or "") or int(a.get("expiresAt") or 0)
    eb = _jwt_exp(b.get("accessToken") or "") or int(b.get("expiresAt") or 0)
    if ea or eb:
        return ea > eb
    return int(a.get("refreshedAt") or 0) > int(b.get("refreshedAt") or 0)


def _wb_adopt(account: dict, disk: dict) -> None:
    """采用磁盘上更新的凭据（AT/RT 必须成对，不能一半内存一半磁盘）。"""
    if disk.get("accessToken"):
        account["accessToken"] = disk["accessToken"]
    if disk.get("refreshToken"):
        account["refreshToken"] = disk["refreshToken"]
    for k in ("expiresAt", "refreshedAt"):
        if disk.get(k) not in (None, ""):
            account[k] = disk[k]



def _jwt_payload(token: str) -> dict:
    """解析 JWT payload (解析失败返回空 dict)。"""
    try:
        payload_b64 = token.split(".")[1]
        payload_b64 += "=" * (-len(payload_b64) % 4)
        return json.loads(base64.urlsafe_b64decode(payload_b64))
    except Exception:
        return {}


def _jwt_iat(token: str) -> int:
    """JWT 的签发时间 (iat, 回退 exp); 取不到返回 0。"""
    if not token:
        return 0
    payload = _jwt_payload(token)
    try:
        return int(payload.get("iat") or payload.get("exp") or 0)
    except Exception:
        return 0


def _mem_token_is_newer(mem: str, disk: str) -> bool:
    """内存凭据是否比磁盘上的更新 —— 决定 _pick_account 合并时用哪一份。

    ★ 2026-10-22 修 (uid=93350cbf 实报「一直断连、重连后很快又断」)：
      旧实现无条件用内存覆盖磁盘，于是「重新登录写进 config.json 的新 token」
      永远进不了运行中的网关。该网关进程比那次登录早 16 小时，继续拿旧 token
      打上游（HTTP 401），再用已被吊销的 refreshToken 续期
      （401 invalid_grant: Offline user session not found）→ 标失效 → 页面「断连」；
      点「重新连接」只清内存红牌、不重载凭据，所以很快又红。
      判定依据：比 JWT 的 iat（无则 exp）；内存那份取不到时间时以磁盘为准
      （磁盘 = 用户显式登录的结果）。
    """
    if not mem:
        return False            # 内存没有 → 用磁盘
    if not disk:
        return True             # 磁盘没有 → 用内存
    t_mem, t_disk = _jwt_iat(mem), _jwt_iat(disk)
    if not t_mem:
        return False            # 内存无法判定 → 以磁盘为准
    return not t_disk or t_mem > t_disk


# 上游需要透传的固定头
def _upstream_headers(account: dict, domain: str, product: str,
                      body: bytes) -> dict:
    return {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Authorization": f"Bearer {account.get('accessToken', '')}",
        # ★ 必须非空: 上游 /v3/config 以该头为「出数据」的开关, 空串会让
        #   data.models 变成 null (模型与倍率全部拿不到)。实测见
        #   scripts/account_manager._wb_family_model_rates 的注释。
        "X-User-Id": account.get("userId") or "open-ai",
        "X-Domain": domain,
        "X-Product": product,
        "User-Agent": USER_AGENT,
        "X-Request-ID": uuid.uuid4().hex,
        "X-Conversation-ID": str(uuid.uuid4()),
        "X-Conversation-Request-ID": uuid.uuid4().hex,
        "X-Conversation-Message-ID": uuid.uuid4().hex,
        "X-Root-Request-ID": uuid.uuid4().hex,
        "X-Agent-Intent": "craft",
        "X-Agent-Purpose": "conversation",
        "X-IDE-Type": "WorkBuddy",
        "X-IDE-Name": "WorkBuddy",
        "X-IDE-Version": "5.3.12",
        "X-Private-Data": "true",
        "x-codebuddy-request": "1",
    }


def _to_upstream_body(body: dict, default_model: str,
                      aliases: dict | None = None) -> dict:
    """把 OpenAI 请求体标准化为上游能识别的格式。

    ★ 2026-10-20 事故修复: 上游对 system/assistant 开头做「渠道校验」,
    命中竞品 harness 身份指纹即整单 400 code=11128 (详见 prompt_sanitizer
    模块文档)。此处统一净化一次 —— 国内版与国际版共用本函数, 一处生效两处。
    """
    model = body.get("model", default_model) or default_model
    out = dict(body)
    out["model"] = normalize_model_name(model, default_model, aliases)
    # 上游只支持流式
    out["stream"] = True
    out["stream_options"] = {"include_usage": True}
    for k in ("user", "n", "seed", "response_format"):
        out.pop(k, None)
    # 提示词净化: 先浅拷贝 messages/条目, 保证不改动调用方 body
    # (Auto 路由链会用同一个 body 依次试多个模型, 不能留下副作用)。
    if isinstance(out.get("messages"), list):
        out["messages"] = [dict(m) if isinstance(m, dict) else m
                           for m in out["messages"]]
        sanitize_messages(out["messages"])
    return out


def _fallback_upstream_body(up_body: dict) -> dict:
    """复制请求体并启用 fallback 全屏蔽（11128 兜底重试用，绝不改入参）。"""
    out = dict(up_body)
    msgs = out.get("messages")
    if isinstance(msgs, list):
        out["messages"] = [dict(m) if isinstance(m, dict) else m for m in msgs]
        sanitize_messages(out["messages"], mode="fallback")
    return out


def _is_channel_verification_block(status: int, err_text: str) -> bool:
    """是否 workbuddy 的「提示词渠道校验」11128（排除 intl 的首条消息 11128）。"""
    if status != 400:
        return False
    try:
        data = json.loads(err_text)
    except Exception:
        return False
    if data.get("code") != 11128:
        return False
    text = " ".join(str(data.get(k) or "") for k in ("msg", "message")).lower()
    # 国际版还复用 11128 表示 "first message is not system prompt"，
    # 那类错误是请求结构问题，重试（尤其全屏蔽重试）没有意义。
    return "first message" not in text


def _parse_sse_line(line: str):
    """解析单条 SSE data 行, 返回 (obj | None)。"""
    line = line.strip()
    if not line.startswith("data:"):
        return None
    data = line[5:].strip()
    if data == "[DONE]":
        return None
    try:
        return json.loads(data)
    except Exception:
        return None


class WorkBuddyProvider(Provider):
    name = "workbuddy"
    # 6004（CraftRateTPDLimit，每日 token 额度用尽）时的回退模型。
    # 子类按目录覆盖（如国际版 free 模型 -> 付费变体）。
    # 2026-12-30: 国内版 hy4.1-flash 是免费模型（credits x0.00），每日额度用尽
    # 后回退到同目录付费变体 hy4.1-flash-paid（x0.03），避免链在长任务中半路 429。
    _QUOTA_FALLBACK_MODELS: dict[str, str] = {"hy4.1-flash": "hy4.1-flash-paid"}

    def __init__(self, cfg: dict):
        # 多账号: accounts 数组, 每项 {accessToken, refreshToken, userId}
        # 兼容旧式单账号字段(accessToken/refreshToken/userId)
        accounts = cfg.get("accounts") or []
        if not accounts and cfg.get("accessToken"):
            accounts = [{
                "accessToken": cfg.get("accessToken", ""),
                "refreshToken": cfg.get("refreshToken", ""),
                "userId": cfg.get("userId", ""),
            }]
        self.accounts = accounts
        self.domain = cfg.get("domain", "www.codebuddy.cn")
        self.product = cfg.get("product", "SaaS")
        # 账号轮换: 每 switchEvery 次请求切换到下一个账号(循环)
        self.switch_every = max(1, int(cfg.get("switchEvery", 10)))
        self._req_count = 0
        self._cur_idx = 0
        self._cycle = itertools.cycle(range(len(self.accounts))) if self.accounts else iter(())
        self.default_model = cfg.get("defaultModel", "deepseek-v4-flash")
        self.timeout = float(cfg.get("timeout", 300.0))
        # 实例级模型映射: config.json providers.workbuddy.models 合并进内建别名,
        # 便于在配置层增删模型 (与 trae provider 对齐)。
        self.aliases = dict(MODEL_ALIASES)
        self.aliases.update({k: v for k, v in (cfg.get("models") or {}).items()})
        self._client: httpx.AsyncClient | None = None
        self._refresh_lock = asyncio.Lock()
        # 配额冷却: (userId, 上游模型名) -> resetAt(epoch 秒)
        # 2026-12-30: 6004=CraftRateTPDLimit（每日 token 额度用尽），命中后
        # 记住 resetAt，后续请求直接跳过该「账号+模型」，优先走回退模型/换号。
        self._quota_cooldown: dict[tuple, float] = {}
        # 账号运行态 (2026-09-19): 上游明确拒绝鉴权时标记, 账号管理页展示「真状态」
        self._health = AccountHealth()
        # ---- 动态模型拉取 (启动/每日刷新, 失败回退静态表) ----
        self._upstream_models: list[str] = []       # 最近一次从 /v3/config 拉到的上游模型名
        self._upstream_fetched_at: float = 0.0      # 上次成功拉取时间戳
        self._models_lock = asyncio.Lock()          # 刷新时防并发
        # ★ P3 (2026-11-02): 先用磁盘缓存把目录/别名补齐，再做网络刷新。
        #   reload-providers 会重建实例，若只靠内存，新实例在「下次刷新(最长24h)」
        #   之前一直退化成静态表 —— 这正是 11102 的成因。缓存让出生即有全量别名。
        cached_models, cached_ts = _load_upstream_cache(self.cfg_key())
        if cached_models:
            self._apply_upstream_models(cached_models, cached_ts)
            logger.info("workbuddy 从磁盘缓存恢复模型目录: %s 共 %d 个 (上次刷新 %s)",
                        self.cfg_key(), len(cached_models),
                        time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(cached_ts))
                        if cached_ts else "未知")

    def _apply_upstream_models(self, models: list[str], ts: float) -> None:
        """把上游模型名并进别名表（调用方负责持锁/时序）。

        上游**真名**与本地 **wb- 显示名**都要能解析到真名；两者都用 setdefault，
        以免覆盖 config.json 里人工指定的别名（人工配置优先级更高）。
        """
        self._upstream_models = list(models)
        self._upstream_fetched_at = float(ts or time.time())
        for m in models:
            self.aliases.setdefault(m, m)
            self.aliases.setdefault(f"wb-{m}", m)

    def _pick_account(self) -> dict:
        """按次数批量轮换: 返回当前账号 dict（跳过 enabled=false 的账号）。无可用账号时返回空 dict。"""
        # 每次请求都从 config.json 实时读取启用状态
        try:
            with open(_WB_CONFIG_PATH, encoding='utf-8') as _f:
                _wb_cfg = json.load(_f).get('providers', {}).get('workbuddy', {})
            _fresh = _wb_cfg.get('accounts', [])
            # 合并内存中的 token 刷新状态 —— ★ 只在内存那份**更新**时才覆盖磁盘。
            # 旧实现是无条件覆盖，于是用户重新登录写进 config.json 的新 token
            # 永远进不来（详见 _mem_token_is_newer 的注释，2026-10-22 实测踩过）。
            for _old in self.accounts:
                _match = next((_n for _n in _fresh if _n.get('userId') == _old.get('userId') or _n.get('accessToken') == _old.get('accessToken')), None)
                if not _match:
                    continue
                if _mem_token_is_newer(_old.get('accessToken', ''), _match.get('accessToken', '')):
                    # 成对替换: AT 与 RT 必须来自同一次签发, 不能一半内存一半磁盘
                    _match['accessToken'] = _old.get('accessToken', '')
                    _match['refreshToken'] = _old.get('refreshToken') or _match.get('refreshToken', '')
            self.accounts = _fresh if _fresh else self.accounts
        except Exception:
            pass  # 读取失败则沿用内存 accounts
        # 凭据观察: token 变化(重新登录/续期)自动解除失效标记 (新凭据给新机会)
        for _a in self.accounts:
            self._health.observe_token(_a.get("userId"), _a.get("accessToken"))
        # 过滤出启用的账号, 并跳过运行态已失效的账号 (上游明确判死, 再打也是白打;
        # 全部失效时返回 {} —— 与 trae 侧「账号池为空」同语义)
        enabled = [a for a in self.accounts if a.get("enabled", True)
                   and not self._health.is_invalid(a.get("userId"))]
        if not enabled:
            return {}
        self._req_count += 1
        # 按次数批量轮换 (与 trae/server.js pickAccount 同口径):
        # 直接按请求序号计算批次索引, 启用账号数变化时也能均匀轮换
        self._cur_idx = (self._req_count - 1) // self.switch_every % len(enabled)
        return enabled[self._cur_idx]

    def get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            # retries=2: 仅对「TCP 连接建立失败」自动重试 2 次 (请求未发出,
            # 幂等安全), 缓解上游瞬时拒连; 已建连后的读写错误不在此列。
            self._client = httpx.AsyncClient(
                timeout=self.timeout,
                transport=httpx.AsyncHTTPTransport(retries=2))
        return self._client

    # ---------- 动态模型 (启动/每日刷新, 失败回退静态表) ----------
    async def refresh_models(self, force: bool = False) -> bool:
        """从上游 /v3/config 拉取模型列表, 合并进 aliases。

        每天至多刷新一次 (由 main.py 定时调用 force=False);
        force=True 仅用于启动时首次强制拉取或手动调用。
        拉取失败时保留上次结果(或静态表), 不抛异常。
        """
        async with self._models_lock:
            now = time.time()
            if not force and now - self._upstream_fetched_at < 86400:
                return self._upstream_fetched_at > 0
            try:
                models = await self._fetch_upstream_models()
                if models:
                    self._apply_upstream_models(models, time.time())
                    logger.info("workbuddy 动态模型更新成功: %d 个 (%s)",
                                len(models), ", ".join(models[:8]) + ("..." if len(models) > 8 else ""))
                    # ★ P3: 落盘，供 reload/重启后的新实例立即恢复（原子替换）
                    _save_upstream_cache(self.cfg_key(), models, self._upstream_fetched_at)
                    return True
                logger.warning("workbuddy /v3/config 返回空模型列表, 保留现有列表")
            except Exception as e:  # noqa: BLE001
                logger.warning("workbuddy 动态拉取模型失败: %s (回退现有列表)", e)
            return self._upstream_fetched_at > 0

    async def _fetch_upstream_models(self) -> list[str]:
        """GET /v3/config 取 cli agent 的模型列表。遍历账号, 401 走 token 刷新重试。"""
        if not self.accounts:
            raise RuntimeError("workbuddy 无账号, 无法拉取上游模型")
        last_err = None
        for account in self.accounts:
            if await self._refresh_token(account):
                try:
                    headers = _upstream_headers(account, self.domain, self.product, b"")
                    client = self.get_client()
                    resp = await client.get(
                        f"https://{UPSTREAM_HOST}/v3/config", headers=headers, timeout=30.0)
                    if resp.status_code in (401, 403):
                        last_err = f"{resp.status_code}"
                        continue
                    if resp.status_code != 200:
                        last_err = f"HTTP {resp.status_code}"
                        continue
                    data = resp.json()
                    models: list[str] = []
                    for agent in (data.get("data") or {}).get("agents") or []:
                        models.extend(agent.get("models") or [])
                    if models:
                        return models
                    last_err = "empty"
                except Exception as e:  # noqa: BLE001
                    last_err = repr(e)
        raise RuntimeError(f"所有账号均无法拉取上游模型: {last_err}")

    # 列表额外保留的通用兼容别名 (OpenAI 风格叫法, 请求始终可用)
    _COMPAT_ALIASES = ("deepseek-chat", "deepseek-reasoner", "auto")

    def _model_ids(self) -> set[str]:
        """对外列表: 统一 wb- 前缀 (每模型一个名字), 另加 3 个通用兼容别名。

        上游目标名 = 静态别名 values + config 别名 values + 动态上游模型;
        裸名(上游原名)不再出现在列表里, 但 normalize_model 仍接受(向后兼容)。
        """
        targets = set(MODEL_ALIASES.values()) | set(self.aliases.values()) \
            | set(self._upstream_models)
        ids = {f"wb-{m}" for m in targets}
        ids |= set(self._COMPAT_ALIASES)
        return ids

    def list_models(self) -> list[dict]:
        # wb- 前缀统一展示; 裬名仅作为请求别名保留, 不再暴露
        ids = self._model_ids()
        return [{"id": m, "object": "model", "owned_by": "tencent"}
                for m in sorted(ids)]

    def normalize_model(self, model: str) -> str:
        return normalize_model_name(model, self.default_model, self.aliases)

    async def close(self):
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    # ---------- token 刷新 ----------
    def _is_expired(self, account: dict) -> bool:
        exp = _jwt_exp(account.get("accessToken", ""))
        return bool(exp and exp - 600 < time.time())

    def cfg_key(self) -> str:
        """本 provider 对应的 config.json 段名。

        WorkBuddyProvider.__init__ 历史原因不保留 cfg，取不到 _cfg_key 时按
        name 推导：workbuddy → workbuddy、workbuddy-intl → workbuddy_intl
        （与 config.json 里的段名逐字一致）。
        """
        cfg = getattr(self, "cfg", None) or {}
        return cfg.get("_cfg_key") or self.name.replace("-", "_")

    async def _refresh_token(self, account: dict, force: bool = False) -> bool:
        """续期入口：``force=False`` 时只在 accessToken 临近过期才真的去换。

        :param force: 上游明确回 401/403 时强制续期一次

        ★ 2026-10-23 与 Qoder / CodeArts 同款加固（见 providers/cred_store.py）：
          **跨进程互斥 + 锁内重读磁盘 + 成功后立刻落盘**。此前这里只改内存，
          而 refreshToken 可能轮换 —— 一旦重启，磁盘上剩下的就是已作废的旧
          token（CodeArts 就是这么把账号玩死的）。
        """
        if not account.get("refreshToken"):
            return False
        async with self._refresh_lock:
            if not force and not self._is_expired(account):
                return True
            return await self._refresh_locked(account)

    async def _refresh_locked(self, account: dict) -> bool:
        """加锁续期：重读磁盘 → （必要时）换 token → 立刻回写 config.json。"""
        uid = str(account.get("userId") or "")
        seg = self.cfg_key()
        lock = await asyncio.to_thread(cred_store.lock_acquire, seg, uid)
        try:
            canonical = next((a for a in self.accounts
                              if str(a.get("userId") or "") == uid), account)
            disk = await asyncio.to_thread(cred_store.read_account, seg, uid)
            if disk and _wb_credentials_newer(disk, canonical):
                _wb_adopt(account, disk)
                logger.info("%s 账号 %s 采用磁盘上更新的凭据（另一进程刚续期）",
                            self.name, uid[:8])
                return True
            if not await self._refresh_http(account):
                return False
            account["refreshedAt"] = int(time.time())
            exp = _jwt_exp(account.get("accessToken") or "")
            if exp:
                account["expiresAt"] = int(exp)
            await asyncio.to_thread(cred_store.persist_account, seg, uid, account)
            return True
        finally:
            await asyncio.to_thread(cred_store.lock_release, lock)

    async def _refresh_http(self, account: dict) -> bool:
        """真正打上游换 token（子类只管这块：主机 / 产品 / 日志文案不同）。"""
        try:
            client = self.get_client()
            headers = {
                "Accept": "application/json, text/plain, */*",
                "Content-Type": "application/json",
                "X-Requested-With": "XMLHttpRequest",
                "X-Domain": self.domain,
                "X-Refresh-Token": account["refreshToken"],
                "X-Auth-Refresh-Source": "plugin",
                "X-Product": self.product,
                "User-Agent": USER_AGENT,
                "X-Trace-ID": "0" * 32,
                "X-Request-ID": "0" * 32,
            }
            resp = await client.post(
                f"https://{UPSTREAM_HOST}{UPSTREAM_REFRESH_PATH}",
                json={}, headers=headers)
            if resp.status_code != 200:
                logger.warning("workbuddy refresh HTTP %s: %s",
                               resp.status_code, resp.text[:200])
                if resp.status_code in (401, 403):
                    # 刷新凭据本身被上游拒绝 → refreshToken 已死, 标记失效
                    self._health.mark_invalid(
                        account.get("userId"),
                        reason=f"refresh 被拒 HTTP {resp.status_code}")
                return False
            data = resp.json().get("data", {})
            if data.get("accessToken"):
                account["accessToken"] = data["accessToken"]
                if data.get("refreshToken"):
                    account["refreshToken"] = data["refreshToken"]
                logger.info("workbuddy accessToken 已自动刷新")
                return True
            return False
        except Exception as e:  # noqa: BLE001
            logger.error("workbuddy refresh 异常: %s", e)
            return False

    # ---------- 上游请求 ----------
    async def _request_upstream(self, up_body: dict, account: dict,
                                retried: bool = False):
        """转发到上游, 返回 (status, streaming_raw)。"""
        client = self.get_client()
        body_bytes = json.dumps(up_body, ensure_ascii=False).encode("utf-8")
        headers = _upstream_headers(account, self.domain, self.product, body_bytes)
        req = client.build_request(
            "POST", f"https://{UPSTREAM_HOST}{UPSTREAM_CHAT_PATH}",
            content=body_bytes, headers=headers)
        resp = await client.send(req, stream=True)

        if resp.status_code in (401, 403) and not retried:
            try:
                await resp.aclose()
            except Exception:
                pass
            if await self._refresh_token(account, force=True):
                return await self._request_upstream(up_body, account, retried=True)

        return resp

    # ---------- 配额/限流辅助 (2026-12-30) ----------
    def _build_up_body(self, body: dict) -> dict:
        """构造上游请求体（子类可覆盖，如国际版注入 system）。"""
        return _to_upstream_body(body, self.default_model, self.aliases)

    @staticmethod
    def _biz_code(err_text: str) -> tuple[int, dict]:
        try:
            j = json.loads(err_text or "")
            if isinstance(j, dict):
                try:
                    return int(j.get("code") or 0), j
                except (TypeError, ValueError):
                    return 0, j
        except Exception:  # noqa: BLE001
            pass
        return 0, {}

    @staticmethod
    def _quota_reset_at(j: dict, err_text: str) -> float:
        """从 429/6004 错误体里取 resetAt（epoch 秒），取不到给 now+600。"""
        now = time.time()
        try:
            ra = float(j.get("resetAt") or (j.get("extra") or {}).get("resetAt") or 0)
            if ra > now:
                return ra
        except Exception:  # noqa: BLE001
            pass
        m = re.search(r"reset at (\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\s*UTC([+-]\d+)",
                      err_text or "")
        if m:
            try:
                from datetime import datetime, timedelta, timezone
                tz = timezone(timedelta(hours=int(m.group(2))))
                ts = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=tz).timestamp()
                if ts > now:
                    return ts
            except Exception:  # noqa: BLE001
                pass
        return now + 600.0

    def _quota_key(self, account: dict, model: str) -> tuple:
        return (str(account.get("userId") or ""), str(model or ""))

    def _quota_blocked(self, account: dict, model: str) -> bool:
        key = self._quota_key(account, model)
        until = self._quota_cooldown.get(key, 0.0)
        if not until:
            return False
        if until > time.time():
            return True
        self._quota_cooldown.pop(key, None)
        return False

    def _mark_quota_blocked(self, account: dict, model: str, until: float) -> None:
        self._quota_cooldown[self._quota_key(account, model)] = until

    def _quota_fallback_model(self, model: str) -> str:
        fb = (self._QUOTA_FALLBACK_MODELS or {}).get(model)
        if not fb or fb == model:
            return ""
        if fb in self.aliases or fb in self._upstream_models:
            return fb
        return ""

    def _candidate_accounts(self, first: dict) -> list[dict]:
        """账号候选顺序：当前账号优先，其次其它启用且未失效账号（配额用尽时换号）。"""
        out = []
        seen = set()
        if first:
            out.append(first)
            seen.add(str(first.get("userId") or first.get("accessToken") or ""))
        for a in self.accounts:
            if not a.get("enabled", True) or self._health.is_invalid(a.get("userId")):
                continue
            key = str(a.get("userId") or a.get("accessToken") or "")
            if key in seen:
                continue
            seen.add(key)
            out.append(a)
        return out

    def _candidate_models(self, account: dict, model: str) -> list[str]:
        """模型候选：原模型（未在 TPD 冷却中）→ 配额回退模型。"""
        out = []
        if model and not self._quota_blocked(account, model):
            out.append(model)
        fb = self._quota_fallback_model(model)
        if fb and not self._quota_blocked(account, fb):
            out.append(fb)
        if not out:
            out.append(model)   # 全部冷却中仍打一次，让上游给出真实错误/重置时间
        return out

    # ---------- 会话 ----------
    async def _chat_events(self, body: dict, account: dict):
        """发起上游请求, 产出 SSE 解析后的 dict 事件流。

        2026-12-30 配额/限流处理（WorkBuddy 6004 = CraftRateTPDLimit，每日 token
        额度用尽，非瞬时抖动；官方客户端遇到后只提示升级/换模型）：
          1. 记录 resetAt 冷却，后续请求直接跳过已耗尽的「账号+模型」；
          2. 先尝试同目录付费回退模型（_QUOTA_FALLBACK_MODELS，如国际版
             deepseek-v4.1-flash → deepseek-v4.1-flash-sg）；
          3. 再尝试其它启用账号（多账号共享通道时换号续命）；
          4. 全部失败才抛出错误（含 429，auto_router 会判 busy 并切下一个模型）。
        """
        requested = str(body.get("model") or self.default_model)
        base_model = self.normalize_model(requested)
        accounts = self._candidate_accounts(account)
        last_err = ""
        for acc in accounts:
            got_resp = None
            for m in self._candidate_models(acc, base_model):
                body2 = dict(body)
                body2["model"] = m
                up_body = self._build_up_body(body2)
                resp = await self._request_upstream(up_body, acc)
                if resp is None:
                    last_err = f"{self.name} 上游请求失败"
                    continue
                if resp.status_code == 200:
                    self._health.mark_ok(acc.get("userId"))
                    got_resp = resp
                    if m != base_model:
                        logger.warning("%s 模型 %s 配额用尽，已回退到 %s (账号=%s)",
                                       self.name, base_model, m, acc.get("userId"))
                    break
                err_text = (await resp.aread()).decode("utf-8", errors="replace")
                await resp.aclose()
                code, j = self._biz_code(err_text)
                if resp.status_code in (401, 403):
                    # 首发被拒且刷新重试仍被拒 → 凭据已被上游判死，沉淀运行态
                    self._health.mark_invalid(
                        acc.get("userId"),
                        reason=f"chat 被拒 HTTP {resp.status_code} (含刷新重试)")
                # ★ 2026-10-27: 被拒请求体落盘，便于定位渠道校验命中句
                _dump_rejected(resp.status_code, err_text, up_body)
                # 2026-12-27: 主路径整句改写后仍被 11128 拒 → 同账号/同模型
                # 用 fallback 全屏蔽重试一次（不改入参、只重试一次）。
                if _is_channel_verification_block(resp.status_code, err_text):
                    logger.warning("%s 命中 11128（提示词渠道校验），启用兜底全屏蔽重试一次",
                                   self.name)
                    fb_body = _fallback_upstream_body(up_body)
                    resp2 = await self._request_upstream(fb_body, acc)
                    if resp2 is None:
                        last_err = f"{self.name} 兜底重试上游请求失败"
                        continue
                    if resp2.status_code == 200:
                        self._health.mark_ok(acc.get("userId"))
                        logger.info("%s 11128 兜底重试成功", self.name)
                        got_resp = resp2
                        if m != base_model:
                            logger.warning("%s 模型 %s 配额用尽，已回退到 %s (账号=%s)",
                                           self.name, base_model, m, acc.get("userId"))
                        break
                    err2 = (await resp2.aread()).decode("utf-8", errors="replace")
                    await resp2.aclose()
                    if resp2.status_code in (401, 403):
                        self._health.mark_invalid(
                            acc.get("userId"),
                            reason=f"chat 兜底重试被拒 HTTP {resp2.status_code}")
                    _dump_rejected(resp2.status_code, err2, fb_body)
                    logger.warning("%s 11128 兜底重试仍失败 (HTTP %s)",
                                   self.name, resp2.status_code)
                    raise RuntimeError(
                        f"{self.name} upstream HTTP {resp2.status_code}: {err2[:1500]}")
                # 429 / 6000-6008 配额限流：记录 resetAt，换回退模型或换号
                if resp.status_code == 429 or code in (6000, 6001, 6002, 6003, 6004, 6005, 6006, 6007, 6008):
                    until = self._quota_reset_at(j, err_text)
                    self._mark_quota_blocked(acc, m, until)
                    last_err = f"{self.name} upstream HTTP {resp.status_code}: {err_text[:1500]}"
                    logger.warning("%s 模型 %s 配额/限流 (账号=%s code=%s reset=%s)，尝试下一候选",
                                   self.name, m, acc.get("userId"), code,
                                   time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(until)))
                    continue
                raise RuntimeError(
                    f"{self.name} upstream HTTP {resp.status_code}: {err_text[:1500]}")
            if got_resp is not None:
                try:
                    async for line in got_resp.aiter_lines():
                        obj = _parse_sse_line(line)
                        if obj:
                            yield obj
                except Exception as e:  # noqa: BLE001
                    # 流式传输中途网络中断 (2026-10-04): 裸 httpx.ReadError 的
                    # str() 为空，包一层语义说明。★ 不做自动重试。
                    raise RuntimeError(
                        describe_net_exc(e, f"{self.name} 流式传输中断")) from e
                finally:
                    await got_resp.aclose()
                return
        raise RuntimeError(last_err or f"{self.name} 上游请求失败")

    def _aggregate(self, events) -> tuple:
        """聚合 SSE 事件流 -> (content, reasoning, tool_calls, usage, finish_reason)。"""
        content_parts, reasoning_parts = [], []
        tool_call_map: dict[int, dict] = {}
        usage = None
        finish_reason = None
        for obj in events:
            if obj.get("usage"):
                usage = obj["usage"]
            for choice in obj.get("choices", []):
                if choice.get("finish_reason"):
                    finish_reason = choice["finish_reason"]
                delta = choice.get("delta") or {}
                if delta.get("content"):
                    content_parts.append(delta["content"])
                if delta.get("reasoning_content"):
                    reasoning_parts.append(delta["reasoning_content"])
                for tc in delta.get("tool_calls") or []:
                    idx = tc.get("index", 0)
                    entry = tool_call_map.setdefault(idx, {
                        "id": tc.get("id") or "", "type": tc.get("type") or "function",
                        "function": {"name": "", "arguments": ""},
                    })
                    if tc.get("id"):
                        entry["id"] = tc["id"]
                    fn = tc.get("function") or {}
                    if fn.get("name"):
                        entry["function"]["name"] += fn["name"]
                    if fn.get("arguments"):
                        entry["function"]["arguments"] += fn["arguments"]
        tool_calls = [tool_call_map[i] for i in sorted(tool_call_map)] or None
        return ("".join(content_parts), "".join(reasoning_parts),
                tool_calls, usage, finish_reason)

    # ---------- OpenAI 输出 ----------
    async def chat(self, body: dict) -> dict:
        account = self._pick_account()
        events = []
        async for obj in self._chat_events(body, account):
            events.append(obj)
        content, reasoning, tool_calls, usage, finish_reason = self._aggregate(events)
        model = normalize_model_name(body.get("model", self.default_model),
                                     self.default_model, self.aliases)
        message = {"role": "assistant", "content": content}
        if reasoning:
            message["reasoning_content"] = reasoning
        if tool_calls:
            message["tool_calls"] = tool_calls
        return {
            "id": make_chunk_id("workbuddy"),
            "object": "chat.completion",
            "created": int(time.time()),
            "model": body.get("model", model),
            "choices": [{"index": 0, "message": message,
                         "finish_reason": finish_reason or
                         ("tool_calls" if tool_calls else "stop")}],
            "usage": usage or {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        }

    async def stream(self, body: dict):
        account = self._pick_account()
        cid = make_chunk_id("workbuddy")
        created = int(time.time())
        model = body.get("model", self.default_model)
        role_sent = False

        def chunk(delta: dict, finish=None):
            nonlocal role_sent
            d = dict(delta)
            if not role_sent:
                d = {"role": "assistant", **d}
                role_sent = True
            return {
                "id": cid, "object": "chat.completion.chunk",
                "created": created, "model": model,
                "choices": [{"index": 0, "delta": d, "finish_reason": finish}],
            }

        yielded_content = False
        usage = None
        async for obj in self._chat_events(body, account):
            # 用量事件 (上游流尾补发, 由 _to_upstream_body 的 include_usage 触发):
            # 无 choices, 只带 usage —— 必须单独接住, 否则会被下面的
            # 「choices 为空 → 什么都不发」逻辑整段丢掉。
            if obj.get("usage"):
                usage = normalize_usage(obj["usage"])
            for choice in obj.get("choices", []):
                delta = choice.get("delta") or {}
                out = {}
                if delta.get("content"):
                    out["content"] = delta["content"]
                    yielded_content = True
                if delta.get("reasoning_content"):
                    out["reasoning_content"] = delta["reasoning_content"]
                if delta.get("tool_calls"):
                    out["tool_calls"] = delta["tool_calls"]
                if out:
                    yield chunk(out)
                if choice.get("finish_reason"):
                    yield chunk({}, finish=choice["finish_reason"])
        if not yielded_content:
            yield chunk({"content": ""}, finish="stop")
        # 用量尾块必须排在 finish_reason 块之后 (OpenAI 规范 + pi-ai 解析顺序):
        # 客户端据此计算上下文占用。缺失时按规范补 0 值, 保证「有请求就有尾块」。
        if wants_usage_in_stream(body):
            yield make_usage_chunk(
                cid, created, model,
                usage or {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0})
