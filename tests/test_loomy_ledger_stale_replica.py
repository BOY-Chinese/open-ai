# -*- coding: utf-8 -*-
"""
测试: Loomy 台账「大页读到旧快照」导致看板当日消耗恒为 0（2026-11-10）
=====================================================================
事故现象：看板 Loomy 通道当日消耗一直是 0，而同期上游 chat 仍有 1000+ 次调用；
采集器日志每轮都是 `loomy: 抓到 2544 条, 新增 0 条`。

根因（实测，非猜测）：上游 `/api/v1/points/records` 按 **pageSize** 落到不同
缓存副本，大页是过期快照。同一账号、同样 pageNo=1，只改 pageSize：

    pageSize=5   → total=7946 最新 11-10 22:22（实时）
    pageSize=10  → total=7947 最新 11-10 22:25（实时）
    pageSize=20  → total=7809 最新 11-10 12:17（滞后）
    pageSize=50  → total=7947 最新 11-10 22:25（实时）
    pageSize=100 → total=7754 最新 11-09 19:41（旧快照，滞后约一天）

采集器原固定 `pageSize=100` → 每轮都读同一份旧快照 → 新增恒 0。

修法：默认小页（50）＋「新鲜度自检 + 多档合并」（按 ledgerId 去重）。

不联网：`_points_request` 全部替换成假实现。
运行: python -m unittest tests.test_loomy_ledger_stale_replica -v
"""
import json
import os
import sys
import time
import unittest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)
sys.path.insert(0, os.path.join(PROJECT_ROOT, "scripts"))

import loomy_client as LC  # noqa: E402

NOW = int(time.time())
STALE_TS = NOW - 27 * 3600      # 旧快照：一天多以前
LIVE_TS = NOW - 60              # 实时


def _item(lid, ts, pts=20):
    return {"ledgerId": lid, "createdAt": ts, "pointsActual": pts,
            "direction": "debit", "modelName": "DeepSeek-V4.1-Flash",
            "consumeSource": "daily", "description": "模型调用扣分"}


class FakeReplica:
    """按 pageSize 模拟上游不同副本：大页=旧快照，小页=实时。"""

    def __init__(self):
        self.calls = []

    def __call__(self, method, path, token, query=None, body=None):
        size = int((query or {}).get("pageSize") or 20)
        page = int((query or {}).get("pageNo") or 1)
        self.calls.append(size)
        if size >= 100:                      # 旧快照副本
            items = [_item(f"old-{i}", STALE_TS - i * 60) for i in range(3)]
            total = 3
        else:                                # 实时副本
            items = [_item(f"live-{i}", LIVE_TS - i * 60) for i in range(3)]
            total = 3
        if page > 1:                         # 只有一页，翻页即空
            items, total = [], total
        return 200, json.dumps({"code": "000000", "desc": "成功",
                                "data": {"list": items, "total": total,
                                         "balance": 0, "dailyBalance": 1000}})


class PointsLedgerFreshnessTest(unittest.TestCase):
    def setUp(self):
        self.orig = LC._points_request

    def tearDown(self):
        LC._points_request = self.orig

    def test_stale_replica_is_detected_and_replaced_by_live(self):
        """★ 核心：大页旧快照 → 自检发现陈旧 → 换小页补到实时数据。"""
        LC._points_request = FakeReplica()
        items, err = LC.points_ledger("tok", page_size=100, max_pages=5)
        self.assertIsNone(err)
        ids = {it["ledgerId"] for it in items}
        self.assertTrue(any(i.startswith("live-") for i in ids),
                        "必须并入了实时副本的条目")
        newest = LC._ledger_newest(items)
        self.assertGreater(newest, NOW - 3600, "最新一条应接近现在")

    def test_small_page_probes_always_run(self):
        """★ 副本滞后不固定，所以小页探测必须**每轮都做**（不能只靠陈旧阈值）。"""
        fake = FakeReplica()
        LC._points_request = fake
        items, err = LC.points_ledger("tok", page_size=50, max_pages=5)
        self.assertIsNone(err)
        for probe in LC.LOOMY_LEDGER_PROBE_PAGES:
            self.assertIn(probe, fake.calls, f"应有 pageSize={probe} 的采样")
        self.assertEqual(LC._ledger_newest(items), LIVE_TS)
        ids = [it["ledgerId"] for it in items]
        self.assertEqual(len(ids), len(set(ids)), "合并不许产生重复条目")

    def test_merge_dedups_by_ledger_id(self):
        a = [_item("x", LIVE_TS), _item("y", LIVE_TS - 10)]
        b = [_item("x", LIVE_TS), _item("z", LIVE_TS - 20)]
        merged = LC._merge_ledger(a, b)
        self.assertEqual([it["ledgerId"] for it in merged], ["x", "y", "z"])
        self.assertEqual(LC._ledger_newest(merged), LIVE_TS)

    def test_default_page_size_is_small(self):
        """默认页大小必须是实测为实时的那档（50），不是 100。"""
        self.assertEqual(LC.LOOMY_LEDGER_PAGE_SIZE, 50)
        import inspect
        sig = inspect.signature(LC.points_ledger)
        self.assertEqual(sig.parameters["page_size"].default, 50)
        sig2 = inspect.signature(LC.ledger_all_accounts)
        self.assertEqual(sig2.parameters["page_size"].default, 50)

    def test_total_is_not_trusted_for_paging(self):
        """★ 副本的 total 互相打架(甚至报 10)，翻页不能靠它提前结束。"""
        class SmallTotalReplica(FakeReplica):
            def __call__(self, method, path, token, query=None, body=None):
                size = int((query or {}).get("pageSize") or 20)
                page = int((query or {}).get("pageNo") or 1)
                self.calls.append((size, page))
                if size == 50 and page <= 2:
                    # 第 1 页故意报一个很小的 total，但第 2 页仍有数据
                    return 200, json.dumps({"code": "000000", "data": {
                        "list": [_item(f"p{page}-{i}", LIVE_TS - i * 60)
                                 for i in range(3)], "total": 3}})
                return 200, json.dumps({"code": "000000", "data": {
                    "list": [], "total": 3}})
        fake = SmallTotalReplica()
        LC._points_request = fake
        items, err = LC.points_ledger("tok", page_size=50, max_pages=5)
        self.assertIsNone(err)
        pages = [c[1] for c in fake.calls if c[0] == 50]
        self.assertIn(2, pages, "total 小也要继续翻到第 2 页")
        ids = {it["ledgerId"] for it in items}
        self.assertTrue(any(i.startswith("p2-") for i in ids), "第 2 页条目必须被抓到")

    def test_missing_token_still_errors(self):
        items, err = LC.points_ledger("")
        self.assertEqual(items, [])
        self.assertIn("凭据", err)


if __name__ == "__main__":
    unittest.main()