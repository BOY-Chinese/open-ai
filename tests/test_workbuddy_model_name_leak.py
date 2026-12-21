# -*- coding: utf-8 -*-
"""
测试: workbuddy 模型名「本地展示前缀泄漏」与动态目录缓存（2026-11-02）
======================================================================
背景（事故实锤）：11-02 13:46:22 每日登录流程调 /v1/admin/reload-providers，
6 个 provider 实例全部重建；新实例 `_upstream_models` 与动态别名是空的，
而 reload 里**没有**跟着刷新模型，下次自动刷新要等 86400s。于是新实例只用
静态 MODEL_ALIASES 归一化，未登记的 `wb-deepseek-v4.1-flash` 把本地展示
前缀原样发给腾讯 → `HTTP 400 code=11102 service info not found`，15:26 起
master 撞报。

三项改动各钉一组：
  P2 `normalize_model_name` 兜底剥本地展示前缀（但保留上游真名 `wb-lite`）
  P3 动态目录落盘缓存：实例一出生就恢复目录/别名；按通道分键；坏文件不炸
  P1 reload 后异步补刷（结构级：任务集存在 + 源码确实排了任务）

不联网：缓存走临时目录，provider 构造不发请求。
运行: python -m unittest tests.test_workbuddy_model_name_leak -v
"""
import json
import os
import sys
import tempfile
import time
import unittest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)
sys.path.insert(0, os.path.join(PROJECT_ROOT, "scripts"))

import main as MAIN  # noqa: E402
from providers import workbuddy as WB  # noqa: E402
from providers.workbuddy import (  # noqa: E402
    MODEL_ALIASES, WorkBuddyProvider, normalize_model_name,
)
from providers.workbuddy_intl import WorkBuddyIntlProvider  # noqa: E402

DEFAULT = "deepseek-v4-flash"


class _FakeAP:
    """替身 app_paths：只提供 DATA_DIR，把缓存指到临时目录。"""

    def __init__(self, data_dir: str):
        self.DATA_DIR = data_dir


class _CacheDirMixin:
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="wbcache-")
        self.data_dir = os.path.join(self.tmp, "data")
        os.makedirs(self.data_dir, exist_ok=True)
        self._orig_ap = WB._ap
        WB._ap = _FakeAP(self.data_dir)

    def tearDown(self):
        WB._ap = self._orig_ap


# ---------------------------------------------------------------- P2
class NormalizeLeakTest(unittest.TestCase):
    """P2: 别名缺失时不得把 `wb-` 展示前缀发给上游。"""

    def test_unregistered_wb_name_strips_prefix_instead_of_leaking(self):
        # 静态表里没有 v4.1-flash —— 旧实现会原样返回带前缀的名字（→ 11102）
        self.assertNotIn("wb-deepseek-v4.1-flash", MODEL_ALIASES)
        self.assertEqual(normalize_model_name("wb-deepseek-v4.1-flash", DEFAULT),
                         "deepseek-v4.1-flash")

    def test_unregistered_wb_minimax_strips_prefix(self):
        self.assertEqual(normalize_model_name("wb-minimax-m3.1-flash", DEFAULT),
                         "minimax-m3.1-flash")

    def test_registered_name_uses_table_mapping(self):
        # 表里有 → 用映射值（不是简单剥前缀）
        self.assertEqual(normalize_model_name("wb-deepseek-v4-flash", DEFAULT),
                         "deepseek-v4-flash")
        self.assertEqual(normalize_model_name("wb-glm-5.3-flash", DEFAULT),
                         "glm-5.3-flash")

    def test_dynamic_alias_wins_over_fallback(self):
        table = dict(MODEL_ALIASES)
        table["wb-some-new-model"] = "some-new-model"
        self.assertEqual(normalize_model_name("wb-some-new-model", DEFAULT, table),
                         "some-new-model")

    def test_upstream_real_name_keeps_wb_prefix(self):
        # ★ 上游 /v3/config 60 个模型里真有个 `wb-lite`，无脑剥会改坏成 `lite`
        self.assertEqual(normalize_model_name("wb-lite", DEFAULT), "wb-lite")
        # 就算它还没进表也一样保留
        self.assertEqual(normalize_model_name("wb-lite", DEFAULT, {}), "wb-lite")

    def test_non_wb_names_untouched(self):
        self.assertEqual(normalize_model_name("deepseek-v4.1-flash", DEFAULT),
                         "deepseek-v4.1-flash")
        self.assertEqual(normalize_model_name("tr-whatever", DEFAULT), "tr-whatever")
        self.assertEqual(normalize_model_name("", DEFAULT), DEFAULT)
        self.assertEqual(normalize_model_name(None, DEFAULT), DEFAULT)

    def test_workbuddy_prefix_still_stripped(self):
        self.assertEqual(normalize_model_name("workbuddy-deepseek-v4-flash", DEFAULT),
                         "deepseek-v4-flash")


# ---------------------------------------------------------------- P3
class UpstreamCacheTest(_CacheDirMixin, unittest.TestCase):
    """P3: 动态目录落盘 → 新实例出生即恢复。"""

    def test_save_then_load_roundtrip(self):
        models = ["deepseek-v4.1-flash", "minimax-m3.1-flash"]
        self.assertTrue(WB._save_upstream_cache("workbuddy", models, 123.0))
        got, ts = WB._load_upstream_cache("workbuddy")
        self.assertEqual(got, models)
        self.assertEqual(ts, 123.0)

    def test_no_tmp_file_left_behind(self):
        WB._save_upstream_cache("workbuddy", ["a"], 1.0)
        leftovers = [f for f in os.listdir(self.data_dir) if f.endswith(".tmp")]
        self.assertEqual(leftovers, [], "原子替换后不应残留 .tmp")

    def test_channels_are_isolated(self):
        WB._save_upstream_cache("workbuddy", ["cn-model"], 1.0)
        WB._save_upstream_cache("workbuddy_intl", ["intl-model"], 2.0)
        self.assertEqual(WB._load_upstream_cache("workbuddy")[0], ["cn-model"])
        self.assertEqual(WB._load_upstream_cache("workbuddy_intl")[0], ["intl-model"])
        # 写入第二个通道不得抹掉第一个
        self.assertIn("cn-model", WB._load_upstream_cache("workbuddy")[0])

    def test_missing_file_is_empty_not_error(self):
        self.assertEqual(WB._load_upstream_cache("nope"), ([], 0.0))

    def test_corrupt_file_does_not_raise(self):
        with open(WB._upstream_cache_path(), "w", encoding="utf-8") as f:
            f.write("{ this is not json")
        self.assertEqual(WB._load_upstream_cache("workbuddy"), ([], 0.0))

    def test_provider_born_with_cache_knows_model(self):
        """★ 事故核心：reload 出来的新实例必须一出生就能正确归一化。"""
        models = ["deepseek-v4.1-flash", "minimax-m3.1-flash"]
        WB._save_upstream_cache("workbuddy", models, time.time() - 60)
        prov = WorkBuddyProvider({"_cfg_key": "workbuddy", "accounts": []})
        self.assertEqual(sorted(prov._upstream_models), sorted(models))
        self.assertEqual(prov.normalize_model("wb-deepseek-v4.1-flash"),
                         "deepseek-v4.1-flash")
        self.assertEqual(prov.normalize_model("wb-minimax-m3.1-flash"),
                         "minimax-m3.1-flash")
        # 目录也含这些名字（对外列表不再缩水）
        ids = {m["id"] for m in prov.list_models()}
        self.assertIn("wb-deepseek-v4.1-flash", ids)

    def test_without_cache_still_safe(self):
        """没缓存（首次部署）也不能泄漏前缀 —— P2 兜底。"""
        prov = WorkBuddyProvider({"_cfg_key": "workbuddy", "accounts": []})
        self.assertEqual(prov.normalize_model("wb-deepseek-v4.1-flash"),
                         "deepseek-v4.1-flash")

    def test_intl_restores_cached_models_after_rebuild(self):
        """intl 重建 aliases 会冲掉基类恢复的键 —— P3 补回。"""
        WB._save_upstream_cache("workbuddy_intl", ["deepseek-v4.1-flash"], time.time())
        prov = WorkBuddyIntlProvider({"_cfg_key": "workbuddy_intl", "accounts": []})
        self.assertEqual(prov.normalize_model("wbie-deepseek-v4.1-flash"),
                         "deepseek-v4.1-flash")
        ids = {m["id"] for m in prov.list_models()}
        self.assertIn("wbie-deepseek-v4.1-flash", ids)


# ---------------------------------------------------------------- P1
class ReloadTriggersRefreshTest(unittest.TestCase):
    """P1: reload-providers 之后必须异步补刷模型目录（结构级验证）。"""

    def test_task_set_exists(self):
        self.assertIsInstance(MAIN._RELOAD_REFRESH_TASKS, set)

    def test_reload_schedules_dynamic_refresh(self):
        import inspect
        src = inspect.getsource(MAIN.reload_providers)
        self.assertIn("create_task", src)
        self.assertIn("_refresh_dynamic_models", src)
        # 必须是异步排任务，不能串行 await（否则登录跟随被拖数十秒）
        self.assertNotIn("await _refresh_dynamic_models", src)


if __name__ == "__main__":
    unittest.main()