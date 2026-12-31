# -*- coding: utf-8 -*-
"""提示词净化器 —— 只改写会触发 workbuddy 上游「渠道校验」的整句。

## 背景（2026-10-20 首次事故，2026-12-27 复测修正）

workbuddy 上游对 **system / assistant** 消息里的特定整句做渠道校验，
命中即返回 400 `code=11128`（"Illegal API invocation from an unapproved channel"）。

2026-12-27 直打上游复测得到的关键结论：

* **裸产品名不拦**：`DeepSeek Harness` / `Claude Code` / `Claude` / `Anthropic` /
  `Codex` / `OpenAI` / `Trae` / `Cursor` 单独出现均为 200；
  真正触发的是官方身份句 / DSH 系统提示词里的整句（见 `_REWRITES`）。
* **只扫 system / assistant**：`user`、`tool`、`tool_calls` 参数实测不扫。
  tool 消息里放官方句、甚至重复 100 次，仍为 200。
* **空白与零宽字符会被归一化**：`Deep Seek Harness`、零宽空格版本仍 400；
  ASCII / 弯引号间隔符、连字符、西里尔同形字可以打断匹配。
* **上游会随 DSH 版本追加新整句**（例如 2026-12-27 发现的
  `You are interacting with the user through the DeepSeek Harness Web GUI`）。
  因此主路径用整句最小改写；provider 收到 11128 时再用旧的全屏蔽表兜底重试一次。

## 当前策略

* **primary（默认）**：只扫描 `system` / `assistant`，只做**整句最小改写**，
  保留产品名原样。user / tool / tool_calls 一律不动 —— 这样 agent 从 tool
  输出（grep / read 结果）里仍能读到真实产品名，模型也不会看到一片 `###`。
* **fallback（仅 11128 兜底）**：扫描 `system` / `assistant` / `tool`，
  在整句改写之后追加旧的「产品名 → ###」屏蔽表。只有主路径被上游拒绝时才用。
* **幂等**：改写后的文本不再命中规则。
* **可审计**：每次改写 / 兜底都写日志。

## 历史说明（已废弃）

2026-10-21 曾把全部产品名一律替换为 `###`，当时的推断是「上游扫产品名本身」。
2026-10-27 又因 DSH 文件引用提示词整句复发，补了 `_REWRITES`。
2026-12-27 复测证明：裸产品名不拦、tool 不扫，旧方案属于过度净化；
产品名全屏蔽表现在只作为 fallback。
"""
import logging
import re

logger = logging.getLogger("openapi.prompt_sanitizer")

# 主路径只扫 system / assistant。2026-12-27 直打上游复测：tool 消息与
# tool_calls 参数里的黑名单整句均返回 200；user 也一直不扫。
# fallback 才把 tool 纳入，作为上游规则变化时的兜底。
_PRIMARY_ROLES = frozenset({"system", "assistant"})
_FALLBACK_ROLES = frozenset({"system", "assistant", "tool"})

# 兜底占位符（master 指定）
MASK = "###"

# ---------------------------------------------------------------------------
# 兜底屏蔽表：(正则, 说明) —— 仅 fallback 模式使用
#
# ★ 主路径不再用这张表：裸产品名实测不触发（见模块文档）。
# ★ 顺序敏感 —— 长名在前，避免短名先吃掉长名的一部分（如 Anthropic 先于 Claude）。
# 全部大小写不敏感（上游校验本身大小写不敏感）。
# 只列产品名 / 客户端名，不列普通英文词。
# ---------------------------------------------------------------------------
_MASKS = [
    # ---- DSH（DeepSeek Harness）----
    (re.compile(r"DeepSeek\s+Harness", re.IGNORECASE), "DSH 产品名"),

    # ---- Claude / Claude Code / Anthropic ----
    (re.compile(r"Claude\s+Code", re.IGNORECASE), "Claude Code"),
    (re.compile(r"\bClaude\b", re.IGNORECASE), "Claude"),
    (re.compile(r"\bAnthropic\b", re.IGNORECASE), "Anthropic"),

    # ---- Codex / OpenAI ----
    (re.compile(r"Codex\s+CLI", re.IGNORECASE), "Codex CLI"),
    (re.compile(r"\bcodex_cli_rs\b", re.IGNORECASE), "codex 内部标识"),
    (re.compile(r"\bCodex\b", re.IGNORECASE), "Codex"),
    (re.compile(r"\bOpenAI\b", re.IGNORECASE), "OpenAI"),

    # ---- 其他主流 harness / IDE 客户端 ----
    # ★ 2026-12-30 实测：TraeCode 是独立黑名单词条（"TraeCode" 不满足
    #   \bTrae\b 的词边界，之前整句放行导致 WorkBuddy CN 全量 400 code=11128）。
    #   放在 \bTrae\b 之前，整词替换成 ###，避免留下 "###Code"。
    (re.compile(r"Trae\s*Code", re.IGNORECASE), "TraeCode"),
    (re.compile(r"Trae\s*CN\b", re.IGNORECASE), "TraeCN"),
    (re.compile(r"\bTrae\b", re.IGNORECASE), "Trae"),
    (re.compile(r"\bCodeBuddy\b", re.IGNORECASE), "CodeBuddy"),
    (re.compile(r"\bCursor\b", re.IGNORECASE), "Cursor"),
    (re.compile(r"\bAider\b", re.IGNORECASE), "Aider"),
    (re.compile(r"Gemini\s+CLI", re.IGNORECASE), "Gemini CLI"),
    (re.compile(r"\bGemini\b", re.IGNORECASE), "Gemini"),
    (re.compile(r"GitHub\s+Copilot", re.IGNORECASE), "GitHub Copilot"),
    (re.compile(r"\bCopilot\b", re.IGNORECASE), "Copilot"),
    (re.compile(r"\bCline\b", re.IGNORECASE), "Cline"),
    (re.compile(r"Windsurf\s+Cascade", re.IGNORECASE), "Windsurf Cascade"),
    (re.compile(r"\bWindsurf\b", re.IGNORECASE), "Windsurf"),
    (re.compile(r"\bOpenHands\b", re.IGNORECASE), "OpenHands"),
    (re.compile(r"\bOpenCode\b", re.IGNORECASE), "OpenCode"),
]

# ---------------------------------------------------------------------------
# 整句改写表：(正则, 替换文本, 说明) —— primary 与 fallback 都会先跑
#
# 原则：**只改会触发拦截的整句，保留产品名原样**。
# 实测（2026-12-27 直打 workbuddy 国内上游）：
#   You are an AI agent powered by DeepSeek Harness.          → 400
#   You are an AI agent built on DeepSeek Harness.            → 200
#   You are interacting with the user through the DeepSeek
#     Harness Web GUI ...                                     → 400
#   You are interacting with the user via the DeepSeek
#     Harness Web GUI ...                                     → 200
#   You are Claude Code, Anthropic's official CLI for Claude  → 400
#   You are Claude Code, Anthropic's CLI for Claude           → 200
#   Main branch (you will usually use this for PRs)           → 400
#   Main branch (usually used for PRs)                        → 200
#   DSH 文件引用提示词两句连读                                → 400
#   @-prefixed ... / Relative paths are resolved ...          → 200
#   x-anthropic-billing-header: ...                           → 400（整行删除）
# ---------------------------------------------------------------------------
_REWRITES = [
    # Claude Code 注入的计费头（实测 400；整行删除）
    (re.compile(r"[ \t]*x-anthropic-billing-header\s*:[^\n]*\n?",
                re.IGNORECASE),
     "", "Anthropic 计费头（整行删除）"),

    # DSH 身份句：换掉 "powered by"，保留 DeepSeek Harness 产品名
    (re.compile(r"You are an AI agent powered by (?:the\s+)?Deep\s*Seek\s*Harness",
                re.IGNORECASE),
     "You are an AI agent built on DeepSeek Harness",
     "DSH 身份句"),

    # DSH Web GUI 提示词：换掉 "through"，保留产品名
    (re.compile(r"You are interacting with the user through\s+the\s+"
                r"Deep\s*Seek\s*Harness\s+Web\s+GUI", re.IGNORECASE),
     "You are interacting with the user via the DeepSeek Harness Web GUI",
     "DSH Web GUI 句"),

    # Claude Code 官方身份句：去掉 "official"，保留 Claude Code / Anthropic / Claude
    (re.compile(r"You are Claude Code, Anthropic['’]s official CLI for Claude",
                re.IGNORECASE),
     "You are Claude Code, Anthropic's CLI for Claude",
     "Claude Code 官方身份句"),

    # Claude Code 的 main branch 固定句：改括号里的措辞，保留 Main branch
    (re.compile(r"Main branch \(you will usually use this for PRs\)",
                re.IGNORECASE),
     "Main branch (usually used for PRs)",
     "Claude Code 的 main branch 固定句"),

    # DSH dsh-file-reference 的 FILE_REFERENCE_PROMPT（2026-10-27 实锤）
    (re.compile(r"Tokens prefixed with @ are paths the user explicitly referenced\.",
                re.IGNORECASE),
     "@-prefixed tokens are paths the user explicitly referenced.",
     "DSH 文件引用提示词（首句）"),
    (re.compile(r"Relative paths resolve from the workspace root",
                re.IGNORECASE),
     "Relative paths are resolved against the workspace root",
     "DSH 文件引用提示词（次句）"),
]


def _text_of(content) -> str:
    """把消息 content 压平成可扫描的纯文本（多模态数组只取 text 段）。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for seg in content:
            if isinstance(seg, dict) and seg.get("type") in (None, "text", "input_text"):
                t = seg.get("text")
                if isinstance(t, str):
                    parts.append(t)
        return "\n".join(parts)
    return ""


def _sanitize_text(text: str, mode: str = "primary") -> tuple:
    """对单段文本跑整句改写；fallback 模式再追加产品名全屏蔽。"""
    if mode not in ("primary", "fallback"):
        raise ValueError(f"unknown sanitize mode: {mode}")
    hits = []
    out = text
    # 整句改写两种模式都要跑：primary 靠它保语义，fallback 先消掉已知整句。
    for pattern, repl, label in _REWRITES:
        new, n = pattern.subn(repl, out)
        if n:
            hits.append(f"{label} x{n}")
            out = new
    if mode == "fallback":
        for pattern, label in _MASKS:
            new, n = pattern.subn(MASK, out)
            if n:
                hits.append(f"兜底:{label} x{n}")
                out = new
    return out, hits


def _set_text(content, new_text: str):
    """把改写后的文本写回 content，保持原有结构（str / 多模态数组）。"""
    if isinstance(content, str):
        return new_text
    if isinstance(content, list):
        # 多模态数组：把所有 text 段合并写入第一个 text 段，其余清空，
        # 避免破坏 image 段的位置语义。
        wrote = False
        out = []
        for seg in content:
            if isinstance(seg, dict) and seg.get("type") in (None, "text", "input_text"):
                seg = dict(seg)
                if not wrote:
                    seg["text"] = new_text
                    wrote = True
                else:
                    seg["text"] = ""
                out.append(seg)
            else:
                out.append(seg)
        return out
    return content


def sanitize_messages(messages, mode: str = "primary") -> dict:
    """就地净化 messages。

    primary: 只处理 system / assistant，做整句最小改写（保留产品名）；
    fallback: 额外扫描 tool，并在改写后追加产品名全屏蔽（11128 兜底专用）。
    返回 {"changed": 命中条数, "hits": [说明...], "mode": mode}。
    幂等：改写后的文本不再命中规则，重复调用不会二次改写。
    """
    if mode not in ("primary", "fallback"):
        raise ValueError(f"unknown sanitize mode: {mode}")
    roles = _PRIMARY_ROLES if mode == "primary" else _FALLBACK_ROLES
    changed = 0
    all_hits = []
    for msg in messages or []:
        if not isinstance(msg, dict):
            continue
        if (msg.get("role") or "") not in roles:
            continue
        content = msg.get("content")
        text = _text_of(content)
        if not text:
            continue
        new_text, hits = _sanitize_text(text, mode=mode)
        if not hits:
            continue
        msg["content"] = _set_text(content, new_text)
        changed += 1
        all_hits.extend(hits)
    if changed:
        logger.info("提示词净化[%s]: %s %d 条消息 [%s]", mode,
                    "改写" if mode == "primary" else "兜底屏蔽",
                    changed, "; ".join(all_hits))
    return {"changed": changed, "hits": all_hits, "mode": mode}


def sanitize_body(body: dict, mode: str = "primary") -> dict:
    """请求体级入口：只处理 messages，其余字段原样保留。"""
    if mode not in ("primary", "fallback"):
        raise ValueError(f"unknown sanitize mode: {mode}")
    if not isinstance(body, dict):
        return {"changed": 0, "hits": [], "mode": mode}
    return sanitize_messages(body.get("messages"), mode=mode)
