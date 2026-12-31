# -*- coding: utf-8 -*-
"""网关「上游异常 → 认证错误(401)」判定的回归测试。

背景（2026-12-28 排障）：旧版用 `"401" in msg or "token" in msg.lower()` 判断鉴权失败，
但 Trae 的业务码是 **4011**（ABNORMAL_ACCOUNT_LIMIT），字符串里含 "401" → 被误判成 401，
网关于是回 `auth_error` + HTTP 401，DSH 界面显示「API 密钥无效」，把用户引向重登。
本测试锁住：业务码不算鉴权失败，真 401 才算。
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import main as gateway  # noqa: E402


class AuthErrorMappingTest(unittest.TestCase):
    def test_trae_business_codes_are_not_auth(self):
        """Trae 4011 / U002 / 1001 等业务码不得判成鉴权失败。"""
        cases = [
            'Trae agent-v3 HTTP 403: {"code":4011,"message":"access_rejected [U002]"}',
            'Trae API 403: {"code":4011,"message":"access_rejected [U001]"}',
            'Trae API 500: code=5900000',
            'Trae v5 未完成本轮（status=history_required）',
            'Trae v5 反复声明工具调用但未返回任何 tool_call（已重试 2 次），请重试本轮',
        ]
        for msg in cases:
            with self.subTest(msg=msg):
                self.assertFalse(gateway._looks_like_auth_error(msg))

    def test_real_auth_errors_are_auth(self):
        cases = [
            'HTTP 401 Unauthorized',
            'Trae API 401: {"code":1001,"message":"authentication failed"}',
            '{"code":1001,"message":"We are not able to authenticate you"}',
            'invalid token: abc123',
            'Unauthenticated',
        ]
        for msg in cases:
            with self.subTest(msg=msg):
                self.assertTrue(gateway._looks_like_auth_error(msg))

    def test_401_inside_longer_number_is_not_auth(self):
        """401 必须是独立数字，4011/1401/40101 里的 401 不算。"""
        for msg in ('code=4011', 'code=14010', 'id=9401'):
            with self.subTest(msg=msg):
                self.assertFalse(gateway._looks_like_auth_error(msg))

    def test_empty_and_none_are_not_auth(self):
        self.assertFalse(gateway._looks_like_auth_error(''))
        self.assertFalse(gateway._looks_like_auth_error(None))


if __name__ == '__main__':
    unittest.main()
