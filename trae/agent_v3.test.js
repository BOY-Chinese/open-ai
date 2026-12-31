'use strict';

/**
 * agent-v3 传输层的离线回归测试。
 * 运行：node --test trae/agent_v3.test.js
 */

const test = require('node:test');
const assert = require('node:assert/strict');
const {
  createHash,
  createDecipheriv,
} = require('crypto');
const { crc32 } = require('zlib');
const agentV3 = require('./agent_v3');

const ACC = { uid: '3563934691888170', token: 'test-token', device_id: '9697021' };
const DEVICE = agentV3.deriveDevice(ACC, 'fd460732-dee9-4829-b0d6-05b7c0e8078e');

function decrypt(body, pin, at) {
  const base = Buffer.from(
    '6195f24ca4d430f8a4833de7db8dac37d148a084e7464a351ffa68585c16b955',
    'hex',
  );
  const salt = Buffer.from(pin, 'hex');
  for (let i = 0; i < 8; i++) base[i] ^= salt[i];
  const blob = Buffer.from(body, 'base64');
  const d = createDecipheriv('aes-256-gcm', base, blob.subarray(0, 12));
  d.setAAD(Buffer.from(String(at), 'ascii'));
  d.setAuthTag(blob.subarray(blob.length - 16));
  return Buffer.concat([d.update(blob.subarray(12, blob.length - 16)), d.final()]).toString('utf8');
}

function streamOf(text) {
  const enc = new TextEncoder();
  return new ReadableStream({
    start(controller) {
      // 故意切成小片，覆盖跨 chunk 的行边界。
      const bytes = enc.encode(text);
      for (let i = 0; i < bytes.length; i += 17) controller.enqueue(bytes.subarray(i, i + 17));
      controller.close();
    },
  });
}

test('deriveDevice: CN 聊天设备形为 15 位数字 + 64 位 hex，且同账号稳定', () => {
  assert.match(DEVICE.deviceId, /^\d{15}$/);
  assert.match(DEVICE.machineId, /^[0-9a-f]{64}$/);
  const again = agentV3.deriveDevice(ACC, 'fd460732-dee9-4829-b0d6-05b7c0e8078e');
  assert.deepEqual(again, DEVICE);
  const other = agentV3.deriveDevice({ ...ACC, uid: '1839917280528971' }, '');
  assert.notEqual(other.deviceId, DEVICE.deviceId);
  assert.notEqual(other.machineId, DEVICE.machineId);
});

test('seal: AES-256-GCM 可逆，pin/at 正确进出', () => {
  const sealed = agentV3.seal('{"hello":"世界"}', {
    salt: Buffer.from('0102030405060708', 'hex'),
    nonce: Buffer.alloc(12, 7),
    at: 1797956000,
  });
  assert.equal(sealed.pin, '0102030405060708');
  assert.equal(sealed.at, '1797956000');
  assert.equal(decrypt(sealed.body, sealed.pin, sealed.at), '{"hello":"世界"}');
});

test('flatten: 角色、工具调用、工具结果都进入单条 prompt', () => {
  const flat = agentV3.flatten([
    { role: 'system', content: 'sys rule' },
    { role: 'user', content: 'hello' },
    {
      role: 'assistant',
      content: 'calling',
      tool_calls: [{
        id: 'c1',
        type: 'function',
        function: { name: 'get_time', arguments: '{"tz":"Asia/Shanghai"}' },
      }],
    },
    { role: 'tool', tool_call_id: 'c1', content: '2026-12-23' },
    { role: 'user', content: 'next' },
  ]);
  assert.equal(flat.system, 'sys rule');
  assert.match(flat.prompt, /^User: hello/);
  assert.match(flat.prompt, /Assistant called tool get_time/);
  assert.match(flat.prompt, /Tool result \(call_id=c1, name=get_time\):\n2026-12-23/);
});

test('flatten: 当前轮图片收集为 [Image #N]，历史图片用占位符', () => {
  const image = { type: 'image_url', image_url: { url: 'data:image/png;base64,AA==' } };
  const flat = agentV3.flatten([
    { role: 'user', content: [{ type: 'text', text: 'look' }, image] },
  ]);
  assert.equal(flat.images.length, 1);
  assert.equal(flat.images[0].mime, 'image/png');
  assert.match(flat.prompt, /\[Image #1\]/);

  const historical = agentV3.flatten([
    { role: 'user', content: [{ type: 'text', text: 'look' }, image] },
    { role: 'assistant', content: 'seen' },
    { role: 'user', content: 'next' },
  ]);
  assert.equal(historical.images.length, 0);
  assert.match(historical.prompt, /历史图片/);
});

test('flatten: 当前轮多张图片按顺序编号', () => {
  const image = { type: 'image_url', image_url: { url: 'data:image/png;base64,AA==' } };
  const flat = agentV3.flatten([
    { role: 'user', content: [{ type: 'text', text: 'a' }, image, image] },
  ]);
  assert.equal(flat.images.length, 2);
  assert.match(flat.prompt, /\[Image #1\]/);
  assert.match(flat.prompt, /\[Image #2\]/);
});

test('parseInlineImage: 拒绝远程 URL、非法 base64 和超限图片', () => {
  assert.throws(() => agentV3.parseInlineImage('https://example.com/a.png', 1024),
    /inline base64 data URLs/);
  assert.throws(() => agentV3.parseInlineImage('data:image/png;base64,AAAA', 2),
    /size limit/);
  assert.throws(() => agentV3.parseInlineImage('data:image/png;base64,!!!!', 1024),
    /invalid base64/);
  const img = agentV3.parseInlineImage('data:image/png;base64,AA==', 1024);
  assert.equal(img.mime, 'image/png');
  assert.equal(img.data.length, 1);
});

test('buildRequest: 模型名原样、mcp_tool_name 是 map、tools 进 mcp_tool_list', () => {
  const req = {
    model: 'deepseek-v4.1-flash-1214',
    messages: [{ role: 'user', content: 'Reply with exactly: OK' }],
    tools: [{
      type: 'function',
      function: {
        name: 'get_time',
        description: 'get time',
        parameters: { type: 'object', properties: { tz: { type: 'string' } } },
      },
    }],
    tool_choice: 'auto',
  };
  const body = agentV3.buildRequest(req, ACC, 'deepseek-v4.1-flash-1214', DEVICE, {
    now: new Date('2026-12-23T00:00:00+08:00'),
  });
  assert.ok(body);
  assert.equal(body.config_name, 'deepseek-v4.1-flash-1214');
  assert.equal(body.model_name, 'deepseek-v4.1-flash-1214');
  assert.equal(body.agent_type, 'solo_agent');
  assert.equal(body.function, 'solo_agent');
  assert.equal(body.device_id, DEVICE.deviceId);
  assert.deepEqual(body.mcp_tool_name, { client: ['get_time'] });
  assert.equal(Array.isArray(body.mcp_tool_name), false);
  assert.equal(body.mcp_tool_list[0].server_name, 'client');
  assert.equal(body.mcp_tool_list[0].tools[0].name, 'get_time');
  assert.equal(typeof body.mcp_tool_list[0].tools[0].input_schema, 'string');
  assert.deepEqual(JSON.parse(body.render_context.variables).powered_by,
    'deepseek-v4.1-flash-1214');
});

test('buildRequest: 当前轮图片的 image_id 进入 user_input.messages 与 query', () => {
  const image = { type: 'image_url', image_url: { url: 'data:image/png;base64,AA==' } };
  const req = {
    model: 'deepseek-v4.1-flash-1214',
    messages: [{ role: 'user', content: [{ type: 'text', text: 'look' }, image] }],
  };
  const flat = agentV3.flatten(req.messages);
  const body = agentV3.buildRequest(req, ACC, 'deepseek-v4.1-flash-1214', DEVICE, {
    flat,
    imageIds: ['img-1'],
  });
  assert.equal(body.user_input.messages.length, 2);
  assert.deepEqual(body.user_input.messages[1], { type: 'image', image_id: 'img-1' });
  const query = JSON.parse(body.query);
  assert.equal(query.length, 2);
  assert.deepEqual(query[1], { type: 'image', data: { image_id: 'img-1' } });
  assert.match(flat.prompt, /\[Image #1\]/);
});

test('uploadImage: 同账号上传三段链路、取 override image_id 并缓存', async () => {
  agentV3.clearImageCache();
  const data = Buffer.from([0x89, 0x50, 0x4e, 0x47, 1, 2, 3]);
  const image = {
    data,
    mime: 'image/png',
    ext: 'png',
    sha256: createHash('sha256').update(data).digest('hex'),
  };
  const calls = [];
  const fakeFetch = async (url, init = {}) => {
    calls.push({ url, method: init.method, headers: init.headers, body: init.body });
    if (url === 'https://api.example.test/api/ide/v1/get_resource_upload_url') {
      const request = JSON.parse(init.body);
      assert.equal(request.biz_type, 'image');
      assert.equal(request.targets.length, 1);
      assert.match(request.targets[0], /\.png$/);
      return new Response(JSON.stringify({
        Result: {
          session_key: 'sk',
          store_infos: [{ store_uri: 'abc.png', auth: 'Bearer upload' }],
          upload_hosts: ['https://upload.example'],
        },
      }), { status: 200, headers: { 'content-type': 'application/json' } });
    }
    if (url === 'https://upload.example/abc.png') {
      assert.equal(init.method, 'PUT');
      assert.equal(init.headers['Authorization'], 'Bearer upload');
      assert.equal(init.headers['Content-Type'], 'image/png');
      assert.equal(init.headers['Content-CRC32'], crc32(data).toString(16).padStart(8, '0'));
      return new Response('', { status: 200 });
    }
    if (url === 'https://api.example.test/api/ide/v1/commit_resource_upload_result') {
      return new Response(JSON.stringify({
        Result: { override_resource_id: 'img-123' },
      }), { status: 200, headers: { 'content-type': 'application/json' } });
    }
    throw new Error('unexpected fetch: ' + url);
  };
  const id = await agentV3.uploadImage(ACC, image, DEVICE, {
    origin: 'https://api.example.test',
    fetchImpl: fakeFetch,
  });
  assert.equal(id, 'img-123');
  assert.equal(calls.length, 3);
  const again = await agentV3.uploadImage(ACC, image, DEVICE, {
    origin: 'https://api.example.test',
    fetchImpl: fakeFetch,
  });
  assert.equal(again, 'img-123');
  assert.equal(calls.length, 3);
});

test('parseSse + parts: 流式文本、reasoning、run_mcp 拆包、用量与 finish', async () => {
  const sse = [
    'id:1',
    'event:thought',
    'data:{"reasoning_content":"Let","thought":""}',
    '',
    'id:2',
    'event:thought',
    'data:{"reasoning_content":"","thought":"OK"}',
    '',
    'id:3',
    'event:tool_call',
    'data:{"toolcall_id":"c1","tool_name":"run_mcp","arguments":"{\\"server_name\\":\\"client\\",\\"tool_name\\":\\"get_time\\",\\"args\\":{\\"tz\\":\\"Asia/Shanghai\\"}}"}',
    '',
    'id:4',
    'event:token_usage',
    'data:{"prompt_tokens":10,"completion_tokens":3,"total_tokens":13}',
    '',
    'id:5',
    'event:turn_completion',
    'data:{"task_completion":true,"finish_reason":"tool_use"}',
    '',
  ].join('\n');
  const body = streamOf(sse);
  const events = agentV3.parseSse(body);
  const parts = [];
  for await (const part of agentV3.parts(events, [{
    type: 'function',
    function: { name: 'get_time' },
  }])) {
    parts.push(part);
  }
  assert.deepEqual(parts.filter((p) => p.reasoning).map((p) => p.reasoning), ['Let']);
  assert.deepEqual(parts.filter((p) => p.text).map((p) => p.text), ['OK']);
  const call = parts.find((p) => p.call).call;
  assert.equal(call.id, 'c1');
  assert.equal(call.name, 'get_time');
  assert.deepEqual(JSON.parse(call.arguments), { tz: 'Asia/Shanghai' });
  assert.deepEqual(parts.find((p) => p.usage).usage, {
    prompt_tokens: 10,
    completion_tokens: 3,
    total_tokens: 13,
  });
  assert.equal(parts.find((p) => p.finish).finish, 'tool_calls');
  assert.equal(body.locked, false);
});

test('parseSse + parts: event:error 的 code/message 原样带出', async () => {
  const sse = [
    'id:1',
    'event:error',
    'data:{"code":4011,"message":"rate limited","extra":null}',
    '',
  ].join('\n');
  const events = agentV3.parseSse(streamOf(sse));
  const parts = [];
  for await (const part of agentV3.parts(events, [])) parts.push(part);
  assert.deepEqual(parts, [{ error: 'rate limited', code: 4011 }]);
});

test('parseSse: 正常读完与提前退出都释放 ReadableStream 锁', async () => {
  const sse = [
    'event:thought',
    'data:{"thought":"A","reasoning_content":""}',
    '',
    'event:thought',
    'data:{"thought":"B","reasoning_content":""}',
    '',
  ].join('\n');

  const body = streamOf(sse);
  for await (const _ of agentV3.parseSse(body)) { /* consume */ }
  assert.equal(body.locked, false);

  const body2 = streamOf(sse);
  for await (const _ of agentV3.parseSse(body2)) { break; }
  assert.equal(body2.locked, false);
});

test('parseSessionUsage: 顶层与 data 包装均可解析 credits_by_source 与 token', () => {
  const top = {
    user_usage_group_by_session: {
      credits_by_source: { trae: '0.06320' },
      extra_info: { input_token: 10, output_token: 2, cache_read_token: 3, cache_write_token: 1 },
      model_name: 'DeepSeek-V4.1-Flash-1214',
      user_input_preview: 'hi',
    },
  };
  const s = agentV3.parseSessionUsage(top);
  assert.equal(s.credits, 0.0632);
  assert.equal(s.input_token, 10);
  assert.equal(s.output_token, 2);
  assert.equal(s.cache_read_token, 3);
  assert.equal(s.cache_write_token, 1);
  assert.equal(s.model_name, 'DeepSeek-V4.1-Flash-1214');
  assert.equal(s.preview, 'hi');

  const wrapped = {
    data: {
      code: 0,
      user_usage_group_by_session: { credits_float: 1.5, extra_info: {} },
    },
  };
  assert.equal(agentV3.parseSessionUsage(wrapped).credits, 1.5);

  // 空信封（上游尚未落账）返回 null，不能用 0 冒充已结算。
  assert.equal(agentV3.parseSessionUsage({
    user_usage_group_by_session: { credits_float: 0, extra_info: {} },
  }), null);
});

test('waitSessionUsage: 首轮空信封后轮询拿到结算并带正确鉴权/入参', async () => {
  let calls = 0;
  const fetchImpl = async (url, opts) => {
    calls += 1;
    assert.equal(url, agentV3.V3_ORIGIN + agentV3.USAGE_PATH);
    assert.equal(opts.method, 'POST');
    assert.equal(opts.headers.Authorization, 'Cloud-IDE-JWT test-token');
    assert.deepEqual(JSON.parse(opts.body), { session_id: 'sess-1' });
    const body = calls === 1
      ? { user_usage_group_by_session: {} }
      : { user_usage_group_by_session: {
          credits_by_source: { trae: '0.5' },
          extra_info: { input_token: 5, output_token: 1 },
        } };
    return { ok: true, text: async () => JSON.stringify(body) };
  };
  const u = await agentV3.waitSessionUsage(ACC, 'sess-1', { fetchImpl, delays: [1, 1] });
  assert.equal(calls, 2);
  assert.equal(u.credits, 0.5);
  assert.equal(u.input_token, 5);
});

test('headers: agent-v3 请求带 X-Helios 与 X-Medusa 准入头', () => {
  const h = agentV3.headers(ACC, DEVICE, { appId: 'app', brand: 'All Series' },
    { pin: 'p', at: '1' });
  assert.match(h['X-Helios'], /^1:[0-9a-f]+:[0-9a-f]+$/);
  assert.match(h['X-Medusa'], /^m[0-9a-f]+$/);
});
