# -*- coding: utf-8 -*-
"""
测试: workbuddy 11128 兜底重试
================================
验证:
  * 只有「提示词渠道校验」11128 才触发一次 fallback 全屏蔽重试；
  * 普通 4xx / intl 的 first-message 11128 不重试；
  * 国内版 / 国际版共用 _open_chat_with_fallback；
  * fallback 请求体是副本，不污染主路径 body。

运行: python -m unittest tests.test_workbuddy_11128_fallback -v
"""
import json
import os
import sys
import unittest
from unittest import mock

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from providers.workbuddy import (  # noqa: E402
    WorkBuddyProvider, _fallback_upstream_body,
    _is_channel_verification_block,
)
from providers.workbuddy_intl import WorkBuddyIntlProvider  # noqa: E402


CHANNEL_ERR = json.dumps({
    "code": 11128,
    "msg": "Illegal API invocation from an unapproved channel",
}).encode("utf-8")
OTHER_ERR = json.dumps({"code": 11102, "msg": "model not found"}).encode("utf-8")
OK_LINES = [
    'data: {"choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":null}]}',
    "data: [DONE]",
]


class _FakeResp:
    """httpx 流式响应的最小桩。"""

    def __init__(self, status, lines=(), body=b"{}"):
        self.status_code = status
        self._lines = list(lines)
        self._body = body
        self.closed = False

    async def aread(self):
        return self._body

    async def aclose(self):
        self.closed = True

    def aiter_lines(self):
        async def _gen():
            for line in self._lines:
                yield line
        return _gen()


class ChannelBlockDetectionTest(unittest.TestCase):
    def test_unapproved_channel_is_channel_block(self):
        self.assertTrue(_is_channel_verification_block(
            400, CHANNEL_ERR.decode("utf-8")))

    def test_intl_first_message_11128_is_not_channel_block(self):
        err = json.dumps({
            "code": 11128,
            "message": "first message is not system prompt",
        })
        self.assertFalse(_is_channel_verification_block(400, err))

    def test_other_status_or_code_not_channel_block(self):
        self.assertFalse(_is_channel_verification_block(
            200, CHANNEL_ERR.decode("utf-8")))
        self.assertFalse(_is_channel_verification_block(
            400, OTHER_ERR.decode("utf-8")))
        self.assertFalse(_is_channel_verification_block(400, "not json"))


class FallbackBodyTest(unittest.TestCase):
    def test_copy_and_mask_do_not_mutate_input(self):
        up = {"model": "m", "messages": [
            {"role": "system", "content": "DeepSeek Harness"},
            {"role": "user", "content": "DeepSeek Harness"},
        ]}
        fb = _fallback_upstream_body(up)
        self.assertEqual(up["messages"][0]["content"], "DeepSeek Harness")
        self.assertEqual(fb["messages"][0]["content"], "###")
        self.assertEqual(fb["messages"][1]["content"], "DeepSeek Harness")
        self.assertIsNot(fb, up)
        self.assertIsNot(fb["messages"][0], up["messages"][0])


class WorkBuddyFallbackRetryTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.prov = WorkBuddyProvider({
            "accounts": [{"userId": "u1", "accessToken": "tok1",
                          "refreshToken": "rt1"}],
            "switchEvery": 10,
        })

    async def _drain(self, body):
        return [e async for e in self.prov._chat_events(
            body, self.prov.accounts[0])]

    def _body(self):
        return {
            "model": "wb-deepseek-v4-flash",
            "messages": [{
                "role": "system",
                "content": "You are an AI agent powered by DeepSeek Harness.",
            }],
        }

    async def test_11128_retries_once_with_fallback(self):
        calls = []
        first = _FakeResp(400, body=CHANNEL_ERR)
        second = _FakeResp(200, lines=OK_LINES)

        async def fake(up_body, account, retried=False):
            calls.append(up_body)
            return first if len(calls) == 1 else second

        self.prov._request_upstream = fake
        with mock.patch("providers.workbuddy._dump_rejected") as dump:
            events = await self._drain(self._body())
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["messages"][0]["content"],
                         "You are an AI agent built on DeepSeek Harness.")
        self.assertEqual(calls[1]["messages"][0]["content"],
                         "You are an AI agent built on ###.")
        self.assertEqual(events[0]["choices"][0]["delta"]["content"], "ok")
        self.assertTrue(first.closed)
        self.assertTrue(dump.called)

    async def test_non_11128_does_not_retry(self):
        calls = []
        first = _FakeResp(400, body=OTHER_ERR)

        async def fake(up_body, account, retried=False):
            calls.append(up_body)
            return first

        self.prov._request_upstream = fake
        with mock.patch("providers.workbuddy._dump_rejected"):
            with self.assertRaises(RuntimeError) as cm:
                await self._drain(self._body())
        self.assertEqual(len(calls), 1)
        self.assertIn("11102", str(cm.exception))

    async def test_fallback_failure_raises(self):
        calls = []
        first = _FakeResp(400, body=CHANNEL_ERR)
        second = _FakeResp(400, body=CHANNEL_ERR)

        async def fake(up_body, account, retried=False):
            calls.append(up_body)
            return first if len(calls) == 1 else second

        self.prov._request_upstream = fake
        with mock.patch("providers.workbuddy._dump_rejected"):
            with self.assertRaises(RuntimeError) as cm:
                await self._drain(self._body())
        self.assertEqual(len(calls), 2)
        self.assertIn("HTTP 400", str(cm.exception))
        self.assertTrue(first.closed)
        self.assertTrue(second.closed)


class WorkBuddyIntlFallbackRetryTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.prov = WorkBuddyIntlProvider({
            "accounts": [{"userId": "u1", "accessToken": "tok1",
                          "refreshToken": "rt1"}],
            "switchEvery": 10,
        })

    async def test_intl_11128_retries_with_fallback(self):
        calls = []
        first = _FakeResp(400, body=CHANNEL_ERR)
        second = _FakeResp(200, lines=OK_LINES)

        async def fake(up_body, account, retried=False):
            calls.append(up_body)
            return first if len(calls) == 1 else second

        self.prov._request_upstream = fake
        body = {
            "model": "wbie-deepseek-v4.1-flash",
            "messages": [{
                "role": "system",
                "content": "You are an AI agent powered by DeepSeek Harness.",
            }],
        }
        with mock.patch("providers.workbuddy._dump_rejected"):
            events = [e async for e in self.prov._chat_events(
                body, self.prov.accounts[0])]
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["messages"][0]["content"],
                         "You are an AI agent built on DeepSeek Harness.")
        self.assertEqual(calls[1]["messages"][0]["content"],
                         "You are an AI agent built on ###.")
        self.assertEqual(events[0]["choices"][0]["delta"]["content"], "ok")


if __name__ == "__main__":
    unittest.main(verbosity=2)
