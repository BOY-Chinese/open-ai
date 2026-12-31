#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
积分流水只读查询 API —— 给前端的接口层
======================================
前端 (GUI / Web / 任何消费方) **只 import 本模块, 不要自己写 SQL 碰
data/usage_history.db**。表结构与平台枚举都在这里收口, 以后新增平台
(例如 WorkBuddy 系再加区域) 前端零改动。

设计约定 (改前端时按这个契约来)
--------------------------------
* 所有函数返回 **纯 dict / list / 基本类型**, 可直接 `json.dumps` 给前端。
* 平台用稳定 key, 不要硬编码中文:
      'trae' / 'workbuddy' / 'workbuddy_intl'
  中文展示名一律走 `platforms()` 拿 (带 label)。
* 日期: 入参用 `'YYYY-MM-DD'` 本地日期 (**闭区间**), 也接受 unix 秒;
  出参同时给 `day`(`'YYYY-MM-DD'`) 与 `ts`(unix 秒), 前端按需取。
* 时区: 统一用本机本地时区 (与采集器一致)。
* 本模块**只读**, 写入由 `scripts/usage_collector.py` 每 5 分钟完成。
* 库不存在 / 表为空时返回空结果而不是抛异常, 前端不用做存在性判断。
* **但「库存在却读不到」必须抛 `CreditsReadError`, 绝不能也返回空** ——
  空结果是「今天真没数据」的合法语义, 拿它表示读失败会让前端把故障渲染成
  「零消耗 / 全员未签到」(2026-10-19 事故)。要一次性探活用 `probe()`。

快速上手
--------
    import credits_api as api

    api.platforms()                                  # 平台枚举 + 中文名
    api.overview(days=7)                             # 仪表盘一次拿全 ★推荐
    api.usage_rows('2026-09-01', '2026-09-11')        # 逐笔流水
    api.usage_daily('2026-09-01', '2026-09-11')       # 按天×平台 (画柱状图)
    api.gains_summary('2026-09-01', '2026-09-11')     # 获取积分合计
    api.accounts()                                    # 平台 → 账号列表(带名称)

命令行自检 (同时是 JSON 契约的示例输出)
---------------------------------------
    python scripts/credits_api.py --days 7 --json          # 完整仪表盘
    python scripts/credits_api.py --days 7                 # 人读摘要
    python scripts/credits_api.py --days 7 --json --platform workbuddy_intl
"""
import argparse
import json
import os
import sqlite3
import sys
import time
try:
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    sys.stderr.reconfigure(encoding='utf-8', errors='replace')
except Exception:
    pass

# ---- 只读连接的忙等待重试参数 (见 _connect 的说明) ----
_CONNECT_TRIES = 4      # 采集器已改短事务; 这里只兜住仍在写库的瞬间
_CONNECT_BACKOFF = 0.25  # 秒; 递增退让 0.25/0.5/0.75, 总等待 < 2 秒


def _log_warn(msg):
    """把告警写进网关日志 (打包态); 源码态无 logger 时退回 stderr。

    ★ 为什么要显式记一笔: 旧版 _connect/_rows 失败时**完全静默** —— 库被锁
      导致读失败, 前端却收到「零消耗 / 全员未签到」这种合法形状的空结果,
      排查时日志里一个字都没有。现在读失败必须留下痕迹。
    """
    try:
        import logging
        logging.getLogger('openapi.credits_api').warning(msg)
    except Exception:
        pass
    try:
        sys.stderr.write(msg + '\n')
    except Exception:
        pass

# ★ 路径必须钉死在安装根: 打包态 (PyInstaller onefile) 里 __file__ 是相对路径,
#   abspath() 会跟着进程 CWD 走 —— VM 实测踩过: 网关 CWD 在 %TEMP% 时, data/ 被
#   解析到 %TEMP%\data\, 重装后仍把陈旧流水库当现役库读 (2026-09-14 事故)。
try:
    import app_paths as _ap  # 打包态/由网关导入: 安装根唯一定义处
    OPENAI_CFG = _ap.CONFIG_PATH
    DB_PATH = os.path.join(_ap.DATA_DIR, 'usage_history.db')
except Exception:  # 源码态单独运行 (python scripts/credits_api.py): __file__ 是绝对路径, 安全
    BASE = os.path.dirname(os.path.abspath(__file__))
    OPENAI_CFG = os.path.join(BASE, '..', 'config.json')
    DB_PATH = os.path.join(BASE, '..', 'data', 'usage_history.db')

# 平台枚举: 前端用它渲染下拉/图例/表头, 不要自己写死中文。
#   key      —— 稳定标识, 与 usage.platform / gain.platform 一致
#   label    —— 中文展示名
#   short    —— 短标签 (窄列/图表用)
#   provider —— config.json providers 下的配置段名
#   color    —— 建议配色 (图表图例), 前端可覆盖
PLATFORMS = (
    {'key': 'trae', 'label': 'TRAE', 'short': 'TRAE',
     'provider': 'trae', 'color': '#e05555'},
    {'key': 'workbuddy', 'label': 'WorkBuddy', 'short': 'WB',
     'provider': 'workbuddy', 'color': '#4a7fe0'},
    {'key': 'workbuddy_intl', 'label': 'WorkBuddy 国际', 'short': 'WB国际',
     'provider': 'workbuddy_intl', 'color': '#2fa87a'},
    {'key': 'loomy', 'label': 'Loomy', 'short': 'Loomy',
     'provider': 'loomy', 'color': '#A78BFA'},
    # 2026-10 新增三通道：签到入账由 scripts/signin_all.py --new-only 写入 gain 表
    # （Qoder 走 sash/campaign 接口，CodeArts 走华为云 ops/delivery 活动平台）。
    # color 取前端 --channel-* 同一套色相，保证看板图例与账号页圆点一致。
    {'key': 'qoder_cn', 'label': 'Qoder CN', 'short': 'Qoder CN',
     'provider': 'qoder_cn', 'color': '#0E9CE0'},
    {'key': 'qoder_intl', 'label': 'Qoder', 'short': 'Qoder',
     'provider': 'qoder_intl', 'color': '#16336E'},
    {'key': 'codearts', 'label': 'CodeArts', 'short': 'CodeArts',
     'provider': 'codearts', 'color': '#C81E28'},
    # 2026-12 新增 DevEco Code（华为 CodeGenie）：无签到/无积分，用量由
    # usage_collector 按每日 token 共享池的「累计已用」差值入账（platform=deveco）。
    {'key': 'deveco', 'label': 'DevEco', 'short': 'DevEco',
     'provider': 'deveco', 'color': '#0D9488'},
    # 2026-12 新增 JoyCode（京东）：套餐积分，无签到；用量由 usage_collector
    # 按 get_newpoint_ide 的累计 used 差值入账（platform=joycode）。
    {'key': 'joycode', 'label': 'JoyCode', 'short': 'JoyCode',
     'provider': 'joycode', 'color': '#F472B6'},
)
PLATFORM_KEYS = tuple(p['key'] for p in PLATFORMS)
_BY_KEY = {p['key']: p for p in PLATFORMS}

# DevEco Code 的额度以 token 计，展示口径统一折成积分：
#   **500 积分 = 5 亿 tokens**，即 1 积分 = 1,000,000 tokens。
# 采集器往 usage 表写的是原始 token 数（quota 快照差值），这样快照与重置
# 基线不受展示换算影响；所有聚合/流水输出在这里换算成积分，前端无需感知。
DEVECO_TOKENS_PER_CREDIT = 1_000_000.0


def _display_credits(platform, raw):
    """把流水库里的原始 credits 换算成展示积分（仅 DevEco 需要）。"""
    try:
        value = float(raw or 0)
    except (TypeError, ValueError):
        value = 0.0
    if platform == 'deveco':
        return round(value / DEVECO_TOKENS_PER_CREDIT, 4)
    return value

# ---- 消耗「估算兜底」(2026-11-11) --------------------------------------
# 上游 Loomy 台账会整段停写再批量补（实测冻结 19 小时），期间看板拿不到消耗。
# 采集器用「余额下降量」写出一套估算行，platform 记为 loomy_est，与台账
# (platform=loomy) **并存但独立**。这里负责把估算并回原平台：
#   ★ 口径：同一 (天, 平台) 取**较大值**，绝不相加 —— 两者覆盖同一段时间，
#     相加会重复计数；台账补上来后通常更大，自然接管。
ESTIMATE_PLATFORMS = {'loomy_est': 'loomy'}


def _eff_platform(platform):
    """估算平台折回它代表的台账平台。"""
    return ESTIMATE_PLATFORMS.get(platform, platform)


def _est_platforms_for(platform):
    """平台过滤时，哪些**估算平台**属于它（platform=None → 全部估算平台）。

    ★ 2026-11-14 修「估算串通道」：按通道查流水时，过滤条件必须同时覆盖
      该通道的台账平台与它的估算平台。旧实现两条查询各写一遍条件 ——
      台账那条带 `platform = ?`，估算那条**根本不带过滤**，于是：
        ① 任何通道（Trae / Qoder / …）都能拿到 Loomy 的「余额折算·估算」明细；
        ② 反过来「只看 Loomy」时估算又整段消失（今日消耗显示 0）。
    """
    return [raw for raw, eff in ESTIMATE_PLATFORMS.items()
            if platform is None or eff == platform]


def _raw_platforms_for(platform):
    """平台过滤要匹配的**原始 platform 值**（台账 + 本平台的估算平台）。"""
    return [platform] + _est_platforms_for(platform)


def _fold_estimate_daily(rows):
    """把估算日聚合行并进台账平台，按 (天,平台) 取较大值。

    rows: [{day, platform, credits, count}]；返回同样形状（platform 已折回）。
    """
    acc = {}
    for r in rows:
        eff = _eff_platform(r['platform'])
        key = (r['day'], eff)
        credits = float(r['credits'] or 0)
        count = int(r['count'] or 0)
        cur = acc.get(key)
        if cur is None:
            acc[key] = {'day': r['day'], 'platform': eff,
                        'credits': credits, 'count': count}
        elif credits > cur['credits']:
            acc[key]['credits'] = credits
            acc[key]['count'] = count
    order = {k: i for i, k in enumerate(PLATFORM_KEYS)}
    out = [{'day': k[0], 'platform': k[1],
            'platform_label': platform_label(k[1]),
            'credits': round(v['credits'], 4), 'count': v['count']}
           for k, v in acc.items()]
    out.sort(key=lambda r: (r['day'], order.get(_eff_platform(r['platform']), 99)))
    return out


# ==================== 基础工具 ====================

def platform_label(key):
    """平台 key → 中文展示名 (未知 key 原样返回)。"""
    return (_BY_KEY.get(key) or {}).get('label') or key


def parse_day(value):
    """'YYYY-MM-DD' 或 unix 秒 → unix 秒 (当天 00:00:00, 本地时区)。"""
    if isinstance(value, (int, float)):
        return int(value)
    s = str(value).strip()
    if s.isdigit():
        return int(s)
    return int(time.mktime(time.strptime(s[:10], '%Y-%m-%d')))


def day_str(ts):
    """unix 秒 → 'YYYY-MM-DD' (本地时区)。"""
    return time.strftime('%Y-%m-%d', time.localtime(int(ts)))


def _range(start, end):
    """(start, end) 本地日期/秒 → 闭区间 (t0, t1) unix 秒。"""
    t0 = parse_day(start)
    t1 = parse_day(end) + 86399
    return (t0, t1) if t0 <= t1 else (t1 - 86399, t0 + 86399)


def _default_range(days=7):
    """最近 N 天 (含今天) 的 (start_day, end_day)。"""
    end = time.time()
    return day_str(end - (days - 1) * 86400), day_str(end)


class CreditsReadError(RuntimeError):
    """流水库**存在但读不到** (被写事务锁住 / IO 故障)。

    与「库不存在」「表为空」严格区分:
      * 库不存在 / 无记录 → 返回空结果, 这是**合法业务语义** (今天真没数据);
      * 库在、但读失败 → 抛本异常, 由 admin_api 转成前端可见的错误态。
    2026-10-19 修「看板看不到消耗 / 除 Loomy 外全显示未签到」时引入 ——
    旧版把两者都表示成空列表, 前端于是把「读失败」渲染成了
    「今天零消耗」「所有账号都没签到」这种看起来完全正常的错误结论。
    """


def _connect():
    """打开只读连接。

    库文件不存在 → 返回 None (调用方按空结果处理)。
    库文件存在但连不上 (被锁) → 抛 CreditsReadError。
    """
    if not os.path.isfile(DB_PATH):
        return None
    last = None
    for attempt in range(_CONNECT_TRIES):
        conn = None
        try:
            conn = sqlite3.connect(f'file:{DB_PATH}?mode=ro', uri=True, timeout=5)
            conn.row_factory = sqlite3.Row
            # 立刻做一次真实读, 把「连上了但库被锁」这种延迟报错提前暴露出来
            # (sqlite3.connect 本身不碰文件, 不探测的话错误会推迟到第一条 SQL)
            conn.execute('SELECT 1 FROM sqlite_master LIMIT 1').fetchone()
            return conn
        except sqlite3.Error as e:
            last = e
            try:
                if conn is not None:
                    conn.close()
            except Exception:
                pass
            if attempt < _CONNECT_TRIES - 1:
                time.sleep(_CONNECT_BACKOFF * (attempt + 1))
    _log_warn(f'credits_api: 只读连接失败 (重试 {_CONNECT_TRIES} 次): {last}')
    raise CreditsReadError(f'流水库读取失败: {last}')


def _rows(conn, sql, args=()):
    """执行查询返回行列表; 出错时**记日志并抛出** (不再静默吞成空列表)。

    ★ 旧版这里是 `except sqlite3.Error: return []` —— 正是「除 Loomy 外全部
      显示未签到」的放大器: gain 表读失败 → 返回空 → 调用方认为「今天没有
      任何签到凭证」→ 前端把所有非 Loomy 账号渲染成「未签到」。
      空列表是**合法业务语义**(真的没签到), 不能拿来表示「读失败」。
      现在把错误交给上层: 由 admin_api 转成明确的错误态, 前端渲染「—」。
    """
    try:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]
    except sqlite3.Error as e:
        _log_warn(f'credits_api: 查询失败 ({type(e).__name__}: {e}) sql={sql[:120]}')
        raise


# ==================== 元信息 ====================

def platforms():
    """平台枚举 (前端渲染下拉/图例用)。返回 [{key,label,short,provider,color}]。"""
    return [dict(p) for p in PLATFORMS]


def probe():
    """探活: 返回 (ok, error_msg)。

    给 admin_api 在返回聚合结果**之前**调一次 —— 库里读不到时, 宁可让端点
    明确报错, 也不要交出一份「全 0 / 全员未签到」的假数据 (2026-10-19 修)。
    """
    try:
        conn = _connect()
    except CreditsReadError as e:
        return False, str(e)
    if conn is None:
        return False, '流水库不存在'
    try:
        return True, None
    finally:
        conn.close()


def has_data():
    """流水库是否存在且有记录。"""
    conn = _connect()
    if conn is None:
        return False
    try:
        return bool(_rows(conn, 'SELECT 1 FROM usage LIMIT 1'))
    finally:
        conn.close()


def available_range():
    """库里实际有数据的日期范围; 无数据返回 None。"""
    conn = _connect()
    if conn is None:
        return None
    try:
        r = _rows(conn, 'SELECT MIN(ts) a, MAX(ts) b, COUNT(*) n FROM usage')
        if not r or not r[0]['n']:
            return None
        return {'first_day': day_str(r[0]['a']), 'last_day': day_str(r[0]['b']),
                'first_ts': r[0]['a'], 'last_ts': r[0]['b'], 'count': r[0]['n']}
    finally:
        conn.close()


def accounts():
    """各平台账号列表 (uid → 显示名)。

    返回 {'trae': [{'uid','name','enabled'}], 'workbuddy': [...], 'workbuddy_intl': [...]}
    前端用它把流水行里的 uid 换成可读账号名。
    """
    try:
        with open(OPENAI_CFG, encoding='utf-8') as f:
            cfg = json.load(f)
    except Exception:
        return {k: [] for k in PLATFORM_KEYS}
    prov = cfg.get('providers') or {}
    out = {}
    for p in PLATFORMS:
        seg = prov.get(p['provider']) or {}
        items = []
        if p['key'] == 'loomy':
            # Loomy 账号字段是小写 userid（讯飞协议），且同名手机号的
            # 桌面+Web 两条在账号页已合并成一行 —— 这里只出桌面半边
            # （uid 与 usage/gain 表的归属一致），Web 半边跳过避免重名。
            seen_uid = set()
            for a in (seg.get('accounts') or []):
                uid = str(a.get('userid') or '')
                if not uid or uid in seen_uid or not a.get('session'):
                    continue
                seen_uid.add(uid)
                items.append({'uid': uid,
                              'name': a.get('name') or uid,
                              'enabled': a.get('enabled', True) is not False})
            out[p['key']] = items
            continue
        for a in (seg.get('accounts') or []):
            uid = str(a.get('uid') or a.get('userId') or '')
            items.append({'uid': uid,
                          'name': a.get('name') or uid,
                          'enabled': a.get('enabled', True) is not False})
        out[p['key']] = items
    return out


def account_name_map():
    """{platform: {uid: 显示名}} —— 前端拼表格时一次性取回。"""
    return {k: {a['uid']: a['name'] for a in v} for k, v in accounts().items()}


def _label_for(platform, uid, name_map):
    """账号展示名: config 里的 name → 否则 '平台短名_uid后4位'。"""
    nm = (name_map.get(platform) or {}).get(str(uid))
    if nm:
        return nm
    short = (_BY_KEY.get(platform) or {}).get('short') or platform
    return f'{short}_{str(uid)[-4:]}' if uid else short


# ==================== 消耗流水 (usage) ====================

def usage_rows(start=None, end=None, platform=None, uid=None, limit=2000):
    """逐笔消耗流水 (新 → 旧)。

    返回 [{day, ts, time_str, platform, platform_label, uid, account,
           model, credits, cost_money, source, preview}]
    """
    if start is None or end is None:
        start, end = _default_range(7)
    t0, t1 = _range(start, end)
    conn = _connect()
    if conn is None:
        return []
    try:
        sql = ('SELECT platform, uid, model, ts, credits, cost_money, source, preview '
               'FROM usage WHERE ts >= ? AND ts <= ?')
        args = [t0, t1]
        if platform:
            # ★ 2026-11-14：过滤时把「本通道的估算行」一并带上（见 _est_platforms_for）。
            #   旧写法台账带 platform = ?、估算查询不带任何过滤 → 估算串到所有通道。
            raw = _raw_platforms_for(platform)
            sql += ' AND platform IN (%s)' % ','.join('?' * len(raw))
            args.extend(raw)
        if uid:
            sql += ' AND uid LIKE ?'
            args.append(str(uid) + '%')
        sql += ' ORDER BY ts DESC LIMIT ?'
        args.append(int(limit))
        rows = _rows(conn, sql, args)
    finally:
        conn.close()
    # ★ 估算去重口径（2026-11-14 收紧）：只有「同一天 + 同一平台」已有台账明细时
    #   才不再列估算。旧版按「天」全局去重 —— 别的通道当天有流水，就会把 Loomy
    #   的估算明细整段挤掉（反之亦然）。
    ledger_days = {(day_str(r['ts']), _eff_platform(r['platform']))
                   for r in rows
                   if r['platform'] == _eff_platform(r['platform'])}
    nm = account_name_map()
    out = []
    for r in rows:
        plat = _eff_platform(r['platform'])
        is_est = r['platform'] != plat
        if is_est and (day_str(r['ts']), plat) in ledger_days:
            continue
        out.append({
            'day': day_str(r['ts']),
            'ts': r['ts'],
            'time_str': time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(r['ts'])),
            'platform': plat,
            'platform_label': platform_label(plat),
            'uid': r['uid'],
            'account': _label_for(plat, r['uid'], nm),
            'model': (r['model'] or '') if not is_est else '（余额折算·估算）',
            'credits': _display_credits(plat, r['credits']),
            'cost_money': float(r['cost_money'] or 0),
            'source': r['source'] or '',
            'preview': (r['preview'] or '') if not is_est
                       else '台账未更新，按余额下降量估算',
            'estimated': is_est,
        })
    out.sort(key=lambda r: r['ts'], reverse=True)
    return out


def usage_daily(start=None, end=None, platform=None):
    """按「天 × 平台」聚合的消耗 (画柱状图用)。

    返回 [{day, platform, platform_label, credits, count}], 已按天升序、
    天内按 PLATFORMS 顺序排列。**空天数不会出现**, 前端自行补齐 X 轴。
    """
    if start is None or end is None:
        start, end = _default_range(7)
    t0, t1 = _range(start, end)
    conn = _connect()
    if conn is None:
        return []
    try:
        sql = ("SELECT date(ts,'unixepoch','localtime') d, platform, "
               "COALESCE(SUM(credits),0) c, COUNT(*) n FROM usage "
               "WHERE ts >= ? AND ts <= ?")
        args = [t0, t1]
        if platform:
            # ★ 2026-11-14：过滤 Loomy 时把 loomy_est 一起统计，否则「只看 Loomy」
            #   的柱状图会丢掉估算（折叠函数拿不到估算行）。
            raw = _raw_platforms_for(platform)
            sql += ' AND platform IN (%s)' % ','.join('?' * len(raw))
            args.extend(raw)
        sql += ' GROUP BY d, platform ORDER BY d ASC'
        rows = _rows(conn, sql, args)
    finally:
        conn.close()
    folded = _fold_estimate_daily(
        [{'day': r['d'], 'platform': r['platform'],
          'credits': _display_credits(r['platform'], r['c']),
          'count': int(r['n'] or 0)} for r in rows])
    return folded


def usage_summary(start=None, end=None, platform=None):
    """消耗合计 (总量 + 分平台 + 分模型)。

    platform 给定时只统计该平台 (总量/分平台/分模型全部收窄到它)。
    返回 {total, total_count, by_platform: [...], by_model: [...], start_day, end_day}
    """
    if start is None or end is None:
        start, end = _default_range(7)
    start_day, end_day = day_str(parse_day(start)), day_str(parse_day(end))
    t0, t1 = _range(start, end)
    conn = _connect()
    if conn is None:
        return {'total': 0.0, 'total_count': 0, 'by_platform': [], 'by_model': [],
                'start_day': start_day, 'end_day': end_day}
    where = 'WHERE ts >= ? AND ts <= ?'
    args = [t0, t1]
    if platform:
        # ★ 2026-11-14：同 usage_rows/usage_daily —— 过滤条件覆盖本平台的估算平台。
        raw = _raw_platforms_for(platform)
        where += ' AND platform IN (%s)' % ','.join('?' * len(raw))
        args.extend(raw)
    # 分模型统计只看**台账**行：估算行(platform=loomy_est)由下面的 extra 行
    # 统一折算成「（余额折算·估算）」，若也参与 GROUP BY 会与 extra 重复计数
    # （旧版实锤：loomy_est 的空模型名行 + loomy 的估算是同一笔钱，被算了两次）。
    _est_keys = list(ESTIMATE_PLATFORMS.keys())
    by_m_where = where
    by_m_args = list(args)
    if _est_keys:
        by_m_where += ' AND platform NOT IN (%s)' % ','.join('?' * len(_est_keys))
        by_m_args.extend(_est_keys)
    try:
        by_p = _rows(conn, f'SELECT platform, COALESCE(SUM(credits),0) c, COUNT(*) n '
                           f'FROM usage {where} GROUP BY platform', args)
        by_m = _rows(conn, f'SELECT platform, model, COALESCE(SUM(credits),0) c, COUNT(*) n '
                           f'FROM usage {by_m_where} '
                           f'GROUP BY platform, model ORDER BY c DESC', by_m_args)
        # ★ 估算兜底：按天折叠后汇总（与柱状图同口径），避免「总和与柱子对不上」
        daily = _rows(conn,
                      f"SELECT date(ts,'unixepoch','localtime') d, platform, "
                      f"COALESCE(SUM(credits),0) c, COUNT(*) n FROM usage {where} "
                      f"GROUP BY d, platform", args)
    finally:
        conn.close()

    # 台账是按平台的原始和；估算按 (天,平台) 取较大者后并入对应台账平台。
    # ★ 估算平台(loomy_est)不是真实通道：不并入 ledger，否则 by_platform 会
    #   多出一行 platform="loomy_est"（label 也是裸 key），前端图例直接露馅。
    ledger = {}
    for r in by_p:
        plat = r['platform']
        if plat in ESTIMATE_PLATFORMS:
            continue
        ledger[plat] = (_display_credits(plat, r['c']), int(r['n'] or 0))
    folded = _fold_estimate_daily(
        [{'day': r['d'], 'platform': r['platform'],
          'credits': _display_credits(r['platform'], r['c']),
          'count': int(r['n'] or 0)} for r in daily])
    totals, counts = {}, {}
    for r in folded:
        plat = r['platform']
        totals[plat] = totals.get(plat, 0.0) + float(r['credits'] or 0)
        counts[plat] = counts.get(plat, 0) + int(r['count'] or 0)
    # 估算比台账多出来的部分：挂成一条「余额折算·估算」的模型行，
    # 保证 by_model 之和与 total 一致（否则前端分项加起来对不上总数）。
    extra = {}
    for plat, tot in totals.items():
        diff = round(tot - ledger.get(plat, (0.0, 0))[0], 4)
        if diff > 0:
            extra[plat] = diff
    order = {k: i for i, k in enumerate(PLATFORM_KEYS)}
    plat_keys = sorted(set(ledger) | set(totals),
                       key=lambda k: order.get(k, 99))
    by_p_out = [{'platform': plat, 'platform_label': platform_label(plat),
                 'credits': round(totals.get(plat, 0.0), 4),
                 'count': counts.get(plat, 0)}
                for plat in plat_keys]
    by_m_out = [{'platform': r['platform'],
                 'platform_label': platform_label(r['platform']),
                 'model': r['model'] or '',
                 'credits': round(_display_credits(r['platform'], r['c']), 4),
                 'count': int(r['n'] or 0)} for r in by_m]
    for plat, diff in sorted(extra.items(), key=lambda kv: order.get(kv[0], 99)):
        by_m_out.append({'platform': plat, 'platform_label': platform_label(plat),
                         'model': '（余额折算·估算）',
                         'credits': round(diff, 4), 'count': 0})
    return {
        'start_day': start_day, 'end_day': end_day,
        'total': round(sum(totals.values()), 4),
        'total_count': sum(counts.values()),
        'by_platform': by_p_out,
        'by_model': by_m_out,
    }


# ==================== 获取积分 (gain) ====================

def gains_daily(start=None, end=None, platform=None):
    """按「天 × 平台」聚合的获取积分 (签到/资源包入账)。

    返回 [{day, platform, platform_label, amount, kinds:[...]}]
    """
    if start is None or end is None:
        start, end = _default_range(7)
    s, e = day_str(parse_day(start)), day_str(parse_day(end))
    conn = _connect()
    if conn is None:
        return []
    try:
        sql = ('SELECT day, platform, COALESCE(SUM(amount),0) a, COUNT(*) n '
               'FROM gain WHERE day >= ? AND day <= ?')
        args = [s, e]
        if platform:
            sql += ' AND platform = ?'
            args.append(platform)
        sql += ' GROUP BY day, platform ORDER BY day ASC'
        rows = _rows(conn, sql, args)
        kinds = _rows(conn, 'SELECT day, platform, kind FROM gain '
                            'WHERE day >= ? AND day <= ? ORDER BY day ASC', (s, e))
    finally:
        conn.close()
    kmap = {}
    for k in kinds:
        kmap.setdefault((k['day'], k['platform']), [])
        if k['kind'] and k['kind'] not in kmap[(k['day'], k['platform'])]:
            kmap[(k['day'], k['platform'])].append(k['kind'])
    order = {k: i for i, k in enumerate(PLATFORM_KEYS)}
    rows.sort(key=lambda r: (r['day'], order.get(r['platform'], 99)))
    return [{'day': r['day'], 'platform': r['platform'],
             'platform_label': platform_label(r['platform']),
             'amount': round(float(r['a'] or 0), 4),
             'kinds': kmap.get((r['day'], r['platform']), [])} for r in rows]


def gains_accounts(day=None):
    """某一天「各账号」的获取积分明细 (签到 / 资源包入账的凭证)。

    为什么需要它：gain 表里的记录就是**今日签到成功的客观证据** ——
    TRAE 写 kind='checkin'，WorkBuddy 系写今日入账的资源包
    （见 usage_collector.collect_gains 的注释：WB 的 checkin-status 在
    active=false 的账号上恒报未签，只有资源包入账才可信）。
    因此「今日是否签到成功」不去问上游，直接查这张表。

    返回 {platform: {uid: {'amount','kinds','ts','checked'}}};
    库不存在 / 该日无记录返回 {}。`checked` 恒为 True —— 有记录即签到成功，
    调用方只需判断 uid 是否出现在结果里，不必再解析 kind。
    """
    if day is None:
        day = day_str(time.time())
    s = day_str(parse_day(day))
    conn = _connect()
    if conn is None:
        return {}
    try:
        rows = _rows(conn, 'SELECT platform, uid, amount, kind, updated_at '
                           'FROM gain WHERE day = ? ORDER BY updated_at ASC', (s,))
    finally:
        conn.close()
    out = {}
    for r in rows:
        slot = out.setdefault(r['platform'], {})
        item = slot.setdefault(str(r['uid']), {
            'amount': 0.0, 'kinds': [], 'ts': int(r['updated_at'] or 0), 'checked': True,
        })
        item['amount'] = round(item['amount'] + float(r['amount'] or 0), 4)
        if r['kind'] and r['kind'] not in item['kinds']:
            item['kinds'].append(r['kind'])
        item['ts'] = max(item['ts'], int(r['updated_at'] or 0))
    return out


def gains_summary(start=None, end=None, platform=None):
    """获取积分合计 (总量 + 分平台); platform 给定时只统计该平台。"""
    if start is None or end is None:
        start, end = _default_range(7)
    s, e = day_str(parse_day(start)), day_str(parse_day(end))
    conn = _connect()
    if conn is None:
        return {'start_day': s, 'end_day': e, 'total': 0.0, 'by_platform': []}
    sql = ('SELECT platform, COALESCE(SUM(amount),0) a, COUNT(*) n '
           'FROM gain WHERE day >= ? AND day <= ?')
    args = [s, e]
    if platform:
        sql += ' AND platform = ?'
        args.append(platform)
    sql += ' GROUP BY platform'
    try:
        rows = _rows(conn, sql, args)
    finally:
        conn.close()
    order = {k: i for i, k in enumerate(PLATFORM_KEYS)}
    rows.sort(key=lambda r: order.get(r['platform'], 99))
    return {
        'start_day': s, 'end_day': e,
        'total': round(sum(float(r['a'] or 0) for r in rows), 4),
        'by_platform': [{'platform': r['platform'],
                         'platform_label': platform_label(r['platform']),
                         'amount': round(float(r['a'] or 0), 4),
                         'count': int(r['n'] or 0)} for r in rows],
    }


# ==================== 仪表盘聚合 (前端首选) ====================

def overview(days=7, start=None, end=None, platform=None):
    """一次拿全仪表盘需要的数据 —— 前端**推荐只用这个函数**。

    返回:
      {
        'range':   {start_day, end_day, days},
        'platforms': [...],            # 始终返回全部平台 (图例/下拉要稳定)
        'accounts':  {platform: [...]},
        'usage':   {'start_day','end_day','total','total_count','by_platform','by_model'},
        'gains':   {'start_day','end_day','total','by_platform'},
        'usage_daily': [...],          # 柱状图: 天×平台
        'gains_daily': [...],
        'net':     {'gained': x, 'spent': y, 'delta': x-y},   # 获取 - 消耗
        'has_data': bool,
        'available': {...} | None,     # 库里实际有数据的范围
        'generated_at': unix 秒,
      }

    传 platform 时: usage/gains/net/daily **全部收窄到该平台**;
    platforms/accounts 仍返回全集 (下拉与图例要稳定, 前端自己挑)。
    """
    if start is None or end is None:
        start, end = _default_range(days)
    start_day, end_day = day_str(parse_day(start)), day_str(parse_day(end))
    us = usage_summary(start_day, end_day, platform)
    gs = gains_summary(start_day, end_day, platform)
    return {
        'range': {'start_day': start_day, 'end_day': end_day, 'days': days,
                  'platform': platform},
        'platforms': platforms(),
        'accounts': accounts(),
        'usage': us,
        'gains': gs,
        'usage_daily': usage_daily(start_day, end_day, platform),
        'gains_daily': gains_daily(start_day, end_day, platform),
        'net': {'gained': gs['total'], 'spent': us['total'],
                'delta': round(gs['total'] - us['total'], 4)},
        'has_data': has_data(),
        'available': available_range(),
        'generated_at': int(time.time()),
    }


def account_breakdown(start=None, end=None, platform=None):
    """按账号汇总 (消耗 + 获取), 前端「账号维度」视图用。

    返回 [{platform, platform_label, uid, account, spent, gained, net, count}]
    """
    if start is None or end is None:
        start, end = _default_range(7)
    t0, t1 = _range(start, end)
    s, e = day_str(parse_day(start)), day_str(parse_day(end))
    conn = _connect()
    if conn is None:
        return []
    uwhere, uargs = 'ts >= ? AND ts <= ?', [t0, t1]
    gwhere, gargs = 'day >= ? AND day <= ?', [s, e]
    if platform:
        uwhere += ' AND platform = ?'
        uargs.append(platform)
        gwhere += ' AND platform = ?'
        gargs.append(platform)
    try:
        spent = _rows(conn, f'SELECT platform, uid, COALESCE(SUM(credits),0) c, COUNT(*) n '
                            f'FROM usage WHERE {uwhere} GROUP BY platform, uid', uargs)
        gained = _rows(conn, f'SELECT platform, uid, COALESCE(SUM(amount),0) a FROM gain '
                             f'WHERE {gwhere} GROUP BY platform, uid', gargs)
    finally:
        conn.close()
    nm = account_name_map()
    gmap = {(r['platform'], r['uid']): float(r['a'] or 0) for r in gained}
    order = {k: i for i, k in enumerate(PLATFORM_KEYS)}
    out = []
    for r in spent:
        g = gmap.pop((r['platform'], r['uid']), 0.0)
        spent_credit = _display_credits(r['platform'], r['c'])
        out.append({'platform': r['platform'],
                    'platform_label': platform_label(r['platform']),
                    'uid': r['uid'],
                    'account': _label_for(r['platform'], r['uid'], nm),
                    'spent': round(spent_credit, 4),
                    'gained': round(g, 4),
                    'net': round(g - spent_credit, 4),
                    'count': int(r['n'] or 0)})
    # 只有获取、没有消耗的账号也要出现
    for (plat, uid), g in gmap.items():
        out.append({'platform': plat, 'platform_label': platform_label(plat),
                    'uid': uid, 'account': _label_for(plat, uid, nm),
                    'spent': 0.0, 'gained': round(g, 4), 'net': round(g, 4), 'count': 0})
    out.sort(key=lambda r: (order.get(r['platform'], 99), -r['spent']))
    return out


# ==================== 命令行 (JSON 契约示例) ====================

def _render_text(ov):
    r = ov['range']
    print(f"=== 积分流水概览 {r['start_day']} ~ {r['end_day']} ({r['days']} 天) ===")
    if not ov['has_data']:
        print('  (流水库为空, 等 daemon 采集或运行 usage_collector.py --collect)')
        return
    avail = ov.get('available') or {}
    print(f"  库内数据范围: {avail.get('first_day')} ~ {avail.get('last_day')}"
          f" ({avail.get('count')} 条)")
    print()
    print(f"  获取积分合计: {ov['gains']['total']:.2f}")
    for g in ov['gains']['by_platform']:
        print(f"      {g['platform_label']:<16} {g['amount']:>10.2f}")
    print(f"  消耗积分合计: {ov['usage']['total']:.2f}  ({ov['usage']['total_count']} 笔)")
    for u in ov['usage']['by_platform']:
        print(f"      {u['platform_label']:<16} {u['credits']:>10.2f}  ({u['count']} 笔)")
    n = ov['net']
    print(f"  净增: {n['delta']:+.2f}")
    print()
    print('  按天消耗:')
    days = sorted({d['day'] for d in ov['usage_daily']})
    for d in days:
        parts = [f"{x['platform_label']}={x['credits']:.2f}"
                 for x in ov['usage_daily'] if x['day'] == d]
        print(f"      {d}  " + '  '.join(parts))


def main():
    ap = argparse.ArgumentParser(description='积分流水只读查询 API (给前端的接口层)')
    ap.add_argument('--days', type=int, default=7, help='最近 N 天 (默认 7)')
    ap.add_argument('--start', help="起始日期 YYYY-MM-DD (给了就忽略 --days)")
    ap.add_argument('--end', help='结束日期 YYYY-MM-DD (闭区间)')
    ap.add_argument('--platform', choices=list(PLATFORM_KEYS), help='只看某平台')
    ap.add_argument('--by-account', action='store_true', help='输出按账号汇总')
    ap.add_argument('--json', action='store_true', help='输出 JSON (前端契约示例)')
    args = ap.parse_args()

    if args.by_account:
        data = account_breakdown(args.start, args.end) if args.start and args.end \
            else account_breakdown(*_default_range(args.days))
        if args.json:
            print(json.dumps(data, ensure_ascii=False, indent=2))
        else:
            print(f"{'平台':<16}{'账号':<24}{'消耗':>10}{'获取':>10}{'净':>10}")
            for r in data:
                print(f"{r['platform_label']:<16}{r['account'][:22]:<24}"
                      f"{r['spent']:>10.2f}{r['gained']:>10.2f}{r['net']:>10.2f}")
        return 0

    ov = overview(days=args.days, start=args.start, end=args.end, platform=args.platform)
    if args.json:
        print(json.dumps(ov, ensure_ascii=False, indent=2))
    else:
        _render_text(ov)
    return 0


if __name__ == '__main__':
    sys.exit(main())
