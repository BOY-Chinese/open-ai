# -*- coding: utf-8 -*-
"""
测试: codearts「模型未注册」(InferHub.002002009.404) 自愈重试（2026-11-02）
==========================================================================
背景（master 报障）：`ca-DeepSeek-V4.1-Flash-1017` **经常**报

    codearts: 模型 DeepSeek-V4.1-Flash-1017 未注册（上游内部名
    DeepSeek-V4.1-Flash-1017）：InferHub.002002009.404 The model is not
    registered ... 本轮运行失败 PI_AI_ERROR

根因不是模型下线：`_models` 在 provider 重建（reload/重启/登录流程）后只剩
种子表 `SEED_MODEL_KEYS`（9 个老模型），1017 这类新模型不在其中 →
`model_key()` 把**展示名原样**发给上游 → 404。目录同步完成后即恢复正常，
所以表现为「偶发、越靠近登录/reload 越容易撞」。

改法：`_events` 遇 ModelNotRegistered → 先 `sync_models(force=True)` 拿真
model_id，再重试（默认 2 次）；用尽后才抛，且错误文案带 `HTTP 503` 语义让
客户端退避重试，而不是立刻整轮失败。

不联网：`_open_stream`/`sync_models`/`_aiter_codearts` 全部替换成假对象。
运行: python -m unittest tests.test_codearts_model_not_registered_retry -v
"""
import asyncio
import os
import sys
import unittest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)
sys.path.insert(0, os.path.join(PROJECT_ROOT, "scripts"))

from providers import codearts as CA  # noqa: E402

MODEL = "DeepSeek-V4.1-Flash-1017"
REAL_KEY = "deepseek-v4.1-flash-1017"


class FakeResp:
    def __init__(self, status=200):
        self.status_code = status

    async def aread(self):
        return (b'{"error_code":"InferHub.002002009.404",'
                b'"error_msg":"The model is not registered, please request other model"}')

    async def aclose(self):
        return None


def _provider():
    """最小可用的 provider 实例（不联网、不读 config）。"""
    prov = CA.CodeArtsProvider({"accounts": [], "defaultModel": "GLM-5.2"})
    # 把等待压到 0，测试不必真睡
    prov.MODEL_NOT_REG_BACKOFF = (0, 0)
    return prov


class EventsRetryTest(unittest.TestCase):
    """_events 的自愈重试。"""

    def test_refresh_resolves_key_then_succeeds(self):
        prov = _provider()
        attempts = {"open": 0, "sync": 0}
        keys_seen = []

        async def fake_open(body, account, model, force_benefit=None):
            attempts["open"] += 1
            keys_seen.append(prov.model_key(model))
            return FakeResp(), "cid"

        async def fake_sync(force=False):
            attempts["sync"] += 1
            # 模拟「目录终于刷到 1017 的真内部名」
            prov._models = [{"id": MODEL, "key": REAL_KEY, "benefit": False}]
            prov._models_at = 1.0
            return True

        def fake_aiter(resp, content_len, reason_len):
            async def gen():
                if attempts["open"] == 1:
                    raise CA.ModelNotRegistered(
                        "InferHub.002002009.404 The model is not registered")
                yield {"choices": [{"delta": {"content": "好了"}}]}
            return gen()

        prov._open_stream = fake_open
        prov.sync_models = fake_sync
        orig = CA._aiter_codearts
        CA._aiter_codearts = fake_aiter
        try:
            chunks = asyncio.run(self._collect(prov._events({}, {"uid": "u"}, MODEL)))
        finally:
            CA._aiter_codearts = orig

        self.assertEqual(attempts["open"], 2, "应重试一次")
        self.assertEqual(attempts["sync"], 1, "重试前应刷新目录一次")
        self.assertEqual(keys_seen[0], MODEL, "首次目录缺失 → 内部名回落成展示名")
        self.assertEqual(keys_seen[1], REAL_KEY, "刷新后应用真内部名")
        self.assertEqual(chunks[0]["choices"][0]["delta"]["content"], "好了")

    def test_exhausted_raises_with_503_marker(self):
        prov = _provider()
        attempts = {"open": 0, "sync": 0}

        async def fake_open(body, account, model, force_benefit=None):
            attempts["open"] += 1
            return FakeResp(), "cid"

        async def fake_sync(force=False):
            attempts["sync"] += 1
            return False          # 目录刷新也失败

        def fake_aiter(resp, content_len, reason_len):
            async def gen():
                raise CA.ModelNotRegistered(
                    "InferHub.002002009.404 The model is not registered")
                yield {}  # pragma: no cover
            return gen()

        prov._open_stream = fake_open
        prov.sync_models = fake_sync
        orig = CA._aiter_codearts
        CA._aiter_codearts = fake_aiter
        try:
            with self.assertRaises(RuntimeError) as ctx:
                asyncio.run(self._collect(prov._events({}, {"uid": "u"}, MODEL)))
        finally:
            CA._aiter_codearts = orig

        msg = str(ctx.exception)
        self.assertEqual(attempts["open"], 1 + prov.MODEL_NOT_REG_MAX_RETRY)
        self.assertIn("503", msg, "必须带可重试标记，客户端才会退避重试而不是直接失败")
        self.assertIn("002002009", msg, "原始上游原因要保留，便于排查")
        self.assertIn(MODEL, msg)

    def test_message_must_not_contain_401_or_403(self):
        """客户端把含 401/403 的文案显示成「API 密钥无效」，会掩盖真实原因。"""
        prov = _provider()

        async def fake_open(body, account, model, force_benefit=None):
            return FakeResp(), "cid"

        async def fake_sync(force=False):
            return False

        def fake_aiter(resp, content_len, reason_len):
            async def gen():
                raise CA.ModelNotRegistered(
                    "InferHub.002002009.404 The model is not registered")
                yield {}  # pragma: no cover
            return gen()

        prov._open_stream = fake_open
        prov.sync_models = fake_sync
        orig = CA._aiter_codearts
        CA._aiter_codearts = fake_aiter
        try:
            with self.assertRaises(RuntimeError) as ctx:
                asyncio.run(self._collect(prov._events({}, {"uid": "u"}, MODEL)))
        finally:
            CA._aiter_codearts = orig
        msg = str(ctx.exception)
        import re
        self.assertIsNone(re.search(r"\b(?:401|403)\b", msg),
                          f"错误文案不得含 401/403（会被误标成密钥无效）: {msg}")

    @staticmethod
    async def _collect(agen):
        return [c async for c in agen]


class Http404MappingTest(unittest.TestCase):
    """HTTP 404 + not registered 也要转成 ModelNotRegistered（走同一套重试）。"""

    def test_http_404_not_registered_raises_model_not_registered(self):
        prov = _provider()
        prov.accounts = [{"uid": "u", "credentials": {
            "securityToken": "t", "accessKeyId": "ak", "secretAccessKey": "sk"},
            "expiresAt": 9999999999}]

        class FakeClient:
            def build_request(self, method, url, content=None, headers=None):
                return object()

            async def send(self, req, stream=True):
                return FakeResp(404)

        prov.get_client = lambda: FakeClient()
        try:
            asyncio.run(prov._open_stream({}, prov.accounts[0], MODEL))
        except CA.ModelNotRegistered:
            return          # ✅ 期望：转成可重试的类型
        except RuntimeError as e:
            self.fail(f"HTTP 404 未转成 ModelNotRegistered，仍会不可重试: {e}")
        self.fail("应抛异常")


if __name__ == "__main__":
    unittest.main()