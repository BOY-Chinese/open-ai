# -*- coding: utf-8 -*-
"""
测试: prompt_sanitizer —— 整句最小改写(primary) + 11128 兜底全屏蔽(fallback)
============================================================================
覆盖:
  * primary 只改危险整句，保留产品名原样；
  * primary 只扫 system/assistant，user/tool 不动；
  * fallback 追加旧的「产品名 → ###」屏蔽表，并可扫描 tool；
  * 幂等、多模态 content、请求体无副作用；
  * workbuddy provider 的 _to_upstream_body / _fallback_upstream_body。

运行: python -m unittest tests.test_prompt_sanitizer -v

背景: workbuddy 通道 400 code=11128（2026-12-27 复测结论见模块文档）。
"""
import os
import sys
import unittest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from prompt_sanitizer import (  # noqa: E402
    MASK, _sanitize_text, sanitize_body, sanitize_messages,
)


def _sys(text, role="system"):
    return [{"role": role, "content": text}]


class TestPrimarySentenceRewrites(unittest.TestCase):
    """primary: 只改写整句，保留产品名。"""

    def test_dsh_identity_keeps_name(self):
        msgs = _sys("You are an AI agent powered by DeepSeek Harness.")
        r = sanitize_messages(msgs)
        self.assertEqual(r["changed"], 1)
        self.assertEqual(r["mode"], "primary")
        self.assertEqual(msgs[0]["content"],
                         "You are an AI agent built on DeepSeek Harness.")
        self.assertIn("DeepSeek Harness", msgs[0]["content"])

    def test_dsh_identity_whitespace_and_case_variants(self):
        for text in (
            "you are an ai agent powered by deepseek harness.",
            "You are an AI agent powered by Deep Seek Harness.",
            "You are an AI agent powered by the DeepSeek Harness.",
        ):
            out, hits = _sanitize_text(text)
            self.assertNotIn("powered by", out.lower())
            self.assertIn("DeepSeek Harness", out)
            self.assertTrue(hits, text)

    def test_web_gui_sentence_keeps_name(self):
        raw = ("You are interacting with the user through the DeepSeek Harness "
               "Web GUI whose URL the runtime context names.")
        msgs = _sys(raw)
        r = sanitize_messages(msgs)
        self.assertEqual(r["changed"], 1)
        self.assertEqual(
            msgs[0]["content"],
            "You are interacting with the user via the DeepSeek Harness Web GUI "
            "whose URL the runtime context names.")
        self.assertIn("DeepSeek Harness", msgs[0]["content"])

    def test_claude_official_sentence(self):
        raw = "You are Claude Code, Anthropic's official CLI for Claude."
        msgs = _sys(raw)
        r = sanitize_messages(msgs)
        self.assertEqual(r["changed"], 1)
        self.assertEqual(msgs[0]["content"],
                         "You are Claude Code, Anthropic's CLI for Claude.")
        self.assertIn("Claude Code", msgs[0]["content"])
        self.assertIn("Anthropic", msgs[0]["content"])

    def test_claude_official_curly_apostrophe(self):
        raw = "You are Claude Code, Anthropic\u2019s official CLI for Claude."
        out, hits = _sanitize_text(raw)
        self.assertEqual(out, "You are Claude Code, Anthropic's CLI for Claude.")
        self.assertTrue(hits)

    def test_main_branch_sentence(self):
        raw = "Main branch (you will usually use this for PRs)"
        msgs = _sys(raw)
        r = sanitize_messages(msgs)
        self.assertEqual(r["changed"], 1)
        self.assertEqual(msgs[0]["content"], "Main branch (usually used for PRs)")
        self.assertTrue(msgs[0]["content"].startswith("Main branch"))

    def test_file_reference_prompt(self):
        raw = ("Tokens prefixed with @ are paths the user explicitly referenced. "
               "Relative paths resolve from the workspace root; "
               "absolute paths identify files or directories on the host.")
        msgs = _sys(raw)
        r = sanitize_messages(msgs)
        self.assertEqual(r["changed"], 1)
        out = msgs[0]["content"]
        self.assertNotIn("Tokens prefixed with @", out)
        self.assertNotIn("Relative paths resolve from", out)
        self.assertIn("@-prefixed tokens", out)
        self.assertIn("resolved against the workspace root", out)
        self.assertIn("absolute paths identify files or directories on the host", out)

    def test_billing_header_removed_entirely(self):
        msgs = _sys("x-anthropic-billing-header: abc123\nYou are helpful.")
        r = sanitize_messages(msgs)
        self.assertEqual(r["changed"], 1)
        out = msgs[0]["content"]
        self.assertNotIn("billing", out)
        self.assertNotIn(MASK, out)
        self.assertEqual(out, "You are helpful.")

    def test_bare_product_names_untouched(self):
        """裸产品名实测 200，primary 绝不能屏蔽或改写。"""
        text = ("DeepSeek Harness, Claude Code, Claude, Anthropic, Codex CLI, "
                "codex_cli_rs, Codex, OpenAI, Trae, CodeBuddy, Cursor, Aider, "
                "Gemini CLI, Gemini, GitHub Copilot, Copilot, Cline, Windsurf "
                "Cascade, Windsurf, OpenHands, OpenCode")
        out, hits = _sanitize_text(text)
        self.assertEqual(out, text)
        self.assertEqual(hits, [])

    def test_other_dsh_sentence_with_bare_name_untouched(self):
        """真实 DSH prompt 里的 runtime checkout 句当前不拦，不应误改。"""
        text = ("The runtime context names the DeepSeek Harness implementation "
                "checkout. Use pwd to determine the current working directory.")
        out, hits = _sanitize_text(text)
        self.assertEqual(out, text)
        self.assertEqual(hits, [])

    def test_common_words_not_rewritten(self):
        text = ("You are an agent and an assistant. Write code, use the CLI, "
                "check the repository and the branch.")
        out, hits = _sanitize_text(text)
        self.assertEqual(out, text)
        self.assertEqual(hits, [])


class TestRoleScoping(unittest.TestCase):
    """primary: system/assistant 扫描；user/tool 是真实内容，不动。"""

    def test_user_content_untouched(self):
        raw = "You are an AI agent powered by DeepSeek Harness."
        msgs = _sys(raw, role="user")
        r = sanitize_messages(msgs)
        self.assertEqual(r["changed"], 0)
        self.assertEqual(msgs[0]["content"], raw)

    def test_tool_content_untouched_in_primary(self):
        raw = "You are an AI agent powered by DeepSeek Harness."
        msgs = [{"role": "tool", "tool_call_id": "c1", "content": raw}]
        r = sanitize_messages(msgs)
        self.assertEqual(r["changed"], 0)
        self.assertEqual(msgs[0]["content"], raw)

    def test_tool_official_sentence_repeated_untouched(self):
        raw = "You are an AI agent powered by DeepSeek Harness.\n" * 100
        msgs = [{"role": "tool", "tool_call_id": "c1", "content": raw}]
        r = sanitize_messages(msgs)
        self.assertEqual(r["changed"], 0)
        self.assertEqual(msgs[0]["content"], raw)

    def test_assistant_is_rewritten(self):
        msgs = [{"role": "assistant",
                 "content": "You are an AI agent powered by DeepSeek Harness."}]
        r = sanitize_messages(msgs)
        self.assertEqual(r["changed"], 1)
        self.assertEqual(msgs[0]["content"],
                         "You are an AI agent built on DeepSeek Harness.")


class TestFallbackMode(unittest.TestCase):
    """fallback: 整句改写之后追加产品名全屏蔽；仅 11128 兜底使用。"""

    def test_tool_masked_in_fallback(self):
        msgs = [{"role": "tool", "tool_call_id": "c1",
                 "content": "DeepSeek Harness and Claude Code"}]
        r = sanitize_messages(msgs, mode="fallback")
        self.assertEqual(r["changed"], 1)
        self.assertEqual(r["mode"], "fallback")
        self.assertEqual(msgs[0]["content"], f"{MASK} and {MASK}")
        self.assertTrue(any(h.startswith("兜底:") for h in r["hits"]))

    def test_fallback_rewrites_then_masks(self):
        msgs = _sys("You are an AI agent powered by DeepSeek Harness.")
        r = sanitize_messages(msgs, mode="fallback")
        self.assertEqual(msgs[0]["content"],
                         f"You are an AI agent built on {MASK}.")
        self.assertNotIn("DeepSeek", msgs[0]["content"])
        self.assertTrue(r["changed"])

    def test_fallback_user_untouched(self):
        raw = "DeepSeek Harness"
        msgs = _sys(raw, role="user")
        r = sanitize_messages(msgs, mode="fallback")
        self.assertEqual(r["changed"], 0)
        self.assertEqual(msgs[0]["content"], raw)

    def test_fallback_removes_billing_header_and_rewrites(self):
        msgs = _sys("x-anthropic-billing-header: abc\n"
                    "You are Claude Code, Anthropic's official CLI for Claude.")
        sanitize_messages(msgs, mode="fallback")
        out = msgs[0]["content"]
        self.assertNotIn("billing", out)
        self.assertNotIn("Anthropic", out)
        self.assertNotIn("Claude", out)
        self.assertEqual(out, f"You are {MASK}, {MASK}'s CLI for {MASK}.")


class TestIdempotentAndStructure(unittest.TestCase):
    def test_idempotent_primary(self):
        msgs = _sys("You are Claude Code, Anthropic's official CLI for Claude.")
        sanitize_messages(msgs)
        first = msgs[0]["content"]
        r2 = sanitize_messages(msgs)
        self.assertEqual(r2["changed"], 0)
        self.assertEqual(msgs[0]["content"], first)

    def test_idempotent_fallback(self):
        msgs = _sys("DeepSeek Harness and Claude Code")
        sanitize_messages(msgs, mode="fallback")
        first = msgs[0]["content"]
        r2 = sanitize_messages(msgs, mode="fallback")
        self.assertEqual(r2["changed"], 0)
        self.assertEqual(msgs[0]["content"], first)

    def test_multimodal_content(self):
        msgs = [{"role": "system", "content": [
            {"type": "text",
             "text": "You are an AI agent powered by DeepSeek Harness."},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}},
        ]}]
        r = sanitize_messages(msgs)
        self.assertEqual(r["changed"], 1)
        segs = msgs[0]["content"]
        self.assertEqual(segs[0]["text"],
                         "You are an AI agent built on DeepSeek Harness.")
        self.assertEqual(segs[1]["type"], "image_url")

    def test_clean_messages_untouched(self):
        msgs = _sys("You are a helpful assistant.")
        r = sanitize_messages(msgs)
        self.assertEqual(r["changed"], 0)
        self.assertEqual(msgs[0]["content"], "You are a helpful assistant.")

    def test_sanitize_body_keeps_other_fields(self):
        body = {"model": "wb-deepseek-v4.1-flash", "stream": True,
                "messages": _sys("DeepSeek Harness")}
        r = sanitize_body(body)
        self.assertEqual(r["changed"], 0)
        self.assertEqual(body["model"], "wb-deepseek-v4.1-flash")
        self.assertTrue(body["stream"])
        self.assertEqual(body["messages"][0]["content"], "DeepSeek Harness")

    def test_sanitize_body_primary_rewrites_identity(self):
        body = {"model": "x",
                "messages": _sys("You are an AI agent powered by DeepSeek Harness.")}
        r = sanitize_body(body)
        self.assertEqual(r["changed"], 1)
        self.assertEqual(body["messages"][0]["content"],
                         "You are an AI agent built on DeepSeek Harness.")

    def test_sanitize_body_fallback_mode(self):
        body = {"messages": _sys("DeepSeek Harness")}
        r = sanitize_body(body, mode="fallback")
        self.assertEqual(r["changed"], 1)
        self.assertEqual(body["messages"][0]["content"], MASK)

    def test_sanitize_body_tolerates_missing_messages(self):
        for body in ({}, {"messages": None}, {"messages": "not-a-list"}):
            self.assertEqual(sanitize_body(body)["changed"], 0)

    def test_invalid_mode(self):
        with self.assertRaises(ValueError):
            sanitize_messages([], mode="bogus")
        with self.assertRaises(ValueError):
            sanitize_body({}, mode="bogus")
        with self.assertRaises(ValueError):
            _sanitize_text("x", mode="bogus")


class TestUpstreamBodyNoSideEffect(unittest.TestCase):
    """_to_upstream_body 净化时必须浅拷贝，不能改调用方 body。

    Auto 路由链会用同一个 body 依次试多个模型，留下副作用会污染后续尝试。
    """

    def test_primary_leaves_bare_names_and_caller_body(self):
        from providers.workbuddy import _to_upstream_body
        original = "DeepSeek Harness"
        body = {"model": "wb-deepseek-v4-flash",
                "messages": [{"role": "system", "content": original}]}
        up = _to_upstream_body(body, "deepseek-v4-flash", None)
        self.assertEqual(up["messages"][0]["content"], original)
        self.assertEqual(body["messages"][0]["content"], original)
        self.assertTrue(up["stream"])

    def test_primary_rewrites_identity_without_mutating_caller(self):
        from providers.workbuddy import _to_upstream_body
        original = "You are an AI agent powered by DeepSeek Harness."
        body = {"model": "wb-deepseek-v4-flash",
                "messages": [{"role": "system", "content": original}]}
        up = _to_upstream_body(body, "deepseek-v4-flash", None)
        self.assertEqual(up["messages"][0]["content"],
                         "You are an AI agent built on DeepSeek Harness.")
        self.assertEqual(body["messages"][0]["content"], original)

    def test_fallback_body_masks_without_mutating_primary(self):
        from providers.workbuddy import (
            _fallback_upstream_body, _to_upstream_body,
        )
        original = "You are an AI agent powered by DeepSeek Harness."
        body = {"model": "wb-deepseek-v4-flash",
                "messages": [{"role": "system", "content": original}]}
        up = _to_upstream_body(body, "deepseek-v4-flash", None)
        primary_text = up["messages"][0]["content"]
        self.assertEqual(primary_text,
                         "You are an AI agent built on DeepSeek Harness.")
        fb = _fallback_upstream_body(up)
        self.assertEqual(fb["messages"][0]["content"],
                         f"You are an AI agent built on {MASK}.")
        self.assertEqual(up["messages"][0]["content"], primary_text)
        self.assertEqual(body["messages"][0]["content"], original)


if __name__ == "__main__":
    unittest.main(verbosity=2)
