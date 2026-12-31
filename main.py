# -*- coding: utf-8 -*-
"""
Open-API — 统一 OpenAI 兼容聚合网关 (open-ai, 端口 8000)

聚合多个逆向提供商, 单端口对外提供标准 OpenAI 兼容 API。
当前注册的提供商 (providers/):
  * workbuddy      — 腾讯 WorkBuddy 网关 (copilot.tencent.com 内置 DeepSeek 等)
  * workbuddy-intl — WorkBuddy 国际版网关 (www.workbuddy.ai, wbie-* 模型)
  * trae           — TRAE 内嵌 Node 后端 (trae/server.js, 转发 18787, Work 积分通道, DeepSeek-V4-Flash-Official)
  * loomy          — 讯飞 Loomy 办公助手 (loomyad.xunfei.cn, lm-* 模型, 静态 apiKey)

端点:
  GET  /v1/models                 所有提供商模型列表
  POST /v1/chat/completions       对话(非流式 + 流式 + 工具调用)
  GET  /                          健康检查 + 提供商概览

鉴权: Authorization: Bearer <api_key> (config.json 的 api_key, 默认 open-api-key)

模型路由 (providers/__init__.py route_provider):
  模型名以 "lm-" 开头或含 "loomy"      → loomy provider (lm-<上游模型名>)
  模型名以 "tr-" 开头或含 "trae"      → trae provider (tr-<上游模型名>, Work 积分通道)
  模型名以 "wbie" 开头或含 "intl"     → workbuddy-intl provider (wbie-<上游模型名>)
  模型名含 "workbuddy" 或以 "wb-" 开头 → workbuddy provider
  其他 → 第一个 provider (workbuddy)

虚拟模型 Auto路由链 (auto_router.py):
  多条自定义路由链 (config.json auto_chain.chains, 每条链可自定义名称、
  链上模型逐个设超时)。model == "Auto路由链" (兼容历史名 "Auto路由连"/
  "Auto-mode") 时用第一条启用链; model == 某条启用链的名称时用该链。
  均按链内顺序做故障转移, 与上游内置 auto 别名无关。

模型列表: 三通道均每日自动同步上游 (/v1/models 无需改代码跟随上游更新)。
  国际版走 /v2/enterprises/personal/models 目录接口。
对外命名: trae 通道统一 tr- 前缀; workbuddy 通道统一 wb- 前缀; 国际版统一
wbie- 前缀 (另保留 auto / deepseek-chat / deepseek-reasoner 三个通用别名)。
历史裸名、wbai- 旧前缀与 custom-local: 前缀的请求仍兼容, 但不再出现在列表中。
"""
import asyncio
import collections
import json
import logging
import os
import re
import time

# 2026-12-31: 先于任何第三方 import 清理残留的环境变量代理(127.0.0.1:7897
# 死代理事故), 让本进程及其网络请求一律直连, 见 app_paths.ensure_direct_connect。
from app_paths import ensure_direct_connect as _ensure_direct_connect

_ensure_direct_connect()

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

from providers import build_providers, route_provider
from providers.base import (describe_net_exc, stream_with_net_retry,
                            call_with_net_retry)
from anthropic_api import (anthropic_to_openai, openai_to_anthropic,
                           openai_stream_to_anthropic, aggregate_stream)
from auto_router import (auto_chat, auto_stream, AutoExhausted,
                         resolve_auto_chain, load_auto_chains)
from image_util import normalize_request, upgrade_text_image_paths

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(name)s %(message)s")
logger = logging.getLogger("openapi")

from app_paths import ROOT as BASE_DIR, CONFIG_PATH  # 安装根: 见 app_paths.py


def load_config() -> dict:
    if os.path.exists(CONFIG_PATH):
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}


CONFIG = load_config()
API_KEY = CONFIG.get("api_key", "open-api-key")
HOST = CONFIG.get("host", "0.0.0.0")
PORT = int(CONFIG.get("port", 8000))

# 多 API 密钥: 兼容旧顶层 api_key + 新 api_keys 列表 (由 API 管理页维护)
# 每次请求实时读取 config.json —— 在 API 管理页创建/改名/删除后立即生效, 无需重启网关
def _valid_keys() -> set:
    try:
        cfg = load_config()
    except Exception:
        cfg = {}
    keys = {cfg.get("api_key") or API_KEY}
    for a in cfg.get("api_keys") or []:
        if a.get("key"):
            keys.add(a["key"])
    return keys

# 限速参数
MAX_REQ_PER_MIN = int(CONFIG.get("max_req_per_min", 30))

PROVIDERS = build_providers(CONFIG)

app = FastAPI(title="Open-API 聚合网关", version="1.0.0")

# ======================= 长任务流式稳定性 (2026-12-30) =======================
# 背景：Trae 里把网关当自定义模型（OpenAI 兼容）跑长任务时经常「断联」，实测：
#   1) WorkBuddy 大上下文首 token 可达 60s+，期间网关对客户端一个字节都不发
#      （上游的 `: heartbeat` 被 provider 解析层忽略），客户端/中间层易按空闲
#      超时掐断连接；
#   2) 重启/停止网关时监听端口立刻关闭，在途长任务的下一次模型调用直接
#      connection refused（Trae 报 `code=-102 connect_refused ... HTTP Status: 500`）。
# 处理：
#   - SSE 空闲超过 SSE_KEEPALIVE_SECONDS 时补发 `: keep-alive` 注释行保活；
#   - 记录在途流式请求数 activeStreams（`/` 暴露，bootstrap stop/restart 会等它归零）；
#   - 网关收到 Broker 关闭指令后先等在途流结束（有上限）再退出。
SSE_KEEPALIVE_SECONDS = float(os.environ.get("OPENAPI_SSE_KEEPALIVE", "15") or 15)
SHUTDOWN_DRAIN_SECONDS = float(os.environ.get("OPENAI_SHUTDOWN_DRAIN_SECONDS", "12") or 12)
_ACTIVE_STREAMS = 0


def _stream_begin() -> None:
    global _ACTIVE_STREAMS
    _ACTIVE_STREAMS += 1


def _stream_end() -> None:
    global _ACTIVE_STREAMS
    _ACTIVE_STREAMS = max(0, _ACTIVE_STREAMS - 1)


async def _sse_keepalive(source, interval: float = SSE_KEEPALIVE_SECONDS):
    """给 SSE 数据流补心跳注释行（`: keep-alive`），防止空闲断链。

    `source` 产出的是完整的 SSE 文本块（`data: {...}\\n\\n` 等）。超过
    `interval` 秒没有新数据时先发一条 SSE 注释（标准 SSE 解析器/OpenAI SDK
    都会忽略注释行），上游一有数据继续原样转发。
    """
    if interval <= 0:
        async for item in source:
            yield item
        return
    pending = asyncio.ensure_future(source.__anext__())
    try:
        while True:
            done, _ = await asyncio.wait({pending}, timeout=interval)
            if not done:
                yield ": keep-alive\\n\\n"
                continue
            try:
                item = pending.result()
            except StopAsyncIteration:
                return
            yield item
            pending = asyncio.ensure_future(source.__anext__())
    finally:
        if not pending.done():
            pending.cancel()
            try:
                await pending
            except BaseException:  # noqa: BLE001
                pass
        aclose = getattr(source, "aclose", None)
        if aclose is not None:
            try:
                await aclose()
            except Exception:  # noqa: BLE001
                pass


async def _tracked_sse(source):
    """在途流计数 + SSE 保活：包住产出 SSE 文本块的异步生成器。"""
    _stream_begin()
    try:
        async for item in _sse_keepalive(source):
            yield item
    finally:
        _stream_end()

# 模型每日自动刷新: 启动时强制拉取一次上游 /v3/config, 之后每 24h 拉一次。
# 拉取失败自动回退上次结果/静态表, 不影响网关启动与既有请求。
MODEL_REFRESH_INTERVAL = 86400  # 秒


def _normalize_body(body: dict) -> None:
    """请求体归一化 (阻塞, 调用方用 asyncio.to_thread 包住)。

    1) developer → system (所有 provider 生效)
    2) 图片引用 (本地路径 / http(s) URL / 残缺 data URI) → base64 data URI
    3) 文本里内嵌的本地图片路径 → 升级为真实图片块 (可选增强, 失败静默)
    4) 提示词净化已下沉到 workbuddy provider（见 providers/workbuddy.py）：
       只有该通道会做渠道校验，其他通道不再无谓改写产品名。

    全程 try/except: 归一化是「增强」, 绝不能因为它把正常请求打死 ——
    转不了的图片保持原样交下游, 由下游按自己的语义处理/报错。
    """
    try:
        normalize_request(body)
    except Exception as e:  # noqa: BLE001
        logger.warning("请求归一化失败 (已跳过, 不影响转发): %s", e)
    try:
        msgs = body.get("messages") if isinstance(body, dict) else None
        if isinstance(msgs, list):
            n = upgrade_text_image_paths(msgs)
            if n:
                logger.info("文本内嵌图片路径升级: %d 张", n)
    except Exception as e:  # noqa: BLE001
        logger.warning("文本图片路径升级失败 (已跳过): %s", e)


async def _refresh_workbuddy_models(force: bool = False):
    wb = PROVIDERS.get("workbuddy")
    if wb is not None and hasattr(wb, "refresh_models"):
        try:
            await wb.refresh_models(force=force)
        except Exception as e:  # noqa: BLE001
            logger.warning("workbuddy 模型刷新异常: %s", e)


async def _refresh_workbuddy_intl_models(force: bool = False):
    """国际版模型每日刷新 (走 /v2/enterprises/personal/models 目录接口)。"""
    intl = PROVIDERS.get("workbuddy-intl")
    if intl is not None and hasattr(intl, "refresh_models"):
        try:
            await intl.refresh_models(force=force)
        except Exception as e:  # noqa: BLE001
            logger.warning("workbuddy-intl 模型刷新异常: %s", e)


async def _refresh_trae_models(force: bool = False):
    tr = PROVIDERS.get("trae")
    if tr is not None and hasattr(tr, "sync_models"):
        try:
            await tr.sync_models(force=force)
        except Exception as e:  # noqa: BLE001
            logger.warning("trae 模型刷新异常: %s", e)


async def _refresh_loomy_models(force: bool = False):
    """Loomy 模型目录每日刷新 (上游 GET /models, token 头鉴权)。"""
    lm = PROVIDERS.get("loomy")
    if lm is not None and hasattr(lm, "sync_models"):
        try:
            await lm.sync_models(force=force)
        except Exception as e:  # noqa: BLE001
            logger.warning("loomy 模型刷新异常: %s", e)


async def _refresh_dynamic_models(force: bool = False):
    """遍历**所有**注册 provider，调用它自己的模型目录刷新钩子。

    ★ 为什么必须遍历而不是逐个点名（2026-10-22 修正）：原先这里写死了
      workbuddy / workbuddy-intl / 本地代理 / loomy 四条 —— 新增 Qoder CN /
      Qoder 国际 / CodeArts 三通道时**漏加了**，于是它们的模型目录从来没被拉过，
      界面一直显示 provider 内部的静态兜底目录（看起来就是「模型不对/变少」，
      静态表里 enable=false 的条目还会被再过滤一道，数量更少）。
      改为遍历 PROVIDERS 后，新通道只要实现 refresh_models / sync_models
      就自动纳入每日刷新，不会再因为「忘了改这里」而静默使用过期目录。
    """
    for pkey, prov in list(PROVIDERS.items()):
        fn = (getattr(prov, "refresh_models", None)
              or getattr(prov, "sync_models", None))
        if fn is None:
            continue
        try:
            await fn(force=force)
        except Exception as e:  # noqa: BLE001
            logger.warning("provider %s 模型刷新异常: %s", pkey, e)


async def _model_refresh_loop():
    """启动时先刷新, 之后每 24h 刷新一次（所有实现了刷新钩子的通道）。"""
    await _refresh_workbuddy_models(force=True)
    await _refresh_workbuddy_intl_models(force=True)
    await _refresh_trae_models()
    await _refresh_loomy_models()
    # 三新通道（Qoder CN / Qoder 国际 / CodeArts）以及将来任何新通道
    await _refresh_dynamic_models(force=True)
    while True:
        await asyncio.sleep(MODEL_REFRESH_INTERVAL)
        await _refresh_workbuddy_models()
        await _refresh_workbuddy_intl_models()
        await _refresh_trae_models()
        await _refresh_loomy_models()
        await _refresh_dynamic_models()
    await _refresh_loomy_models()
    while True:
        await asyncio.sleep(MODEL_REFRESH_INTERVAL)
        await _refresh_workbuddy_models()
        await _refresh_workbuddy_intl_models()
        await _refresh_trae_models()
        await _refresh_loomy_models()


@app.on_event("startup")
async def _startup_refresh():
    # 旧版顶层 api_key/api_key_name → 统一并入 api_keys（一次性，幂等）。
    # 必须在网关开始对外服务前完成，否则会出现「配置里有密钥、列表里没有」
    # 或反过来（空壳占位符被当成真密钥列出来）的不一致。
    try:
        import sys as _sys
        if os.path.join(BASE_DIR, "scripts") not in _sys.path:
            _sys.path.insert(0, os.path.join(BASE_DIR, "scripts"))
        import api_store  # type: ignore
        if api_store.ensure_api_keys():
            logger.info("已统一 API 密钥结构（顶层 api_key → api_keys，并保证至少一条可用）")
    except Exception as e:  # noqa: BLE001
        logger.warning("旧版 api_key 迁移失败（不影响启动）: %s", e)

    asyncio.create_task(_model_refresh_loop())
    logger.info("动态模型每日刷新任务已启动 (每 %d 秒)", MODEL_REFRESH_INTERVAL)


class SlidingWindowLimiter:
    def __init__(self, max_per_min: int):
        self.max_per_min = max_per_min
        self._stamps: collections.deque = collections.deque()
        self._lock = asyncio.Lock()

    async def allow(self) -> bool:
        if self.max_per_min <= 0:
            return True
        async with self._lock:
            now = time.monotonic()
            while self._stamps and now - self._stamps[0] > 60:
                self._stamps.popleft()
            if len(self._stamps) >= self.max_per_min:
                return False
            self._stamps.append(now)
            return True


limiter = SlidingWindowLimiter(MAX_REQ_PER_MIN)


def _check_auth(request: Request) -> str | None:
    auth = request.headers.get("authorization", "")
    if not auth.startswith("Bearer "):
        return "缺少 Authorization: Bearer <api_key>"
    if auth[7:].strip() not in _valid_keys():
        return "API Key 无效"
    return None


def require_auth(request: Request):
    """FastAPI 依赖形式的管理面鉴权（与 /v1/* 共用同一套密钥）。

    admin_api 的路由统一以此作为依赖注入，避免在 10+ 个端点上重复粘贴
    `_check_auth` 调用；鉴权失败直接 401，语义与既有端点一致。
    """
    err = _check_auth(request)
    if err:
        raise HTTPException(
            status_code=401,
            detail={"message": err, "type": "auth_error"},
        )


# ── 管理面路由（供桌面端调用）：账号 / 密钥 / 模型 / 积分 / 日志 ──
#
# ★ 先把本模块登记为 "main"，再导入 admin_api。
#
# 为什么必须这样（本机实测 bug 的根因）：
#   以脚本方式启动时 (`python main.py`)，本模块在 sys.modules 里的名字是
#   "__main__"，而不是 "main"。admin_api 内部写的是 `import main`，
#   于是 Python 会把整个网关**从头再导入一遍**，得到一个独立的模块对象和
#   **第二份 PROVIDERS**：
#     - Trae provider 的 _node_models 只会在启动 lifespan 里同步一次，
#       而那一次同步发生在 __main__ 那一份上；第二份的 _node_models 永远为空
#     - 结果 /v1/models 有 63 个 tr- 模型，/v1/admin/models 却只有 15 个
#       配置别名 -> 桌面端「积分倍率」列几乎全部匹配不到而显示 0
#   副作用还包括：FastAPI 应用、provider、限流器各被创建两次（内存与启动开销）。
#
# setdefault 保证「正常 import main」时不会覆盖已有的模块对象，两种启动方式
# 都指向同一份实例。
import sys as _sys  # noqa: E402

_sys.modules.setdefault("main", _sys.modules[__name__])

from admin_api import router as admin_router, setup_cors  # noqa: E402

# 打包后的 Tauri 应用运行在 tauri.localhost，与网关跨 origin，需放行 CORS
setup_cors(app)
app.include_router(admin_router, dependencies=[Depends(require_auth)])


@app.get("/")
async def root():
    return {
        "service": "Open-API 聚合网关",
        "version": "1.0.0",
        "providers": {name: p.list_models() for name, p in PROVIDERS.items()},
        "models": [m["id"] for p in PROVIDERS.values() for m in p.list_models()],
        "endpoints": ["GET /v1/models", "POST /v1/chat/completions"],
        "activeStreams": _ACTIVE_STREAMS,
    }


@app.get("/v1/models")
async def list_models(request: Request):
    err = _check_auth(request)
    if err:
        return JSONResponse({"error": {"message": err, "type": "auth_error"}}, status_code=401)
    data = []
    for p in PROVIDERS.values():
        data.extend(p.list_models())
    # Auto 路由链: 多条自定义路由链。每条启用且配置了模型的链, 以链名作为
    # 虚拟模型暴露 (客户端 model 填链名即调用该链)。
    # ★ 总名 "Auto路由链" 按 master 要求**不再列出**(2026-09-18); 但请求侧
    #   仍兼容总名/旧名 (resolve_auto_chain 把它们解析为第一条启用链)。
    chains = [c for c in load_auto_chains() if c.get("enabled", True) and c.get("models")]
    for _c in chains:
        data.append({"id": _c["name"], "object": "model", "created": 0,
                     "owned_by": "auto-chain"})
    return {"object": "list", "data": data}


# 上游业务码里含 401 的假象：Trae 的 **4011**(ABNORMAL_ACCOUNT_LIMIT) 等「端点级拒绝/
# 额度限制」被旧版 `"401" in msg` 误判成 401 认证失败，网关于是回 auth_error + HTTP 401，
# DSH 显示「API 密钥无效」，把用户引向重登（2026-12-28 排障）。
# 注意：Trae 的 1001/1002 才是真·认证失败（官方错误码表：认证错误，请重新登录），照旧算 auth。
_NOT_AUTH_CODES_RE = re.compile(
    r'"code"\s*:\s*\"?(4007|4008|4009|4010|4011|4012|4013|4015|4021|4026|5900000)\b'
    r"|\bcode=(4007|4008|4009|4010|4011|4012|4013|4015|4021|4026|5900000)\b",
    re.IGNORECASE,
)
_ENDPOINT_REJECT_RE = re.compile(r"access_rejected|access-rejected", re.IGNORECASE)
_AUTH_HINT_RE = re.compile(
    r"(?<!\d)401(?!\d)"
    r"|unauthenticated"
    r"|invalid token"
    r"|token expired"
    r"|not able to authenticate"
    r"|认证失败"
    r"|authentication failed",
    re.IGNORECASE,
)


def _looks_like_auth_error(msg: str) -> bool:
    """上游异常是否真属于「凭证失效/未认证」。

    只有真鉴权线索（HTTP 401 / unauthenticated / invalid token / 认证失败…）才算；
    命中 Trae 的限流/额度/端点拒绝业务码（4011 等）或 `access_rejected` 时一律不算，
    避免把「上游拒绝了这个端点」冒充成「API 密钥无效」。
    """
    text = str(msg or "")
    if _ENDPOINT_REJECT_RE.search(text):
        return False
    if _NOT_AUTH_CODES_RE.search(text):
        return False
    return bool(_AUTH_HINT_RE.search(text))


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    err = _check_auth(request)
    if err:
        return JSONResponse({"error": {"message": err, "type": "auth_error"}}, status_code=401)

    if not await limiter.allow():
        return JSONResponse(
            {"error": {"message": "请求过于频繁, 请稍后再试", "type": "rate_limit_error"}},
            status_code=429, headers={"Retry-After": "10"})

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": {"message": "请求体不是合法 JSON",
                                       "type": "invalid_request_error"}}, status_code=400)

    # ★ 视觉通道 + 角色归一化 (见《Trae视觉通道实现文档》§5.2/§5.3):
    #   developer→system 对所有 provider 生效 (Trae 上游只认 system, 原样传会报
    #   "the param is invalid"); 图片引用统一转 base64 data URI (Trae 只认这种形式)。
    #   含阻塞 IO (读盘/下载) → 必须丢线程, 否则冻结事件循环 → 前端误报「后端未启动」。
    await asyncio.to_thread(_normalize_body, body)

    model = body.get("model", "")

    # Auto 路由链: 多条自定义模型路由链 (总名 / 链名均可命中, 与平台内置 auto 无关)
    chain = resolve_auto_chain(model, PROVIDERS)
    if chain is not None:
        if not body.get("messages"):
            return JSONResponse({"error": {"message": "messages 不能为空",
                                           "type": "invalid_request_error"}}, status_code=400)
        stream_auto = bool(body.get("stream", False))

        async def run_auto_stream():
            try:
                async for kind, payload in auto_stream(route_provider, PROVIDERS, body, chain):
                    if kind == "meta":
                        continue
                    yield "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"
            except AutoExhausted as e:
                logger.warning("Auto 路由链「%s」全部模型失败: %s", chain.get("name"), e)
                err = {"error": {"message": f"Auto路由链「{chain.get('name')}」全部模型失败: {e}",
                                 "type": "upstream_error"}}
                yield "data: " + json.dumps(err, ensure_ascii=False) + "\n\n"
            except Exception as e:  # noqa: BLE001
                logger.exception("Auto 路由链流式失败")
                err = {"error": {"message": describe_net_exc(e)[:300],
                                 "type": "upstream_error"}}
                yield "data: " + json.dumps(err, ensure_ascii=False) + "\n\n"
            yield "data: [DONE]\n\n"

        if stream_auto:
            return StreamingResponse(_tracked_sse(run_auto_stream()),
                                     media_type="text/event-stream",
                                     headers={"Cache-Control": "no-cache",
                                              "X-Accel-Buffering": "no"})
        try:
            return JSONResponse(await auto_chat(route_provider, PROVIDERS, body, chain))
        except AutoExhausted as e:
            return JSONResponse({"error": {"message": f"Auto路由链「{chain.get('name')}」全部模型失败: {e}",
                                           "type": "upstream_error"}}, status_code=502)
        except Exception as e:  # noqa: BLE001
            logger.exception("Auto 路由链非流式失败")
            return JSONResponse({"error": {"message": describe_net_exc(e)[:300],
                                           "type": "upstream_error"}}, status_code=502)

    provider = route_provider(model, PROVIDERS)
    if provider is None:
        return JSONResponse({"error": {"message": "该模型提供商未配置或未注册, 请检查 config.json",
                                       "type": "provider_error"}}, status_code=503)
    if not body.get("messages"):
        return JSONResponse({"error": {"message": "messages 不能为空",
                                       "type": "invalid_request_error"}}, status_code=400)

    stream = bool(body.get("stream", False))

    async def run_non_stream():
        try:
            return JSONResponse(await call_with_net_retry(
                provider.name, lambda: provider.chat(body)))
        except Exception as e:
            logger.exception("provider %s 非流式失败", provider.name)
            msg = describe_net_exc(e, provider.name)[:300]
            if _looks_like_auth_error(msg):
                return JSONResponse({"error": {"message": msg, "type": "auth_error"}},
                                    status_code=401)
            return JSONResponse({"error": {"message": msg, "type": "upstream_error"}},
                                status_code=502)

    async def run_stream():
        try:
            # ★ 2026-11-12: 上游在「一个响应头都没给」之前就掐断连接属于可重发，
            #   交给 stream_with_net_retry 兜（已吐过内容则原样上抛，不会重复输出）。
            async for chunk_dict in stream_with_net_retry(
                    provider.name, lambda: provider.stream(body)):
                yield "data: " + json.dumps(chunk_dict, ensure_ascii=False) + "\n\n"
        except Exception as e:
            logger.exception("provider %s 流式失败", provider.name)
            err = {"error": {"message": describe_net_exc(e, provider.name)[:300],
                             "type": "upstream_error"}}
            yield "data: " + json.dumps(err, ensure_ascii=False) + "\n\n"
        yield "data: [DONE]\n\n"

    if stream:
        return StreamingResponse(_tracked_sse(run_stream()),
                                 media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache",
                                          "X-Accel-Buffering": "no"})
    return await run_non_stream()


# ======================= Anthropic Messages API 兼容端点 (/v1/messages) =======================
# 供 Claude Code / CC Switch 等 Claude 协议客户端使用。
# 请求走 x-api-key 或 Authorization: Bearer 鉴权; 模型名沿用 workbuddy-*/trae-* 路由规则。


@app.post("/v1/messages")
@app.post("/v1/v1/messages")  # 别名: 兼容客户端把 /v1 叠写的情况
async def anthropic_messages(request: Request):
    # 鉴权: 兼容 Anthropic 的 x-api-key 与 OpenAI 的 Authorization
    raw_key = request.headers.get("x-api-key") or ""
    if not raw_key:
        auth = request.headers.get("authorization", "")
        if auth.startswith("Bearer "):
            raw_key = auth[7:].strip()
    if raw_key not in _valid_keys():
        return JSONResponse(
            {"type": "error",
             "error": {"type": "authentication_error",
                       "message": "invalid x-api-key"}},
            status_code=401)

    if not await limiter.allow():
        return JSONResponse(
            {"type": "error",
             "error": {"type": "rate_limit_error",
                       "message": "请求过于频繁, 请稍后再试"}},
            status_code=429, headers={"Retry-After": "10"})

    try:
        body = await request.json()
    except Exception:
        return JSONResponse(
            {"type": "error",
             "error": {"type": "invalid_request_error",
                       "message": "请求体不是合法 JSON"}},            status_code=400)

    model = body.get("model", "")
    # 监控日志: 记录 Claude Code 请求特征 (system 长度/工具数)
    _sys = body.get("system") or ""
    if isinstance(_sys, list):
        _sys = "".join((b.get("text") or "") for b in _sys if isinstance(b, dict))
    logger.info("[anthropic] model=%s system_len=%d tools=%d",
                model, len(_sys), len(body.get("tools") or []))
    provider = route_provider(model, PROVIDERS)
    if provider is None:
        return JSONResponse(
            {"type": "error",
             "error": {"type": "provider_error",
                       "message": "该模型提供商未配置或未注册(注意: 账号需先在 open-ai 桌面端「账号管理」页添加并登录)"}},
            status_code=503)

    oa_body = anthropic_to_openai(body)
    # Anthropic 图片是 source.base64/base64 形态, 转成 OpenAI image_url 后同样过一遍
    # 归一化 (补 media_type / 处理 url 形态), 与 /v1/chat/completions 行为一致。
    await asyncio.to_thread(_normalize_body, oa_body)
    stream = bool(body.get("stream"))

    async def run_anthropic_stream():
        try:
            async for sse in openai_stream_to_anthropic(
                    stream_with_net_retry(provider.name,
                                          lambda: provider.stream(oa_body)), model):
                yield sse
        except Exception as e:
            logger.exception("anthropic 流式失败")
            yield "event: error\ndata: " + json.dumps(
                {"type": "error",
                 "error": {"type": "api_error",
                           "message": describe_net_exc(e, provider.name)[:300]}},
                ensure_ascii=False) + "\n\n"

    if stream:
        return StreamingResponse(_tracked_sse(run_anthropic_stream()),
                                 media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache",
                                          "X-Accel-Buffering": "no"})

    # 非流式: 走流式通道聚合 (规避 trae 上游非流式挂起问题)
    try:
        oa_resp = await call_with_net_retry(
            provider.name, lambda: aggregate_stream(provider.stream(oa_body)))
        oa_resp["model"] = model
    except Exception as e:
        logger.exception("anthropic 非流式失败")
        return JSONResponse(
            {"type": "error",
             "error": {"type": "api_error",
                       "message": describe_net_exc(e, provider.name)[:300]}},
            status_code=502)
    return openai_to_anthropic(oa_resp, model)


# ★ 重载后的异步补刷任务引用（不持有引用会被 GC 提前回收，任务随即消失）
_RELOAD_REFRESH_TASKS: set = set()


@app.post("/v1/admin/reload-providers")
async def reload_providers(request: Request):
    """重新加载 config.json 并重建所有 provider（配置变更后热更新）。

    ★ 什么时候必须调它（2026-10 补记）：三新通道（Qoder CN/Qoder/CodeArts）
      与 workbuddy 系一样，**有账号才注册**（避免未登录时把静态模型目录挂上
      /v1/models）。因此「第一次添加某通道账号」这件事，光写 config.json 是不够的 ——
      进程里根本没有那个 provider 实例，模型列表为空、请求路由返回 None，
      用户看到的就是「加了账号但用不了」，只能重启网关。
      现在前端在**一次登录跟随结束后**自动调本端点，六个通道一视同仁。

    ★ 旧实例的 httpx.AsyncClient 会被顺手关掉：本端点可被反复调用（每次登录一次），
      只替换字典而不关闭旧客户端会按次泄漏连接池。关闭是 best-effort ——
      失败只记日志，绝不影响重载本身（重载的意义是让新配置立刻生效）。
    """
    global PROVIDERS, CONFIG
    old_providers = PROVIDERS
    old_keys = list(old_providers.keys())
    try:
        CONFIG = load_config()
        PROVIDERS = build_providers(CONFIG)
    except Exception as e:  # noqa: BLE001
        logger.exception("provider 重载失败")
        return JSONResponse({"status": "error", "message": str(e)}, status_code=500)
    closed = 0
    for name, prov in (old_providers or {}).items():
        if prov is PROVIDERS.get(name):
            continue          # 同一实例（如未变更的通道）不能关，否则会打断在途请求
        closer = getattr(prov, "close", None)
        if closer is None:
            continue
        try:
            res = closer()
            if asyncio.iscoroutine(res):
                await res
            closed += 1
        except Exception as e:  # noqa: BLE001
            logger.warning("关闭旧 provider %s 失败（不影响重载）: %s", name, e)
    logger.info("provider 已重新加载: %s -> %s（关闭旧实例 %d 个）",
                old_keys, list(PROVIDERS.keys()), closed)
    # ★ P1 (2026-11-02 事故修复): 重建后的实例 _upstream_models / 动态别名是空的，
    #   而每日自动刷新的间隔是 MODEL_REFRESH_INTERVAL=86400s —— 这中间新实例
    #   只能用静态 MODEL_ALIASES 归一化；未登记的名字（如 wb-deepseek-v4.1-flash）
    #   会把本地展示前缀原样发给上游 → 腾讯回
    #   `HTTP 400 {"code":11102,"msg":"model [...] service info not found"}`。
    #   实锤：11-02 13:46:22 reload → 15:26 起连续 11102；手动 models/refresh 后
    #   立即恢复。因此重载后**必须**补刷一次模型目录。
    #   异步 create_task：登录跟随流程在等这个响应，串行 await 会把它拖到
    #   数十秒（每个通道都要联网拉目录）；失败也只记日志，绝不影响重载本身。
    #   与 P3 的磁盘缓存配合：缓存兜住「刷新尚未完成」这段空窗，本刷新兜住时效。
    if PROVIDERS:
        task = asyncio.create_task(
            _refresh_dynamic_models(force=True), name="reload-providers-model-refresh")
        _RELOAD_REFRESH_TASKS.add(task)
        task.add_done_callback(_RELOAD_REFRESH_TASKS.discard)
        logger.info("provider 重载后已排入模型目录补刷（异步，不阻塞本次响应）")
    return {"status": "ok", "providers": list(PROVIDERS.keys()),
            "previous": old_keys, "closed": closed}


def _run_gateway():
    """网关本体 (uvicorn)。--from-broker 时额外挂 IPC 心跳 + 优雅退出协议。"""
    import sys
    import uvicorn

    from ipc import HeartbeatClient

    print("=" * 60)
    print("  Open-API 聚合网关 (open-ai)")
    print(f"  http://{HOST}:{PORT}/v1/chat/completions")
    print(f"  API Key: {API_KEY}")
    print(f"  Providers: {list(PROVIDERS.keys())}")
    print("=" * 60)

    config = uvicorn.Config(app, host=HOST, port=PORT, log_level="info")
    server = uvicorn.Server(config)

    # ---- Broker 托管模式: IPC 心跳 + 优雅退出协议 ----
    # 由 app_runtime.py (Broker) 以 --from-broker 启动时启用:
    #   - 每 10s 向 Broker 心跳 (断管自动重连)
    #   - 收到 shutdown 指令 → uvicorn 优雅退出 (完成在途请求)
    heartbeat = None
    if "--from-broker" in sys.argv:
        def _on_broker_shutdown(msg):
            reason = (msg or {}).get("reason", "")
            logger.warning(
                "[ipc] 收到 Broker 关闭指令: %s — 等待 %d 个在途流结束(最多 %.0fs)后优雅退出",
                reason, _ACTIVE_STREAMS, SHUTDOWN_DRAIN_SECONDS)

            # 2026-12-30: 不再立刻 should_exit —— 在途的长任务流（Trae 自定义模型
            # 一轮可达数十秒）先让它跑完，避免被半路掐断变成客户端「断联」。
            # 上限 SHUTDOWN_DRAIN_SECONDS 小于 Broker 的优雅退出等待（15s），
            # 保证进程能在 Broker 强杀前自行退出。
            import threading

            def _drain_and_exit():
                deadline = time.time() + max(0.0, SHUTDOWN_DRAIN_SECONDS)
                while time.time() < deadline and _ACTIVE_STREAMS > 0:
                    time.sleep(0.3)
                if _ACTIVE_STREAMS > 0:
                    logger.warning("[ipc] 仍有 %d 个在途流，等待超时，继续退出",
                                   _ACTIVE_STREAMS)
                server.should_exit = True

            threading.Thread(target=_drain_and_exit,
                             name="gateway-drain", daemon=True).start()
        try:
            heartbeat = HeartbeatClient(role="gateway", port=PORT,
                                        on_shutdown=_on_broker_shutdown)
            heartbeat.start()
        except Exception as e:  # noqa: BLE001
            logger.warning("[ipc] 心跳客户端启动失败 (继续独立运行): %s", e)

    try:
        server.run()
    finally:
        if heartbeat:
            try:
                heartbeat.stop(reason="gateway exit")
            except Exception:
                pass


def _run_broker():
    """Broker 本体 (进程监督 + 定时任务 + IPC 服务端)。

    ★ 为什么 Broker 要能跑在**网关进程**里 (而不仅是 open-ai-daemon.exe):
      exe 打包方案下, 子进程是「品牌化 exe + 一个脚本路径参数」启动的
      (见 app_runtime.SUPERVISED / bootstrap.spawn_broker, 两处都写死了
      `<脚本>.py` 路径)。这种启动方式在源码安装里成立, 在 exe 安装里不成立 ——
      安装目录只有 exe, 没有那些 .py。于是网关必须能被当作"脚本"启动:
        open-ai-gateway.exe <安装根>\\main.py --broker
      参数里的路径只是路由标记, 真正跑的是 exe 里打包好的模块。

    单实例: daemon.py 内已有 mutex + 状态文件双保险, 重复拉起是空操作。
    存活语义: 本函数返回前不退出 —— 进程活着 = Broker 活着, 退出 = 全树清空。
    """
    import daemon
    try:
        daemon.main()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    import sys
    if "--broker" in sys.argv:
        _run_broker()
    else:
        _run_gateway()

