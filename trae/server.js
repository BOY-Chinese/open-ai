#!/usr/bin/env node
/**
 * Trae DeepSeek 后端 (open-ai 内嵌) — OpenAI 兼容接口 (v2: 支持 function calling)
 * 复用 Trae 内置 aha 网络栈(TTNet)完成请求加密/签名, 调用 llm_utils_chat(function=chat_v3)
 *
 * 这是 open-ai 独立项目的一部分, 配置读取 ../config.json 的 providers.trae 段,
 * 不再依赖任何外部目录。由 start.bat / start_hidden.ps1 统一拉起。
 *
 * 端点:
 *   POST /v1/chat/completions   聊天补全 (支持流式 stream=true、tools/function calling)
 *   GET  /v1/models             模型列表
 */
'use strict';

const http = require('http');
const net = require('net');
const fs = require('fs');
const path = require('path');
const os = require('os');
const { randomUUID, createHash } = require('crypto');
const agentV3 = require('./agent_v3');
const agentV5 = require('./agent_v5');

// IPC 常量 (Broker 托管模式; 详细协议见 ../ipc.py 头注释)
const PIPE_NAME = '\\\\.\\pipe\\open-ai.broker';

// ======================= 配置加载 (open-ai/config.json -> providers.trae) =======================
const OPENAI_CFG_PATH = path.join(__dirname, '..', 'config.json');
const openaiCfg = JSON.parse(fs.readFileSync(OPENAI_CFG_PATH, 'utf-8'));
const CFG = (openaiCfg.providers && openaiCfg.providers.trae) || {};
// Trae 每轮消费的本地落盘：上游 query_user_usage_group_by_session 流水不含
// agent-v3 / v5 轮次，必须由这里按 session_id 回查 get_session_usage 后追加，
// usage_collector.py 再增量入库供积分看板展示。
const AGENT_USAGE_SPOOL = path.join(__dirname, '..', 'data', 'trae_agent_usage.jsonl');

// ======================= 网络栈加载: 优先自带 lib, 回退本机 TRAE =======================
// 自带模式: open-ai/trae/lib/ 目录 (sscronet.dll + @aha-kit/net), 无需本机安装 TRAE
// trae_dir 模式: 从本机 TRAE SOLO CN 安装目录读取 (兼容旧配置)
const SELF_LIB = path.join(__dirname, 'lib');
const hasSelfLib = fs.existsSync(path.join(SELF_LIB, 'sscronet.dll'))
  && fs.existsSync(path.join(SELF_LIB, '@aha-kit', 'net', 'wrapper.js'))
  && fs.existsSync(path.join(SELF_LIB, '@aha-kit', 'net-win32-x64-msvc', 'index.win32-x64-msvc.node'));

const LIB_BASE = hasSelfLib ? SELF_LIB : (CFG.trae_dir || null);
if (!LIB_BASE) {
  console.error('[ERROR] 未找到网络栈依赖!');
  console.error('        方案A(推荐): 使用 open-ai/trae/lib/ 自带依赖 (sscronet.dll + @aha-kit/net)');
  console.error('        方案B: 安装 TRAE SOLO CN 并在 config.json providers.trae.trae_dir 填写安装目录');
  process.exit(1);
}
process.chdir(LIB_BASE); // sscronet.dll 依赖同目录 DLL

const ahaNet = require(path.join(LIB_BASE, '@aha-kit', 'net', 'wrapper.js'));

// ======================= 初始化网络栈 =======================
// ttnet_params 来自 config.json providers.trae.ttnet_params (与桌面原始稳定版一致)
// 提供合理默认值兜底, 避免 native 库因缺失必填字段而崩溃
const DEVICE_ID_CFG = CFG.device_id || CFG.headers?.['x-device-id'] || '';
const DEFAULT_TTNET_PARAMS = {
  domainHttpdns: 'x',
  domainNetlog: 'x',
  appId: '6eefa01c-1036-4c7e-9ca5-d891f63bfcd8',
  deviceId: DEVICE_ID_CFG,
  tncHostFirst: 'tnc3-bjlgy.zijieapi.com',
};
ahaNet.init({
  ttnetLibPath: path.join(LIB_BASE, 'sscronet.dll'),
  ttnetParams: CFG.ttnet_params || DEFAULT_TTNET_PARAMS,
  params: { storagePath: path.join(os.tmpdir(), 'trae-net-storage') },
});

const BASE_HDRS = { ...CFG.headers, 'accept': '*/*' };
const DEVICE_ID = CFG.device_id || CFG.headers?.['x-device-id'] || '';

// ======================= 多账号轮询 =======================
let ACCOUNTS = (CFG.accounts && CFG.accounts.length > 0)
  ? CFG.accounts
  : (CFG.headers?.['x-ide-token'] ? [{ name: 'default', token: CFG.headers['x-ide-token'] }] : []);
const SWITCH_EVERY = CFG.switchEvery || 10;
let globalCallCount = 0;

function validAccounts() {
  // 每次请求都从 config.json 实时读取账号启用状态，确保 GUI 切换立即生效
  try {
    const cfg = JSON.parse(fs.readFileSync(OPENAI_CFG_PATH, 'utf-8'));
    const t = (cfg.providers && cfg.providers.trae) || {};
    const fresh = (t.accounts && t.accounts.length > 0) ? t.accounts : [];
    // 合并内存中的 invalid 状态（由健康检查运行时设置）
    for (const a of ACCOUNTS) {
      const match = fresh.find(f => f.uid === a.uid || f.token === a.token);
      if (match) match.invalid = !!a.invalid;
    }
    ACCOUNTS = fresh.length > 0 ? fresh : ACCOUNTS;
  } catch (e) {
    // 读取失败则沿用内存 ACCOUNTS
  }
  const valid = ACCOUNTS.filter(a => !a.invalid && a.enabled !== false);
  if (valid.length === 0) {
    throw new Error('TRAE 账号池为空或全部已失效, 请在 open-ai 桌面端「账号管理」页重新连接或添加账号');
  }
  return valid;
}

function pickAccount() {
  const valid = validAccounts();
  const idx = Math.floor(globalCallCount / SWITCH_EVERY) % valid.length;
  globalCallCount++;
  const acc = valid[idx];
  return { idx, acc };
}

/**
 * v5 服务端续轮按账号隔离（context_id 属于上游账号）：同一会话已有
 * context_id 时优先复用原账号，避免轮询切号导致续轮失效、全量重放。
 */
function pickAccountForSession(sessionKey, modelKey) {
  try {
    const st = agentV5.findSessionBySession(sessionKey, modelKey);
    if (st && st.uid) {
      const valid = validAccounts();
      const idx = valid.findIndex(a => String(a.uid) === String(st.uid));
      if (idx >= 0) return { idx, acc: valid[idx] };
    }
  } catch { /* 回退常规轮询 */ }
  return pickAccount();
}

// ======================= 账号健康检查 (启动 + 每小时) =======================
const CREDITS_URL = 'https://api.trae.cn/trae/api/v2/pay/ide_user_ent_usage';
const GET_TOKEN_URL = 'https://api.trae.cn/cloudide/api/v3/common/GetUserToken';
const CHECK_INTERVAL = 3600 * 1000;
// 启动首拉等待健康检查的兜底上限 (见文件尾 listen 回调注释): 健康检查最多
// 逐账号验证+续期, 正常秒级; 90s 还没跑完就视为异常, 照常首拉。
const CHECK_FIRST_HEALTH_GRACE_MS = 90 * 1000;
const HEALTH_UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36 Edg/143.0.0.0';
let healthCheckRunning = false;

// 验证结果三态: 'ok'(有效) / 'auth'(token 被上游拒绝) / 'network'(网络或上游异常)
// ★ 2026-09-19 修复: 旧版把 fetch 异常与 401 混为同一个 false —— 机器唤醒/
//   网络未就绪的瞬间, 一次网络抖动就把健康账号误标成[已失效], 整通道断连
//   到下个整点检查才自愈。铁律: **网络异常绝不作为判死依据**。
async function verifyAccount(acc) {
  try {
    const resp = await fetch(CREDITS_URL, {
      method: 'POST',
      headers: {
        'Authorization': `Cloud-IDE-JWT ${acc.token}`,
        'x-device-id': DEVICE_ID,
        'Content-Type': 'application/json',
        'User-Agent': 'TRAE SOLO CN/2.3.70844',
      },
      body: JSON.stringify({ require_usage: true, req_source: 1 }),
    });
    if (resp.status === 200) return 'ok';
    if (resp.status === 401 || resp.status === 403) return 'auth';
    console.error(`[健康检查] 验证异常(uid=${acc.uid}): HTTP ${resp.status} (按网络异常处理, 不判失效)`);
    return 'network';
  } catch (e) {
    console.error(`[健康检查] 验证网络异常(uid=${acc.uid}): ${e.message} (不判失效)`);
    return 'network';
  }
}

// 读取 JWT 的 exp（毫秒）。仅用于「临期提前续期」判断，解析失败返回 0。
function jwtExpMs(token) {
  try {
    const seg = String(token || '').split('.')[1];
    if (!seg) return 0;
    const payload = JSON.parse(Buffer.from(seg, 'base64url').toString('utf8'));
    return payload && payload.exp ? Number(payload.exp) * 1000 : 0;
  } catch {
    return 0;
  }
}
// 每小时健康检查 + 8h 有效期：剩余 2h 内就续期，避免「检查时刚好还没过期、
// 下一次检查时已经过期」的窗口（2026-12-23 07:59 的 401/1001 事故）。
const RENEW_BEFORE_MS = 2 * 60 * 60 * 1000;

// 续期结果: { tok: 新token|null, kind: 'ok'|'no-cookie'|'network'|'auth'|'http-<n>'|'verify-<三态>' }
// 旧版静默返回 null, 失败原因全黑箱（2026-09-19 排障时无从判断是 cookie 死了
// 还是网络抖了）—— 现在每个失败分支都落一条原因日志。
async function renewByCookie(acc) {
  if (!acc.cookie) {
    console.error(`[健康检查] cookie 续期跳过(uid=${acc.uid}): 账号没有 cookie`);
    return { tok: null, kind: 'no-cookie' };
  }
  try {
    const resp = await fetch(GET_TOKEN_URL, {
      method: 'POST',
      headers: {
        'Cookie': acc.cookie,
        'User-Agent': HEALTH_UA,
        'Content-Type': 'application/json',
        'Origin': 'https://www.trae.cn',
        'Referer': 'https://www.trae.cn/',
      },
      body: '{}',
    });
    const j = await resp.json().catch(() => ({}));
    const tok = j && j.Result && j.Result.Token;
    if (!tok) {
      const kind = (resp.status === 401 || resp.status === 403) ? 'auth' : `http-${resp.status}`;
      console.error(`[健康检查] cookie 续期失败(uid=${acc.uid}): GetUserToken HTTP ${resp.status} 未返回 Token (kind=${kind})`);
      return { tok: null, kind };
    }
    const v = await verifyAccount({ token: tok, uid: acc.uid });
    return { tok, kind: v === 'ok' ? 'ok' : `verify-${v}` };
  } catch (e) {
    console.error(`[健康检查] cookie 续期网络异常(uid=${acc.uid}): ${e.message} (不判失效)`);
    return { tok: null, kind: 'network' };
  }
}

// 从 config.json 重新加载账号池 (外部 login_trae.py 新增的账号无需重启即可纳入)
function reloadAccountsFromConfig() {
  try {
    const cfg = JSON.parse(fs.readFileSync(OPENAI_CFG_PATH, 'utf-8'));
    const t = (cfg.providers && cfg.providers.trae) || {};
    const list = (t.accounts && t.accounts.length > 0)
      ? t.accounts
      : (t.headers?.['x-ide-token'] ? [{ name: 'default', token: t.headers['x-ide-token'] }] : []);
    ACCOUNTS = list;
    console.log(`[健康检查] 已从 config.json 加载账号池: ${ACCOUNTS.length} 个账号`);
  } catch (e) {
    console.error('[健康检查] 重新加载 config.json 失败, 沿用内存账号池:', e.message);
  }
}

// 只把续期成功的 token 同步回 config.json; 绝不删除任何账号 (健壮性修复)
function persistAccounts(updatedTokens) {
  try {
    const cfg = JSON.parse(fs.readFileSync(OPENAI_CFG_PATH, 'utf-8'));
    const t = (cfg.providers && cfg.providers.trae) || {};
    const list = (t.accounts || []).slice();
    for (const c of list) {
      if (updatedTokens && updatedTokens[c.uid]) {
        c.token = updatedTokens[c.uid];
      }
    }
    t.accounts = list;
    cfg.providers.trae = t;
    fs.writeFileSync(OPENAI_CFG_PATH, JSON.stringify(cfg, null, 2), 'utf-8');
    console.log(`[健康检查] 已同步续期 token 到 config.json (${Object.keys(updatedTokens || {}).length} 个)`);
  } catch (e) {
    console.error('[健康检查] config.json 写回失败:', e.message);
  }
}

async function healthCheck(reason) {
  if (healthCheckRunning) return;
  healthCheckRunning = true;
  try {
    reloadAccountsFromConfig();
    console.log(`[健康检查] ${reason} — 当前 ${ACCOUNTS.length} 个账号, 逐账号验证...`);
    const updatedTokens = {};
    for (const acc of ACCOUNTS) {
      const v = await verifyAccount(acc);
      let ok = v === 'ok';
      let note = '有效';
      if (ok) {
        acc.invalid = false;
        const exp = jwtExpMs(acc.token);
        if (exp && exp - Date.now() < RENEW_BEFORE_MS) {
          const rr = await renewByCookie(acc);
          if (rr.tok) {
            acc.token = rr.tok;
            updatedTokens[acc.uid] = rr.tok;
            note = '有效(临期，已用 cookie 提前续期)';
          } else if (rr.kind === 'network' || rr.kind === 'verify-network') {
            note = '有效(临期续期遇网络异常，保留旧 token)';
          } else {
            note = '有效(临期续期失败，保留旧 token)';
          }
        }
      } else if (v === 'network') {
        // 网络/上游异常: 不动现有 invalid 标志, 更不据此判死（旧版误报的根源）
        note = '网络/上游异常(保留现状态, 不判失效)';
      } else {
        const rr = await renewByCookie(acc);
        if (rr.tok) {
          acc.token = rr.tok;
          updatedTokens[acc.uid] = rr.tok;
          ok = true;
          note = 'token 失效 → 已用 cookie 续期复活';
          acc.invalid = false;
        } else if (rr.kind === 'network' || rr.kind === 'verify-network') {
          // token 确实失效, 但续期路上网络抖了 —— 死因存疑, 不标记
          note = 'token 失效但续期遇网络异常(暂不标记失效)';
        } else {
          // cookie 确认续不动(GetUserToken 拒绝/无 Token/无 cookie):
          // 关键健壮性修复: 只标记[已失效], 绝不删除账号 / 不写回清空 config
          note = 'token 失效(标记[已失效], 保留账号)';
          acc.invalid = true;
        }
      }
      console.log(`  ${ok ? '✓' : '✗'} ${acc.name || acc.uid} (uid=${acc.uid}) — ${note}`);
    }
    const invalidCount = ACCOUNTS.filter(a => a.invalid).length;
    if (Object.keys(updatedTokens).length > 0) {
      persistAccounts(updatedTokens); // 只同步续期后的 token, 不删除任何账号
    }
    console.log(`[健康检查] ${ACCOUNTS.length - invalidCount} 个有效, ${invalidCount} 个已失效(保留, 界面显示[已失效])`);
  } finally {
    healthCheckRunning = false;
  }
}

// ======================= 动态模型 (启动/每日刷新, 失败回退配置表) =======================
// 调用上游 get_detail_param 实时拉取 Trae 模型列表, 缓存到内存。
// 每天至多刷新一次(默认), 拉取失败回退 config.json 的 providers.trae.models。

// ---- 无效模型屏蔽表 (与 ../providers/trae.py 的 MODEL_BLOCKLIST_* 保持一致) ----
// 上游 get_detail_param 会把一批**不可用**的名字混在 config_info_list 里返回:
//   1. custom_model_*  —— Trae「自定义模型」功能的槽位/占位配置 (共 15 个:
//      placeholder / 1M[_text] / 200k[_text] / gemini / vercel[_gemini] / kimi /
//      gpt-5 / gpt-6 / no-fc / deepseek_v4 / deepseek_chat / deepseek_reasoner)。
//      真身取决于客户端本地配置, 经网关调用必然失败, 列出来只会误导用户。
//   2. 内部工具名 —— summary / fast_apply[_new] / title_generation / input_optimization,
//      是 Trae IDE 自身的辅助能力, 不是给人对话的模型。
// 在这里(拉取入口)统一剔除, /v1/models 与网关同步结果就都干净了。
const MODEL_BLOCKLIST_PREFIXES = ['custom_model_'];
const MODEL_BLOCKLIST_EXACT = new Set([
  'summary', 'fast_apply', 'fast_apply_new', 'title_generation', 'input_optimization',
]);

function isUsableModel(name) {
  // 大小写不敏感: 上游 config_name 大小写不统一 (见 providers/trae.py 同名函数)
  const n = String(name || '').trim().toLowerCase();
  if (!n) return false;
  if (MODEL_BLOCKLIST_EXACT.has(n)) return false;
  return !MODEL_BLOCKLIST_PREFIXES.some(p => n.startsWith(p));
}

const MODEL_REFRESH_INTERVAL = (CFG.modelRefreshInterval || 86400) * 1000; // 秒→ms
let DYNAMIC_MODELS = [];        // 最近一次拉到的上游 config_name 数组
let DYNAMIC_LAST_OK = 0;        // 上次成功拉取时间戳(ms)
let dynamicRefreshing = false;
let DYNAMIC_INIT = null;        // 首次拉取的 promise (供 /v1/models 等待)

// ---- 首拉失败重试 (治本 2026-09-27, 修复「glm 等动态模型消失且刷新无效」) ----
// 旧版病灶: 启动首拉若失败 (HTTP 401 / Cronet 断网), DYNAMIC_MODELS 保持空表 →
// /v1/models 永远回落 config.json 静态别名表 (仅 15 个, 不含 glm/kimi/qwen 等
// 约 20 个动态模型); 而 DYNAMIC_INIT 这颗**已失败的 promise 被记忆化**, 之后每个
// /v1/models 请求都在 await 一个早已结算失败的 promise, 最多要等 24h 定时器才
// 自愈 —— 用户看到的就是「模型凭空消失, 点刷新也不回来」。
// 修复三层:
//   1. 失败且缓存为空时 DYNAMIC_INIT 置 null → 下一次 /v1/models 重新发起首拉;
//   2. 触发的重拉按指数退避限流 (10s→20s→40s→…→上限 120s), 防止客户端高频
//      轮询把上游打挂 (成功后计数清零);
//   3. 启动时序 (见文件尾部 listen 回调): 首拉排在首次健康检查之后 —— 健康检查
//      会用 cookie 续期过期 token (机器睡一夜后 token 必过期, t=0 即拉必 401),
//      旧版两者并发, 首拉永远输给续期。
const DYNAMIC_RETRY_BASE_MS = 10 * 1000;     // 退避基数 10s
const DYNAMIC_RETRY_MAX_MS = 120 * 1000;     // 退避上限 120s
let dynamicRetryCount = 0;                   // 连续失败次数 (成功后清零)
let dynamicNextRetryAt = 0;                  // 最早允许再次尝试的时刻 (ms)

function hasDynamicModels() {
  return DYNAMIC_MODELS.length > 0;
}

async function fetchUpstreamModels() {
  // 通过 ahaNet 调 get_detail_param, 返回 config_name 数组; 失败抛错。
  // ★ 账号轮换 (2026-09-27): 旧版固定用 valid[0] 一个账号, 该账号 token 失效/风控
  //   限流时整个列表就拉不到 (server.js:304 自证「缺 X-Uid 时部分账号拿不到全量
  //   模型」)。现逐个账号尝试, 任一成功即用; 全部失败才抛最后一个错误。
  const valid = ACCOUNTS.filter(a => !a.invalid);
  if (valid.length === 0) throw new Error('TRAE 账号池为空, 无法拉取模型列表');
  const body = {
    function: CFG.function || 'chat_v3',
    config_names: null,
    need_prompt: false,
    current_config_info: null,
    poly_prompt: true,
    mode_type: null,
    agent_type: null,
  };
  let lastErr = null;
  for (const acc of valid) {
    try {
      const resp = await ahaNet.fetch('https://trae-api-cn.mchost.guru/api/ide/v1/get_detail_param', {
        method: 'POST',
        headers: {
          ...BASE_HDRS,
          // 与 llm_utils_chat 同口径: 三头同 token + X-Uid (缺 X-Uid 时部分账号拿不到全量模型)
          'authorization': `Cloud-IDE-JWT ${acc.token}`,
          'x-cloudide-token': acc.token,
          'x-ide-token': acc.token,
          'x-uid': acc.uid || '',
          'accept': 'application/json',
          'content-type': 'application/json',
          'referer': 'https://trae-api-cn.mchost.guru/',
        },
        body: JSON.stringify(body),
      });
      if (resp.status !== 200) {
        lastErr = new Error(`get_detail_param HTTP ${resp.status} (uid=${acc.uid || '?'})`);
        continue; // 该账号被拒 → 换下一个 (token 失效等, 健康检查会另行续期)
      }
      const data = await resp.json().catch(() => ({}));
      const list = (data && data.config_info_list) || [];
      const raw = list
        .map(c => c && c.config_name)
        .filter(n => typeof n === 'string' && n.length > 0);
      // 入口剔除无效模型 (custom_model_* / 内部工具名), 见 isUsableModel 注释
      const names = raw.filter(isUsableModel);
      const dropped = raw.filter(n => !isUsableModel(n));
      if (dropped.length > 0) {
        console.log(`[动态模型] 已屏蔽 ${dropped.length} 个无效模型: ${dropped.slice(0, 8).join(', ')}${dropped.length > 8 ? '...' : ''}`);
      }
      if (names.length === 0) {
        lastErr = new Error(`get_detail_param 返回空模型列表 (uid=${acc.uid || '?'})`);
        continue;
      }
      return names;
    } catch (e) {
      // 该账号网络层失败 (Cronet 断链等) → 同样换下一个, 不让单账号抖动拖垮全表
      lastErr = e;
    }
  }
  throw (lastErr || new Error('get_detail_param 全部账号均失败'));
}

// ---- last-good 落盘 (加固 2026-09-27) ----
// 每次成功拉到的动态模型名单写一份数据文件; 进程重启 / 启动首拉遇 401/断网时,
// 先读它恢复完整列表 (比 15 个静态别名表好得多), 后台重试成功后再覆盖。
// 失败静默: 落盘只是加速与兜底手段, 读写异常都不影响主流程。
const DYNAMIC_SNAPSHOT_PATH = path.join(__dirname, '..', 'data', 'trae_models.json');

function saveDynamicSnapshot(names) {
  try {
    fs.mkdirSync(path.dirname(DYNAMIC_SNAPSHOT_PATH), { recursive: true });
    fs.writeFileSync(DYNAMIC_SNAPSHOT_PATH, JSON.stringify({
      ts: Date.now(),
      models: names,
    }, null, 2), 'utf-8');
  } catch (e) {
    console.error(`[动态模型] 快照落盘失败 (忽略): ${e.message}`);
  }
}

function loadDynamicSnapshot() {
  try {
    const raw = fs.readFileSync(DYNAMIC_SNAPSHOT_PATH, 'utf-8');
    const parsed = JSON.parse(raw);
    const names = Array.isArray(parsed && parsed.models)
      ? parsed.models.filter(n => typeof n === 'string' && n.length > 0 && isUsableModel(n))
      : [];
    return names.length > 0 ? names : null;
  } catch {
    return null; // 无快照 / 损坏 / 被清 → 当作没有, 走静态兜底表
  }
}

// 拉取并更新缓存; 返回是否成功。force=true 忽略每日间隔与退避窗口强制刷新。
// 失败且缓存为空时把 DYNAMIC_INIT 置 null —— 解除「失败 promise 记忆化」,
// 下一次 /v1/models 会重新发起首拉 (治本, 见 DYNAMIC_RETRY 注释块)。
async function refreshModels(force) {
  if (dynamicRefreshing) return DYNAMIC_MODELS.length > 0;
  const now = Date.now();
  if (!force && DYNAMIC_LAST_OK && (now - DYNAMIC_LAST_OK) < MODEL_REFRESH_INTERVAL) {
    return DYNAMIC_MODELS.length > 0; // 未到期, 用缓存
  }
  // 指数退避窗口: 首拉失败后 10s/20s/40s/…(上限 120s) 内不重复打上游,
  // 防止客户端每秒轮询 /v1/models 时空转重试。force=true (手动刷新) 不受限。
  if (!force && !DYNAMIC_MODELS.length && now < dynamicNextRetryAt) {
    return false;
  }
  dynamicRefreshing = true;
  try {
    const names = await fetchUpstreamModels();
    DYNAMIC_MODELS = names;
    DYNAMIC_LAST_OK = now;
    dynamicRetryCount = 0;
    dynamicNextRetryAt = 0;
    console.log(`[动态模型] 更新成功: ${names.length} 个 (${names.slice(0, 8).join(', ')}${names.length > 8 ? '...' : ''})`);
    saveDynamicSnapshot(names);
    return true;
  } catch (e) {
    dynamicRetryCount++;
    const waitMs = Math.min(DYNAMIC_RETRY_BASE_MS * dynamicRetryCount, DYNAMIC_RETRY_MAX_MS);
    dynamicNextRetryAt = Date.now() + waitMs;
    console.error(`[动态模型] 拉取失败: ${e.message} (回退配置表, 保留上次缓存; ${Math.round(waitMs / 1000)}s 后允许重试)`);
    // 治本关键: 首拉失败且没有任何动态缓存 → 丢弃失败 promise, 让下一次
    // /v1/models 请求重新发起首拉 (旧版把失败 promise 记忆化, 24h 才自愈)。
    if (!DYNAMIC_MODELS.length) DYNAMIC_INIT = null;
    return DYNAMIC_MODELS.length > 0;
  } finally {
    dynamicRefreshing = false;
  }
}

// ======================= 模型映射 =======================
// 上游 v3 协议 (2026-09 实测): 模型名带模式后缀 "__dev"/"__max" 时, 必须拆开传:
//   config_name = 基础配置名 (如 glm-5.3-flash)          ← get_detail_param 返回的名字
//   model_name  = 完整变体名 (如 glm-5.3-flash__dev)
// 整串塞进 config_name 会被上游拒之门外: "the param is invalid"。
// (J/K 双向实测: model_name=__max 可用; 整串 config_name=__max/__dev 一律 4001)
function resolveModelNames(model) {
  if (!model) model = CFG.default_model || '';
  // 剥通道前缀: 网关(normalize_model)通常已剥, 这里兜底处理直连 18787 的调用
  // (custom-local: 旧客户端格式 / tr- 规范前缀 / trae- 旧前缀, 循环剥)
  let low = String(model).toLowerCase();
  while (low.startsWith('custom-local:') || low.startsWith('tr-') || low.startsWith('trae-')) {
    model = model.slice(low.startsWith('custom-local:') ? 13 : (low.startsWith('trae-') ? 5 : 3));
    low = String(model).toLowerCase();
  }
  if (!model) model = CFG.default_model || '';
  // 动态模型表优先(上游 config_name)
  if (DYNAMIC_MODELS.includes(model)) return { configName: model, modelName: model };
  // config.json 显式别名 (值可以是基础名或 __dev/__max 变体名)
  if (CFG.models && CFG.models[model]) model = CFG.models[model];
  // 拆模式后缀: "__dev" / "__max" → config_name + model_name
  const m = model.match(/^(.+)__(dev|max)$/);
  if (m) return { configName: m[1], modelName: model };
  return { configName: model, modelName: model };
}

// 兼容旧调用点: 只取完整模型名 (变体名)
function resolveModel(model) {
  return resolveModelNames(model).modelName;
}

// ======================= 消息转换 (OpenAI -> Trae) =======================
// ★ 视觉通道 (2026-10, 见《Trae视觉通道实现文档》§5.1/§5.2):
//   1) content 数组里的 image_url / image 块必须【原样保留】。
//      旧写法把所有块拍平成 {type, text} → 图片数据被丢成空串 → 上游回
//      "the param is invalid", 极易被误判成「Trae 不支持图片」。
//      上游认的就是 OpenAI 那一套 {"type":"image_url","image_url":{"url":"data:..."}},
//      块完整送到即可用视觉。
//   2) OpenAI 新版 developer 角色 Trae 上游不认 (只认 system/assistant/user/
//      tool/function), 报 "developer is not one of [...]" → 语义等同于 system,
//      直接映射。
function convertMessages(messages) {
  return (messages || []).map(m => {
    let content = m.content;
    if (typeof content === 'string') {
      content = [{ type: 'text', text: content }];
    } else if (Array.isArray(content)) {
      content = content
        .filter(c => c && typeof c === 'object')
        .map(c => {
          // 图片块原样透传 (image_url / image / 带 image_url 字段的块)
          if (c.type === 'image_url' || c.type === 'image' || c.image_url) return c;
          return { type: c.type || 'text', text: c.text || '' };
        });
    }
    let role = m.role || 'user';
    if (role === 'developer') role = 'system';
    const msg = { role, content };
    if (Array.isArray(m.tool_calls) && m.tool_calls.length > 0) {
      msg.tool_calls = m.tool_calls.map((tc, i) => {
        const fn = tc.function || {};
        let args = fn.arguments;
        if (typeof args !== 'string') args = JSON.stringify(args ?? {});
        return {
          index: i,
          id: tc.id || '',
          type: tc.type || 'function',
          function_call: { name: fn.name || '', arguments: args },
        };
      });
    }
    if (m.tool_call_id) msg.tool_call_id = m.tool_call_id;
    return msg;
  });
}

// ======================= tools 转换 (OpenAI -> Trae) =======================
function convertTools(tools) {
  if (!Array.isArray(tools) || tools.length === 0) return undefined;
  return tools.map(t => {
    const fn = t.function || t;
    const out = {
      type: 'function',
      function: {
        name: fn.name,
        description: fn.description || '',
      },
    };
    if (fn.parameters !== undefined) {
      out.function.parameters = typeof fn.parameters === 'string' ? fn.parameters : JSON.stringify(fn.parameters);
    }
    return out;
  });
}

function convertToolChoice(toolChoice, hasTools) {
  if (!hasTools) return undefined;
  return 'required';
}

// ======================= Work 积分通道 (会话上下文) =======================
const hex = (n) => [...Array(n)].map(() => '0123456789abcdef'.split('')[Math.floor(Math.random() * 16)]).join('');

function extractUserInput(messages) {
  for (let i = (messages || []).length - 1; i >= 0; i--) {
    const m = messages[i];
    if (!m || m.role !== 'user') continue;
    const c = m.content;
    if (typeof c === 'string') return c;
    if (Array.isArray(c)) {
      const texts = c.filter(x => x && x.type === 'text' && x.text).map(x => x.text);
      if (texts.length) return texts.join('\n');
    }
  }
  return '';
}

// ======================= Trae 聊天调用 =======================
// 上游 (2026-09) 起「不带模式变体的基础名」一律拒绝:
//   config_name=glm-5.3-flash 直呼 → event:error "the model is unknown"
//   必须显式给 model_name=<config>__dev (或 __max), 缺变体即失败。
// 因此: 用户没指定变体时补默认 __dev; 万一该配置没有 dev 变体, 首字节前自动
// 回退成「不传 model_name」再试一次 (老协议形态), 保证两种情况都能出字。
const DEFAULT_VARIANT = '__dev';
const RETRYABLE_MODEL_ERR = /model is unknown|param is invalid/i;

function hasModelVariant(name) {
  return /__(dev|max)$/i.test(String(name || ''));
}

function appendAgentUsage(rec) {
  try {
    fs.mkdirSync(path.dirname(AGENT_USAGE_SPOOL), { recursive: true });
    fs.appendFileSync(AGENT_USAGE_SPOOL, JSON.stringify(rec) + '\n', 'utf-8');
  } catch (e) {
    console.warn('[trae-v3][usage] 写入本地流水失败:', (e && e.message) || e);
  }
}

// 轮次结束后异步回查本轮结算（不阻塞给客户端的响应）。失败只记日志。
async function recordAgentUsage(acc, configName, flat, task) {
  const sessionId = String(task.session_id || '');
  if (!sessionId) return;
  const usage = await agentV3.waitSessionUsage(acc, sessionId, {
    fetchImpl: ahaNet.fetch,
    origin: agentV3.V3_ORIGIN,
  });
  if (!usage) {
    console.warn(`[trae-v3][usage] uid=${acc.uid} session=${sessionId.slice(0, 8)} 未拿到结算记录`);
    return;
  }
  const prompt = String((flat && flat.prompt) || '').slice(0, 200);
  const rec = {
    v: 1,
    uid: String(acc.uid || ''),
    session_id: sessionId,
    conversation_id: String(task.conversation_id || ''),
    model: usage.model_name || configName,
    ts: Math.floor(Date.now() / 1000),
    credits: Number(usage.credits) || 0,
    credits_by_source: usage.credits_by_source || null,
    input_token: Number(usage.input_token) || 0,
    output_token: Number(usage.output_token) || 0,
    cache_read_token: Number(usage.cache_read_token) || 0,
    cache_write_token: Number(usage.cache_write_token) || 0,
    preview: usage.preview || prompt,
  };
  appendAgentUsage(rec);
  console.log(`[trae-v3][usage] uid=${rec.uid} session=${sessionId.slice(0, 8)} credits=${rec.credits}`);
}

// v5 轮次结算：v5 的 token_usage 不含 credits，但服务端下发的 info.session_id 可查
// get_session_usage（实测 v5 也有结算记录）。异步回查后写 spool，由 usage_collector 入库。
async function recordV5Usage(acc, configName, sessionId, conversationId, preview) {
  if (!sessionId) return;
  const usage = await agentV3.waitSessionUsage(acc, sessionId, {
    fetchImpl: globalThis.fetch,
    origin: agentV5.V5_ORIGIN,
  });
  if (!usage) {
    console.warn(`[trae-v5][usage] uid=${acc.uid} session=${String(sessionId).slice(0, 8)} 未拿到结算记录`);
    return;
  }
  const rec = {
    v: 1,
    uid: String(acc.uid || ''),
    session_id: String(sessionId),
    conversation_id: String(conversationId || ''),
    model: usage.model_name || configName,
    ts: Math.floor(Date.now() / 1000),
    credits: Number(usage.credits) || 0,
    credits_by_source: usage.credits_by_source || null,
    input_token: Number(usage.input_token) || 0,
    output_token: Number(usage.output_token) || 0,
    cache_read_token: Number(usage.cache_read_token) || 0,
    cache_write_token: Number(usage.cache_write_token) || 0,
    preview: usage.preview || String(preview || '').slice(0, 200),
    source: 'agent-v5',
  };
  appendAgentUsage(rec);
  console.log(`[trae-v5][usage] uid=${rec.uid} session=${String(sessionId).slice(0, 8)} credits=${rec.credits}`);
}


// 把 error/done 先缓冲起来，给「模型名回退 / agent-v3 退路」留出判断空间。
function makeBufferedHandlers(handlers) {
  const st = {
    emitted: false,
    error: null,
    done: null,
    queueSeen: false,
    lastPosition: null,
  };
  const buffered = {
    onOutput: (o) => { st.emitted = true; handlers.onOutput(o); },
    onUsage: (u) => handlers.onUsage && handlers.onUsage(u),
    onDone: (fr) => { st.done = fr; },
    onError: (msg) => { st.error = msg; },
    // 排队事件只透传「位次」, 不传 queue_id 等内部标识; 由 HTTP 层决定是否提示
    onQueue: (q) => {
      st.queueSeen = true;
      if (q && q.phase === 'wait' && Number.isFinite(q.position)) st.lastPosition = q.position;
      if (handlers.onQueue) handlers.onQueue(q);
    },
    signal: handlers.signal,
  };
  return { st, buffered };
}

const V3_RATE_LIMIT_RE = /exceeded the rate limit/i;

// ===== 工具输出内容审查（Trae 上游对 tool 角色内容做风险评分）=====
// 实测（2026-12-29）：同一段「反调试/红队/风控绕过」文本放 user 消息可通过，放 tool 角色即被
// 回 4011（伪装成限流）；英文段、中文段单独都过，合在一起才触发 → 是评分累加，不是词表命中。
// 对策：命中风险的 tool 输出在重试时脱敏成占位（保留「这里有输出、长度多少」），
// 而不是把整段上下文砍掉。
const TRAE_RISK_TOKENS = [
  '反调试', '调试器', '逆向', '脱壳', '红队', '风控', '绕过', '破解', '注入', '抓包',
  '劫持', '伪造', '指纹', '封号', '反检测', '免杀', '加壳', '内存漫游', '无痕',
  'anti-debug', 'antidebug', 'hyperhide', 'ptrace', 'frida', 'xposed', 'hook',
  'inject', 'bypass', 'crack', 'unpack', 'vmp', 'veh', 'setthreadcontext', 'sandbox escape',
];
const TRAE_RISK_THRESHOLD = Number(process.env.TRAE_RISK_THRESHOLD) || 3;

function traeRiskScore(text) {
  const low = String(text || '').toLowerCase();
  let score = 0;
  for (const t of TRAE_RISK_TOKENS) if (low.includes(t)) score++;
  return score;
}

/** 把风险分超阈值的 tool 输出换成占位；返回新 messages（不改原对象）与脱敏条数。 */
function redactRiskyToolOutputs(messages) {
  if (!Array.isArray(messages)) return { messages, redacted: 0 };
  let redacted = 0;
  const out = messages.map((m) => {
    if (!m || typeof m !== 'object') return m;
    const role = String(m.role || '').toLowerCase();
    const text = typeof m.content === 'string' ? m.content : JSON.stringify(m.content ?? '');
    const score = traeRiskScore(text);
    if (score < TRAE_RISK_THRESHOLD) return m;
    if (role !== 'tool' && role !== 'assistant') return m;
    redacted++;
    return {
      ...m,
      content: `[上游内容审查拦截，已脱敏：原始输出 ${text.length} 字符（含敏感技术词 ${score} 处）]`,
      ...(m.reasoning_content ? { reasoning_content: '[已脱敏]' } : {}),
    };
  });
  return { messages: out, redacted };
}

function clientSafeError(msg) {
  return String(msg || '')
    .replace(/\bHTTP\s+(?:401|403)\b/gi, '上游拒绝该请求')
    .replace(/\b(?:401|403)\b/g, '拒绝')
    .replace(/\s+/g, ' ')
    .trim();
}


// 2026-12-30: Trae CN 官方客户端聊天主通道是 /api/agent/v5/generate（明文 JSON，
// Max 模式 mode_type=2 自报 936k 窗口、单条消息上限 ~1.3MB）。默认优先走 v5，
// 首字节前失败再退回旧 llm_utils_chat / agent-v3 链路。
// 环境变量: TRAE_V5_DISABLE=1 关闭 v5; TRAE_V5_MAX_MODE=0 关闭 Max 模式。
const V5_DISABLE = /^(1|true|yes|on)$/i.test(String(process.env.TRAE_V5_DISABLE || ''));
const V5_MAX_MODE = !/^(0|false|no|off)$/i.test(String(process.env.TRAE_V5_MAX_MODE || '1'));
const EMU_CORRECTIVE = 'Your previous reply could not be delivered: native function calling and '
  + 'ToolSearch/DeferExecuteTool are unavailable on this client. Every client tool is already '
  + 'listed in CLIENT_TOOLS.md with its full schema. To call a tool, reply with plain text only '
  + 'and one block per call in this exact format:\n'
  + '<tool_call>\n{"name": "<tool name>", "arguments": {<arguments>}}\n</tool_call>\n'
  + 'Do not emit DSML or any other tool-call markup.';

/** 会话键: 系统提示 + 首条用户消息的稳定摘要，用于 v5 服务端续轮。 */
function v5SessionKeyOf(messages) {
  const sys = [];
  let firstUser = '';
  for (const m of messages || []) {
    if (!m || typeof m !== 'object') continue;
    const role = String(m.role || '').toLowerCase();
    if (role === 'system' || role === 'developer') sys.push(agentV5.textOfContent(m.content));
    else if (role === 'user' && !firstUser) firstUser = agentV5.textOfContent(m.content);
  }
  const seed = sys.join('\n').slice(0, 400) + '\0' + firstUser.slice(0, 400);
  return createHash('sha1').update(seed).digest('hex').slice(0, 20);
}

/**
 * Trae CN v5/generate 主通道。
 *
 * 返回 { error: null } 表示成功；{ skipped: true } 表示空对话；其它含 error。
 * 首字节前失败时由 traeChat 决定是否回退旧链路。
 */
async function traeChatV5Once(body, configName, modelName, { onOutput, onUsage, onDone, onError, signal }, opts = {}) {
  // 工具输出内容审查（2026-12-29 实锤）：上游对 tool 角色内容做风险评分，
  // 累计超阈值即整条 4011（伪装成「exceeded the rate limit」）。重试时由
  // 调用方传入脱敏后的 messages，其余逻辑不变（绝不改入参 body）。
  if (opts.messagesOverride) body = { ...body, messages: opts.messagesOverride };
  const sessionKey = v5SessionKeyOf(body.messages);
  const { acc } = pickAccountForSession(sessionKey, configName);
  const device = agentV3.deriveDevice(acc, DEVICE_ID);
  const site = {
    appId: (CFG.headers && CFG.headers['x-app-id']) || agentV5.V5_APP_ID,
    brand: 'All Series',
    osVersion: 'Windows 11 Pro',
  };
  // v5 的 Max 模式由 mode_type=2 决定，__dev/__max 后缀不参与；默认开启以拿 936k 窗口。
  let maxMode = V5_MAX_MODE;

  let imgPlan;
  try {
    imgPlan = agentV5.prepareImages(body.messages);
  } catch (e) {
    const msg = `Trae v5 图片解析失败: ${(e && e.message) || e}`;
    console.error(`[trae-v5] ${msg}`);
    onError && onError(msg);
    return { error: msg, v5: true };
  }
  const imageMap = [];
  if (imgPlan.images.length) {
    console.log(`[trae-v5] ${configName} 上传当前轮图片 ${imgPlan.images.length} 张`);
    const uploadSignal = signal
      ? AbortSignal.any([signal, AbortSignal.timeout(60000)])
      : AbortSignal.timeout(60000);
    try {
      for (const img of imgPlan.images) {
        const imageId = await agentV3.uploadImage(acc, img, device, {
          fetchImpl: ahaNet.fetch,
          origin: agentV3.V3_ORIGIN,
          site,
          signal: uploadSignal,
        });
        imageMap.push({ msgIndex: img.msgIndex, partIndex: img.partIndex, imageId });
      }
    } catch (e) {
      const msg = `Trae v5 图片上传失败: ${(e && e.message) || e}`;
      console.error(`[trae-v5] ${msg}`);
      onError && onError(msg);
      return { error: msg, v5: true };
    }
  }

  const tools = Array.isArray(body.tools) ? body.tools : [];
  const effort = body.reasoning_effort
    || (body.reasoning && body.reasoning.effort)
    || (body.thinking && body.thinking.effort)
    || '';

  let forceFresh = false;
  let agentType = agentV5.resolveAgentType(configName);
  let curMax = maxMode;
  let refreshed = false;
  let corrective = 0;
  let pending = null;
  let chunkTexts = null;
  let chunkIdx = 0;

  for (let step = 0; step < 12; step++) {
    let built;
    if (pending) {
      built = pending;
      pending = null;
    } else {
      try {
        built = agentV5.buildRequest({
          messages: body.messages,
          tools,
          modelKey: configName,
          displayName: modelName,
          acc,
          device,
          sessionKey,
          maxMode: curMax,
          effort,
          imageMap,
          forceFresh,
          agentTypeOverride: agentType,
        });
      } catch (e) {
        const msg = `Trae v5 请求构造失败: ${(e && e.message) || e}`;
        console.error(`[trae-v5] ${msg}`);
        onError && onError(msg);
        return { error: msg, v5: true };
      }
    }
    if (!built) return { skipped: true };
    const state = built.state;
    const meta = built.meta;
    const isCorrective = meta.mode === 'corrective';

    // 单次请求超限且无法分段：直接报明确错误，不再回退旧链路（旧链路更小，必然失败）
    if (meta.oversize) {
      const need = meta.chunkCount
        ? `（需要 ${meta.chunkCount} 段，超过上限 ${agentV5.maxChunks()} 段）`
        : '';
      const msg = `Trae v5 请求超过上游单次上限（约 ${Math.round(agentV5.maxBodyBytes() / 1024)} KiB）${need}，请压缩输入后重试`;
      console.error(`[trae-v5] ${msg}`);
      onError && onError(msg);
      return { error: msg, fatal: true, v5: true };
    }
    // 分段投递：首段已在 built.body 中；后续段在同一 context 上续发
    if (meta.chunkTexts && meta.chunkTexts.length > 1 && !built.isChunk) {
      chunkTexts = meta.chunkTexts;
      chunkIdx = 0;
      built.isChunk = true;
      built.suppressOutput = true;
      console.log(`[trae-v5] ${configName} 请求超过单次上限，分 ${chunkTexts.length} 段投递`);
    }

    const headers = agentV5.headers(acc, device, site);
    if (!isCorrective) {
      const toolNames = tools.map((t) => String((t && t.function && t.function.name) || (t && t.name) || '')).filter(Boolean);
      console.log(`[trae-v5] ${configName} uid=${acc.uid} mode=${meta.mode} agent=${agentType} max=${curMax} emu=${built.emu} tools=${tools.length}${toolNames.length ? '(' + toolNames.slice(0, 24).join(',') + ')' : ''} images=${imageMap.length}`);
    }
    const ac = new AbortController();
    const upstreamSignal = signal ? AbortSignal.any([signal, ac.signal]) : ac.signal;
    let watchdogTripped = null;
    let resp;
    try {
      resp = await ahaNet.fetch(agentV5.V5_ORIGIN + agentV5.V5_PATH, {
        method: 'POST',
        headers,
        body: JSON.stringify(built.body),
        signal: upstreamSignal,
      });
    } catch (e) {
      const msg = `Trae v5 请求失败: ${(e && e.message) || e}`;
      console.error(`[trae-v5] ${msg}`);
      onError && onError(msg);
      return { error: msg, v5: true };
    }
    if (resp.status !== 200) {
      const text = await resp.text().catch(() => '');
      const snippet = text.slice(0, 300);
      // lite 优先（原生 MCP 工具）；模型在 lite 下无配置/5xx/准入拒绝时回退 remote
      const liteUnsupported = agentType === 'solo_agent_lite' && meta.mode === 'fresh'
        && ((resp.status === 400 && /4023|model config not found|not found/i.test(text))
          || [500, 502, 503, 504].includes(resp.status)
          || (resp.status === 403 && /4011|U002|access_rejected/i.test(text)));
      if (liteUnsupported) {
        console.warn(`[trae-v5] ${configName} lite 不可用 (HTTP ${resp.status}: ${snippet.slice(0, 120)})，切 solo_agent_remote 重试`);
        agentType = 'solo_agent_remote';
        forceFresh = true;
        agentV5.invalidateSession(state);
        continue;
      }
      // 400: 先去掉 mode_type=2 重试，再切 agent_type 重试
      if (resp.status === 400 && meta.mode === 'fresh') {
        if (curMax) {
          console.warn(`[trae-v5] ${configName} 400 (mode_type=2 被拒)，去掉 Max 模式重试: ${snippet.slice(0, 120)}`);
          curMax = false;
          forceFresh = true;
          agentV5.invalidateSession(state);
          continue;
        }
        const alt = agentType === 'solo_agent_lite' ? 'solo_agent_remote' : 'solo_agent_lite';
        console.warn(`[trae-v5] ${configName} 400，切换 agent_type=${alt} 重试: ${snippet.slice(0, 120)}`);
        agentType = alt;
        curMax = false;
        forceFresh = true;
        agentV5.invalidateSession(state);
        continue;
      }
      const isCtxScope = resp.status === 403 && /5100013|context scope/i.test(text);
      if (!isCorrective && meta.mode !== 'fresh' && !refreshed
          && (isCtxScope || [400, 404, 410, 500, 502, 503, 504].includes(resp.status))) {
        console.warn(`[trae-v5] ${configName} 续轮失败 HTTP ${resp.status}，丢弃会话全量重放: ${snippet.slice(0, 120)}`);
        agentV5.invalidateSession(state);
        refreshed = true;
        forceFresh = true;
        continue;
      }
      const msg = `Trae v5 HTTP ${resp.status}: ${snippet}`;
      console.error(`[trae-v5] ${msg}`);
      onError && onError(msg);
      return { error: msg, v5: true };
    }
    const ct = String(resp.headers.get('content-type') || '');
    if (!ct.includes('event-stream')) {
      const text = await resp.text().catch(() => '');
      let code = null;
      let message = text.slice(0, 300);
      try {
        const j = JSON.parse(text);
        if (j && typeof j === 'object') {
          code = j.code ?? (j.error && j.error.code) ?? null;
          message = j.message ?? (j.error && j.error.message) ?? message;
        }
      } catch { /* 非 JSON 原样进入错误文案 */ }
      const msg = `Trae v5 返回非事件流${code != null ? ` (code=${code})` : ''}: ${message}`;
      console.error(`[trae-v5] ${msg}`);
      onError && onError(msg);
      return { error: msg, code, v5: true };
    }

    // 看门狗：与旧通道同口径，防止上游挂死。
    const armWatchdog = (ms, label) => setTimeout(() => {
      if (watchdogTripped) return;
      watchdogTripped = `${label} ${Math.round(ms / 1000)}s 无上游数据`;
      console.error(`[trae-v5] 看门狗触发: ${watchdogTripped} → abort 上游连接`);
      try { ac.abort(); } catch { /* ignore */ }
    }, ms);
    let wd = armWatchdog(60000, '首字节');
    const FEED = () => {
      clearTimeout(wd);
      wd = armWatchdog(120000, '读流中断');
    };

    let emittedText = false;
    let emittedReasoning = false;
    const calls = [];
    let streamErr = null;
    let streamCode = null;
    let finishSeen = false;
    let finish = null;
    try {
      for await (const part of agentV5.parts(
        agentV3.parseSse(resp.body, FEED),
        { tools, emu: built.emu, fullToOrig: built.fullToOrig, state },
      )) {
        if (part.error) {
          streamErr = part.error;
          streamCode = part.code;
          console.error(`[trae-v5] event:error code=${streamCode}: ${String(streamErr).slice(0, 300)}`);
          break;
        }
        if (part.reasoning) {
          emittedReasoning = true;
          if (!built.suppressOutput) onOutput && onOutput({ reasoning_content: part.reasoning });
        }
        if (part.text) {
          emittedText = true;
          if (!built.suppressOutput) onOutput && onOutput({ response: part.text });
        }
        if (part.call) {
          const index = calls.length;
          calls.push(part.call);
          if (!built.suppressOutput) {
            onOutput && onOutput({
              tool_calls: [{
                index,
                id: part.call.id,
                type: 'function',
                function_call: { name: part.call.name, arguments: part.call.arguments },
              }],
            });
          }
        }
        if (part.usage) onUsage && onUsage(part.usage);
        if (part.finish) {
          finishSeen = true;
          finish = part.finish;
        }
      }
    } catch (e) {
      if (watchdogTripped) {
        streamErr = `Trae v5 上游${watchdogTripped} (连接已中止)`;
      } else if (e && e.name === 'AbortError') {
        streamErr = 'Trae v5 上游连接被中止 (AbortError)';
      } else {
        streamErr = `Trae v5 流式读取失败: ${(e && e.message) || e}`;
      }
    } finally {
      clearTimeout(wd);
      try {
        // 必须 await：cancel() 在锁住的流上返回 rejected promise，不 await 会变成
        // unhandledRejection，Node 24 下直接杀掉整个 Trae 后端。
        if (resp.body && !resp.body.locked && typeof resp.body.cancel === 'function') {
          await resp.body.cancel();
        }
      } catch { /* ignore */ }
    }

    if (streamErr) {
      if (String(streamCode) === '5300001' && !emittedText && !emittedReasoning
          && calls.length === 0 && !refreshed && !built.isChunk) {
        console.warn(`[trae-v5] ${configName} 5300001 (${String(streamErr).slice(0, 100)})，丢弃会话全量重放`);
        agentV5.invalidateSession(state);
        refreshed = true;
        forceFresh = true;
        continue;
      }
      const msg = `Trae v5: ${streamErr}`;
      console.error(`[trae-v5] 失败${streamCode != null ? ` (code=${streamCode})` : ''}: ${String(streamErr).slice(0, 300)}`);
      onError && onError(msg);
      return { error: msg, code: streamCode, v5: true };
    }
    if (!finishSeen) {
      const msg = 'Trae v5: 事件流提前结束（未收到 request_completion）';
      console.error(`[trae-v5] ${msg}`);
      onError && onError(msg);
      return { error: msg, v5: true };
    }

    // 分段投递：中间段只让上游接收内容（不向客户端输出），最后一段正常输出
    if (built.isChunk && chunkIdx < chunkTexts.length - 1) {
      if (!state.contextId || !state.historyIdList.length) {
        const msg = 'Trae v5 分段投递失败: 上游未返回 context_id/history_id';
        console.error(`[trae-v5] ${msg}`);
        onError && onError(msg);
        return { error: msg, fatal: true, v5: true };
      }
      chunkIdx++;
      const isLast = chunkIdx >= chunkTexts.length - 1;
      console.log(`[trae-v5] ${configName} 分段投递 ${chunkIdx + 1}/${chunkTexts.length}${isLast ? '（最后一段）' : ''}`);
      pending = {
        body: agentV5.buildCorrectiveBody(state, chunkTexts[chunkIdx]),
        state,
        meta: { mode: 'chunk', turnCount: meta.turnCount, emuTools: built.emu },
        emu: built.emu,
        fullToOrig: built.fullToOrig,
        isChunk: true,
        suppressOutput: !isLast,
      };
      continue;
    }

    // emu 模型: 无正文且无工具调用 → 同一 context 发纠正消息重试 (最多 2 次)
    if (built.emu && !built.suppressOutput && !emittedText && calls.length === 0
        && state.contextId && state.historyIdList.length && corrective < 2) {
      corrective++;
      console.warn(`[trae-v5] ${configName} emu 轮无正文/无工具调用，发纠正消息重试 (${corrective}/2)`);
      pending = {
        body: agentV5.buildCorrectiveBody(state, EMU_CORRECTIVE),
        state,
        meta: { mode: 'corrective', turnCount: meta.turnCount, emuTools: true },
        emu: true,
        fullToOrig: built.fullToOrig,
      };
      continue;
    }
    if (built.emu && !emittedText && calls.length === 0) {
      const msg = 'Trae v5: 模型未返回正文或工具调用 (emu 纠正重试已用尽)';
      console.error(`[trae-v5] ${msg}`);
      onError && onError(msg);
      return { error: msg, v5: true };
    }

    agentV5.commitState(state, meta, calls);
    console.log(`[trae-v5] ${configName} 完成 (mode=${meta.mode}, tools=${calls.length}, text=${emittedText})`);
    // 轮次结算：v5 的 token_usage 不含 credits，靠服务端 session_id 回查
    // get_session_usage 后写 spool，usage_collector 入库供积分看板展示。
    if (state.sessionId) {
      recordV5Usage(acc, configName, state.sessionId, state.conversationId,
        extractUserInput(body.messages))
        .catch((e) => console.warn('[trae-v5][usage] 回查失败:', (e && e.message) || e));
    }
    if (finish) onDone && onDone(finish);
    return { error: null, v5: true };
  }
  const msg = 'Trae v5: 重试次数耗尽';
  console.error(`[trae-v5] ${msg}`);
  onError && onError(msg);
  return { error: msg, v5: true };
}

// traeChat: v5 主通道 + 变体兜底 + 4011 时 agent-v3 退路
async function traeChat(body, handlers) {
  const { configName, modelName } = resolveModelNames(body.model);
  const userGaveVariant = hasModelVariant(modelName);
  const firstModelName = userGaveVariant ? modelName : `${modelName}${DEFAULT_VARIANT}`;

  // 优先 v5/generate（官方客户端主通道，Max 模式 ~936k 窗口）；首字节前失败再回退旧链路。
  if (!V5_DISABLE) {
    // 工具输出内容审查脱敏重试（2026-12-29 实锤）：
    // 先原样打一次；若是内容审查 4011 且还没吐过内容，用脱敏后的 messages 再试一次。
    // 正常内容一次就过，不会多打上游；已吐内容绝不重发（避免重复输出/工具调用错乱）。
    let msgsForTry = body.messages;
    let v5buf;
    let v5;
    for (let attempt = 0; attempt < 2; attempt++) {
      v5buf = makeBufferedHandlers(handlers);
      v5 = await traeChatV5Once(body, configName, modelName, v5buf.buffered,
        attempt === 0 ? {} : { messagesOverride: msgsForTry });
      if (v5buf.st.emitted) break;
      const emsg = String((v5 && v5.error) || v5buf.st.error || '');
      const isReview = String(v5 && v5.code || '') === '4011'
        || /exceeded the rate limit|access_rejected|\[U002\]/i.test(emsg);
      if (attempt === 0 && isReview) {
        const red = redactRiskyToolOutputs(body.messages);
        if (red.redacted > 0) {
          msgsForTry = red.messages;
          console.warn(`[trae-v5] ${configName} 4011 疑似工具输出内容审查，脱敏 ${red.redacted} 条后重试`);
          continue;
        }
        console.warn(`[trae-v5] ${configName} 4011 但无高风险工具输出可脱敏，不重试`);
      }
      break;
    }
    if (v5buf.st.emitted || (v5 && !v5.error && !v5.skipped)) {
      if (v5buf.st.error) handlers.onError && handlers.onError(v5buf.st.error);
      if (v5buf.st.done) handlers.onDone && handlers.onDone(v5buf.st.done);
      return v5 || { error: null };
    }
    // 致命错误（请求超上游单次上限且无法分段等）：旧链路容量更小，回退没有意义
    if (v5 && v5.fatal) {
      if (v5buf.st.error) handlers.onError && handlers.onError(v5buf.st.error);
      return v5;
    }
    if (v5 && !v5.skipped) {
      console.warn(`[trae-v5] ${configName} v5/generate 失败，回退旧链路: ${String(v5.error || v5buf.st.error || '').slice(0, 160)}`);
    }
  }

  // 首字节前先不把 error/done 透给调用方 (可能是可回退的模型名错误)
  let { st, buffered } = makeBufferedHandlers(handlers);
  let r1 = await traeChatOnce(body, configName, firstModelName, buffered);
  let errText = String((r1 && r1.error) || st.error || '');
  if (!st.emitted && !userGaveVariant && RETRYABLE_MODEL_ERR.test(errText)) {
    console.warn(`[trae-warn] ${configName}${DEFAULT_VARIANT} 被上游拒绝(${errText.slice(0, 60)}), 回退为不带 model_name 重试`);
    ({ st, buffered } = makeBufferedHandlers(handlers));
    r1 = await traeChatOnce(body, configName, null, buffered);
    errText = String((r1 && r1.error) || st.error || '');
  }

  // 2026-12: TRAE CN 对部分账号的 llm_utils_chat 整端点返回 4011，而官方 App/网页
  // 聊天走 agent-v3 create_agent_task。首字节前才回退，已有输出绝不重发。
  const rateLimited = !st.emitted
    && (String(r1 && r1.code) === '4011' || V3_RATE_LIMIT_RE.test(errText));
  if (rateLimited) {
    console.warn(`[trae-warn] ${configName} llm_utils_chat 返回 4011/限流，尝试 agent-v3 create_agent_task 退路`);
    const v3 = await traeChatV3Once(body, configName, handlers);
    if (!v3.skipped) return v3;
    console.warn(`[trae-v3] agent-v3 无法承载该请求（空对话等），保留原 4011`);
  }

  // 排队空转: 全程只排队、一个 token 都没出 → 明确标 queue_timeout, 不留「无信息空回复」
  if (st.queueSeen && !st.emitted && !st.error) {
    console.warn(`[trae-warn] ${configName} 排队期结束但无输出 (最后位次=${st.lastPosition}), 标记 queue_timeout`);
    if (handlers.onDone) handlers.onDone('queue_timeout');
    return { error: null, queueTimeout: true, lastPosition: st.lastPosition };
  }
  // 无回退: 把缓冲的 error/done 按原语义补报给调用方
  // 修复(2026-09-18): r1.error (看门狗中止/读流异常路径写入的 lastError) 以前从不透传,
  // 导致"长回答中途被看门狗掐断/客户端中止"也被当成正常 stop 静默收尾 → 半截回复无任何提示。
  if (st.error) handlers.onError && handlers.onError(st.error);
  else if (r1 && r1.error) handlers.onError && handlers.onError(r1.error);
  if (st.done) handlers.onDone && handlers.onDone(st.done);
  return r1;
}

/**
 * agent-v3 退路（TRAE CN create_agent_task）。
 *
 * 只在 llm_utils_chat 以 4011 拒绝、且还没有吐出任何内容时调用。
 * 请求/响应仍走内嵌 aha 网络栈；设备号按账号派生 15 位 + 64 hex 的 CN 聊天形态。
 * 当前轮图片先走同账号资源上传拿 image_id，再随 create_agent_task 提交；
 * 历史轮次图片只做文字占位。
 */
async function traeChatV3Once(body, configName, { onOutput, onUsage, onDone, onError, signal }) {
  const { acc } = pickAccount();
  const device = agentV3.deriveDevice(acc, DEVICE_ID);
  const site = {
    appId: (CFG.headers && CFG.headers['x-app-id']) || agentV3.V3_APP_ID,
    brand: 'All Series',
  };
  let flat;
  try {
    flat = agentV3.flatten(body.messages);
  } catch (e) {
    const msg = `Trae agent-v3 图片解析失败: ${(e && e.message) || e}`;
    console.error(`[trae-v3] ${msg}`);
    onError && onError(msg);
    return { error: msg, v3: true };
  }
  if (!flat) return { skipped: true };
  const imageIds = [];
  if (flat.images.length > 0) {
    console.log(`[trae-v3] ${configName} 上传当前轮图片 ${flat.images.length} 张`);
    const uploadSignal = signal
      ? AbortSignal.any([signal, AbortSignal.timeout(60000)])
      : AbortSignal.timeout(60000);
    try {
      for (const img of flat.images) {
        imageIds.push(await agentV3.uploadImage(acc, img, device, {
          fetchImpl: ahaNet.fetch,
          origin: agentV3.V3_ORIGIN,
          site,
          signal: uploadSignal,
        }));
      }
    } catch (e) {
      const msg = `Trae agent-v3 图片上传失败: ${(e && e.message) || e}`;
      console.error(`[trae-v3] ${msg}`);
      onError && onError(msg);
      return { error: msg, v3: true };
    }
  }
  let task;
  try {
    task = agentV3.buildRequest(body, acc, configName, device, { flat, imageIds });
  } catch (e) {
    const msg = `Trae agent-v3 请求构造失败: ${(e && e.message) || e}`;
    console.error(`[trae-v3] ${msg}`);
    onError && onError(msg);
    return { error: msg, v3: true };
  }
  if (!task) return { skipped: true };
  const sealed = agentV3.seal(JSON.stringify(task));
  const headers = agentV3.headers(acc, device, site, sealed);
  console.log(`[trae-v3] ${configName} uid=${acc.uid} agent-v3 请求 (images=${flat.images.length}, tools=${Array.isArray(body.tools) ? body.tools.length : 0})`);

  const ac = new AbortController();
  const upstreamSignal = signal ? AbortSignal.any([signal, ac.signal]) : ac.signal;
  let watchdogTripped = null;
  let resp;
  try {
    resp = await ahaNet.fetch(agentV3.V3_ORIGIN + agentV3.V3_PATH, {
      method: 'POST',
      headers,
      body: sealed.body,
      signal: upstreamSignal,
    });
  } catch (e) {
    const msg = `Trae agent-v3 请求失败: ${(e && e.message) || e}`;
    console.error(`[trae-v3] ${msg}`);
    onError && onError(msg);
    return { error: msg, v3: true };
  }
  if (resp.status !== 200) {
    const text = await resp.text().catch(() => '');
    const msg = `Trae agent-v3 HTTP ${resp.status}: ${text.slice(0, 300)}`;
    console.error(`[trae-v3] ${msg}`);
    onError && onError(msg);
    return { error: msg, v3: true };
  }
  const ct = String(resp.headers.get('content-type') || '');
  if (!ct.includes('event-stream')) {
    const text = await resp.text().catch(() => '');
    let code = null;
    let message = text.slice(0, 300);
    try {
      const j = JSON.parse(text);
      if (j && typeof j === 'object') {
        code = j.code ?? (j.error && j.error.code) ?? null;
        message = j.message ?? (j.error && j.error.message) ?? message;
      }
    } catch { /* 非 JSON 原样进入错误文案 */ }
    const msg = `Trae agent-v3 返回非事件流${code != null ? ` (code=${code})` : ''}: ${message}`;
    console.error(`[trae-v3] ${msg}`);
    onError && onError(msg);
    return { error: msg, code, v3: true };
  }

  // 看门狗：与旧通道同口径，防止上游挂死。
  const armWatchdog = (ms, label) => setTimeout(() => {
    if (watchdogTripped) return;
    watchdogTripped = `${label} ${Math.round(ms / 1000)}s 无上游数据`;
    console.error(`[trae-v3] 看门狗触发: ${watchdogTripped} → abort 上游连接`);
    try { ac.abort(); } catch { /* ignore */ }
  }, ms);
  let wd = armWatchdog(60000, '首字节');
  const FEED = () => {
    clearTimeout(wd);
    wd = armWatchdog(120000, '读流中断');
  };

  let lastError = null;
  let lastCode = null;
  let finishSeen = false;
  let sawAnyOutput = false;
  let toolIndex = 0;
  try {
    for await (const part of agentV3.parts(
      agentV3.parseSse(resp.body, FEED),
      Array.isArray(body.tools) ? body.tools : [],
    )) {
      if (part.error) {
        lastError = part.error;
        lastCode = part.code;
        console.error(`[trae-v3] event:error code=${lastCode}: ${String(lastError).slice(0, 300)}`);
        break;
      }
      if (part.reasoning) { sawAnyOutput = true; onOutput && onOutput({ reasoning_content: part.reasoning }); }
      if (part.text) { sawAnyOutput = true; onOutput && onOutput({ response: part.text }); }
      if (part.call) {
        sawAnyOutput = true;
        const index = toolIndex++;
        onOutput && onOutput({
          tool_calls: [{
            index,
            id: part.call.id,
            type: 'function',
            function_call: { name: part.call.name, arguments: part.call.arguments },
          }],
        });
      }
      if (part.usage) onUsage && onUsage(part.usage);
      if (part.finish) {
        finishSeen = true;
        onDone && onDone(part.finish);
      }
    }
  } catch (e) {
    if (watchdogTripped) {
      lastError = `Trae agent-v3 上游${watchdogTripped} (连接已中止)`;
    } else if (e && e.name === 'AbortError') {
      lastError = 'Trae agent-v3 上游连接被中止 (AbortError)';
    } else {
      lastError = `Trae agent-v3 流式读取失败: ${(e && e.message) || e}`;
    }
  } finally {
    clearTimeout(wd);
    try {
      // 必须 await：cancel() 在锁住的流上返回 rejected promise，不 await 会变成
      // unhandledRejection，Node 24 下直接杀掉整个 Trae 后端。
      if (resp.body && !resp.body.locked && typeof resp.body.cancel === 'function') {
        await resp.body.cancel();
      }
    } catch { /* ignore */ }
  }
  // 有产出或被上游收尾（即使中途出错）的轮次都可能已扣费：异步补记本轮结算。
  if ((finishSeen || sawAnyOutput) && task && task.session_id) {
    recordAgentUsage(acc, configName, flat, task)
      .catch((e) => console.warn('[trae-v3][usage] 回查失败:', (e && e.message) || e));
  }
  if (lastError) {
    const msg = `Trae agent-v3: ${lastError}`;
    console.error(`[trae-v3] 失败${lastCode != null ? ` (code=${lastCode})` : ''}: ${String(lastError).slice(0, 300)}`);
    onError && onError(msg);
    return { error: msg, code: lastCode, v3: true };
  }
  if (!finishSeen) {
    const msg = 'Trae agent-v3: 事件流提前结束（未收到 turn_completion）';
    console.error(`[trae-v3] ${msg}`);
    onError && onError(msg);
    return { error: msg, v3: true };
  }
  console.log(`[trae-v3] ${configName} 完成 (tools=${toolIndex})`);
  return { error: null, v3: true };
}

async function traeChatOnce(body, configName, modelName, { onOutput, onUsage, onDone, onError, onQueue, signal }) {
  const chatFunction = CFG.function || 'chat_v3';
  const reqBody = {
    function: chatFunction,
    config_name: configName,
    messages: convertMessages(body.messages),
  };
  // 变体名必须独立成字段; 基础名直传 config_name 会被上游判为 unknown model
  if (modelName) reqBody.model_name = modelName;
  if (CFG.use_work_credits !== false) {
    reqBody.session_id = '6a' + hex(21);
    reqBody.conversation_id = '6a' + hex(21);
    reqBody.user_input = extractUserInput(body.messages);
    reqBody.access_type = 1;
    reqBody.metadata = { is_remote_req: false };
    reqBody.request_seq = 1;
  }
  const tools = convertTools(body.tools);
  if (tools) reqBody.tools = tools;
  const toolChoice = convertToolChoice(body.tool_choice, !!tools);
  if (toolChoice) reqBody.tool_choice = toolChoice;

  // 上游偶发 TTNet/Cronet 网络错误 (code=3/-21 网络切换, code=8/-101 连接重置)
  // 与 429/5xx 都是瞬时的: 重试并轮换账号, 避免把抖动当成「模型不可用」抛给客户端。
  // 只在首字节之前重试 (fetch 阶段), 不会重复已产生的输出。
  // 每次尝试都挂到合并信号上: 内部 ac (看门狗) + 调用方 signal (客户端断开),
  // 任一触发都中止上游 —— AbortSignal.any 需要 Node 20+, 本项目 runtime 满足。
  const ac = new AbortController();
  const upstreamSignal = signal ? AbortSignal.any([signal, ac.signal]) : ac.signal;
  // 看门狗状态: 必须先于重试循环声明! 下面 catch 与「重试耗尽」汇总处都会读它。
  // 修复(2026-09-18): 原先声明在读流段里, 重试路径一引用就抛 TDZ ReferenceError
  // ("Cannot access 'watchdogTripped' before initialization"), 导致 3 次重试+轮换账号
  // 机制整体失效 —— 任何一次 TTNet/Cronet 抖动或 429/5xx 三连都直接炸,
  // 异常再被流式 handler 的 catch 静默吞掉, 客户端只看到"莫名空回复/半截回复"。
  let watchdogTripped = null;
  const MAX_ATTEMPTS = 3;
  let resp = null;
  let lastFetchErr = null;
  let usedAcc = null;
  const chatUrl = 'https://trae-api-cn.mchost.guru/api/agent/v3/llm_utils_chat';
  // 把「按账号拼头 + POST」收成一处；遇到 401/1001 时用同一账号的新 token
  // 重发，见下方 auth 重试。
  const askUpstream = (acc) => ahaNet.fetch(chatUrl, {
    method: 'POST',
    headers: {
      ...BASE_HDRS,
      // 上游 v3 要求三头同 token (Cloud-IDE-JWT / X-Cloudide-Token / X-Ide-Token)
      // 以及账号 uid (X-Uid); 缺失时部分模型会报 param invalid / 鉴权失败
      'authorization': `Cloud-IDE-JWT ${acc.token}`,
      'x-cloudide-token': acc.token,
      'x-ide-token': acc.token,
      'x-uid': acc.uid || '',
      'content-type': 'application/json',
      'x-request-id': 'req_' + randomUUID(),
      'x-trae-request-id': randomUUID(),
      'referer': chatUrl,
    },
    body: JSON.stringify(reqBody),
    signal: upstreamSignal,
  });
  for (let attempt = 0; attempt < MAX_ATTEMPTS; attempt++) {
    const acc = pickAccount().acc;
    usedAcc = acc;
    try {
      resp = await askUpstream(acc);
    } catch (e) {
      lastFetchErr = e;
      resp = null;
      // 看门狗已触发: 不再重试, 直接把失败抛给上层
      if (watchdogTripped) break;
      if (process.env.TRAE_PROXY_DEBUG) {
        console.warn(`[trae-warn] 第 ${attempt + 1}/${MAX_ATTEMPTS} 次请求网络异常: ${e && e.message}`);
      }
    }
    if (resp && (resp.status === 429 || resp.status >= 500)) {
      lastFetchErr = new Error(`HTTP ${resp.status}`);
      resp = null;
    }
    if (resp) break;
    if (attempt < MAX_ATTEMPTS - 1) {
      await new Promise(r => setTimeout(r, 600 * (attempt + 1)));   // 退避后再试(换账号)
    }
  }
  if (!resp) {
    if (watchdogTripped) {
      throw new Error(`Trae 上游${watchdogTripped} (连接已中止)`);
    }
    const msg = (lastFetchErr && lastFetchErr.message) || '上游不可达';
    console.error(`[trae-err] 重试 ${MAX_ATTEMPTS} 次仍失败: ${msg}`);
    throw new Error(`Trae API 请求失败: ${msg}`);
  }

  if (resp.status !== 200) {
    let authRetried = false;
    while (resp.status !== 200) {
      const errText = await resp.text();
      console.error(`[trae-err] HTTP ${resp.status}: ${errText.slice(0, 300)}`);
      let code = null;
      try {
        const j = JSON.parse(errText);
        if (j && typeof j === 'object' && j.code !== undefined && j.code !== null) {
          code = j.code;
        }
      } catch { /* 非 JSON 错误体 */ }
      const msg = `Trae API ${resp.status}: ${errText.slice(0, 500)}`;

      // 2026-12-23: JWT 过期时上游回 HTTP 401 + code=1001。旧健康检查每小时
      // 才跑一次，token 若在两次检查之间到期，聊天会一直报「无法认证」，
      // DSH 还会把 AUTH 显示成「API 密钥无效」。这里用 cookie 续一次并重发
      // 原请求；续期失败才把原错误抛给客户端。
      if (resp.status === 401 && usedAcc && !authRetried
          && (String(code) === '1001' || /not able to authenticate/i.test(errText))) {
        authRetried = true;
        console.warn(`[trae-warn] ${configName} 上游 401/1001（token 过期），用 cookie 续期后重试`);
        const rr = await renewByCookie(usedAcc);
        if (rr.tok) {
          usedAcc.token = rr.tok;
          persistAccounts({ [usedAcc.uid]: rr.tok });
          console.log(`[trae-warn] token 已续期(uid=${usedAcc.uid})，重试当前请求`);
          try {
            resp = await askUpstream(usedAcc);
          } catch (e) {
            throw new Error(`Trae API 续期后重试失败: ${(e && e.message) || e}`);
          }
          continue;
        }
        console.error(`[trae-err] token 续期失败(uid=${usedAcc.uid}): kind=${rr.kind}`);
      }

      // 2026-12-23: 同一个「llm_utils_chat 端点被拒」在受限账号上还会以
      // HTTP 403 + code=4011 / access_rejected [U002] 出现（不是 200+SSE error）。
      // 之前只在 SSE 路径做 agent-v3 回退，这里的 403 会直接抛给客户端，DSH 把它
      // 归为 AUTH，界面就显示成「API 密钥无效」。现在把这条也交给 traeChat 的
      // 4011 回退判断；其它 403（例如真正的鉴权/权限错误）仍按原样抛出。
      if (String(code) === '4011' || /access_rejected\s*\[U002\]/i.test(errText)) {
        console.warn(`[trae-warn] llm_utils_chat HTTP ${resp.status} 4011/U002，交给 agent-v3 退路`);
        return { error: msg, code: code ?? 4011 };
      }
      throw new Error(msg);
    }
  }

  const reader = resp.body.getReader();
  const decoder = new TextDecoder('utf-8');
  let buffer = '';
  let currentEvent = null;
  let lastError = null;
  let lastErrorCode = null;

  // 无数据看门狗: 防上游/TTNet 挂死导致的「无限等待」。
  // 注意与心跳的区别 —— 心跳是发给客户端的保活(会重置网关的读超时),
  // 看门狗只看「上游是否给过字节」: 建连后 60s 内零字节, 或读流中途 120s
  // 无新字节, 就 abort 上游连接并抛错, 让网关/客户端立刻收到失败,
  // 而不是被自己的心跳喂成无限等待。(排队场景不受影响: 上游每 ~1.16s
  // 就有 request_wait_in_queue 事件, 计时器不断被喂, 不会误杀)
  // watchdogTripped 声明已前移到重试循环之前 (修 TDZ, 见上)
  const armWatchdog = (ms, label) => {
    return setTimeout(() => {
      if (watchdogTripped) return;
      watchdogTripped = `${label} ${Math.round(ms / 1000)}s 无上游数据`;
      console.error(`[trae-err] 看门狗触发: ${watchdogTripped} → abort 上游连接`);
      try { ac.abort(); } catch { /* ignore */ }
    }, ms);
  };
  let wd = armWatchdog(60000, '首字节');
  const FEED = () => {
    clearTimeout(wd);
    wd = armWatchdog(120000, '读流中断');
  };

  // 单行 SSE 解析 (event:/data: 分发)。抽成独立函数, 是为了流结束后能把
  // 「最后一行没有换行结尾」的残留事件再走一遍同一套逻辑 (防丢尾巴)。
  const processLine = (rawLine) => {
    const line = String(rawLine || '').replace(/\r$/, '');
    if (line.startsWith('event:')) {
      currentEvent = line.slice(6).trim();
    } else if (line.startsWith('data:')) {
      const data = line.slice(5).trim();
      if (currentEvent === 'output') {
        try {
          const obj = JSON.parse(data);
          onOutput({
            response: obj.response || '',
            reasoning_content: obj.reasoning_content || null,
            tool_calls: obj.tool_calls || null,
          });
        } catch { /* ignore */ }
      } else if (currentEvent === 'token_usage') {
        try {
          const u = JSON.parse(data);
          onUsage(u);
        } catch { /* ignore */ }
      } else if (currentEvent === 'done') {
        try {
          const d = JSON.parse(data);
          if (d.finish_reason) onDone(d.finish_reason);
        } catch { /* ignore */ }
      } else if (currentEvent === 'error') {
        try {
          const e = JSON.parse(data);
          lastError = e.message || JSON.stringify(e);
          lastErrorCode = (e && e.code !== undefined && e.code !== null) ? e.code : null;
          console.error('[trae-err] event:error:', lastError.slice(0, 300));
          onError(lastError);
        } catch { /* ignore */ }
      } else if (currentEvent === 'queue_begin') {
        // 排队开始: 此时只有 queue_id, 还拿不到位次 → 不对外发提示
        try {
          const q = JSON.parse(data);
          if (onQueue) onQueue({ phase: 'begin', queueId: q.queue_id || '', requestUuid: q.request_uuid || '' });
        } catch { /* ignore */ }
      } else if (currentEvent === 'request_wait_in_queue') {
        // 排队等待: 带实时位次 position (实测上游每 ~1.16s 推一条, 位次递但不匀速)
        try {
          const q = JSON.parse(data);
          // 注意 Number(null) === 0 且 isFinite 为真, 必须排除 null/空串
          const raw = q.position;
          const pos = (raw === null || raw === undefined || raw === '') ? NaN : Number(raw);
          if (onQueue && Number.isFinite(pos) && pos > 0) {
            onQueue({
              phase: 'wait',
              position: pos,
              message: q.message || '',
              queueId: q.queue_id || '',
              requestUuid: q.request_uuid || '',
            });
          }
        } catch { /* ignore */ }
      } else if (currentEvent === 'progress_notice') {
        // 保活事件 ("Processing_<ts>" / ";Processing"): 仅用于心跳, 不产生内容
      }
      currentEvent = null;
    }
  };

  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      FEED();
      buffer += decoder.decode(value, { stream: true });

      let nlIdx;
      while ((nlIdx = buffer.indexOf('\n')) !== -1) {
        const line = buffer.slice(0, nlIdx);
        buffer = buffer.slice(nlIdx + 1);
        processLine(line);
      }
    }
    // 流收尾(修复 2026-09-18): 冲洗 decoder 残留字节 + 解析最后一行没有换行结尾的残留事件。
    // 以前直接 break 丢弃 buffer —— 上游最后一条事件(常为结尾正文或 done)会被整条丢掉,
    // 表现为回答结尾"少一句"。
    buffer += decoder.decode();
    if (buffer.length > 0) {
      for (const line of buffer.split('\n')) processLine(line);
    }
  } catch (e) {
    // 看门狗 abort / 上游读流异常: 明确抛错, 让客户端立刻失败而非无限等待
    if (watchdogTripped) {
      lastError = `Trae 上游${watchdogTripped} (连接已中止)`;
    } else if (e && e.name === 'AbortError') {
      lastError = 'Trae 上游连接被中止 (AbortError)';
    } else {
      throw e;
    }
  } finally {
    clearTimeout(wd);
  }
  return { error: lastError, code: lastErrorCode };
}

// ======================= OpenAI SSE 格式 =======================
function openaiChunk(model, id, created, delta, finishReason) {
  return JSON.stringify({
    id, object: 'chat.completion.chunk', created, model,
    choices: [{ index: 0, delta, finish_reason: finishReason ?? null }],
  });
}

class ToolCallStreamMerger {
  constructor() {
    this.calls = new Map();
  }
  feed(traeCalls) {
    const deltas = [];
    for (const tc of traeCalls) {
      const idx = tc.index ?? 0;
      const fc = tc.function_call || tc.function || {};
      const state = this.calls.get(idx) || { id: null, type: 'function', name: '', args: '' };
      this.calls.set(idx, state);

      const delta = { index: idx };
      if (tc.id && !state.id) {
        state.id = tc.id;
        delta.id = tc.id;
        delta.type = tc.type || 'function';
      }
      const fnDelta = {};
      if (fc.name && !state.name) {
        state.name = fc.name;
        fnDelta.name = fc.name;
      }
      if (fc.arguments) {
        state.args += fc.arguments;
        fnDelta.arguments = fc.arguments;
      }
      if (Object.keys(fnDelta).length > 0) delta.function = fnDelta;
      if (Object.keys(delta).length > 1) deltas.push(delta);
    }
    return deltas;
  }
  getFinal() {
    const out = [];
    for (const [idx, s] of [...this.calls.entries()].sort((a, b) => a[0] - b[0])) {
      out.push({
        id: s.id || ('call_' + idx),
        type: s.type || 'function',
        function: { name: s.name, arguments: s.args },
      });
    }
    return out;
  }
}

// ======================= HTTP 服务 =======================
const server = http.createServer(async (req, res) => {
  res.setHeader('Access-Control-Allow-Origin', '*');
  res.setHeader('Access-Control-Allow-Methods', 'GET, POST, OPTIONS');
  res.setHeader('Access-Control-Allow-Headers', 'Content-Type, Authorization');
  if (req.method === 'OPTIONS') { res.writeHead(204); res.end(); return; }

  const url = new URL(req.url, `http://${req.headers.host}`);

  if (req.method === 'GET' && url.pathname === '/v1/models') {
    // 优先返回动态拉取的上游模型, 失败/未拉取时回退 config.json 表
    // 关键: 首次拉取尚未完成时, 等待其结束 (否则会把 config 静态兜底表当成真实列表返回,
    //       网关同步后就只剩十几个模型, 且要等 24h 才修正 —— glm/kimi/qwen 会凭空消失)
    //
    // ★ refresh=1 (加固 2026-09-27): 桌面端「刷新模型列表」→ 网关
    //   sync_models(force=True) 的 force 此前只跳过 Python 侧 24h TTL,
    //   Node 侧无任何强制重拉入口 —— 静态兜底表 15 个会被当成「同步成功」缓存。
    //   现网关透传 refresh=1: 丢弃动态缓存与失败 promise, 强制重拉上游
    //   (源码态 / 独立部署两种形态都生效, 见 providers/trae.py sync_models)。
    const wantRefresh = url.searchParams.get('refresh') === '1';
    if (wantRefresh && !dynamicRefreshing) {
      console.log('[动态模型] 收到强制刷新请求 (refresh=1), 丢弃缓存重拉上游');
      DYNAMIC_MODELS = [];
      DYNAMIC_LAST_OK = 0;
      dynamicRetryCount = 0;
      dynamicNextRetryAt = 0;
      DYNAMIC_INIT = refreshModels(true).catch(() => {});
    }
    if (!hasDynamicModels()) {
      if (!DYNAMIC_INIT) DYNAMIC_INIT = refreshModels(true).catch(() => {});
      await DYNAMIC_INIT;
    }
    // 快照兜底 (加固 2026-09-27): 重启后首拉仍失败 (上游持续 401/断网) 且无内存
    // 缓存时, 用上次成功落盘的名单 —— 完整 35 个好过 15 个静态别名表。
    // 仅补内存缓存, 不改 DYNAMIC_LAST_OK (下轮重试节奏照旧), 成功后会被覆盖。
    if (!hasDynamicModels()) {
      const snap = loadDynamicSnapshot();
      if (snap) {
        DYNAMIC_MODELS = snap;
        console.log(`[动态模型] 上游暂不可用, 已从上次快照恢复 ${snap.length} 个模型 (data/trae_models.json)`);
      }
    }
    const makeEntry = (id) => ({ id, object: 'model', created: 0, owned_by: 'trae-proxy' });
    let data;
    // source 标注: 动态=上游真实目录; fallback-static=config 静态别名表。
    // 网关 (providers/trae.py) 据此识别兜底态, 不再把 15 个假成功缓存 24h。
    let source = 'dynamic';
    if (hasDynamicModels()) {
      // 出口二次屏蔽: 缓存可能是旧版代码拉取时留下的, 或进程内被外部改写
      data = DYNAMIC_MODELS.filter(isUsableModel).map(makeEntry);
    } else {
      source = 'fallback-static';
      const fromCfg = Object.entries(CFG.models || {})
        .filter(([id]) => isUsableModel(id)).map(([id]) => makeEntry(id));
      // 补上 default_model 与反向别名, 确保 /v1/models 完整
      const seen = new Set(fromCfg.map(e => e.id));
      for (const [alias, name] of Object.entries(CFG.models || {})) {
        if (!seen.has(name) && isUsableModel(name)) { fromCfg.push(makeEntry(name)); seen.add(name); }
      }
      if (CFG.default_model && !seen.has(CFG.default_model) && isUsableModel(CFG.default_model)) {
        fromCfg.push(makeEntry(CFG.default_model));
      }
      data = fromCfg;
    }
    res.writeHead(200, { 'Content-Type': 'application/json' });
    res.end(JSON.stringify({ object: 'list', source, data }));
    return;
  }

  if (req.method === 'POST' && url.pathname === '/v1/chat/completions') {
    let raw = '';
    req.on('data', c => { raw += c; if (raw.length > 64 * 1024 * 1024) req.destroy(); });
    req.on('end', async () => {
      let body;
      try { body = JSON.parse(raw); }
      catch { res.writeHead(400, { 'Content-Type': 'application/json' }); res.end(JSON.stringify({ error: { message: 'Invalid JSON body' } })); return; }

      const model = resolveModel(body.model);
      const stream = body.stream !== false;
      // 是否补发用量尾块: 按 OpenAI 规范, 仅当客户端显式要求
      // (stream_options.include_usage) 时才发 —— 与 Python 侧各 provider 同一口径,
      // 避免给不认识该尾块的旧客户端多发一个 choices:[] 事件。
      const wantUsage = !!(body.stream_options && body.stream_options.include_usage);
      const id = 'chatcmpl-' + randomUUID().replace(/-/g, '').slice(0, 24);
      const created = Math.floor(Date.now() / 1000);
      const send = (chunk) => res.write('data: ' + chunk + '\n\n');
      // 客户端断开信号: 传给 traeChat → 与看门狗合并中止上游 (下面 res.on('close') 触发)
      const clientAbort = new AbortController();

      if (stream) {
        res.writeHead(200, {
          'Content-Type': 'text/event-stream; charset=utf-8',
          'Cache-Control': 'no-cache',
          'Connection': 'keep-alive',
          'X-Accel-Buffering': 'no',
        });

        send(openaiChunk(model, id, created, { role: 'assistant', content: '' }, null));

        const merger = new ToolCallStreamMerger();
        let finished = false;
        // 用量缓存: 上游 token_usage 事件在流尾到达, 收尾时补发 (2026-10-10 修复)。
        // 旧版此处 onUsage 是空函数, 用量被直接丢弃 —— 客户端
        // (deepseek-harness / pi-ai) 读不到 prompt_tokens, 无法计算上下文占用。
        // 非流式分支本来就带 usage, 只有流式分支漏了。
        let usage = null;
        const endStream = (fr) => {
          if (finished) return;
          finished = true;
          send(openaiChunk(model, id, created, {}, fr || 'stop'));
          // 用量尾块: choices 为空、只带 usage, 排在 finish_reason 块之后
          // (OpenAI 规范 + pi-ai 的解析顺序), 且必须在 [DONE] 之前。
          if (wantUsage) {
            send(JSON.stringify({
              id, object: 'chat.completion.chunk', created, model,
              choices: [],
              usage: usage || { prompt_tokens: 0, completion_tokens: 0, total_tokens: 0 },
            }));
          }
          res.write('data: [DONE]\n\n');
          res.end();
        };

        // 错误透传(修复 2026-09-18): 先发一条 OpenAI 风格 error 数据块, 再以
        // finish_reason='error' 收尾。以前 onError/catch 一律 endStream('stop'),
        // 上游任何失败(param invalid / model unknown / 服务不可用 / 看门狗掐断 /
        // 账号池为空 / TDZ 异常…)都被伪装成「正常说完」, 客户端只能看到一条
        // 莫名为空或半截的回复 —— 这就是 trae 通道"经常返回不全面"的直接根源。
        // error 块形态与网关 main.py 流式失败时的 {"error":{...}} 保持一致。
        const endStreamError = (msg) => {
          if (finished) return;
          const text = String(msg || 'unknown error');
          console.error('[trae-err] 流式失败透传给客户端:', text.slice(0, 300));
          try {
            send(JSON.stringify({
              id, object: 'chat.completion.chunk', created, model,
              error: { message: text.slice(0, 500), type: 'upstream_error', provider: 'trae' },
            }));
          } catch { /* 客户端可能已断开, 忽略 */ }
          endStream('error');
        };

        // 排队提示: 只报位次, 禁止百分比/ETA —— 实测位次推进不匀速
        // (112→105 用了 85s, 之后卡住 115s 没动), 算 ETA 会骗人, 不如只报第 N 位。
        // 位次**每次变化**都更新 (首条之后仍在 token 之前): 数字在变小 = 链路活着,
        // 只是上游人多 —— 这正是提示层的初衷: 用户能看出「不是网关挂了」。
        // 这些 content 块同时喂饱网关 httpx 与 DSH idleWatchdog 的空闲超时,
        // 排队十几分钟也不会被任何一层判死。
        let lastQueuePos = null;
        let sawContent = false;
        const onQueueHint = ({ phase, position }) => {
          if (sawContent || phase !== 'wait') return;
          if (position === lastQueuePos) return;      // 位次没变就不刷屏
          lastQueuePos = position;
          send(openaiChunk(model, id, created,
               { content: `⌛ 排队中，当前第 ${position} 位…\n` }, null));
        };

        // 防御性保活: 每 15s 一条 SSE 注释行 (以 ':' 开头, OpenAI 客户端会忽略)。
        // 不是为了修现有静默 (Trae 排队期本就每 ~1.16s 有事件), 而是覆盖
        // 「非排队类的首 token 前长静默」, 防上游改推流节奏后静默超时被掐断。
        const hb = setInterval(() => {
          if (finished) return;
          try { res.write(': keep-alive\n\n'); } catch { /* ignore */ }
        }, 15000);

        // 用户断开即中止上游: 客户端等不及关掉后, 不让上游队列里还挂着一个
        // 空占位次的请求 (既浪费我们的额度, 又推高后面所有人的位次)。
        // 通过 clientAbort 信号传给 traeChatOnce, 与看门狗合并监听。
        res.on('close', () => {
          if (!finished) {
            console.log(`[trae] 客户端已断开, 中止上游请求 (排队位次=${lastQueuePos ?? '无'})`);
            try { clientAbort.abort(); } catch { /* ignore */ }
          }
        });

        try {
          await traeChat(body, {
            onOutput: ({ response, reasoning_content, tool_calls }) => {
              if (response || reasoning_content ||
                  (tool_calls && tool_calls.length > 0)) sawContent = true;
              if (tool_calls && tool_calls.length > 0) {
                const deltas = merger.feed(tool_calls);
                for (const d of deltas) {
                  send(openaiChunk(model, id, created, { tool_calls: [d] }, null));
                }
              }
              if (response) send(openaiChunk(model, id, created, { content: response }, null));
              if (reasoning_content) send(openaiChunk(model, id, created, { reasoning_content }, null));
            },
            onUsage: (u) => {
              // 上游 token_usage → 归一化三段式, 供 endStream 补发用量尾块
              usage = {
                prompt_tokens: u.prompt_tokens || 0,
                completion_tokens: u.completion_tokens || 0,
                total_tokens: u.total_tokens ||
                  ((u.prompt_tokens || 0) + (u.completion_tokens || 0)),
              };
            },
            onQueue: onQueueHint,
            onDone: (fr) => endStream(fr),
            onError: (msg) => endStreamError(clientSafeError(msg)),
            signal: clientAbort.signal,
          });
          if (merger.calls.size > 0) endStream('tool_calls');
          else endStream('stop');
        } catch (e) {
          endStreamError(clientSafeError((e && e.message) || e));
        } finally {
          clearInterval(hb);
        }
      } else {
        let full = '';
        let reasoning = '';
        let usage = null;
        let finishReason = 'stop';
        let traeError = null;
        let lastQueuePos = null;
        const merger = new ToolCallStreamMerger();

        // 非流式同样: 客户端断开就中止上游, 不空占队列位次
        res.on('close', () => {
          console.log(`[trae] 客户端已断开(非流式), 中止上游请求 (排队位次=${lastQueuePos ?? '无'})`);
          try { clientAbort.abort(); } catch { /* ignore */ }
        });

        try {
          await traeChat(body, {
            onOutput: ({ response, reasoning_content, tool_calls }) => {
              if (response) full += response;
              if (reasoning_content) reasoning += reasoning_content;
              if (tool_calls && tool_calls.length > 0) merger.feed(tool_calls);
            },
            onUsage: (u) => { usage = { prompt_tokens: u.prompt_tokens, completion_tokens: u.completion_tokens, total_tokens: u.total_tokens }; },
            onQueue: ({ phase, position }) => {
              if (phase === 'wait' && Number.isFinite(position) && position > 0) {
                lastQueuePos = position;
              }
            },
            onDone: (fr) => { finishReason = fr || 'stop'; },
            onError: (msg) => { traeError = clientSafeError(msg); },
            signal: clientAbort.signal,
          });
        } catch (e) {
          traeError = clientSafeError(String(e.message || e));
        }

        const toolCalls = merger.getFinal();
        const message = { role: 'assistant', content: full || null, reasoning_content: reasoning || null };
        if (toolCalls.length > 0) {
          message.tool_calls = toolCalls;
          if (!full) message.content = null;
          finishReason = 'tool_calls';
        }
        // 排队空转: 非流式也能看出「排过队且一个字没出」, 给出可读说明而不只是空回复
        if (!traeError && !full && !reasoning && toolCalls.length === 0 &&
            lastQueuePos !== null) {
          message.content = `⌛ 排队中，当前第 ${lastQueuePos} 位…（本次未等到模型返回，请稍后重试）`;
          finishReason = 'queue_timeout';
        }
        const payload = {
          id, object: 'chat.completion', created, model,
          choices: [{ index: 0, message, finish_reason: traeError ? 'error' : finishReason }],
          usage: usage || { prompt_tokens: 0, completion_tokens: 0, total_tokens: 0 },
        };
        if (traeError) payload.error = traeError;
        res.writeHead(200, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify(payload));
      }
    });
    return;
  }

  if (req.method === 'GET' && url.pathname === '/health') {
    res.writeHead(200, { 'Content-Type': 'application/json' });
    res.end(JSON.stringify({ status: 'ok', time: new Date().toISOString() }));
    return;
  }

  // ============ 账号管理接口 (供 open-ai 桌面端「账号管理」页显示 [已失效] / 重新连接) ============
  if (req.method === 'GET' && url.pathname === '/v1/admin/accounts') {
    res.writeHead(200, { 'Content-Type': 'application/json' });
    res.end(JSON.stringify({
      accounts: ACCOUNTS.map(a => ({ name: a.name, uid: a.uid, invalid: !!a.invalid })),
    }));
    return;
  }

  if (req.method === 'POST' && url.pathname === '/v1/admin/reconnect') {
    await healthCheck('用户手动重新连接');
    res.writeHead(200, { 'Content-Type': 'application/json' });
    res.end(JSON.stringify({
      accounts: ACCOUNTS.map(a => ({ name: a.name, uid: a.uid, invalid: !!a.invalid })),
    }));
    return;
  }

  res.writeHead(404, { 'Content-Type': 'application/json' });
  res.end(JSON.stringify({ error: { message: 'Not Found' } }));
});

const PORT = CFG.port || 18787;
const HOST = CFG.listen || '127.0.0.1';

// ======================= Broker 托管模式: IPC 心跳 + 优雅退出 =======================
// 由 Broker (app_runtime.py, 进程名 open-ai-daemon.exe) 启动时通过
// OPEN_AI_FROM_BROKER=1 启用: 连接 \\.\pipe\open-ai.broker, 10s 一跳,
// 收到 shutdown 指令后停止接受新连接并退出。管道不可用时静默独立运行。
const HEARTBEAT_MS = 10000;
let hbConn = null;
let hbStopped = false;

function pipeSend(obj) {
  if (!hbConn) return false;
  try { hbConn.write(Buffer.from(obj)); return true; }
  catch (_) { try { hbConn.destroy(); } catch (_) {} hbConn = null; return false; }
}

function pipeRecv() {
  if (!hbConn) return null;
  if (hbConn._rbuf === undefined) hbConn._rbuf = Buffer.alloc(0);
  if (hbConn._rbuf.length < 4) return null;
  const len = hbConn._rbuf.readUInt32LE(0);
  if (len > 65536) { try { hbConn.destroy(); } catch (_) {} hbConn = null; return null; }
  if (hbConn._rbuf.length < 4 + len) return null;
  const payload = hbConn._rbuf.slice(4, 4 + len);
  hbConn._rbuf = hbConn._rbuf.slice(4 + len);
  try { return JSON.parse(payload.toString('utf-8')); } catch (_) { return null; }
}

function connectBroker() {
  // Windows 命名管道: 直接传字符串路径 (不能用 { pipe: ... } 选项形式)
  hbConn = net.connect(PIPE_NAME, () => {
    pipeSend(frame({ type: 'hello', role: 'trae', pid: process.pid, port: PORT }));
  });
  hbConn.on('data', (chunk) => {
    if (hbConn && hbConn._rbuf !== undefined) {
      hbConn._rbuf = Buffer.concat([hbConn._rbuf, chunk]);
    }
    for (;;) {
      const msg = pipeRecv();
      if (!msg) break;
      if (msg.type === 'shutdown') {
        console.log('[ipc] 收到 Broker 关闭指令:', msg.reason || '');
        gracefulExit('broker-shutdown');
      } else if (msg.type === 'welcome') {
        console.log('[ipc] 已向 Broker 注册 (trae)');
      }
    }
  });
  hbConn.on('error', () => { try { hbConn.destroy(); } catch (_) {} hbConn = null; });
  hbConn.on('close', () => { hbConn = null; });
}

function frame(obj) {
  const payload = Buffer.from(JSON.stringify(obj), 'utf-8');
  const head = Buffer.alloc(4);
  head.writeUInt32LE(payload.length, 0);
  return Buffer.concat([head, payload]);
}

function gracefulExit(reason) {
  hbStopped = true;
  try { server.close(() => process.exit(0)); } catch (_) { process.exit(0); }
  // 兜底: server.close 等待在途连接, 5s 强退
  setTimeout(() => process.exit(0), 5000).unref();
}

server.listen(PORT, HOST, () => {
  console.log(`Trae DeepSeek Proxy API (open-ai 内嵌) 已启动: http://${HOST}:${PORT}`);
  console.log(`  POST /v1/chat/completions  (OpenAI 兼容, 流式 + tools/function calling)`);
  console.log(`  GET  /v1/models`);
  console.log(`默认模型: ${CFG.default_model}`);
  if (ACCOUNTS.length === 0) {
    console.warn('[警告] 账号池为空! 请先在 open-ai 桌面端「账号管理」页添加 TRAE 账号');
  }
  setTimeout(() => healthCheck('启动检查'), 1000);
  setInterval(() => healthCheck('每小时定时检查'), CHECK_INTERVAL);
  // 动态模型: 之后每 MODEL_REFRESH_INTERVAL(默认1天) 刷新一次。
  // ★ 首拉时序 (治本 2026-09-27): 旧版在 t=0 立即首拉, 与 t≈1s 的启动健康检查
  //   (cookie 续期过期 token) 并发 —— 机器睡醒后 token 已失效, 首拉必吃 401,
  //   失败 promise 又被记忆化 → 动态模型缺席 24h。现改为等首次健康检查
  //   完成后再拉: token 已续新鲜, 首拉即成功。若健康检查意外失败, 90s 兜底
  //   超时照拉 (结合 refreshModels 内部的退避重试, 不会再有「永不重试」)。
  setInterval(() => { refreshModels(false).catch(() => {}); }, MODEL_REFRESH_INTERVAL);
  let dynamicBootPulled = false;
  const bootPull = () => {
    if (dynamicBootPulled) return;
    dynamicBootPulled = true;
    if (!DYNAMIC_INIT) DYNAMIC_INIT = refreshModels(true).catch(() => {});
  };
  setTimeout(bootPull, 1000 + CHECK_FIRST_HEALTH_GRACE_MS);
  console.log(`[动态模型] 首拉将随启动健康检查之后进行 (兜底 ${CHECK_FIRST_HEALTH_GRACE_MS / 1000}s), 之后每 ${MODEL_REFRESH_INTERVAL / 1000 / 3600} 小时刷新`);
  // ---- Broker 托管 ----
  if (process.env.OPEN_AI_FROM_BROKER === '1') {
    setInterval(() => {
      try {
        if (hbStopped) return;
        if (!hbConn) connectBroker();
        else pipeSend(frame({ type: 'heartbeat', role: 'trae', pid: process.pid, ts: Date.now() / 1000 }));
      } catch (e) {
        console.error('[ipc] 心跳异常 (不影响服务):', e.message);
        try { if (hbConn) hbConn.destroy(); } catch (_) {}
        hbConn = null;
      }
    }, HEARTBEAT_MS);
    console.log('[ipc] Broker 托管模式已启用 (心跳 %ds)', HEARTBEAT_MS / 1000);
  }
});
