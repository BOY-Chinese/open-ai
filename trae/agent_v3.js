'use strict';
/**
 * Trae CN agent-v3 传输层（create_agent_task）。
 *
 * 2026-12 起，TRAE CN 对部分账号的 llm_utils_chat（chat_v3）整端点返回 4011
 * "requests have exceeded the rate limit"，但同一账号在官方 App/网页仍可用：
 * 官方聊天走的是 agent-v3 的 create_agent_task。本文件只负责这条端点的
 * 请求构造、AES-256-GCM 加密封装、SSE 解析和事件归一化，不选账号、不重试。
 *
 * 协议事实来自 TRAE CN 3.4.38 客户端行为，公开复核见：
 *   - magpie-community/plugins#2204（0.2.83 起移植此传输层）
 *   - shuishuipingan/trae2api-hub  trae_agent_v3.py（MIT）
 * 两者均为 MIT；这里按其 wire format 用 CommonJS 重新实现。
 * 覆盖纯文本对话、工具声明、当前轮图片上传、用量与 SSE 事件归一化。
 */

const {
  createCipheriv,
  createHash,
  randomBytes,
  randomUUID,
} = require('crypto');
const { crc32 } = require('zlib');

const V3_ORIGIN = 'https://api5-normal.mchost.guru';
const V3_PATH = '/api/agent/v3/create_agent_task';
// agent-v3 每轮消费的结算接口（magpie / trae2api-hub 同款）：
// 上游的 query_user_usage_group_by_session 流水里没有 create_agent_task 的轮次，
// 只有按 session_id 读 get_session_usage 才能拿到 credits_by_source / 精确 token。
const USAGE_PATH = '/api/v1/commercial/get_session_usage';
// 与 0.2.83 捕获的官方客户端一致；改版本头可能改变模型目录/可用性。
const V3_CLIENT = { version: '3.4.38', code: '20261124' };
const V3_APP_ID = '6eefa01c-1036-4c7e-9ca5-d891f63bfcd8';
const V3_BASE_KEY = Buffer.from(
  '6195f24ca4d430f8a4833de7db8dac37d148a084e7464a351ffa68585c16b955',
  'hex',
);
const OLD_IMAGE = '[历史图片（早前轮次已发过，本轮未重新附上）]';
const IMAGE_MIME_EXT = {
  'image/png': 'png',
  'image/jpeg': 'jpg',
  'image/webp': 'webp',
  'image/gif': 'gif',
};
const DEFAULT_MAX_IMAGE_BYTES = 8 * 1024 * 1024;
const DEFAULT_MAX_TOTAL_IMAGE_BYTES = 20 * 1024 * 1024;
const IMAGE_CACHE_LIMIT = 2048;
const IMAGE_CACHE = new Map(); // uid:sha256 -> image_id（image_id 按账号隔离）

/**
 * 2026-12 起 CN 聊天设备要 15 位数字 device_id + 64 位 hex machine_id。
 * open-ai 旧配置里是 36 位 UUID（来自客户端 machineid 文件），且没有
 * per-account machine_id。这里按账号自己的旧 device_id + uid 派生稳定值：
 * 不轮换、不共用，避免每次请求生成新设备被风控。与 magpie 的
 * ugDevice/chatDevice 同思路。
 */
function deriveDevice(acc, fallbackDeviceId) {
  const uid = String((acc && acc.uid) || '');
  const stored = String((acc && acc.device_id) || fallbackDeviceId || '');
  let deviceId;
  if (/^\d{15}$/.test(stored)) {
    deviceId = stored;
  } else {
    const h = createHash('sha256')
      .update(`trae-cn-device\0${stored}\0${uid}`)
      .digest('hex');
    const n = BigInt('0x' + h.slice(0, 30));
    deviceId = String(100000000000000n + (n % 900000000000000n));
  }
  const storedMachine = String((acc && acc.machine_id) || '');
  const machineId = /^[0-9a-f]{64}$/i.test(storedMachine)
    ? storedMachine
    : createHash('sha256')
      .update(`trae-cn-machine\0${storedMachine}\0${uid}`)
      .digest('hex');
  return { deviceId, machineId };
}

/** AES-256-GCM：body = base64(nonce(12) || ciphertext || tag(16))。 */
function seal(plain, {
  salt = randomBytes(8),
  nonce = randomBytes(12),
  at = Math.floor(Date.now() / 1000),
} = {}) {
  const key = Buffer.from(V3_BASE_KEY);
  for (let i = 0; i < 8; i++) key[i] ^= salt[i];
  const cipher = createCipheriv('aes-256-gcm', key, nonce);
  cipher.setAAD(Buffer.from(String(at), 'ascii'));
  const ct = Buffer.concat([
    cipher.update(Buffer.from(plain, 'utf8')),
    cipher.final(),
  ]);
  return {
    body: Buffer.concat([nonce, ct, cipher.getAuthTag()]).toString('base64'),
    pin: Buffer.from(salt).toString('hex'),
    at: String(at),
  };
}

/** 官方客户端通用请求头（不带封包的 pin / 时间，也用于图片上传）。 */
function authHeaders(acc, device, site, accept = 'application/json') {
  const trace = randomBytes(16).toString('hex');
  const span = randomBytes(8).toString('hex');
  return {
    'Content-Type': 'application/json',
    'Accept': accept,
    'User-Agent': 'TraeClient/TTNet',
    'Authorization': `Cloud-IDE-JWT ${acc.token}`,
    'X-Cloudide-Token': acc.token,
    'X-Ide-Token': acc.token,
    'X-Uid': String(acc.uid ?? ''),
    'X-App-Id': (site && site.appId) || V3_APP_ID,
    'App-Version': V3_CLIENT.version,
    'X-App-Version': V3_CLIENT.version,
    'X-Ide-Version': V3_CLIENT.version,
    'X-Ide-Version-Code': V3_CLIENT.code,
    'X-App-Version-Code': V3_CLIENT.code,
    'X-Ide-Version-Type': 'stable',
    'X-Plugin-Channel': 'stable_cn',
    'Package-Type': 'stable_cn',
    'X-Device-Id': device.deviceId,
    'X-Machine-Id': device.machineId,
    'X-Device-Type': 'windows',
    'X-Device-Cpu': 'Intel',
    'X-OS-Version': (site && site.osVersion) || 'Windows 11 Pro',
    'X-Device-Brand': encodeURIComponent((site && site.brand) || 'All Series'),
    'Request-Traffic-Type': 'prod',
    'X-User-Region': 'CN',
    'X-Harness': '1',
    'X-Bridge-Transport': 'aha',
    'X-Agent-Host-Type': '0',
    'X-Lgw-Req-Sdk-Type': '3',
    'X-Custom-Trace-Id': trace,
    'Traceparent': `00-${trace}-${span}-01`,
    'X-Flow-Traceparent': `04-${trace}-${span}-01`,
    'X-Request-Id': 'req_' + randomUUID(),
    // 2026-12-26 04:41 CST 起 CN 网关对 create_agent_task 增加准入检查：
    // 缺 X-Helios 或 X-Medusa 任一即 403 4011 "access_rejected [U002]"（值任意，
    // 两个必须同时带）。见 magpie-community/plugins#2998 / #3007。
    'X-Helios': `1:${trace}:${span}`,
    'X-Medusa': `m${span}`,
    'X-Trae-Request-Id': randomUUID(),
  };
}

/** 官方客户端 agent-v3 请求头（含封包用的 pin / 时间）。 */
function headers(acc, device, site, sealed) {
  return {
    ...authHeaders(acc, device, site, 'text/event-stream'),
    'X-Request-Pin': sealed.pin,
    'X-Requested-At': sealed.at,
    'X-Requested-At-Ms': String(Date.now()),
  };
}

// ---------------------------------------------------------------------------
// 图片：解析、账号隔离上传（get_resource_upload_url → PUT → commit）
// ---------------------------------------------------------------------------

function imageLimits({ maxImageBytes, maxTotalImageBytes } = {}) {
  const fromEnv = (name, fallback) => {
    const raw = process.env[name];
    if (raw === undefined || raw === '') return fallback;
    const n = Number(raw);
    if (!Number.isFinite(n) || n <= 0) {
      throw new Error(`${name} must be a positive integer in bytes`);
    }
    return Math.floor(n);
  };
  const max = maxImageBytes ?? fromEnv('TRAE_AGENT_V3_MAX_IMAGE_BYTES', DEFAULT_MAX_IMAGE_BYTES);
  const total = maxTotalImageBytes ?? fromEnv('TRAE_AGENT_V3_MAX_TOTAL_IMAGE_BYTES', DEFAULT_MAX_TOTAL_IMAGE_BYTES);
  if (max > total) {
    throw new Error('TRAE_AGENT_V3_MAX_IMAGE_BYTES cannot exceed TRAE_AGENT_V3_MAX_TOTAL_IMAGE_BYTES');
  }
  return { max, total };
}

function parseInlineImage(url, limit) {
  if (typeof url !== 'string' || !url.trim()) {
    throw new Error('image_url.url must be a non-empty string');
  }
  const s = url.trim();
  if (!s.startsWith('data:')) {
    throw new Error('agent-v3 images require inline base64 data URLs (data:image/png;base64,...); remote URLs are not supported');
  }
  const comma = s.indexOf(',');
  if (comma < 0) throw new Error('invalid data URL in image');
  const header = s.slice(0, comma).trim().toLowerCase();
  const encoded = s.slice(comma + 1);
  const m = /^data:(image\/(?:png|jpeg|webp|gif));base64$/.exec(header);
  if (!m) {
    throw new Error('unsupported image data URL (png/jpeg/webp/gif base64 only)');
  }
  if (!/^[A-Za-z0-9+/]+={0,2}$/.test(encoded) || encoded.length % 4 !== 0) {
    throw new Error('invalid base64 data in image');
  }
  if (encoded.length > 4 * Math.ceil(limit / 3)) {
    throw new Error(`image size limit exceeded (${limit} bytes decoded)`);
  }
  const data = Buffer.from(encoded, 'base64');
  if (!data.length) throw new Error('empty image');
  if (data.length > limit) {
    throw new Error(`image size limit exceeded (${limit} bytes decoded)`);
  }
  return { data, mime: m[1], ext: IMAGE_MIME_EXT[m[1]] };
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

function contentParts(content) {
  if (content == null) return [];
  if (typeof content === 'string') return [{ type: 'text', text: content }];
  if (Array.isArray(content)) return content;
  if (typeof content === 'object') return [content];
  return [{ type: 'text', text: String(content) }];
}

function renderMessageParts(content, { current, state, limits }) {
  const pieces = [];
  for (const part of contentParts(content)) {
    const url = imageUrlOf(part);
    if (url !== null) {
      if (current) {
        if (state.remaining <= 0) {
          throw new Error(`agent-v3 image total size limit exceeded (${limits.total} bytes)`);
        }
        const limit = Math.min(limits.max, state.remaining);
        let parsed;
        try {
          parsed = parseInlineImage(url, limit);
        } catch (e) {
          if (state.remaining < limits.max && /size limit/i.test(e.message)) {
            throw new Error(`agent-v3 image total size limit exceeded (${limits.total} bytes)`);
          }
          throw e;
        }
        state.remaining -= parsed.data.length;
        state.images.push({
          ...parsed,
          sha256: createHash('sha256').update(parsed.data).digest('hex'),
        });
        pieces.push(`[Image #${state.images.length}]`);
      } else {
        pieces.push(OLD_IMAGE);
      }
      continue;
    }
    const text = textOf(part);
    if (text) pieces.push(text);
  }
  return pieces.join('\n').trim();
}

function unwrapEnvelope(obj) {
  if (!obj || typeof obj !== 'object') return {};
  for (const key of ['Result', 'result', 'data', 'Data']) {
    const inner = obj[key];
    if (inner && typeof inner === 'object'
        && (inner.store_infos || inner.upload_hosts || inner.success_oids
          || inner.override_resource_id || inner.overrideResourceId)) {
      return inner;
    }
  }
  return obj;
}

function firstUploadHost(uploadHosts) {
  if (typeof uploadHosts === 'string') return uploadHosts;
  if (Array.isArray(uploadHosts)) {
    for (const host of uploadHosts) {
      if (typeof host === 'string' && host.trim()) return host.trim();
      if (host && typeof host === 'object') {
        for (const key of ['host', 'url', 'upload_host', 'domain']) {
          if (typeof host[key] === 'string' && host[key].trim()) return host[key].trim();
        }
      }
    }
  }
  return '';
}

function findOverrideId(obj) {
  if (!obj) return '';
  if (Array.isArray(obj)) {
    for (const v of obj) {
      const x = findOverrideId(v);
      if (x) return x;
    }
    return '';
  }
  if (typeof obj !== 'object') return '';
  for (const key of ['override_resource_id', 'overrideResourceId']) {
    if (typeof obj[key] === 'string' && obj[key].trim()) return obj[key].trim();
  }
  for (const v of Object.values(obj)) {
    const x = findOverrideId(v);
    if (x) return x;
  }
  return '';
}

function cacheImageId(key, imageId) {
  if (IMAGE_CACHE.size >= IMAGE_CACHE_LIMIT) {
    const first = IMAGE_CACHE.keys().next().value;
    IMAGE_CACHE.delete(first);
  }
  IMAGE_CACHE.set(key, imageId);
}

function clearImageCache() {
  IMAGE_CACHE.clear();
}

/** 上传当前轮图片（同账号、同设备），返回可直接放进任务体的 image_id。 */
async function uploadImage(acc, image, device, {
  origin = V3_ORIGIN,
  fetchImpl,
  timeout = 60000,
  site = {},
  signal,
} = {}) {
  if (!image || !image.data || !image.mime) {
    throw new Error('image is missing data/mime');
  }
  const data = Buffer.isBuffer(image.data) ? image.data : Buffer.from(image.data);
  if (!data.length) throw new Error('empty image data');
  const mime = String(image.mime).toLowerCase();
  if (!IMAGE_MIME_EXT[mime]) {
    throw new Error(`unsupported image MIME type: ${mime}`);
  }
  const uid = String((acc && acc.uid) || '');
  const digest = image.sha256 || createHash('sha256').update(data).digest('hex');
  const cacheKey = `${uid}:${digest}`;
  if (IMAGE_CACHE.has(cacheKey)) return IMAGE_CACHE.get(cacheKey);

  const doFetch = fetchImpl || fetch;
  const base = String(origin || V3_ORIGIN).replace(/\/+$/, '');
  const reqSignal = signal || AbortSignal.timeout(timeout);
  const auth = authHeaders(acc, device, site, 'application/json');
  const filename = `${randomUUID()}.${IMAGE_MIME_EXT[mime]}`;
  const postJson = async (path, payload) => {
    const r = await doFetch(base + path, {
      method: 'POST',
      headers: auth,
      body: JSON.stringify(payload),
      signal: reqSignal,
    });
    if (!r.ok) {
      const t = await r.text().catch(() => '');
      throw new Error(`HTTP ${r.status} ${t.slice(0, 200)}`);
    }
    const t = await r.text();
    if (!t) return {};
    try { return JSON.parse(t); } catch { return {}; }
  };

  const meta = await postJson('/api/ide/v1/get_resource_upload_url', {
    targets: [filename],
    biz_type: 'image',
  });
  const info = unwrapEnvelope(meta);
  const stores = Array.isArray(info.store_infos) ? info.store_infos : [];
  const store = stores[0] && typeof stores[0] === 'object' ? stores[0] : {};
  const storeUri = String(store.store_uri || store.storeUri || '').trim();
  const uploadAuth = String(store.auth || store.Authorization || '').trim();
  const sessionKey = String(info.session_key || info.sessionKey || '').trim();
  let override = String(store.override_resource_id || store.overrideResourceId
    || findOverrideId(info) || '').trim();
  if (!storeUri) throw new Error('image upload URL response has no store_uri');
  let putUrl = storeUri;
  if (!/^https?:\/\//i.test(putUrl)) {
    const host = firstUploadHost(info.upload_hosts || info.uploadHosts);
    if (!host) throw new Error('image upload URL response has no upload_hosts');
    putUrl = (host.includes('://') ? host : `https://${host}`).replace(/\/+$/, '')
      + '/' + putUrl.replace(/^\/+/, '');
  }
  const r = await doFetch(putUrl, {
    method: 'PUT',
    headers: {
      'Authorization': uploadAuth,
      'Content-CRC32': crc32(data).toString(16).padStart(8, '0'),
      'Content-Type': mime,
    },
    body: data,
    signal: reqSignal,
  });
  if (!r.ok) {
    const t = await r.text().catch(() => '');
    throw new Error(`image upload failed: HTTP ${r.status} ${t.slice(0, 200)}`);
  }
  // commit 是 advisory：失败不应掩盖已经成功的 PUT。
  try {
    const committed = await postJson('/api/ide/v1/commit_resource_upload_result', {
      oids: [storeUri],
      success_oids: [storeUri],
      session_key: sessionKey,
      biz_type: 'image',
    });
    override = findOverrideId(committed) || override;
  } catch { /* ignore */ }
  const imageId = override || storeUri;
  cacheImageId(cacheKey, imageId);
  return imageId;
}

// ---------------------------------------------------------------------------
// OpenAI 对话 → agent-v3 单条 user_input 提示
// ---------------------------------------------------------------------------

const textOf = (p) => {
  if (typeof p === 'string') return p;
  if (!p || typeof p !== 'object') return '';
  if (['text', 'input_text', 'output_text'].includes(p.type)
      || (!p.type && 'text' in p)) {
    return String(p.text ?? p.content ?? '');
  }
  return '';
};

/**
 * 把整段对话拍平成一个 prompt，并收集当前轮（末尾连续 user 消息）的图片。
 * 当前轮图片以 [Image #N] 标记返回，由调用方上传成 image_id 后随任务提交；
 * 历史轮次/系统/工具消息里的图片只做文字占位，不重复上传。
 */
function flatten(messages, { maxImageBytes, maxTotalImageBytes } = {}) {
  if (!Array.isArray(messages)) return null;
  const limits = imageLimits({ maxImageBytes, maxTotalImageBytes });
  let turnStart = messages.length;
  const last = messages[messages.length - 1];
  const lastRole = last && typeof last === 'object'
    ? String(last.role ?? '').trim().toLowerCase() : '';
  if (lastRole === 'user') {
    turnStart = messages.length - 1;
    while (turnStart > 0) {
      const prev = messages[turnStart - 1];
      if (prev && typeof prev === 'object'
          && String(prev.role ?? '').trim().toLowerCase() === 'user') turnStart--;
      else break;
    }
  }
  const names = new Map();
  for (const m of messages) {
    for (const c of Array.isArray(m?.tool_calls) ? m.tool_calls : []) {
      if (c?.id && c.function?.name) names.set(String(c.id), String(c.function.name));
    }
  }
  const blocks = [];
  const system = [];
  const state = { remaining: limits.total, images: [] };
  for (let idx = 0; idx < messages.length; idx++) {
    const m = messages[idx];
    if (!m || typeof m !== 'object') continue;
    const role = String(m.role ?? 'user').toLowerCase();
    if (role === 'system' || role === 'developer') {
      const t = renderMessageParts(m.content, { current: false, state, limits });
      if (t) system.push(t);
      continue;
    }
    if (role === 'user') {
      const t = renderMessageParts(m.content, { current: idx >= turnStart, state, limits });
      blocks.push('User: ' + t);
    } else if (role === 'assistant') {
      const t = renderMessageParts(m.content, { current: false, state, limits });
      let out = t ? 'Assistant: ' + t : 'Assistant:';
      for (const c of Array.isArray(m.tool_calls) ? m.tool_calls : []) {
        const name = String(c?.function?.name ?? c?.name ?? '').trim();
        let args = c?.function?.arguments;
        if (args && typeof args === 'object') args = JSON.stringify(args);
        out += `\n[Assistant called tool ${name} (call_id=${c?.id ?? ''}) with arguments: ${args ?? ''}]`;
      }
      blocks.push(out);
    } else if (role === 'tool' || role === 'function') {
      const id = String(m.tool_call_id ?? '');
      const name = String(m.name ?? names.get(id) ?? '').trim();
      const t = renderMessageParts(m.content, { current: false, state, limits });
      blocks.push(`Tool result (call_id=${id}${name ? ', name=' + name : ''}):\n` + t);
    } else {
      const t = renderMessageParts(m.content, { current: false, state, limits });
      blocks.push(`${role}: ${t}`);
    }
  }
  if (!blocks.length) return null;
  return { prompt: blocks.join('\n\n'), system: system.join('\n\n'), images: state.images };
}

/** OpenAI tools → agent-v3 的 MCP server "client"。 */
function toolsOf(req) {
  const choice = req.tool_choice;
  if (choice === 'none' || !Array.isArray(req.tools)) return { list: [], names: {} };
  const only = typeof choice === 'object' && choice
    ? String(choice.function?.name ?? choice.name ?? '')
    : typeof choice === 'string' && !['auto', 'required', 'any', ''].includes(choice)
      ? choice : '';
  const tools = [];
  const seen = new Set();
  for (const t of req.tools) {
    const fn = t?.function && typeof t.function === 'object' ? t.function : t;
    const name = String(fn?.name ?? '').trim();
    if (!name || seen.has(name) || (only && name !== only)) continue;
    seen.add(name);
    let schema = fn.parameters ?? { type: 'object', properties: {} };
    if (typeof schema !== 'string') schema = JSON.stringify(schema);
    tools.push({
      name,
      full_label: 'client_' + name,
      description: String(fn.description ?? ''),
      input_schema: schema,
    });
  }
  if (!tools.length) return { list: [], names: {} };
  return {
    list: [{ server_name: 'client', defer_loading_server_name: 'client', tools }],
    names: { client: tools.map((t) => t.name) },
  };
}

function dayOf(now) {
  const f = new Intl.DateTimeFormat('en-US', {
    timeZone: 'Asia/Shanghai',
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    weekday: 'long',
  });
  const p = Object.fromEntries(f.formatToParts(now).map((x) => [x.type, x.value]));
  return {
    date: `${p.year}-${p.month}-${p.day}`,
    stamp: `${p.year}${p.month}${p.day} 00:00:00, ${p.weekday}`,
  };
}

function variablesOf(acc, device, model, prompt, system, now) {
  const d = dayOf(now);
  return {
    agent_name: 'Agent', agent_type: 'solo_agent', is_solo_mode: true,
    is_in_chat_mode: false, is_in_plan_v2: true, finish_tool_name: 'finish',
    response_can_be_text: true, native_function_call: true, is_auto_mode: false,
    powered_by: model, date: d.date, current_time: d.stamp,
    user_timezone: 'Asia/Shanghai', workspace_folder: '', workspace_folders: '',
    workspace_rule: '', global_rule: '', left_turns: null,
    enable_multi_agent_reader: false, sub_agents: null,
    parent_agent_instruction: null, user_auto_run_prompt: null,
    custom_agent_prompt: system || null, system_type: 'Windows', locale: 'zh-cn',
    language_settings: 'zh-cn', environment_context: '',
    os_version: 'Windows 11 Pro', available_commands: null,
    actived_environments: '', supported_environments: '', init_env_enabled: 'true',
    has_terminal_info: true, max_terminals_count: 5,
    available_terminals_count: 0,
    available_terminals: '<available_terminal>\nNo available terminals. Running command will automatically create a new terminal.\n</available_terminal>',
    terminal_shell_type: 'powershell7+', memory_info: null,
    project_chat_memory_folder: '', chat_memory_folder: '',
    project_id_for_chat_memory: '', enable_chat_memory_with_history: false,
    enable_todo_list: true, empty_todo_list: true, current_filename: '',
    brand: 'Trae', hash_workspace: false, hash_code: 0, hash_file: 0,
    hash_folder: 0, is_command: false, identifier: '', is_inline_chat: false,
    badge_clickable: true, workspace_path: '', file_path: null,
    is_workspace_folder_changed: false, is_worktree: false, home_dir: '',
    unique_user_id: String(device.deviceId || acc.uid || ''),
    workspace_id: '', user_data_dir: '', skills_dir: null,
    vm_session_base_dir: null, work_dir: null, upload_dir: null,
    design_libraries_dir: null, enable_terminal_tool: null,
    enable_plan_mode: null, language: '', raw_input: prompt, input: prompt,
    doc_type: '', sandbox_mode_enabled: 'true', sandbox_filesystem_config: '',
    sandbox_network_config: null, ralph_loop_context: null, is_scheduled_task: null,
  };
}

/**
 * 构造 create_agent_task 的未加密 body。
 * 调用方需先上传当前轮图片，并把对应的 image_id 数组传进来。
 */
function buildRequest(req, acc, model, device, {
  conv = '',
  effort = '',
  now = new Date(),
  flat = null,
  imageIds = [],
} = {}) {
  const doc = flat || flatten(req.messages);
  if (!doc) return null;
  const ids = (Array.isArray(imageIds) ? imageIds : []).filter(Boolean).map(String);
  if (doc.images.length && ids.length !== doc.images.length) {
    throw new Error(`image upload count mismatch: ${ids.length}/${doc.images.length}`);
  }
  const queryItems = [{ type: 'text', data: { content: doc.prompt } }];
  const userMessages = [{ type: 'text', text_content: doc.prompt }];
  for (const id of ids) {
    userMessages.push({ type: 'image', image_id: id });
    queryItems.push({ type: 'image', data: { image_id: id } });
  }
  const query = JSON.stringify(queryItems);
  const tools = toolsOf(req);
  const body = {
    agent_id: null,
    tunnel_id: null,
    is_custom_model: false,
    provider: '',
    conversation_id: conv || randomUUID(),
    session_id: randomBytes(12).toString('hex'),
    user_id: String(acc.uid ?? ''),
    device_id: String(device.deviceId ?? ''),
    ide_version: V3_CLIENT.version,
    plugin_channel: 'stable_cn',
    agent_type: 'solo_agent',
    function: 'solo_agent',
    config_name: model,
    model_name: model,
    config_source: 1,
    agent_version: 'v3',
    mode_type: 2,
    is_solo_mode: true,
    session_type: 'side_chat',
    permission_profile_id: 'auto_approval',
    extra: { auth_token: acc.token, user_scope: 'marscode' },
    query,
    user_input: {
      id: randomBytes(12).toString('hex'),
      messages: userMessages,
      query,
    },
    history_id_list: [],
    missing_history: null,
    available_tool_list: [],
    mcp_tool_list: tools.list,
    mcp_tool_name: tools.names,
    render_context: {
      variables: JSON.stringify(variablesOf(acc, device, model, doc.prompt, doc.system, now)),
      references: {},
    },
    request_seq: 1,
    queue_id: null,
    custom_agent_list: [],
    custom_subagent_info: {},
    extra_config: {
      disable_parallel_agent: true,
      enable_todo_list: true,
      enable_core_memory: false,
      enable_ask_user_question_tool_user_config: true,
      enable_init_command_user_config: false,
      enable_chat_memory_user_config: false,
      enable_cloud_memory_client_config: false,
      disable_exit_plan_mode_tool: true,
      visible_session_ids: null,
      hooks_configured: false,
    },
    skill_list: [],
    skill_list_changed: false,
    access_type: 0,
    is_remote_req: false,
    mcp_folder_base_path: '',
    enable_decouple_model_extra_config: true,
    history_message_limit: 600,
    raw_rules: doc.system
      ? [{ file_path: 'SYSTEM_INSTRUCTIONS.md', content: doc.system, rule_type: 'always_apply' }]
      : [],
  };
  if (effort) body.reasoning_effort_level = String(effort);
  return body;
}

// ---------------------------------------------------------------------------
// SSE 解析 / 事件归一化
// ---------------------------------------------------------------------------

/**
 * 读取 SSE 流并逐事件 yield {event, data}。onChunk 每收到一段字节调用一次，
 * 供调用方喂看门狗。数据行尽量 JSON.parse，失败则保留原字符串。
 */
async function* parseSse(body, onChunk) {
  if (!body || typeof body.getReader !== 'function') {
    throw new Error('agent-v3 响应没有可读的 body');
  }
  const reader = body.getReader();
  const decoder = new TextDecoder('utf-8');
  let buffer = '';
  let event = '';
  let dataLines = [];
  const queue = [];

  const dispatch = () => {
    if (!event && dataLines.length === 0) return;
    const raw = dataLines.join('\n');
    let data = raw;
    try { data = JSON.parse(raw); } catch { /* 原样保留 */ }
    queue.push({ event, data });
    event = '';
    dataLines = [];
  };

  const takeLine = (line) => {
    const l = String(line).replace(/\r$/, '');
    if (l === '') {
      dispatch();
    } else if (l.startsWith('event:')) {
      event = l.slice(6).trim();
    } else if (l.startsWith('data:')) {
      dataLines.push(l.slice(5).replace(/^ /, ''));
    }
    // id:/: 注释/心跳忽略
  };

  let streamDone = false;
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) {
        streamDone = true;
        break;
      }
      if (onChunk) onChunk();
      buffer += decoder.decode(value, { stream: true });
      let idx;
      while ((idx = buffer.indexOf('\n')) !== -1) {
        takeLine(buffer.slice(0, idx));
        buffer = buffer.slice(idx + 1);
      }
      while (queue.length) yield queue.shift();
    }

    buffer += decoder.decode();
    if (buffer.length) takeLine(buffer);
    if (event || dataLines.length) dispatch();
    while (queue.length) yield queue.shift();
  } finally {
    // 消费方提前 return/throw 时释放 reader 并取消未读完的流；
    // 正常读完也 releaseLock，避免外层再 cancel 时 "ReadableStream is locked"。
    try {
      if (!streamDone) await reader.cancel();
    } catch { /* ignore */ }
    try { reader.releaseLock(); } catch { /* ignore */ }
  }
}

function tokensOf(u) {
  if (!u || typeof u !== 'object') return null;
  const num = (v) => (v === null || v === undefined || v === '' ? null : Number(v));
  const prompt = num(u.prompt_tokens ?? u.input_tokens ?? u.prompt_tokens_total);
  const completion = num(u.completion_tokens ?? u.output_tokens ?? u.completion_tokens_total);
  const total = num(u.total_tokens ?? u.total_tokens_total);
  const out = {};
  if (Number.isFinite(prompt)) out.prompt_tokens = prompt;
  if (Number.isFinite(completion)) out.completion_tokens = completion;
  if (Number.isFinite(total)) out.total_tokens = total;
  else if (Number.isFinite(prompt) || Number.isFinite(completion)) {
    out.total_tokens = (prompt || 0) + (completion || 0);
  }
  return Object.keys(out).length ? out : null;
}

/** 工具参数是分段到达的，每段可能是完整值/前缀/字符片段。 */
function mergeArgs(pieces) {
  const keys = new Map();
  for (const p of pieces) {
    let o = p;
    if (typeof o === 'string') {
      try { o = JSON.parse(o); } catch { continue; }
    }
    if (!o || typeof o !== 'object' || Array.isArray(o)) continue;
    for (const [k, v] of Object.entries(o)) {
      const s = keys.get(k) ?? { s: '', raw: undefined, str: false };
      keys.set(k, s);
      if (typeof v === 'string') {
        if (!v) continue;
        s.str = true;
        s.s = s.s && v.startsWith(s.s) ? v : s.s + v;
      } else {
        s.raw = v;
      }
    }
  }
  const out = {};
  for (const [k, s] of keys) {
    if (s.str) out[k] = s.s;
    else if (s.raw !== undefined) out[k] = s.raw;
  }
  return out;
}

/** 把 run_mcp 的包装拆回真实工具名和参数。 */
function unwrapCall(name, args, declared) {
  if (name !== 'run_mcp' || !args || typeof args !== 'object') {
    return { name, args: args && typeof args === 'object' ? args : {} };
  }
  let inner = String(args.tool_name ?? args.name ?? '').trim();
  if (!inner) return { name, args };
  if (!declared.has(inner) && inner.startsWith('client_') && declared.has(inner.slice(7))) {
    inner = inner.slice(7);
  }
  let a = args.args ?? args.arguments;
  if (typeof a === 'string') {
    try { a = JSON.parse(a); } catch { a = { arguments: a }; }
  }
  return {
    name: inner,
    args: a && typeof a === 'object' && !Array.isArray(a) ? a : {},
  };
}

const FINISH = {
  end_turn: 'stop',
  tool_use: 'tool_calls',
  max_tokens: 'length',
  stop: 'stop',
  tool_calls: 'tool_calls',
  length: 'length',
  content_filter: 'content_filter',
};

/**
 * agent-v3 SSE → {reasoning}/{text}/{call}/{usage}/{finish}/{error,code}。
 * 与旧通道的 onOutput 形状对齐；工具调用在 turn 结束时才拼装完成。
 */
async function* parts(events, tools, { callId = () => randomUUID() } = {}) {
  const declared = new Set((Array.isArray(tools) ? tools : [])
    .map((t) => String(t?.function?.name ?? t?.name ?? ''))
    .filter(Boolean));
  const calls = new Map();
  let usage = null;
  let finish = '';
  let done = false;
  let text = false;
  let completed = null;

  for await (const { event, data } of events) {
    const d = data && typeof data === 'object' ? data : {};
    if (event === 'error'
        || (!event && (d.code != null || d.error != null) && !d.thought && !d.content)) {
      const e = d.error && typeof d.error === 'object' ? d.error : {};
      const msg = String(d.message ?? d.msg ?? e.message
        ?? (typeof data === 'string' ? data : '') ?? '')
        || 'Trae 的 agent task 返回了错误';
      yield { error: msg, code: d.code ?? e.code ?? null };
      return;
    }
    if (event === 'thought' || event === 'output' || event === 'message') {
      const r = d.reasoning_content;
      if (typeof r === 'string' && r) yield { reasoning: r };
      const t = event === 'thought' ? d.thought : d.response ?? d.content;
      if (typeof t === 'string' && t) {
        text = true;
        yield { text: t };
      }
      continue;
    }
    if (event === 'tool_call') {
      const id = String(d.toolcall_id ?? d.tool_call_id ?? d.toolCallId ?? '').trim();
      const name = String(d.tool_name ?? d.name ?? '').trim();
      if (!id && !name) continue;
      const key = id || 'name:' + name;
      const c = calls.get(key) ?? { id: id || callId(), name, pieces: [] };
      calls.set(key, c);
      if (name) c.name = name;
      const args = d.arguments ?? d.args;
      if (args != null && args !== '') c.pieces.push(args);
      continue;
    }
    if (event === 'token_usage') {
      const u = tokensOf(d.usage && typeof d.usage === 'object' ? d.usage : d);
      if (u) usage = u;
      continue;
    }
    if (event === 'turn_completion' || event === 'done' || event === 'chat_done') {
      done = true;
      if ('task_completion' in d) completed = !!d.task_completion;
      const f = FINISH[String(d.finish_reason ?? d.stop_reason ?? '').trim().toLowerCase()];
      if (f) finish = f;
      continue;
    }
    // task_created / model_config / agent_status / context_usage 等为记账事件
  }

  if (!done) {
    yield { error: "Trae 的 agent task 在 turn 完成前就结束了", code: null };
    return;
  }
  const out = [];
  for (const c of calls.values()) {
    const u = unwrapCall(c.name, mergeArgs(c.pieces), declared);
    if (u.name) out.push({ id: c.id, name: u.name, arguments: JSON.stringify(u.args) });
  }
  if (!out.length && !text) {
    yield {
      error: completed === false
        ? 'Trae 的 agent task 未完成 turn，且没有输出'
        : 'Trae 的 agent task 没有返回任何内容',
      code: null,
    };
    return;
  }
  for (const c of out) yield { call: c };
  if (usage) yield { usage };
  yield { finish: out.length && finish !== 'length' ? 'tool_calls' : finish || 'stop' };
}

/**
 * 解析 get_session_usage 响应（兼容顶层直接返回与 {data:{...}} 包装）。
 * 返回 {credits, credits_by_source, input_token, output_token,
 *       cache_read_token, cache_write_token, model_name, preview}；无有效数据返回 null。
 */
function parseSessionUsage(payload) {
  if (!payload || typeof payload !== 'object') return null;
  const data = payload.data && typeof payload.data === 'object' ? payload.data : payload;
  const code = data.code ?? payload.code;
  if (code != null && String(code) !== '0') return null;
  const bill = data.user_usage_group_by_session
    || data.userUsageGroupBySession
    || (data.credits_by_source || data.extra_info ? data : null);
  if (!bill || typeof bill !== 'object') return null;
  const info = bill.extra_info || bill.extraInfo || {};
  const bySource = bill.credits_by_source || bill.creditsBySource || null;
  let credits = null;
  if (bySource && typeof bySource === 'object') {
    const vals = Object.values(bySource)
      .map((v) => Number(v))
      .filter((v) => Number.isFinite(v));
    if (vals.length) credits = vals.reduce((a, b) => a + b, 0);
  }
  if (credits == null) {
    for (const key of ['credits_float', 'creditsFloat', 'credits_consumed',
      'consumed_credits', 'credit_cost', 'credits_cost', 'amount_float', 'amountFloat']) {
      const v = Number(bill[key]);
      if (bill[key] != null && Number.isFinite(v)) { credits = v; break; }
    }
  }
  credits = Number.isFinite(credits) ? credits : 0;
  const num = (v) => {
    const n = Number(v);
    return Number.isFinite(n) ? n : 0;
  };
  const input = num(info.input_token ?? info.inputToken);
  const output = num(info.output_token ?? info.outputToken);
  const cacheRead = num(info.cache_read_token ?? info.cacheReadToken);
  const cacheWrite = num(info.cache_write_token ?? info.cacheWriteToken);
  // 空信封 = 上游还在异步落账；返回 null 让调用方继续等待而不是记 0 掩盖问题。
  if (credits <= 0 && input <= 0 && output <= 0 && cacheRead <= 0 && cacheWrite <= 0) {
    return null;
  }
  return {
    credits,
    credits_by_source: bySource && typeof bySource === 'object' ? bySource : null,
    input_token: input,
    output_token: output,
    cache_read_token: cacheRead,
    cache_write_token: cacheWrite,
    model_name: String(bill.model_name || bill.modelName || ''),
    preview: String(bill.user_input_preview || bill.userInputPreview || ''),
  };
}

async function fetchSessionUsage(acc, sessionId, {
  fetchImpl = null,
  origin = V3_ORIGIN,
  signal = null,
} = {}) {
  if (!sessionId || !acc || !acc.token) return null;
  const doFetch = fetchImpl || globalThis.fetch;
  if (typeof doFetch !== 'function') return null;
  try {
    const resp = await doFetch(String(origin).replace(/\/+$/, '') + USAGE_PATH, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'Authorization': `Cloud-IDE-JWT ${acc.token}`,
      },
      body: JSON.stringify({ session_id: String(sessionId) }),
      signal: signal || undefined,
    });
    if (!resp || !resp.ok) return null;
    const text = await resp.text();
    let payload;
    try { payload = JSON.parse(text); } catch { return null; }
    return parseSessionUsage(payload);
  } catch {
    return null;
  }
}

/**
 * 轮询等待本轮结算落账（上游记账是异步的，常比回答晚 1s 以上）。
 * 轮次使用全新随机 session_id，因此不存在“同一会话多轮需要做基线相减”的问题。
 */
async function waitSessionUsage(acc, sessionId, {
  fetchImpl = null,
  origin = V3_ORIGIN,
  delays = [250, 500, 900, 1500, 2500],
  signal = null,
} = {}) {
  let last = null;
  for (let i = 0; i <= delays.length; i++) {
    last = await fetchSessionUsage(acc, sessionId, { fetchImpl, origin, signal });
    if (last) return last;
    if (i < delays.length) {
      await new Promise((resolve) => setTimeout(resolve, delays[i]));
    }
  }
  return last;
}

module.exports = {
  V3_ORIGIN,
  V3_PATH,
  USAGE_PATH,
  V3_CLIENT,
  V3_APP_ID,
  deriveDevice,
  seal,
  headers,
  flatten,
  parseInlineImage,
  imageLimits,
  uploadImage,
  clearImageCache,
  toolsOf,
  buildRequest,
  parseSse,
  parts,
  tokensOf,
  mergeArgs,
  unwrapCall,
  parseSessionUsage,
  fetchSessionUsage,
  waitSessionUsage,
};
