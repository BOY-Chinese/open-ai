# -*- coding: utf-8 -*-
"""
测试: Loomy 消耗「估算兜底」(余额下降量) 与聚合口径（2026-11-11）
================================================================
背景：上游 Loomy 积分台账会**整段停止写入再批量补**（实测 11-10 22:41 起冻结
19 小时，期间 chat 仍成功数百次）。台账冰冻期看板读不到消耗，但 `/points/balance`
的余额一直实时下降。于是用「余额下降量」做估算，写进独立平台 `loomy_est`，
聚合时按 (天, 平台) 与台账**取较大值**——绝不相加（两者覆盖同一段时间）。

钉住三件事：
  1. 估算折算：余额下降→累计消耗增加；余额上升(每日奖励)→只更新基线不产负数；
     首次观测只建基线（历史消耗无从得知，绝不瞎编）。
  2. 聚合折叠：est 与 ledger 按天取 max，平台折回 loomy；不许出现 loomy_est。
  3. 明细：某天已有台账明细时不再列估算行，避免重复计数。

不联网：余额请求、DB 全部用假对象/临时库。
运行: python -m unittest tests.test_loomy_balance_estimate -v
"""
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)
sys.path.insert(0, os.path.join(PROJECT_ROOT, "scripts"))

import credits_api as CA  # noqa: E402
import usage_collector as UC  # noqa: E402


class EstimateMathTest(unittest.TestCase):
    """估算折算（纯函数）。"""

    def test_first_observation_only_baselines(self):
        cum, delta = UC.loomy_estimate_used(None, 5000.0)
        self.assertEqual((cum, delta), (0.0, 0.0), "首次观测不得凭空造消耗")

    def test_balance_drop_counts_as_consumption(self):
        prev = {'remaining': 5000.0, 'cum': 0.0}
        cum, delta = UC.loomy_estimate_used(prev, 4800.0)
        self.assertEqual(delta, 200.0)
        self.assertEqual(cum, 200.0)

    def test_balance_rise_is_gain_not_negative_consumption(self):
        prev = {'remaining': 1800.0, 'cum': 200.0}
        cum, delta = UC.loomy_estimate_used(prev, 5200.0)   # 每日登录奖励到账
        self.assertEqual(delta, 0.0, "余额上升是「获取」，不许记成负消耗")
        self.assertEqual(cum, 200.0, "累计消耗保持单调不减")

    def test_cum_is_monotonic_across_cycles(self):
        prev = {'remaining': 5000.0, 'cum': 0.0}
        cum1, _ = UC.loomy_estimate_used(prev, 4000.0)      # 用掉 1000
        cum2, _ = UC.loomy_estimate_used({'remaining': 4000.0, 'cum': cum1}, 5000.0)
        cum3, d3 = UC.loomy_estimate_used({'remaining': 5000.0, 'cum': cum2}, 4600.0)
        self.assertEqual(cum1, 1000.0)
        self.assertEqual(cum2, cum1, "重置/奖励不改变累计")
        self.assertEqual(d3, 400.0)
        self.assertEqual(cum3, 1400.0)

    def test_unknown_remaining_keeps_state(self):
        prev = {'remaining': 100.0, 'cum': 50.0}
        cum, delta = UC.loomy_estimate_used(prev, None)
        self.assertEqual((cum, delta), (50.0, 0.0))


class FoldTest(unittest.TestCase):
    """聚合折叠：按天取较大值，绝不相加。"""

    def test_estimate_wins_when_ledger_is_frozen(self):
        rows = [
            {'day': '2026-11-11', 'platform': 'loomy', 'credits': 0.0, 'count': 0},
            {'day': '2026-11-11', 'platform': 'loomy_est', 'credits': 120.0, 'count': 2},
        ]
        out = CA._fold_estimate_daily(rows)
        self.assertEqual(len(out), 1, "同一天同一平台只应有一条")
        self.assertEqual(out[0]['platform'], 'loomy', "估算平台必须折回台账平台")
        self.assertEqual(out[0]['credits'], 120.0)

    def test_ledger_wins_when_bigger(self):
        rows = [
            {'day': '2026-11-10', 'platform': 'loomy', 'credits': 300.0, 'count': 9},
            {'day': '2026-11-10', 'platform': 'loomy_est', 'credits': 120.0, 'count': 2},
        ]
        out = CA._fold_estimate_daily(rows)
        self.assertEqual(out[0]['credits'], 300.0, "台账更全时以台账为准")
        self.assertEqual(out[0]['count'], 9)

    def test_never_sums_ledger_and_estimate(self):
        rows = [
            {'day': '2026-11-10', 'platform': 'loomy', 'credits': 300.0, 'count': 9},
            {'day': '2026-11-10', 'platform': 'loomy_est', 'credits': 120.0, 'count': 2},
        ]
        out = CA._fold_estimate_daily(rows)
        self.assertNotEqual(out[0]['credits'], 420.0, "绝不许把两者相加（会重复计数）")

    def test_other_channels_untouched(self):
        rows = [
            {'day': '2026-11-10', 'platform': 'workbuddy', 'credits': 7.5, 'count': 3},
            {'day': '2026-11-10', 'platform': 'loomy_est', 'credits': 5.0, 'count': 1},
        ]
        out = CA._fold_estimate_daily(rows)
        plats = {r['platform']: r['credits'] for r in out}
        self.assertEqual(plats['workbuddy'], 7.5, "别的通道不许被折算影响")
        self.assertEqual(plats['loomy'], 5.0)

    def test_no_estimate_platform_leaks(self):
        rows = [{'day': '2026-11-11', 'platform': 'loomy_est',
                 'credits': 33.0, 'count': 1}]
        out = CA._fold_estimate_daily(rows)
        self.assertEqual({r['platform'] for r in out}, {'loomy'})


class UsageDailyIntegrationTest(unittest.TestCase):
    """真库聚合：usage_daily / usage_summary / usage_rows 的口径一致性。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='loomyest-')
        self.db = os.path.join(self.tmp, 'usage_history.db')
        conn = sqlite3.connect(self.db)
        conn.execute('''CREATE TABLE usage (platform, uid, entry_id, ts, model,
            credits, cost_money, input_tok, output_tok, cache_tok, source,
            session_id, preview, extra, collected_at,
            PRIMARY KEY (platform, uid, entry_id))''')
        now = int(time.time())
        rows = [
            # 台账：昨天有，今天没有（冰冻）
            ('loomy', 'u1', 'led-1', now - 86400, 'DeepSeek', 40.0, 0, 0, 0, 0,
             'daily', '', '', '{}', now),
            # 估算：今天 100
            ('loomy_est', 'u1', f'quota-day-{time.strftime("%Y-%m-%d")}',
             now, '', 100.0, None, 0, 0, 0, 'quota-delta', None, None,
             json.dumps({'method': 'balance-delta'}), now),
        ]
        conn.executemany('INSERT INTO usage VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)', rows)
        conn.commit()
        conn.close()
        self._orig = CA.DB_PATH
        CA.DB_PATH = self.db

    def tearDown(self):
        CA.DB_PATH = self._orig

    def test_today_uses_estimate_while_ledger_frozen(self):
        today = time.strftime('%Y-%m-%d')
        rows = [r for r in CA.usage_summary(start=today, end=today)['by_platform']
                if r['platform'] == 'loomy']
        self.assertTrue(rows, "今天的 Loomy 必须有数据（靠估算兜底）")
        self.assertEqual(rows[0]['credits'], 100.0)
        # 汇总与明细口径一致：今天明细里应有「余额折算·估算」
        detail = CA.usage_rows(start=today, end=today)
        est = [r for r in detail if r.get('estimated')]
        self.assertEqual(len(est), 1)
        self.assertEqual(est[0]['platform'], 'loomy', "估算行对外要显示为 loomy")
        self.assertEqual(sum(r['credits'] for r in est), 100.0)

    def test_yesterday_keeps_ledger_number(self):
        y = time.strftime('%Y-%m-%d', time.localtime(time.time() - 86400))
        rows = [r for r in CA.usage_daily(start=y, end=y) if r['platform'] == 'loomy']
        self.assertEqual(rows[0]['credits'], 40.0)

    def test_no_loomy_est_platform_in_output(self):
        today = time.strftime('%Y-%m-%d')
        for r in CA.usage_daily():
            self.assertNotEqual(r['platform'], 'loomy_est')
        for r in CA.usage_rows(start=today, end=today):
            self.assertNotEqual(r['platform'], 'loomy_est')


class EstimateChannelIsolationTest(unittest.TestCase):
    """估算行必须只出现在 Loomy 通道（2026-11-14 事故回归）。

    事故：`usage_rows()` 的估算查询**不带平台过滤**，于是任何「当天没有台账
    流水」的通道（Trae / Qoder / WorkBuddy 国际…）都能拿到 Loomy 的
    「（余额折算·估算）」明细；反过来「只看 Loomy」时估算又整段消失、
    今日消耗显示 0。另有一处分模型统计把估算算了两次（by_model 之和 ≠ total）。
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='loomyest-iso-')
        self.db = os.path.join(self.tmp, 'usage_history.db')
        conn = sqlite3.connect(self.db)
        conn.execute('''CREATE TABLE usage (platform, uid, entry_id, ts, model,
            credits, cost_money, input_tok, output_tok, cache_tok, source,
            session_id, preview, extra, collected_at,
            PRIMARY KEY (platform, uid, entry_id))''')
        now = int(time.time())
        today = time.strftime('%Y-%m-%d')
        rows = [
            # 其它通道：当天有台账流水（Trae / Qoder 当天**没有**，用于验串通道）
            ('workbuddy', 'u2', 'wb-1', now, 'deepseek-v4.1-flash', 0.5,
             0, 0, 0, 0, 'WorkBuddy', '', '', '{}', now),
            # loomy 台账：昨天有、今天冻结
            ('loomy', 'u1', 'led-old', now - 86400, 'DeepSeek', 40.0,
             0, 0, 0, 0, 'daily', '', '', '{}', now),
            # loomy 估算：今天 100
            ('loomy_est', 'u1', f'quota-day-{today}', now, '', 100.0,
             0, 0, 0, 0, 'quota-delta', '', '', '{}', now),
        ]
        conn.executemany('INSERT INTO usage VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)', rows)
        conn.commit()
        conn.close()
        self._orig = CA.DB_PATH
        CA.DB_PATH = self.db
        self.today = today

    def tearDown(self):
        CA.DB_PATH = self._orig

    # ---- 核心回归：估算不许串到别的通道 ----

    def test_estimate_never_leaks_into_other_channels(self):
        for plat in ('###', 'qoder_cn', 'qoder_intl', 'workbuddy_intl'):
            with self.subTest(platform=plat):
                rows = CA.usage_rows(start=self.today, end=self.today, platform=plat)
                self.assertEqual(
                    [r for r in rows if r.get('estimated')], [],
                    f"{plat} 通道不该出现 Loomy 的估算明细")

    def test_workbuddy_keeps_only_its_own_rows(self):
        rows = CA.usage_rows(start=self.today, end=self.today, platform='workbuddy')
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['platform'], 'workbuddy')
        self.assertFalse(rows[0].get('estimated'))
        self.assertNotIn('估算', rows[0]['model'] or '')

    # ---- 镜像回归：只看 Loomy 时估算必须还在 ----

    def test_loomy_filter_keeps_estimate(self):
        rows = CA.usage_rows(start=self.today, end=self.today, platform='loomy')
        est = [r for r in rows if r.get('estimated')]
        self.assertEqual(len(est), 1, "只看 Loomy 时必须能看到估算明细")
        self.assertEqual(est[0]['platform'], 'loomy')
        self.assertEqual(sum(r['credits'] for r in est), 100.0)

        daily = [r for r in CA.usage_daily(start=self.today, end=self.today,
                                           platform='loomy')
                 if r['platform'] == 'loomy']
        self.assertTrue(daily, "只看 Loomy 时柱状图不能为空")
        self.assertEqual(daily[0]['credits'], 100.0)

        us = CA.usage_summary(start=self.today, end=self.today, platform='loomy')
        self.assertEqual(us['total'], 100.0, "只看 Loomy 时汇总不能是 0")
        self.assertEqual([r['platform'] for r in us['by_platform']], ['loomy'])

    # ---- 不重复计数 / 不暴露裸估算平台 ----

    def test_estimate_listed_once_without_platform_filter(self):
        rows = CA.usage_rows(start=self.today, end=self.today)
        est = [r for r in rows if r.get('estimated')]
        self.assertEqual(len(est), 1, "估算行只能出现一次（不得与台账行重复）")

    def test_summary_has_no_raw_estimate_platform(self):
        us = CA.usage_summary(start=self.today, end=self.today)
        plats = [r['platform'] for r in us['by_platform']]
        self.assertNotIn('loomy_est', plats, "by_platform 不该暴露裸估算平台")
        for r in us['by_platform']:
            if r['platform'] == 'loomy':
                self.assertEqual(r['platform_label'], 'Loomy')
        # by_model 之和必须等于 total（旧版把估算算了两遍：2752 vs 1469）
        self.assertAlmostEqual(
            round(sum(r['credits'] for r in us['by_model']), 4), us['total'], places=4)
        est_rows = [r for r in us['by_model'] if '估算' in (r['model'] or '')]
        self.assertEqual(len(est_rows), 1)
        self.assertEqual(est_rows[0]['platform'], 'loomy')

    # ---- 台账补回来当天应以台账为准（同天同平台取较大值，不叠加） ----

    def test_ledger_wins_when_both_exist_same_day(self):
        conn = sqlite3.connect(self.db)
        conn.execute("INSERT INTO usage VALUES ('loomy','u1','led-today',?,"
                     "'DeepSeek',150.0,0,0,0,0,'daily','','','{}',?)",
                     (int(time.time()), int(time.time())))
        conn.commit()
        conn.close()
        rows = CA.usage_rows(start=self.today, end=self.today, platform='loomy')
        est = [r for r in rows if r.get('estimated')]
        self.assertEqual(est, [], "同一天已有台账明细时不再列估算（避免重复计数）")
        us = CA.usage_summary(start=self.today, end=self.today, platform='loomy')
        self.assertEqual(us['total'], 150.0, "台账与估算取较大值，绝不相加")


if __name__ == '__main__':
    unittest.main()