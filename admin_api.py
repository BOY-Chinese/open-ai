# -*- coding: utf-8 -*-
"""admin_api.py — 管理面 REST 路由（供桌面端 / 第三方工具调用）

设计原则
--------
* **不重复实现业务逻辑**：账号读写复用 ``scripts/account_manager`` 与
  ``scripts/api_store``，积分/流水复用 ``scripts/credits_api``，
  模型列表直接取运行中的 provider 实例。
* **读写分离**：所有 GET 只读本地 ``config.json`` / ``usage_history.db``，
  不发上游网络请求（毫秒级返回）；需要联网的动作（拉积分、重连）一律走
  POST，由前端显式触发并展示 loading。
* **阻塞隔离**：这些模块都是同步实现（文件 IO + sqlite），故统一经
  ``asyncio.to_thread`` 下放到线程池，绝不阻塞 FastAPI 事件循环。
* **鉴权**：复用网关既有的 ``Authorization: Bearer <api_key>`` 校验，
  与 /v1/* 同一套密钥，不额外引入凭据。

挂载方式（main.py）::

    from admin_api import router as admin_router
    app.include_router(admin_router)
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
import threading
import time
import urllib.request
from typing import Any

import httpx
from fastapi import APIRouter, Body, HTTPException

logger = logging.getLogger("openapi.admin")

router = APIRouter(prefix="/v1/admin", tags=["admin"])

from app_paths import ROOT as BASE, CONFIG_PATH  # 安装根: 见 app_paths.py


def _update_repo() -> str:
    """发布仓库（owner/repo），「检查更新」据此查 latest release。

    取值优先级: 环境变量 OPEN_AI_UPDATE_REPO > version.py 的 UPDATE_REPO >
    占位值。**不把某个人的 GitHub 账号写死在业务代码里** —— 那是发布者的
    身份信息, 换了 fork/组织就要改代码。取不到时检查更新会失败但不会崩,
    只报「无更新」(见 check_update 的兜底)。
    """
    env = (os.environ.get("OPEN_AI_UPDATE_REPO") or "").strip()
    if env:
        return env
    try:
        import sys as _sys
        if BASE not in _sys.path:
            _sys.path.insert(0, BASE)
        from version import UPDATE_REPO as _r  # type: ignore
        if _r:
            return str(_r).strip()
    except Exception:  # noqa: BLE001
        pass
    return "owner/open-ai"


UPDATE_REPO = _update_repo()


def _update_channel() -> str:
    """更新通道（dev / portable），决定在 release assets 里挑哪个安装包。"""
    try:
        if BASE not in sys.path:
            sys.path.insert(0, BASE)
        from version import UPDATE_CHANNEL as _c  # type: ignore
        return str(_c or "dev").strip() or "dev"
    except Exception:  # noqa: BLE001
        return "dev"


UPDATE_CHANNEL = _update_channel()


def _app_version() -> str:
    """当前版本号（读不到时返回 unknown，绝不写死常量）。"""
    try:
        if BASE not in sys.path:
            sys.path.insert(0, BASE)
        from version import APP_VERSION  # type: ignore
        return str(APP_VERSION or "unknown")
    except Exception:  # noqa: BLE001
        return "unknown"


# ─────────────────────── 一键更新：版本比较 / 安装包匹配 ───────────────────────
#
# ★ 为什么需要「版本比较」而不是简单的 `latest != current`：
#   原实现用**字符串不等**判定更新（`has = latest != APP_VERSION`），于是
#   ① 发布通道 tag 是 `v3.1` 而本机 APP_VERSION 是 `local-v3.1` → 恒判「有更新」，
#      用户点一次下载一次，装完还是同一个版本；
#   ② 上游比本机旧（或本地是 dev 而 release 是 portable）同样判「有更新」，
#      一键更新会**降级覆盖**用户手上的新版本。
#   现改为提取数字段做真比较（见 _version_tuple / _is_newer）。

_VERSION_NUM_RE = re.compile(r"\d+")


def _version_tuple(text: Any) -> tuple:
    """把版本串归一化成可比较的数字元组。

    只取数字段并去掉末尾的 0：`v3.1` / `dev-v3.1` / `3.1.0` 全部得到 (3, 1)，
    从而「发布通道 tag」与「本机定制版本号」能正确对齐；`v3.10` → (3, 10)
    也天然大于 `v3.9`（字符串比较会得到相反的错误结论）。
    """
    nums = [int(x) for x in _VERSION_NUM_RE.findall(str(text or ""))]
    while nums and nums[-1] == 0:
        nums.pop()
    return tuple(nums)


def _is_newer(latest: Any, current: Any) -> bool:
    """latest 是否**严格新于** current（同版本、更旧版本一律 False）。"""
    a, b = _version_tuple(latest), _version_tuple(current)
    if not a or not b:
        return False          # 任一侧解析不出数字 → 不敢断言有更新
    return a > b


def _pick_asset(assets: list, channel: str) -> dict | None:
    """在 release assets 中按通道精确匹配安装包。

    匹配规则（与 README 的承诺一致）：
      1. 文件名含 `installer`（只认安装包，不认 sha256 / 说明文件）；
      2. 文件名含通道关键词（dev → `dev`；portable → `portable`）；
      3. 都命中时取第一个 —— release 里同名资产只会有一个。
    取不到返回 None，由调用方明确报错，**绝不回落到「随便下一个」**：
    给 portable 用户下 dev 包等于装上一个跑不起来的版本。
    通道为空同样返回 None —— 「没有通道」不是「dev 通道」，
    兜底默认值只该出现在 `_update_channel()` 这一处。
    """
    ch = (channel or "").strip().lower()
    if not ch:
        return None
    for a in assets or []:
        name = str((a or {}).get("name") or "").lower()
        if "installer" in name and ch in name and name.endswith(".exe"):
            return a
    return None


def _fetch_latest_release() -> dict:
    """查 GitHub 最新 release（返回 {tag, assets, error}，失败不抛）。"""
    url = "https://api.github.com/repos/%s/releases/latest" % UPDATE_REPO
    req_ = urllib.request.Request(
        url, headers={"Accept": "application/vnd.github+json",
                      "User-Agent": "open-ai-gateway"})
    try:
        with urllib.request.urlopen(req_, timeout=10) as resp:  # noqa: S310
            data = json.loads(resp.read().decode("utf-8", "replace"))
        return {"tag": data.get("tag_name") or "",
                "assets": data.get("assets") or [], "error": ""}
    except Exception as e:  # noqa: BLE001
        logger.info("查询 release 失败: %s", e)
        return {"tag": "", "assets": [], "error": str(e)}


# 更新包落盘目录：`data/updates/`（随安装目录走，卸载时一并清理）
UPDATE_DIR = os.path.join(BASE, "data", "updates")

# 单次下载的进度状态（进程内共享）。
#
# ★ 为什么用模块级状态而不是让前端自己下载：
#   安装包 34MB（portable 400MB），浏览器 fetch 到内存再落盘既慢又吃内存；
#   且 UAC 提权必须由**本机进程**发起，浏览器里做不到。故下载放后端，
#   前端只轮询进度、点确认。
#
# ★ 相位只覆盖「下载」这一件事，**不含安装**：
#   安装是桌面端经 Tauri 命令 `install_update` 发起的（见 Rust lib.rs），
#   外部工具根本调不到它，所以「launching / 安装完成回报」这类相位没有
#   任何生产者 —— 与其留一个永远为空的空壳，不如让状态机只管下载。
#   安装过程中的「等待安装程序」由前端本地状态表达（见 UpdateDialog）。
_UPDATE_LOCK = threading.Lock()
_UPDATE_STATE: dict = {
    "phase": "idle",       # idle | downloading | ready | error
    "percent": 0.0,
    "received": 0,
    "total": 0,
    "version": "",
    "path": "",
    "error": "",
    "ts": 0.0,
}


def _update_state_set(**kw) -> None:
    with _UPDATE_LOCK:
        _UPDATE_STATE.update(kw)
        _UPDATE_STATE["ts"] = time.time()


def _update_state_get() -> dict:
    with _UPDATE_LOCK:
        return dict(_UPDATE_STATE)


def _download_installer(url: str, dest: str, version: str) -> None:
    """后台线程：下载安装包到 data/updates/ 并更新进度状态。

    ★ 先写 `.part` 再原子改名：中途断网 / 用户关掉网关时，目录里留下的
      是半个 `.part`，而不是一个**看起来完整、运行起来报错**的 exe。
    """
    tmp = dest + ".part"
    try:
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        req_ = urllib.request.Request(
            url, headers={"User-Agent": "open-ai-gateway"})
        with urllib.request.urlopen(req_, timeout=60) as resp:  # noqa: S310
            total = int(resp.headers.get("Content-Length") or 0)
            done = 0
            _update_state_set(phase="downloading", percent=0.0, received=0,
                              total=total, version=version, path=dest,
                              error="")
            with open(tmp, "wb") as f:
                while True:
                    chunk = resp.read(262144)
                    if not chunk:
                        break
                    f.write(chunk)
                    done += len(chunk)
                    pct = (done / total * 100.0) if total else 0.0
                    _update_state_set(received=done, percent=round(pct, 1))
        # 字节数对不上（服务端 Content-Length 与实际不符）视为失败
        if total and os.path.getsize(tmp) != total:
            raise RuntimeError("下载不完整：收到 %d 字节，应为 %d"
                               % (os.path.getsize(tmp), total))
        os.replace(tmp, dest)
        _update_state_set(phase="ready", percent=100.0,
                          received=os.path.getsize(dest),
                          total=os.path.getsize(dest))
        logger.info("更新包下载完成: %s", dest)
    except Exception as e:  # noqa: BLE001
        try:
            if os.path.isfile(tmp):
                os.remove(tmp)
        except Exception:  # noqa: BLE001
            pass
        _update_state_set(phase="error", error=str(e))
        logger.warning("更新包下载失败: %s", e)


# 通道键（对外） → config.json providers 段键（对内）
CHANNEL_TO_PROVIDER = {
    "Trae": "trae",
    "WorkBuddy": "workbuddy",
    "WorkBuddy_IE": "workbuddy_intl",
    "Loomy": "loomy",
    # 2026-10 新增三通道（Qoder 国内/国际 + 华为云 CodeArts）
    "QoderCN": "qoder_cn",
    "QoderIntl": "qoder_intl",
    "CodeArts": "codearts",
    # 2026-12 新增：华为 DevEco Code（CodeGenie 内置模型，dv- 前缀）
    "Deveco": "deveco",
    # 2026-12 新增：京东 JoyCode（彩网关，jc- 前缀）
    "JoyCode": "joycode",
}

# 通道键（对外） → 流水库 gain/usage 表的 platform 键
#
# ★ 与 CHANNEL_TO_PROVIDER 是**两套不同的映射**，不要合并：
#   前者指向 config.json 的段名（workbuddy_intl 用下划线），
#   后者指向 credits_api.PLATFORMS 的稳定 key（同样是 workbuddy_intl，
#   但 Trae 是小写 'trae' 而非 'Trae'）。历史上把两者混用会让
#   「按通道查流水」静默返回空结果。
#
# Loomy 已接入流水库（usage_collector.collect_loomy / loomy_gains，
# credits_api.PLATFORMS 有 'loomy' 键）。
CHANNEL_TO_PLATFORM = {
    "Trae": "trae",
    "WorkBuddy": "workbuddy",
    "WorkBuddy_IE": "workbuddy_intl",
    "Loomy": "loomy",
    "QoderCN": "qoder_cn",
    "QoderIntl": "qoder_intl",
    "CodeArts": "codearts",
    # 2026-12 新增：DevEco Code（每日 5 亿 token 共享池，无签到/无积分）
    "Deveco": "deveco",
    # 2026-12 新增：京东 JoyCode（套餐积分，无签到）
    "JoyCode": "joycode",
}

# 周视图（/credits/week）每日堆叠柱的**通道骨架**。
#
# ★★ 2026-10-24 修：这里原先是**写死的四个通道**（trae / WorkBuddy / WorkBuddy 国际 / Loomy），
#    漏掉了 2026-10 新增的三个。后果：`/credits/week` 里 `ch in daily[day]`
#    判定为假 → **Qoder CN / Qoder / CodeArts 的流水被静默丢弃** ——
#    「每周情况」永远没有它们的柱子（前端 chart.ts 其实早就配好了这三个，
#    所以是纯后端漏项，界面上看起来像「这三家没数据」）。
#    教训：这种「另一个地方又写了一遍清单」最容易漏一处；
#    现在改成**从单一来源推导**，并用测试锁死（tests/test_credits_week_channels.py）。
WEEK_CHANNELS = tuple(CHANNEL_TO_PLATFORM.keys())

# provider 注册键 → 对外通道名
#   注意 workbuddy_intl provider 在注册表里的键是 'workbuddy-intl'（连字符），
#   与 config 段键 'workbuddy_intl'（下划线）不同，两种写法都要能映射到
#   WorkBuddy_IE —— 否则前端 CHANNEL_META[undefined] 会直接崩溃。
PROVIDER_TO_CHANNEL = {
    "trae": "Trae",
    "workbuddy": "WorkBuddy",
    "workbuddy_intl": "WorkBuddy_IE",
    "workbuddy-intl": "WorkBuddy_IE",
    "workbuddyintl": "WorkBuddy_IE",
    "loomy": "Loomy",
    "qoder_cn": "QoderCN",
    "qoder-cn": "QoderCN",
    "qodercn": "QoderCN",
    "qoder_intl": "QoderIntl",
    "qoder-intl": "QoderIntl",
    "qoderintl": "QoderIntl",
    "codearts": "CodeArts",
    "deveco": "Deveco",
    "joycode": "JoyCode",
}

# 归一化：把任何来源的通道写法收敛到对外值
CHANNEL_ALIASES = {
    "trae": "Trae",
    "workbuddy": "WorkBuddy",
    "workbuddy_ie": "WorkBuddy_IE",
    "workbuddyie": "WorkBuddy_IE",
    "workbuddy_intl": "WorkBuddy_IE",
    "workbuddy-intl": "WorkBuddy_IE",
    "intl": "WorkBuddy_IE",
    "loomy": "Loomy",
    # 2026-10 新增三通道（多种写法都收敛到对外值）
    "qodercn": "QoderCN",
    "qoder_cn": "QoderCN",
    "qoder-cn": "QoderCN",
    "qdc": "QoderCN",
    "qoderintl": "QoderIntl",
    "qoder_intl": "QoderIntl",
    "qoder-intl": "QoderIntl",
    "qoder": "QoderIntl",
    "qd": "QoderIntl",
    "codearts": "CodeArts",
    "ca": "CodeArts",
    "huawei": "CodeArts",
    # 2026-12 新增 DevEco Code（dv- 前缀）
    "deveco": "Deveco",
    "deveco_code": "Deveco",
    "deveco-code": "Deveco",
    "dv": "Deveco",
    # 2026-12 新增 JoyCode（jc- 前缀）
    "joycode": "JoyCode",
    "joycode_desktop": "JoyCode",
    "jc": "JoyCode",
}


def normalize_channel(value: str | None) -> str:
    """把任意通道写法归一化为 Trae / WorkBuddy / WorkBuddy_IE。

    未知值原样返回（便于排查），但模型端点会把它映射到上述三值之一。
    """
    v = (value or "").strip()
    return CHANNEL_ALIASES.get(v.lower(), v)

# 对外模型名前缀（与各 provider 实现保持一致）
# Loomy v3.1 起对外前缀 lm-；倍率表同时登记 loomy- 历史前缀，两种写法都能匹配
CHANNEL_PREFIX = {
    "Trae": "tr-",
    "WorkBuddy": "wb-",
    "WorkBuddy_IE": "wbie-",
    "Loomy": "lm-",
    # 2026-10 新增三通道（与 providers 里的 PREFIX 必须逐字一致）
    "QoderCN": "qdc-",
    "QoderIntl": "qd-",
    "CodeArts": "ca-",
    "Deveco": "dv-",
    "JoyCode": "jc-",
}

# Loomy 历史前缀（v3.0 对外名），请求与倍率匹配仍兼容
LOOMY_LEGACY_PREFIX = "loomy-"

# 账号积分余额的内存缓存：{accountId: {credits, workCredits}}
#   GET  只读这里（毫秒级，不联网）
#   POST /accounts/credits/refresh 才真正请求上游并回填
# 进程重启即失效——这是有意的：余额是易变数据，不做跨进程持久化。
_CREDIT_CACHE: dict[str, dict] = {}
_CREDIT_CACHE_TS: float = 0.0

# 登录脚本句柄：{channel: Popen}
#
# 为什么要留句柄：登录脚本是 fire-and-forget 拉起的，但桌面端要把它的输出
# **实时**贴进操作日志（v2.3 GUI 的 `_subprocess_stream` 就是这么做的）。
# 判断「脚本还在跑吗」需要一个句柄 —— 否则只能靠猜（比如看日志文件 mtime），
# 那种推断在「用户把浏览器晾在一边十分钟」时必然误判。
# 进程重启会丢掉句柄：此时 /accounts/login/log 会返回 running=False，
# 前端停止跟随但已读到的输出仍在，不影响使用。
_LOGIN_PROCS: dict[str, Any] = {}


async def _in_thread(fn, *args, **kwargs):
    """把同步实现下放线程池，避免阻塞事件循环。"""
    return await asyncio.to_thread(fn, *args, **kwargs)


# ─────────────────────────── config.json 读写 ───────────────────────────

def _read_config() -> dict:
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:  # noqa: BLE001
        logger.error("读取 config.json 失败: %s", e)
        return {}


def _write_config(cfg: dict) -> None:
    """原子写入（先写临时文件再替换），避免半截文件损坏配置。"""
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CONFIG_PATH)


def _now() -> float:
    return time.time()


# ─────────────────────────── 账号 ───────────────────────────

def _account_id(channel: str, acc: dict, idx: int) -> str:
    """稳定 id：优先 uid/userId，其次账号名，最后序号。

    Loomy 账号的字段是小写 userid（讯飞协议），一并纳入。
    """
    raw = str(acc.get("uid") or acc.get("userId") or acc.get("userid")
              or acc.get("name") or idx)
    return f"{channel}:{raw}"


def _account_status(acc: dict) -> str:
    """三态：enabled / disabled / disconnected。

    连接态判定依据（不联网）：有可用于上游调用的凭据即视为已连接。
      trae        → token
      workbuddy*  → accessToken 或 refreshToken（可自动刷新）
      loomy       → session（桌面账号）或 cookies（Web 账号）
                    —— 鉴权整改后两者都是「本账号自己的登录态」，平等可用
      qoder*      → accessToken 或 refreshToken（COSY 签名用，可自动续期）
      codearts    → credentials.{accessKeyId,secretAccessKey}（STS 临时凭证）
                    或 personalToken（PAT 交换 jobToken 用）
    """
    if acc.get("enabled", True) is False:
        return "disabled"
    # CodeArts 的凭据是 STS 三件套（AK/SK/securityToken），嵌套在 credentials 里，
    # 顶层没有 accessToken —— 不单列的话账号页会把登录成功的账号判成「断连」。
    cred = acc.get("credentials") or {}
    has_cred = bool(acc.get("token") or acc.get("accessToken")
                    or acc.get("jwtToken")
                    or acc.get("refreshToken") or acc.get("cookie")
                    or acc.get("session") or acc.get("cookies")
                    or acc.get("ptKey")
                    or (cred.get("accessKeyId") and cred.get("secretAccessKey"))
                    or acc.get("personalToken"))
    return "enabled" if has_cred else "disconnected"


# ─────────────────────────── Trae 运行态探测（「真状态」接入） ───────────────────────────
# 背景（2026-09-19 trae 全通道断连事故）：账号状态原先**纯离线**读 config，
# trae server 运行时给账号打的 invalid 标志只活在其进程内存里 —— 结果服务
# 侧已判「账号池全部失效」，本页却永远显示绿「启用」，直接误导排障方向。
# trae server 专门开了 GET /v1/admin/accounts 暴露 {uid: invalid}
# （见 trae/server.js「账号管理接口」段），这里把它真正接上。

def _trae_base_url(cfg: dict | None = None) -> str:
    """trae server 基地址（端口/监听取 config，不写死 18787）。"""
    seg = ((cfg or {}).get("providers") or {}).get("trae") or {}
    port = int(seg.get("port") or 18787)
    host = str(seg.get("listen") or "127.0.0.1")
    return f"http://{host}:{port}"


def _trae_runtime_state(cfg: dict | None = None) -> "dict[str, bool] | None":
    """拉取 trae server 内存账号态：{uid: invalid}；服务不可达返回 None。

    - 1.5s 超时：探测是锦上添花，账号列表的响应性优先；
    - 任何异常（连不上/超时/解析失败）一律 None，调用方按「服务未响应」处理。
    """
    url = _trae_base_url(cfg) + "/v1/admin/accounts"
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=1.5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        accounts = data.get("accounts") or []
        return {str(a.get("uid")): bool(a.get("invalid"))
                for a in accounts if a.get("uid") is not None}
    except Exception:  # noqa: BLE001
        return None


def _runtime_row_status(base_status: str, uid, runtime, *,
                        down_detail: str, invalid_detail: str) -> tuple[str, str]:
    """单行账号的 (status, detail) 终判（叠加通道运行态，通用版）。

    runtime: {uid: invalid} 字典；None 表示通道服务不可用/未注册。
      - 服务不可用 → disconnected（此刻通道整体不可用, 绿「启用」同样是误导;
        detail 与「账号失效」区分开 —— 两者修法不同）；
      - 运行态 invalid=true → disconnected（凭据被上游明确判死）；
      - 其余 → 维持离线判据 base_status。
    """
    if runtime is None:
        return "disconnected", down_detail
    if runtime.get(str(uid or "")):
        return "disconnected", invalid_detail
    return base_status, ""


def _trae_row_status(base_status: str, uid, runtime) -> tuple[str, str]:
    """单行 Trae 账号的 (status, detail) 终判（_runtime_row_status 的 trae 特化）。"""
    return _runtime_row_status(
        base_status, uid, runtime,
        down_detail="trae 服务未响应(进程未启动或端口不通)",
        invalid_detail="账号已失效(trae 运行态; 可试「重新连接」)")


# config 段名 → main.PROVIDERS 注册键（★ 国际版注册名带连字符, 与段名下划线不同）
_PROVIDER_INSTANCE_KEYS = {
    # 2026-10 新增三通道：config 段名（下划线）与注册键（连字符）不同，
    # 漏登记会让「重新连接/刷新账号」清不到它们的运行态红牌。
    "qoder_cn": "qoder-cn",
    "qoder_intl": "qoder-intl",
    "codearts": "codearts",
    "deveco": "deveco",
    "joycode": "joycode",
    "workbuddy": "workbuddy",
    "workbuddy_intl": "workbuddy-intl",
    "loomy": "loomy",
}


def _provider_instance(pkey: str):
    """取网关进程内已注册的 provider 实例；取不到返回 None。

    与 `_provider_runtime_state` 同一套解析（config 段名 → 注册键 → PROVIDERS）。
    用于需要 provider 方法的场景（如 CodeArts 积分前必须先续期 token）。
    """
    try:
        import main as gateway  # type: ignore
        providers = getattr(gateway, "PROVIDERS", {}) or {}
    except Exception:  # noqa: BLE001
        return None
    return providers.get(_PROVIDER_INSTANCE_KEYS.get(pkey, pkey))


def _provider_runtime_state(pkey: str) -> "dict[str, bool] | None":
    """读网关进程内 provider 的账号运行态 {uid: invalid}。

    - main.py 启动时已把 __main__ 登记为 "main"（见 main.py「先把本模块登记
      为 main」段）, 这里的 import main 拿到的是**正在服务的同一份 PROVIDERS**；
    - provider 未注册 / 读取异常 → None（调用方按「通道未加载」标红）。
    """
    try:
        import main as gateway  # type: ignore
        providers = getattr(gateway, "PROVIDERS", {}) or {}
    except Exception:  # noqa: BLE001  非网关进程(如单测)里 main 不可导入
        return None
    prov = providers.get(_PROVIDER_INSTANCE_KEYS.get(pkey, pkey))
    if prov is None:
        return None
    try:
        return dict(prov.runtime_account_state() or {})
    except Exception:  # noqa: BLE001
        return None


def _clear_channel_runtime(pkey: str, uid=None) -> bool:
    """清掉通道的运行时失效标记（与 trae /v1/admin/reconnect 对等）。

    背景（2026-10-14 假断连事故）：失效标记只活在网关进程内存里，而重新
    登录只写 config.json —— 两者原先没有任何通路。结果「重新添加账号」
    后页面**继续显示断连**，直到恰好有一发该通道的请求落地才自愈；用户
    看到的就是「我明明刚重新添加过，又显示断连」。

    trae 侧早有对等能力（POST /v1/admin/reconnect → healthCheck 里
    `acc.invalid=false`），但 loomy / workbuddy* 三个进程内通道**都没有**
    主动清牌入口 —— 本函数把它们补齐。

    返回 True 表示清牌动作已执行（通道已注册）；False = 通道未加载/异常。
    清牌本身不验证凭据：若凭据确实已死，下一发请求会立刻重新标红。
    """
    try:
        import main as gateway  # type: ignore
        providers = getattr(gateway, "PROVIDERS", {}) or {}
    except Exception:  # noqa: BLE001  非网关进程(如单测)里 main 不可导入
        return False
    prov = providers.get(_PROVIDER_INSTANCE_KEYS.get(pkey, pkey))
    if prov is None:
        return False
    try:
        prov.clear_account_runtime(uid)
        return True
    except Exception as e:  # noqa: BLE001
        logger.warning("清通道 %s 运行态失败: %s", pkey, e)
        return False


def _channel_runtime(cfg: dict, pkey: str, cache: dict) -> "dict[str, bool] | None":
    """取通道运行态（懒探测, 每次账号列表调用对每通道只探一次）。

    trae → HTTP 探测内嵌 node 服务; 其余 → 进程内 provider 实例。
    返回 {uid: invalid}；None = 通道服务不可用/未注册。
    """
    if pkey in cache:
        return cache[pkey]
    if pkey == "trae":
        rt = _trae_runtime_state(cfg)
    else:
        rt = _provider_runtime_state(pkey)
    cache[pkey] = rt
    return rt


def _load_accounts_raw() -> list[dict]:
    """读取四通道账号，产出前端 Account[] 形状（不含联网积分）。

    Loomy 特例（2026-09-14 整合）：同一手机号的「桌面账号（session）」与
    「Web 账号（cookies）」在 config 里是两条记录，但它们是同一个人，
    界面合并成**一行** —— 行 id/名字用桌面账号的（`Loomy(手机号)`，
    能鉴权对话的那条）；积分/签到的数据源仍走 Web 账号（见
    refresh_account_credits / accounts_signin）。

    「真状态」（2026-09-19）：四通道账号行均叠加通道运行态 ——
      trae        → HTTP 探测 node 服务内存 invalid 标志；
      workbuddy*  → 进程内 provider 的 AccountHealth（chat/refresh 被上游
                    明确拒绝鉴权时标记）；
      loomy       → 同上（session 失效时标记）。
    服务不可用/未注册 → 整通道标红「断连」，detail 区分与「账号失效」。
    """
    cfg = _read_config()
    prov = cfg.get("providers") or {}
    out: list[dict] = []
    rt_cache: dict[str, "dict[str, bool] | None"] = {}
    for channel, pkey in CHANNEL_TO_PROVIDER.items():
        seg = prov.get(pkey) or {}
        if channel == "Loomy":
            rt = _channel_runtime(cfg, pkey, rt_cache)
            for phone, g in _loomy_groups(seg.get("accounts") or []).items():
                d, w = g.get("desktop"), g.get("web")
                if d:
                    idx, acc = d
                    rid, name = _account_id("Loomy", acc, idx), \
                        acc.get("name") or f"Loomy({phone})"
                else:
                    idx, acc = w
                    rid, name = _account_id("Loomy", acc, idx), \
                        acc.get("name") or f"Loomy Web({phone})"
                status, enabled = _loomy_row_state(g)
                # 行 id 形如 "Loomy:<userid>" —— 剥掉通道前缀即运行态 key
                status, detail = _runtime_row_status(
                    status, rid.split(":", 1)[-1], rt,
                    down_detail="通道服务未加载(provider 未注册)",
                    invalid_detail="登录态已失效(运行态; 请重新登录)")
                out.append({
                    "id": rid,
                    "channel": channel,
                    "name": name,
                    "enabled": enabled,
                    "status": status,
                    "detail": detail,
                    "credits": 0,
                    "workCredits": 0,
                    "refreshedAt": 0,
                })
            continue
        rt = _channel_runtime(cfg, pkey, rt_cache)
        for i, acc in enumerate(seg.get("accounts") or []):
            uid = str(acc.get("uid") or acc.get("userId") or acc.get("userid") or "")
            name = acc.get("name") or (uid or f"#{i + 1}")
            status = _account_status(acc)
            # 断连原因按通道说清楚（新通道的修法各不相同，一句「通道服务未加载」
            # 会把人引到错误方向）：见 _channel_down_detail / _channel_invalid_detail。
            status, detail = _runtime_row_status(
                status, uid, rt,
                down_detail=_channel_down_detail(channel),
                invalid_detail=_channel_invalid_detail(channel))
            out.append({
                "id": _account_id(channel, acc, i),
                "channel": channel,
                "name": name,
                "enabled": acc.get("enabled", True) is not False,
                "status": status,
                # 断连原因（enabled/disabled 时为空串；前端暂不展示，API 先行）
                "detail": detail,
                # credits / workCredits 由「刷新积分」接口填充（需联网）
                "credits": 0,
                "workCredits": 0,
                "refreshedAt": 0,
            })
    return out


# 通道 → 断连原因文案。
#
# 「服务不可用」在不同通道的**根因和修法完全不同**，不能一句「通道未加载」糊过去：
#   Trae         → 它有一个独立的内嵌 Node 服务（默认 127.0.0.1:18787），
#                 不可用通常是那个进程没起来/端口不通，与 provider 注册无关；
#   其余通道 → 纯进程内 provider，注册不上只可能是「没账号 → 没注册」。
# 新三通道（Qoder/CodeArts）各自还多一层「凭据怎么修」，故单独给文案。
_CHANNEL_DOWN_DETAIL = {
    "Trae": "Trae 服务未响应(进程未启动或端口不通)",
    "QoderCN": "Qoder 国内版通道未加载（provider 未注册；请确认已添加账号后重启网关）",
    "QoderIntl": "Qoder 国际版通道未加载（provider 未注册；请确认已添加账号后重启网关）",
    "CodeArts": "CodeArts 通道未加载（provider 未注册；请确认已添加账号后重启网关）",
    "Deveco": "DevEco Code 通道未加载（provider 未注册；请确认已添加账号后重启网关）",
    "JoyCode": "JoyCode 通道未加载（provider 未注册；请确认已添加账号后重启网关）",
}
_CHANNEL_INVALID_DETAIL = {
    "Trae": "账号已失效(Trae 运行态; 可试「重新连接」)",
    "QoderCN": "登录态已失效（凭据被 Qoder 拒绝，请重新添加账号）",
    "QoderIntl": "登录态已失效（凭据被 Qoder 拒绝，请重新添加账号）",
    "CodeArts": "凭据已失效（STS 临时凭证被华为云拒绝，请重新添加账号）",
    "Deveco": "登录态已失效（华为账号凭据被 DevEco 拒绝，请重新添加账号）",
    "JoyCode": "登录态已失效（京东账号凭据被 JoyCode 拒绝，请重新通过浏览器登录添加 JoyCode 账号）",
}


def _channel_down_detail(channel: str) -> str:
    """该通道「服务不可用」时的断连原因（前端 detail 列展示）。"""
    return _CHANNEL_DOWN_DETAIL.get(channel, "通道服务未加载(provider 未注册)")


def _channel_invalid_detail(channel: str) -> str:
    """该通道「账号凭据被判死」时的断连原因。"""
    return _CHANNEL_INVALID_DETAIL.get(
        channel, "账号已失效(运行态; 凭据被上游拒绝, 重新登录或重载通道)")


def _loomy_groups(accs: list[dict]) -> "dict[str, dict]":
    """Loomy 账号按手机号分组：{phone: {"desktop": (i, acc)|None, "web": ...}}。

    桌面账号有 session（能鉴权对话），Web 账号是 cookies（仅 /web/api/*）；
    同手机号的两条是同一个人，界面层合并为一行。
    """
    groups: dict[str, dict] = {}
    for i, acc in enumerate(accs):
        is_web = acc.get("kind") == "web" or \
            (not acc.get("session") and acc.get("cookies"))
        phone = str(acc.get("phone") or acc.get("userid") or f"#{i + 1}")
        g = groups.setdefault(phone, {"desktop": None, "web": None})
        g["web" if is_web else "desktop"] = (i, acc)
    return groups


def _loomy_row_state(g: dict) -> tuple[str, bool]:
    """合并行的 (status, enabled)：任一半边启用即算启用；
    连接态看还有没有可用凭据（桌面 session 或 Web cookies）。"""
    halves = [h for h in (g.get("desktop"), g.get("web")) if h]
    if not halves:
        return "disconnected", False
    enabled = any(acc.get("enabled", True) is not False for _, acc in halves)
    if not enabled:
        return "disabled", False
    for _, acc in halves:
        if _account_status(acc) == "enabled":
            return "enabled", True
    return "disconnected", True


def _loomy_group_credits(lc, g: dict) -> tuple[float | None, str]:
    """查一个 Loomy 合并组的积分总额。返回 (total|None, err)。

    数据源优先 **Web 会话**（master 指定：积分/签到走 Web 通道）——
    `/web/api/auth/points-summary` 返回 {permanent, daily}；
    Web 不可用（无 cookie/会话失效）再回退桌面 session 打
    `/api/v1/points/records`（字段 balance/dailyBalance/availableBalance，
    ⚠️ 与 first-login 的 permanentBalance 不同名，认错会丢一半，踩过）。
    """
    d, w = g.get("desktop"), g.get("web")
    if w and w[1].get("enabled", True) is not False and w[1].get("cookies"):
        ok, r = lc.web_request_json("GET", "/web/api/auth/points-summary",
                                    w[1].get("cookies") or {})
        if ok and isinstance(r, dict):
            data = r.get("data") or {}
            return float(data.get("permanent") or 0) + float(data.get("daily") or 0), ""
        last_web_err = str(r)[:120]
    else:
        last_web_err = "Web 会话不可用"
    if d and d[1].get("enabled", True) is not False:
        token = str(d[1].get("session") or "").strip()
        if token:
            ok, r = lc.query_points(token)
            if ok and isinstance(r, dict) and r.get("code") == "000000":
                data = r.get("data") or {}
                total = float(data.get("availableBalance") or 0)
                if not total:
                    total = float(data.get("balance") or 0) + \
                        float(data.get("dailyBalance") or 0)
                return total, ""
            return None, str(r)[:120]
    return None, last_web_err


def _run_blocking(coro):
    """【已废弃 · Bug2 修复 2026-09-27】禁止在线程里另起事件循环跑协程。

    旧版 ``asyncio.run(coro)`` 会在 worker 线程里**新建并随后关闭**一个事件
    循环；协程一旦触碰了任何**长寿命** async 资源（provider 的
    ``httpx.AsyncClient`` 连接池等，绑定主循环），之后主循环复用该连接就会抛
    ``RuntimeError: Event loop is closed``（gateway_err.log 实锤：
    loomy/workbuddy-intl 多次中招，错误经 SSE 透传给 DSH 显示为
    PI_AI_ERROR「本轮运行失败」）。

    现保留此函数仅为让潜在残留调用**尽快暴露**（fail-fast），
    全部调用点已改为在 async 端点里直接 ``await``（见 refresh_account_signin）。
    """
    raise RuntimeError(
        "_run_blocking 已废弃 (2026-09-27): 线程内 asyncio.run 会污染长寿命 "
        "httpx 连接池, 引发 'Event loop is closed'。请在 async 端点里直接 await。")


# ─────────────────── 签到补签（供 POST /accounts/signin/refresh 使用） ───────

def _task_shim() -> str:
    """短命脚本的品牌载体 `open-ai-task.exe` 路径（不存在则返回空串）。

    ★ 为什么源码态也优先用它（2026-09-18 master 要求「纳入 open-ai 进程树」）：
      shim 是 procname 现场复制的**品牌化解释器副本**，跑起来在任务管理器里
      显示 `open-ai-task.exe`（描述 "open-ai task (scripts)"、带 open-ai 图标），
      而 `.venv\\Scripts\\python.exe` 显示为裸 `python.exe` —— 用户看到的
      「open-ai 到底跑了什么」是断的，且与 gateway/trae/daemon 不一致。

      环境等价性已实测：shim 的 site-packages 经 junction 指向 .venv，
      `import playwright` 等第三方依赖照常可用（runtime\\pyvenv.cfg 指向真实
      解释器根）。故品牌化不牺牲任何功能。

      与 `scripts/account_manager._script_py()` 的策略保持一致。
    """
    shim = os.path.join(BASE, "runtime", "Scripts", "open-ai-task.exe")
    if os.path.exists(shim):
        return shim
    # 打包态没有 runtime\\ 这一层, 品牌 exe 直接躺在安装根
    root_shim = os.path.join(BASE, "open-ai-task.exe")
    return root_shim if os.path.exists(root_shim) else ""


def _signin_argv(script_name: str, extra: list[str]) -> list[str]:
    """拼出「跑一个内置脚本」的完整命令行 —— **必须按安装形态分叉**。

    打包态（PyInstaller）里安装包**不含 `scripts\\*.py` 源码**，也没有独立
    解释器，故不能拿 `os.path.exists(脚本)` 当门槛（现存实现踩过这个坑：
    安装后签到/重连静默失效）。正确做法与 `launch_login` / Broker 定时任务
    一致：把脚本路径当「路由标记」传给 task shim，由 `task_main` 按文件名
    路由到内置模块。路径参数本身不要求存在。

    ★ 源码态（2026-09-18 起）**同样优先用 task shim**：脚本进程因此显示为
      `open-ai-task.exe`，与 gateway / trae / daemon 同属 open-ai 进程树。
      shim 缺失（如全新源码检出、尚未跑过 procname.populate）时回落到
      `.venv` 解释器，再回落到当前解释器 —— 保证任何形态都能跑起来。
    """
    import sys as _sys
    script = os.path.join(BASE, "scripts", script_name)
    if bool(getattr(_sys, "frozen", False)):
        return [os.path.join(BASE, "open-ai-task.exe"), script] + list(extra)
    if not os.path.exists(script):
        raise HTTPException(status_code=501, detail=f"{script_name} 不存在")
    shim = _task_shim()
    if shim:
        return [shim, script] + list(extra)
    exe = os.path.join(BASE, ".venv", "Scripts", "python.exe")
    return [exe if os.path.exists(exe) else _sys.executable, script] + list(extra)


def _run_signin_script(extra: list[str], timeout: int = 180) -> tuple[int, str]:
    """同步跑一次 signin_all.py（幂等脚本），返回 (退出码, 尾部输出)。

    退出码语义（见 signin_all.main）：0 = TRAE 已签上/今日已签；1 = TRAE 仍
    繁忙 —— **不是错误**，只是本轮没抢到，故调用方只把它记进 errors 供展示，
    不抛异常。超时按失败处理（脚本内部最坏会等 2 次 9074 重试）。
    """
    import subprocess
    argv = _signin_argv("signin_all.py", extra)
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    try:
        p = subprocess.run(  # noqa: S603
            argv, cwd=BASE, capture_output=True, text=True, timeout=timeout,
            creationflags=flags, encoding="utf-8", errors="replace",
        )
    except subprocess.TimeoutExpired:
        return -1, f"超时（>{timeout}s）"
    except Exception as e:  # noqa: BLE001
        return -1, repr(e)[:200]
    tail = (p.stdout or "").strip().splitlines()[-3:]
    return p.returncode, " / ".join(tail)[:300]


def _signin_targets(channel: str | None, signin: dict) -> dict:
    """当前配置里「今日还没签到」的账号 → 决定补签要跑哪些脚本。

    返回 {wb, trae, pending}：wb/trae 是「该通道存在未签账号」的布尔量
    （决定要不要拉起 `--wb-only` / `--trae-only`），pending 是这些账号的
    **id 列表**（与 GET /accounts/signin 的 key 同构，供前端复核补签结果）。

    WorkBuddy 国际版（2026-09-18 起**纳入**）——
    此前恒不计入，理由是「官方无签到渠道，补签只白打一次状态探测」。
    五期实验判决后国际版改走**网页端活跃**路径（`signin_all.py --wb-only`
    内调用 `scripts/wb_web_daily.py` 发一条 `/console/chat/completions` 对话），
    该动作确实会触发每日 +30，故 `WorkBuddy_IE` 与国内版合并计一笔 `wb`
    （两者共用 `--wb-only` 入口，无需新增分支）。

    ⚠️ 但国际版**积分是服务端延迟自动入账**（Bonus Pack，约 03:12 前后到账），
    发完对话当下 gain 表仍无记录 —— 所以这里把它计入 pending 只是「值得再跑
    一次活跃动作」，前端复核时会看到它仍不在签到表里，属**正常现象**，
    不应报成「未签上」；界面对该通道的文案已按此语义单独渲染。

    判定依据是**本地凭证的缺席**（GET /accounts/signin 的语义），因此
    脚本本身仍需自行判定「已签/未参与」，重复调用无副作用
    （国际版的活跃动作本身也幂等：多发一条对话不影响入账结果）。
    """
    cfg = _read_config()
    prov = cfg.get("providers") or {}
    out = {"wb": False, "trae": False, "new": False, "pending": []}
    for ch, pkey in CHANNEL_TO_PROVIDER.items():
        if channel and ch != channel:
            continue
        seg = prov.get(pkey) or {}
        accounts = seg.get("accounts") or []
        # DevEco / JoyCode 没有签到/领券动作：额度是登录即得的池子，
        # 自然日 00:00 或套餐周期重置；这里不产生 pending，也不触发 --new-only/wb-only。
        if ch in ("Deveco", "JoyCode"):
            continue
        if ch == "Loomy":
            # Loomy 的补领挂在 --wb-only 里（见 signin_all.main 的 Loomy 补签段），
            # 按手机号合并行判定，与界面行 id 对齐。
            # ⚠ _loomy_groups 的 value 是 (序号, 账号 dict) 元组，不是裸 dict ——
            #   解包取 [1] 才拿得到账号（同 accounts_signin / refresh_account_credits）。
            for phone, g in _loomy_groups(accounts).items():
                d, w = g.get("desktop"), g.get("web")
                half = d or w
                if not half:
                    continue
                acc = half[1]
                rid = _account_id(ch, acc, half[0])
                # ★ 必须用 `in` 判存在，不能用 `.get(rid)` 判真假 —— 签到表的
                #   value 在调用方裁剪后可能是 `{}`（空 dict 是假值），用真假判定
                #   会把「已签到」误判成「未签到」，于是每次刷新都白跑一遍补签。
                if rid in signin:
                    continue
                out["wb"] = True
                # pending 里放**账号 id**（不是手机号/展示名）：前端拿它去签到表
                # 里复核「补签后是否签上了」，必须与 GET /accounts/signin 的
                # key 同构才能对得上表。
                out["pending"].append(rid)
            continue
        for i, acc in enumerate(accounts):
            if acc.get("enabled", True) is False:
                continue
            rid = _account_id(ch, acc, i)
            if rid in signin:  # 同上：签到表 value 可能是 {}，不能按真假判
                continue
            if ch == "Trae":
                out["trae"] = True
            elif ch in ("QoderCN", "QoderIntl", "CodeArts"):
                # 2026-10 新增三通道：签到走 open-ai-task 的 --new-only 分支
                # （Qoder 走 sash/campaign 接口，CodeArts 走 ops/delivery 活动平台）
                out["new"] = True
            else:
                out["wb"] = True
            out["pending"].append(rid)
    return out


def _history_accounts():
    """取本地流水库里的账号（uid → 显示名）与最近积分快照。"""
    try:
        import sys
        if os.path.join(BASE, "scripts") not in sys.path:
            sys.path.insert(0, os.path.join(BASE, "scripts"))
        import credits_api  # type: ignore
        return credits_api.accounts(), credits_api
    except Exception as e:  # noqa: BLE001
        logger.warning("credits_api 不可用: %s", e)
        return None, None


@router.get("/accounts")
async def list_accounts(channel: str | None = None):
    """账号列表（本地配置 + 四通道运行态叠加）。

    channel: Trae / WorkBuddy / WorkBuddy_IE，缺省返回全部。

    ★ 「真状态」（2026-09-19）：每通道叠加一次运行态探测（trae 探 18787
      内嵌服务、其余读进程内 provider 的 AccountHealth，共 ≤1.5s）——
      运行态失效或服务不可用的账号标红「断连」，detail 写明原因。
    """
    rows = await _in_thread(_load_accounts_raw)
    if channel and channel != "all":
        rows = [r for r in rows if r["channel"] == channel]
    return {"accounts": rows, "total": len(rows), "ts": _now()}


@router.get("/accounts/credits")
async def accounts_credits(channel: str | None = None):
    """账号积分快照（读内存缓存，**不联网**，毫秒级）。

    缓存由 POST /accounts/credits/refresh 填充（那一步才真正请求上游）。
    从未刷新过时返回空对象，前端按 0 展示并提示「点刷新获取」。
    """
    data = dict(_CREDIT_CACHE)
    if channel and channel != "all":
        data = {k: v for k, v in data.items() if k.startswith(f"{channel}:")}
    return {"credits": data, "ts": _now(),
            "cached": bool(_CREDIT_CACHE), "refreshedAt": _CREDIT_CACHE_TS}


def _accounts_signin_read(channel: str | None) -> dict:
    """GET /accounts/signin 的同步读取体（sqlite + 本地 JSON，零联网）。

    2026-09-27 从端点内嵌 ``_work`` 提取成独立函数：POST /accounts/signin/refresh
    也要读同一张表，旧版经 ``_run_blocking(asyncio.run)`` 在线程里起循环复用
    async 端点 —— 纯读本地却付出「污染事件循环」的代价（Bug2 根因之一，
    见 _run_blocking docstring）。现在两端点都直接 ``to_thread`` 调本函数，
    全程不创建任何 asyncio 循环。
    """
    _, ca = _history_accounts()
    day = ca.day_str(time.time()) if ca is not None else time.strftime("%Y-%m-%d")
    # ★ 读不到签到凭证时必须报错, 不能返回空表 (2026-10-19 修):
    #   前端把「表里没有这个账号」渲染成「未签到」, 而空表既可能是「今天真没
    #   签到」也可能是「库被锁住读不到」—— 旧版两者同形, 于是采集器写事务挂起
    #   的 3~5 分钟里, 除 Loomy (走本地 JSON) 外所有通道都被渲染成「未签到」。
    #   这里先探活: 读不到 → 抛错 → 前端明确渲染「—」(读取失败), 绝不谎报未签到。
    if ca is not None:
        ok, why = ca.probe()
        if not ok:
            raise HTTPException(
                status_code=503,
                detail={"message": f"签到凭证库暂时读不到：{why}",
                        "type": "signin_unavailable"},
            )
    by_platform = ca.gains_accounts(day) if ca is not None else {}
    out: dict[str, dict] = {}
    # Loomy gain 表的 uid（桌面 userid / web:<phone>）要映射到合并行 id ——
    # 否则同一个人的凭证会以两个 key 出现，界面长出第二行
    loomy_rid_by_uid: dict[str, str] = {}
    if not channel or channel == "all" or channel == "Loomy":
        try:
            accs = ((_read_config().get("providers") or {})
                    .get("loomy") or {}).get("accounts") or []
            for phone, g in _loomy_groups(accs).items():
                d, w = g.get("desktop"), g.get("web")
                rid = _account_id("Loomy", (d or w)[1], (d or w)[0])
                for half in (d, w):
                    if half:
                        loomy_rid_by_uid[str(half[1].get("userid") or "")] = rid
        except Exception as e:  # noqa: BLE001
            logger.warning("loomy 合并行映射失败: %s", e)
    for ch, platform in CHANNEL_TO_PLATFORM.items():
        if channel and channel != "all" and ch != channel:
            continue
        for uid, info in (by_platform.get(platform) or {}).items():
            # Loomy 的映射目标已是完整合并行 id（`Loomy:<userid>`），
            # 不能再套一层 `{ch}:` 前缀（会得到 Loomy:Loomy:...）
            if ch == "Loomy" and str(uid) in loomy_rid_by_uid:
                key = loomy_rid_by_uid[str(uid)]
            else:
                key = f"{ch}:{uid}"
            out[key] = {
                "checkedIn": True,
                "amount": info["amount"],
                "kinds": info["kinds"],
                "ts": info["ts"],
            }

    # Loomy: 读按天状态缓存（loomy_client 写、这里只读，保持本端点零联网）。
    # 缓存按 userid 记（web:<phone> / 桌面 userid），但界面是合并行 ——
    # 把同手机号两条记录的凭证都挂到合并行的 id 上（master 指定：
    # 签到/积分走 Web 通道），Web 缺席时用桌面自己的凭证兜底。
    if not channel or channel == "all" or channel == "Loomy":
        try:
            lc = _loomy_client()
            state = lc.load_daily_state(day) or {}
            cfg = _read_config()
            accs = ((cfg.get("providers") or {}).get("loomy") or {}) \
                .get("accounts") or []
            for phone, g in _loomy_groups(accs).items():
                d, w = g.get("desktop"), g.get("web")
                rid = _account_id("Loomy", (d or w)[1], (d or w)[0])
                # Web 凭证优先；同组桌面自己的记录作为兜底
                entries = []
                for half in (w, d):
                    if not half:
                        continue
                    uid = str(half[1].get("userid") or "")
                    st = state.get(uid)
                    if isinstance(st, dict) and st.get("claimed"):
                        entries.append(st)
                if not entries:
                    continue  # 该行今天没有任何领取凭证 → 前端按「未签到」
                best = entries[0]
                amount = 0.0
                for k in ("dailyBalance", "currentBalance"):
                    try:
                        v = best.get(k)
                        if v is not None:
                            amount = max(amount, float(v))
                            break
                    except (TypeError, ValueError):
                        continue
                kinds = ["daily-login"]
                if best.get("alreadyProcessed"):
                    kinds = ["daily-login(已领过)"]
                out[rid] = {
                    "checkedIn": True,
                    "amount": amount,
                    "kinds": kinds,
                    "ts": int(best.get("ts") or 0),
                }
        except Exception as e:  # noqa: BLE001
            logger.warning("loomy 签到状态缓存读取失败: %s", e)

    return {"signin": out, "day": day, "updatedAt": _now()}


@router.get("/accounts/signin")
async def accounts_signin(channel: str | None = None):
    """今日签到结果（**只读本地流水库，不联网**，毫秒级）。

    语义：回答「该账号今天签到成功了吗」，供账号管理页的「每日签到」列展示。
    证据取自 `data/usage_history.db` 的 gain 表 —— 有当日入账记录即签到成功
    （TRAE 写 `checkin`，WorkBuddy 系写官方 checkin-activity-status 的
    today_checked_in 或当日入账的资源包，注册/订阅类礼包已排除）。
    这是**客观入账凭证**，比问上游签到接口可靠。

    注：WorkBuddy 国际版（2026-09-18 起）走的是**网页端活跃**路径 ——
    `scripts/wb_web_daily.py` 每日发一条 `/console/chat/completions` 对话，
    由服务端**延迟自动入账** +30（Bonus Pack，约 03:12 前后分批到账）。
    因此该通道的 gain 表记录**当天发完也不会立刻出现**，
    「今日积分」按天看才是权威判据；前端对该通道不再渲染「未签到」，
    而是明确文案「后台自动入账，无法通过刷新主动获取」。

    Loomy：不进流水库（usage_collector 不采集），其凭证来自
    `data/loomy_signin_state.json` —— signin_all 每日领取（Web 账号 = 登录
    校验 + 积分摘要；桌面账号 = first-login 领取接口）成功后写入的按天缓存，
    回答「今天领没领到」同样有本地凭证。领取失败/未运行则该账号缺席，
    前端按「未签到」渲染。amount 取当日每日额度（dailyBalance）。

    返回 {signin: {<accountId>: {checkedIn, amount, kinds, ts}}, day, updatedAt}
    —— key 与 GET /accounts 的 account id 同构（`通道:uid`），前端可直接对表。
    """
    return await _in_thread(_accounts_signin_read, channel)


@router.post("/accounts/signin/refresh")
async def refresh_account_signin(payload: dict = Body(default={})):
    """对「今日尚未签到」的账号补一次签到（联网，幂等），再回读签到表。

    为什么需要这个端点
    ------------------
    界面上的「刷新账号」按钮原先只做两件事：拉余额（credits/refresh）+ 重读
    签到表 —— 两件事都是**读**。于是「今天还没签到的账号」在用户点刷新后
    依然是未签到，只能干等 Broker 每 30 分钟一轮的 `signin_all.py --wb-only`
    补签；用户看到的却是「我刚点过刷新了，怎么还是没签到」。

    实现复用既有脚本，不重复实现协议：
      * WorkBuddy 系（含国际版）：`signin_all.py --wb-only`
        —— 国内版用官方 checkin-activity-status 判定 today_checked_in/active，
           幂等（已签/未参与直接返回）；
        —— 国际版内部改走 `scripts/wb_web_daily.py` 发一条网页端对话
           （「真实使用行为」路径，五期实验判决结论），同样幂等；
        只在 WB 通道被请求时拉起；
      * TRAE：`signin_all.py --trae-only`
        —— 状态查询 + claim，**不做 token 续期**（force 续期会重写
           config.json 里的 token，正是「重新连接」按钮的职责，刷新不该顺带做）；
      * Loomy：由 `--wb-only` 内的一段补领逻辑覆盖（只挑今日未领取的账号）。

    取舍：默认**只对未签到的账号补齐**（用 GET /accounts/signin 判定），
    force=true 时无条件全量跑一遍（供用户显式要求「重新签到」）。
    已有今日凭证时不联网，界面点刷新不会白等一次上游往返。

    返回 {ok, channel, ran: [脚本标签], pending: [...], signin, day, updatedAt}
    —— 直接带上刷新后的签到表，调用方无需再发一次 GET。
    """
    channel = payload.get("channel")
    force = bool(payload.get("force"))

    if channel and channel != "all":
        ch_norm = normalize_channel(channel)
        if ch_norm not in CHANNEL_TO_PROVIDER:
            raise HTTPException(status_code=400, detail=f"未知通道 {channel}")
    else:
        ch_norm = None

    def _signin_table_sync() -> dict:
        # GET /accounts/signin 的读取体 (同步: sqlite + 本地 JSON 缓存, 零联网)。
        # 旧版经 _run_blocking(asyncio.run) 在线程里起循环执行 async 端点 ——
        # 这正是「Event loop is closed」的制造机之一 (见 _run_blocking docstring);
        # 现在按其本相调用: 纯同步读取, 直接 to_thread, 全程不碰 asyncio 循环。
        return _accounts_signin_read(channel)

    signin = (await _in_thread(_signin_table_sync) or {}).get("signin") or {}
    targets = _signin_targets(ch_norm, signin)

    ran: list[str] = []
    # force：无条件重跑本通道的签到（用户显式要求），忽略 pending 判定
    if force or targets["wb"]:
        ran.append("--wb-only")
    if force or targets["trae"]:
        ran.append("--trae-only")
    if force or targets.get("new"):
        # 2026-10 新增三通道：Qoder 国内/国际 + 华为云 CodeArts
        # （signin_all.py --new-only；脚本幂等，已签/活动未开放均为终态）
        ran.append("--new-only")

    errors: list[str] = []
    for flag in ran:
        # 子进程调用 (纯同步 subprocess) → 线程池执行, 不阻塞主循环
        rc, err = await _in_thread(_run_signin_script, [flag])
        if rc != 0:
            errors.append(f"signin_all.py {flag} 退出码 {rc}{('：' + err) if err else ''}")

    # 重新读一次：签到结果落在流水库 / loomy 状态缓存里，必须回读才有意义
    after = await _in_thread(_signin_table_sync) or {}
    return {
        "ok": True,
        "channel": channel or "all",
        "force": force,
        "ran": ran,
        "pending": targets["pending"],
        "errors": errors[:10],
        "signin": after.get("signin") or {},
        "day": after.get("day") or "",
        "updatedAt": _now(),
    }


def _new_channel_credits(channel: str, acc: dict,
                         provider=None) -> tuple[float | None, str]:
    """查 2026-10 新增三通道的账号余额。返回 (credits, err)。

    这三家都不走 ``account_manager``（它只认识 ### / WorkBuddy / Loomy），
    而是各自问上游：
      Qoder*   → GET  {openapi}/api/v2/quota/usage      （COSY 签名的账号 Bearer）
      CodeArts → GET  {snap}/snap-manager/v1/statistics/plugin（AK/SK 签名）

    ★ CodeArts 的积分**有**接口（2026-10-23 更正）：官方桌面端 PackageInfoService
      用的就是 statistics/plugin，返回的 `usageTotalPackageCredit.package_credit_remain`
      即门户上那个数字。此前写「没有余额接口」是找错了地方 —— opengw 上的
      `/api/v1/user/tokens/balance` 是**福利网关**，对任何路径都回 invalid channel。

    ★★ 2026-10-24：CodeArts 分支**必须先确保 token 有效**。
      `fetch_credits()` 是模块级纯函数，直接拿 ``credentials.securityToken`` 签名，
      **不会**续期 —— 账号的 token 一过期，积分查询就永远 APIG.0602（实锤：
      GT-2503 的 token 04:33 过期后，积分整条 key 从接口返回里消失）。
      这里通过 provider._ensure_token 先续期（`provider` 由调用方传入）。

    失败只记录不抛出（单个账号失效不该让整次刷新失败）。
    ★ 返回 None 表示**余额未知** —— 绝不用 0 顶替：0 会被界面渲染成
      「这个账号 0 积分」，是看起来很像真的假数据（本项目口径：读不到显示「—」）。
    """
    try:
        if channel in ("QoderCN", "QoderIntl"):
            from providers import qoder_common as qc  # type: ignore
            return qc.fetch_credits(acc)
        if channel == "CodeArts":
            from providers import codearts as ca  # type: ignore
            # ★ _ensure_token 是 async 的，而本函数运行在工作线程里（无事件循环）。
            #   走 provider 的同步续期入口 _refresh_locked（自带跨进程互斥 +
            #   锁内重读磁盘 + 成功后落盘），并在“磁盘上更新”时直接采用。
            if provider is not None and hasattr(provider, "_refresh_locked"):
                try:
                    exp = int(acc.get("expiresAt") or 0)
                    if not exp or exp - 300 <= time.time():
                        provider._refresh_locked(acc)
                except Exception as e:  # noqa: BLE001
                    logger.warning("codearts 积分前续期失败（继续用现有 token）: %s", e)
            total, err = ca.fetch_credits(acc)
            # ★ 2026-10-30：「expiresAt 还写着有效、上游却已判过期」这种情况存在
            #   （STS 被提前吊销 / 时钟差 / 上一轮续期落在别的进程），届时上面的
            #   预防性续期不会触发，积分就整条吞掉、前端只能显示「—」。
            #   这里补一次「过期 → 强制续期 → 重试」，并把失败写日志
            #   （过去失败只回给前端、日志里什么都没有，排查全靠猜）。
            if total is None and ca.is_expiry_error_text(err):
                logger.info("codearts 积分遇凭据过期，强制续期后重试（uid=%s）",
                            str(acc.get("uid") or "")[:8])
                if provider is not None and hasattr(provider, "_refresh_locked"):
                    try:
                        provider._refresh_locked(acc)
                    except Exception as e:  # noqa: BLE001
                        logger.warning("codearts 积分重试前续期失败: %s", e)
                total, err = ca.fetch_credits(acc)
            if total is None:
                logger.warning("codearts 积分获取失败（uid=%s）: %s",
                               str(acc.get("uid") or "")[:8], err)
            return total, err
    except Exception as e:  # noqa: BLE001
        return None, f"{type(e).__name__}: {e}"[:160]
    return None, f"未知通道 {channel}"


@router.post("/accounts/credits/refresh")
async def refresh_account_credits(payload: dict = Body(default={})):
    """联网拉取各账号真实积分余额（通用 / Work 双池）。

    实现说明：
      * 复用 account_manager 的 trae_credits / wb_credits（与 GUI「刷新积分」
        同源，不重复实现协议）；
      * 逐账号串行 + 单账号超时，失败仅记录不抛出（部分账号失效不应让整
        个刷新失败）；
      * 结果写入内存缓存，随后的 GET /accounts 即可带上真实余额。
    """
    channel = payload.get("channel")

    def _work() -> dict:
        import sys
        if os.path.join(BASE, "scripts") not in sys.path:
            sys.path.insert(0, os.path.join(BASE, "scripts"))
        import account_manager as am  # type: ignore

        cfg = _read_config()
        prov = cfg.get("providers") or {}
        result: dict[str, dict] = {}
        errors: list[str] = []

        for ch, pkey in CHANNEL_TO_PROVIDER.items():
            if channel and channel != "all" and ch != channel:
                continue
            seg = prov.get(pkey) or {}
            accounts = seg.get("accounts") or []
            domain = seg.get("domain") or ""
            product = seg.get("product") or ""
            default_dev = seg.get("device_id") or ""
            # Loomy：按手机号合并成一行后再刷新（同手机号的桌面+Web 是同一个人，
            # 积分只有一份），缓存键 = 界面行的 id，与 GET /accounts 直接对表。
            if ch == "Loomy":
                lc = _loomy_client()
                for phone, g in _loomy_groups(accounts).items():
                    d, w = g.get("desktop"), g.get("web")
                    rid = _account_id(ch, (d or w)[1], (d or w)[0])
                    total, err = _loomy_group_credits(lc, g)
                    if err and total is None:
                        errors.append(f"{rid}: {err}")
                        continue
                    result[rid] = {"credits": float(total or 0), "workCredits": 0.0}
                continue
            for i, acc in enumerate(accounts):
                aid = _account_id(ch, acc, i)
                try:
                    if ch == "Trae":
                        dev = acc.get("device_id") or default_dev
                        g, w, err = am.trae_credits(acc, dev)
                        if err:
                            errors.append(f"{aid}: {err}")
                            continue
                        result[aid] = {"credits": float(g or 0),
                                       "workCredits": float(w or 0)}
                    elif ch == "Deveco":
                        # DevEco：每日 token 共享池的剩余量，按 **500 积分 = 5 亿 tokens**
                        # 折成积分显示（满池 500 积分）。读不到时 credits=None（显示「—」），
                        # 绝不伪造 0。
                        from providers import deveco as _dv  # type: ignore
                        credits_val, _work_val, dv_err = _dv.fetch_balances(acc)
                        if credits_val is None:
                            if dv_err:
                                errors.append(f"{aid}: {dv_err}")
                            result[aid] = {"credits": None, "workCredits": 0.0,
                                           "error": str(dv_err or "额度未知")[:200]}
                            continue
                        if dv_err:
                            errors.append(f"{aid}: {dv_err}")
                        result[aid] = {"credits": float(credits_val), "workCredits": 0.0}
                    elif ch == "JoyCode":
                        # JoyCode：套餐积分来自 get_newpoint_ide 的 usageItems
                        # （seat-package 的 remain）。读不到时 credits=None，不伪造 0。
                        from providers import joycode as _jc  # type: ignore
                        credits_val, _work_val, jc_err = _jc.fetch_balances(acc)
                        if credits_val is None:
                            if jc_err:
                                errors.append(f"{aid}: {jc_err}")
                            result[aid] = {"credits": None, "workCredits": 0.0,
                                           "error": str(jc_err or "额度未知")[:200]}
                            continue
                        if jc_err:
                            errors.append(f"{aid}: {jc_err}")
                        result[aid] = {"credits": float(credits_val), "workCredits": 0.0}
                    elif ch in ("QoderCN", "QoderIntl", "CodeArts"):
                        # 2026-10 新增三通道：余额直接问上游（COSY / AK-SK 签名），
                        # 不经过 account_manager（它只认识旧的三家）
                        total, err = _new_channel_credits(
                            ch, acc,
                            provider=_provider_instance(pkey) if ch == "CodeArts" else None)
                        if total is None:
                            # ★★ 2026-10-24 修「部分账号不显示积分」：
                            #   过去这里 `continue` —— **失败的账号整条不进缓存**。
                            #   前端拿到的是一个「压根没有这个 key」的字典，既不是 0
                            #   也不是 null，于是那一行要么没有积分、要么永远加载中。
                            #   而本模块注释的口径明明是「读不到显示『—』」——
                            #   None 就是要被渲染成「未知」的信号，不该在半路消失。
                            #   现在：照样写进缓存，credits=None + error，让前端如实显示。
                            #   实锤：CodeArts:3df18448… 因 APIG.0602 整条缺席。
                            if err:
                                errors.append(f"{aid}: {err}")
                            result[aid] = {"credits": None, "workCredits": 0.0,
                                           "error": str(err or "余额未知")[:200]}
                            continue
                        result[aid] = {"credits": float(total), "workCredits": 0.0}
                    else:
                        total, err = am.wb_credits(acc, domain, product)
                        if err:
                            errors.append(f"{aid}: {err}")
                            continue
                        result[aid] = {"credits": float(total or 0),
                                       "workCredits": 0.0}
                except Exception as e:  # noqa: BLE001
                    errors.append(f"{aid}: {e!r}")

        # 合并进缓存（只覆盖本次刷新到的账号）
        _CREDIT_CACHE.update(result)
        global _CREDIT_CACHE_TS
        _CREDIT_CACHE_TS = _now()
        return {"ok": True, "refreshed": len(result),
                "errors": errors[:20], "ts": _CREDIT_CACHE_TS}

    return await _in_thread(_work)


@router.post("/accounts/toggle")
async def toggle_account(payload: dict = Body(...)):
    """启用/关闭账号（写 config.json）。body: {id}

    Loomy 合并行：id 对应同手机号的桌面+Web 两条记录，开关同时作用于
    两条（积分走 Web、对话走桌面，只切一边会让行状态永远对不上）。
    """
    acc_id = str(payload.get("id") or "")
    if ":" not in acc_id:
        raise HTTPException(status_code=400, detail="id 格式应为 '<channel>:<uid>'")
    channel, raw = acc_id.split(":", 1)

    def _work() -> dict:
        cfg = _read_config()
        pkey = CHANNEL_TO_PROVIDER.get(channel)
        if not pkey:
            raise HTTPException(status_code=400, detail=f"未知通道 {channel}")
        seg = (cfg.get("providers") or {}).get(pkey) or {}
        accs = seg.get("accounts") or []
        if channel == "Loomy":
            for phone, g in _loomy_groups(accs).items():
                d, w = g.get("desktop"), g.get("web")
                # 合并行必定至少有一半 (分组时按 phone 建组, 空组不会存在);
                # 仍显式判空, 免得以后 _loomy_groups 改语义时在这里炸 IndexError
                anchor = d or w
                if anchor is None:
                    continue
                if _account_id(channel, anchor[1], anchor[0]) != acc_id:
                    continue
                # 以「行当前状态」取反: 任一半边启用即视为启用。
                # ★ 必须先用 halves 过滤掉缺失的半边再解包 ——
                #   旧版写成 `for _i, a in (d, w) if a`, 而生成器里
                #   **解包先于 if 过滤执行**, 半边为 None 时直接
                #   TypeError: cannot unpack non-iterable NoneType object
                #   → 接口 500, 账号「关了再也开不回来」(2026-10-11 修复)。
                halves = [h for h in (d, w) if h]
                new_enabled = not any(
                    a.get("enabled", True) is not False for _i, a in halves)
                for _idx, acc in halves:
                    acc["enabled"] = new_enabled
                _write_config(cfg)
                return {"ok": True, "id": acc_id, "enabled": bool(new_enabled)}
            raise HTTPException(status_code=404, detail="账号不存在")
        for i, acc in enumerate(accs):
            if _account_id(channel, acc, i) == acc_id:
                acc["enabled"] = acc.get("enabled", True) is False
                _write_config(cfg)
                return {"ok": True, "id": acc_id, "enabled": acc["enabled"]}
        raise HTTPException(status_code=404, detail="账号不存在")

    return await _in_thread(_work)


@router.post("/accounts/delete")
async def delete_account(payload: dict = Body(...)):
    """删除账号（写 config.json）。body: {id}

    Loomy 合并行：同手机号的桌面+Web 两条记录一并删除
    （它们是同一个人，留半边会在界面重新长出一行孤儿账号）。
    """
    acc_id = str(payload.get("id") or "")
    if ":" not in acc_id:
        raise HTTPException(status_code=400, detail="id 格式应为 '<channel>:<uid>'")
    channel, _raw = acc_id.split(":", 1)

    def _work() -> dict:
        cfg = _read_config()
        pkey = CHANNEL_TO_PROVIDER.get(channel)
        if not pkey:
            raise HTTPException(status_code=400, detail=f"未知通道 {channel}")
        seg = (cfg.get("providers") or {}).get(pkey) or {}
        accs = seg.get("accounts") or []
        drop: set[int] = set()
        if channel == "Loomy":
            for phone, g in _loomy_groups(accs).items():
                d, w = g.get("desktop"), g.get("web")
                if _account_id(channel, (d or w)[1], (d or w)[0]) == acc_id:
                    drop = {d[0] for d in (d,) if d} | {w[0] for w in (w,) if w}
                    break
        else:
            for i, acc in enumerate(accs):
                if _account_id(channel, acc, i) == acc_id:
                    drop = {i}
                    break
        if not drop:
            raise HTTPException(status_code=404, detail="账号不存在")
        keep = [a for i, a in enumerate(accs) if i not in drop]
        seg["accounts"] = keep
        cfg.setdefault("providers", {})[pkey] = seg
        _write_config(cfg)
        return {"ok": True, "removed": acc_id, "remaining": len(keep)}

    return await _in_thread(_work)


@router.post("/accounts/login")
async def launch_login(payload: dict = Body(default={})):
    """拉起交互式登录窗口（扫码 / OIDC）。

    添加账号无法由 HTTP 静默完成——登录必须由用户在浏览器/客户端交互。
    本端点只负责把对应的登录脚本拉起来（无控制台窗口），登录成功后
    config.json 会被脚本写入，前端刷新列表即可看到新账号。
    """
    channel = str(payload.get("channel") or "")
    script_name = str(payload.get("script") or "")
    allowed = {
        "Trae": "login_trae.py",
        "WorkBuddy": "login_workbuddy.py",
        "WorkBuddy_IE": "login_workbuddy_intl.py",
        # 2026-10 新增三通道：Qoder 走设备授权（PKCE），CodeArts 走华为云 OAuth2
        "QoderCN": "login_qoder.py",
        "QoderIntl": "login_qoder.py",
        "CodeArts": "login_codearts.py",
        # 2026-12 新增 DevEco Code：浏览器华为账号 OAuth（也可手工跑 --import-local）
        "Deveco": "login_deveco.py",
        # 2026-12 JoyCode：浏览器登录（官方登录页 + 本地回环回调；本机 auth.json 导入已移除）
        "JoyCode": "login_joycode.py",
    }
    if channel not in allowed:
        raise HTTPException(status_code=400, detail=f"未知通道 {channel}")
    script_name = script_name or allowed[channel]
    if script_name not in allowed.values():
        raise HTTPException(status_code=400, detail="不允许执行该脚本")
    # Qoder 国内/国际共用同一个脚本，用 --realm 区分；CodeArts 无需额外参数
    extra_args: list[str] = []
    if script_name == "login_qoder.py":
        extra_args = ["--realm", "cn" if channel == "QoderCN" else "intl"]

    def _work() -> dict:
        import subprocess
        import sys
        script = os.path.join(BASE, "scripts", script_name)
        frozen = bool(getattr(sys, "frozen", False))
        if not frozen and not os.path.exists(script):
            raise HTTPException(status_code=501,
                                detail=f"{script_name} 不存在（该通道未提供登录脚本）")
        if frozen:
            # ★ 打包态: 安装包不含 scripts\*.py, 也没有独立 python —— 与
            #   signin/usage 同机制, 把脚本路径当「路由标记」传给 task exe,
            #   由 task_main 按文件名路由到内置 login_* 模块 (playwright 驱动
            #   已随包; 浏览器用包内自带的 Chromium (v2.6 起, 见 login_*
            #   文档头 —— 不再拉系统 Edge), 用户机无需另装)。路径参数本身
            #   不要求存在, 不可用 os.path.exists 拦截 (app_paths 的老警告)。
            exe = os.path.join(BASE, "open-ai-task.exe")
            cmd = [exe, script] + extra_args
        else:
            # ★ 源码态 (2026-09-18 起) 同样优先 task shim —— 登录助手进程
            #   因此也显示为 open-ai-task.exe, 与 gateway/trae/daemon 一致
            #   (master 要求「纳入 open-ai 进程树」)。shim 缺失才回落 venv。
            exe = _task_shim()
            if not exe:
                exe = os.path.join(BASE, ".venv", "Scripts", "python.exe")
                if not os.path.exists(exe):
                    exe = sys.executable
            cmd = [exe, script] + extra_args

        # ★ 必须 CREATE_NO_WINDOW：登录脚本本身只在终端里打印进度，
        #   真正的交互发生在它打开的浏览器里（扫码/密码）。原实现用
        #   CREATE_NEW_CONSOLE，于是「点添加账号就弹出一个黑终端」——
        #   用户实测反馈的正是这个（脚本并不需要那个窗口）。
        #
        #   代价是看不到脚本输出，因此把它重定向到 logs/login_<通道>.log，
        #   否则登录失败时用户和开发者都无从下手。
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        logs_dir = os.path.join(BASE, "logs")
        try:
            os.makedirs(logs_dir, exist_ok=True)
            log_path = os.path.join(logs_dir, f"login_{channel}.log")
            # ★ 先量出当前文件长度再打开：这是本次登录输出的**起始偏移**。
            #   日志文件是追加写的，历次登录的输出都在里面；前端从该偏移开始跟随，
            #   才只会看到本次脚本的输出，而不是把上次登录的旧输出当成新的。
            log_offset = os.path.getsize(log_path) if os.path.exists(log_path) else 0
            logf = open(log_path, "ab", buffering=0)
        except Exception:  # noqa: BLE001
            logf, log_path, log_offset = subprocess.DEVNULL, "", 0

        proc = subprocess.Popen(cmd, cwd=BASE,  # noqa: S603
                                creationflags=flags,
                                stdin=subprocess.DEVNULL,
                                stdout=logf, stderr=subprocess.STDOUT)
        # 留句柄供 /accounts/login/log 判断「还在跑吗」（同通道重复登录则替换旧的）
        _LOGIN_PROCS[channel] = proc
        return {"ok": True, "launched": script_name, "channel": channel,
                "args": extra_args,
                "logFile": log_path, "logOffset": log_offset, "pid": proc.pid}

    return await _in_thread(_work)


@router.get("/accounts/login/log")
async def login_log(channel: str, offset: int = 0, maxBytes: int = 131072):
    """增量读取登录脚本输出（供桌面端把脚本输出实时贴进操作日志）。

    参数
    ----
    channel : Trae / WorkBuddy / WorkBuddy_IE
    offset  : 上次读到的字节偏移；首次跟随用 POST /accounts/login 返回的 logOffset
    maxBytes: 单次最多返回多少字节（默认 128KB），防止一次拉回整份历史日志

    返回 ``{text, offset, size, running, exists, exitCode}``：
      * ``text``      —— 自 offset 起的新增内容（UTF-8 解码，坏字节用替换字符兜底）
      * ``offset``    —— 下次该传的偏移（= 本次读到的位置）
      * ``running``   —— 脚本是否仍在运行（前端据此决定继续跟随还是收尾）
      * ``exitCode``  —— 已结束时的退出码（None 表示仍在跑或句柄已丢失）

    注意 ``offset`` 是**字节**偏移，不是字符数：日志文件是 `open(path, "ab")`
    追加写的，按字节定位才不会在中文内容上错位。
    """
    def _work() -> dict:
        path = os.path.join(BASE, "logs", f"login_{channel}.log")
        proc = _LOGIN_PROCS.get(channel)
        running = proc is not None and proc.poll() is None
        exit_code = None if (proc is None or running) else proc.returncode

        # ★ 2026-10-14 假断连修复: 窗口登录脚本（Trae/WorkBuddy/WorkBuddy_IE）
        #   结束且**退出码为 0** 时，说明它已把新凭据写回 config.json ——
        #   此刻顺手复位该通道的运行态标记，否则页面会拿着旧红牌继续显示
        #   「断连」，直到下一发请求落地才自愈（loomy 侧的同一个坑）。
        #   只在每轮「运行中 → 已结束」翻转时清一次，避免前端轮询期间反复清牌。
        if proc is not None and not running:
            if _LOGIN_PROCS.pop(channel, None) is not None and exit_code == 0:
                pkey = {"Trae": "trae", "WorkBuddy": "workbuddy",
                        "WorkBuddy_IE": "workbuddy_intl",
                        "Deveco": "deveco",
                        "JoyCode": "joycode"}.get(channel)
                if pkey == "trae":
                    # trae 的 invalid 在 node 进程里，走它的重连端点清牌
                    try:
                        req = urllib.request.Request(
                            _trae_base_url(_read_config()) + "/v1/admin/reconnect",
                            data=b"{}", method="POST",
                            headers={"Content-Type": "application/json",
                                     "Accept": "application/json"})
                        urllib.request.urlopen(req, timeout=30).close()
                    except Exception:  # noqa: BLE001
                        pass  # 清牌失败不阻断日志跟随
                elif pkey:
                    _clear_channel_runtime(pkey)

        if not os.path.exists(path):
            return {"text": "", "offset": 0, "size": 0, "running": running,
                    "exists": False, "exitCode": exit_code}

        size = os.path.getsize(path)
        start = max(0, int(offset))
        # 文件被外部清空/轮转时 offset 会越过文件尾：夹回 0，否则永远读不到新内容
        if start > size:
            start = 0
        cap = max(1, min(int(maxBytes), 4 * 1024 * 1024))
        with open(path, "rb") as f:
            f.seek(start)
            chunk = f.read(cap)
        new_offset = start + len(chunk)
        return {
            "text": chunk.decode("utf-8", errors="replace"),
            "offset": new_offset,
            "size": size,
            # 还有积压时本轮不算读完，让前端立刻再拉一次而不是等下一个轮询周期
            "running": running or new_offset < size,
            "exists": True,
            "exitCode": exit_code,
        }

    return await _in_thread(_work)


@router.post("/accounts/refresh")
async def refresh_accounts(payload: dict = Body(default={})):
    """刷新账号状态（重读配置；联网拉积分走 /accounts/credits/refresh）。

    ★ 2026-10-14：本端点现在会**先复位运行态标记再读列表**。原先它只重读
      config.json，而失效标记活在网关进程内存里 —— 用户「重新添加账号」后
      点刷新，看到的仍是被旧标记染红的「断连」，这正是「明明刚重新添加过，
      又显示断连」的直接来源。清牌后重新读列表即得到干净的真状态；若凭据
      确实不可用，下一发请求会立刻重新标红，不会把真故障洗成绿的。
    """
    channel = payload.get("channel")
    # 复位范围: 指定通道则只清该通道, 否则清全部进程内通道
    targets = {
        "Loomy": ["loomy"],
        "WorkBuddy": ["workbuddy"],
        "WorkBuddy_IE": ["workbuddy_intl"],
        "QoderCN": ["qoder_cn"],
        "QoderIntl": ["qoder_intl"],
        "CodeArts": ["codearts"],
        "Deveco": ["deveco"],
        "JoyCode": ["joycode"],
    }.get(channel or "", ["loomy", "workbuddy", "workbuddy_intl",
                            "qoder_cn", "qoder_intl", "codearts", "deveco",
                            "joycode"])
    for _pkey in targets:
        _clear_channel_runtime(_pkey)
    data = await list_accounts(channel)
    return {**data, "refreshed": True}


@router.post("/accounts/reconnect")
async def reconnect_accounts(payload: dict = Body(default={})):
    """重新连接账号：拉起重连脚本 signin_all.py（异步、不等待）。

    ★ 命令行走 {@link _signin_argv} —— **这一条曾经漏改，用户机上表现为
      「重新连接账号」秒失败：`ApiError: signin_all.py 不存在`（耗时 41ms）**。

      打包态（安装包）里没有 scripts 目录下的 .py 源码，也没有独立解释器，所以：
        · 拿 `os.path.exists(scripts/signin_all.py)` 当门槛 → 装机后必 501；
        · 拿 .venv/Scripts/python.exe 当解释器 → 那个目录在装机后也不存在。
      正确做法与签到/采集/登录脚本完全一致：把脚本路径当**路由标记**交给
      task shim（`open-ai-task.exe`），由 `task_main._route` 按文件名路由到
      内置模块；路径参数本身不要求存在。

      源码态仍用项目自带 `.venv`，缺失时回落当前解释器 —— 两种形态同一套
      行为，且不再有「只有装机后才炸」的分支（见 tests/test_frozen_script_launch.py）。
    """
    def _work() -> dict:
        import subprocess
        argv = _signin_argv("signin_all.py", [])
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        # 输出无需重定向：signin_all 自己就往 logs/signin.log 追加（见其 LOG()），
        # 这里只要把它拉起来即可（异步、不等待）。
        proc = subprocess.Popen(argv, cwd=BASE, creationflags=flags,  # noqa: S603
                                stdin=subprocess.DEVNULL)

        # ★ Trae 运行态联动（2026-09-19）：顺手触发 trae server 的
        #   /v1/admin/reconnect —— 它内部立即跑一轮健康检查（重载 config 里的
        #   最新 token、清掉内存 invalid 标志）并回传账号态。没有这一步，
        #   signin 续期写回的新 token 要等 trae 侧下个整点检查才被认领
        #   （getNextAccount 会把内存 invalid 粘回新账号），页面就持续假红。
        #   失败不阻断：signin_all 已在跑，只是页面状态可能滞后。
        trae_runtime: dict = {}
        try:
            url = _trae_base_url(_read_config()) + "/v1/admin/reconnect"
            req = urllib.request.Request(
                url, data=b"{}", method="POST",
                headers={"Content-Type": "application/json",
                         "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=30) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            trae_runtime = {"ok": True, "accounts": body.get("accounts") or []}
        except Exception as e:  # noqa: BLE001
            trae_runtime = {"ok": False, "error": str(e)[:120]}

        # ★ 进程内通道运行态联动（2026-10-14 假断连修复）：loomy / workbuddy*
        #   的失效标记活在**本网关进程**内存里，signin_all 续期后写回 config
        #   同样认领不到（与上面 trae 的问题同源，只是这三条通道原先完全
        #   没有清牌入口）。这里一并复位，让「重新连接账号」对四条通道
        #   行为一致。
        inproc_cleared: dict = {}
        for _pkey in ("loomy", "workbuddy", "workbuddy_intl",
                       "qoder_cn", "qoder_intl", "codearts", "deveco",
                       "joycode"):
            inproc_cleared[_pkey] = _clear_channel_runtime(_pkey)

        return {"ok": True, "started": True, "pid": proc.pid,
                "traeRuntime": trae_runtime, "runtimeCleared": inproc_cleared}

    return await _in_thread(_work)




# ─────────────────────────── 模型 ───────────────────────────

# 从「x0.05」「x2.20 credits」「0.8」这类文案里抽出数字
_CREDIT_NUM_RE = re.compile(r"-?\d+(?:\.\d+)?")

# 「倍率未知」哨兵值 —— 与「真·0 倍率」在协议层严格区分。
#
# 为什么需要它（2026-09-18 master 反馈「国际版 gpt-6-astra 倍率为 0」）:
#   倍率表的取值有三态，而原实现把后两态压成了同一个 0，界面于是撒谎:
#     1. 上游给了数字（含 'x0.00'）→ 真·倍率，可能是 0（hy3/hy4-preview 确实免费）
#     2. 上游目录里根本没有这个模型（如 gpt-6-astra，由 KNOWN_EXTRA 硬编码补入）
#        → 倍率**从未被拉到**，未知
#     3. 上游返回了但格式无法解析（'' / 'abc'）→ 未知
#   2、3 两种必须与 1 区分：实测 gpt-6-astra 调用正常且返回体带 credit 字段，
#   说明它有倍率，只是这份数据没拿到 —— 显示 0.00 会让人误以为它免费。
#
# 取值用 -1 而不是 None：JSON 里 null 会在前端 `?? 0` 之类的兜底处被吞掉，
# 而倍率不可能是负数，用 -1 当哨兵既安全又能被 `rate < 0` 一眼识别。
RATE_UNKNOWN = -1.0


def _norm_rate_key(name: Any) -> str:
    """倍率表键归一化：去掉上游的 `__dev` 开发环境后缀并转小写。

    上游在不同接口里对同一模型的命名并不一致，实测：
        模型目录  kimi-k3                倍率表  kimi-k3__dev
        模型目录  qwen3.8-flash          倍率表  qwen3.8-flash__dev
        模型目录  glm-5.2                倍率表  GLM-5.2（大小写不同）
    只做精确匹配就会出现「列表里有、倍率表里查不到」的行，前端显示 0。
    """
    s = str(name or "").strip()
    if s.lower().endswith("__dev"):
        s = s[:-5]
    return s.lower()


def _parse_credit_value(raw: Any) -> float | None:
    """把上游返回的倍率转成数字；**未知返回 None**（调用方与 RATE_UNKNOWN 区分）。

    ★ 为什么不能直接 float()：上游三个通道返回的格式并不统一，实测有
        Trae        0.8                 （已是数字）
        WorkBuddy   'x0.05'             （前缀 x）
        WorkBuddy   'x2.20 credits'     （前缀 x + 单位）
        未提供      None / ''
      `float('x0.05')` 会抛 ValueError，而原实现是 `except: continue` ——
      **整条记录被静默丢弃**，倍率表里于是只剩那些 credits 为 None 的条目
      （全被算成 0），前端「积分倍率」列因此整列为 0（本机实测 bug）。
      改为「抽出字符串里第一个数字」，前缀与单位都不再影响结果。

    ★★ 2026-09-18 修正 (master 反馈「国际版 gpt-6-astra 倍率为 0」) ★★
      原实现对 `raw is None` **按 0 记**，于是「上游没给倍率」与「上游明确给
      了 x0.00」在界面上完全无法区分:
          hy4-preview / hy3   上游明确返回 'x0.00' → 真·0 倍率（界面该显示 0）
          gpt-6-astra         目录里没这个模型, 代码补条目时 credits=None
                              → 倍率**未知**（界面显示 0 是骗人的）
      实测 gpt-6-astra 可正常调用且返回体带 `credit: 0.05`，即它确实有倍率，
      只是这份数据从没被拉到过。现在 None → None(未知)，由调用方转成
      {@link RATE_UNKNOWN} 下发前端，界面显示「--」而不是「0.00」。
    """
    if raw is None:
        return None          # 未知，不是 0（见上面 ★★ 注释）
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return float(raw)    # 上游直接给数字，含 0 → 真·0
    m = _CREDIT_NUM_RE.search(str(raw).replace(",", ""))
    if not m:
        return None          # '' / 'abc' 之类无法解析 → 未知
    try:
        return float(m.group())   # 'x0.00' → 0.0，真·0
    except ValueError:
        return None


def _model_rates() -> dict:
    """各通道「模型 → 积分倍率」表：{channel: {模型名: rate}}。

    复用 account_manager 的既有实现（与 GUI 模型列表同源）。这些函数
    **返回 (items, err) 元组**，items 是逐模型的元组列表：

      trae_model_rates → [(config_name, display_name, model_name, rate, err)]
      wb_model_rates   → [(model_id, display_name, credits, err)]
      intl_model_rates → [(model_id, display_name, credits, err)]

    倍率字段位置不同（Trae 在 idx 3、WB 系在 idx 2），故分别解析；
    同时按 routeModelId（带前缀）与裸名双向登记，便于前端任取其一匹配。

    ★ 关于「倍率整列为 0」的两次踩坑（本机实测）：
      1) Trae 的倍率元组第 0 个字段是**干净的配置名**（`glm-5.2`、`kimi-k2.7-code`），
         第 2 个字段才是带 `__dev` 后缀的上游名（`glm-5.2__dev`、`kimi-k2.6-code__dev`）。
         模型目录用的正是配置名，原先只登记第 1、2 个字段 → 查不到 → 显示 0。
      2) WB/IE 的倍率是**字符串**（`'x0.05'`、`'x2.20 credits'`），直接 float() 会抛异常，
         原实现 except 后 continue，把整条记录丢掉。
    """
    import sys
    if os.path.join(BASE, "scripts") not in sys.path:
        sys.path.insert(0, os.path.join(BASE, "scripts"))
    import account_manager as am  # type: ignore

    def _put(table: dict, names: list[str], rate: float) -> None:
        for n in names:
            if not n:
                continue
            table[str(n)] = rate
            # 归一化别名（小写 + 去 __dev）：上游同一模型在不同接口里
            # 大小写/后缀并不一致（列表 `kimi-k3` vs 倍率表 `kimi-k3__dev`、
            # 列表 `glm-5.2` vs 倍率表 `GLM-5.2`），不兜底就查不到。
            # 用 setdefault 是为了不覆盖上游明确给出的精确键。
            table.setdefault(_norm_rate_key(n), rate)

    out: dict[str, dict] = {}

    # ── Trae：(config_name, display_name, model_name, rate, err) ──
    try:
        items, err = am.trae_model_rates()
        if err:
            logger.warning("trae 倍率失败: %s", err)
        table: dict[str, float] = {}
        for it in (items or []):
            if not isinstance(it, (tuple, list)) or len(it) < 4:
                continue
            cfg_name, display_name, model_name, rate = it[0], it[1], it[2], it[3]
            if (it[4] if len(it) > 4 else None):
                continue                       # 单模型失败，跳过
            r = _parse_credit_value(rate)
            if r is None:
                # 解析不出来 = 倍率未知（不是 0），登记哨兵让界面显示「--」。
                # 不能 continue 丢掉：丢掉会让前端查不到键而落到 `?? 0`，
                # 又变回「未知显示成 0」——正是本次要修的毛病。
                r = RATE_UNKNOWN
            _put(table, [cfg_name, model_name, display_name,
                         f"tr-{cfg_name}", f"tr-{model_name}",
                         f"tr-{display_name}"], r)
        out["Trae"] = table
    except Exception as e:  # noqa: BLE001
        logger.warning("trae_model_rates 异常: %s", e)

    # ── WorkBuddy 系：(model_id, display_name, credits, err) ──
    for channel, fn_name, prefix in (("WorkBuddy", "wb_model_rates", "wb-"),
                                     ("WorkBuddy_IE", "intl_model_rates", "wbie-")):
        fn = getattr(am, fn_name, None)
        if fn is None:
            continue
        try:
            items, err = fn()
            if err:
                logger.warning("%s 倍率失败: %s", fn_name, err)
            table = {}
            for it in (items or []):
                if not isinstance(it, (tuple, list)) or len(it) < 3:
                    continue
                model_id, display_name, credits = it[0], it[1], it[2]
                if (it[3] if len(it) > 3 else None):
                    continue
                r = _parse_credit_value(credits)
                if r is None:
                    # 倍率未知（上游没给 / 解析不出）→ 登记哨兵，界面显示「--」。
                    # 见 RATE_UNKNOWN 注释：这里正是 gpt-6-astra 显示 0 的源头。
                    r = RATE_UNKNOWN
                _put(table, [model_id, display_name,
                             f"{prefix}{model_id}", f"{prefix}{display_name}"], r)
            out[channel] = table
        except Exception as e:  # noqa: BLE001
            logger.warning("%s 异常: %s", fn_name, e)

    # ── Loomy：静态倍率表 (逆向自 Loomy 客户端, 值来自上游) ──
    # 键同时登记 上游id / lm- 前缀 / loomy- 历史前缀 / 显示名, 前端任取其一可匹配
    loomy_rates = {
        "deepseek-v4-flash-0731": 3.0,
        "mimo-v2.5": 3.3,
        "MiniMax-M3": 4.0,
        "Kimi-k2.6": 6.5,
        "qwen-3.8-max": 12.0,
        "GLM-5.3-Flash": 0.8,
        "qwen3.8-flash": 0.8,
        "spark-x": 0.0,
        "doubao-seed-2.0-mini": 0.8,
        "qwen3.5-flash": 1.0,
    }
    table: dict[str, float] = {}
    for mid, r in loomy_rates.items():
        for k in (mid, f"lm-{mid}", f"loomy-{mid}"):
            table[k] = r
    out["Loomy"] = table

    # ── 配置别名回填 ──
    # config.json 里的别名（flash / pro / trae-flash / deepseek-flash …）本身
    # 不在上游倍率表里，但它们指向的模型有倍率，直接继承即可 ——
    # 否则这些别名行会永远显示 0（它们恰恰是 Trae 列表里最常见的名字）。
    try:
        import main as gateway  # type: ignore
        providers = getattr(gateway, "PROVIDERS", {}) or {}
        for pkey, prov in providers.items():
            channel = normalize_channel(PROVIDER_TO_CHANNEL.get(pkey, pkey))
            table = out.get(channel)
            aliases = getattr(prov, "aliases", None) or {}
            if not table or not aliases:
                continue
            prefix = CHANNEL_PREFIX.get(channel, "")
            for key, target in aliases.items():
                r = table.get(str(target))
                if r is None:
                    r = table.get(_norm_rate_key(target))
                if r is None:
                    continue
                _put(table, [key, f"{prefix}{key}"], r)
    except Exception as e:  # noqa: BLE001
        logger.warning("别名倍率回填失败: %s", e)

    # ── 2026-10 新增三通道（Qoder CN / Qoder 国际 / 华为云 CodeArts）──
    #
    # 这三家的倍率**上游本来就给了**，只是字段名各不相同，故由各 provider 自己
    # 翻译成 {模型名/键: 倍率}（见 QoderProvider.rate_table / CodeArtsProvider.rate_table）：
    #   Qoder    → 目录里的 price_factor（Auto 0.5 / Qwen3.8-Max 0.2 / Kimi-K3 1.4）
    #   CodeArts → builtin 的 credit[].ratio_display（GLM-5.2 0.7x / DeepSeek-V4.1-Flash 0.18x）
    # 认不到就登记 RATE_UNKNOWN 哨兵（界面显示「--」），而不是留空让前端落到 `?? 0`
    # ——「未知显示成 0」正是本次要修的毛病。
    try:
        import main as gateway  # type: ignore
        providers = getattr(gateway, "PROVIDERS", {}) or {}
    except Exception:  # noqa: BLE001
        providers = {}
    for pkey, channel in (("qoder-cn", "QoderCN"), ("qoder-intl", "QoderIntl"),
                          ("codearts", "CodeArts"), ("deveco", "Deveco"),
                          ("joycode", "JoyCode")):
        prov = providers.get(pkey)
        fn = getattr(prov, "rate_table", None) if prov is not None else None
        if fn is None:
            continue
        try:
            table = fn() or {}
        except Exception as e:  # noqa: BLE001
            logger.warning("%s 倍率表失败: %s", pkey, e)
            continue
        if not table:
            continue
        clean: dict[str, float] = {}
        for k, v in table.items():
            try:
                clean[str(k)] = float(v)
            except (TypeError, ValueError):
                continue
        if clean:
            out[channel] = clean

    return {k: v for k, v in out.items() if v}


def _models_from_providers() -> list[dict]:
    """直接读取运行中 provider 实例的模型列表（含动态刷新结果）。

    routeModelId 即 provider 对外暴露的 id —— 各 provider 已按通道前缀命名
    （tr- / wb- / wbie-），前端「请求模型名称」列直接展示该值。
    """
    out: list[dict] = []
    try:
        import main as gateway  # type: ignore
        providers = getattr(gateway, "PROVIDERS", {}) or {}
    except Exception as e:  # noqa: BLE001
        logger.warning("无法访问 PROVIDERS: %s", e)
        return out

    for pkey, prov in providers.items():
        # 注册键可能是 workbuddy-intl（连字符），必须归一化，
        # 否则前端拿不到 CHANNEL_META 而崩溃
        channel = normalize_channel(PROVIDER_TO_CHANNEL.get(pkey, pkey))
        prefix = CHANNEL_PREFIX.get(channel, "")
        try:
            ids = sorted({m.get("id") for m in prov.list_models() if m.get("id")})
        except Exception as e:  # noqa: BLE001
            logger.warning("provider %s 模型列表失败: %s", pkey, e)
            continue
        for mid in ids:
            out.append({
                "id": f"{channel}:{mid}",
                "channel": channel,
                "name": mid[len(prefix):] if prefix and mid.startswith(prefix) else mid,
                "ratio": 0,          # 倍率需联网，由 /models/rates 单独返回
                "ratioUnit": "credits" if channel == "WorkBuddy" else "×",
                "routeModelId": mid,
                "hidden": False,
                "pinned": False,
            })
    return out


@router.get("/models/rates")
async def model_rates():
    """各通道模型积分倍率（联网，与 GUI 模型列表同源）。

    与 /models 分开的原因：倍率需要逐个通道请求上游，耗时秒级；
    模型列表本身是内存读取（毫秒级）。分开后列表能秒开，倍率异步补上。
    """
    data = await _in_thread(_model_rates)
    return {"rates": data, "ts": _now(),
            "channels": sorted(data.keys())}


@router.get("/models")
async def list_models(channel: str | None = None):
    rows = await _in_thread(_models_from_providers)
    if channel and channel != "all":
        rows = [r for r in rows if r["channel"] == channel]
    return {"models": rows, "total": len(rows), "ts": _now()}


@router.post("/models/refresh")
async def refresh_models(payload: dict = Body(default={})):
    """强制各 provider 重新拉取上游模型目录（联网，可能耗时数十秒）。

    ★ 实现变更（2026-09-27，两个 bug 一起修）：

    Bug2（「Event loop is closed / PI_AI_ERROR」的源头之一）：
      旧版把 ``_refresh_all`` 丢进线程池用 ``asyncio.run`` 跑 —— 线程里新建的
      事件循环在 ``asyncio.run`` 返回时被关闭，而 workbuddy-intl / loomy 的
      provider 持有**长寿命** ``httpx.AsyncClient``，连接被绑死在那个循环上。
      此后任何复用该连接的请求（或连接池清理时的 ``aclose``）都会撞上
      ``RuntimeError: Event loop is closed``，错误顺着 SSE 错误块透传给 DSH，
      被归类成 PI_AI_ERROR 展示成「本轮运行失败」。日志实锤：
      2026-09-27 12:38:31 刷新序列里 loomy 报 loop-closed（同轮 trae 正常）。
      修复：本端点本来就是 async —— 直接在**主事件循环**上 ``await``，
      不再新建/销毁循环（await 点都是网络 IO，不会阻塞 FastAPI 循环）。

    Bug1（trae 模型列表缺失且「刷新」无效）：
      旧版的 force 只跳过了 Python 侧 24h TTL；trae provider 转发的 Node 后端
      在拉取失败后一直用静态兜底表（15 个）应付，列表永远缺 glm 等 ~20 个模型。
      修复：force 时给 Node 透传 ``?refresh=1``（server.js 已支持：丢弃缓存
      强制重拉上游）；可选 ``clear=true``（彻底刷新）先打 Node 的
      ``/v1/admin/reconnect`` 让健康检查用 cookie 续期 token —— 首拉 401 的
      根因就是过期 token，续期后重拉必成功。
    """
    def _providers() -> dict:
        import main as gateway  # type: ignore
        return getattr(gateway, "PROVIDERS", {}) or {}

    try:
        providers = await _in_thread(_providers)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"无法访问 PROVIDERS: {e}")

    if bool(payload.get("clear")):
        # 彻底刷新：先让 trae Node 健康检查续期 token（HTTP 转发，安全），
        # 失败不阻断 —— 后续重拉靠 refresh=1 与退避重试兜底。
        trae_prov = providers.get("trae")
        if trae_prov is not None and getattr(trae_prov, "base_url", None):
            try:
                # trust_env=False: 不走残留的环境变量代理 (见 app_paths.ensure_direct_connect)
                async with httpx.AsyncClient(timeout=30.0, trust_env=False) as client:
                    await client.post(f"{trae_prov.base_url.rstrip('/')}/admin/reconnect")
            except Exception as e:  # noqa: BLE001
                logger.warning("trae reconnect 预热失败 (继续刷新): %s", e)

    reloaded, errors = [], []

    # 各 provider 的「重新拉取上游模型目录」方法名不统一：
    #   workbuddy / workbuddy-intl → refresh_models
    #   trae                       → sync_models（转发 Node 后端, force 带 refresh=1）
    # 原先只找 refresh_models，导致 Trae 被静默跳过，「刷新模型列表」按钮对 Trae 无效。
    async def _refresh_one(pkey: str, prov) -> None:
        fn = (getattr(prov, "refresh_models", None)
              or getattr(prov, "sync_models", None))
        if fn is None:
            return
        try:
            await fn(force=True)
            reloaded.append(pkey)
        except Exception as e:  # noqa: BLE001
            errors.append(f"{pkey}: {e!r}")

    # 串行 await 在主循环上执行 —— 绝不再进线程/新事件循环（Bug2 根因）
    for pkey, prov in providers.items():
        await _refresh_one(pkey, prov)

    return {"ok": True, "reloaded": reloaded, "errors": errors[:10],
            "total": len(_models_from_providers())}


@router.post("/models/check")
async def check_model_probe(payload: dict = Body(default={})):
    """「检查该模型」(模型列表右键): 向上游单个模型发一条极短探测请求。

    与 Auto 路由链的「检查」**同核** —— 都走 auto_router.check_model(),
    发"回复ok"极短请求, 只看有没有回复 (探活, 不进路由链配置)。
    区别仅在模型来源: 这里是模型列表的 routeModelId (通道前缀 + 上游模型名),
    无需挂在任何路由链上, 也无需链上超时配置 (用探测上限 30s)。

    body: {model: "tr-..."}   (routeModelId)
    返回: {results: [{model, status: ok|busy|down, latencyMs, detail}]}
      ok=正常(有回复) busy=繁忙(限流/5xx/超时) down=断连(其余失败)
      results 恒为单元素数组 —— 与 /auto-chain/check 同形状, 前端好复用。
    """
    import auto_router as _ar  # type: ignore
    from providers import route_provider as _rp  # type: ignore

    model = str(payload.get("model") or "").strip()
    if not model:
        raise HTTPException(status_code=400, detail="缺少 model 参数")

    try:
        import main as gateway  # type: ignore
        providers = getattr(gateway, "PROVIDERS", {}) or {}
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"无法访问 PROVIDERS: {e}")

    result = await _ar.check_model(_rp, providers, model, 0)
    return {"results": [result], "ts": _now()}


# ─────────────────────────── 积分 / 流水 ───────────────────────────

# ─────────────────────────── Auto 路由链（多条自定义模型路由链） ───────────────────────────
# config.json (v3.2 多链格式):
#   "auto_chain": {"chains": [
#       {"id": "c1726...", "name": "无名1", "enabled": true,
#        "models": [{"model": "tr-...", "timeout": 120}, ...]}]}
# 归一化 / 旧单链格式迁移 / 按链名路由的核心逻辑见 auto_router.py；
# 本端点只做配置读写 + 「检查」探活的编排。


@router.get("/auto-chain")
async def get_auto_chain():
    """读取全部路由链 + 当前全量可选模型（供链编辑界面下拉兜底）。"""
    import auto_router as _ar  # type: ignore

    chains = _ar.load_auto_chains()
    all_models: list[str] = []
    try:
        import main as gateway  # type: ignore
        providers = getattr(gateway, "PROVIDERS", {}) or {}
        for prov in providers.values():
            try:
                all_models.extend(m.get("id") for m in prov.list_models() if m.get("id"))
            except Exception:  # noqa: BLE001
                continue
    except Exception as e:  # noqa: BLE001
        logger.warning("auto-chain 取模型列表失败: %s", e)
    return {"chains": chains,
            "availableModels": sorted(set(all_models)),
            "ts": _now()}


@router.post("/auto-chain")
async def set_auto_chain(payload: dict = Body(...)):
    """整份保存路由链配置。body: {chains: [{id, name, enabled, models[]}]}。"""
    import auto_router as _ar  # type: ignore

    try:
        chains = _ar.sanitize_chains(payload.get("chains"))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    def _work() -> dict:
        cfg = _read_config()
        cfg["auto_chain"] = {"chains": chains}
        _write_config(cfg)
        return {"ok": True, "chains": cfg["auto_chain"]["chains"]}

    return await _in_thread(_work)


@router.post("/auto-chain/create")
async def create_auto_chain():
    """添加一条新路由链：自动命名为「无名N」（N 取未被占用的最小正整数）。"""
    import auto_router as _ar  # type: ignore

    def _work() -> dict:
        cfg = _read_config()
        # load_auto_chains 兼容旧单链格式（自动迁移为「无名1」），再统一归一化
        chains = _ar.sanitize_chains(_ar.load_auto_chains(cfg))
        used = {c["name"] for c in chains}
        n = 1
        while f"无名{n}" in used:
            n += 1
        created = {"id": _ar.new_chain_id(), "name": f"无名{n}",
                   "enabled": True, "models": []}
        chains.append(created)
        cfg["auto_chain"] = {"chains": chains}
        _write_config(cfg)
        return {"ok": True, "chains": chains, "created": created}

    return await _in_thread(_work)


@router.post("/auto-chain/check")
async def check_auto_chain(payload: dict = Body(default={})):
    """「检查」路由链连通性：对链上每个模型向上游发一条极短探测请求。

    body: {chainId: str, model?: str}
      - 只传 chainId     → 检查该链上全部模型（并发）；
      - 再传 model       → 只检查链上这一个模型（右键单模型「检查」）。
    返回: {results: [{model, status: ok|busy|down, latencyMs, detail}]}
      ok=正常(绿) busy=繁忙(黄, 限流/5xx/超时) down=断连(红, 其余失败)
    """
    import asyncio as _aio
    import auto_router as _ar  # type: ignore
    from providers import route_provider as _rp  # type: ignore

    chain_id = str(payload.get("chainId") or "")
    only_model = str(payload.get("model") or "").strip()
    chain = next((c for c in _ar.load_auto_chains() if c.get("id") == chain_id), None)
    if chain is None:
        raise HTTPException(status_code=404, detail="路由链不存在")
    targets = chain.get("models") or []
    if only_model:
        targets = [m for m in targets if m.get("model") == only_model]
        if not targets:
            raise HTTPException(status_code=400, detail="该模型不在这条路由链上")
    if not targets:
        raise HTTPException(status_code=400, detail="路由链上没有模型")

    try:
        import main as gateway  # type: ignore
        providers = getattr(gateway, "PROVIDERS", {}) or {}
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"无法访问 PROVIDERS: {e}")

    results = await _aio.gather(*[
        _ar.check_model(_rp, providers, m["model"], m.get("timeout"))
        for m in targets
    ])
    return {"results": list(results), "ts": _now()}


@router.get("/credits/today")
async def credits_today(channel: str | None = None, limit: int = 500):
    """今日积分概况 + 逐笔流水（本地库聚合，不联网）。

    数据来源：credits_api.usage_rows() 取明细、overview() 取汇总。

    ★ 读失败必须报错, 不能返回零值 (2026-10-19 修):
      旧版把整个聚合包在 try/except 里, 撞上「库被采集器写事务锁住」时只记一行
      warning, 然后照常返回 `stats:{gained:0, used:0}, rows:[]` —— HTTP 仍是 200,
      前端拿到的是一份**形状合法的「今日零消耗」**, 于是看板把故障画成了 0。
      现在先 probe() 探活: 库存在却读不到 → 返回 503 + 明确错误, 前端渲染错误态;
      「库里就是没数据」才返回零值 (那才是真实业务语义)。
    """
    def _work() -> dict:
        import datetime as _dt
        import sys
        if os.path.join(BASE, "scripts") not in sys.path:
            sys.path.insert(0, os.path.join(BASE, "scripts"))
        import credits_api  # type: ignore

        plat = _platform_of(channel)
        today = _dt.date.today().isoformat()

        # 探活: 库存在但读不到 → 直接报错, 绝不交出一份假的全 0
        ok, why = credits_api.probe()
        if not ok:
            raise HTTPException(
                status_code=503,
                detail={"message": f"积分流水库暂时读不到：{why}",
                        "type": "credits_unavailable"},
            )

        rows: list[dict] = []
        stats = {"gained": 0.0, "used": 0.0}
        try:
            raw = credits_api.usage_rows(start=today, end=today, platform=plat,
                                         limit=max(1, min(int(limit), 2000)))
            for r in raw:
                ch = PROVIDER_TO_CHANNEL.get(r.get("platform") or "",
                                             r.get("platform") or "")
                rows.append({
                    "id": f"{ch}:{r.get('uid')}:{r.get('ts')}",
                    "channel": ch,
                    "account": r.get("account") or str(r.get("uid") or ""),
                    "model": r.get("model") or "",
                    "ts": int(r.get("ts") or 0),
                    "amount": float(r.get("credits") or 0),
                })
            ov = credits_api.overview(start=today, end=today, platform=plat)
            net = ov.get("net") or {}
            stats["gained"] = float(net.get("gained") or 0)
            stats["used"] = float(net.get("spent") or 0)
        except HTTPException:
            raise
        except Exception as e:  # noqa: BLE001
            # 聚合中途失败同样不能返回假零值 —— 交给前端当错误态渲染
            logger.warning("today 聚合失败: %s", e)
            raise HTTPException(
                status_code=503,
                detail={"message": f"积分聚合失败：{e}",
                        "type": "credits_unavailable"},
            )

        return {"stats": stats, "rows": rows, "updatedAt": _now()}

    return await _in_thread(_work)


def _platform_of(channel: str | None) -> str | None:
    """前端通道名 → credits_api 的平台键（all/None → None 表示不收窄）。"""
    if not channel or channel == "all":
        return None
    return CHANNEL_TO_PROVIDER.get(channel, channel)


@router.post("/credits/refresh")
async def refresh_credits(payload: dict = Body(default={})):
    """催一次流水采集（usage_collector --collect），供积分看板的「刷新」调用。

    为什么需要它
    ------------
    `/credits/today` 与 `/credits/week` 都是**只读本地流水库**的聚合（毫秒级），
    而库由后台每 5 分钟采集一次。前端「刷新」若只重读这两个端点，拿到的还是
    同一份快照 —— 用户看到的就是「点了刷新，数字一点没变」。

    本端点把「采集」这一步显式暴露给前端：先采、再读，刷新才真的有新数据。
    采集是**增量**的（usage_collector 按天/按账号续采），重复调用幂等。

    实现复用 app_runtime 的定时任务脚本，不重写采集逻辑（命令行拼装见
    {@link _signin_argv}，打包态走 task shim 按文件名路由到内置模块）。
    采集失败不抛错：库中仍有上一次的数据，前端刷新照常进行
    （返回 ok=false + error 供展示）。
    """
    def _work() -> dict:
        import subprocess

        argv = _signin_argv("usage_collector.py", ["--collect"])
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        try:
            p = subprocess.run(  # noqa: S603
                argv, cwd=BASE, capture_output=True, text=True, timeout=180,
                creationflags=flags, encoding="utf-8", errors="replace",
            )
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": "采集超时（>180s）", "ts": _now()}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": repr(e)[:200], "ts": _now()}

        tail = (p.stdout or "").strip().splitlines()[-3:]
        return {
            "ok": p.returncode == 0,
            "exitCode": p.returncode,
            "detail": " / ".join(tail)[:300],
            "ts": _now(),
        }

    return await _in_thread(_work)


@router.get("/credits/week")
async def credits_week(offset: int = 0, channel: str | None = None):
    """周维度：统计卡 + 每日三通道堆叠数据（本地库聚合，不联网）。

    空白天数会被补齐为 0，保证前端 X 轴始终是 7 列。
    """
    def _work() -> dict:
        import datetime as _dt
        import sys
        if os.path.join(BASE, "scripts") not in sys.path:
            sys.path.insert(0, os.path.join(BASE, "scripts"))
        import credits_api  # type: ignore

        today = _dt.date.today()
        monday = today - _dt.timedelta(days=today.weekday()) + _dt.timedelta(weeks=offset)
        sunday = monday + _dt.timedelta(days=6)
        s, e = monday.isoformat(), sunday.isoformat()
        plat = _platform_of(channel)

        # 七天骨架：无论库中有无数据都返回完整 7 列
        daily: dict[str, dict] = {}
        for d in range(7):
            day = (monday + _dt.timedelta(days=d)).isoformat()
            daily[day] = {"day": day,
                          **{ch: 0.0 for ch in WEEK_CHANNELS}}

        stats = {"gained": 0.0, "used": 0.0}
        # 探活: 同 /credits/today —— 读不到就报错, 不交出一份「全周零消耗」的假数据
        ok, why = credits_api.probe()
        if not ok:
            raise HTTPException(
                status_code=503,
                detail={"message": f"积分流水库暂时读不到：{why}",
                        "type": "credits_unavailable"},
            )
        try:
            for r in credits_api.usage_daily(start=s, end=e, platform=plat):
                day = r.get("day")
                ch = PROVIDER_TO_CHANNEL.get(r.get("platform") or "",
                                             r.get("platform") or "")
                if day in daily:
                    # ★ 不按「已知通道」过滤 —— 出现未登记的通道名也要照实累加，
                    #   绝不静默丢数据（2026-10-24 修：正是这个过滤把三个新通道丢了）。
                    daily[day][ch] = (daily[day].get(ch, 0.0)
                                      + float(r.get("credits") or 0))
            ov = credits_api.overview(start=s, end=e, platform=plat)
            net = ov.get("net") or {}
            stats["gained"] = float(net.get("gained") or 0)
            stats["used"] = float(net.get("spent") or 0)
        except HTTPException:
            raise
        except Exception as e2:  # noqa: BLE001
            logger.warning("week 聚合失败: %s", e2)
            raise HTTPException(
                status_code=503,
                detail={"message": f"积分聚合失败：{e2}",
                        "type": "credits_unavailable"},
            )

        return {
            "stats": stats,
            "daily": [daily[(monday + _dt.timedelta(days=i)).isoformat()]
                      for i in range(7)],
            "startDay": s,
            "endDay": e,
            "offset": offset,
            "updatedAt": _now(),
        }

    return await _in_thread(_work)


# ─────────────────────────── Loomy 登录（图形化） ───────────────────────────
# 两条通道都能出可用账号, 但**只有桌面通道的 session 能鉴权对话**:
#   * 桌面通道 (讯飞账号服务 account.xfinfr.com, HMAC 签名): 短信登录 → session
#     —— 这个 session 同时当 chat 的 Bearer 与 token 头, 积分从本账号扣。
#   * Web 通道 (loomy.xunfei.cn): 短信登录 → cookie 会话, 仅 /web/api/* 可用,
#     打 /api/v1/chat/completions 会回 100002。它的价值是查余额/签到。
#
# 鉴权整改后「一人一号、各扣各的」全靠桌面通道, 因此界面默认走桌面登录;
# Web 通道作为补充保留 (历史账号仍可查积分)。
# 结论来源: LOOMY_鉴权整改文档 + 本机实测 (见 MEMORY.md)。

_PHONE_RE = re.compile(r"^1\d{10}$")


def _loomy_client():
    import sys
    if os.path.join(BASE, "scripts") not in sys.path:
        sys.path.insert(0, os.path.join(BASE, "scripts"))
    import loomy_client  # type: ignore
    return loomy_client


@router.post("/accounts/loomy/desktop-send-code")
async def loomy_desktop_send_code(payload: dict = Body(...)):
    """桌面通道 (讯飞账号服务) 发送短信验证码。body: {phone} → {ok, messageId|error}。"""
    phone = str(payload.get("phone") or "").strip()
    if not _PHONE_RE.match(phone):
        raise HTTPException(status_code=400, detail="手机号格式不正确（应为 1 开头的 11 位号码）")

    def _work() -> dict:
        lc = _loomy_client()
        ok, r = lc.send_sms_code(phone)
        if ok:
            return {"ok": True, "messageId": str(r or "")}
        return {"ok": False, "messageId": "", "error": str(r)[:200]}

    return await _in_thread(_work)


@router.post("/accounts/loomy/desktop-login")
async def loomy_desktop_login(payload: dict = Body(...)):
    """桌面通道短信登录。body: {phone, code, messageId}。

    成功后把本账号的 session 写入 config.json providers.loomy.accounts,
    该 session 即网关对话的 Bearer —— 积分记在该账号自己头上。
    """
    phone = str(payload.get("phone") or "").strip()
    code = str(payload.get("code") or "").strip()
    message_id = str(payload.get("messageId") or "")
    if not _PHONE_RE.match(phone):
        raise HTTPException(status_code=400, detail="手机号格式不正确")
    if not re.match(r"^\d{4,8}$", code):
        raise HTTPException(status_code=400, detail="验证码格式不正确")
    if not message_id:
        raise HTTPException(status_code=400, detail="缺少 messageId（请先获取验证码）")

    def _work() -> dict:
        lc = _loomy_client()
        ok, r = lc.login_by_sms(phone, code, message_id)
        if not ok:
            return {"ok": False, "error": str(r)[:200]}
        acct = lc.save_session(r.get("userid", ""), r.get("session", ""), phone)
        # ★ 2026-10-14 假断连修复: 登录只写 config.json, 而失效标记活在网关
        #   进程内存里 —— 不在这里清牌, 页面就会「刚重新添加又显示断连」,
        #   直到恰好有一发 loomy 请求落地才自愈（用户看到的正是这个）。
        #   清牌后若新 session 仍无效, 下一发请求会立刻重新标红, 不掩盖真故障。
        cleared = _clear_channel_runtime("loomy", acct.get("userid", ""))
        return {"ok": True, "userid": acct.get("userid", ""),
                "name": acct.get("name", ""), "runtimeCleared": cleared}

    return await _in_thread(_work)


@router.post("/accounts/loomy/send-code")
async def loomy_send_code(payload: dict = Body(...)):
    """Web 端发送短信验证码。body: {phone} → {ok, messageId|error}。"""
    phone = str(payload.get("phone") or "").strip()
    if not _PHONE_RE.match(phone):
        raise HTTPException(status_code=400, detail="手机号格式不正确（应为 1 开头的 11 位号码）")

    def _work() -> dict:
        lc = _loomy_client()
        ok, r = lc.web_send_sms_code(phone)
        if ok and isinstance(r, dict):
            return {"ok": True, "messageId": r.get("messageId") or ""}
        return {"ok": False, "messageId": "", "error": str(r)[:200]}

    return await _in_thread(_work)


@router.post("/accounts/loomy/web-login")
async def loomy_web_login(payload: dict = Body(...)):
    """Web 端短信验证码登录。body: {phone, code, messageId}。

    成功后 cookie 会话写入 config.json providers.loomy.accounts（kind=web）。
    注意: Web cookie 仅能访问 /web/api/*（查余额/签到）, **不能鉴权对话** ——
    对话请用 desktop-login 拿 session。
    """
    phone = str(payload.get("phone") or "").strip()
    code = str(payload.get("code") or "").strip()
    message_id = str(payload.get("messageId") or "")
    if not _PHONE_RE.match(phone):
        raise HTTPException(status_code=400, detail="手机号格式不正确")
    if not re.match(r"^\d{4,8}$", code):
        raise HTTPException(status_code=400, detail="验证码格式不正确")
    if not message_id:
        raise HTTPException(status_code=400, detail="缺少 messageId（请先获取验证码）")

    def _work() -> dict:
        lc = _loomy_client()
        ok, r = lc.web_login(phone, code, message_id)
        if not ok:
            return {"ok": False, "error": str(r)[:200]}
        acct = lc.save_web_session(phone, r["cookies"], r.get("deviceId", ""), r.get("me"))
        return {"ok": True, "userid": acct.get("userid", ""), "name": acct.get("name", "")}

    return await _in_thread(_work)


@router.get("/accounts/loomy/session")
async def loomy_web_session(phone: str):
    """校验某手机号的 Web 会话是否仍有效（GET /web/api/auth/me 探测）。"""
    if not _PHONE_RE.match(phone):
        raise HTTPException(status_code=400, detail="手机号格式不正确")

    def _work() -> dict:
        lc = _loomy_client()
        for a in lc.load_web_accounts():
            if a.get("phone") == phone:
                ok, me = lc.web_me(a.get("cookies") or {})
                nick = ""
                if ok and isinstance(me, dict):
                    d = me.get("data") or me
                    for k in ("nickname", "nickName", "name", "phone"):
                        if d.get(k):
                            nick = str(d[k])
                            break
                return {"valid": bool(ok), "nickname": nick, "checkedAt": _now()}
        return {"valid": False, "nickname": "", "checkedAt": _now(),
                "error": "未找到该手机号的 Web 会话"}

    return await _in_thread(_work)


# ─────────────────────────── API 密钥 ───────────────────────────

def _api_store():
    import sys
    if os.path.join(BASE, "scripts") not in sys.path:
        sys.path.insert(0, os.path.join(BASE, "scripts"))
    import api_store  # type: ignore
    return api_store


@router.get("/api-keys")
async def list_api_keys():
    """API 密钥列表（只读 config.json 的 api_keys，毫秒级）。

    api_store.list_apis() 返回 [(name, key, created_at)]；created_at 为 0 表示
    老配置里没有该字段（前端显示「—」，不再伪造 1970）。
    前端用 key 本身作为行标识（key 唯一且不可变）。

    读的时候顺手做一次旧结构迁移：把顶层 api_key/api_key_name 并入 api_keys。
    放在这里是为了「即使网关先于配置改动启动，用户点开这一页也能自愈」。
    """
    def _work() -> list[dict]:
        store = _api_store()
        cfg = store.load_config()
        try:
            if store.ensure_api_keys(cfg):
                cfg = store.load_config()      # 迁移已落盘，重新读取
        except Exception as e:  # noqa: BLE001
            logger.warning("API 密钥结构统一失败: %s", e)
        items = []
        for i, row in enumerate(store.list_apis(cfg)):
            name, key, created = (list(row) + [None, None, 0])[:3]
            items.append({
                "id": f"key-{i}",
                "name": name or f"无名{i + 1}",
                "key": key or "",
                "createdAt": int(created or 0),
            })
        return items

    rows = await _in_thread(_work)
    return {"apiKeys": rows, "total": len(rows)}


@router.post("/api-keys/create")
async def create_api_key(payload: dict = Body(default={})):
    def _work() -> dict:
        store = _api_store()
        cfg = store.load_config()
        name, key, created = store.create_api(cfg,
                                              str(payload.get("name") or ""))
        return {"ok": True, "name": name, "key": key, "createdAt": created}

    return await _in_thread(_work)


@router.post("/api-keys/rename")
async def rename_api_key(payload: dict = Body(...)):
    """body: {key, name}。"""
    def _work() -> dict:
        store = _api_store()
        cfg = store.load_config()
        old = str(payload.get("key") or "")
        name = str(payload.get("name") or "").strip()
        if not old or not name:
            raise HTTPException(status_code=400, detail="key 与 name 必填")
        if not store.rename_api(cfg, old, name):
            raise HTTPException(status_code=404, detail="密钥不存在")
        return {"ok": True}

    return await _in_thread(_work)


@router.post("/api-keys/delete")
async def delete_api_key(payload: dict = Body(...)):
    """body: {key}。v3.0 起所有密钥一视同仁，均可删除 —— **但最后一条不许删**。

    ★ 为什么必须拦（2026-09-16 实测事故，用户报「拿不到后端数据」）：
      密钥是管理面**唯一**的凭据。用户在本页面把密钥依次删完的那一刻，
      正在发请求的客户端（桌面端自己！）当场全部 401 且**无法自救** ——
      「创建密钥」本身也要鉴权，界面从此只能显示「无法连接后端网关 /
      界面已就绪，但拿不到后端数据」。
      更麻烦的是恢复路径：网关仅在**下次重启**时才由
      `api_store.ensure_api_keys()` 补一条新密钥，而那条新密钥对「还开着」的
      客户端又是一把没见过的钥匙（旧进程缓存的是已删密钥）→ 继续 401。
      用户唯一的出路是重启桌面端，而他看到的提示是「后端 45 秒内仍未就绪」，
      与真实原因（密钥被自己删空了）完全对不上。
      拦住这一步，整条链就不会发生。
    """
    def _work() -> dict:
        store = _api_store()
        cfg = store.load_config()
        key = str(payload.get("key") or "")
        if not key:
            raise HTTPException(status_code=400, detail="key 必填")

        rows = cfg.get("api_keys") or []
        if key in [a.get("key") for a in rows] and len(rows) <= 1:
            raise HTTPException(
                status_code=400,
                detail="至少需要保留一条 API 密钥：删掉最后一条会让所有客户端"
                       "（包括本界面）立即失去访问权限，只能改 config.json 或重启网关才能恢复",
            )
        if not store.delete_api(cfg, key):
            raise HTTPException(status_code=404, detail="密钥不存在")
        return {"ok": True}

    return await _in_thread(_work)


# ─────────────────────────── 网关信息 / 日志 / 进程 ───────────────────────────

@router.get("/gateway")
async def gateway_info():
    cfg = await _in_thread(_read_config)
    port = int(cfg.get("port", 8000))
    host = str(cfg.get("host", "127.0.0.1"))
    disp = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    return {
        "openaiBase": f"http://{disp}:{port}/v1",
        "chatEndpoint": f"http://{disp}:{port}/v1/chat/completions",
        "anthropicBase": f"http://{disp}:{port}",
    }


@router.get("/logs")
async def list_logs(lines: int = 300):
    """读取网关运行日志尾部（只读，最多 2000 行）。"""
    def _work() -> list[dict]:
        path = os.path.join(BASE, "logs", "gateway_out.log")
        if not os.path.exists(path):
            return []
        n = max(1, min(int(lines), 2000))
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                buf = f.readlines()[-n:]
        except Exception:  # noqa: BLE001
            return []
        out = []
        for i, ln in enumerate(buf):
            t = ln.rstrip("\n")
            low = t.lower()
            if "error" in low or "[err]" in low:
                lvl = "error"
            elif "warn" in low:
                lvl = "warn"
            elif "[ok]" in low or "[done]" in low or "success" in low:
                lvl = "success"
            else:
                lvl = "info"
            out.append({"id": i, "level": lvl, "text": t, "ts": _now()})
        return out

    rows = await _in_thread(_work)
    return {"logs": rows, "total": len(rows)}


@router.get("/version")
async def admin_version():
    """当前版本 / 通道 / 发布仓库（设置页版本信息卡片的唯一数据源）。

    ★ 为什么把 `repo` 也放进来：前端原先自己硬编码了一个 `UPDATE_REPO`
      占位常量用于「检查更新」的提示文案，于是**检查之前**（还没有
      `updateInfo`）界面显示的是 `github.com/owner/open-ai/releases` ——
      与真实发布仓库不一致，用户看到的是个假地址。仓库名只有后端知道
      （`version.py` 的 `UPDATE_REPO`，可用环境变量覆盖），因此由这里下发，
      前端不再持有任何仓库常量。
    """
    def _work() -> dict:
        return {"current": _app_version(), "channel": UPDATE_CHANNEL,
                "repo": UPDATE_REPO}

    return await _in_thread(_work)


# ─────────────────────────── 设置：开机自启 ───────────────────────────

def _startup_dir() -> str | None:
    appdata = os.environ.get("APPDATA", "")
    if not appdata:
        return None
    return os.path.join(appdata, "Microsoft", "Windows", "Start Menu",
                        "Programs", "Startup")


def _autostart_vbs() -> str:
    r"""生成「开机自启」的 VBS 内容 —— 必须按安装形态分叉。

    ★ 原来两侧都固定指向 `<安装根>\start_hidden.ps1`，那是**源码形态**的脚本:
      它依赖 `.venv\` 与 `runtime\Scripts\`, 而 exe 打包安装里这两样都不存在,
      且 start_hidden.ps1 本身也没有打进安装包 —— 于是用户在界面里打开自启开关,
      VBS 写得漂漂亮亮, 开机时却什么都不发生 (静默失效, 无任何报错)。

    打包形态改为两步, 都以隐藏窗口运行:
      1) `open-ai.exe start`  —— 先把 Broker/网关/Trae/定时任务整棵树拉起来,
         这样即使桌面端哪天又起不来, 后端仍然在跑 (别让界面成为唯一的启动路径);
      2) `desktop\open-ai-desktop.exe --minimized` —— 再开界面并驻留托盘,
         托盘图标必须由桌面端创建 (只拉 Broker 会得到「后端在跑但托盘没图标」)。
    """
    head = 'Set sh = CreateObject("WScript.Shell")\r\n'
    packaged = os.path.isfile(os.path.join(BASE, "open-ai-gateway.exe"))
    if packaged:
        cli = os.path.join(BASE, "open-ai.exe")
        app = os.path.join(BASE, "desktop", "open-ai-desktop.exe")
        lines = []
        if os.path.isfile(cli):
            lines.append('sh.Run """%s"" start", 0, True' % cli)
        if os.path.isfile(app):
            lines.append('sh.Run """%s"" --minimized", 0, False' % app)
        if not lines:
            raise HTTPException(
                status_code=500,
                detail="安装目录里找不到 open-ai.exe 或 desktop\\open-ai-desktop.exe，"
                       "无法配置开机自启（安装包可能不完整）")
        return head + "\r\n".join(lines) + "\r\n"
    # 源码形态：沿用隐藏 PowerShell 引导（它自己会建 shim 并调 bootstrap）
    ps1 = os.path.join(BASE, "start_hidden.ps1")
    return (head + 'sh.Run "powershell.exe -NoProfile -ExecutionPolicy Bypass '
            '-WindowStyle Hidden -File ""' + ps1 + '""", 0, False\r\n')


def _autostart_target() -> str | None:
    """开机自启的落地点：启动文件夹下的 open-ai-autostart.vbs

    与 GUI「开机自启动」开关指向同一文件 —— 两侧状态天然一致。
    """
    sd = _startup_dir()
    return os.path.join(sd, "open-ai-autostart.vbs") if sd else None


# ── 遗留文件名: open-ai-autostart.bat ──────────────────────────────────────
# ★ v3.3 修「不管开不开都会开机自启」的根因（2026-10-12, portable 版实测）:
#   同一个「开机自启」功能历史上被**两套机制**各写一个文件到启动文件夹 ——
#     安装器 installer.py::_setup_autostart → open-ai-autostart.bat
#     网关/GUI admin_api.py::_autostart_target → open-ai-autostart.vbs
#   而 GUI 开关只读写 .vbs。于是用户在界面里关掉自启 → 只删掉了 .vbs,
#   安装器写的 .bat **原样留在启动文件夹里继续生效** → 表现为
#   「开关关掉了，但开机还是自启」，且界面显示「已关闭」(读的也是 .vbs)，
#   两侧状态各说各话、完全看不出问题。
#   卸载器同病: 只删 .bat → 卸载后 .vbs 还在自启。
#
#   修法: 以 .vbs 为**唯一**落地点(网关是唯一 owner, 内容也更完整 —— 先拉
#   后端再起托盘), 凡开关动作一律**连带清扫遗留 .bat**, 让老装机自愈。
AUTOSTART_LEGACY_NAMES = ("open-ai-autostart.bat",)


def _autostart_legacy_paths() -> list[str]:
    """启动文件夹里遗留的旧自启文件（开关/卸载都必须一并清掉）。"""
    sd = _startup_dir()
    if not sd:
        return []
    return [os.path.join(sd, n) for n in AUTOSTART_LEGACY_NAMES]


def _purge_legacy_autostart() -> list[str]:
    """删除遗留自启文件, 返回实际删掉的文件名列表。

    静默容错: 清理失败不能连带让「关闭自启」这个动作失败 ——
    否则用户会遇到「点了关闭但报错」, 反而更糟。
    """
    removed = []
    for p in _autostart_legacy_paths():
        try:
            if os.path.isfile(p):
                os.remove(p)
                removed.append(os.path.basename(p))
        except Exception as e:  # noqa: BLE001
            logger.warning("清理遗留自启文件失败 %s: %s", p, e)
    return removed


def setup_cors(app, extra_origins: list[str] | None = None) -> None:
    """为管理面开启 CORS。

    为什么需要：**打包后的 Tauri 应用**中前端运行在 WebView2 的
    ``http://tauri.localhost``（或 ``https://tauri.localhost``），而网关在
    ``http://127.0.0.1:8000`` —— 跨 origin，浏览器会拦截未授权响应。
    开发态经 Vite 代理是同源，不触发 CORS；打包态必须显式放行。

    安全边界：只放行本机 Tauri / localhost 来源，不开放 * 与任意公网域名。
    """
    from fastapi.middleware.cors import CORSMiddleware

    origins = [
        "http://tauri.localhost",
        "https://tauri.localhost",
        "http://localhost",
        "http://localhost:1420",
        "http://127.0.0.1:1420",
        # Vite 开发服务器可能在其它端口（port 漂移时的兜底）
        "http://localhost:5173",
        "http://127.0.0.1:5173",
    ]
    if extra_origins:
        origins.extend(extra_origins)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        # 兼容 Tauri 自定义协议与任意本机端口
        allow_origin_regex=r"^(https?://(localhost|127\.0\.0\.1|tauri\.localhost)(:\d+)?|tauri://localhost)$",
        allow_credentials=False,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type"],
        max_age=600,
    )


@router.get("/settings/autostart")
async def get_autostart():
    def _work() -> dict:
        dst = _autostart_target()
        # 遗留 .bat 若在, 说明这是「开关关不掉」的老装机 ——
        # 只要 .vbs 不在(即界面显示已关闭), 就把遗留文件一并清掉, 让状态自愈。
        # .vbs 在(用户开着自启)时不动遗留文件, 避免误删正在生效的那份。
        if dst and not os.path.isfile(dst):
            _purge_legacy_autostart()
        return {"enabled": bool(dst) and os.path.isfile(dst),
                "path": dst or ""}

    return await _in_thread(_work)


@router.post("/settings/autostart")
async def set_autostart(payload: dict = Body(...)):
    """写入/移除开机自启（与 GUI 同一份 VBS 逻辑，保持两侧语义一致）。

    ★ 关闭时**连带清扫**历史遗留的 open-ai-autostart.bat（见常量上方说明）:
      否则「关掉开关但开机仍自启」的老 bug 在老装机上永远修不好。
    """
    enable = bool(payload.get("enabled"))

    def _work() -> dict:
        dst = _autostart_target()
        if not dst:
            raise HTTPException(status_code=500, detail="无法定位启动文件夹")
        try:
            if enable:
                vbs = _autostart_vbs()
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                # 启动文件夹路径可能含中文 → 用 GBK 写入，WScript 才能正确读取
                with open(dst, "w", encoding="gbk", newline="") as f:
                    f.write(vbs)
                # 写了新机制就把旧机制清掉, 否则两份同时生效 = 开机起两次
                removed = _purge_legacy_autostart()
                return {"ok": True, "enabled": True, "path": dst,
                        "purged": removed}
            if os.path.isfile(dst):
                os.remove(dst)
            removed = _purge_legacy_autostart()
            return {"ok": True, "enabled": False, "path": dst,
                    "purged": removed}
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=f"设置失败: {e}")

    return await _in_thread(_work)


@router.post("/version/check")
async def check_update(payload: dict = Body(default={})):
    """检查 GitHub 最新 release 并挑出本通道的安装包。

    判定逻辑（详见上方 `_is_newer` 的说明）：
      * 只有 latest **严格新于** 本机版本才算「有更新」——
        同版本（`v3.1` vs `local-v3.1`）与更旧的版本都不再误判；
      * 同时按 `UPDATE_CHANNEL` 在 assets 里精确匹配安装包，
        取不到就报 `assetMissing`，让界面说清「这个 release 里没有你这条通道的包」，
        而不是等到下载完才发现装错通道。

    失败（网络不通 / 仓库不存在）一律返回 `hasUpdate=False` 并带上 `error`，
    不抛异常 —— 设置页是常驻界面，不能因为 GitHub 抽风就整页报错。
    """
    def _work() -> dict:
        current = _app_version()
        rel = _fetch_latest_release()
        tag = rel["tag"]
        asset = _pick_asset(rel["assets"], UPDATE_CHANNEL)
        has = bool(tag) and _is_newer(tag, current)
        # 有更新但匹配不到本通道安装包 → 明确告诉用户，而不是静默「无更新」
        asset_missing = bool(has and not asset)
        return {
            "current": current,
            "latest": tag or current,
            "channel": UPDATE_CHANNEL,
            "repo": UPDATE_REPO,
            "hasUpdate": has,
            "assetMissing": asset_missing,
            "assetName": (asset or {}).get("name") or "",
            "assetSize": int((asset or {}).get("size") or 0),
            "notes": rel["error"],
        }

    return await _in_thread(_work)


@router.post("/version/download")
async def download_update(payload: dict = Body(default={})):
    """下载本通道的最新安装包到 `data/updates/`（后台线程 + 进度状态）。

    幂等：同一版本若已下载完成，直接复用磁盘上的文件，不重复拉 34MB/400MB。
    返回后前端轮询 `/version/update-state` 展示进度，完成后弹确认框。
    """
    def _work() -> dict:
        st = _update_state_get()
        # 下载中：直接告诉前端「已经在下了」，避免连点开出两条下载线程
        if st["phase"] == "downloading":
            return {"ok": True, "phase": "downloading", "version": st["version"]}

        rel = _fetch_latest_release()
        tag = rel["tag"]
        if not tag:
            raise HTTPException(status_code=502,
                                detail="查询 GitHub 发布失败：%s"
                                       % (rel["error"] or "网络不可达"))
        current = _app_version()
        if not _is_newer(tag, current):
            raise HTTPException(status_code=409,
                                detail="当前已是最新版本（%s）" % current)
        asset = _pick_asset(rel["assets"], UPDATE_CHANNEL)
        if not asset:
            raise HTTPException(
                status_code=404,
                detail="release %s 中没有 %s 通道的安装包"
                       % (tag, UPDATE_CHANNEL))

        url = str(asset.get("browser_download_url") or "")
        name = str(asset.get("name") or "installer.exe")
        os.makedirs(UPDATE_DIR, exist_ok=True)
        dest = os.path.join(UPDATE_DIR, name)

        # 同一版本已下载过 → 复用（并核对字节数，防止半个文件被当成完整包）
        want = int(asset.get("size") or 0)
        if (st["phase"] == "ready" and st["version"] == tag
                and os.path.isfile(dest)
                and (not want or os.path.getsize(dest) == want)):
            return {"ok": True, "phase": "ready", "version": tag,
                    "path": dest, "reused": True}

        _update_state_set(phase="downloading", percent=0.0, received=0,
                          total=want, version=tag, path=dest, error="")
        threading.Thread(target=_download_installer,
                         args=(url, dest, tag), daemon=True).start()
        return {"ok": True, "phase": "downloading", "version": tag,
                "path": dest, "size": want}

    return await _in_thread(_work)


@router.get("/version/update-state")
async def update_state():
    """查询更新包下载状态（前端轮询用，只读内存状态）。

    相位只有 idle / downloading / ready / error 四种 —— 安装阶段的进度由
    桌面端界面本地维护，不经过网关（见上方 `_UPDATE_STATE` 的说明）。
    """
    return _update_state_get()


@router.get("/health")
async def admin_health():
    """管理面自检：各子系统可达性（供前端状态条使用）。"""
    def _work() -> dict:
        cfg = _read_config()
        prov = cfg.get("providers") or {}
        accounts = sum(len((prov.get(k) or {}).get("accounts") or [])
                       for k in CHANNEL_TO_PROVIDER.values())
        return {
            "ok": True,
            "configLoaded": bool(cfg),
            "providers": list(prov.keys()),
            "accounts": accounts,
            "ts": _now(),
        }

    return await _in_thread(_work)
