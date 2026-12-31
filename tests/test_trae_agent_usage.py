# -*- coding: utf-8 -*-
"""
测试: agent-v3 逐轮结算 spool → usage_history.db 入库
================================================================
背景: 上游 query_user_usage_group_by_session 流水不含 create_agent_task 轮次,
积分看板因此看不到 trae 消耗; Node 后端改为每轮结束后回查
get_session_usage(session_id) 并追加到 data/trae_agent_usage.jsonl,
本测试保证采集器能按游标增量、幂等、跳过坏行地入库。
运行: python -m unittest tests.test_trae_agent_usage -v
"""
import json
import os
import sqlite3
import sys
import tempfile
import unittest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(PROJECT_ROOT, 'scripts'))

import usage_collector as U  # noqa: E402


class TraeAgentUsageSpoolTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.spool = os.path.join(self.tmp.name, 'trae_agent_usage.jsonl')
        self.offset = self.spool + '.offset'
        self._old_spool, self._old_offset = U.TRAE_AGENT_USAGE_SPOOL, U.TRAE_AGENT_USAGE_OFFSET
        U.TRAE_AGENT_USAGE_SPOOL = self.spool
        U.TRAE_AGENT_USAGE_OFFSET = self.offset
        self.conn = sqlite3.connect(':memory:')
        U.db_init(self.conn)

    def tearDown(self):
        U.TRAE_AGENT_USAGE_SPOOL, U.TRAE_AGENT_USAGE_OFFSET = self._old_spool, self._old_offset
        self.conn.close()
        self.tmp.cleanup()

    def _append(self, *recs):
        with open(self.spool, 'a', encoding='utf-8') as f:
            for r in recs:
                f.write(json.dumps(r, ensure_ascii=False) + '\n')

    def _rec(self, sid, credits=0.5, **kw):
        base = {
            'v': 1, 'uid': '3563934691888170', 'session_id': sid,
            'conversation_id': 'conv-' + sid, 'model': 'DeepSeek-V4.1-Flash-1214',
            'ts': 1798280000, 'credits': credits,
            'credits_by_source': {'trae': str(credits)},
            'input_token': 10, 'output_token': 2,
            'cache_read_token': 3, 'cache_write_token': 1, 'preview': 'hi',
        }
        base.update(kw)
        return base

    def test_ingest_and_dedup_by_session_id(self):
        self._append(self._rec('s1'), self._rec('s2', credits=0.8))
        msg = U.collect_trae_agent_spool(self.conn, 1798280100)
        self.assertIn('收到 2 条, 新增 2 条', msg)
        rows = self.conn.execute(
            'SELECT platform, uid, entry_id, credits, source, cache_tok '
            'FROM usage ORDER BY entry_id').fetchall()
        self.assertEqual(rows, [
            ('trae', '3563934691888170', 's1', 0.5, 'agent-v3', 4),
            ('trae', '3563934691888170', 's2', 0.8, 'agent-v3', 4),
        ])
        # 游标已前进: 再跑一轮不重复消费、不重复入库。
        self.assertIn('无新记录', U.collect_trae_agent_spool(self.conn, 1798280200))
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM usage').fetchone()[0], 2)
        # 追加一条新的，只消费新的那条。
        self._append(self._rec('s3', credits=0.1))
        self.assertIn('收到 1 条, 新增 1 条', U.collect_trae_agent_spool(self.conn, 1798280300))
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM usage').fetchone()[0], 3)

    def test_partial_line_and_bad_json_are_skipped(self):
        self._append(self._rec('s1'))
        with open(self.spool, 'a', encoding='utf-8') as f:
            f.write('{"uid":"3563934691888170","session_id":"partial"')  # 无换行: 半行
        self.assertIn('收到 1 条, 新增 1 条', U.collect_trae_agent_spool(self.conn, 1798280100))
        # 补全半行 + 一条坏 JSON，应跳过坏行且完整行入账。
        with open(self.spool, 'a', encoding='utf-8') as f:
            f.write(',"credits":0.2,"ts":1798280000,"model":"m"}\n')
            f.write('not-json\n')
        msg = U.collect_trae_agent_spool(self.conn, 1798280200)
        self.assertIn('收到 1 条, 新增 1 条', msg)
        self.assertIn('跳过 1 行', msg)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM usage').fetchone()[0], 2)

    def test_truncated_file_restarts_from_zero(self):
        self._append(self._rec('s1'))
        U.collect_trae_agent_spool(self.conn, 1798280100)
        # 模拟 spool 被轮转/截断后重新写入：旧游标大于文件长度 → 游标归零。
        with open(self.spool, 'w', encoding='utf-8') as f:
            f.write(json.dumps(self._rec('s2'), ensure_ascii=False) + '\n')
        msg = U.collect_trae_agent_spool(self.conn, 1798280200)
        self.assertIn('收到 1 条, 新增 1 条', msg)
        self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM usage').fetchone()[0], 2)

    def test_no_spool_file_is_quiet(self):
        self.assertIn('无待入库记录', U.collect_trae_agent_spool(self.conn, 1798280100))


if __name__ == '__main__':
    unittest.main()
