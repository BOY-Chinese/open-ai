# -*- coding: utf-8 -*-
"""测试: 忽略失效的环境变量代理 (2026-12-31 事故)

事故: 用户 Windows 用户环境变量里残留 HTTP_PROXY/HTTPS_PROXY/ALL_PROXY =
http://127.0.0.1:7897 (Clash 已退出、端口无监听)。urllib 与未显式指定
transport 的 httpx 会读这些变量 → 全部 WinError 10061:
  - 「账号管理」当前积分全显示 `—`
  - 「模型列表」积分消耗倍率不显示
  - 签到 / 采集 / 登录助手 token 接口全挂

修复: app_paths.ensure_direct_connect() 在进程入口清掉代理环境变量并设
NO_PROXY='*' (幂等)。本测试不联网, 只断言环境与标准库的判定结果。
"""
import os
import sys
import unittest
from unittest import mock

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

import app_paths  # noqa: E402

DEAD_PROXY = 'http://127.0.0.1:7897'
_PROXY_KEYS = ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY',
               'http_proxy', 'https_proxy', 'all_proxy')


class EnsureDirectConnectTest(unittest.TestCase):
    def _env(self):
        env = {k: v for k, v in os.environ.items()
               if k.upper() not in ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY',
                                    'NO_PROXY', 'OPENAI_USE_ENV_PROXY')}
        env['HTTP_PROXY'] = DEAD_PROXY
        env['HTTPS_PROXY'] = DEAD_PROXY
        env['ALL_PROXY'] = DEAD_PROXY
        env['NO_PROXY'] = 'localhost,127.0.0.1,::1'
        return env

    def test_clears_dead_proxy_and_sets_no_proxy_star(self):
        with mock.patch.dict(os.environ, self._env(), clear=True):
            changed = app_paths.ensure_direct_connect()
            self.assertTrue(changed)
            self.assertEqual(os.environ.get('NO_PROXY'), '*')
            for k in _PROXY_KEYS:
                self.assertNotIn(k, os.environ, k)

    def test_urllib_and_httpx_see_direct_connect(self):
        import urllib.request
        with mock.patch.dict(os.environ, self._env(), clear=True):
            app_paths.ensure_direct_connect()
            proxies = urllib.request.getproxies()
            self.assertNotIn('http', proxies)
            self.assertNotIn('https', proxies)
            self.assertTrue(urllib.request.proxy_bypass('api.trae.cn'))
            self.assertTrue(urllib.request.proxy_bypass('copilot.tencent.com'))
            try:
                from httpx._utils import get_environment_proxies
            except Exception:  # noqa: BLE001 — httpx 缺失不致命
                get_environment_proxies = None
            if get_environment_proxies is not None:
                self.assertEqual(get_environment_proxies(), {})

    def test_idempotent(self):
        with mock.patch.dict(os.environ, self._env(), clear=True):
            app_paths.ensure_direct_connect()
            before = dict(os.environ)
            app_paths.ensure_direct_connect()
            self.assertEqual(os.environ.get('NO_PROXY'), '*')
            self.assertEqual(before, dict(os.environ))

    def test_env_switch_can_keep_proxy(self):
        env = self._env()
        env['OPENAI_USE_ENV_PROXY'] = '1'
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertFalse(app_paths.ensure_direct_connect())
            self.assertEqual(os.environ.get('HTTP_PROXY'), DEAD_PROXY)


if __name__ == '__main__':
    unittest.main()
