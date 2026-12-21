# -*- coding: utf-8 -*-
"""
测试: 上游「响应前断开」的安全重试（providers.base.stream_with_net_retry）
========================================================================
背景（2026-11-12 实录）：workbuddy 通道在 17:41:23 / 17:43:24 / 17:43:54 连续
三次把整轮 agent turn 打死，客户端只看到
    workbuddy: 上游未按 HTTP 协议收尾就断开
    [httpx.RemoteProtocolError: Server disconnected without sending a response.]
上游是「收下请求 → 空等 16~124 秒 → 直接关 TCP，一个响应头都不给」。
此刻网关还没给客户端发过任何字节，重发整单是安全的；但必须严格守住一条：
**已经吐过内容就不能重试**（否则客户端会看到重复输出/工具调用错乱）。

覆盖:
1. 前两次 RemoteProtocolError → 第三次成功，客户端看到的输出只有一份。
2. 已经开始输出后再断开 → 不重试，原样上抛。
3. 重试用尽 → RuntimeError，文案带「已自动重试 N 次仍失败」。
4. 非网络异常（ValueError / RuntimeError / LocalProtocolError）→ 不重试。
5. call_with_net_retry（非流式）同款语义。
6. 每次重试都用**新**生成器（不复用已死的那个）。

运行: .venv\\Scripts\\python.exe -m unittest tests.test_net_retry -v
（WSL 下用 ./.venv/Scripts/python.exe 走 Windows interop）
"""
import asyncio
import os
import sys
import unittest

import httpx

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

import providers.base as B  # noqa: E402


class StreamWithNetRetryTest(unittest.TestCase):
    def setUp(self):
        self._old_attempts = B._NET_RETRY_ATTEMPTS
        self._old_delays = B._NET_RETRY_DELAYS
        B._NET_RETRY_ATTEMPTS = 3
        B._NET_RETRY_DELAYS = (0.0,)          # 测试里不要真睡
        B.logging.getLogger("openapi.net_retry").disabled = True

    def tearDown(self):
        B._NET_RETRY_ATTEMPTS = self._old_attempts
        B._NET_RETRY_DELAYS = self._old_delays
        B.logging.getLogger("openapi.net_retry").disabled = False

    # ---------- 工具 ----------
    @staticmethod
    def _run(name, make_stream):
        async def collect():
            out = []
            async for c in B.stream_with_net_retry(name, make_stream):
                out.append(c)
            return out
        return asyncio.run(collect())

    def test_retry_then_success(self):
        """两次 EOF 后成功: 客户端只拿到第三轮的内容, 且生成器被重建。"""
        calls = {"n": 0, "ids": []}

        def make_stream():
            calls["n"] += 1
            n = calls["n"]

            async def gen():
                calls["ids"].append(id(gen))
                if n < 3:
                    raise httpx.RemoteProtocolError(
                        "Server disconnected without sending a response.")
                for i in range(2):
                    yield {"n": n, "i": i}

            return gen()

        out = self._run("workbuddy", make_stream)
        self.assertEqual(calls["n"], 3)
        self.assertEqual([c["n"] for c in out], [3, 3],
                         "重试成功后只应输出最后一轮, 且不能有前两轮的残留")
        self.assertEqual(len(set(calls["ids"])), 3, "每次重试必须新建生成器")

    def test_no_retry_after_content_yielded(self):
        """已经开始吐内容 → 不重试, 原样上抛（半截流不能重来）。"""
        calls = {"n": 0}

        def make_stream():
            calls["n"] += 1

            async def gen():
                yield {"content": "已发出的一段"}
                raise httpx.ReadError("peer reset")

            return gen()

        with self.assertRaises(httpx.ReadError):
            self._run("workbuddy", make_stream)
        self.assertEqual(calls["n"], 1)

    def test_retry_exhausted_message(self):
        """重试用尽: 报错要带中文语义 + 「已自动重试 N 次仍失败」。"""
        calls = {"n": 0}

        def make_stream():
            calls["n"] += 1

            async def gen():
                raise httpx.RemoteProtocolError(
                    "Server disconnected without sending a response.")
                yield  # pragma: no cover

            return gen()

        with self.assertRaises(RuntimeError) as ctx:
            self._run("workbuddy", make_stream)
        msg = str(ctx.exception)
        self.assertEqual(calls["n"], 3)
        self.assertIn("上游未按 HTTP 协议收尾就断开", msg)
        self.assertIn("已自动重试 2 次仍失败", msg)

    def test_non_network_error_not_retried(self):
        """业务/协议错误不该被当成网络抖动重发。"""
        for exc in (ValueError("bad body"),
                    RuntimeError("workbuddy upstream HTTP 400: code=11128"),
                    httpx.LocalProtocolError("too many headers")):
            calls = {"n": 0}

            def make_stream():
                calls["n"] += 1

                async def gen():
                    raise exc
                    yield  # pragma: no cover

                return gen()

            with self.subTest(exc=type(exc).__name__):
                with self.assertRaises(type(exc)):
                    self._run("workbuddy", make_stream)
                self.assertEqual(calls["n"], 1)

    def test_single_attempt_configured(self):
        """OPENAPI_NET_RETRY_ATTEMPTS=1 时一次就抛（不重试）。"""
        B._NET_RETRY_ATTEMPTS = 1
        calls = {"n": 0}

        def make_stream():
            calls["n"] += 1

            async def gen():
                raise httpx.ConnectError("dns fail")
                yield  # pragma: no cover

            return gen()

        with self.assertRaises(httpx.ConnectError):
            self._run("workbuddy", make_stream)
        self.assertEqual(calls["n"], 1)


class CallWithNetRetryTest(unittest.TestCase):
    def setUp(self):
        self._old_attempts = B._NET_RETRY_ATTEMPTS
        self._old_delays = B._NET_RETRY_DELAYS
        B._NET_RETRY_ATTEMPTS = 3
        B._NET_RETRY_DELAYS = (0.0,)
        B.logging.getLogger("openapi.net_retry").disabled = True

    def tearDown(self):
        B._NET_RETRY_ATTEMPTS = self._old_attempts
        B._NET_RETRY_DELAYS = self._old_delays
        B.logging.getLogger("openapi.net_retry").disabled = False

    def test_retry_then_success(self):
        calls = {"n": 0}

        async def factory():
            calls["n"] += 1
            if calls["n"] < 3:
                raise httpx.RemoteProtocolError("Server disconnected")
            return {"ok": True}

        got = asyncio.run(B.call_with_net_retry("workbuddy", factory))
        self.assertEqual(got, {"ok": True})
        self.assertEqual(calls["n"], 3)

    def test_non_network_error_not_retried(self):
        calls = {"n": 0}

        async def factory():
            calls["n"] += 1
            raise ValueError("nope")

        with self.assertRaises(ValueError):
            asyncio.run(B.call_with_net_retry("workbuddy", factory))
        self.assertEqual(calls["n"], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)