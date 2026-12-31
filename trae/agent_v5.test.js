'use strict';
/**
 * agent_v5.js 单测（v4.2 传输层改造版）。
 * 运行：node --test trae/agent_v5.test.js
 */

const test = require('node:test');
const assert = require('node:assert/strict');
const v5 = require('./agent_v5');

const ACC = { uid: 'u-1', token: 'jwt-1' };
const DEVICE = { deviceId: '123456789012345', machineId: 'ab'.repeat(32) };
const SITE = { appId: v5.V5_APP_ID, brand: 'All Series' };
const TOOLS = [{
  type: 'function',
  function: {
    name: 'read',
    description: 'read a file',
    parameters: { type: 'object', properties: { path: { type: 'string' } } },
  },
}];

function build(over = {}) {
  return v5.buildRequest({
    messages: [{ role: 'system', content: 'sys rule' }, { role: 'user', content: 'hello' }],
    tools: [],
    modelKey: 'deepseek-v4.1-flash',
    displayName: 'deepseek-v4.1-flash',
    acc: ACC,
    device: DEVICE,
    sessionKey: 'sess-' + Math.random().toString(36).slice(2),
    maxMode: true,
    effort: '',
    imageMap: [],
    forceFresh: false,
    ...over,
  });
}

function eventsOf(list) {
  return (async function* () {
    for (const e of list) yield e;
  })();
}

async function collect(parts) {
  const out = [];
  for await (const p of parts) out.push(p);
  return out;
}

test('出站头：明文 JSON、3.4.38/20261216、Cloud-IDE-JWT', () => {
  const h = v5.headers(ACC, DEVICE, SITE);
  assert.equal(h['User-Agent'], 'Trae/3.4.38');
  assert.equal(h['X-App-Version'], '3.4.38');
  assert.equal(h['X-App-Version-Code'], '20261216');
  assert.equal(h['Authorization'], 'Cloud-IDE-JWT jwt-1');
  assert.equal(h['X-Uid'], 'u-1');
  assert.equal(h['X-Device-Id'], DEVICE.deviceId);
  assert.equal(v5.V5_CLIENT.version, '3.4.38');
});

test('buildRequest：lite 主通道、Max mode_type=2、系统提示进 raw_rules', () => {
  const r = build();
  assert.equal(r.body.run_context.agent.agent_type, 'solo_agent_lite');
  assert.equal(r.body.run_context.agent.config_name, 'deepseek-v4.1-flash');
  assert.equal(r.body.run_context.agent.model_name, 'deepseek-v4.1-flash');
  assert.equal(r.body.run_context.agent.mode_type, 2);
  assert.deepEqual(r.body.history_id_list, []);
  assert.equal(r.body.run_context.base_render_context.raw_rules[0].file_path, 'SYSTEM_INSTRUCTIONS.md');
  assert.match(r.body.run_context.base_render_context.raw_rules[0].content, /sys rule/);
  assert.match(r.body.input.user_message.messages[0].text_content, /hello/);
  assert.equal(r.meta.mode, 'fresh');
  assert.equal(r.meta.oversize, false);
});

test('buildRequest：无工具也带 16 个占位槽（lite 过闸）', () => {
  const r = build();
  const caps = r.body.run_context.capabilities;
  assert.equal(caps.available_tool_list.length, 16);
  assert.deepEqual(caps.mcp_tool_names, {});
  assert.deepEqual(caps.mcp_tools, []);
});

test('buildRequest：工具声明进 capabilities.mcp_tools，并补足 16 槽', () => {
  const r = build({ tools: TOOLS });
  const caps = r.body.run_context.capabilities;
  assert.equal(caps.available_tool_list.length, 16);
  assert.equal(caps.available_tool_list[0], 'mcp_client_read');
  assert.deepEqual(caps.mcp_tool_names.client, ['read']);
  assert.equal(caps.mcp_tools[0].server_name, 'client');
  assert.equal(caps.mcp_tools[0].tools[0].name, 'read');
  assert.equal(caps.mcp_tools[0].tools[0].full_label, 'mcp_client_read');
  assert.deepEqual(r.fullToOrig, { mcp_client_read: 'read', read: 'read' });
});

test('buildRequest：effort 原样下发，none 关闭 thinking', () => {
  const r = build({ effort: 'max' });
  assert.equal(r.body.run_context.agent.reasoning_effort, 'max');
  assert.equal(r.body.run_context.agent.reasoning_effort_level, 'max');
  const r0 = build({ effort: 'none' });
  assert.equal(r0.body.run_context.agent.thinking_type, 'disabled');
});

test('buildRequest：maxMode=false 不带 mode_type', () => {
  const r = build({ maxMode: false });
  assert.equal(r.body.run_context.agent.mode_type, undefined);
});

test('buildRequest：当前轮图片以 image_id 挂在 user_message，历史图只占位', () => {
  const r = build({
    messages: [
      { role: 'user', content: [{ type: 'text', text: 'hi' }, { type: 'image_url', image_url: { url: 'data:image/png;base64,AAAA' } }] },
    ],
    imageMap: [{ msgIndex: 0, partIndex: 1, imageId: 'img_a' }],
  });
  const msgs = r.body.input.user_message.messages;
  assert.equal(msgs[0].type, 'text');
  assert.deepEqual(msgs[1], { type: 'image', image_id: 'img_a' });
  assert.equal(r.meta.images, 1);
});

test('空对话返回 null；forceFresh 丢弃已有会话', () => {
  assert.equal(build({ messages: [] }), null);
});

test('会话续轮：context_id + history_id_list + tool_results', async () => {
  v5.clearSessions();
  const sk = 'sess-tool';
  const r1 = build({ messages: [{ role: 'user', content: 'hi' }], tools: TOOLS, sessionKey: sk });
  const evs = [
    { event: 'context_config', data: { context_id: 'ctx-1' } },
    { event: 'history', data: { history: { history_id: 'h1', session_id: 'sid-1' } } },
    { event: 'tool_call_delta', data: { tool_call_id: 'tc1', tool_name: 'mcp_client_read', arguments_delta: '{"path":"a"}' } },
    { event: 'request_completion', data: { finish_reason: 'tool_use' } },
  ];
  const parts = await collect(v5.parts(eventsOf(evs), {
    tools: TOOLS, emu: false, fullToOrig: r1.fullToOrig, state: r1.state,
  }));
  const call = parts.find((p) => p.call).call;
  assert.equal(call.id, 'tc1');
  assert.equal(call.name, 'read');
  assert.deepEqual(JSON.parse(call.arguments), { path: 'a' });
  assert.equal(parts.at(-1).finish, 'tool_calls');
  assert.equal(r1.state.contextId, 'ctx-1');
  assert.equal(r1.state.sessionId, 'sid-1');
  assert.deepEqual(r1.state.historyIdList, ['h1']);

  v5.commitState(r1.state, r1.meta, [call]);
  const r2 = build({
    messages: [
      { role: 'user', content: 'hi' },
      { role: 'assistant', content: '', tool_calls: [{ id: 'tc1', type: 'function', function: { name: 'read', arguments: '{"path":"a"}' } }] },
      { role: 'tool', tool_call_id: 'tc1', content: 'file body' },
    ],
    tools: TOOLS,
    sessionKey: sk,
  });
  assert.equal(r2.meta.mode, 'tool_results');
  assert.equal(r2.body.context_id, 'ctx-1');
  assert.deepEqual(r2.body.history_id_list, ['h1']);
  assert.equal(r2.body.input.tool_results.results[0].tool_call_id, 'tc1');
  assert.equal(r2.body.input.tool_results.results[0].tool_name, 'mcp_client_read');
  assert.equal(r2.body.input.tool_results.results[0].content, 'file body');
});

test('用户追问续轮：只发最新 user，不重放历史', () => {
  v5.clearSessions();
  const sk = 'sess-follow';
  const r1 = build({ messages: [{ role: 'user', content: 'hi' }], sessionKey: sk });
  r1.state.contextId = 'ctx-1';
  r1.state.historyIdList = ['h1'];
  v5.putSession(r1.state);
  v5.commitState(r1.state, { ...r1.meta, turnCount: 1 }, []);
  const r2 = build({
    messages: [
      { role: 'user', content: 'hi' },
      { role: 'assistant', content: 'hello' },
      { role: 'user', content: 'follow up' },
    ],
    sessionKey: sk,
  });
  assert.equal(r2.meta.mode, 'user_followup');
  assert.equal(r2.body.context_id, 'ctx-1');
  assert.deepEqual(r2.body.history_id_list, ['h1']);
  assert.match(r2.body.input.user_message.messages[0].text_content, /follow up/);
});

test('history 事件里的工具调用可恢复；忽略旧轮 ignoreIds 不在此层', async () => {
  const parts = await collect(v5.parts(eventsOf([
    { event: 'history', data: { history: { history_id: 'h', messages: JSON.stringify({ raw_messages: [{ role: 'assistant', tool_calls: [{ index: 0, id: 'call_h', type: 'function', function_call: { name: 'read', arguments: '{"path":"x"}' } }] }] }) } } },
    { event: 'request_completion', data: { finish_reason: 'tool_calls' } },
  ]), { tools: TOOLS, fullToOrig: { read: 'read' } }));
  const call = parts.find((p) => p.call).call;
  assert.equal(call.id, 'call_h');
  assert.equal(call.name, 'read');
  assert.deepEqual(JSON.parse(call.arguments), { path: 'x' });
  assert.equal(parts.at(-1).finish, 'tool_calls');
});

test('parts：text / reasoning / usage / finish', async () => {
  const parts = await collect(v5.parts(eventsOf([
    { event: 'reasoning_delta', data: { delta: 'think ' } },
    { event: 'output_text_delta', data: { delta: '你好' } },
    { event: 'output_text_delta', data: { delta: '世界' } },
    { event: 'token_usage', data: { prompt_tokens: 10, completion_tokens: 2 } },
    { event: 'request_completion', data: { finish_reason: 'end_turn' } },
  ]), { tools: [] }));
  assert.equal(parts.find((p) => p.reasoning).reasoning, 'think ');
  const text = parts.filter((p) => p.text).map((p) => p.text).join('');
  assert.equal(text, '你好世界');
  assert.deepEqual(parts.find((p) => p.usage).usage, { prompt_tokens: 10, completion_tokens: 2, total_tokens: 12 });
  assert.equal(parts.at(-1).finish, 'stop');
});

test('parts：stream error 透出 code/message', async () => {
  const parts = await collect(v5.parts(eventsOf([
    { event: 'error', data: { code: 5900000, message: 'V5 request failed' } },
  ]), {}));
  assert.equal(parts.length, 1);
  assert.equal(parts[0].code, 5900000);
  assert.equal(parts[0].error, 'V5 request failed');
});

test('parts：事件流未完成就结束 → 报 error 而非静默 stop', async () => {
  const parts = await collect(v5.parts(eventsOf([
    { event: 'output_text_delta', data: { delta: 'hi' } },
  ]), {}));
  assert.match(parts.at(-1).error, /完成前就结束/);
  assert.equal(parts.some((p) => p.finish), false);
});

test('parts：无正文无工具 → error（emu 模式交上层纠正）', async () => {
  const parts = await collect(v5.parts(eventsOf([
    { event: 'request_completion', data: { finish_reason: 'end_turn' } },
  ]), { tools: [] }));
  assert.equal(parts.length, 1);
  assert.match(parts[0].error, /没有返回任何内容/);
  const emu = await collect(v5.parts(eventsOf([
    { event: 'request_completion', data: { finish_reason: 'end_turn' } },
  ]), { tools: TOOLS, emu: true }));
  assert.equal(emu.at(-1).finish, 'stop');
  assert.equal(emu.some((p) => p.error), false);
});

test('emu（remote）：CLIENT_TOOLS.md + 文本 <tool_call> 协议产出 call', async () => {
  const r = build({
    tools: TOOLS,
    modelKey: 'deepseek-v4.1-flash-1214',
    displayName: 'deepseek-v4.1-flash-1214',
    agentTypeOverride: 'solo_agent_remote',
  });
  assert.equal(r.emu, true);
  assert.equal(r.body.run_context.agent.agent_type, 'solo_agent_remote');
  assert.equal(r.body.run_context.capabilities, undefined);
  const rule = r.body.run_context.base_render_context.raw_rules.find((x) => x.file_path === 'CLIENT_TOOLS.md');
  assert.ok(rule && rule.content.includes('"name":"read"'));
  const parts = await collect(v5.parts(eventsOf([
    { event: 'context_config', data: { context_id: 'ctx-e' } },
    { event: 'history', data: { history: { history_id: 'he' } } },
    { event: 'output_text_delta', data: { delta: 'hello <tool_call>\n{"name":"read","arguments":{"path":"x"}}\n</tool_call> world' } },
    { event: 'request_completion', data: { finish_reason: 'end_turn' } },
  ]), { tools: TOOLS, emu: true, fullToOrig: r.fullToOrig, state: r.state }));
  const text = parts.filter((p) => p.text).map((p) => p.text).join('');
  assert.equal(text, 'hello  world');
  const call = parts.find((p) => p.call).call;
  assert.equal(call.name, 'read');
  assert.deepEqual(JSON.parse(call.arguments), { path: 'x' });
});

test('resolveAgentType 一律 lite；usesEmuTools 只认 remote', () => {
  assert.equal(v5.resolveAgentType('deepseek-v4.1-flash'), 'solo_agent_lite');
  assert.equal(v5.usesEmuTools('solo_agent_lite'), false);
  assert.equal(v5.usesEmuTools('solo_agent_remote'), true);
});

test('EmuToolCallParser：分片边界与多调用', () => {
  const p = new v5.EmuToolCallParser();
  const src = 'A<tool_call>{"name":"read","arguments":{"path":"x"}}</tool_call>B<tool_call>{"name":"ls","arguments":{}}</tool_call>C';
  let out = '';
  for (let i = 0; i < src.length; i += 7) out += p.feed(src.slice(i, i + 7));
  out += p.flush();
  assert.equal(out, 'ABC');
  assert.deepEqual(p.calls, [['read', '{"path":"x"}'], ['ls', '{}']]);
});

test('buildCorrectiveBody：沿用 context/history', () => {
  const st = { conversationId: 'conv', userMessageId: 'um', agentRunId: 'ar', contextId: 'ctx-1', historyIdList: ['h1'] };
  const b = v5.buildCorrectiveBody(st, 'retry please');
  assert.equal(b.context_id, 'ctx-1');
  assert.deepEqual(b.history_id_list, ['h1']);
  assert.match(b.input.user_message.messages[0].text_content, /retry please/);
});

test('超限分段：2MiB 单条文本切成 3 段，body 首段带包装', () => {
  const r = build({
    messages: [{ role: 'user', content: 'z'.repeat(2 * 1024 * 1024) }],
    tools: [],
    sessionKey: 'sess-chunk',
  });
  assert.equal(r.meta.chunked, true);
  assert.equal(r.meta.chunkTexts.length, 3);
  assert.equal(r.meta.chunkCount, 3);
  assert.equal(r.meta.oversize, false);
  assert.match(r.body.input.user_message.messages[0].text_content, /^【长内容分段投递 1\/3】/);
  for (const c of r.meta.chunkTexts) assert.ok(Buffer.byteLength(c) < v5.maxBodyBytes());
});

test('超限分段：3.2MiB 需要 4 段超过上限 → oversize + chunkCount', () => {
  const r = build({
    messages: [{ role: 'user', content: 'y'.repeat(3.2 * 1024 * 1024) }],
    tools: [],
    sessionKey: 'sess-huge',
  });
  assert.equal(r.meta.oversize, true);
  assert.equal(r.meta.chunked, false);
  assert.ok(r.meta.chunkCount > v5.maxChunks());
});

test('planChunkTexts：预算够时切段，超上限时报错', () => {
  const ok = v5.planChunkTexts('a'.repeat(3000), { limit: 2000, overhead: 200 });
  assert.ok(Array.isArray(ok.chunks));
  assert.deepEqual(ok.chunkCount, ok.chunks.length);
  const no = v5.planChunkTexts('a'.repeat(8000), { limit: 2000, overhead: 200 });
  assert.equal(no.chunks, null);
  assert.match(no.error, /超过上限/);
});

test('历史压缩：省略旧轮并标记', () => {
  const msgs = [{ role: 'user', content: 'first ' + 'f'.repeat(4000) }];
  for (let i = 0; i < 300; i++) {
    msgs.push({ role: 'user', content: 'u' + i + ' ' + 'x'.repeat(4000) });
    msgs.push({ role: 'assistant', content: 'a' + i + ' ' + 'y'.repeat(4000) });
  }
  msgs.push({ role: 'user', content: 'latest question' });
  const r = build({ messages: msgs, tools: [], sessionKey: 'sess-compact' });
  assert.equal(r.meta.oversize, false);
  const txt = r.body.input.user_message.messages[0].text_content;
  assert.match(txt, /earlier history compacted/);
  assert.match(txt, /latest question/);
});

test('会话索引：findSessionBySession / findSessionByToolCallIds / invalidateSession', () => {
  v5.clearSessions();
  const r = build({ messages: [{ role: 'user', content: 'hi' }], tools: TOOLS, sessionKey: 'sess-idx' });
  r.state.contextId = 'ctx-i';
  r.state.historyIdList = ['h-i'];
  r.state.pendingToolCalls = { tc9: 'mcp_client_read' };
  v5.putSession(r.state);
  assert.equal(v5.findSessionBySession('sess-idx', 'deepseek-v4.1-flash'), r.state);
  assert.equal(v5.findSessionByToolCallIds(['tc9']), r.state);
  v5.invalidateSession(r.state);
  assert.equal(v5.findSessionBySession('sess-idx', 'deepseek-v4.1-flash'), null);
  assert.equal(v5.findSessionByToolCallIds(['tc9']), null);
});
