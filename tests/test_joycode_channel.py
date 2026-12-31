# -*- coding: utf-8 -*-
"""
测试: 2026-12 新增 JoyCode 通道（京东 JoyCode / jc-*）
====================================================
离线断言，不联网、不写真实 config：

1. 前缀路由：jc-* / joycode-* 落 joycode。
2. 签名与头：HMAC 物证、IDE caller 头、tenant 编码。
3. 灰色准入元数据：build_upstream_body 注入完整身份/会话字段。
4. 目录：只暴露 chat 模型；未知模型拦截。
5. 错误分类：AI_GRAY_ACCESS_DENIED / 401 / 429 / 1051。
6. 积分：get_newpoint_ide → seat-package used/total/remain。
7. provider 输出：非流式聚合与流式 chunk / usage 尾块。
8. admin 映射一致；浏览器登录的回调校验/URL 构造/账号组装。

运行: python -m unittest tests.test_joycode_channel -v
"""
import asyncio
import hashlib
import hmac
import json
import os
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import unittest
from unittest import mock

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)
sys.path.insert(0, os.path.join(PROJECT_ROOT, "scripts"))

import admin_api as A  # noqa: E402
from providers import build_providers, route_provider  # noqa: E402
from providers import joycode as JC  # noqa: E402

FAKE_ACCOUNT = {
    "uid": "jd_test_0001",
    "name": "JoyCode 测试账号",
    "ptKey": "fake-ptkey",
    "tenant": "tenant_jd_test",
    "loginType": "PIN_JD_CLOUD",
    "userId": "jd_test_0001",
    "orgFullName": "JD",
    "colorBaseUrl": "https://api-ai.jd.com",
    "installationId": "11111111-2222-3333-4444-555555555555",
    "enabled": True,
}

FAKE_CATALOG = {
    "code": 0,
    "msg": "成功",
    "data": [
        {"chatApiModel": "GLM-5.3-agent", "maxTotalTokens": 200000,
         "extJson": {"reasoning": False}},
        {"chatApiModel": "DeepSeek-V4.1-Flash-1017-agent", "maxTotalTokens": 200000,
         "extJson": {"reasoning": True}},
        {"chatApiModel": "GPT-6.1 Sol", "maxTotalTokens": 400000,
         "extJson": {"adapterType": "openai-response"}},
        {"chatApiModel": "Claude-Opus-5-hq", "maxTotalTokens": 200000,
         "extJson": {"adapterType": "anthropic"}},
    ],
}


def _providers(**overrides):
    cfg = {"joycode": {"enabled": True, "accounts": [dict(FAKE_ACCOUNT)]}}
    cfg.update(overrides)
    return build_providers({"providers": cfg})


def _run(coro):
    return asyncio.run(coro)


class PrefixRoutingTest(unittest.TestCase):
    def test_jc_models_route_to_joycode(self):
        providers = _providers()
        for m in ("jc-DeepSeek-V4.1-Flash-1017-agent", "jc-anything", "jc-",
                  "joycode-DeepSeek-V4.1-Flash-1017-agent"):
            got = route_provider(m, providers)
            self.assertIsNotNone(got, m)
            self.assertEqual(got.name, "joycode", m)

    def test_no_account_not_registered(self):
        providers = build_providers({"providers": {"joycode": {"enabled": True,
                                                               "accounts": []}}})
        self.assertNotIn("joycode", providers)


class SigningTest(unittest.TestCase):
    def test_sign_query_vector(self):
        params = JC.sign_query("chat_completions", t_ms=1700000000000)
        material = "1700000000000&chat_completions&joycode_ide"
        # 按 key 排序是 appid, functionId, t → 值是 joycode_ide, chat_completions, ts
        material = "&".join(["joycode_ide", "chat_completions", "1700000000000"])
        want = hmac.new(JC.SIGN_KEY.encode(), material.encode(),
                        hashlib.sha256).hexdigest()
        self.assertEqual(params["appid"], "joycode_ide")
        self.assertEqual(params["functionId"], "chat_completions")
        self.assertEqual(params["t"], "1700000000000")
        self.assertEqual(params["sign"], want)

    def test_gateway_url_and_headers(self):
        url = JC.gateway_url(FAKE_ACCOUNT, "chat_completions", 1700000000000)
        self.assertIn("https://api-ai.jd.com/api?", url)
        self.assertIn("appid=joycode_ide", url)
        self.assertIn("functionId=chat_completions", url)
        self.assertIn("sign=", url)
        headers = JC.gateway_headers(FAKE_ACCOUNT)
        self.assertEqual(headers["ptkey"], "fake-ptkey")
        self.assertEqual(headers["logintype"], "PIN_JD_CLOUD")
        self.assertEqual(headers["tenant"], "tenant_jd_test")
        self.assertEqual(headers["X-JoyCode-Caller"], "IDE")
        self.assertEqual(headers["X-JoyCode-IDE-Version"], "0.7.0")
        self.assertEqual(headers["originator"], "joycode-desktop")

    def test_tenant_is_url_encoded(self):
        acc = dict(FAKE_ACCOUNT, tenant="tenant with space")
        headers = JC.gateway_headers(acc)
        self.assertEqual(headers["tenant"], "tenant%20with%20space")


class UpstreamBodyTest(unittest.TestCase):
    def test_identity_metadata_injected(self):
        body = {
            "model": "jc-DeepSeek-V4.1-Flash-1017-agent",
            "messages": [{"role": "user", "content": "hi"}],
            "tools": [{"type": "function", "function": {"name": "x"}}],
            "stream": False,
            "stream_options": {"include_usage": True},
            "temperature": 0.2,
        }
        pay = JC.build_upstream_body(
            body, "DeepSeek-V4.1-Flash-1017-agent", FAKE_ACCOUNT,
            "session-123", "turn-456")
        self.assertEqual(pay["model"], "DeepSeek-V4.1-Flash-1017-agent")
        self.assertTrue(pay["stream"])
        self.assertNotIn("stream_options", pay)
        self.assertEqual(pay["messages"], body["messages"])
        self.assertEqual(pay["tools"], body["tools"])
        self.assertEqual(pay["temperature"], 0.2)
        self.assertEqual(pay["client"], "JoyCode Desktop")
        self.assertEqual(pay["clientVersion"], "0.8.18")
        self.assertEqual(pay["loginType"], "PIN_JD_CLOUD")
        self.assertEqual(pay["tenant"], "tenant_jd_test")
        self.assertEqual(pay["erp"], "")
        self.assertEqual(pay["userId"], "jd_test_0001")
        self.assertEqual(pay["orgFullName"], "JD")
        self.assertEqual(pay["language"], "UNKNOWN")
        self.assertEqual(pay["sessionId"], "session-123")
        self.assertEqual(pay["conversationId"], "session-123")
        self.assertEqual(pay["turnId"], "turn-456")
        self.assertEqual(pay["requestKind"], "turn")
        self.assertFalse(pay["autoModel"])
        self.assertEqual(pay["deviceId"], FAKE_ACCOUNT["installationId"])
        self.assertEqual(pay["osName"], "Windows")
        cm = pay["client_metadata"]
        self.assertEqual(cm["session_id"], "session-123")
        self.assertEqual(cm["x-codex-installation-id"], FAKE_ACCOUNT["installationId"])
        meta = json.loads(cm["x-codex-turn-metadata"])
        self.assertEqual(meta["turn_id"], "turn-456")
        self.assertEqual(meta["installation_id"], FAKE_ACCOUNT["installationId"])
        self.assertEqual(meta["session_id"], "session-123")

    def test_missing_org_full_name_defaults_to_jd(self):
        acc = dict(FAKE_ACCOUNT)
        acc.pop("orgFullName")
        pay = JC.build_upstream_body({"messages": []}, "m", acc, "s", "t")
        self.assertEqual(pay["orgFullName"], "JD")

    def test_generated_ids_are_uuidv7_with_current_timestamp(self):
        """灰度门要求 sessionId/turnId 为带当前时间戳的 UUIDv7（不是随机 v4）。"""
        import uuid

        def assert_uuid7(value):
            parsed = uuid.UUID(str(value))
            self.assertEqual(parsed.version, 7)
            ms = parsed.int >> 80
            self.assertLess(abs(int(time.time() * 1000) - ms), 60_000)

        p = _providers()["joycode"]
        sid, tid = p._session(FAKE_ACCOUNT)
        assert_uuid7(sid)
        assert_uuid7(tid)

        pay = JC.build_upstream_body(
            {"messages": [{"role": "user", "content": "hi"}]},
            "m", dict(FAKE_ACCOUNT), sid)
        assert_uuid7(pay["turnId"])
        assert_uuid7(pay["client_metadata"]["window_id"])
        assert_uuid7(pay["client_metadata"]["context_window_id"])
        self.assertEqual(pay["client_metadata"]["session_id"], sid)

        rotated = JC.rotate_turn(pay)
        assert_uuid7(rotated["turnId"])
        self.assertEqual(rotated["client_metadata"]["session_id"], sid)


class CatalogTest(unittest.TestCase):
    def test_parse_only_chat_models(self):
        models = JC.parse_model_list(FAKE_CATALOG)
        ids = [m["model_id"] for m in models]
        self.assertEqual(ids, ["GLM-5.3-agent", "DeepSeek-V4.1-Flash-1017-agent"])
        self.assertEqual(models[1]["adapterType"], "chat")
        self.assertTrue(models[1]["reasoning"])

    def test_parse_error_code(self):
        with self.assertRaises(RuntimeError):
            JC.parse_model_list({"code": 500, "msg": "bad"})

    def test_normalize_unknown_model_is_blocked(self):
        p = _providers()["joycode"]
        p._models = JC.parse_model_list(FAKE_CATALOG)
        self.assertEqual(p.normalize_model("jc-DeepSeek-V4.1-Flash-1017-agent"),
                         "DeepSeek-V4.1-Flash-1017-agent")
        self.assertEqual(p.normalize_model("jc-unknown-model"), "")
        self.assertEqual([m["id"] for m in p.list_models()],
                         ["jc-GLM-5.3-agent", "jc-DeepSeek-V4.1-Flash-1017-agent"])

    def test_sync_models_and_cache(self):
        p = _providers()["joycode"]
        with tempfile.TemporaryDirectory() as td:
            cache = os.path.join(td, "joycode_models.json")
            with mock.patch.object(JC, "fetch_catalog",
                                   return_value=(JC.parse_model_list(FAKE_CATALOG), "")):
                with mock.patch.object(JC, "_data_path", return_value=cache):
                    ok = _run(p.sync_models(force=True))
            self.assertTrue(ok)
            self.assertEqual(len(p._models), 2)
            self.assertTrue(os.path.exists(cache))
            with open(cache, encoding="utf-8") as f:
                saved = json.load(f)
            self.assertEqual(len(saved["models"]), 2)


class ErrorAndCreditsTest(unittest.TestCase):
    def test_classify(self):
        self.assertEqual(JC.classify_error(200, {"error": {
            "code": "AI_GRAY_ACCESS_DENIED", "message": "访问受限"}}), "gray")
        self.assertEqual(JC.classify_error(401, "unauthorized"), "auth")
        self.assertEqual(JC.classify_error(403, "forbidden"), "auth")
        self.assertEqual(JC.classify_error(429, ""), "rate")
        self.assertEqual(JC.classify_error(403, "Too many requests"), "rate")
        self.assertEqual(JC.classify_error(200, {"error": {"code": "1051",
            "message": "模型调用速率过快 (TPM)"}}), "rate")
        # 2026-12-29 线上：429 以 SSE error 帧嵌套 code/message 返回
        self.assertEqual(JC.classify_error(200, {"error": {"code": "429",
            "message": "请稍后再试"}}), "rate")
        self.assertEqual(JC.classify_error(200, {"error": {"code": "400",
            "message": "模型服务调用失败"}}), "upstream")
        self.assertEqual(JC.classify_error(503, {}), "risk")
        self.assertEqual(JC.classify_error(400, "bad"), "upstream")

    def test_parse_credits(self):
        data = {"code": 0, "msg": "成功", "data": {
            "title": "我的用量", "accountRole": "main",
            "usageItems": [
                {"id": "seat-package", "title": "套餐积分", "used": 64,
                 "total": 10000, "remain": 9936},
                {"id": "extra", "title": "其他", "used": 0, "total": 10, "remain": 10},
            ]}}
        got = JC.parse_credits_payload(data)
        self.assertEqual(got["used"], 64.0)
        self.assertEqual(got["total"], 10000.0)
        self.assertEqual(got["remain"], 9936.0)
        self.assertEqual(got["title"], "套餐积分")
        with mock.patch.object(JC, "fetch_credits", return_value=(got, "")):
            credits, work, err = JC.fetch_balances(FAKE_ACCOUNT)
        self.assertEqual(credits, 9936.0)
        self.assertIsNone(work)
        self.assertEqual(err, "")

    def test_parse_credits_invalid(self):
        self.assertIsNone(JC.parse_credits_payload({"code": 500, "data": {}}))
        with mock.patch.object(JC, "fetch_credits", return_value=(None, "boom")):
            credits, work, err = JC.fetch_balances(FAKE_ACCOUNT)
        self.assertIsNone(credits)
        self.assertIsNone(work)
        self.assertEqual(err, "boom")


class OutputTest(unittest.TestCase):
    def test_chat_aggregates_content_tool_calls_usage(self):
        p = _providers()["joycode"]
        p._models = JC.parse_model_list(FAKE_CATALOG)
        frames = [
            {"choices": [{"delta": {"role": "assistant", "reasoning_content": "想"}}]},
            {"choices": [{"delta": {"content": "可用"}}]},
            {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_1",
                "type": "function", "function": {"name": "f", "arguments": "{\"a\":"}}]}}]},
            {"choices": [{"delta": {"tool_calls": [{"index": 0,
                "function": {"arguments": "1}"}}]}}]},
            {"choices": [{"delta": {}, "finish_reason": "tool_calls"}],
             "usage": {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7}},
        ]

        async def fake_iter(payload, account):
            for f in frames:
                yield f

        with mock.patch.object(p, "_iter_upstream", fake_iter):
            with mock.patch.object(JC, "load_models_cache", return_value=([], 0.0)):
                pass
            out = _run(p.chat({"model": "jc-DeepSeek-V4.1-Flash-1017-agent",
                               "messages": [{"role": "user", "content": "hi"}]}))
        msg = out["choices"][0]["message"]
        self.assertEqual(msg["content"], "可用")
        self.assertEqual(msg["reasoning_content"], "想")
        self.assertEqual(msg["tool_calls"][0]["function"]["name"], "f")
        self.assertEqual(msg["tool_calls"][0]["function"]["arguments"], "{\"a\":1}")
        self.assertEqual(out["choices"][0]["finish_reason"], "tool_calls")
        self.assertEqual(out["usage"]["total_tokens"], 7)

    def test_stream_yields_chunks_and_usage(self):
        p = _providers()["joycode"]
        p._models = JC.parse_model_list(FAKE_CATALOG)
        frames = [
            {"choices": [{"delta": {"content": "可"}}]},
            {"choices": [{"delta": {"content": "用"}, "finish_reason": "stop"}],
             "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3}},
        ]

        async def fake_iter(payload, account):
            for f in frames:
                yield f

        async def collect():
            out = []
            async for ch in p.stream({"model": "jc-DeepSeek-V4.1-Flash-1017-agent",
                                      "messages": [{"role": "user", "content": "hi"}],
                                      "stream": True,
                                      "stream_options": {"include_usage": True}}):
                out.append(ch)
            return out

        with mock.patch.object(p, "_iter_upstream", fake_iter):
            chunks = _run(collect())
        self.assertTrue(chunks[0]["choices"][0]["delta"].get("role") == "assistant")
        self.assertEqual(chunks[0]["choices"][0]["delta"]["content"], "可")
        contents = [c["choices"][0]["delta"].get("content")
                    for c in chunks if c.get("choices")]
        self.assertEqual("".join(x for x in contents if x), "可用")
        self.assertEqual(chunks[-1]["choices"], [])
        self.assertEqual(chunks[-1]["usage"]["total_tokens"], 3)


class RetryTest(unittest.TestCase):
    class FakeResp:
        def __init__(self, lines):
            self._lines = list(lines)

        async def aiter_lines(self):
            for line in self._lines:
                yield line

        async def aclose(self):
            return None

    def test_retry_transient_model_service_error(self):
        p = _providers()["joycode"]
        p.retry_delay = 0
        p.retry_attempts = 4
        calls = []
        payloads = []

        async def fake_open(payload, account):
            calls.append(1)
            payloads.append(dict(payload))
            if len(calls) == 1:
                raise JC.UpstreamError("400: 模型服务调用失败", kind="upstream",
                                       code="400", status=200)
            return self.FakeResp([
                'data: {"choices":[{"delta":{"content":"ok"}}]}',
                "",
                "data: [DONE]",
                "",
            ])

        async def collect():
            return [c async for c in p._iter_upstream(
                {"turnId": "turn-1", "client_metadata": {"turn_id": "turn-1"}},
                FAKE_ACCOUNT)]

        with mock.patch.object(p, "_open_upstream", fake_open):
            chunks = _run(collect())
        self.assertEqual(len(calls), 2)
        self.assertEqual(chunks[0]["choices"][0]["delta"]["content"], "ok")
        # 重试换了 turnId（同一 sessionId 不变）
        self.assertNotEqual(payloads[0]["turnId"], payloads[1]["turnId"])
        self.assertEqual(payloads[1]["client_metadata"]["turn_id"],
                         payloads[1]["turnId"])

    def test_retry_gray_denied_then_succeeds(self):
        p = _providers()["joycode"]
        p.gray_retry_delay = 0
        p.gray_retry_attempts = 3
        calls = []
        payloads = []

        async def fake_open(payload, account):
            calls.append(1)
            payloads.append(dict(payload))
            if len(calls) < 3:
                raise JC.UpstreamError("AI_GRAY_ACCESS_DENIED: 访问受限",
                                       kind="gray", code="AI_GRAY_ACCESS_DENIED", status=200)
            return self.FakeResp([
                'data: {"choices":[{"delta":{"content":"ok"}}]}',
                "",
                "data: [DONE]",
                "",
            ])

        async def collect():
            return [c async for c in p._iter_upstream({"turnId": "t"}, FAKE_ACCOUNT)]

        with mock.patch.object(p, "_open_upstream", fake_open):
            chunks = _run(collect())
        self.assertEqual(len(calls), 3)
        self.assertEqual(chunks[0]["choices"][0]["delta"]["content"], "ok")
        self.assertNotEqual(payloads[0]["turnId"], payloads[1]["turnId"])

    def test_gray_denied_exhausts_budget(self):
        p = _providers()["joycode"]
        p.gray_retry_delay = 0
        p.gray_retry_attempts = 3
        calls = []

        async def fake_open(payload, account):
            calls.append(1)
            raise JC.UpstreamError("AI_GRAY_ACCESS_DENIED: 访问受限",
                                   kind="gray", code="AI_GRAY_ACCESS_DENIED", status=200)

        async def collect():
            return [c async for c in p._iter_upstream({"turnId": "t"}, FAKE_ACCOUNT)]

        with mock.patch.object(p, "_open_upstream", fake_open):
            with self.assertRaises(JC.UpstreamError):
                _run(collect())
        self.assertEqual(len(calls), 3)

    def _two_accounts(self):
        a = dict(FAKE_ACCOUNT)
        b = dict(FAKE_ACCOUNT, uid="jd_test_0002", name="JoyCode 测试账号2",
                 ptKey="fake-ptkey-2", tenant="tenant_jd_test2",
                 userId="jd_test_0002",
                 installationId="22222222-3333-4444-5555-666666666666")
        return [a, b]

    def test_gray_failover_switches_account_and_rebuilds_identity(self):
        p = _providers()["joycode"]
        p.gray_retry_delay = 0
        p.gray_retry_attempts = 3
        p.switch_every = 1
        accs = self._two_accounts()
        calls = []

        async def fake_open(payload, account):
            calls.append((str(account["uid"]), dict(payload)))
            if account["uid"] == accs[0]["uid"]:
                raise JC.UpstreamError("AI_GRAY_ACCESS_DENIED: 访问受限",
                                       kind="gray", code="AI_GRAY_ACCESS_DENIED", status=200)
            return self.FakeResp([
                'data: {"choices":[{"delta":{"content":"ok"}}]}',
                "",
                "data: [DONE]",
                "",
            ])

        sid, tid = JC.uuid7(), JC.uuid7()
        payload = JC.build_upstream_body(
            {"messages": [{"role": "user", "content": "hi"}]}, "m", accs[0], sid, tid)

        async def collect():
            return [c async for c in p._iter_upstream(payload, accs[0])]

        with mock.patch.object(p, "_load_accounts", return_value=accs):
            with mock.patch.object(p, "_open_upstream", fake_open):
                chunks = _run(collect())
        self.assertEqual([c[0] for c in calls], [accs[0]["uid"], accs[1]["uid"]])
        self.assertEqual(chunks[0]["choices"][0]["delta"]["content"], "ok")
        second = calls[1][1]
        self.assertEqual(second["userId"], accs[1]["userId"])
        self.assertEqual(second["tenant"], accs[1]["tenant"])
        self.assertEqual(second["deviceId"], accs[1]["installationId"])
        self.assertNotEqual(second["sessionId"], sid)
        self.assertNotEqual(second["turnId"], tid)
        self.assertEqual(second["client_metadata"]["session_id"],
                         second["sessionId"])
        self.assertIn(accs[0]["uid"], p._gray_until)
        self.assertGreater(p._gray_until[accs[0]["uid"]], time.time())

    def test_pick_account_skips_gray_cooled_account(self):
        p = _providers()["joycode"]
        p.switch_every = 1
        accs = self._two_accounts()
        p._gray_until[accs[0]["uid"]] = time.time() + 600
        with mock.patch.object(p, "_load_accounts", return_value=accs):
            picks = [p._pick_account()["uid"] for _ in range(4)]
        self.assertEqual(picks, [accs[1]["uid"]] * 4)

    def test_retry_rate_limit_429_with_turn_rotation(self):
        p = _providers()["joycode"]
        p.rate_retry_delay = 0
        p.rate_retry_attempts = 4
        calls = []
        payloads = []

        async def fake_open(payload, account):
            calls.append(1)
            payloads.append(dict(payload))
            if len(calls) < 4:
                raise JC.UpstreamError("429: 请稍后再试", kind="rate",
                                       code="429", status=200)
            return self.FakeResp([
                'data: {"choices":[{"delta":{"content":"ok"}}]}',
                "",
                "data: [DONE]",
                "",
            ])

        async def collect():
            return [c async for c in p._iter_upstream(
                {"turnId": "t1", "client_metadata": {"turn_id": "t1"}}, FAKE_ACCOUNT)]

        with mock.patch.object(p, "_open_upstream", fake_open):
            chunks = _run(collect())
        self.assertEqual(len(calls), 4)
        self.assertEqual(chunks[0]["choices"][0]["delta"]["content"], "ok")
        self.assertNotEqual(payloads[0]["turnId"], payloads[1]["turnId"])
        self.assertNotEqual(payloads[1]["turnId"], payloads[2]["turnId"])

    def test_rate_limit_exhausts_budget(self):
        p = _providers()["joycode"]
        p.rate_retry_delay = 0
        p.rate_retry_attempts = 3
        calls = []

        async def fake_open(payload, account):
            calls.append(1)
            raise JC.UpstreamError("429: 请稍后再试", kind="rate",
                                   code="429", status=200)

        async def collect():
            return [c async for c in p._iter_upstream({"turnId": "t"}, FAKE_ACCOUNT)]

        with mock.patch.object(p, "_open_upstream", fake_open):
            with self.assertRaises(JC.UpstreamError):
                _run(collect())
        self.assertEqual(len(calls), 3)

    def test_no_retry_after_content_emitted(self):
        p = _providers()["joycode"]
        p.retry_delay = 0
        p.retry_attempts = 4
        calls = []

        async def fake_open(payload, account):
            calls.append(1)
            return self.FakeResp([
                'data: {"choices":[{"delta":{"content":"part"}}]}',
                "",
                'data: {"error":{"code":"400","message":"模型服务调用失败"}}',
                "",
            ])

        async def collect():
            return [c async for c in p._iter_upstream({"turnId": "t"}, FAKE_ACCOUNT)]

        with mock.patch.object(p, "_open_upstream", fake_open):
            with self.assertRaises(JC.UpstreamError):
                _run(collect())
        self.assertEqual(len(calls), 1)

    def test_rotate_turn_keeps_session_and_updates_metadata(self):
        meta = json.dumps({"session_id": "s1", "turn_id": "t1",
                           "root_turn_id": "t1"})
        payload = {
            "turnId": "t1",
            "client_metadata": {"session_id": "s1", "turn_id": "t1",
                                "x-codex-turn-metadata": meta},
        }
        out = JC.rotate_turn(payload)
        self.assertEqual(payload["turnId"], "t1")      # 原对象不被改
        self.assertNotEqual(out["turnId"], "t1")
        self.assertEqual(out["client_metadata"]["session_id"], "s1")
        self.assertEqual(out["client_metadata"]["turn_id"], out["turnId"])
        new_meta = json.loads(out["client_metadata"]["x-codex-turn-metadata"])
        self.assertEqual(new_meta["turn_id"], out["turnId"])
        self.assertEqual(new_meta["root_turn_id"], out["turnId"])

    def test_is_transient_error(self):
        self.assertTrue(JC.is_transient_error(JC.UpstreamError(
            "400: 模型服务调用失败", kind="upstream", code="400")))
        self.assertTrue(JC.is_transient_error(JC.UpstreamError(
            "internal: An error occurred while processing your request",
            kind="upstream", code="500")))
        self.assertFalse(JC.is_transient_error(JC.UpstreamError(
            "AI_GRAY_ACCESS_DENIED", kind="gray")))
        self.assertFalse(JC.is_transient_error(JC.UpstreamError(
            "401: unauthorized", kind="auth")))
        self.assertFalse(JC.is_transient_error(JC.UpstreamError(
            "400: invalid parameter", kind="upstream", code="400")))

    def test_error_helpers_and_backoff(self):
        rate = JC.UpstreamError("429: 请稍后再试", kind="rate", code="429", status=200)
        gray = JC.UpstreamError("AI_GRAY_ACCESS_DENIED: 访问受限",
                                kind="gray", code="AI_GRAY_ACCESS_DENIED", status=200)
        self.assertTrue(JC.is_rate_limit_error(rate))
        self.assertFalse(JC.is_rate_limit_error(gray))
        self.assertTrue(JC.is_gray_denied_error(gray))
        self.assertFalse(JC.is_gray_denied_error(rate))
        self.assertEqual(JC.backoff_delay(1.0, 0), 1.0)
        self.assertEqual(JC.backoff_delay(1.0, 3), 8.0)
        self.assertEqual(JC.backoff_delay(5.0, 4), 60.0)
        self.assertEqual(JC.backoff_delay(0, 3), 0.0)
        self.assertEqual(JC.backoff_delay(-1, 2), 0.0)


class AdminMappingTest(unittest.TestCase):
    def test_channel_mappings(self):
        self.assertEqual(A.CHANNEL_TO_PROVIDER["JoyCode"], "joycode")
        self.assertEqual(A.CHANNEL_TO_PLATFORM["JoyCode"], "joycode")
        self.assertEqual(A.PROVIDER_TO_CHANNEL["joycode"], "JoyCode")
        self.assertEqual(A.CHANNEL_ALIASES["joycode"], "JoyCode")
        self.assertEqual(A.CHANNEL_ALIASES["jc"], "JoyCode")
        self.assertEqual(A.CHANNEL_PREFIX["JoyCode"], "jc-")
        self.assertEqual(A._PROVIDER_INSTANCE_KEYS["joycode"], "joycode")
        self.assertEqual(A._account_status(dict(FAKE_ACCOUNT)), "enabled")
        self.assertIn("JoyCode", A.CHANNEL_TO_PLATFORM)
        self.assertIn("JoyCode", A.WEEK_CHANNELS)

    def test_credits_platform_and_collector(self):
        import credits_api as C
        import usage_collector as U
        self.assertIn("joycode", C.PLATFORM_KEYS)
        self.assertTrue(callable(getattr(U, "_joycode_used", None)))


class IdentityFetchTest(unittest.TestCase):
    def test_fetch_identity_whitelists_fields(self):
        payload = {
            "code": 0,
            "data": {
                "userId": "jd_u1", "erp": None, "loginType": "PIN_JD_CLOUD",
                "tenant": "tenant_jd_x", "orgFullName": None,
                "realName": "测试用户", "userName": "u1",
                "colorBaseUrl": "https://api-ai.jd.com",
                "masterBaseUrl": "http://joycode-api-saas.jd.com",
                "jdCloudAccountId": "jd_u1",
                "ptKey": "must-not-leak", "userTicket": "must-not-leak",
            },
        }
        with mock.patch.object(JC, "_http_json",
                               return_value=(200, json.dumps(payload))):
            info, err = JC.fetch_identity(dict(FAKE_ACCOUNT))
        self.assertEqual(err, "")
        self.assertEqual(info["userId"], "jd_u1")
        self.assertEqual(info["tenant"], "tenant_jd_x")
        self.assertEqual(info["realName"], "测试用户")
        self.assertNotIn("ptKey", info)
        self.assertNotIn("userTicket", info)


class GrantPointsTest(unittest.TestCase):
    def test_parse_grant_response(self):
        self.assertTrue(JC.parse_grant_response(
            {"code": 0, "data": None, "msg": "成功"})[0])
        self.assertTrue(JC.parse_grant_response(
            {"code": 0, "data": {"code": 0, "msg": "成功"}})[0])
        self.assertFalse(JC.parse_grant_response(
            {"code": 1, "msg": "失败"})[0])
        self.assertFalse(JC.parse_grant_response(
            {"code": 0, "data": {"code": 1, "msg": "失败"}})[0])

    def test_grant_points_calls_gateway_with_empty_body(self):
        with mock.patch.object(
                JC, "_http_json",
                return_value=(200, json.dumps(
                    {"code": 0, "data": None, "msg": "成功"}))) as http:
            ok, err = JC.grant_points(dict(FAKE_ACCOUNT))
        self.assertTrue(ok)
        self.assertEqual(err, "")
        args, kwargs = http.call_args
        self.assertIn("functionId=points_grant", args[0])
        self.assertEqual(args[2], {})
        self.assertEqual(args[3]["ptkey"], "fake-ptkey")


class BrowserLoginTest(unittest.TestCase):
    def test_parse_args_defaults_and_removed_import(self):
        import login_joycode as L
        opts = L.parse_args([])
        self.assertEqual(opts["timeout"], 600.0)
        self.assertEqual(opts["browser"], "")
        self.assertFalse(opts["reuse_profile"])
        self.assertFalse(opts["print_only"])
        opts = L.parse_args(["--timeout", "120", "--browser", "chrome", "--print-only"])
        self.assertEqual(opts["timeout"], 120.0)
        self.assertEqual(opts["browser"], "chrome")
        self.assertTrue(opts["print_only"])
        self.assertEqual(L.parse_args(["--import-local"])["removed_local_import"],
                         "--import-local")
        self.assertFalse(hasattr(L, "read_local_auth"))

    def test_build_login_url_keeps_existing_query(self):
        import login_joycode as L
        url = L.build_login_url(
            "https://joycode.jd.com/portal/login?x=1", 54321, "key123",
            tenant="tenant_jd_x", jcid="jcid-abc")
        q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        self.assertEqual(q["x"], ["1"])
        self.assertEqual(q["ideAppName"], ["JoyCode"])
        self.assertEqual(q["fromIde"], ["ide"])
        self.assertEqual(q["redirect"], ["0"])
        self.assertEqual(q["authPort"], ["54321"])
        self.assertEqual(q["authKey"], ["key123"])
        self.assertEqual(q["tenant"], ["tenant_jd_x"])
        self.assertEqual(q["jcid"], ["jcid-abc"])

    def test_callback_validation(self):
        import login_joycode as L
        base = {"pt_key": "ptkey", "authKey": "k", "authPort": "555",
                "ideAppName": "JoyCode", "fromIde": "ide"}
        self.assertTrue(L.validate_callback(base, "k", 555)[0])
        bad = dict(base, authKey="wrong")
        self.assertFalse(L.validate_callback(bad, "k", 555)[0])
        bad = dict(base, authPort="556")
        self.assertFalse(L.validate_callback(bad, "k", 555)[0])
        bad = dict(base, ideAppName="Other")
        self.assertFalse(L.validate_callback(bad, "k", 555)[0])
        bad = dict(base, fromIde="other")
        self.assertFalse(L.validate_callback(bad, "k", 555)[0])
        bad = dict(base, pt_key="")
        self.assertFalse(L.validate_callback(bad, "k", 555)[0])

    def test_build_account_from_callback_and_identity(self):
        import login_joycode as L
        cb = {
            "pt_key": "ptkey-abc", "loginType": "PIN_JD_CLOUD",
            "tenant": "tenant_jd_cb", "isColor": "true",
            "base_url": "https://api-ai.jd.com/",
        }
        info = {
            "userId": "jd_u1", "loginType": "PIN_JD_CLOUD",
            "tenant": "tenant_jd_x", "orgFullName": "",
            "realName": "测试用户", "userName": "u1",
            "colorBaseUrl": "https://api-ai.jd.com",
            "jdCloudAccountId": "jd_u1",
        }
        acc = L.build_account(cb, info, "inst-1")
        self.assertEqual(acc["uid"], "jd_u1")
        self.assertEqual(acc["name"], "测试用户")
        self.assertEqual(acc["ptKey"], "ptkey-abc")
        self.assertEqual(acc["tenant"], "tenant_jd_x")
        self.assertEqual(acc["orgFullName"], "JD")
        self.assertEqual(acc["colorBaseUrl"], "https://api-ai.jd.com")
        self.assertEqual(acc["installationId"], "inst-1")
        self.assertEqual(acc["source"], "browser-login")
        self.assertNotIn("userTicket", acc)

    def test_build_account_rejects_non_color(self):
        import login_joycode as L
        with self.assertRaises(ValueError):
            L.build_account({"pt_key": "x", "isColor": "false"}, {"userId": "u"})

    def test_login_grants_free_team_package(self):
        import login_joycode as L
        with mock.patch.object(
                L.jc, "grant_points", return_value=(True, "")) as grant:
            ok, err = L.grant_free_package(dict(FAKE_ACCOUNT))
        self.assertTrue(ok)
        self.assertEqual(err, "")
        grant.assert_called_once_with(dict(FAKE_ACCOUNT))

    def test_loopback_callback_receives_credential(self):
        import login_joycode as L
        from http.server import ThreadingHTTPServer
        state = L._CallbackState("key123")
        server = ThreadingHTTPServer(("127.0.0.1", 0),
                                     L._make_handler(state))
        server.daemon_threads = True
        port = int(server.server_address[1])
        state.port = port
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            query = urllib.parse.urlencode({
                "pt_key": "ptkey-abc", "authKey": "key123",
                "authPort": str(port), "ideAppName": "JoyCode",
                "fromIde": "ide", "isColor": "true",
                "tenant": "tenant_jd_x", "loginType": "PIN_JD_CLOUD",
            })
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/?{query}", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
            self.assertTrue(state.event.is_set())
            self.assertEqual(state.result["pt_key"], "ptkey-abc")
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
