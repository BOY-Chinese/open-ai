# -*- coding: utf-8 -*-
"""Provider 抽象基类: 所有逆向模型提供商实现此接口, 注册后即可统一对外服务"""
import asyncio
import logging
import os
import threading
import time
from abc import ABC, abstractmethod
from typing import AsyncGenerator

_net_retry_logger = logging.getLogger("openapi.net_retry")


class AccountHealth:
    """进程内账号运行态（invalid 标志）—— 账号管理页「真状态」的数据源。

    背景（2026-09-19 事故）：账号状态原先纯离线读 config，运行时失效
    （token/session 被上游判死）只体现在请求报错里，页面永远绿「启用」。
    本类让 provider 在请求路径上把「上游明确的鉴权拒绝」沉淀成可查状态，
    由 admin_api._provider_runtime_state 读取并合并进账号行。

    约定:
      - key 与 admin_api._account_id 的行 id 裸值一致
        (workbuddy* = userId, loomy = userid, trae = uid —— 后者在 node 侧)；
      - 线程安全: 标记发生在事件循环, 读取发生在 admin 线程；
      - ★ 铁律（trae 误报教训）: 只有上游**明确的鉴权拒绝**(401/403、
        业务码「未登录」、刷新凭据被拒)才允许 mark_invalid;
        网络异常/超时/5xx 一律不标记 —— 网络抖动不是账号死亡。
    """

    def __init__(self) -> None:
        self._invalid: dict[str, bool] = {}
        self._tokens: dict[str, str] = {}
        self._lock = threading.Lock()

    def mark_invalid(self, uid, reason: str = "") -> None:
        uid = str(uid or "")
        if not uid:
            return
        with self._lock:
            self._invalid[uid] = True
        if reason:
            import logging
            logging.getLogger("openapi.providers").warning(
                "账号运行态标记失效: uid=%s 原因=%s", uid, reason)

    def mark_ok(self, uid) -> None:
        uid = str(uid or "")
        if not uid:
            return
        with self._lock:
            self._invalid[uid] = False

    def is_invalid(self, uid) -> bool:
        return bool(self._invalid.get(str(uid or "")))

    def observe_token(self, uid, token) -> None:
        """记录账号当前凭据; 凭据发生变化（重新登录/续期写回）时自动解除失效。

        新凭据 = 新机会: 上一次的「已失效」判决是针对旧凭据的, 不能让
        换了新 token 的账号永远背着红牌 (trae 侧同款语义: 新 token 由
        健康检查重新验证)。
        """
        uid = str(uid or "")
        token = str(token or "")
        if not uid or not token:
            return
        with self._lock:
            old = self._tokens.get(uid)
            self._tokens[uid] = token
            if old is not None and old != token:
                self._invalid[uid] = False

    def clear_invalid(self, uid=None) -> int:
        """主动解除失效标记（「重新登录 / 重新连接」后的复位入口）。

        背景（2026-10-14 假断连事故）：失效标记活在**网关进程内存**里，而
        重新登录只写 config.json —— 两者之间原先没有任何通路。于是
        `observe_token` 的自动复位（凭据变了就撤牌）要等**下一发该通道的
        请求**跑过请求路径才生效；在那之前账号管理页一直挂着旧红牌，
        表现为「刚重新添加过，又显示断连」。

        本方法是与 trae `/v1/admin/reconnect`（healthCheck 里 `acc.invalid=false`）
        对等的、**通道无关**的主动清牌入口，供 admin_api 在以下时机调用：
          - 账号登录成功（loomy 短信登录 / 窗口登录脚本拉起后）
          - 用户点「重新连接账号」
          - 「刷新账号状态」

        uid 为 None 时清空全部（整通道复位）；returns 实际清掉的条数。

        ★ 语义边界: 这里只复位**标记**，不验证凭据。真正的有效性仍由下一次
        请求（或 trae 的健康检查）判定 —— 若凭据确实已死，请求路径会立刻
        重新 mark_invalid，页面再次标红。因此「主动清牌」不会掩盖真实故障，
        只会消除「凭据已换新但仍背旧红牌」的假红窗口。
        """
        with self._lock:
            if uid is None:
                n = sum(1 for v in self._invalid.values() if v)
                self._invalid.clear()
                return n
            key = str(uid or "")
            if not key:
                return 0
            was = bool(self._invalid.get(key))
            self._invalid[key] = False
            return 1 if was else 0

    def state(self) -> dict[str, bool]:
        with self._lock:
            return dict(self._invalid)


class Provider(ABC):
    """统一 OpenAI 兼容 Provider 接口。

    - chat(body): 非流式, 返回 OpenAI chat.completion 响应 dict
    - stream(body): 流式, 产出 OpenAI chat.completion.chunk dict (不含 [DONE])
    - body: 已解析的请求 dict (OpenAI 格式, 含 model/messages/stream/tools 等)
    """

    # 提供商唯一标识, 用于日志/错误信息
    name: str = "base"

    # 模型名特征: resolve 时按 (前缀/关键字) 路由到本 provider
    # 例: [("deepseek", "deepseek"), ("ds-", "deepseek")]
    model_hints: list[tuple[str, str]] = []

    def runtime_account_state(self) -> dict[str, bool]:
        """账号运行态 {uid: invalid}; 无健康跟踪的 provider 返回空表。

        admin_api 据此把「运行时已失效」的账号在账号管理页标红断连。
        """
        health = getattr(self, "_health", None)
        return health.state() if health is not None else {}

    def clear_account_runtime(self, uid=None) -> int:
        """复位运行时失效标记（「重新登录 / 重新连接 / 刷新」时调用）。

        与 runtime_account_state 互为逆操作，供 admin_api 在凭据更新后立即
        清掉旧红牌，消除「刚重新登录却仍显示断连」的假红窗口。

        uid=None 清空本通道全部标记；returns 实际清掉的条数。
        默认实现走 provider 的 `_health`（loomy / workbuddy* 均适用）；
        无健康跟踪的 provider 返回 0（安全空操作）。
        """
        health = getattr(self, "_health", None)
        if health is None:
            return 0
        return health.clear_invalid(uid)

    @abstractmethod
    def list_models(self) -> list[dict]:
        """返回 OpenAI 格式模型列表 [{id, object, owned_by}]"""
        ...

    @abstractmethod
    def normalize_model(self, model: str) -> str:
        """把请求中的模型名映射为 provider 内部模型标识"""
        ...

    @abstractmethod
    async def chat(self, body: dict) -> dict:
        """非流式对话, 返回完整 chat.completion dict"""
        ...

    @abstractmethod
    async def stream(self, body: dict) -> AsyncGenerator[dict, None]:
        """流式对话, yield 每个 chat.completion.chunk dict"""
        ...
        yield  # pragma: no cover


def make_chunk_id(prefix: str = "chatcmpl") -> str:
    import uuid
    return f"{prefix}-{uuid.uuid4().hex[:24]}"


def normalize_usage(usage) -> dict | None:
    """把上游 usage 归一化成 OpenAI 三段式, 保留全部附加字段。

    背景 (2026-10-10): 各上游 usage 形状不一 —— 腾讯系带一大票
    prompt_tokens_details/completion_tokens_details, loomy 额外带
    points_consumed, 个别通道可能缺 total_tokens。这里只保证
    prompt_tokens / completion_tokens / total_tokens 三个整数一定存在
    (缺失补 0 / 用两者之和), **其余字段原样保留** ——
    客户端 (pi-ai) 还要读 prompt_tokens_details.cached_tokens 算缓存命中,
    不能在这里裁剪。

    入参为空/非法时返回 None, 调用方据此决定是否发用量尾块。
    """
    if not isinstance(usage, dict) or not usage:
        return None
    out = dict(usage)

    def _int(v) -> int:
        try:
            return int(v or 0)
        except (TypeError, ValueError):
            return 0

    p = _int(out.get("prompt_tokens"))
    c = _int(out.get("completion_tokens"))
    out["prompt_tokens"] = p
    out["completion_tokens"] = c
    if out.get("total_tokens") in (None, ""):
        out["total_tokens"] = p + c
    else:
        out["total_tokens"] = _int(out.get("total_tokens"))
    return out


def wants_usage_in_stream(body: dict) -> bool:
    """客户端是否要求流式响应附带用量尾块 (OpenAI 的 stream_options)。

    按 OpenAI 规范, 只有 `stream_options.include_usage = true` 时才补发尾块。
    实测 pi-ai (deepseek-harness 的 LLM 适配层) 恒发该字段
    (`supportsUsageInStreaming` 默认 true), 因此这条判断不会挡住 DSH。
    """
    return bool((body.get("stream_options") or {}).get("include_usage"))


def make_usage_chunk(cid: str, created: int, model: str, usage: dict) -> dict:
    """构造流式响应末尾的「用量尾块」: choices 为空, 只带 usage。

    背景 (2026-10-10 修复): 各 provider 的 stream() 只转发 content /
    reasoning_content / tool_calls 增量, 上游在流尾补发的 usage 事件被整段
    丢弃 —— 客户端 (deepseek-harness / pi-ai) 因此永远读不到 prompt_tokens,
    无法计算上下文占用。本函数统一各通道的用量尾块形状。

    OpenAI 规范里 stream_options.include_usage 要求的正是
    「choices: [] + usage」的独立尾块 (排在带 finish_reason 的块之后),
    pi-ai 也按「先读 chunk.usage, 再取 choices[0]」的顺序解析, 因此
    空 choices 不会影响其内容聚合。
    """
    return {
        "id": cid, "object": "chat.completion.chunk",
        "created": created, "model": model,
        "choices": [], "usage": usage,
    }


def describe_net_exc(e: BaseException, prefix: str = "") -> str:
    """把异常转成「永不落空」的人类可读描述 (任何情况下都返回非空字符串)。

    背景 (2026-10-04 修复): workbuddy 流式传输中途被上游/链路 RST 时, httpx
    抛出的 ReadError/ReadTimeout **不带任何消息** (str(e) == ""), main.py 原本
    直接 str(e)[:300] 透传, 客户端只能看到 {"message":"","type":"upstream_error"}
    —— 完全无从排查。本函数对 httpx 网络层异常给出语义化中文描述, 其余异常
    兜底用异常类名。

    prefix: 可选上下文前缀 (如 "workbuddy 流式传输中断"), 最终形如
            "prefix: 语义说明 [httpx.ReadError: 原始消息]"
    """
    detail = str(e).strip()
    cls = f"{type(e).__module__}.{type(e).__name__}"
    hint = ""
    try:
        import httpx
        if isinstance(e, httpx.ReadTimeout):
            hint = "上游读超时 (迟迟等不到下一个数据包)"
        elif isinstance(e, httpx.ReadError):
            hint = "上游连接在传输中途被重置 (网络抖动/链路 RST)"
        elif isinstance(e, httpx.ConnectError):
            hint = "无法建立到上游的连接"
        elif isinstance(e, httpx.PoolTimeout):
            hint = "连接池获取连接超时"
        elif isinstance(e, httpx.RemoteProtocolError):
            hint = "上游未按 HTTP 协议收尾就断开"
        elif isinstance(e, httpx.WriteError):
            hint = "向上游发送请求数据失败"
    except Exception:  # noqa: BLE001 — httpx 缺席时退化为类名兜底, 不影响调用方
        pass
    if detail and hint:
        body = f"{hint} [{cls}: {detail}]"
    elif hint:
        body = f"{hint} [{cls}]"
    else:
        body = detail or cls
    return f"{prefix}: {body}" if prefix else body


# =====================================================================
# 上游「响应前就断开」的安全重试（2026-11-12 增补）
# =====================================================================
# 背景（2026-11-12 17:41–17:44 实录）：workbuddy 通道连续 3 次把整轮 agent
# turn 打死，客户端只看到
#   workbuddy: 上游未按 HTTP 协议收尾就断开
#   [httpx.RemoteProtocolError: Server disconnected without sending a response.]
# 抓时间线：三次 step 的空等时长分别是 124s / 24.8s / 16.6s，而同一通道正常
# 一步只要 3–6s；同期的 /v3/config（同 token、同主机）200 OK，请求体被拒时
# 上游会回 400/429 带业务码（11128/6004/6020）。也就是说：
#   **上游收下请求、排队/卡了一段，然后直接关 TCP，一个响应头都不给。**
# 而 httpx/httpcore 只在「TCP 连接建立失败」时自动重连（AsyncHTTPTransport
# 的 retries=2），协议层 EOF 一律不重试 —— 于是网关原样上抛，一次瞬断就报废
# 一整轮对话（用户只能手打「继续」）。
#
# 这类失败发生在**发出请求之后、还没收到第一块数据之前**：此时一个字节都还
# 没流给客户端，重发整单在语义上完全安全（不会重复输出、不会打乱工具调用）。
# 因此这里只在「本次尝试 yield 了 0 个 chunk」时才允许重试；一旦有内容吐出去
# 过，立刻原样抛给调用方（半截流不能重来，见 workbuddy._chat_events 的注释）。
#
# 可用环境变量微调：OPENAPI_NET_RETRY_ATTEMPTS（总次数，默认 3）、
# OPENAPI_NET_RETRY_DELAYS（逗号分隔秒数，默认 0,1.5,4）。
try:
    _NET_RETRY_ATTEMPTS = max(1, int(os.environ.get("OPENAPI_NET_RETRY_ATTEMPTS", "3")))
except ValueError:
    _NET_RETRY_ATTEMPTS = 3
try:
    _NET_RETRY_DELAYS = tuple(
        float(x) for x in os.environ.get("OPENAPI_NET_RETRY_DELAYS", "0,1.5,4").split(",")
        if x.strip() != "")
except ValueError:
    _NET_RETRY_DELAYS = (0.0, 1.5, 4.0)
if not _NET_RETRY_DELAYS:
    _NET_RETRY_DELAYS = (0.0,)

try:  # httpx 是硬依赖，但基类要保持「缺依赖也不炸」的习惯
    import httpx as _httpx
    import ssl as _ssl

    # ★ 2026-12-30: 加入 ssl.SSLError —— 实测 workbuddy-intl 偶发
    #   `[SSL: SSLV3_ALERT_BAD_RECORD_MAC]`（TLS 链路抖动），发生在收到响应头
    #   之前，属于可安全重发的连接级错误。
    _NET_RETRYABLE_EXC: tuple = (
        _httpx.RemoteProtocolError,   # 上游一个响应头都不给就断开（本文件的主角）
        _httpx.ReadError,             # 传输中途被 RST / 对端关闭
        _httpx.WriteError,            # 请求体还没写完就断了
        _httpx.ConnectError,          # 建连失败（DNS/TCP）
        _httpx.ReadTimeout,           # 迟迟等不到数据
        _httpx.ConnectTimeout,
        _httpx.WriteTimeout,
        _httpx.PoolTimeout,
        _ssl.SSLError,
    )
except Exception:  # noqa: BLE001
    _NET_RETRYABLE_EXC = ()


def is_prestart_net_error(e: BaseException) -> bool:
    """是否属于「上游在给出响应之前就断开」这类**可安全重发**的连接级错误。

    只认网络层异常白名单：LocalProtocolError（我们自己的协议错误）、
    业务错误、RuntimeError（已带文案的上游语义错误）都不在内。
    """
    return bool(_NET_RETRYABLE_EXC) and isinstance(e, _NET_RETRYABLE_EXC)


def _retry_delay(attempt: int) -> float:
    """第 attempt 次尝试（1 起）失败后要等多久。"""
    if not _NET_RETRY_DELAYS:
        return 0.0
    return _NET_RETRY_DELAYS[min(attempt - 1, len(_NET_RETRY_DELAYS) - 1)]


async def _close_quietly(agen) -> None:
    aclose = getattr(agen, "aclose", None)
    if aclose is None:
        return
    try:
        await aclose()
    except Exception:  # noqa: BLE001 — 关流失败不影响后面的重试
        pass


async def stream_with_net_retry(name: str, make_stream,
                                logger: logging.Logger | None = None):
    """包住 provider.stream()：未输出任何内容前遇到连接级断开就重试。

    :param name: 通道名（日志/报错文案用）
    :param make_stream: 无参工厂，返回新的异步生成器（每次重试必须新建，
                         否则会复用一个已死的生成器对象）
    :param logger: 可选 logger，默认 openapi.net_retry

    ★ 重试时用的是**新连接**：httpcore 在协议错误后会把该连接从池里摘掉，
      所以下一轮必然重新建连 —— 这正是我们要的（排除复用陈旧 keep-alive）。
    """
    log = logger or _net_retry_logger
    attempts = _NET_RETRY_ATTEMPTS
    for attempt in range(1, attempts + 1):
        agen = make_stream()
        yielded = 0
        started = time.monotonic()
        try:
            while True:
                try:
                    item = await agen.__anext__()
                except StopAsyncIteration:
                    return
                yielded += 1
                yield item
        except Exception as e:  # noqa: BLE001 — 分类后再决定重试/上抛
            elapsed = time.monotonic() - started
            if yielded == 0 and is_prestart_net_error(e) and attempt < attempts:
                delay = _retry_delay(attempt)
                log.warning(
                    "%s 上游在响应前断开: 第 %d/%d 次尝试, 空等 %.1f 秒后收到 EOF "
                    "(%s) —— %.1f 秒后换新连接重试",
                    name, attempt, attempts, elapsed, type(e).__name__, delay)
                await _close_quietly(agen)
                if delay > 0:
                    await asyncio.sleep(delay)
                continue
            if attempt > 1 and yielded == 0 and is_prestart_net_error(e):
                # 重试次数用尽：把「试过了几次」写进客户端能看到的那句话里
                raise RuntimeError(
                    f"{describe_net_exc(e)} (已自动重试 {attempt - 1} 次仍失败)") from e
            raise


async def call_with_net_retry(name: str, make_response,
                              logger: logging.Logger | None = None):
    """非流式路径的同款重试（请求还没拿到任何结果，重发同样安全）。"""
    log = logger or _net_retry_logger
    attempts = _NET_RETRY_ATTEMPTS
    for attempt in range(1, attempts + 1):
        started = time.monotonic()
        try:
            return await make_response()
        except Exception as e:  # noqa: BLE001
            elapsed = time.monotonic() - started
            if is_prestart_net_error(e) and attempt < attempts:
                delay = _retry_delay(attempt)
                log.warning(
                    "%s 上游在响应前断开(非流式): 第 %d/%d 次尝试, 空等 %.1f 秒后收到 EOF "
                    "(%s) —— %.1f 秒后重试",
                    name, attempt, attempts, elapsed, type(e).__name__, delay)
                if delay > 0:
                    await asyncio.sleep(delay)
                continue
            if attempt > 1 and is_prestart_net_error(e):
                raise RuntimeError(
                    f"{describe_net_exc(e)} (已自动重试 {attempt - 1} 次仍失败)") from e
            raise
    raise AssertionError("unreachable")  # pragma: no cover
