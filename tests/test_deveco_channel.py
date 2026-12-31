# -*- coding: utf-8 -*-
"""
测试: 2026-12 新增 DevEco Code 通道（DevEco / dv-*）
====================================================
离线断言，不联网、不写真实 config：

1. **前缀路由**：`dv-*` 必须落 deveco，且不被别的子串分支误抢；旧前缀不受影响。
2. **映射表自洽**：CHANNEL_TO_PROVIDER / CHANNEL_TO_PLATFORM / PROVIDER_TO_CHANNEL /
   CHANNEL_ALIASES / CHANNEL_PREFIX / _PROVIDER_INSTANCE_KEYS 六处一致。
3. **注册条件**：有账号才注册（与其它通道同规则）。
4. **模型目录**：解析 inner_models / model_configs；blacklist 过滤；未知模型拦截
   （上游对未知模型静默回落 deepseek-v4-flash，provider 必须自己拦）。
5. **请求体构造**：stream 恒 true、max_tokens 夹到目录上限、thinking 对象枚举、
   reasoning_effort 映射、tool_choice 对象→required、none 丢 tools、历史保留。
6. **错误分类**：401/403 auth、429/free/UserSessionLimit rate、SSE error 帧。
7. **额度**：queryUsageQuota 按模型重复的共享池去重；非零重置时间等字段保留。
8. **本机 CLI 凭据解密**（login_deveco --import-local 核心）：临时生成双层
   AES-256-GCM 文件，解密得到 JWT 与 auth 段。
9. **无签到**：_signin_targets 不为 DevEco 产生 pending；_account_status 认 jwtToken。

运行: python -m unittest tests.test_deveco_channel -v
"""
import asyncio
import base64
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)
sys.path.insert(0, os.path.join(PROJECT_ROOT, "scripts"))

import admin_api as A  # noqa: E402
from providers import build_providers, route_provider  # noqa: E402
from providers import deveco as DV  # noqa: E402

FAKE_ACCOUNT = {
    "uid": "30086000744743676",
    "name": "DevEco 测试账号",
    "jwtToken": "a.b.c",
    "accessToken": "fake-access",
    "expiresAt": int(time.time()) + 1500,
    "refreshedAt": int(time.time()),
    "enabled": True,
}


def _providers(**overrides):
    cfg = {"deveco": {"enabled": True, "accounts": [dict(FAKE_ACCOUNT)]}}
    cfg.update(overrides)
    return build_providers({"providers": cfg})


SAMPLE_CATALOG = {
    "code": 200,
    "body": {
        "version": 20,
        "inner_models": [{
            "protocol": "openai",
            "group_name": "mep",
            "task_default_model_map": {
                "ui_verification": "Qwen3_5_397B_A17B_w8a8_single",
                "blacklist": "Qwen3_5_397B_A17B_w8a8_single",
                "small_model": "DeepSeek-V4.1-Flash-1017",
            },
            "model_configs": [
                {
                    "model_id": "DeepSeek-V4.1-Flash-1017",
                    "context_window": 1048576,
                    "output": 131072,
                    "thinking_mode": "on",
                    "reasoning_effort": '{"level":["low","high","max"],"default":"high"}',
                    "tool_choice": "required",
                    "tool_call_mode": "tool_calls",
                    "input_modalities": ["text", "image", "video"],
                },
                {
                    "model_id": "Qwen3_5_397B_A17B_w8a8_single",
                    "context_window": 32768,
                    "output": 8192,
                },
            ],
        }],
    },
}


class PrefixRoutingTest(unittest.TestCase):
    def test_dv_models_route_to_deveco(self):
        providers = _providers()
        for m in ("dv-DeepSeek-V4.1-Flash-1017", "dv-anything", "dv-",
                  "deveco-DeepSeek-V4.1-Flash-1017"):
            got = route_provider(m, providers)
            self.assertIsNotNone(got, m)
            self.assertEqual(got.name, "deveco", m)

    def test_dv_not_stolen_by_intl_substring_branch(self):
        providers = _providers(**{
            "workbuddy_intl": {"accounts": [{"userId": "i", "accessToken": "t"}]},
            "workbuddy": {"accounts": [{"userId": "w", "accessToken": "t"}]},
            "loomy": {"accounts": [{"userid": "l", "session": "s"}]},
        })
        self.assertEqual(route_provider("dv-intl-whatever", providers).name, "deveco")

    def test_old_prefixes_unaffected(self):
        providers = _providers(**{
            "workbuddy_intl": {"accounts": [{"userId": "i", "accessToken": "t"}]},
            "workbuddy": {"accounts": [{"userId": "w", "accessToken": "t"}]},
            "loomy": {"accounts": [{"userid": "l", "session": "s"}]},
        })
        cases = {"wbie-x": "workbuddy-intl", "wb-x": "workbuddy",
                 "lm-x": "loomy", "loomy-x": "loomy"}
        for model, want in cases.items():
            self.assertEqual(route_provider(model, providers).name, want, model)

    def test_prefix_matches_provider_prefix(self):
        providers = _providers()
        self.assertEqual(A.CHANNEL_PREFIX["Deveco"], "dv-")
        self.assertEqual(providers["deveco"].PREFIX, "dv-")
        for m in providers["deveco"].list_models():
            self.assertTrue(m["id"].startswith("dv-"), m["id"])


class ChannelMapTest(unittest.TestCase):
    def test_maps_cover_deveco(self):
        self.assertEqual(A.CHANNEL_TO_PROVIDER["Deveco"], "deveco")
        self.assertEqual(A.CHANNEL_TO_PLATFORM["Deveco"], "deveco")
        self.assertEqual(A.PROVIDER_TO_CHANNEL["deveco"], "Deveco")
        self.assertEqual(A.CHANNEL_PREFIX["Deveco"], DV.PREFIX)
        self.assertEqual(A._PROVIDER_INSTANCE_KEYS["deveco"], "deveco")
        self.assertIn("Deveco", A.WEEK_CHANNELS)

    def test_aliases_normalize(self):
        for raw in ("deveco", "Deveco", "dv", "deveco_code", "deveco-code"):
            self.assertEqual(A.normalize_channel(raw), "Deveco", raw)

    def test_account_status_recognizes_jwt(self):
        self.assertEqual(A._account_status({"jwtToken": "x"}), "enabled")
        self.assertEqual(A._account_status({}), "disconnected")
        self.assertEqual(A._account_status({"jwtToken": "x", "enabled": False}), "disabled")


class RegistrationTest(unittest.TestCase):
    def test_no_accounts_no_registration(self):
        providers = build_providers({"providers": {
            "deveco": {"enabled": True, "accounts": []},
        }})
        self.assertNotIn("deveco", providers)

    def test_accounts_register(self):
        self.assertIn("deveco", _providers())

    def test_disabled_skips(self):
        providers = _providers(deveco={"enabled": False, "accounts": [dict(FAKE_ACCOUNT)]})
        self.assertNotIn("deveco", providers)


class CatalogTest(unittest.TestCase):
    def test_parse_and_blacklist(self):
        models, blacklist, version = DV.parse_model_config(SAMPLE_CATALOG)
        self.assertEqual(version, 20)
        self.assertEqual(blacklist, ["Qwen3_5_397B_A17B_w8a8_single"])
        ids = [m["model_id"] for m in models]
        self.assertEqual(ids, ["DeepSeek-V4.1-Flash-1017"])
        self.assertEqual(models[0]["group"], "mep")

    def test_unknown_model_rejected_before_upstream(self):
        prov = _providers()["deveco"]
        prov._models = DV.parse_model_config(SAMPLE_CATALOG)[0]
        self.assertEqual(prov.normalize_model("dv-DeepSeek-V4.1-Flash-1017"),
                         "DeepSeek-V4.1-Flash-1017")
        self.assertEqual(prov.normalize_model("DeepSeek-V4.1-Flash-1017"),
                         "DeepSeek-V4.1-Flash-1017")
        # 未知模型必须返回空串（上游会静默回落到 deepseek-v4-flash）
        self.assertEqual(prov.normalize_model("dv-p0-probe-nonexistent"), "")
        # 黑名单里的模型也不能命中
        self.assertEqual(prov.normalize_model("dv-Qwen3_5_397B_A17B_w8a8_single"), "")

    def test_prepare_unknown_model_error(self):
        prov = _providers()["deveco"]
        prov._models = DV.parse_model_config(SAMPLE_CATALOG)[0]

        async def go():
            await prov._prepare({"model": "dv-no-such-model"})
        with self.assertRaises(RuntimeError) as ctx:
            asyncio.run(go())
        self.assertIn("未知模型", str(ctx.exception))
        self.assertIn("dv-DeepSeek-V4.1-Flash-1017", str(ctx.exception))

    def test_no_account_actionable_error(self):
        prov = _providers()["deveco"]
        prov._load_accounts = lambda: []
        prov._models = DV.parse_model_config(SAMPLE_CATALOG)[0]

        async def go():
            await prov._prepare({"model": "dv-DeepSeek-V4.1-Flash-1017"})
        with self.assertRaises(RuntimeError) as ctx:
            asyncio.run(go())
        self.assertIn("账号管理", str(ctx.exception))


class RequestBodyTest(unittest.TestCase):
    def test_stream_always_true_and_clamp_max_tokens(self):
        body = {"model": "dv-DeepSeek-V4.1-Flash-1017",
                "messages": [{"role": "user", "content": "hi"}],
                "stream": False, "max_tokens": 999999999}
        payload = DV.build_upstream_body(body, "DeepSeek-V4.1-Flash-1017",
                                         {"output": 131072})
        self.assertTrue(payload["stream"])
        self.assertEqual(payload["model"], "DeepSeek-V4.1-Flash-1017")
        self.assertEqual(payload["max_tokens"], 131072)
        self.assertNotIn("thinking", payload)

    def test_default_max_tokens(self):
        payload = DV.build_upstream_body(
            {"messages": [{"role": "user", "content": "hi"}]},
            "DeepSeek-V4.1-Flash-1017", {"output": 131072})
        self.assertEqual(payload["max_tokens"], DV.DEFAULT_MAX_TOKENS)
        self.assertEqual(payload["stream"], True)

    def test_thinking_mapping(self):
        base = {"messages": [{"role": "user", "content": "hi"}]}
        for effort, expect_effort in (("low", "low"), ("high", "high"),
                                      ("max", "max"), ("medium", "high"),
                                      ("minimal", "low")):
            p = DV.build_upstream_body(dict(base, reasoning_effort=effort),
                                       "DeepSeek-V4.1-Flash-1017", {})
            self.assertEqual(p["thinking"], {"type": "enabled"}, effort)
            self.assertEqual(p["reasoning_effort"], expect_effort, effort)
        p = DV.build_upstream_body(dict(base, reasoning_effort="off"),
                                   "DeepSeek-V4.1-Flash-1017", {})
        self.assertEqual(p["thinking"], {"type": "disabled"})
        self.assertNotIn("reasoning_effort", p)
        p = DV.build_upstream_body(dict(base, thinking={"type": "enabled"}),
                                   "DeepSeek-V4.1-Flash-1017", {})
        self.assertEqual(p["thinking"], {"type": "enabled"})
        self.assertEqual(p["reasoning_effort"], "high")
        p = DV.build_upstream_body(dict(base, thinking={"type": "disabled"}),
                                   "DeepSeek-V4.1-Flash-1017", {})
        self.assertEqual(p["thinking"], {"type": "disabled"})

    def test_tools_and_tool_choice(self):
        tools = [{"type": "function",
                  "function": {"name": "get_weather", "parameters": {"type": "object"}}}]
        base = {"messages": [{"role": "user", "content": "hi"}], "tools": tools}
        p = DV.build_upstream_body(dict(base, tool_choice={
            "type": "function", "function": {"name": "get_weather"}}),
            "DeepSeek-V4.1-Flash-1017", {})
        self.assertEqual(p["tool_choice"], "required")
        self.assertEqual(p["tools"], tools)
        p = DV.build_upstream_body(dict(base, tool_choice="auto"),
                                   "DeepSeek-V4.1-Flash-1017", {})
        self.assertEqual(p["tool_choice"], "auto")
        p = DV.build_upstream_body(dict(base, tool_choice="none"),
                                   "DeepSeek-V4.1-Flash-1017", {})
        self.assertNotIn("tools", p)
        self.assertNotIn("tool_choice", p)

    def test_messages_preserve_tool_history_and_vision(self):
        body = {"messages": [
            {"role": "system", "content": "sys", "extra": "drop"},
            {"role": "user", "content": [
                {"type": "text", "text": "看图", "cache_control": {"type": "ephemeral"}},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
            ]},
            {"role": "assistant", "content": "", "reasoning_content": "想",
             "tool_calls": [{"id": "c1", "type": "function",
                             "function": {"name": "get_weather",
                                          "arguments": "{\"city\":\"北京\"}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "晴"},
        ]}
        p = DV.build_upstream_body(body, "DeepSeek-V4.1-Flash-1017", {})
        msgs = p["messages"]
        self.assertNotIn("extra", msgs[0])
        self.assertEqual([x["type"] for x in msgs[1]["content"]],
                         ["text", "image_url"])
        self.assertNotIn("cache_control", msgs[1]["content"][0])
        self.assertEqual(msgs[2]["reasoning_content"], "想")
        self.assertEqual(msgs[2]["tool_calls"][0]["id"], "c1")
        self.assertEqual(msgs[3]["tool_call_id"], "c1")

    def test_passthrough_sampling_params(self):
        p = DV.build_upstream_body(
            {"messages": [{"role": "user", "content": "hi"}],
             "temperature": 0.1, "top_p": 0.9, "stop": ["x"]},
            "DeepSeek-V4.1-Flash-1017", {})
        self.assertEqual(p["temperature"], 0.1)
        self.assertEqual(p["top_p"], 0.9)
        self.assertEqual(p["stop"], ["x"])


class ErrorTest(unittest.TestCase):
    def test_classify(self):
        self.assertEqual(DV.classify_error(401, {}), "auth")
        self.assertEqual(DV.classify_error(403, {}), "auth")
        self.assertEqual(DV.classify_error(429, {}), "rate")
        self.assertEqual(DV.classify_error(
            200, {"error": {"type": "UserSessionLimitExceeded"}}), "rate")
        self.assertEqual(DV.classify_error(
            200, {"error": {"type": "FreeUsageLimitException"}}), "rate")
        self.assertEqual(DV.classify_error(400, {"message": "bad param"}), "upstream")
        self.assertEqual(DV.classify_error(503, {}), "risk")
        # 上游限流也会用 HTTP 403 返回 —— 文本优先，不能误判成账号失效
        self.assertEqual(DV.classify_error(
            403, {"error": {"message": "Too many requests"}}), "rate")
        self.assertEqual(DV.classify_error(
            403, {"error": {"type": "UserSessionLimitExceeded"}}), "rate")
        self.assertEqual(DV.classify_error(403, {"message": "forbidden"}), "auth")

    def test_dispatch_sse_error_frames(self):
        prov = _providers()["deveco"]
        # 正常帧原样返回
        normal = {"choices": [{"delta": {"content": "hi"}}]}
        self.assertEqual(prov._dispatch_sse("", json.dumps(normal)), [normal])
        self.assertEqual(prov._dispatch_sse("", "[DONE]"), [])
        # 裸 JSON errorCode → auth
        with self.assertRaises(DV.UpstreamError) as ctx:
            prov._dispatch_sse("", json.dumps(
                {"errorCode": 4016, "errorMsg": "invalid accessToken."}))
        self.assertEqual(ctx.exception.kind, "auth")
        self.assertEqual(str(ctx.exception.code), "4016")
        # SSE error 帧 → rate
        with self.assertRaises(DV.UpstreamError) as ctx:
            prov._dispatch_sse("error", json.dumps(
                {"error": {"message": "new session limit",
                           "type": "UserSessionLimitExceeded", "code": "403"}}))
        self.assertEqual(ctx.exception.kind, "rate")
        # event: error 但 data 不是 JSON 字典错误对象 → 仍认出 rate
        with self.assertRaises(DV.UpstreamError):
            prov._dispatch_sse("error", "freeUsageExceeded")


class QuotaTest(unittest.TestCase):
    def test_dedupe_quota_usage(self):
        usage = {
            "DeepSeek-V4.1-Flash-1017": {"total": 500000000, "used": 16670,
                                         "remaining": 499983330},
            "glm-5.3-clone": {"total": 500000000, "used": 16670,
                              "remaining": 499983330},
            "other": {"total": 500000000, "used": 17000, "remaining": 499983000},
        }
        got = DV.dedupe_quota_usage(usage)
        self.assertEqual(got, {"total": 500000000, "used": 17000,
                               "remaining": 499983000})

    def test_dedupe_empty(self):
        self.assertEqual(DV.dedupe_quota_usage({}), {})
        self.assertEqual(DV.dedupe_quota_usage(None), {})

    def test_fetch_quota_parses_windows(self):
        prov = _providers()["deveco"]
        account = dict(FAKE_ACCOUNT)
        resp = {
            "code": 200,
            "data": {
                "userHourly": {
                    "enabled": True, "periodHours": 24,
                    "nextResetTime": "2026-12-26 00:00:00",
                    "usage": {
                        "DeepSeek-V4.1-Flash-1017": {
                            "total": 500000000, "used": 100, "remaining": 499999900},
                        "glm-5.3-clone": {
                            "total": 500000000, "used": 100, "remaining": 499999900},
                    },
                },
                "userWeekly": {"enabled": False},
                "userMonthly": {"enabled": False},
            },
        }
        with mock.patch.object(DV, "_http_json",
                               return_value=(200, json.dumps(resp))) as m:
            q, err = DV.fetch_quota(account)
        self.assertEqual(err, "")
        self.assertTrue(q["hourly"]["enabled"])
        self.assertEqual(q["hourly"]["total"], 500000000)
        self.assertEqual(q["hourly"]["used"], 100)
        self.assertEqual(q["hourly"]["remaining"], 499999900)
        self.assertEqual(q["hourly"]["periodHours"], 24)
        self.assertEqual(q["hourly"]["nextResetTime"], "2026-12-26 00:00:00")
        self.assertFalse(q["weekly"]["enabled"])
        self.assertFalse(q["monthly"]["enabled"])
        # fetch_quota 通过 ensure_access_sync 复用未过期 token（不发网络）
        self.assertEqual(m.call_count, 1)

    def test_tokens_to_credits_ratio(self):
        # master 指定：500 积分 = 5 亿 tokens（1 积分 = 100 万 tokens）
        self.assertEqual(DV.tokens_to_credits(500_000_000), 500.0)
        self.assertEqual(DV.tokens_to_credits(1_000_000), 1.0)
        self.assertEqual(DV.tokens_to_credits(0), 0.0)
        self.assertEqual(DV.tokens_to_credits(None), 0.0)
        self.assertEqual(DV.TOKENS_PER_CREDIT, 1_000_000.0)

    def test_fetch_balances_returns_credits(self):
        with mock.patch.object(DV, "fetch_quota", return_value=(
                {"hourly": {"enabled": True, "remaining": 499_995_826},
                 "weekly": {"enabled": False}, "monthly": {"enabled": False}}, "")):
            credits, work, err = DV.fetch_balances(dict(FAKE_ACCOUNT))
        self.assertEqual(credits, 499.9958)
        self.assertIsNone(work)
        self.assertEqual(err, "")

    def test_fetch_balances_none_on_error(self):
        with mock.patch.object(DV, "fetch_quota", return_value=(None, "boom")):
            credits, work, err = DV.fetch_balances(dict(FAKE_ACCOUNT))
        self.assertIsNone(credits)
        self.assertIsNone(work)
        self.assertEqual(err, "boom")

    def test_fetch_balances_disabled_pool(self):
        with mock.patch.object(DV, "fetch_quota", return_value=(
                {"hourly": {"enabled": False}, "weekly": {"enabled": False}}, "")):
            credits, work, err = DV.fetch_balances(dict(FAKE_ACCOUNT))
        self.assertIsNone(credits)
        self.assertIsNone(work)
        self.assertIn("额度", err)


class ImportLocalCryptoTest(unittest.TestCase):
    def _write_fake_cli_store(self, root: Path, jwt: str, access: str) -> None:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        cfg = root / ".config" / "deveco"
        data = root / ".local" / "share" / "deveco"
        (cfg / "keys").mkdir(parents=True)
        data.mkdir(parents=True)
        kek = os.urandom(32)
        dek = os.urandom(32)
        (cfg / "keys" / "kek-v1.bin").write_bytes(kek)

        def enc(plain: str, key: bytes) -> dict:
            iv = os.urandom(12)
            ct = AESGCM(key).encrypt(iv, plain.encode("utf-8"), None)
            return {"version": 1, "algorithm": "aes-256-gcm",
                    "ciphertext": base64.b64encode(ct[:-16]).decode(),
                    "iv": base64.b64encode(iv).decode(),
                    "authTag": base64.b64encode(ct[-16:]).decode(),
                    "timeStamp": int(time.time())}

        wrapped = enc(dek.hex()[:32], kek)  # 解码后需为 32 字节，故用 32 字符 ASCII
        (cfg / "token.dek").write_text(json.dumps({
            "version": 1, "algorithm": "aes-256-gcm", "kekId": "kek-v1",
            "encryptedDek": wrapped["ciphertext"], "iv": wrapped["iv"],
            "authTag": wrapped["authTag"], "timeStamp": wrapped["timeStamp"],
        }), encoding="utf-8")
        # 注意：真实的 encryptedDek 解密结果是 32 个原始字节；这里用 32 个 ASCII
        # 字节作为 DEK 亦满足 AES-256 键长要求。
        dek_bytes = dek.hex()[:32].encode("ascii")
        (cfg / "token.enc").write_text(json.dumps(enc(jwt, dek_bytes)),
                                       encoding="utf-8")
        auth_blob = enc(access, dek_bytes)
        auth_blob["ciphertext"] = auth_blob.pop("ciphertext")
        (data / "auth.json").write_text(json.dumps({
            "deveco": {"access": auth_blob, "refresh": enc("", dek_bytes),
                       "isRealName": True,
                       "expires": int(time.time() * 1000) + 600000},
        }), encoding="utf-8")

    def test_decrypt_fake_cli_store(self):
        import login_deveco as LD
        with tempfile.TemporaryDirectory() as td:
            jwt = "eyJhbGciOiJIUzI1NiJ9.eyJ1c2VySWQiOiJ1MSJ9.sig"
            self._write_fake_cli_store(Path(td), jwt, "opaque-access-token")
            got_jwt, auth = LD._decrypt_cli_credentials(td)
            self.assertEqual(got_jwt, jwt)
            self.assertTrue(auth.get("isRealName"))
            self.assertIn("access", auth)


class SigninNoopTest(unittest.TestCase):
    def test_deveco_never_produces_pending(self):
        orig_cfg = A._read_config
        orig_to = A._signin_targets
        try:
            A._read_config = lambda: {"providers": {
                "deveco": {"accounts": [dict(FAKE_ACCOUNT)]},
            }}
            t = A._signin_targets("Deveco", {})
            self.assertEqual(t.get("wb"), False)
            self.assertEqual(t.get("new"), False)
            self.assertEqual(t.get("pending"), [])
        finally:
            A._read_config = orig_cfg

    def test_platforms_contains_deveco(self):
        import credits_api as CA
        keys = [p["key"] for p in CA.PLATFORMS]
        self.assertIn("deveco", keys)
        self.assertIn("joycode", keys)
        self.assertEqual(CA.PLATFORMS[-1]["key"], "joycode")
        self.assertIn("Deveco", A.WEEK_CHANNELS)
        self.assertIn("JoyCode", A.WEEK_CHANNELS)


class ModelCacheTest(unittest.TestCase):
    def test_cache_roundtrip_and_missing(self):
        models = DV.parse_model_config(SAMPLE_CATALOG)[0]
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "deveco_models.json")
            with mock.patch.object(DV, "_cache_path", return_value=path):
                self.assertEqual(DV.load_models_cache(), ([], 0.0))
                DV.save_models_cache(models, 1790000000.0)
                got, saved = DV.load_models_cache()
                self.assertEqual(saved, 1790000000.0)
                self.assertEqual([m["model_id"] for m in got],
                                 ["DeepSeek-V4.1-Flash-1017"])
                with open(path, "w", encoding="utf-8") as f:
                    f.write("not json")
                self.assertEqual(DV.load_models_cache(), ([], 0.0))

    def test_provider_loads_cache_in_init(self):
        models = DV.parse_model_config(SAMPLE_CATALOG)[0]
        with mock.patch.object(DV, "load_models_cache",
                               return_value=(models, time.time())):
            prov = _providers()["deveco"]
        self.assertEqual([m["id"] for m in prov.list_models()],
                         ["dv-DeepSeek-V4.1-Flash-1017"])

    def test_unknown_model_with_dynamic_catalog(self):
        """当前目录是 1214 时，旧的 1017 必须被明确拒绝（不静默回落）。"""
        prov = _providers()["deveco"]
        prov._models = [{"model_id": "DeepSeek-V4.1-Flash-1214", "output": 131072}]
        self.assertEqual(prov.normalize_model("dv-DeepSeek-V4.1-Flash-1214"),
                         "DeepSeek-V4.1-Flash-1214")
        self.assertEqual(prov.normalize_model("dv-DeepSeek-V4.1-Flash-1017"), "")

    def test_stream_and_chat_aggregate(self):
        """无网络的端到端：mock 上游 SSE 帧，验证 stream/chat 的增量与聚合。"""
        prov = _providers()["deveco"]
        prov._models = DV.parse_model_config(SAMPLE_CATALOG)[0]
        frames = [
            {"choices": [{"delta": {"role": "assistant", "content": "可"}}]},
            {"choices": [{"delta": {"content": "用"}}]},
            {"choices": [{"delta": {}, "finish_reason": "stop"}],
             "usage": {"prompt_tokens": 9, "completion_tokens": 2,
                       "total_tokens": 11}},
        ]

        async def fake_upstream(payload, account):
            for f in frames:
                yield f

        with mock.patch.object(prov, "_iter_upstream", side_effect=fake_upstream):
            body = {"model": "dv-DeepSeek-V4.1-Flash-1017",
                    "messages": [{"role": "user", "content": "hi"}],
                    "stream": True, "stream_options": {"include_usage": True}}
            chunks = asyncio.run(_collect(prov.stream(body)))
        self.assertEqual("".join(c["choices"][0]["delta"].get("content", "")
                                 for c in chunks if c.get("choices")), "可用")
        self.assertEqual(chunks[-1]["choices"], [])
        self.assertEqual(chunks[-1]["usage"]["total_tokens"], 11)
        self.assertIn("finish_reason", chunks[-2]["choices"][0])
        self.assertEqual(chunks[-2]["choices"][0]["finish_reason"], "stop")

        with mock.patch.object(prov, "_iter_upstream", side_effect=fake_upstream):
            res = asyncio.run(prov.chat({"model": "dv-DeepSeek-V4.1-Flash-1017",
                                         "messages": [{"role": "user", "content": "hi"}]}))
        self.assertEqual(res["choices"][0]["message"]["content"], "可用")
        self.assertEqual(res["choices"][0]["finish_reason"], "stop")
        self.assertEqual(res["usage"]["total_tokens"], 11)

    def test_tool_call_stream_accumulates(self):
        prov = _providers()["deveco"]
        prov._models = DV.parse_model_config(SAMPLE_CATALOG)[0]
        frames = [
            {"choices": [{"delta": {"tool_calls": [
                {"index": 0, "id": "call_1", "type": "function",
                 "function": {"name": "get_weather", "arguments": ""}}]}}]},
            {"choices": [{"delta": {"tool_calls": [
                {"index": 0, "function": {"arguments": "{\"city\": \"北京\"}"}}]}}]},
            {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
        ]

        async def fake_upstream(payload, account):
            for f in frames:
                yield f

        with mock.patch.object(prov, "_iter_upstream", side_effect=fake_upstream):
            body = {"model": "dv-DeepSeek-V4.1-Flash-1017",
                    "messages": [{"role": "user", "content": "天气"}],
                    "tools": [{"type": "function",
                               "function": {"name": "get_weather",
                                            "parameters": {"type": "object"}}}]}
            chunks = asyncio.run(_collect(prov.stream(body)))
            res = asyncio.run(prov.chat(body))
        tc = [c for c in chunks if c.get("choices")
              and c["choices"][0]["delta"].get("tool_calls")]
        self.assertEqual([x["choices"][0]["delta"]["tool_calls"][0]["function"].get("arguments", "")
                          for x in tc], ["", "{\"city\": \"北京\"}"])
        self.assertEqual(chunks[-1]["choices"][0]["finish_reason"], "tool_calls")
        call = res["choices"][0]["message"]["tool_calls"][0]
        self.assertEqual(call["id"], "call_1")
        self.assertEqual(call["function"]["name"], "get_weather")
        self.assertIn("北京", call["function"]["arguments"])
        self.assertEqual(res["choices"][0]["finish_reason"], "tool_calls")


async def _collect(agen):
    out = []
    async for x in agen:
        out.append(x)
    return out


if __name__ == "__main__":
    unittest.main(verbosity=2)
