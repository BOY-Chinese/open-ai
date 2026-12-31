'use strict';
/**
 * Trae CN agent-v5 传输层（/api/agent/v5/generate）。
 *
 * 官方客户端 3.4.x 的聊天主通道。相比 agent-v3（create_agent_task，body 需
 * AES-GCM 加密且 base64 膨胀 4/3，明文字节上限 ~128 KiB）：
 *   - 请求体是明文 JSON，实测单次请求体上限约 1 MiB（1,000,000 字节）；
 *   - mode_type=2（Max 模式）时上游自报 prompt_max_tokens=936,000
 *     （实测可用约 56 万 tokens，见 trae2api-hub#51）；
 *   - 通过 context_id + history_id_list 做服务端续轮（工具结果 / 用户追问），
 *     不必每轮重发全部历史。
 *
 * 模型差异（实测自 trae2api-hub#50 / #51）：
 *   - deepseek-v4.1-flash-1214：必须 solo_agent_remote（lite 会 HTTP 500），
 *     且上游不挂载 MCP 工具，客户端工具改用文本协议模拟：
 *     schema 写进 raw_rules 的 CLIENT_TOOLS.md，模型用 <tool_call> 文本块调用，
 *     结果以 <tool_result> 用户消息回传同一个 context。
 *   - 其余模型（如 deepseek-v4.1-flash）：solo_agent_lite，正常走 capabilities.mcp_tools。
 *
 * 协议细节参考 shuishuipingan/trae2api-hub（MIT）的 trae_v5.py / PR #50，
 * 这里用 CommonJS 重新实现。
 */

const { createHash, randomUUID } = require('crypto');
const agentV3 = require('./agent_v3');

const V5_ORIGIN = 'https://trae-api-cn.mchost.guru';
const V5_PATH = '/api/agent/v5/generate';
const V5_APP_ID = agentV3.V3_APP_ID;
// 与 trae2api-hub 验证过的客户端版本一致
const V5_CLIENT = { version: '3.4.38', code: '20261216' };

const V5_MCP_SERVER = 'client';
const V5_MCP_PREFIX = `mcp_${V5_MCP_SERVER}_`;
const EMU_MODELS = new Set(['deepseek-v4.1-flash-1214']);
const REMOTE_MODELS = new Set([
  'Kuka-T',
  'Doubao-Seed-Code',
  'qwen3.8-flash',
  'deepseek-v4.1-flash-1214',
]);
const DEFERRED_LOADERS = new Set(['ToolSearch', 'DeferExecuteTool']);
const HIST_IMAGE = '[历史图片（早前轮次已发过，本轮未重新附上）]';

const FINISH = {
  end_turn: 'stop',
  stop: 'stop',
  tool_use: 'tool_calls',
  tool_calls: 'tool_calls',
  max_tokens: 'length',
  length: 'length',
  content_filter: 'content_filter',
};

// ---------------------------------------------------------------------------
// 单次请求体上限（2026-12-30 实测 1 MiB）
// ---------------------------------------------------------------------------
// v5/generate 是明文 JSON：正文 1,000,079 字符通过（prompt_tokens=224,459），
// 1,050,079 字符被 403 {"code":4011,"message":"access_rejected [U002]"} 拒绝，
// 边界与 1 MiB（1,048,576 字节）一致；另实测约 56 万 tokens 后上游开始返回空
// 内容（trae2api-hub#51）。
// 处理策略：
//   1) 会话续轮（user_followup / tool_results）只发增量，不重发历史；
//   2) 新建会话 / 全量重放超过预算时自动压缩历史（截断旧轮 + 丢弃中间轮 + 标记）；
//   3) 压缩后仍超限（单条消息本身太大）时返回 chunkText，由上层分段投递：
//      每段作为同一 context 的一轮 user 消息发送，中间轮只要求模型确认，
//      最后一段再正常输出，从而突破单次 1 MiB 限制（受上游 ~56 万 token 总窗口约束）；
//   4) 分段数超过 MAX_CHUNKS 或单段无法装入时返回 oversize，由上层报明确错误。
const DEFAULT_MAX_BODY_BYTES = 1024 * 1024 - 4096;
const DEFAULT_MAX_CHUNKS = 3;
const COMPACT_CAPS = { text: 8000, args: 4000 };
const PINNED_FIRST_USER_BYTES = 2000;

function maxChunks() {
  const raw = Number(process.env.TRAE_V5_MAX_CHUNKS);
  return Number.isFinite(raw) && raw >= 1 ? Math.min(8, Math.floor(raw)) : DEFAULT_MAX_CHUNKS;
}

function maxBodyBytes() {
  const raw = Number(process.env.TRAE_V5_MAX_BODY_BYTES);
  return Number.isFinite(raw) && raw > 0 ? Math.floor(raw) : DEFAULT_MAX_BODY_BYTES;
}

function jsonBytes(obj) {
  try { return Buffer.byteLength(JSON.stringify(obj), 'utf8'); } catch { return Infinity; }
}

function clipBytes(s, maxBytes) {
  const str = String(s == null ? '' : s);
  if (maxBytes <= 0) return '';
  if (Buffer.byteLength(str, 'utf8') <= maxBytes) return str;
  let lo = 0;
  let hi = str.length;
  while (lo < hi) {
    const mid = (lo + hi + 1) >> 1;
    if (Buffer.byteLength(str.slice(0, mid), 'utf8') <= maxBytes) lo = mid;
    else hi = mid - 1;
  }
  return str.slice(0, lo);
}

function clipBytesTail(s, maxBytes) {
  const str = String(s == null ? '' : s);
  if (maxBytes <= 0) return '';
  if (Buffer.byteLength(str, 'utf8') <= maxBytes) return str;
  let lo = 0;
  let hi = str.length;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (Buffer.byteLength(str.slice(mid), 'utf8') <= maxBytes) hi = mid;
    else lo = mid + 1;
  }
  return str.slice(lo);
}

/** 截断文本到字节预算：保留前 60% + 后 40%，中间插入截断标记。 */
function clipText(s, maxBytes, marker = '\n...[truncated]...\n') {
  const str = String(s == null ? '' : s);
  if (Buffer.byteLength(str, 'utf8') <= maxBytes) return str;
  const mkBytes = Buffer.byteLength(marker, 'utf8');
  if (maxBytes <= mkBytes) return clipBytes(str, Math.max(0, maxBytes));
  const remain = maxBytes - mkBytes;
  const headBudget = Math.floor(remain * 0.6);
  const tailBudget = remain - headBudget;
  return clipBytes(str, headBudget) + marker + clipBytesTail(str, tailBudget);
}

/** 按 UTF-8 字节把长文本切成若干段（每段 <= maxBytes，优先在换行处断开）。 */
function splitTextByBytes(text, maxBytes) {
  const s = String(text == null ? '' : text);
  const limit = Math.max(256, Math.floor(maxBytes));
  const out = [];
  let rest = s;
  while (rest.length) {
    if (Buffer.byteLength(rest, 'utf8') <= limit) {
      out.push(rest);
      break;
    }
    let piece = clipBytes(rest, limit);
    if (piece.length < rest.length) {
      // 在段尾最后 10% 范围内找一个换行，避免把一行从中间切断
      const minBreak = Math.max(1, Math.floor(piece.length * 0.9));
      const nl = piece.lastIndexOf('\n', piece.length - 1);
      if (nl >= minBreak) piece = piece.slice(0, nl + 1);
    }
    if (!piece) break;
    out.push(piece);
    rest = rest.slice(piece.length);
  }
  return out;
}

/** 分段投递时每段的包装文本（说明这是第几段、是否最后一段）。 */
function chunkWrapper(i, n) {
  const pre = i < n
    ? `【长内容分段投递 ${i}/${n}】以下是待处理内容的一部分，请只回复：已收到。不要输出其他内容。\n\n`
    : `【长内容分段投递 ${n}/${n}（最后一段）】以上是全部待处理内容（各段按顺序拼接），请据此完成任务并给出最终回答。\n\n`;
  const suf = i < n ? '\n\n（本段结束）' : '';
  return { pre, suf };
}

/**
 * 把超限文本按字节切成 <= 单次请求上限的若干段，每段加上分段包装。
 * 返回 { chunks: string[] } 或 { chunks: null, chunkCount?, limitExceeded?, error }。
 */
function planChunkTexts(sourceText, { limit, overhead, reserve = 512 }) {
  const max = maxChunks();
  let budget = Math.floor((limit - overhead - reserve) * 0.92);
  for (let attempt = 0; attempt < 4; attempt++) {
    if (budget < 256) return { chunks: null, error: '单段可用字节预算不足' };
    const pieces = splitTextByBytes(sourceText, budget);
    if (pieces.length > max) {
      return {
        chunks: null,
        chunkCount: pieces.length,
        limitExceeded: true,
        error: `需要 ${pieces.length} 段，超过上限 ${max} 段`,
      };
    }
    const n = pieces.length;
    const chunks = pieces.map((p, idx) => {
      const w = chunkWrapper(idx + 1, n);
      return w.pre + p + w.suf;
    });
    let worst = 0;
    for (const t of chunks) {
      const escaped = Buffer.byteLength(JSON.stringify(t), 'utf8') - 2;
      worst = Math.max(worst, overhead + escaped);
    }
    if (worst <= limit) return { chunks, chunkCount: n };
    budget = Math.floor(budget * 0.9);
  }
  return { chunks: null, error: '分段后仍超过单次请求上限' };
}

// ---------------------------------------------------------------------------
// 会话状态（context_id + history_id_list）
// ---------------------------------------------------------------------------

const SESSION_MAX = 256;
const SESSION_TTL_MS = 7200 * 1000;
const sessions = new Map(); // key -> state
const byToolCall = new Map(); // tool_call_id -> key

function newState(key, conversationId) {
  return {
    key,
    conversationId,
    uid: '',
    sessionKey: '',
    modelKey: '',
    contextId: '',
    historyIdList: [],
    sessionId: '',
    userMessageId: '',
    agentRunId: '',
    pendingToolCalls: {},
    origToFull: {},
    fullToOrig: {},
    turnCount: 0,
    emuTools: false,
    updatedAt: Date.now(),
  };
}

function cleanTcids(key) {
  for (const [tid, k] of byToolCall) {
    if (k === key) byToolCall.delete(tid);
  }
}

function evictSessions(now = Date.now()) {
  for (const [k, st] of sessions) {
    if (now - st.updatedAt > SESSION_TTL_MS) {
      sessions.delete(k);
      cleanTcids(k);
    }
  }
  while (sessions.size > SESSION_MAX) {
    const oldKey = sessions.keys().next().value;
    sessions.delete(oldKey);
    cleanTcids(oldKey);
  }
}

function getSession(key) {
  if (!key) return null;
  evictSessions();
  const st = sessions.get(key);
  if (st) {
    sessions.delete(key);
    sessions.set(key, st);
  }
  return st || null;
}

function findSessionByToolCallIds(ids) {
  if (!Array.isArray(ids) || !ids.length) return null;
  evictSessions();
  for (const tid of ids) {
    const key = byToolCall.get(tid);
    if (key && sessions.has(key)) return sessions.get(key);
  }
  return null;
}

/** 按 sessionKey + modelKey 找已有会话（不区分账号，用于把长对话固定在同一账号上）。 */
function findSessionBySession(sessionKey, modelKey) {
  if (!sessionKey || !modelKey) return null;
  evictSessions();
  for (const st of sessions.values()) {
    if (st.sessionKey === sessionKey && st.modelKey === modelKey && st.contextId) return st;
  }
  return null;
}

function putSession(state) {
  if (!state || !state.key) return;
  state.updatedAt = Date.now();
  cleanTcids(state.key);
  sessions.delete(state.key);
  sessions.set(state.key, state);
  for (const tid of Object.keys(state.pendingToolCalls || {})) {
    byToolCall.set(tid, state.key);
  }
  evictSessions();
}

function invalidateSession(stateOrKey) {
  const key = typeof stateOrKey === 'string' ? stateOrKey : (stateOrKey && stateOrKey.key);
  if (!key) return;
  sessions.delete(key);
  cleanTcids(key);
}

function clearSessions() {
  sessions.clear();
  byToolCall.clear();
}

function commitState(state, meta, calls) {
  if (!state || !state.contextId || !state.historyIdList || !state.historyIdList.length) return;
  if (meta && Number.isFinite(meta.turnCount)) state.turnCount = meta.turnCount;
  state.pendingToolCalls = {};
  for (const c of calls || []) {
    if (c && c.id) state.pendingToolCalls[c.id] = c.mappedName || c.name || '';
  }
  putSession(state);
}

// ---------------------------------------------------------------------------
// 文本 / 图片 / 消息渲染
// ---------------------------------------------------------------------------

function textOfContent(content) {
  if (content == null) return '';
  if (typeof content === 'string') return content;
  if (Array.isArray(content)) {
    const out = [];
    for (const p of content) {
      if (typeof p === 'string') { out.push(p); continue; }
      if (!p || typeof p !== 'object') continue;
      if (typeof p.text === 'string') { out.push(p.text); continue; }
      if (p.type === 'image_url' || p.type === 'image' || p.image_url) {
        out.push('[image attached]');
        continue;
      }
    }
    if (out.length) return out.join('\n');
    try { return JSON.stringify(content); } catch { return String(content); }
  }
  if (typeof content === 'object') {
    if (typeof content.text === 'string') return content.text;
    try { return JSON.stringify(content); } catch { return String(content); }
  }
  return String(content);
}

function textOfPart(p) {
  if (typeof p === 'string') return p;
  if (!p || typeof p !== 'object') return '';
  if (['text', 'input_text', 'output_text'].includes(p.type) || (!p.type && 'text' in p)) {
    return String(p.text ?? p.content ?? '');
  }
  return '';
}

function imageUrlOf(part) {
  if (!part || typeof part !== 'object') return null;
  const img = part.image_url;
  if (img && typeof img === 'object' && typeof img.url === 'string') return img.url;
  if (typeof img === 'string') return img;
  const ptype = String(part.type || '').toLowerCase();
  if (['image_url', 'image', 'input_image'].includes(ptype) || 'image_url' in part) {
    for (const key of ['url', 'image', 'data']) {
      const val = part[key];
      if (typeof val === 'string' && val) return val;
      if (val && typeof val === 'object' && typeof val.url === 'string') return val.url;
    }
  }
  return null;
}

/** 当前轮：末尾连续 user/tool 消息（忽略末尾的 system/developer 通知）。 */
function activeTurnStart(messages) {
  if (!Array.isArray(messages)) return 0;
  let j = messages.length - 1;
  while (j >= 0) {
    const role = String((messages[j] && messages[j].role) || '').toLowerCase();
    if (role === 'system' || role === 'developer') j--;
    else break;
  }
  if (j < 0) return messages.length;
  const role = String((messages[j] && messages[j].role) || '').toLowerCase();
  if (role !== 'user' && role !== 'tool' && role !== 'function') return messages.length;
  let start = j;
  while (start > 0) {
    const r = String((messages[start - 1] && messages[start - 1].role) || '').toLowerCase();
    if (r === 'user' || r === 'tool' || r === 'function') start--;
    else break;
  }
  return start;
}

/** 解析并收集当前轮内联图片（历史轮次图片只做文字占位）。 */
function prepareImages(messages) {
  const limits = agentV3.imageLimits();
  const start = activeTurnStart(messages);
  const images = [];
  let remaining = limits.total;
  for (let mi = start; mi < messages.length; mi++) {
    const m = messages[mi];
    if (!m || typeof m !== 'object' || !Array.isArray(m.content)) continue;
    for (let pi = 0; pi < m.content.length; pi++) {
      const url = imageUrlOf(m.content[pi]);
      if (url === null) continue;
      const limit = Math.min(limits.max, remaining);
      let parsed;
      try {
        parsed = agentV3.parseInlineImage(url, limit);
      } catch (e) {
        if (remaining < limits.max && /size limit/i.test(e.message)) {
          throw new Error(`agent-v5 image total size limit exceeded (${limits.total} bytes)`);
        }
        throw e;
      }
      remaining -= parsed.data.length;
      images.push({
        ...parsed,
        msgIndex: mi,
        partIndex: pi,
        sha256: createHash('sha256').update(parsed.data).digest('hex'),
      });
    }
  }
  return { start, images };
}

function renderMessage(msg, { messages, start, imageMap }) {
  const idx = messages.indexOf(msg);
  const content = msg && msg.content;
  const items = content == null
    ? []
    : (typeof content === 'string' ? [{ type: 'text', text: content }] : (Array.isArray(content) ? content : [content]));
  const pieces = [];
  let imgNo = 0;
  for (let pi = 0; pi < items.length; pi++) {
    const part = items[pi];
    const url = imageUrlOf(part);
    if (url !== null) {
      if (idx >= start) {
        const hit = (imageMap || []).find((x) => x.msgIndex === idx && x.partIndex === pi);
        if (hit) {
          imgNo++;
          pieces.push(`[Image #${imgNo}]`);
          continue;
        }
      }
      pieces.push(HIST_IMAGE);
      continue;
    }
    const t = textOfPart(part);
    if (t) pieces.push(t);
  }
  return pieces.join('\n').trim();
}

function formatTurn(msg, opts, caps = null) {
  const role = String((msg && msg.role) || 'user').toLowerCase();
  let txt = renderMessage(msg, opts);
  const parts = [];
  if (role === 'assistant') {
    if (caps) txt = clipText(txt, caps.text);
    if (txt) parts.push('Assistant: ' + txt);
    for (const tc of Array.isArray(msg.tool_calls) ? msg.tool_calls : []) {
      const fn = (tc && tc.function) || (tc && tc.function_call) || {};
      const name = fn.name || (tc && tc.name) || 'tool';
      let args = fn.arguments !== undefined ? fn.arguments : (tc && tc.arguments);
      if (args === undefined || args === null) args = '{}';
      if (typeof args !== 'string') args = JSON.stringify(args);
      if (caps) args = clipText(args, caps.args);
      parts.push(`Assistant [tool_call ${name}(${(tc && tc.id) || ''})]: ${args}`);
    }
  } else if (role === 'tool' || role === 'function') {
    if (caps) txt = clipText(txt, caps.text);
    const id = (msg && msg.tool_call_id) || '';
    parts.push(`Tool(${id}): ${txt}`);
  } else if (role === 'user') {
    if (caps) txt = clipText(txt, caps.text);
    if (txt) parts.push('User: ' + txt);
  } else {
    if (caps) txt = clipText(txt, caps.text);
    if (txt) parts.push(`${role}: ${txt}`);
  }
  return parts.join('\n\n');
}

const FRESH_TOOL_SUFFIX = '\n\nContinue directly from the latest tool outputs above. Do NOT re-read files already shown in the transcript unless they changed.';

/** 拼装新会话的 transcript 文本（最新 user 只作为 User (latest) 出现一次）。 */
function assembleFreshText(fmt, lastRole, startIdx, pinned) {
  const lastIdx = fmt.length - 1;
  const end = lastRole === 'user' ? lastIdx : lastIdx + 1;
  const body = fmt.slice(startIdx, end).filter(Boolean).join('\n\n');
  const omitted = Math.max(0, startIdx - (pinned ? 1 : 0));
  const marker = omitted > 0
    ? `...(earlier history compacted to fit upstream single-request limit; ${omitted} earlier turns omitted)...\n\n`
    : '';
  const head = (pinned ? pinned + '\n\n' : '') + marker;
  if (lastRole === 'user') {
    let lastTxt = fmt[lastIdx] || '';
    if (lastTxt.startsWith('User: ')) lastTxt = lastTxt.slice(6);
    return '## Conversation Transcript\n\n' + head + body
      + (lastTxt ? '\n\nUser (latest): ' + lastTxt : '')
      + '\n\nRespond to the latest user message above.';
  }
  return '## Conversation Transcript\n\n' + head + body + FRESH_TOOL_SUFFIX;
}

/**
 * 生成新会话的 user_message 文本，必要时压缩到 maxBytes 以内。
 * 返回 { text, omitted, bytes, oversize, oversizeBytes, truncated }。
 */
function buildFreshText(turns, renderOpts, lastRole, maxBytes, { compact = false } = {}) {
  if (turns.length === 1 && lastRole === 'user') {
    const txt = renderMessage(turns[0], renderOpts) || 'Describe the attached image.';
    const bytes = Buffer.byteLength(txt, 'utf8');
    return {
      text: txt, omitted: 0, bytes, oversize: bytes > maxBytes,
      oversizeBytes: bytes, truncated: false, chunkSources: [txt],
    };
  }

  const fullFmt = turns.map((m) => formatTurn(m, renderOpts, null));
  const fullText = assembleFreshText(fullFmt, lastRole, 0, '');
  const fullBytes = Buffer.byteLength(fullText, 'utf8');
  if (!compact && fullBytes <= maxBytes) {
    return { text: fullText, omitted: 0, bytes: fullBytes, oversize: false, truncated: false, chunkSources: [fullText] };
  }

  // 压缩：历史轮按预算动态截断；最新 user 消息保留原文（超限则报 oversize），最新 tool 结果可截断
  const perTurnCap = Math.max(
    COMPACT_CAPS.text,
    Math.min(200000, Math.floor(maxBytes / Math.max(2, turns.length)) - 1024),
  );
  const compactCaps = { text: perTurnCap, args: Math.max(COMPACT_CAPS.args, Math.floor(perTurnCap / 2)) };
  const fmt = fullFmt.map((p, i) => {
    const isLast = i === turns.length - 1;
    const role = String((turns[i] && turns[i].role) || '').toLowerCase();
    if (isLast && role === 'user') return p;
    return formatTurn(turns[i], renderOpts, compactCaps);
  });
  const lastIdx = fmt.length - 1;
  const wrapperBytes = Buffer.byteLength(assembleFreshText([''], lastRole, 0, ''), 'utf8');
  let lastCost = 0;
  if (lastRole === 'user') {
    let lastTxt = fmt[lastIdx] || '';
    if (lastTxt.startsWith('User: ')) lastTxt = lastTxt.slice(6);
    lastCost = Buffer.byteLength(lastTxt, 'utf8');
  } else {
    lastCost = Buffer.byteLength(fmt[lastIdx] || '', 'utf8');
  }
  if (wrapperBytes + lastCost > maxBytes) {
    if (lastRole === 'user') {
      const compactText = assembleFreshText(fmt, lastRole, lastIdx, '');
      const compactBytes = Buffer.byteLength(compactText, 'utf8');
      return {
        text: compactText,
        omitted: turns.length - 1,
        bytes: compactBytes,
        oversize: compactBytes > maxBytes,
        oversizeBytes: compactBytes,
        truncated: true,
        chunkSources: [fullText, compactText],
      };
    }
    const room = Math.max(256, maxBytes - wrapperBytes - 64);
    fmt[lastIdx] = clipText(fmt[lastIdx] || '', room);
    lastCost = Buffer.byteLength(fmt[lastIdx], 'utf8');
  }

  // 从最新轮往前塞历史，直到预算用尽
  let startIdx = lastIdx;
  let total = wrapperBytes + lastCost;
  for (let i = lastIdx - 1; i >= 0; i--) {
    const pieceBytes = Buffer.byteLength(fmt[i] || '', 'utf8') + 2;
    if (total + pieceBytes > maxBytes) break;
    total += pieceBytes;
    startIdx = i;
  }

  // 首条 user 若被丢掉，尽量把它的前段钉在最前面
  let pinned = '';
  const firstUserIdx = turns.findIndex((m) => String((m && m.role) || '').toLowerCase() === 'user');
  if (firstUserIdx >= 0 && firstUserIdx < startIdx) {
    const room = maxBytes - total - 256;
    if (room >= 256) pinned = clipText(fmt[firstUserIdx] || '', Math.min(room, PINNED_FIRST_USER_BYTES));
  }
  let text = assembleFreshText(fmt, lastRole, startIdx, pinned);
  let bytes = Buffer.byteLength(text, 'utf8');
  if (bytes > maxBytes && pinned) {
    pinned = '';
    text = assembleFreshText(fmt, lastRole, startIdx, pinned);
    bytes = Buffer.byteLength(text, 'utf8');
  }
  const omitted = Math.max(0, startIdx - (pinned ? 1 : 0));
  const truncated = startIdx > 0 || fmt.some((p, i) => p !== fullFmt[i]);
  const oversize = bytes > maxBytes;
  return {
    text,
    omitted,
    bytes,
    oversize,
    oversizeBytes: bytes,
    truncated,
    chunkSources: oversize ? [fullText, text] : [text],
  };
}

function splitSystemAndTurns(messages) {
  const sys = [];
  const turns = [];
  for (const m of messages || []) {
    if (!m || typeof m !== 'object') continue;
    const role = String(m.role || '').toLowerCase();
    if (role === 'system' || role === 'developer') {
      const t = textOfContent(m.content).trim();
      if (t) sys.push(t);
    } else {
      turns.push(m);
    }
  }
  return { sys: sys.join('\n\n'), turns };
}

function trailingToolMessages(turns) {
  const out = [];
  for (let i = turns.length - 1; i >= 0; i--) {
    const role = String((turns[i] && turns[i].role) || '').toLowerCase();
    if (role === 'tool' || role === 'function') out.push(turns[i]);
    else break;
  }
  return out.reverse();
}

// ---------------------------------------------------------------------------
// 工具声明（MCP capabilities / emu 文本协议）
// ---------------------------------------------------------------------------

function safeToolName(orig, used) {
  let base = String(orig || 'tool').replace(/[^A-Za-z0-9_]+/g, '_').replace(/^_+|_+$/g, '') || 'tool';
  if (base.length > 48) {
    base = base.slice(0, 41) + '_' + createHash('sha1').update(String(orig)).digest('hex').slice(0, 6);
  }
  let cand = base;
  let n = 2;
  while (used.has(cand)) {
    cand = base.slice(0, 44) + '_' + n;
    n++;
  }
  used.add(cand);
  return cand;
}

function buildCapabilities(tools) {
  const origToFull = {};
  const fullToOrig = {};
  const used = new Set();
  const defs = [];
  const names = [];
  const avail = [];
  for (const item of tools || []) {
    if (!item || typeof item !== 'object') continue;
    const fn = item.function && typeof item.function === 'object' ? item.function : item;
    const orig = String((fn && fn.name) || '').trim();
    if (!orig || orig in origToFull) continue;
    const safe = safeToolName(orig, used);
    const full = V5_MCP_PREFIX + safe;
    origToFull[orig] = full;
    fullToOrig[full] = orig;
    if (!(safe in fullToOrig)) fullToOrig[safe] = orig;
    let schema = fn.parameters ?? { type: 'object', properties: {} };
    if (typeof schema !== 'string') {
      try { schema = JSON.stringify(schema); } catch { schema = '{"type":"object","properties":{}}'; }
    }
    defs.push({
      name: safe,
      label: safe,
      full_label: full,
      description: String(fn.description ?? ''),
      input_schema: schema,
    });
    names.push(safe);
    avail.push(full);
  }
  // 2026-12-26 起 solo_agent_lite 准入门槛：available_tool_list >= 10 项，
  // 空数组/工具很少时直接 403 4011 access_rejected [U002]。与 v3 同款补 16 个
  // 占位槽；真实工具声明仍走 mcp_tools/mcp_tool_names，占位槽只用于过闸。
  // 无工具（纯聊天）时也要带 capabilities，否则 lite 同样 403 U002。
  let slot = 0;
  while (avail.length < 16) avail.push(`__trae_client_tool_slot_${slot++}`);
  return {
    caps: {
      available_tool_list: avail,
      mcp_tool_names: names.length ? { [V5_MCP_SERVER]: names } : {},
      mcp_tools: defs.length ? [{
        server_name: V5_MCP_SERVER,
        server_label: V5_MCP_SERVER,
        defer_loading: false,
        tools: defs,
      }] : [],
    },
    origToFull,
    fullToOrig,
  };
}

function stripSchemaDescriptions(v) {
  if (Array.isArray(v)) return v.map(stripSchemaDescriptions);
  if (v && typeof v === 'object') {
    const out = {};
    for (const [k, val] of Object.entries(v)) {
      if (k === 'description') continue;
      out[k] = stripSchemaDescriptions(val);
    }
    return out;
  }
  return v;
}

/**
 * 上游对单条 raw_rules 有体积上限（实测 ~53 KiB 会被静默丢弃，13 KiB 正常，
 * 见 trae2api-hub#51）。这里把工具定义压到 ~20 KB 以内。
 */
function buildEmuToolRules(tools) {
  const raw = [];
  const seen = new Set();
  for (const item of tools || []) {
    if (!item || typeof item !== 'object') continue;
    const fn = item.function && typeof item.function === 'object' ? item.function : item;
    const name = String((fn && fn.name) || '').trim();
    if (!name || seen.has(name)) continue;
    // ToolSearch / DeferExecuteTool 是客户端用来加载“延迟工具”的加载器；
    // emu 模式已把所有客户端工具定义直接内联进 CLIENT_TOOLS.md，不需要也不应该
    // 再让模型调用加载器（否则它会用上游内部 ToolSearch 的旧参数去调，陷入循环）。
    if (DEFERRED_LOADERS.has(name)) continue;
    seen.add(name);
    let params = fn.parameters;
    if (typeof params === 'string') {
      try { params = JSON.parse(params); } catch { params = { type: 'object', properties: {} }; }
    }
    if (!params || typeof params !== 'object') params = { type: 'object', properties: {} };
    raw.push({ name, description: String(fn.description ?? '').trim(), parameters: params });
  }
  if (!raw.length) return null;

  const render = (defs) => {
    let schema;
    try { schema = JSON.stringify(defs); } catch { return null; }
    return (
      'You can call client-side tools. Tool definitions (JSON array):\n<tools>\n'
      + schema
      + '\n</tools>\n'
      + 'To call a tool, reply with exactly one block per call:\n'
      + '<tool_call>\n{"name": "<tool name>", "arguments": {<arguments>}}\n</tool_call>\n'
      + 'Emit several blocks in one reply only when the calls are independent. After the '
      + 'blocks, stop and wait; never predict or invent tool output. Tool results arrive in '
      + 'the next user message, one block per call:\n'
      + '<tool_result tool="<tool name>">\n<result>\n</tool_result>\n'
      + 'Do not use ToolSearch or DeferExecuteTool; the schemas above are complete. '
      + 'Do not emit any other tool-call markup (such as DSML); only <tool_call> JSON blocks.'
    );
  };

  let rule = render(raw);
  if (rule && rule.length > 20000) {
    const trimmed = raw.map((d) => ({
      ...d,
      description: d.description.slice(0, 120),
      parameters: stripSchemaDescriptions(d.parameters),
    }));
    rule = render(trimmed);
  }
  if (rule && rule.length > 24000) {
    const bare = raw.map((d) => ({
      name: d.name,
      description: '',
      parameters: stripSchemaDescriptions(d.parameters),
    }));
    rule = render(bare);
  }
  return rule;
}

// ---------------------------------------------------------------------------
// <tool_call> 文本协议解析器（deepseek-v4.1-flash-1214 等 emu 模型）
// ---------------------------------------------------------------------------

function partialSuffixLen(buf, tag) {
  const limit = Math.min(buf.length, tag.length - 1);
  for (let k = limit; k > 0; k--) {
    if (buf.endsWith(tag.slice(0, k))) return k;
  }
  return 0;
}

function extractJsonPrefix(text) {
  const s = String(text || '').trim();
  const first = s.search(/[[{]/);
  if (first < 0) return null;
  const open = s[first];
  const close = open === '{' ? '}' : ']';
  let depth = 0;
  let inStr = false;
  let esc = false;
  for (let i = first; i < s.length; i++) {
    const ch = s[i];
    if (inStr) {
      if (esc) esc = false;
      else if (ch === '\\') esc = true;
      else if (ch === '"') inStr = false;
      continue;
    }
    if (ch === '"') { inStr = true; continue; }
    if (ch === open) depth++;
    else if (ch === close) {
      depth--;
      if (depth === 0) return s.slice(first, i + 1);
    }
  }
  return null;
}

function parseEmuCall(raw) {
  let text = String(raw || '').trim();
  text = text.replace(/^```[A-Za-z]*\s*/, '').replace(/\s*```$/, '');
  let obj = null;
  try {
    obj = JSON.parse(text);
  } catch {
    const frag = extractJsonPrefix(text);
    if (frag) {
      try { obj = JSON.parse(frag); } catch { /* ignore */ }
    }
  }
  if (!obj) return [['', text]];
  const items = Array.isArray(obj) ? obj : [obj];
  const out = [];
  for (const item of items) {
    if (!item || typeof item !== 'object') continue;
    const fn = item.function && typeof item.function === 'object' ? item.function : item;
    const name = String(fn.name || fn.tool_name || '').trim();
    let args = fn.arguments !== undefined
      ? fn.arguments
      : (fn.args !== undefined ? fn.args : fn.parameters);
    if (typeof args === 'string') {
      try { args = args.trim() ? JSON.parse(args) : {}; } catch { args = { input: args }; }
    }
    if (args === null || args === undefined) args = {};
    if (typeof args !== 'object' || Array.isArray(args)) args = { input: args };
    out.push([name, JSON.stringify(args)]);
  }
  return out.length ? out : [['', text]];
}

class EmuToolCallParser {
  constructor() {
    this.buf = '';
    this.inCall = false;
    this.calls = []; // [[tool_name, args_json_str], ...]
    this.stripLeadFence = false;
  }

  feed(chunk) {
    this.buf += String(chunk || '');
    const out = [];
    for (;;) {
      if (this.inCall) {
        const end = this.buf.indexOf('</tool_call>');
        if (end < 0) return out.join('');
        this.calls.push(...parseEmuCall(this.buf.slice(0, end)));
        this.buf = this.buf.slice(end + '</tool_call>'.length);
        this.inCall = false;
        this.stripLeadFence = true;
        continue;
      }
      if (this.stripLeadFence) {
        const m = /^\s*```[A-Za-z]*[ \t]*\r?\n?/.exec(this.buf);
        if (m) this.buf = this.buf.slice(m[0].length);
        this.stripLeadFence = false;
      }
      const start = this.buf.indexOf('<tool_call>');
      if (start < 0) {
        const keep = partialSuffixLen(this.buf, '<tool_call>');
        const emit = this.buf.slice(0, this.buf.length - keep);
        this.buf = this.buf.slice(this.buf.length - keep);
        if (emit) out.push(emit);
        return out.join('');
      }
      const head = this.buf.slice(0, start).replace(/```[A-Za-z]*[ \t]*\r?\n?\s*$/, '');
      this.buf = this.buf.slice(start + '<tool_call>'.length);
      this.inCall = true;
      if (head) out.push(head);
    }
  }

  flush() {
    let out = '';
    if (this.inCall) {
      if (this.buf.trim()) this.calls.push(...parseEmuCall(this.buf));
    } else if (this.buf) {
      out = this.buf;
    }
    this.buf = '';
    return out;
  }
}

// ---------------------------------------------------------------------------
// 请求构造
// ---------------------------------------------------------------------------

function isEmuModel(modelKey) {
  return EMU_MODELS.has(String(modelKey || '').trim());
}

// 2026-12-30 修正：优先 solo_agent_lite + capabilities.mcp_tools（原生工具调用）。
// 之前误判 lite 不可用，是因为没补 available_tool_list 占位槽导致 403 U002；
// 补满 16 项后 lite 正常 200，且 metadata.allowed_tool_names 会挂载全部
// mcp_client_* 工具，模型可原生 function call（tool_call_delta 直接下发）。
// 仅当 lite 明确不支持该模型（4023 model config not found / 5xx）时，
// server 才会回退 solo_agent_remote + emu 文本协议。
const LITE_MODEL_ALIASES = {
  // 1214 在 lite 下无独立配置，但目录里 deepseek-v4.1-flash 已更新为
  // V4.1-Flash-1214 版本（catalog 描述可证），映射过去即可用原生工具。
  'deepseek-v4.1-flash-1214': 'deepseek-v4.1-flash',
};

function resolveAgentType(modelKey) {
  return 'solo_agent_lite';
}

function usesEmuTools(agentType) {
  return agentType === 'solo_agent_remote';
}

function makeTurn(state) {
  if (!state.userMessageId) state.userMessageId = randomUUID();
  if (!state.agentRunId) state.agentRunId = randomUUID();
  return {
    session_id: state.conversationId,
    conversation_id: state.conversationId,
    user_message_id: state.userMessageId,
    agent_run_id: state.agentRunId,
  };
}

/**
 * 构造 /api/agent/v5/generate 的 JSON body。
 * 返回 { body, state, meta, emu, fullToOrig }；空对话返回 null。
 * imageMap: [{ msgIndex, partIndex, imageId }]，由调用方上传当前轮图片后传入。
 */
function buildRequest({
  messages,
  tools,
  modelKey,
  displayName,
  acc,
  device,
  sessionKey,
  maxMode = false,
  effort = '',
  imageMap = [],
  forceFresh = false,
  forceCompact = false,
  byteBudget,
  agentTypeOverride = '',
  emuOverride,
}) {
  const limit = Math.max(1000, Number(byteBudget) || maxBodyBytes());
  const agentType = agentTypeOverride || resolveAgentType(modelKey);
  const emu = emuOverride !== undefined
    ? !!emuOverride
    : (usesEmuTools(agentType) && Array.isArray(tools) && tools.length > 0);
  const { sys, turns } = splitSystemAndTurns(messages);
  if (!turns.length) return null;
  const last = turns[turns.length - 1];
  const lastRole = String((last && last.role) || '').toLowerCase();
  const trailingTools = trailingToolMessages(turns);
  const trailingTcids = trailingTools
    .map((m) => String(m.tool_call_id || '').trim())
    .filter(Boolean);
  const cacheKey = sessionKey ? `${acc.uid}::${sessionKey}::${modelKey}` : '';

  let state = null;
  if (!forceFresh) {
    if (cacheKey) state = getSession(cacheKey);
    if (!state && trailingTcids.length) state = findSessionByToolCallIds(trailingTcids);
  }
  const imgStart = activeTurnStart(messages);
  const renderOpts = { messages, start: imgStart, imageMap };

  // 1) 工具结果续轮
  if (state && state.contextId && state.historyIdList.length && trailingTools.length
      && trailingTcids.some((id) => id in (state.pendingToolCalls || {}))) {
    const turn = makeTurn(state);
    let body;
    let truncated = false;
    if (state.emuTools) {
      const blocks = trailingTools.map((m) => {
        const id = String(m.tool_call_id || '').trim();
        const name = state.pendingToolCalls[id] || String(m.name || '').trim();
        let txt = textOfContent(m.content);
        if (m.is_error) txt = 'Error: ' + (txt || 'tool execution failed');
        return `<tool_result tool="${name}">\n${txt}\n</tool_result>`;
      });
      let toolText = 'Tool results:\n' + blocks.join('\n');
      body = {
        context_id: state.contextId,
        history_id_list: state.historyIdList.slice(),
        turn,
        input: {
          user_message: {
            messages: [{ type: 'text', text_content: toolText }],
          },
        },
      };
      if (jsonBytes(body) > limit) {
        const overhead = jsonBytes({
          ...body,
          input: { user_message: { messages: [{ type: 'text', text_content: '' }] } },
        });
        toolText = clipText(toolText, Math.max(256, limit - overhead - 128));
        body.input.user_message.messages[0].text_content = toolText;
        truncated = true;
      }
    } else {
      const results = trailingTools.map((m) => {
        const id = String(m.tool_call_id || '').trim();
        const mapped = (state.pendingToolCalls || {})[id] || '';
        const name = mapped
          || (m.name ? ((state.origToFull || {})[m.name] || String(m.name)) : '');
        const txt = textOfContent(m.content);
        const isErr = !!m.is_error;
        return {
          tool_call_id: id,
          tool_name: name,
          status: isErr ? 'error' : 'success',
          content: txt,
          output: txt,
        };
      });
      body = {
        context_id: state.contextId,
        history_id_list: state.historyIdList.slice(),
        turn,
        input: { tool_results: { results } },
      };
      if (jsonBytes(body) > limit) {
        const overhead = jsonBytes({
          ...body,
          input: {
            tool_results: {
              results: results.map((r) => ({ ...r, content: '', output: '' })),
            },
          },
        });
        const room = Math.max(256, limit - overhead - 128);
        const per = Math.max(128, Math.floor(room / Math.max(1, results.length)));
        for (const r of results) {
          r.content = clipText(r.content, per);
          r.output = clipText(r.output, per);
        }
        truncated = true;
      }
    }
    const bodyBytes = jsonBytes(body);
    return {
      body,
      state,
      meta: {
        mode: 'tool_results',
        turnCount: turns.length,
        emuTools: !!state.emuTools,
        bodyBytes,
        oversize: bodyBytes > limit,
        oversizeBytes: bodyBytes,
        truncated,
      },
      emu: !!state.emuTools,
      fullToOrig: state.fullToOrig || {},
    };
  }

  // 2) 用户追问续轮（比上一轮长，且新增部分只有 assistant/tool，末尾是 user）
  if (state && state.contextId && state.historyIdList.length && lastRole === 'user'
      && state.turnCount > 0 && turns.length > state.turnCount
      && turns.slice(state.turnCount, turns.length - 1)
        .every((m) => ['assistant', 'tool', 'function'].includes(String((m && m.role) || '').toLowerCase()))) {
    const turn = makeTurn(state);
    const lastIdx = messages.indexOf(last);
    const followMap = (imageMap || []).filter((x) => x.msgIndex === lastIdx);
    const lastTxt = renderMessage(last, { messages, start: lastIdx, imageMap: followMap }) || 'Continue.';
    const umsg = { messages: [{ type: 'text', text_content: lastTxt }] };
    const seenIds = new Set();
    for (const x of followMap) {
      if (!x.imageId || seenIds.has(x.imageId)) continue;
      seenIds.add(x.imageId);
      umsg.messages.push({ type: 'image', image_id: x.imageId });
    }
    const followBody = {
      context_id: state.contextId,
      history_id_list: state.historyIdList.slice(),
      turn,
      input: { user_message: umsg },
    };
    const followBytes = jsonBytes(followBody);
    if (followBytes <= limit) {
      return {
        body: followBody,
        state,
        meta: {
          mode: 'user_followup',
          turnCount: turns.length,
          emuTools: !!state.emuTools,
          bodyBytes: followBytes,
          oversize: false,
          oversizeBytes: followBytes,
          truncated: false,
        },
        emu: !!state.emuTools,
        fullToOrig: state.fullToOrig || {},
      };
    }
    // 单条追问本身超过单次上限：放弃续轮，走下面的新会话压缩/分段投递路径
  }

  // 3) 新会话（首轮或无法续轮时的全量重放）
  const convId = cacheKey && !forceFresh
    ? createHash('sha256').update(cacheKey).digest('hex').slice(0, 24)
    : randomUUID().replace(/-/g, '').slice(0, 24);
  const effKey = cacheKey || `ephem::${acc.uid}::${modelKey}::${convId}`;
  const next = newState(effKey, convId);
  next.uid = String(acc.uid ?? '');
  next.sessionKey = sessionKey || '';
  next.modelKey = modelKey;
  const capsRes = emu
    ? { caps: null, origToFull: {}, fullToOrig: {} }
    : buildCapabilities(tools);
  next.origToFull = capsRes.origToFull;
  next.fullToOrig = capsRes.fullToOrig;
  next.emuTools = emu;

  const rawRules = [];
  if (sys) {
    rawRules.push({
      file_path: 'SYSTEM_INSTRUCTIONS.md',
      content: sys,
      rule_type: 'always_apply',
    });
  }
  if (emu) {
    const emuRule = buildEmuToolRules(tools);
    if (emuRule) {
      rawRules.push({
        file_path: 'CLIENT_TOOLS.md',
        content: emuRule,
        rule_type: 'always_apply',
      });
    }
  }

  const umsg = { messages: [{ type: 'text', text_content: '' }] };
  const seenIds = new Set();
  for (const x of imageMap || []) {
    if (!x.imageId || seenIds.has(x.imageId)) continue;
    seenIds.add(x.imageId);
    umsg.messages.push({ type: 'image', image_id: x.imageId });
  }

  const mappedLite = agentType === 'solo_agent_lite' ? (LITE_MODEL_ALIASES[modelKey] || '') : '';
  const agentCfg = {
    agent_type: agentType,
    config_name: mappedLite || modelKey,
    model_name: mappedLite ? mappedLite : (displayName || modelKey),
  };
  if (maxMode) agentCfg.mode_type = 2;
  if (effort) {
    agentCfg.reasoning_effort = String(effort);
    agentCfg.reasoning_effort_level = String(effort);
    if (String(effort) === 'none') agentCfg.thinking_type = 'disabled';
  }
  const runContext = { agent: agentCfg };
  if (rawRules.length) runContext.base_render_context = { raw_rules: rawRules };
  if (capsRes.caps) runContext.capabilities = capsRes.caps;

  const body = {
    history_id_list: [],
    turn: makeTurn(next),
    input: { user_message: umsg },
    run_context: runContext,
  };

  // 单次请求体预算（实测 ~1 MiB）：超限时压缩历史；单条消息本身超限则标 oversize。
  const setText = (t) => { body.input.user_message.messages[0].text_content = t; };
  setText('');
  const overhead = jsonBytes(body);
  const metaBase = {
    mode: 'fresh',
    turnCount: turns.length,
    images: seenIds.size,
    emuTools: emu,
  };
  if (overhead + 1024 > limit) {
    return {
      body,
      state: next,
      meta: {
        ...metaBase,
        bodyBytes: overhead,
        oversize: true,
        oversizeBytes: overhead,
        compacted: false,
        omittedTurns: 0,
        truncated: false,
      },
      emu,
      fullToOrig: capsRes.fullToOrig,
    };
  }

  let textBudget = Math.max(1024, limit - overhead - 128);
  let fresh = buildFreshText(turns, renderOpts, lastRole, textBudget, { compact: !!forceCompact });
  if (!fresh.oversize) {
    setText(fresh.text);
    const actual = jsonBytes(body);
    if (actual > limit) {
      // JSON 转义（换行/引号）会额外占字节：按比例收紧预算再压一次
      textBudget = Math.max(1024, Math.floor(textBudget * (limit / actual) * 0.96));
      fresh = buildFreshText(turns, renderOpts, lastRole, textBudget, { compact: true });
      if (!fresh.oversize) setText(fresh.text);
    }
  }
  const bodyBytes = fresh.oversize ? overhead + fresh.oversizeBytes : jsonBytes(body);
  const oversize = fresh.oversize || bodyBytes > limit;
  const meta = {
    ...metaBase,
    bodyBytes,
    oversize,
    oversizeBytes: fresh.oversizeBytes || bodyBytes,
    compacted: (fresh.omitted || 0) > 0,
    omittedTurns: fresh.omitted || 0,
    truncated: !!fresh.truncated,
  };

  // 压缩后仍超限（单条消息/历史本身就超过单次上限）：尝试分段投递。
  // 依次尝试「完整文本 → 压缩文本」，选第一个能在 MAX_CHUNKS 段内装下的方案。
  if (oversize) {
    const sources = Array.isArray(fresh.chunkSources) && fresh.chunkSources.length
      ? fresh.chunkSources
      : [fresh.text || ''];
    let plan = null;
    for (const src of sources) {
      if (!src) continue;
      const p = planChunkTexts(src, { limit, overhead });
      if (p.chunks) { plan = p; break; }
      if (!plan) plan = p;
    }
    if (plan && plan.chunks) {
      setText(plan.chunks[0]);
      meta.chunked = true;
      meta.chunkTexts = plan.chunks;
      meta.chunkCount = plan.chunks.length;
      meta.oversize = false;
      meta.bodyBytes = jsonBytes(body);
    } else {
      meta.chunked = false;
      meta.chunkError = (plan && plan.error) || '无法分段投递';
      meta.chunkCount = plan && plan.chunkCount ? plan.chunkCount : undefined;
    }
  }

  if (!meta.oversize && cacheKey) invalidateSession(cacheKey);
  return {
    body,
    state: next,
    meta,
    emu,
    fullToOrig: capsRes.fullToOrig,
  };
}

/** emu 纠正/内部重定向用的同 context 追问 body。 */
function buildCorrectiveBody(state, message) {
  return {
    context_id: state.contextId,
    history_id_list: state.historyIdList.slice(),
    turn: makeTurn(state),
    input: {
      user_message: { messages: [{ type: 'text', text_content: message }] },
    },
  };
}

// ---------------------------------------------------------------------------
// 请求头
// ---------------------------------------------------------------------------

function headers(acc, device, site = {}) {
  const token = String((acc && acc.token) || '');
  const uid = String((acc && acc.uid) ?? '');
  return {
    'Accept': 'text/event-stream',
    'Content-Type': 'application/json',
    'User-Agent': `Trae/${V5_CLIENT.version}`,
    'Authorization': `Cloud-IDE-JWT ${token}`,
    'X-Cloudide-Token': token,
    'X-Ide-Token': token,
    'X-Uid': uid,
    'X-Machine-Id': device.machineId,
    'X-Device-Id': device.deviceId,
    'X-App-Id': site.appId || V5_APP_ID,
    'X-App-Version': V5_CLIENT.version,
    'X-Ide-Version': V5_CLIENT.version,
    'X-Ide-Version-Code': V5_CLIENT.code,
    'X-App-Version-Code': V5_CLIENT.code,
    'X-Ide-Version-Type': 'stable',
    'X-Device-Type': 'windows',
    'X-OS-Version': site.osVersion || 'Windows 11 Pro',
    'Request-Traffic-Type': 'prod',
    'X-Trae-Request-ID': randomUUID(),
    'X-Harness': 'true',
  };
}

// ---------------------------------------------------------------------------
// 工具名恢复 / 参数归一化
// ---------------------------------------------------------------------------

function restoreToolName(name, fullToOrig) {
  const raw = String(name || '').trim();
  if (!raw) return '';
  if (fullToOrig && raw in fullToOrig) return fullToOrig[raw];
  const stripped = raw.startsWith(V5_MCP_PREFIX) ? raw.slice(V5_MCP_PREFIX.length) : raw;
  if (fullToOrig && stripped in fullToOrig) return fullToOrig[stripped];
  return stripped;
}

function normalizeArgs(text) {
  const s = String(text == null ? '' : text).trim();
  if (!s) return '{}';
  try {
    const o = JSON.parse(s);
    return JSON.stringify(o);
  } catch { /* 尝试拼接的多个 JSON 对象 */ }
  const objs = [];
  let pos = 0;
  while (pos < s.length) {
    while (pos < s.length && /\s/.test(s[pos])) pos++;
    if (pos >= s.length) break;
    const frag = extractJsonPrefix(s.slice(pos));
    if (!frag) break;
    try {
      const o = JSON.parse(frag);
      if (!o || typeof o !== 'object' || Array.isArray(o)) return '{}';
      objs.push(o);
      pos += frag.length;
    } catch { break; }
  }
  if (objs.length >= 2) {
    const merged = {};
    for (const o of objs) {
      for (const [k, v] of Object.entries(o)) {
        const prev = merged[k];
        if (typeof v === 'string' && typeof prev === 'string') {
          merged[k] = v.startsWith(prev) ? v : prev + v;
        } else {
          merged[k] = v;
        }
      }
    }
    return JSON.stringify(merged);
  }
  return (s.startsWith('{') || s.startsWith('[')) ? s : '{}';
}

function unwrapRunMcp(argsStr, fullToOrig, declared) {
  let env;
  try { env = JSON.parse(argsStr); } catch { return null; }
  if (!env || typeof env !== 'object') return null;
  const inner = String(env.tool_name || env.name || '').trim();
  if (!inner) return null;
  const server = String(env.server_name || '').trim();
  const origValues = new Set(Object.values(fullToOrig || {}));
  const known = (inner in (fullToOrig || {}))
    || (`${V5_MCP_PREFIX}${inner}` in (fullToOrig || {}))
    || origValues.has(inner)
    || (declared && declared.has(inner));
  if (server && server !== V5_MCP_SERVER && !known) return null;
  const name = restoreToolName(inner, fullToOrig);
  if (!known && !origValues.has(name) && !(declared && declared.has(name))) return null;
  let a = env.args !== undefined ? env.args : env.arguments;
  if (typeof a === 'string') {
    try { a = JSON.parse(a); } catch { a = { arguments: a }; }
  }
  if (!a || typeof a !== 'object' || Array.isArray(a)) a = {};
  return { name, arguments: JSON.stringify(a) };
}

// ---------------------------------------------------------------------------
// SSE 事件 → 归一化输出（与 agent_v3.parts 形状对齐）
// ---------------------------------------------------------------------------

async function* parts(events, { tools = [], emu = false, fullToOrig = {}, state = null } = {}) {
  const declared = new Set((Array.isArray(tools) ? tools : [])
    .map((t) => String((t && t.function && t.function.name) || (t && t.name) || ''))
    .filter(Boolean));
  const slots = new Map();
  const emuParser = emu ? new EmuToolCallParser() : null;
  let usage = null;
  let finish = '';
  let done = false;
  let hasText = false;
  let hasReasoning = false;

  const addSlot = (tcid, rawIdx, mappedName, argsFrag, replaceArgs = false) => {
    let key;
    if (tcid) {
      key = null;
      for (const [k, s] of slots) {
        if (s.id === tcid) { key = k; break; }
      }
      if (key === null) {
        const idx = Number.isInteger(rawIdx) ? rawIdx : null;
        if (idx !== null) {
          const existing = slots.get(idx);
          key = existing && existing.id && existing.id !== tcid ? slots.size : idx;
        } else {
          key = slots.size;
        }
      }
    } else if (Number.isInteger(rawIdx)) {
      const existing = slots.get(rawIdx);
      if (existing && tcid && existing.id && existing.id !== tcid) key = slots.size;
      else key = rawIdx;
    } else if (slots.size) {
      key = [...slots.keys()].pop();
    } else {
      key = 0;
    }
    const slot = slots.get(key) || { id: '', mappedName: '', name: '', args: '' };
    if (tcid) slot.id = tcid;
    if (mappedName) {
      slot.mappedName = String(mappedName).trim();
      slot.name = restoreToolName(slot.mappedName, fullToOrig);
    }
    if (argsFrag !== undefined && argsFrag !== null && argsFrag !== '') {
      let frag = argsFrag;
      if (typeof frag === 'object') {
        try { frag = JSON.stringify(frag); } catch { frag = ''; }
      }
      if (frag) {
        if (replaceArgs) slot.args = String(frag);
        else slot.args += String(frag);
      }
    }
    slots.set(key, slot);
  };

  const historyToolCalls = (hist) => {
    let msgs = hist && hist.messages;
    if (typeof msgs === 'string') {
      try { msgs = JSON.parse(msgs); } catch { msgs = null; }
    }
    // v5 的 history.messages 可能是 {"raw_messages":[...]} 包装（实测）
    if (msgs && !Array.isArray(msgs) && Array.isArray(msgs.raw_messages)) {
      msgs = msgs.raw_messages;
    }
    if (!Array.isArray(msgs)) return;
    for (const m of msgs) {
      if (!m || !Array.isArray(m.tool_calls)) continue;
      for (const tc of m.tool_calls) {
        if (!tc || typeof tc !== 'object') continue;
        const fn = (tc.function && typeof tc.function === 'object')
          ? tc.function
          : ((tc.function_call && typeof tc.function_call === 'object') ? tc.function_call : {});
        const id = String(tc.id || '').trim();
        const name = String(fn.name || tc.name || '').trim();
        if (!id && !name) continue;
        let args = fn.arguments !== undefined ? fn.arguments : tc.arguments;
        if (args === undefined || args === null) args = '{}';
        if (typeof args !== 'string') args = JSON.stringify(args);
        addSlot(id, Number.isInteger(tc.index) ? tc.index : undefined, name, args, true);
      }
    }
  };

  for await (const { event, data } of events) {
    if (typeof data === 'string' && data.trim() === '[DONE]') {
      done = true;
      if (!finish) finish = 'stop';
      break;
    }
    const d = data && typeof data === 'object' ? data : {};
    if (event === 'error' || (d.error && !d.delta)) {
      const e = d.error && typeof d.error === 'object' ? d.error : {};
      const msg = String(d.message ?? d.msg ?? e.message
        ?? (typeof data === 'string' ? data : '') ?? '')
        || 'Trae v5 返回了错误';
      yield { error: msg, code: d.code ?? e.code ?? null };
      return;
    }
    if (event === 'context_config') {
      const cid = String(d.context_id || '').trim();
      if (cid && state) state.contextId = cid;
      continue;
    }
    if (event === 'history') {
      const hist = d.history && typeof d.history === 'object' ? d.history : {};
      const hid = String(hist.history_id || '').trim();
      if (hid && state && !state.historyIdList.includes(hid)) state.historyIdList.push(hid);
      // 服务端 session_id 用于轮次结束后回查 get_session_usage 结算
      // （v5 的 token_usage 不含 credits，v4.2 起积分看板依赖这个 id）。
      if (state && hist.session_id) state.sessionId = String(hist.session_id);
      historyToolCalls(hist);
      continue;
    }
    if (event === 'metadata') continue;
    if (event === 'reasoning_delta') {
      const chunk = d.delta;
      if (typeof chunk === 'string' && chunk) {
        hasReasoning = true;
        yield { reasoning: chunk };
      }
      continue;
    }
    if (event === 'output_text_delta') {
      let chunk = d.delta;
      if (typeof chunk !== 'string' || !chunk) continue;
      if (emuParser) {
        chunk = emuParser.feed(chunk);
        if (!chunk) continue;
      }
      if (chunk.trim()) hasText = true;
      yield { text: chunk };
      continue;
    }
    if (event === 'tool_call_delta') {
      const tcid = String(d.tool_call_id || d.id || '').trim();
      const name = String(d.tool_name || d.name || '').trim();
      let frag = d.arguments_delta;
      if (frag === undefined && d.arguments !== undefined) frag = d.arguments;
      if (frag !== undefined && frag !== null && typeof frag === 'object') frag = JSON.stringify(frag);
      addSlot(tcid, Number.isInteger(d.index) ? d.index : undefined, name, frag);
      continue;
    }
    if (event === 'token_usage') {
      const u = agentV3.tokensOf(d);
      if (u) usage = u;
      continue;
    }
    if (event === 'request_completion') {
      done = true;
      const rawFr = String(d.finish_reason || d.stop_reason || 'stop').trim().toLowerCase();
      finish = FINISH[rawFr] || rawFr || 'stop';
      break;
    }
  }

  if (!done) {
    yield { error: 'Trae v5 事件流在 turn 完成前就结束了', code: null };
    return;
  }

  const calls = [];
  if (emuParser) {
    const tail = emuParser.flush();
    if (tail && tail.trim()) {
      hasText = true;
      yield { text: tail };
    }
    const emuCalls = emuParser.calls.filter(([name]) => !DEFERRED_LOADERS.has(name));
    if (emuCalls.length) {
      slots.clear(); // 无挂载工具时，原生 slot 都是 Trae 内部 loader
      for (const [name, args] of emuCalls) {
        if (!name) continue;
        calls.push({
          id: 'call_' + randomUUID().replace(/-/g, '').slice(0, 24),
          name,
          mappedName: name,
          arguments: normalizeArgs(args),
        });
      }
    }
  }
  if (!calls.length) {
    for (const slot of slots.values()) {
      const mapped = slot.mappedName || '';
      let name = slot.name || restoreToolName(mapped, fullToOrig);
      const isLoader = DEFERRED_LOADERS.has(name) || DEFERRED_LOADERS.has(mapped);
      if (!name || isLoader) continue;
      // emu（remote）模式下上游原生 tool_call_delta 一般是内部 loader；
      // 但实测 1214 会直接原生调用 CLIENT_TOOLS.md 里的真实工具名（如 Read），
      // 这类客户端已声明的工具直接放行，避免“模型明明调了工具却返回空”。
      if (emuParser && !declared.has(name)) continue;
      let argsStr = normalizeArgs(slot.args);
      if (mapped === 'run_mcp' || name === 'run_mcp') {
        const u = unwrapRunMcp(argsStr, fullToOrig, declared);
        if (u) {
          name = u.name;
          argsStr = u.arguments;
        }
      }
      calls.push({
        id: slot.id || ('call_' + randomUUID().replace(/-/g, '').slice(0, 24)),
        name,
        mappedName: mapped || name,
        arguments: argsStr,
      });
    }
  }

  if (!calls.length && !hasText) {
    if (hasReasoning && finish === 'length') {
      yield { text: '（模型思考过程已达到单轮输出上限，未及输出最终正文；请发送“继续”或适当降低思考强度后继续。）' };
      yield { finish: 'length' };
      return;
    }
    if (emuParser) {
      // 交给上层发纠正消息重试
      yield { finish: finish || 'stop' };
      return;
    }
    yield { error: 'Trae v5 没有返回任何内容', code: null };
    return;
  }

  for (const c of calls) yield { call: c };
  if (usage) yield { usage };
  yield { finish: calls.length && finish !== 'length' ? 'tool_calls' : (finish || 'stop') };
}

module.exports = {
  V5_ORIGIN,
  V5_PATH,
  V5_APP_ID,
  V5_CLIENT,
  DEFAULT_MAX_BODY_BYTES,
  DEFAULT_MAX_CHUNKS,
  maxBodyBytes,
  maxChunks,
  jsonBytes,
  clipBytes,
  clipText,
  splitTextByBytes,
  planChunkTexts,
  isEmuModel,
  usesEmuTools,
  resolveAgentType,
  prepareImages,
  textOfContent,
  buildRequest,
  buildCorrectiveBody,
  headers,
  parts,
  restoreToolName,
  normalizeArgs,
  EmuToolCallParser,
  getSession,
  findSessionByToolCallIds,
  findSessionBySession,
  putSession,
  invalidateSession,
  clearSessions,
  commitState,
};
