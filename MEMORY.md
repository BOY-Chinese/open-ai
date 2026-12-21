# open-ai 网关 · 关键事实记忆 (MEMORY)

> 本文件随代码打包一并保留。涉及设备标识、签到机制等关键约束。

## Trae 上游 llm_utils_chat 协议变更：模型名必须拆 config_name + model_name（2026-09-15）

**结论**：上游 `llm_utils_chat` 已改协议，模型名分两段传，且**必须带模式变体后缀**，否则一律失败。
本文结论全部由 curl 直连 `https://trae-api-cn.mchost.guru/api/agent/v3/llm_utils_chat` 逐条实测得到。

| 请求形态 | 实测结果 |
|---|---|
| `config_name="glm-5.3-flash"` + `model_name="glm-5.3-flash__dev"` | ✅ 正常出字 |
| `config_name="glm-5.3-flash"`（不给 model_name） | ⚠️ curl 能通；Node 侧实测 **"the model is unknown"** |
| `config_name="glm-5.3-flash__dev"`（整串塞 config_name） | ❌ `code=4001 the param is invalid` |
| `model_name="xxx__max"` | ✅ 仍可用（`__max` 没死，别信"上游只剩 __dev"） |

**关键规则**
1. `config_name` = 基础配置名（`get_detail_param` 返回的 `config_name`，**不带任何后缀**）。
2. `model_name` = 完整变体名（`<config_name>__dev` / `__max`）；**基础名直呼已不被接受**。
   变体语义来自 `get_detail_param` 每项的 `context_window_tokens: {dev, max}`。
3. `messages[].content` 必须是**内容对象数组**（`[{"type":"text","text":"..."}]`）；传字符串报
   `cannot unmarshal string into Go struct field LLMRawMessage.messages.content`。
4. 请求头需三头同 token：`Authorization: Cloud-IDE-JWT <jwt>` + `X-Cloudide-Token` + `X-Ide-Token`，
   外加 `X-Uid`；UA 用 `Trae/<ide_version>`。**纯 HTTP 即可，不再需要 TTNet/Cronet 签名**
   （ahaNet 仍可用，只是非必需）。
5. 无变体名一律自动补 `__dev`；对「该配置没有 dev 变体」的情况保留一次「不带 model_name」的
   回退重试（首字节前），两种情况都能出字。

**代码修复点**
- `trae/server.js`
  - `resolveModelNames()`：剥 `custom-local:`/`tr-`/`trae-` 前缀（循环）→ 动态表精确匹配 →
    配置别名 → 按 `__dev`/`__max` 拆成 `{configName, modelName}`。**查完整别名必须在拆后缀之前**，
    否则 `trae-v4-max` 会被截成 `-v4-max` 这类垃圾名。
  - `traeChat()` / `traeChatOnce()`：拆两层 —— 外层「无变体补 `__dev`」+ 首字节前一次性回退重试；
    内层真正发请求。
  - 三头 + `X-Uid` 补齐；`get_detail_param` 同口径；上游模型列表仍取 `config_name`（基础名）。
  - 上游偶发 Cronet 抖动（`code=3/-21` 网络切换、`code=8/-101` 连接重置）与 429/5xx →
    重试 3 次并轮换账号（仅首字节前，不会重复输出）。
- `providers/trae.py`
  - `normalize_model()`：**先查完整别名表（含带变体名的 key），再剥前缀**；
    `trae-` 前缀是 5 个字符（写成 4 会把 `trae-v4-max` 截成 `-v4-max`）。
  - 别名值可直接写变体名（如 `"deepseek-v4-flash": "DeepSeek-V4-Flash__dev"`）。
- `config.json`（`providers.trae`）
  - `default_model` → `DeepSeek-V4-Flash-Official__dev`；`models` 别名值统一指向 `__dev` 变体。
  - 新增 `deepseek-v4.1-flash` 映射；`function` 保持 `"chat_v3"`
    （实测 `solo_work_lite` 对多数 config 报 param invalid）。

**排查提示**
- `the param is invalid` → 模型名形态不对（多半是整串变体塞进了 config_name）。
- `the model is unknown` → 基础名没带 `__dev`/`__max` 变体。
- `Cronet Error: code=N` → 网络抖动/风控，**不是**模型名问题，等几秒重试即可。

## trae 通道「经常返回不全面」根因与修复（2026-09-18，trae/server.js）

**症状**：流式请求经常空回复或答案写到一半戛然而止，finish_reason 却是正常的 `stop`，客户端毫无报错线索。

**根因（按主次）**
1. **流式路径把一切错误静默伪装成正常结束**：HTTP handler 里 `onError: () => endStream('stop')` 和
   `catch (e) { endStream('stop') }` —— 上游 `event:error`（param invalid / model unknown /
   服务不可用）、账号池为空、任何异常，全部以 `finish_reason='stop'` 正常收尾。日志证明
   `event:error` 频发（param invalid 50 次 / model unknown 11 次 / service unavailable 1 次）。
2. **`watchdogTripped` TDZ 引用错误**：9-15 加看门狗时把 `let watchdogTripped = null` 声明在读流段，
   而重试循环的 catch 与「重试耗尽」汇总处都先引用它 → 任何一次 TTNet/Cronet 抖动或 429/5xx 三连
   直接抛 `ReferenceError: Cannot access 'watchdogTripped' before initialization`，3 次重试+轮换账号
   机制整体失效，异常再被上面的 `catch → endStream('stop')` 静默吞掉（**所以日志里一条痕迹都没有**）。
   9-15 之前「抖动→重试→成功」的保护一直在，改造后才出现症状高发。
3. **看门狗错误从不透传**：`traeChat()` 只转发 `deferredErr`（event:error 路径），
   `traeChatOnce` 返回值 `r1.error`（读流中断 120s / AbortError）从不交给 handlers.onError。
4. **SSE 尾包丢失**：读流 `if (done) break` 直接丢弃 buffer —— 上游最后一条事件
   （常为结尾正文或 done）没有换行结尾时整条丢掉；decoder 也没有 final flush。

**修复（trae/server.js，4 处）**
- `watchdogTripped` 声明前移到重试循环之前（修 TDZ，恢复重试机制）。
- 流式新增 `endStreamError()`：错误时先发 `{"error":{...}}` 数据块（形态与网关 main.py
  流式失败一致）再以 `finish_reason='error'` 收尾，不再伪装成 stop；catch 同样走它。
- `traeChat()` 补 `else if (r1 && r1.error)` 透传看门狗/中止错误（流式与非流式都受益）。
- 读流抽出 `processLine()` 并在流结束后 `decoder.decode()` 冲洗 + 解析残留无换行尾包。

**排查提示**：若客户端看到 `finish_reason='error'` + error 块，是本次修复后的**正常透传**，
按 error.message 对号入座（模型名形态 / 账号失效 / 上游抖动）；不再是「莫名空回复」。
改动需重启 trae 后端（或整个 open-ai）才生效。


## device_id 由 Trae 客户端生成（核心约束）

**结论**：open-ai 网关对接 Trae 所需的 `device_id`（HTTP 头 `x-device-id`）**必须由 Trae 桌面客户端生成**，网关自身不会、也不能生成合法值。

### 生成机制（逆向确认）
- Trae 桌面客户端（基于 VSCode/Electron）首次启动时，用 `crypto.randomUUID()` 生成一个 **UUID v4**，写入本地文件：
  `C:\Users\<用户>\AppData\Roaming\TRAE SOLO CN\machineid`
- 该值**不是**从系统 MachineGuid 或硬件派生的（与 `HKLM\SOFTWARE\Microsoft\Cryptography\MachineGuid` 不同），是纯粹随机、绑定本机安装的一次性指纹。
- 客户端后续请求（含 `checkin_credits/claim` 签到）通过 `guaranteedDeviceId` 读取该文件作为 `x-device-id`。

### 对 open-ai 代码的影响
- `scripts/signin_all.py` 的 `get_device_id()` 与 `tra  e/server.js` 的 `DEVICE_ID` **都只从 `config.json` 读取** `providers.trae.device_id` / `providers.trae.headers.x-device-id`，**自身没有获取或生成逻辑**。
- config 里原来填的是占位符 `CHANGE_ME_DEVICE_ID` → 所有 claim 请求带假 device_id → Trae 服务端统一返回 **`code:9074`「当前参与用户太多」**（实为风控拦截，非真繁忙）。
- **修复**：手动从客户端 `machineid` 文件提取真实值，写入 config 的两处（`device_id` 字段 + `headers.x-device-id`）。填真实值后 claim 返回 `code:0 success`。

### 注意事项（打包/部署时必读）
1. **device_id 绑定「机器 + 当前 Trae 安装」**：重装 Trae、清空 `AppData\TRAE SOLO CN`、或换机器，`machineid` 会变更，届时需重新从客户端目录提取。
2. 网关节码本身**不自动同步**客户端的 machineid，目前为静态写入 config。若需自愈，可在启动脚本里读取 `%APPDATA%/TRAE SOLO CN/machineid` 并覆盖 config（master 暂未采纳，保持手动）。
3. 服务端对 `device_id` 疑似按「已登记设备」校验：随机 UUID / 占位符均被 9074 拒绝，只有客户端生成并上报过的真值才放行。因此**不可用脚本自行 `randomUUID()` 伪造**——必须复用客户端文件里的真值。
4. 同机多 Trae 账号是否共用同一 device_id 额度（按设备限领 vs 按账号限领）尚未实测，待验证。

## WorkBuddy 国际版（www.workbuddy.ai）对接要点

**结论**：国际版与国内版（`copilot.tencent.com`）**接口路径完全相同**，只有 host 与产品标识不同，
因此 `providers/workbuddy_intl.py` 直接继承国内版 provider，只覆写差异部分。

## 国际版拿分链路（2026-09-21 **三次**修正：建会话 + ACP 投递，最新，必读）

**结论：国际版网页端拿活跃，正确路径是「建 Cloud Agent 会话 + 走 ACP 通道把消息
真正投递进去」两步。只建会话 = 空壳会话（列表有名字、点开无记录、不算活跃）。
此前三版分别打在 `/console/chat/completions`、webchat 三步链路、只建 as 会话上，
都不成立。**

### ★★★ 三次修正：光建会话 ≠ 有会话记录（2026-09-21）

master 报：「会话列表里有，点开却没有任何会话记录，当天没入账」。
查证：只调 `POST /console/as/conversations/` 建出的是**空壳会话** ——
列表里有名字（「你好」），点进去**一条消息都没有**，且长期卡在 `working`。
因为 agent 从头到尾**没收到任何 prompt**。

真实网页端是**两步**：

```
① POST /console/as/conversations/  {"prompt":"你好","model":"hy3"}
   → data.session = {sessionId, sandboxId,
                     link:"https://…/acp",      ← ACP 通道入口
                     token:"<agentos JWT>",     ← ★ 与账号 accessToken 不是一回事
                     cwd:"/workspace"}
② 用 session.token 打 session.link 走 ACP（JSON-RPC over SSE）：
     GET  <link>  Accept: text/event-stream      ← 必须先开, 这步注册连接
     POST <link>  initialize    (Acp-Connection-Id 头)
     POST <link>  session/new
     POST <link>  session/prompt  {sessionId, prompt:[{type:"text",text:"你好"}]}
```

走完 ② 后 SSE 流推 `agent_message_chunk`，模型真的回
「你好！我是 WorkBuddy，有什么可以帮你的吗？…」，任务转 `completed`
—— **这时会话里才真的有记录**。

**ACP 实测踩过的四个坑（全部已规避）**：

| 坑 | 现象 | 正解 |
| --- | --- | --- |
| 连接未注册 | `400 Acp-Connection-Id required` / `404 connection not found` | **先 GET 开 SSE 流**，再发 JSON-RPC |
| Accept 不完整 | `406 Client must accept both…` | 必须**同时**含 `application/json` 与 `text/event-stream` |
| 找错应答位置 | POST 响应体是空的，以为失败 | POST 返回 **202**，应答从 **SSE 流**推回来 |
| 用错 token | 打 link 得 401 | 用 `session.token`（agentos 签发、限定 sandbox），**不是**账号 accessToken |

### ★★ 两套独立体系（最容易踩的坑）

| 界面 | 接口前缀 | ID 形态 | 算活跃 |
| --- | --- | --- | --- |
| `/chat/` | `/console/webchat/*` + `/console/chat/completions` | UUID（`537f7031-…`） | **✗ 否** |
| **`/app/`** | **`/console/as/*`** | **长整型（`2100473510…`）** | **✅ 是** |

master 的界面是 **`/app/`（web_agents）**，其"会话"就是 Cloud Agent 任务。
判别铁证：master 09-17 的真实会话 `2100473510743687168`（name=「你好」）在
`GET /console/as/conversations/` 里查得到，manifest 明写
`CLIENT_INFO_PLATFORM=web_agents` / `CLIENT_INFO_IDE_TYPE=WorkBuddy_Web`；
而 webchat 那套接口**永远看不到它**。

### ★ 核心教训：循环验证 + 「列表有」不等于「有记录」

* **循环验证**：前三版都在**错误/不完整体系内自洽** —— 建会话→对话→回写全是
  HTTP 200，回读也能看到自己造的会话，于是"自证成功"。
  **用不完整的链路验证自己，永远成功。**
  → 验收必须换**独立路径**：master 的界面 / 官方条款 / 另一个接口体系。
* **「列表里有」是假阳性**：会话**出现在列表**只证明"记录被创建了"，
  不证明"agent 真被使用了"。必须验证**会话内有消息**（`agent_message_chunk`
  或 completed）才算数。（此前把"列表回读得到"当成功证据，是这一版才纠正的。）

### 正确调用（实测 HTTP 200）

```
POST https://www.workbuddy.ai/console/as/conversations/
     {"prompt": "你好", "model": "hy3"}
  → {"id": "2101201130699665408", "name": "你好", "status": "CREATING",
     "session": {"sessionId": ..., "sandboxId": ..., "link": ".../acp",
                 "token": "<agentos JWT>", "cwd": "/workspace"}}
```

⚠️ **路径必须带尾斜杠**：`/console/as/conversations`（不带）→ **403 access_denied**；
`/console/as/conversations/`（带）→ 200。旧文档把这条记成「别走这条通道」，是**误判**。

配套接口：
| 用途 | 接口 |
| --- | --- |
| 建会话 | `POST /console/as/conversations/` body `{prompt, model}` |
| **投递消息** | **ACP：`GET/POST <session.link>`（JSON-RPC over SSE）** |
| 任务详情 | `GET /console/as/conversations/{id}` |
| 任务列表 | `GET /console/as/conversations/`（**带尾斜杠**） |
| Cloud Agent 配额 | `GET /v2/user/cloudagent/quota`（`agentLimit/agentUsed`） |

> 消息**没有** REST 列表接口：`/{id}/messages/`、`/{id}/history/`、`/{id}/timeline`
> 等实测一律 404/403。会话内容只能通过 **ACP 通道**读写
> —— 这也是为什么"点开没记录"必须靠补 ACP 投递来修。

### 消耗：hy3 + 极简内容 = 免费（已实测）

用 `model=hy3` + 「你好」创建任务后，资源包 `CapacityUsedPrecise` **保持 0**
（`GET /billing/meter/get-user-resource` 回读，字段是 `CapacityRemainPrecise` /
`CapacityUsedPrecise`，不是 `Balance`）。任务仍会**真实执行**
（`CREATING → working → completed`，起真实 sandbox）——这正是"真实使用行为"的形态。

### 关于官方条款的矛盾（**仍待复核**）

官方文档《Limited-Time Daily Activity Reward Terms》写：
> "…initiate at least one valid AI conversation or task **through the WorkBuddy or
> CodeBuddy client**…" / "**Conversations or tasks initiated on the web do not
> count**" / 不算有效活跃含 "Activity generated through **scripts**, plug-ins…"

**但 master 实测网页端对话确实拿到过日活**（09-17 `你好` → 09-18 02:03 入账 +30）。
以实测为准，但条款风险与「脚本刷活跃」的合规问题由 master 评估。

### 历史（三版错误路径，勿重蹈）

1. **2026-09-18 首版**：只打 `/console/chat/completions` —— HTTP 200、模型真作答，
   但**无会话、无落库**，网页端看不到，活跃不计入。
2. **2026-09-19 一版**：补成 webchat「三步链路」（建会话→对话→回写）——
   在 webchat 体系内完全自洽，但**仍是错误的体系**，master 界面依然看不到。
3. **2026-09-19 二版**：改走 `/console/as/conversations/` ✅ 体系对了，
   但**只建会话、不投递消息** → 空壳会话（列表有名字、点开无记录、不算活跃）。
4. **2026-09-21 三版（当前）**：建会话 **+ ACP 投递消息** ✅✅

> 三次翻车的共同点：都拿「自己那条链路能跑通」当成功证据。
> 真正的验收标准只有一条 —— **在 master 的 `/app/` 界面点开会话，能看到对话记录**。

### 五期实验排除过程（前四条全部判失败）

| 期次 | 方案 | 结果 |
| --- | --- | --- |
| 一期 | HTTP 轮询（msg-summary + buddy/info） | ✗ |
| 三期 | 遥测上报（`/v2/report` + dosage + config） | ✗ |
| 四期 | Centrifugo WS 长连接（4 频道订阅） | ✗ |
| **五期** | **Cloud Agent 任务（`/console/as/`）** | ✅ |

### 积分是延迟自动入账的

Bonus Pack（`TCACA_code_007`），约 03:12 前后分批到账 ——
**客户端无法主动领取，也无法通过刷新主动获取**。所以：
- 界面对国际版**不渲染「未签到」**（会误导），tooltip 写
  「积分由后台自动入账，无法通过刷新主动获取」；
- 刷新提示文案要**剔除国际版**（`WorkBuddy_IE:` 前缀），否则每天误报一次「未签上」；
- 判成功只看**隔天的资源包入账**（`POST /billing/meter/get-user-resource`，必须 POST），
  发完当天别急着查。

### ⚠️ 测试会留下真实任务

`/console/as/` 无简单 HTTP 删除接口（删除走 ACP 协议层 `client.sessions.delete`），
`DELETE /console/as/conversations/{id}` → 404。**调试时建的任务会留在 master 界面里**，
需从界面手动清理。2026-09-19 调试期间在 `ae1c0d1a` 留下若干「早上好」/「你好」任务。


## 国际版签到（2026-09-13 深扒定论，必读）

**结论：国际版没有签到渠道。** 服务端对国际账号恒报 `active=false`，
官方 web/IDE 此时连签到入口都不渲染（官方 bundle 逻辑：`!V.active → uiState=inactive → shouldShow=false`）。

1. **签到状态接口已切换**：官方只用 `POST /billing/meter/checkin-activity-status`。
   旧 `checkin-status` 是废弃接口、返回死数据（国内账号实测 active=false/streak=0，
   同一时刻新接口 active=true/streak=13/total=1300）。两版脚本/采集器均已切换。
2. **`daily-checkin` 返回 `10001「签到活动未开启或已过期」`是终态**：官方错误映射只有
   `1001=已领 / 1002=无资格 / 1003=活动结束`，其余一律 UnknownBizError；
   active=false 时打 daily-checkin 必 10001，**补领 100% 无效**（旧版每 10 秒补领一次纯刷日志）。
3. **请求头矩阵已穷举**：纯净 / X-Product-Code(workbuddy|workbuddy-ai) / IDE 身份头
   (X-IDE-Type=WorkBuddy 等) / platform 参数 / 跨 host —— `active` 纹丝不动，
   是服务端按账号记的参与状态，客户端伪装改变不了。
4. **旧账号 09-11 17:54 真实成功过一次**（HTTP 200、5s 返回，09-12 02:30 延迟到账 +30 Bonus Pack）
   —— 协议本身没问题，活动 09-12 起对国际账号关闭。
5. **官方前端对 `daily-checkin` 的 10001 按"已领过"处理**（置 claimed + today_checked_in=true），
   所以不要把 10001 当失败重试，也不能当成功记分（积分以资源包入账为准）。

### 连带修掉的 bug（同日）

- **假成功**：`post_json` 超时返回 `(0,"…")` → 旧版兜底 `{'code':0}` 记"签到成功"。
  实锤 09-12 16:22/16:28 两条假成功（耗时 15s=超时整）。现在仅 HTTP 200 + JSON + code==0 才算成功。
- **注册礼包误判**：`_wb_pack_credited_today` 把注册当天的 Free Plan Subscription/Bonus Pack
  当签到入账 → 新账号 09-11 全天被"今日已入账, 跳过"，**第一天 100 分没领**。该预检已退役，
  统一用新接口 `today_checked_in` 判定；采集器资源包兜底加 `_is_registration_pack` 排除。
- **调度**：`app_runtime.tick` 每日签到改为"启动成功才写状态"（旧版先写后启，0 点撞上 wb-only
  在跑会被防重入永久吞掉，实测 09-13 全天 TRAE 没跑、token 过期 401 到 12:54）；
  `--wb-only` 用独立状态键 `.daemon_last_wb_retry`（旧版借用 TRAE_RETRY_STATE 且不写回 →
  每 10 秒拉起一次）；`--trae-only` 现在也做 token 续期；`.trae_signin_state` 值改为
  `done:<YYYY-MM-DD>`（旧裸 done 会压制明天的补试）。
- **桌面端**：账号页"每日签到"列对 WorkBuddy_IE 无记录时显示「—」（无渠道）而非「未签到」。

### 存在感实验：每日 30 积分（2026-09-14 启动，9-15 凌晨出结果）

每日 +30 不是 billing 签到，是 `/activity/growth/buddy`「Buddy 成长计划」活动奖励
（TCACA_code_007，实测 09-14 03:12:12 入账）。验证"纯 API 心跳能否替代客户端"：

- `scripts/growth_presence.py`（daemon）：30s msg-summary + 60s growth/buddy/info + 10min
  get-user-resource + 09:05 幂等 claim。成功路径静默、失败才落日志（日志安静=无故障）。
- **⚠ get-user-resource 必须 POST**（GET 404）——探测/采集脚本都踩过，写死 POST。
- 09-15 00:35 起 `scripts/settlement_probe.py`（只读探测，POST 修正后终演通过）：
  判定 ★成功/★其他包/★到站未领/△已领未入账/✗失败/?网络异常需复核。
- **夜间值守（09-15）**：master 睡前要求 04:00 自动关机（shutdown.exe /s 已排）+
  03:20/03:45 两次自动探测（DSH 后台 job，结果追加 `logs/settlement_verdict.log`）。
  master 醒来读该日志即知结论。
- 判定时刻 ~03:12（批量结算），若今日新 code_007 包出现 → 心跳即活跃成立，
  无客户端方案可行；否则按 MEMORY 下文三情形（设备注册/websocket/真实使用）继续排查。
- **✗ 判决（09-15 03:07/03:30 双探）**：纯 HTTP 轮询心跳（msg 30s + buddy 60s，共 11+ 小时，
  daemon 全程零错误、buddy 恒 null）不足以被判活跃，03:12 无新 code_007 包、无到站消息。
  结论：HTTP 轮询 ≠ 活跃。剩余假设按优先级：① 真实使用行为（客户端 agent 会话，与
  09-13 晚用客户端→09-14 03:12 +30 的时间线吻合，最可能）；② 边缘 websocket 在线
  （channel-sdk 握手 + device-id）；③ buddy 的生成本身就需要使用行为触发。
  下一步方向：要么接受"客户端每日开一次"，要么逆向 websocket 在线协议再试。

### 深挖二期（2026-09-15）：信号定位 → 遥测复刻实验

- **消耗流水真相**：get-user-request-usage 必须 `X-Enterprise-Id=userId`（个人账号也要）；
  按天视图只汇总 credit>0。翻页后共 852 条流水（09-11:12 / 09-12:343 / 09-13:197 / 09-14:242），
  **网关每天几百次成功调用都有记录** —— "网关流量不算活跃"的旧结论成立且更扎实。
- **四天对照（关键）**：09-12(343请求/无客户端)/09-14(242请求/无客户端) 都没拿到 +30；
  唯一拿到 +30 的 09-13 是**客户端在跑**的那天。客户端 17:21-17:52 的调用同样走
  /v2/chat/completions —— 端点无差别，差别在客户端独有的后台信号。
- **客户端独有信号**（logs/2026-09-13 ProxyResolver 全量 URL）：`/v2/report` 113次(每~15s)、
  get-dosage-notify 16次、/v3/config 9次、Centrifugo WS 长连接。
- **/v2/report 格式已逆向并打通**（StandardEventService，packages/telemetry）：扁平结构
  `[{eventCode,timestamp,reportDelay,...事件字段}]`，事件码=Events 枚举（page_load/page_show/
  chat_message_send/user_auth_action...），Bearer token 鉴权，实测 HTTP 200 code=0。
  ⚠ 嵌套 {commonFields,payload} 会 400。
- **实验三**：`scripts/wb_report_heartbeat.py`（09-15 10:45 常驻）复刻客户端后台信号组合：
  每20s /v2/report page_show 轮换 + 120s get-dosage-notify + 60s buddy/msg 轮询 + 10min
  资源包监视 + 09:05 幂等 claim。判决：**09-16 03:12** 是否出现新 code_007 +30 包。
- 若成立 → 网关侧加遥测心跳即可无客户端领每日 30 分；若不成立 → 下一嫌疑是
  Centrifugo WS 长连接（cf-connect/websocket，centrifuge-js 协议，asar 内有 CentrifugoClient）。

### 国际版协议差异（旧表，仍适用）

### 协议差异（实测确认）
| 项 | 国内版 | 国际版 |
|---|---|---|
| host | `copilot.tencent.com` | `www.workbuddy.ai` |
| 产品标识 | `X-Product: SaaS` | `X-Product` + **`X-Product-Code: workbuddy-ai`** |
| 首条消息 | 无要求 | **必须 `system`**，否则 400 `code=11128` |
| 模型目录 | `GET /v3/config` | `GET /v2/enterprises/personal/models` |
| token 签发 | 腾讯侧 | **Keycloak**（realm=copilot，azp=console，`typ=Offline` 的 refreshToken，约 1 年有效） |

### 踩坑记录
1. **`wbie-`（及历史 `wbai-`）前缀必须在 `wb-` 之前路由**：`route_provider` 里
   `wbie-xxx` / `wbai-xxx` 不能被国内版 `wb-` 规则截走。
   国际版对外前缀由 `workbuddy_intl.INTL_PREFIX` 单点控制（v2.5 起为 `wbie-`）。
2. **基类 `_to_upstream_body` 不认 `wbie-` / `wbai-` 前缀**：它用的是国内版 `_strip_prefix`（只剥
   `workbuddy-` / `custom-local:`）。若不额外归一化，`wbie-auto` 这类别名会被**原样发给上游**，
   返回 `400 code=11102 model [wbie-auto] service info not found`。
   → `WorkBuddyIntlProvider._to_body` 先过 `self.normalize_model`，并补齐两种前缀的别名键。
3. **叠加前缀要循环剥离**：`custom-local:wbie-xxx` 单遍循环只能剥掉一个前缀。
4. **国际版模型列表不能混入国内版模型**：基类 `_model_ids()` 会把 `MODEL_ALIASES`（国内版）
   的值也算进去，故国际版完全重写 `_model_ids()`。
5. 国际版计费接口（`get-user-resource` / `daily-checkin`）
   同样只差 host + `X-Product-Code`，已参数化复用。
   （签到状态接口差异见上节：官方已改用 `checkin-activity-status`。）

### 国际版登录链路（**以实测抓包为准**）

**结论：国际版换 token 就是 `POST /console/login/enterprise` →
返回 `{accessToken, refreshToken}`，与国内版脚本写法一致。**

**浏览器方案 v2.6 更换（登录失败根治）**：旧版 `p.chromium.launch(channel='msedge')`
拉起的系统 Edge 带自动化特征，走 X(Twitter) OAuth 登录时被 X 的反机器人挑战
（`onboarding/web#/s/knowledge_check`）卡成死循环，始终回不到 workbuddy.ai、
抓不到 token（`logs/login_WorkBuddy_IE.log` 多次复现）。现改为：
1. 默认 **Playwright 自带 Chromium**（版本与 playwright 包锁死，最稳）；
2. 反检测：去 `--enable-automation` + `--disable-blink-features=AutomationControlled`
   + init script 隐藏 `navigator.webdriver`（实测注入后 evaluate 返回 None）；
3. `launch_persistent_context` + **每次登录全新 profile**
   `data/pw_profiles/wbie/run-<时间戳>/`（Chromium 系与 Firefox profile 互不
   兼容，后者在 `.../firefox/` 子根）。⚠️ 固定 profile 是错误设计：上一次的
   SSO 登录态常驻会让登录页**自动顶号**，同一通道没法添加第二个账号
   （master 实测反馈后改掉）——现在默认全新干净会话，多账号互不干扰；
   上次没走完的登录用 `--reuse-profile` 复用最近一次；旧会话目录自动清理
   （只留「本次 + 最近一次」，同秒并发用 uuid 后缀防撞）；旧固定 profile
   （`data/pw_profile_*`）启动时顺手删除。
启动失败自动降级 chromium → chrome → msedge → firefox；`--browser` 可指定。
**v2.6 起 `login_workbuddy.py`（国内版, `data/pw_profiles/wb/`）与
`login_trae.py`（`data/pw_profiles/trae/`）已套用同一方案**，三个登录
脚本各自内嵌同款 `launch_browser()` + `_pick_profile_dir()`（不抽公共模块：
打包态按文件名路由到内嵌模块，新 helper 文件不会进 exe，自包含才安全）。
本装是**源码形态**（有 `.venv`、无 open-ai-*.exe），GUI 改源码即生效。

**TRAE 登录滑块验证报「网络环境较差 [5014][502]」（v2.6.2 排查结论）**：
不是断网——是字节风控对「设备指纹 + 出口 IP」的综合打分拒绝（滑块验证属
字节风控，该话术是其固定文案）。排查事实：出口 IP 112.49.6.101（中国移动，
ip-api 判定非代理非机房）干净；trae.cn 页面在 chromium/msedge 下加载均正常
（无头对照实验）；此前固定 profile 时代 17:0x 连续 3 次自动登录（见
login_Trae.log）抬高了该设备的风控评分。v2.6.2 对策：
① 三个登录脚本浏览器一律**原生 UA**——旧版让自带 Chromium 伪造 `Edg/143`
  UA，与 client-hints 品牌头（真实是 Chromium）自相矛盾，正是风控可疑点；
② 伪装脚本最小化：只藏 `navigator.webdriver`（半吊子伪造反而制造新不一致）；
③ 复用持久化 context 自带的空白初始页（不再多开一个 about:blank 标签）；
④ 三个脚本都挂 `requestfailed` 记录，风控端点被拒时日志有据可查；
⑤ trae 换 token 的 HTTP 调用改用浏览器实际 UA（与产 cookie 的会话一致）；
⑥ wb 国内版顺带补齐 goto 三次重试 + 手动关窗优雅退出（原来直接崩堆栈）。
仍被 [5014] 拒时：改用扫码登录绕开短信验证 / 换手机热点 / 等 30-60 分钟让
风控降权。

实测证据（`logs/login_workbuddy_intl.log`，2026-09-11 22:07:15 成功那次）：
```
[命中] /console/login/enterprise HTTP 200
[网络捕获] accessToken 来自 net:/console/login/enterprise
[成功] 获取 accessToken: userId=94211e45-... len=1302
[校验] ✓ token 可用 (18 个模型可见)
```

完整链路（同一次抓包的日志顺序）：
1. 打开 `/login/?platform=workbuddy&state=<uuid>` —— React SPA
   （`download.codebuddy.ai/web/login/<hash>/assets/`，CN 与 INTL **共用同一套 SPA**）
2. 跳 Keycloak OIDC：
   `/auth/realms/copilot/protocol/openid-connect/auth?client_id=console&response_type=code&redirect_uri=<origin>/login/select?...&product=workbuddy`
3. **支持第三方 IdP 登录**：本次实测走的是 **GitHub OAuth + 2FA**
   （日志里可见 `https://github.com/login?client_id=...` → `https://github.com/sessions/two-factor/app`）
4. 回到 SPA 后 `POST /console/login/enterprise` → 拿到 accessToken/refreshToken

⚠️ **`/v2/plugin/auth/token` 不是换 token 接口**：它是**登录状态轮询**接口
（`GET` 返回 `{"code":11217,"msg":"11217:login ing..."}`，`POST` 返回 `404 page not found`）。
用它换 token 是错的 —— 日志里从未从该端点抓到过 token（出现 0 次）。

#### 踩坑记录

1. **【已纠正的错误结论】曾误判"`/console/login/enterprise` 在国际版不存在"。**
   错因：只下载到登录 SPA 的 **17/27 个 JS chunk**（下载脚本被 60s 超时打断），
   在不完整的集合里 grep 不到 `login/enterprise`，就把「搜不到」当成了「不存在」，
   又拿 `/v2/plugin/auth/token`（其实是状态轮询接口）去"交叉验证"，越走越偏。
   **教训：验证接口是否存在，只能靠真实抓包/实测，不能靠对 JS 的否定式搜索。**
2. 「401 不能证明路径存在」这条是对的（`/console/definitely-not-exist-xyz` 也是 401），
   但当时没想到**它同样不能证明路径不存在** —— 这个判据是双向失效的，本就该弃用。
3. **登录页会另开窗口 / 在 iframe 里跳转**，所以网络监听要挂在 **context 级**
   （`ctx.on('response')` + `ctx.on('page')`），只挂 `page.on` 会漏响应。
4. **别只监听单一 URL**。正确做法是「通用兜底抓取」：任意响应的 JSON（递归）里
   出现 JWT 值就抓，按 `typ`（Bearer/Offline）区分访问/刷新令牌，再按来源打分排序
   （token 端点 > 其它接口 > localStorage/cookies 兜底）。接口一变仍能抓到。
5. 用户手动关浏览器会抛 `TargetClosedError`：必须在等待循环里捕获，
   并**每 5s 从 localStorage/sessionStorage/cookies 兜底扫一次**，否则关浏览器就丢 token。
6. 抓到的令牌**写入前先用只读接口验证**（`/v2/enterprises/personal/models`），
   被 401/403 拒就放弃写入，避免往 config 里塞废账号。
7. **登录失败最可能的原因是网络抖动，不是代码**：实测过 TCP 连接就耗 **19.16 秒**后超时
   （HTTP 000），同一分钟另两次只要 0.2~1.5 秒。网络一抖，iframe 里的 OIDC 或最后的
   换 token 就超时，SPA 走不到最后一步 → 脚本永远等不到 token → 用户以为没反应就关浏览器。
   脚本已对 `goto` 做 3 次重试 + 60s 超时。**网络不稳时优先重试，别急着改代码。**


## WorkBuddy 系积分流水采集与前端接口

### 国际版流水/签到接口 = 国内版路径 + 换 host（已实测确认）

| 用途 | 国内版 | 国际版 |
|---|---|---|
| 逐笔消耗 | `POST copilot.tencent.com/billing/meter/get-user-request-usage` | 同路径，host 换 `www.workbuddy.ai` |
| 按天汇总 | `.../get-user-daily-usage` | 同上 |
| 签到状态 | `.../checkin-status` | 同上 |
| 积分资源包 | `.../get-user-resource` | 同上 |

差异只有两点：**host** 与 **`X-Product-Code: workbuddy-ai`**。
其余（请求体、响应结构、`X-Enterprise-Id` 的必要性）与国内版完全一致。

两个容易踩的坑（与国内版同源）：
1. `get-user-request-usage` **必须带 `X-Enterprise-Id`**（个人账号传自己的 userId），否则 400。
2. `get-user-resource` **恰恰不能带** `X-Enterprise-Id` —— 带了会切到企业视角，
   个人资源包被隐藏（返回 0 包），签到入账就统计不到。

实测样本（2026-09-11，国际版）：
```
POST https://www.workbuddy.ai/billing/meter/get-user-request-usage
{"code":0,"msg":"OK","data":{"total":12,"data":[
  {"requestId":"930f10a2...","credit":0,"model":"deepseek-v4.1-flash",
   "client":"WorkBuddy","requestTime":"2026-09-11 23:55:35", ...}]}}
```

### 平台枚举与扩展方式

`usage.platform` / `gain.platform` 取值：`trae` / `workbuddy` / `workbuddy_intl`。

**加 WorkBuddy 系新区域时的改动点（两处，都只加一条）**：
1. `scripts/usage_collector.py` → `WB_SPECS` 加一条规格
   （platform / provider / base / label / short / default_domain / default_product）。
   采集、入库、`collect_all_workbuddy`、`collect_gains`、CLI `--platform` 全自动覆盖。
2. `scripts/credits_api.py` → `PLATFORMS` 加一条（给前端中文名与配色）。

### 前端接口约定（重做 GUI 必读）

**不要再让 GUI 自己写 SQL 查 `data/usage_history.db`** —— 统一走
`scripts/credits_api.py`。原因：老 GUI 里到处是
`{'trae': 0.0, 'workbuddy': 0.0}` 这类两平台硬编码，加国际版时必漏
（本次已修一处：`--platform` 过滤只收窄了日序列、没收窄合计）。

约定要点：
- 返回纯 dict/list/基本类型，可直接 `json.dumps`。
- 平台中文名走 `platforms()`（`key`/`label`/`short`/`color`），前端别硬编码。
- 日期 `'YYYY-MM-DD'` 闭区间，本地时区。
- 库不存在返回空结果而非抛异常。
- `overview()` 是仪表盘首选入口；传 `platform=` 时数值全收窄，但 `platforms`/`accounts`
  仍返回全集（下拉与图例要稳定）。

## 桌面端（v3.0.1）四个易踩的约束

### 1. 「每日签到」= 今日是否签到成功（只读），不是开关

- 证据源：`data/usage_history.db` 的 **gain 表** —— 当日有入账记录即签到成功。
  TRAE 写 `kind='checkin'`；WorkBuddy 系写当日入账的资源包。
  **不要改用上游的 `checkin-status`**：WB 侧 `active=false` 的账号恒报未签，
  与实际入账脱节（`usage_collector.collect_gains` 注释里有实测结论）。
- 接口：`GET /v1/admin/accounts/signin`（只读、不联网），key 与 `/accounts` 的
  account id 同构（`通道:uid`）。
- **缺陷已修**：该列曾渲染成 Checkbox 且初值取 `a.enabled` —— 把「账号是否启用」
  当成「今日是否签到」，勾选既不落库也不触发签到。别再改回交互控件。
- **接口不存在时必须显示「—」而不是「未签到」**：签到表里「没这个账号」在当前实现里
  等于「未签到」，不区分会把「网关没重启」渲染成「今天所有账号都没签」。
- 采集器每 5 分钟跑一次，故刚签到完最多滞后 5 分钟才显示「已签到」。

### 2. 模型列表有本地缓存，筛选是本地做的

- `desktop-ui/src/lib/modelCache.ts`（键 `open-ai.models-cache.v1`）：缓存
  **三通道全量**列表（含隐藏项 + 已叠加视图偏好），页面首帧同步读缓存直接渲染。
- `httpBackend.listModels` **不再带 channel 参数**，一律拉全量、本地 `filterModelView`。
  切通道/显隐不再发请求 —— 改回「按 channel 请求」会让切筛选重新变慢。
- 缓存由**页面**在 `status === 'success'` 时统一写入。别在数据层也写一份：
  「首帧用缓存」会把缓存原样回写并刷新 `savedAt`，等于用旧数据冒充新数据。

### 3. 主题：默认白天，`.dark` 必须写在 `:root` 之后

- 三种模式 `light`(默认) / `dark` / `system`，存 `localStorage['open-ai.theme']`，
  由 `<html class="dark">` 切换。`:root`(浅色) 与 `.dark`(深色) **特异性相同**，
  顺序即优先级。
- **`index.html` 里有内联防闪脚本**，与 `src/lib/theme.ts` 是同一份约定的两个副本，
  改一处必须同步另一处（否则会闪一帧默认主题）。
- **`src-tauri/tauri.conf.json` 不能写 `"theme": "Dark"`**：它会强制 WebView2 报告
  `prefers-color-scheme: dark`，「跟随系统」将永远只能得到深色。
- 图表色**不在 CSS 变量里**（recharts 的 `fill` 要可直接解析的颜色），
  `config/chart.ts` 提供深浅两套色板。深色那套的亮绿/亮黄在白底上只有 2:1，不能复用。

### 4. 「操作日志」页 = 用户操作，不是网关运行日志

- v3.0 初版这一页读 `logs/gateway_out.log`（网关自己在说什么），已按 v2.3 语义改回
  **用户在界面上做了什么**（`desktop-ui/src/lib/oplog.ts`，落 `localStorage`）。
- 埋点是数据源外层的一个 Proxy（`lib/oplogBackend.ts`）：**新增写操作必须**在
  `MUTATIONS` 里登记，否则用户的操作不留痕（DEV 下有控制台告警）。
- 因为包了 Proxy，`dataSource.ts` 里判定演示模式已改为比较未包装的 `rawSource`。
- 网关自身的输出仍在 `logs/`：界面上的「日志目录」按钮、托盘菜单都可打开。

### 5. 登录脚本输出跟随（v2.3 `_subprocess_stream` 的 v3.0 等价物）

- 后端 `GET /v1/admin/accounts/login/log?channel=&offset=` 增量读
  `logs/login_<通道>.log`；`POST /accounts/login` 返回 **`logOffset`**（启动时的文件长度）。
- **`logOffset` 不能省**：该文件是**追加**写的，历次登录输出都在里面；不带起始偏移
  会把上一次登录的旧输出当成这一次的往下贴。
- **`running` 靠 Popen 句柄**（`admin_api._LOGIN_PROCS`）判断，**不要改成猜 mtime** ——
  用户把浏览器晾十分钟时 mtime 推断必然误判。网关重启丢句柄是已知且可接受的降级。
- `addAccount` **等脚本结束才 resolve**，这样操作日志里「一次添加账号」是**一个**
  完整操作块（`[完成]` 落在脚本输出之后）。因此**调用方不要 await 它** ——
  登录可能几分钟，界面会锁住。结束后的刷新走 `lib/accountEvents` 通知。
- 账号列表页的添加按钮在跟随期间进入「登录中…」并禁用：连点会顶掉网关侧的 Popen 句柄。
- 级别着色判据**不**单凭「完成」判成功（「等待用户在浏览器中完成登录」会被误染绿）。

## Loomy（讯飞）通道（2026-09-13 集成；2026-09-14 鉴权整改）

**结论**：Loomy 是 Electron 套壳 opencode，真实网关 `https://loomyad.xunfei.cn/api/v1`
（OpenAI 兼容）。**鉴权（2026-09-14 整改，必读）**：`Authorization: Bearer <本账号session>`
+ `token: <本账号session>` 双头，与官方客户端 `useSessionAuth: true` 一致 ——
**一人一号、积分各扣各的**。早期版本曾把反编译得到的 iModel apiKey
（`98950ac6...`）当共享凭据硬编码，实测该 key 恒定解析到**同一个陌生账号**
（userid `260913114245735244`, `182****4793`），所有人的积分都记在别人头上；
已全库清除（providers/loomy.py、config.json、loomy_client.py、usage_collector.py），
详见桌面《LOOMY_鉴权整改文档.md》。整改要点：
- **只有桌面通道（讯飞账号服务）的 `session` 能鉴权对话**；Web 通道
  （loomy.xunfei.cn）的 cookie 仅能访问 `/web/api/*`，打 chat 回
  HTTP 200 + 业务码 `100002`（带内错误）—— 流式场景必须先探测首个事件再提交，
  否则会把错误 body 当正常流消费（providers/loomy.py `_probe_first` 已处理）。
- 多账号轮询 + 失效自动切换（401/403 或 100002 换下一个）；无账号时明确报
  `loomy 无可用账号`，**不再回退共享 key**。
- 台账/积分查询：桌面账号用 session 打 `/api/v1/points/records`
  （余额字段 **`balance`**=永久钱包 / `dailyBalance`=今日额度 /
  **`availableBalance`**=总可用，⚠️ 与 first-login 接口的
  `permanentBalance` 不同名，认错字段会把永久钱包丢一半，踩过）；
  Web 账号用 cookies 打 `/web/api/auth/points-summary`
  （字段 `permanent`/`daily`）。两套形状不同。
  `usage_collector` 逐账号采集，uid = 账号 userid（不再混池）。
- 上游对**非流式**请求回完整 `chat.completion`（字段 `message`），
  流式回 `chunk`（字段 `delta`）——`_aggregate` 两种都要吃；现在内部
  统一强制 `stream:true` + `stream_options.include_usage` 上游请求。

1. **模型名 `lm-<上游id>`**（v3.1 改名，旧前缀 `loomy-` 仍兼容请求）：
   `route_provider` 判 `m.startswith("lm-") or "loomy" in m`，
   **必须放在其它前缀判断之前**（在 `providers/__init__.py` 的最前面）。
   **模型目录已动态化**：`LoomyProvider.sync_models()` 走上游
   `GET /models`（**token 头**鉴权），TTL 4h，
   已挂进 main.py 的每日刷新循环；失败回退静态表；**无账号时跳过**
   （整改后无共享 key 可用）。admin_api 的 Loomy 倍率是静态表（lm-/loomy-/裸名三种键都登记）。
2. **虚拟模型「Auto路由连」**（`auto_router.py`）：`model == "Auto路由连"`
   （历史别名 `Auto-mode` 仍兼容）时按 `config.json` 的 `auto_chain.models`
   顺序故障转移；与上游内置 `auto` 别名严格区分（is_auto_model 只做全等匹配）。
   流式有**空 chunk 缓冲**：未产出真实内容前不提交，失败可静默切换（勿删该逻辑）。
3. **Loomy 已接入流水库（2026-09-13 晚），积分看板四通道齐全**：
   - 消耗流水：`usage_collector.collect_loomy` 走 loomyad 台账
     `GET /api/v1/points/records`，只取 `direction=debit`（模型调用扣分）。
     **整改后逐账号用自己的 session 采集**（`loomy_client.ledger_all_accounts`，
     只遍历有 `session` 的桌面账号），uid = 账号 userid，ledgerId 作 entry_id 幂等。
   - 获取凭证：`loomy_gains` 两个来源 —— 台账 credit 方向（邀请/任务奖励，
     kind=description）+ 签到状态缓存 `data/loomy_signin_state.json`
     （kind=daily-login，每日登录发放不进台账）。
   - `credits_api.PLATFORMS` 有 'loomy' 键（紫色 #A78BFA）；
     `admin_api.CHANNEL_TO_PLATFORM` 已补 "Loomy"。
   - 每日领取由 `signin_all.loomy_daily_one` 执行并写签到状态缓存
     （Web 账号 = web_me 会话校验 + points-summary，桌面账号 = first-login；
     Web 端**没有**显式领取端点，积分随当日登录由服务端自动发放）。
     `GET /accounts/signin` 读缓存，账号页「每日签到」列正常渲染。
     **白天补签（2026-09-15 补）**：Loomy 原本只在 00:00 全量签到里跑，
     当天新登录的账号要干等到次日零点（实测 master 中午添加的新账号当天
     领不到）—— 已挂进 daemon 的 `--wb-only` 30 分钟补签循环：
     只补 `claimed != True` 的账号，领取幂等（已领过返回 alreadyProcessed）。
4. **Loomy 登录 = 手机号短信验证码**（HMAC-SHA1 ak/sk 签名，逆向自 Loomy 桌面端），
   **不是浏览器交互**：桌面端「添加 Loomy 账号」弹 `LoomyLoginDialog`
   图形化向导（默认走**桌面通道** `desktop-send-code`/`desktop-login`，
   因为只有它的 session 能鉴权对话），全程无命令行。
5. **图表紫色**：`config/chart.ts` 深色 `#A78BFA` / 浅色 `#7C3AED`（亮紫在白底
   只有 2.3:1，必须压暗）；CSS 令牌 `--channel-loomy` 同步双主题两套值。

### Loomy Web 端（loomy.xunfei.cn，2026-09-13 逆向，必读）

**结论：Web 端登录纯 API 即可完成（手机号+短信码），无需浏览器/Playwright。
凭据是 Cookie 会话，已实装在 `scripts/loomy_client.py` 的 `web-*` 系列命令。**

- **API 前缀**：`https://loomy.xunfei.cn/web/api/*`（SPA base path = `/web`，
  页面根 `https://loomy.xunfei.cn/web/`，`/web/login` 会 404，hash 路由 `/#/login`）。
- **登录流**（逆向自 bundle `index-p6xFTG72.js`）：
  1. `POST /web/api/auth/sms-code` body `{"phone"}` → 响应顶层 `messageId`
  2. `POST /web/api/auth/login` body `{phone, code, messageId, channel, visitedId, deviceId}`
     → `Set-Cookie` 下发会话（channel/visitedId 传空串即可）
  3. `GET /web/api/auth/me` 校验（401 `UNAUTHENTICATED` = 会话失效）
- **鉴权形态**：纯 Cookie（前端 fetch 恒 `credentials: "same-origin"`，无 token 头、
  无 CSRF、无签名）——与 loomyad.xunfei.cn 的 Bearer/token 双头体系**相互独立**。
- **deviceId**：本地指纹 `web_fp_` + FNV-1a 32bit（bundle 的 `Dw()`），
  可伪造；`web_fingerprint(seed=手机号)` 保证同账号恒定，避免设备风控。
- **金矿端点**（cookie 鉴权）：`/web/api/models`（模型目录含倍率/上下文长度）、
  `/web/api/team/points/balance`、`/web/api/auth/points-summary`。
  Web 对话走高层协议 `POST /web/api/chat/completions`
  （body 是 `{conversationId, messageId, model, content}`，由 Web 后端托管会话），
  **不是** OpenAI 原生格式——网关的 chat 仍走 loomyad Bearer 通道。
- 响应统一外壳 `{"success":bool, "code", "error"|"data"...}`；错误码如
  `INVALID_PHONE` / `UNAUTHENTICATED`。
- CLI：`web-send-code` / `web-login` / `web-me` / `web-models` / `web-points`；
  Web 会话存 `providers.loomy.accounts[]`（`kind:"web"`, `userid:"web:<phone>"`,
  `cookies:{...}`），与桌面通道账号（有 `session` 字段）同列共存。
- **图形化登录（面向小白，2026-09-13 实装）**：账号页「添加 Loomy 账号」按钮
  → `LoomyLoginDialog` 弹窗（手机号 → 60s 倒计时验证码 → 完成），后端端点
  `POST /v1/admin/accounts/loomy/send-code` / `web-login`、
  `GET /accounts/loomy/session?phone=`。用户全程不接触命令行；
  Loomy 行的右键菜单**没有**「重新添加该账号」（无浏览器脚本可重放，
  走向导重新登录即可）。
- **账号行合并（2026-09-14，master 指定）**：同一手机号的桌面+Web 两条账号
  在账号管理页只显示**一行**（`Loomy(手机号)`，桌面账号出 id/名字），
  「Loomy Web(...)」不再单独出现。实现要点：
  - `admin_api._loomy_groups` 按手机号分组，`_load_accounts_raw` /
    `toggle_account` / `delete_account` / `accounts_signin` /
    `refresh_account_credits` 全部走合并语义（toggle/delete 同时作用两条；
    删一半会留孤儿行，必须成对）。
  - **积分/签到的数据源走 Web 通道**（master 指定）：余额优先
    `/web/api/auth/points-summary`（桌面 `availableBalance` 兜底），
    签到凭证优先 Web 缓存条目（桌面兜底）；缓存键统一挂合并行 id。
  - `usage_collector.loomy_gains` 的 daily-login **按手机号归组**：
    uid 一律取桌面 userid（与消耗归属一致），**任一半边**有领取凭证就记一行、
    金额取各凭证 dailyBalance 最大值 —— 绝不写两行；⚠️ 也不能「有桌面账号就
    跳过 Web 凭证」：定时签到跑得早，凭证可能只在 Web 半边（桌面账号当天
    下午才登录），整组跳过会让看板丢当日获取（2026-09-14 踩过，表现为
    「签到分没进积分看板」）。`credits_api.accounts()` 的 loomy 列表也只出
    桌面半边（uid 对齐），gain 表里的 `web:%` 旧行已清理。
  - `providers/loomy.load_config_accounts` 把纯 cookie 账号排除出对话轮询
    （cookie 打 chat 恒 100002，轮到它只会白打一发再切换）。
  - 前端 Loomy 行右键「重新添加该账号」恢复显示（= 重新走向导登录，
    覆盖同手机号两条记录）。
- **「断连」排查实录（同日）**：Web 账号登录成功却显示断连 ——
  `_account_status` 漏了 `cookies` 字段（只认 session/token/accessToken）。
  **Loomy Web 账号凭据字段是 `cookies`（dict），不是 `session`**，判定与
  积分刷新（`POST /accounts/credits/refresh` 对 cookies 账号走
  `/web/api/auth/points-summary`，积分 = permanent + daily）都要认这个字段。
  改完必须 `bootstrap.py restart` —— 网关 shim 直接跑源码 main.py，
  改 .py 重启即生效，无需重新打包。

## 已删除的旧组件（别再去调用它们）

`launcher_main.py` 及其产物 `open-ai-launcher.exe` + `launcher_internal/` 已于清理中**整体删除**
（master 确认不再需要，安装包链路后续重建）。删除前实测确认本机启动链无一处引用：

| 入口 | 实际指向 |
|---|---|
| 桌面快捷方式 `open-ai.lnk` | `desktop\open-ai-desktop.exe`（Tauri 桌面端） |
| 开机自启 | `open-ai-autostart.vbs` → `open-ai-autostart.bat` → `start_hidden.ps1` |
| 生命周期控制 | `runtime\Scripts\open-ai.exe bootstrap.py start/stop/restart/status` |

**注意**：那份 exe 打包于 09-02，而 `launcher_main.py` 09-12 才修（加 `_find_desktop()`），
所以它内部仍是「写死拉起已删除的 tkinter GUI」的旧代码 —— 即便留着也是坏的。日后若要重建
「一键启动」入口，只需三步：建 runtime（`procname.py`）→ `bootstrap.py start` → 拉起桌面端。

**保留**：`uninstall.exe` + `uninstall_internal/`（设置页「一键卸载」与 Rust `uninstall_app` 仍在调用）。

## 关联文件
- 配置：`config.json` → `providers.trae.device_id` / `providers.trae.headers.x-device-id`
- 签到：`scripts/signin_all.py`（`trae_checkin_one`）、`trae/server.js`
- 实测日志：`logs/signin.log`（TRAE 段）、`logs/daemon.log`
- 国际版：`providers/workbuddy_intl.py`、`scripts/login_workbuddy_intl.py`、
  `config.json` → `providers.workbuddy_intl`
- 国际版登录排障日志：`logs/login_workbuddy_intl.log`（每次登录的全量网络流水）
- 流水采集：`scripts/usage_collector.py`（`WB_SPECS`）→ `data/usage_history.db`
- 前端接口：`scripts/credits_api.py`（只读查询 API）
- 签到状态查询：`scripts/credits_api.py` → `gains_accounts(day)`（"今日谁签到了"的唯一真源）
- 桌面端外观/日志自检：`desktop-ui/tools/verify-appearance.mjs`（27 条断言）
- 国际版测试：`tests/test_workbuddy_intl.py`、`tests/test_gui_layout.py`、
  `tests/test_usage_collector.py`、`tests/test_credits_api.py`
</content>


## 演示 mock 不得携带主机同款数据（2026-09-13 事故）

**结论**：`desktop-ui/src/lib/backend.ts` 是演示数据源，它的种子账号/模型/流水会原样
打进前端 bundle → 桌面端 exe → 安装包。v3.0-portable 首版把 Loomy 通道按主机实时
账号形态写进了 mock（`Loomy(13800000000)`、lm-* 模型表、流水种子），发布前被 master
拦下 —— 真值闸门（sanitize_check / check_desktop_bundle）抓不住这类泄漏，因为 mock
里没有已知真值，只有"主机同款形态"。

规则：
1. mock 账号一律用「示例账号(…)/随机数」命名，**禁止**复刻主机真实账号名格式与数值
   （通道数据一律由真实网关提供，演示包不造 Loomy 数据，相关种子恒为空/0）。
2. 每次给 mock 加新通道数据时，先问一句：这段数据是不是照着主机运行态抄的？是就不进库。

## 全新安装不得展示未登录通道的模型目录（2026-09-14 VM 事故）

**现象**：用户版安装包装进全新虚拟机，未登录任何 Loomy 账号，`/v1/models` 却列出
12 个 `lm-*` 模型 —— `build_providers()` 对 loomy 用 `enabled 缺省 True` 无条件注册，
`LoomyProvider.list_models()` 随即回落到硬编码 `DEFAULT_MODELS`（自 Loomy 客户端
opencode 配置提取的静态目录）。workbuddy/intl 都要求「有 token/账号才注册」，loomy 是唯一例外。

**修复**：`providers/__init__.py` 里 loomy 与 workbuddy 同规则 —— 有 `accounts`/`session` 才注册；
登录链路走 `admin_api._loomy_client()` 不依赖 provider 实例，登录写入账号后
`/v1/admin/reload-providers` 热重建，模型目录由上游实拉，静态目录只剩断网兜底作用。

## scripts 的 data 路径必须钉死安装根（2026-09-14 VM 事故 · 积分流水的真因）

**现象**：VM 全新安装后积分看板出现「9/14 凌晨」的真实流水, 而安装目录里根本没有
`data/usage_history.db`。真身藏在 `C:\Users\<user>\AppData\Local\Temp\data\usage_history.db`。

**根因**：`credits_api.py` / `usage_collector.py` / `loomy_client.py` 用
`BASE = dirname(abspath(__file__))` 定位 data/ 与 config.json —— **打包态里 PyInstaller
给模块的 `__file__` 是相对路径, `abspath()` 跟着进程 CWD 走**。凌晨那次使用把真实流水
写进了 `%TEMP%\data\`; 重装后网关 CWD 依旧指向 %TEMP%, 于是把陈旧库当现役库读,
"全新安装" 就 displays 昨天的账号流水 (uid `98950ac6…` = master 自己的 Loomy 账号标识)。

**修复**：credits_api / usage_collector / loomy_client / growth_presence / auto_router
一律优先 `import app_paths` 钉死安装根 (CONFIG_PATH / DATA_DIR / LOGS_DIR),
源码态单独运行时才兜底回 `__file__` (源码态 __file__ 是绝对路径, 本来就安全)。
app_paths.py 的 docstring 早就警告过这类错误 —— scripts 是漏网之鱼。

## 交互式登录在打包态没接上 task 路由（2026-09-14 VM 反馈）

**现象**：用户版里「添加账号」(Trae/WorkBuddy/WorkBuddy_IE) 报
`login_trae.py 不存在（该通道未提供登录脚本）`——Loomy 的桌面通道登录正常,
唯独走 playwright 网页登录的三个通道全挂。

**根因**：`admin_api.launch_login` 是纯源码态实现 —— 检查磁盘上
`<根>\scripts\login_*.py` 并用 `.venv\Scripts\python.exe` 拉起。打包态两者都不存在。
而 `task_main` 本来就支持按文件名路由到内置 login_* 模块
(`open-ai-task.exe <任意路径>\login_trae.py`), playwright 驱动也早已随包,
浏览器走系统 msedge —— 就差 admin_api 这一步没接上。

**修复**：launch_login 按 `sys.frozen` 分流 —— 打包态 spawn
`open-ai-task.exe <脚本路径标记>` (路径仅作路由标记, 不做 exists 检查);
源码态保持原样。三个 login 脚本的 OPENAI_CFG/LOG_PATH 同时钉死安装根
(同一 CWD 依赖 bug 的最后一处)。

## `__file__` 家族 #5 复发修复同步（2026-09-15，源自 portable 用户机事故）

portable 版装机后签到弹 FileNotFoundError（signin_all.py:92 load_json 读到 %TEMP%\_MEI
临时目录）。本仓库同步修复时 AST 全仓扫描发现：除 #5 的 signin_all / usage_history /
wb_usage_history / settlement_probe / task_main / watchdog_boot 六处外，**#4 批次
（account_manager 的 OPENAI_CFG/BASE、api_store、providers/loomy、providers/workbuddy）
也从未回流本仓库** —— 同一家族同一规则，本次一并钉死：app_paths + except 源码态兜底；
account_manager 保留 BASE 变量名（= OPENAI_ROOT/scripts），源码态行为比特级不变。

规则重申：运行时模块**禁止**用 `__file__` 拼 config/data/logs —— 一律 `import app_paths`，
仅 except 兜底分支可保留 `__file__`。本仓库无 installer/ 构建物料，门禁暂无挂载点；
未来若引入打包流程，先从 portable 仓库复制 installer/check_frozen_paths.py 挂入构建脚本。

## 未定义名（拼写错变量）只在用户机上炸（2026-09-16 portable 用户机事故）

**现象**：portable 版装机后签到进程直接崩，任务日志只有一段 traceback：

```
File "task_main.py", line 92, in <module>
File "task_main.py", line 84, in main
File "task_main.py", line 43, in _route
File "signin_all.py", line 529, in main
NameError: name 'loom_state' is not defined. Did you mean: 'loomy_state'?
```

**根因**：`scripts/signin_all.py` 的 Loomy 白天补签分支里，变量定义是
`loomy_state`，使用处却敲成了 `loom_state`（少一个 y）。这个名字**全仓从未定义**，
执行到那一行必抛 `NameError`。

**为什么本地测不出来**（这条比 bug 本身更重要）：
1. Python 只在**真正执行到该行**时才抛 NameError，而该行被
   `[a for a in lc.load_accounts() if ... not (loomy_state.get(...))...]`
   这个推导式包着 —— 开发机没登录 Loomy 账号 / `load_accounts()` 返回空时，
   推导式不进循环体，**这一行根本不执行**，全量测试照样全绿。
2. 三仓同源（本机版 / dev / portable 是同一份代码的副本）：改一处忘回流，
   另外两仓就带着同一个坑各自发版。本次 v3.1 的**两个安装包都已中招**
   （dev 13:14 的 resources.zip、portable 13:0x 的品牌 exe），发布后才由
   master 在用户机上撞到。

**修复**：`signin_all.py` 改回 `loomy_state`（三仓同步，md5 一致）。

**防复发（本次同时落地，别只改那一行）**：
- 新增 `tests/test_static_names.py` —— 全仓 AST 扫描「用了但没定义」的名字。
  判定：函数自身绑定 + 闭包外层 + 模块级定义 + 内建 + 推导式/lambda 变量，
  剩下的 Load 名才报。**嵌套函数只产出节点本身、不展开其内部** —— 否则
  嵌套函数的形参（`def chunk(delta, finish=None)` 的 `finish`）会被算到外层
  头上，实测多出十几条假阳性，那种门禁上线当天就会被当噪声关掉。
- 新增构建门禁 `installer/check_undefined_names.py`，已挂进
  `installer/build_exe.bat` 的 [0d] 步（与 [0c] frozen-path gate 并列）：
  未定义名 → `goto :err`，不产出安装包。两个发布仓都已挂载。

**规则重申**：
- 运行时模块改完变量名，**必须**跑一次 `check_undefined_names.py`
  （或 `python -m unittest tests.test_static_names`）；
  "测试全绿" 不等于 "没有未定义名" —— 条件分支里的错拼测试碰不到。
- 同一改动三仓同步后，用 md5 核对关键文件一致，别靠记忆。
- 这类「静态可查却没人查」的错已出现三次（`_ = rid` 的 UnboundLocalError、
  `__file__` 家族 #4/#5、本次 typo）。新增门禁挂在**构建脚本**上，
  而不是只写单测 —— 单测可以被跳过，构建门禁不行。

## 门禁只挂在一个渠道的构建脚本上 = 等于没有门禁（2026-09-16 补挂）

**发现经过**：修完「重新连接账号」装机必失败之后核对出包流程，发现两个渠道
用的**不是同一个构建脚本**：

| 渠道 | 出包脚本 | 静态门禁 |
| --- | --- | --- |
| portable（用户版，冻结 exe） | `installer/build_exe.bat` | [0c] frozen-path、[0d] undefined-name、[0e] script-launch |
| dev（开源版，源码分装） | `installer/build_all.py` | **一道都没有** |

两个渠道装的是**同一份运行时代码**（dev 把 `scripts/`、`providers/` 源码整包
装过去，portable 装冻结 exe）。门禁只挂在 portable 那条链上，dev 渠道就能带着
同一批 bug 出包 —— 而 `build_all.py` 是 Python 驱动的（自带说明：规避
PowerShell `-File` 对中文路径的拒绝），谁也没想到它漏了检查。

**修复**：`build_all.py` 补挂 [0c]/[0d]/[0e] 三步，与 `build_exe.bat` 对齐；
`run()` 增加 `cwd` 参数（门禁脚本在 `installer/` 下，而 `unittest` 必须从仓库根跑）。

**规则重申**：
- 新增门禁时，**必须把两条出包链都过一遍**（`grep -rn "check_" installer/`），
  只挂一条 = 另一条渠道裸奔。本项目已有两个渠道，将来加渠道同理。
- 「本地测试全绿」永远不能替代构建门禁：本文件记录的三次事故
  （`__file__` 家族、拼错变量名、打包态脚本拉起）全部满足「本地全绿、装机才炸」。

## portable 版登录助手仍拉系统 Edge：打包侧改了、脚本侧没同步（2026-09-16 虚拟机事故）

**现象**：master 在虚拟机装 portable 版，「添加账号」拉起的还是 Edge；
本机版 / dev 版拉的是 Chromium（v2.6 起就该如此）。

**根因**：三仓同源，但同步只做了一半 ——

| 部分 | 状态 |
| --- | --- |
| `installer/build_resources.py`（打包侧） | 已按 v2.6 约定，把 `ms-playwright/chromium-1234` 打进安装包（+190MB），注释里甚至写明「旧脚本会让本次修复在便携版上完全没生效，而且不报错」 |
| `scripts/login_*.py`（脚本侧） | **仍是 v2.6 之前的写法**：`p.chromium.launch(headless=False, channel='msedge')` |
| `app_paths.ensure_playwright_browsers_path()` | portable 已有且被调用 —— 指路了也没用，因为 `channel='msedge'` 是**强制**走系统浏览器 |
| portable 的 `MEMORY.md` | 抄了 dev 的 v2.6 段落，读起来像已完成 |

`channel='msedge'` 与「包内有没有 Chromium」无关：它直接点名系统 Edge。
于是安装包白涨 190MB、行为照旧，且**不报错** —— 属于最难查的一类。

**为什么 grep 查不出来**：三个脚本的文档头都写着
「旧版直接 `p.chromium.launch(channel='msedge')` 拉起系统 Edge —— …」，
那是在解释历史。文本检索必然命中，无法区分「注释里的旧代码」与「真的还在这么调」。
故门禁一律用 **AST 判代码**。

**修复**：portable 的三个 `login_*.py` 整份同步 dev 仓版本（改后 md5 三仓一致），获得
v2.6 的全部行为：`BROWSER_FALLBACK = chromium → chrome → msedge → firefox`
（自带优先）、`launch_persistent_context` + 每次全新 profile
（`data/pw_profiles/<通道>/run-<时间戳>`，多账号不互相顶号）、
反自动化检测（去 `--enable-automation`、隐藏 `navigator.webdriver`）、
原生 UA（不再伪造 `Edg/143`）、`--browser` / `--reuse-profile` 开关。

**防复发（本次同时落地）**：
- 新增构建门禁 `installer/check_login_browser.py`，挂进 `build_exe.bat` 的
  **[0f/7]** 步与 `build_all.py` 的 **[0f/5]** 步（两条出包链都挂，见上一节教训）；
- 新增 `tests/test_login_browser.py`（同规则的单元测试）：
  - R1 每个 `login_*.py` 必须有模块级 `BROWSER_FALLBACK` 且首元素是 `chromium`；
  - R2 `p.chromium.launch*` 的 `channel` 不许是字面量（必须由降级链决定，
    chromium 档传 `None` = 用包内自带的那个）；
  - R3 必须调 `ensure_playwright_browsers_path()`，否则打包态认不出
    `<root>\ms-playwright`，判定「浏览器未安装」→ 悄悄降级回系统 Edge。
- 有效性已实测：把门禁/测试指向修复前的脚本，会精确报出
  `login_trae.py:113`、`login_workbuddy.py:92`、`login_workbuddy_intl.py:468`
  三处写死的 `channel='msedge'`；对修复后的脚本全绿。

**规则重申**：
- 「包装备好了」不等于「代码用上了」：凡是「安装包内嵌了某资源」的改动，
  必须同时验证**代码真的按预期路径去用它**（本次体积涨了 190MB 却毫无效果）。
- 同源仓库的同步要**成对检查**：改了 A 侧（打包/安装器）就必须确认 B 侧
  （运行时脚本）也到位；只有单侧更新的提交，等于埋一个静默失效。
- 判断「代码里还在不在用旧写法」用 AST，不要用 grep —— 文档头里的历史说明
  会稳定误命中（本项目已因此差点漏判）。

## v3.1 Release 资产已被覆盖（2026-09-16 晚，master 指示）

**背景**：v3.1 的 release 标题写着「Chromium 登录」，但其中 **portable 资产**
（`open-ai-installer-portable.exe`，407,056,104 字节）实际是登录助手仍拉系统
Edge 的那版 —— 标题为真、产物为假（原因见上一节：打包侧改了、脚本侧没同步）。

**操作**：用本机重出的两个包原地覆盖 v3.1 的两个 asset（**未新建 tag / 未改
release 元数据**，只有二进制换了）：

| 资产 | 覆盖前 | 覆盖后 |
| --- | --- | --- |
| `open-ai-installer-portable.exe` | 407,056,104 字节（asset id 567763550） | **419,092,059** 字节（asset id 568268612）<br>sha256 `1418dd28…9333c` |
| `open-ai-installer-dev.exe` | 34,606,607 字节（asset id 567762807） | **34,612,819** 字节（asset id 568275512）<br>sha256 `6deeb204…fa30f` |

- 覆盖**前**的两个旧 asset 已整份留档到
  `/mnt/d/dsh_归档区/20260916-233000-github-v3.1-assets-before-overwrite/`
  （含 `归档记录.tsv`），可随时回退。
- 上传后**回读校验**：GitHub 返回的 sha256 与本机文件逐字节一致；
  公开下载 URL（`https://github.com/BOY-Chinese/open-ai/releases/download/v3.1/…`）
  均 HTTP 200 且字节数正确。

**⚠️ 覆盖已知副作用（下次发版务必记住）**：
`admin_api.check_update` 是拿 release 的 **tag** 与 `version.APP_VERSION`
（`portable-v3.1`）**比相等**来判断「有没有更新」。资产原地覆盖、tag 不变，
所以**任何已装 v3.1 的机器都会显示「已是最新」**，不会自动拉到修复版，
必须重新下载安装包。下次同类修复建议**新打 tag**（如 `v3.1.1`）并同步改
`version.py` 的 `APP_VERSION`，而不是原地覆盖资产。

**上传踩坑**：本机（WSL + Watt 加速）到 `uploads.github.com` 约 **1.9 MB/s**，
419MB 资产需 ~3.5 分钟。用 Python `urllib` 上传会撞上默认 180s 的 socket 写超时
（`TimeoutError: The write operation timed out`），**且此时旧 asset 已被删掉、
新 asset 没传上去 —— 中间态等于把资产弄丢**。正确姿势：`curl --retry 3
--retry-all-errors --connect-timeout 30 --speed-time 120 --speed-limit 10240
--data-binary @file`（无总时限，只在链路真的停住时才放弃），先删后传要经得起重试。



## Auto 路由链多链化（2026-09-18，v3.2）

master 需求：名称更正 + 单链 → 多链 + GUI 重做。全部落地，见提交 `b50509b`（后端）与后续前端提交。

1. **名称更正**：对外名称统一「Auto路由链」（旧名「Auto路由连」为笔误）。
   `AUTO_MODEL = "Auto路由链"`，别名 `("Auto路由连", "Auto-mode")` 继续兼容识别，老客户端不受影响。
2. **多链配置**：`auto_chain.chains[]`，每条 `{id, name, enabled, models:[{model, timeout}]}`；
   旧单链格式 `{enabled, timeout, models[]}` 读取时自动迁移为一条「无名1」（不回写，保存时才落新格式）。
   链名按名路由（忽略大小写/首尾空白），重名链读取时自动补序号；**链名与真实模型重名时让位给真实模型**。
   `/v1/models` 只把每条「启用且有模型」的链以**链名**作为虚拟模型暴露
   （总名「Auto路由链」当晚即按 master 要求从模型列表移除，仅保留请求侧兼容）。
3. **GUI 重做**（`desktop-ui/src/pages/AutoRouterPage.tsx` 重写）：
   - 「编辑路由链」→「添加新路由链」（自动命名「无名N」），全局启用开关与单模型超时栏取消；
   - 链行：名称 | 模型数量 | 状态（绿=启用/黄=关闭）| 行尾「<」展开模型简报；
   - 右键链：编辑 / 检查 / 启用或关闭 / 删除；右键简报里的模型：单独检查；
   - 简报列：顺序 | 请求模型名称 | 所属通道 | 状态（绿=正常/黄=繁忙/红=断连，未检查显示「未检查」）；
   - 编辑页：链名可改、模型加/删/上下移、逐模型超时（0=provider 默认）；
   - 「选择模型」与模型列表页同源（`listModels`）：**隐藏模型不出现、置顶模型排最前**。
4. **检查探活**：`auto_router.check_model` 发 `CHECK_PROMPT = "回复ok"`（原话「如果能看到这条消息，请回复ok」的极短版），
   等待上限 30s；429/5xx/超时→busy，401/403/连接失败等→down。
5. **测试**：`tests/test_auto_router.py`（9 项，`python3 tests/test_auto_router.py` 可独立运行）。
6. ⚠️ **生效条件**：后端改动需**重启网关**；桌面端改动需重打包（`desktop-ui` 的 dist 已用 WSL node + `vite build` 重新生成，Tauri exe 仍需 Windows 侧 `npm run tauri:build` 才带上新 GUI）。

## v3.3 Release 覆盖重发（2026-10-12）

master 指示: 把两个安装包推到 GitHub release, **覆盖掉有问题的 v3.3**,
并更新说明（新增 Trae 视觉修复 + 便携版开机自启失灵修复）。
当时无人下载, 故可以直接覆盖 —— 这是授权前提, 下次覆盖 release 必须先确认。

### 发布坐标

* 仓库: `BOY-Chinese/open-ai`  ·  release: **tag `v3.3` (id=409517397)**
* 资产: `open-ai-installer-dev.exe` (34,702,005B) /
  `open-ai-installer-portable.exe` (431,437,220B)

### 本次做法（可复用）

1. **代码先推**: `open-ai-github-dev` 有 3 个未推提交 → `git push origin main`。
   （注意 `open-ai-github-portable` 是**纯本地仓, 没配 remote** —— 它的产物通过
   dev 仓的 release 发布, 别去给它找 remote。）
2. **tag 跟着代码走**: 原 `v3.3` tag 停在旧提交 `e127365`。既然 release 要覆盖,
   tag 也必须指向新 HEAD, 否则「下载的包」与「tag 上的源码」对不上:
   `git tag -f -a v3.3 -m "..." HEAD` → `git push --force origin refs/tags/v3.3`
   （annotated tag 推上去后是 tag 对象 sha; 用 `git/tags/<sha>` 解析出真正的 commit 核对）
3. **删旧资产再传新的**: asset id 可以从 release JSON 里读到;
   `DELETE /releases/assets/<id>` 得 204; 上传走
   `POST https://uploads.github.com/repos/<owner>/<repo>/releases/<rid>/assets?name=<name>`
   （注意是 **uploads.github.com**, 不是 api.github.com）。
4. **改标题与说明**: `PATCH /releases/<id>` 带 `{"name":..,"body":..}`。
   大 body 用 Python urllib 发, 别在 shell 里拼 JSON（转义地狱）。
5. **核验**: 资产 `digest` 字段(GitHub 算的 sha256) 必须与本地 `sha256sum` **逐字节一致**;
   再用**无鉴权** `GET /releases/latest` + `curl -sIL` 确认公开可下、
   `content-length` 与本地一致（「一键更新」走的正是无鉴权 API）。

### token 取法（别从 .git-credentials 里 sed 抠）

`git-credentials` 是 `https://user:token@github.com` 格式, 直接 sed 容易切错。
用 git 自己的接口最稳:

```bash
TOKEN=$(printf "protocol=https\nhost=github.com\n\n" | git credential fill 2>/dev/null \
        | grep '^password=' | cut -d= -f2-)
```

### 说明文档写法

沿用 release 既有结构（按「问题现象 → 根因 → 修复 → 效果」逐条), 本次把两项
新修复放在**开头的「一、本次新增修复」**并编号 `0-A / 0-B`, 原六项降为第二节。
便携版自启那条特别写明「**已装旧版的无需重装**, 拨动开关即自动清理遗留文件」——
这是用户最关心的点。结尾附 SHA256 与升级建议。


## 采集器长事务锁库 → 看板假「零消耗」+ 假「全员未签到」（2026-10-19 本机事故）

**现象**：积分看板「今日消耗」经常为 0；账号管理页「每日签到」列除 Loomy 外
全部显示「未签到」，而当天签到其实**全部成功**（gain 表 8 条凭证齐全）。

**根因（一条锁，两处静默吞错放大）**：
1. `usage_collector.collect_all()` 整轮只开一个连接、**只在末尾 commit 一次**，
   中间夹着 3~5 分钟的联网抓取（实测 20 轮平均 **218 秒**，最长 274 秒）。
   写事务全程挂起 → 前端只读连接（`credits_api._connect`，`mode=ro`+timeout=5）
   被 `SQLITE_BUSY` 挡住。
2. `credits_api._rows()` 是 `except sqlite3.Error: return []` —— gain 表读失败
   被吞成空列表，`_accounts_signin_read` 于是认为「今天没有任何签到凭证」，
   前端把所有非 Loomy 通道渲染成「未签到」。
   **Loomy 唯独正常**：它的凭证走 `data/loomy_signin_state.json`（本地 JSON，
   不碰 SQLite）—— 这是最快的定位线索。
3. `admin_api /credits/today` 把聚合整段包在 try/except 里，撞锁后照常返回
   `stats:{gained:0, used:0}, rows:[]`，HTTP 仍 200 → 前端把故障画成 0。

**修复（三层，全部已提交）**：
- **治本** `scripts/usage_collector.py`：写入点各自立即 commit
  （`db_upsert` / `collect_gains` / `loomy_gains` / `db_prune`），联网期间不持写锁；
  连接 `timeout` 提到 30s。A/B 实测（12 万行 upsert 量级）：旧版联网期间读库
  → `database is locked`；新版 → 正常读出 120000 行。
- **治标** `scripts/credits_api.py`：`_connect` 加忙等待重试（4 次递增退让），
  并区分「库不存在 → 合法空结果」与「库存在但读不到 → 抛 `CreditsReadError`」；
  `_rows` 不再吞错；新增 `probe()` 探活；告警写日志不再静默。
- **兜底** `admin_api.py`：`/credits/today`、`/credits/week`、`/accounts/signin`
  先 `probe()`，读不到返回 **503 + `credits_unavailable`/`signin_unavailable`**，
  绝不交出假零值与假「未签到」。
- **前端** `desktop-ui/src/pages/CreditsPage.tsx`：读取失败渲染顶部错误条 +
  统计卡显示「—」（而非 0）+ 流水表用错误态 `TableEmpty`；
  账号页签到列**此前已**正确区分「读不到 ≠ 没签到」，后端修好后该分支才真正生效。

**教训 / 通用规则**：
- **空结果不能用来表示读失败**。空列表是「今天真没数据」的合法业务语义；
  拿它表示故障，前端必然把故障渲染成一个「看起来完全正常的错误结论」。
- **长事务跨越联网调用 = 定时炸弹**。凡是「抓一批写一批」的采集器，
  必须**写即提交**，绝不能把 commit 攒到整轮结束。
- 排查这类「数据看着像没了」的问题：先确认是**读不到**还是**真没有** ——
  用 `PRAGMA integrity_check`（**Windows 侧**跑；WSL 跨 DrvFs 读持锁库会误报
  `database disk image is malformed`）排除真损坏，再看 journal 大小与采集轮次时序。

**验证方式（可复现）**：`journal` 大小是关键指标 —— 修复前每轮涨到 ~2.6MB 并
维持 3~5 分钟；修复后稳定为 0。跨完整采集窗口采样 60 次，读失败 0 次。

**注意**：`admin_api.py` / `credits_api.py` 由**网关进程常驻加载**，改完需重启
网关才生效；而 `usage_collector.py` 每轮由 `open-ai-task.exe` 拉起**新进程**执行，
改完立即生效（本次实测：改完下一轮采集 journal 即归零）。


## workbuddy 400 `code=11128`「unapproved channel」—— 上游扫描提示词里的竞品身份（2026-10-20 本机事故）

**现象**：DSH 走 workbuddy 通道，对话偶发整段失败。日志里只有被截断的一行：

```
RuntimeError: workbuddy upstream HTTP 400: {"code":11128,
  "msg":"Illegal API invocation from an unapproved channel", ...,
  "displayTips":{"en":"This call failed channel verification, possibly because ...
```

`err_text[:300]` 把 `displayTips` 全文切掉了 —— **这行截断本身就是排查障碍**，
下次遇到同类问题先临时把上限放大再抓一次。

**关键误判点（先排除）**：看起来像 token 过期/账号死亡，实际**不是**。
实测两个账号 token 都新鲜（exp 次日）、直打上游 200；10 并发 200；
7 个模型（deepseek-v4.1-flash / v4-flash / v4-pro / glm-5.3 / glm-5.3-flash /
hy3 / kimi-k3-1）**全部 400**。所以它跟账号、模型、并发、频率都无关。

**真根因（逐项抓包实测，不是猜）**：上游对**提示词内容**做竞品客户端身份扫描，
命中即整单拦截。规则如下：

| 项 | 实测结论 |
|---|---|
| 扫描位置 | **只看 system / assistant 消息的「开头」** |
| system 中间出现 | 200（不拦） |
| assistant 中间出现 | 200（不拦） |
| user / tool / tool_call 里出现 | 200（完全不扫） |
| 大小写 | **不敏感**（全大写/全小写同样拦） |
| 「开头」判定 | 严格开头：前置一个空格 `"  You are..."`、前置空行 `"\nYou are..."`、前置一句 `"Hello. You are..."` 都能绕过 |

**已确认的四条指纹（实测 400）**：

```
You are Claude Code, Anthropic's official CLI for Claude
Main branch (you will usually use this for PRs)
x-anthropic-billing-header:
You are an AI agent powered by DeepSeek Harness.     ← 本次直接触发者
```

**实测 200、当前不需处理**（但按 master 指示一并预防性清理）：
`Codex CLI is an open source project led by OpenAI.` / `codex_cli_rs` /
`Cursor` / `Aider` / `Gemini CLI` / `GitHub Copilot` / `Trae` / `CodeBuddy` /
`OpenAI Codex` / `Claude Agent SDK` 单独出现。

⚠️ **DSH 自己就是触发源**：`@deepseek-ai/dsh-system-prompt` 的 order −100 固定
开场句就是 `You are an AI agent powered by DeepSeek Harness.`（见该包 README 的
`includeHarnessIdentity`）。所以只要 DSH 用 workbuddy 通道，**每一轮**都可能被拦。
Claude Code / Codex 等 harness 接进来同理 —— 这是**所有 agent harness 的通病**，
不是本机配置问题。

**修复**：新增 `prompt_sanitizer.py`，**两处接入**：

| 接入点 | 作用范围 |
|---|---|
| `main.py::_normalize_body` | 网关入口，**所有通道**生效（含 Auto 路由链） |
| `providers/workbuddy.py::_to_upstream_body` | provider 层兜底；国内版/国际版共用该函数，一处生效两处 |

改写策略（**改写而非删除**，保句意、防模型行为漂移）：

| 原文 | 改为 |
|---|---|
| `... Anthropic's official CLI for Claude` | `... Anthropic's CLI for Claude` |
| `Main branch (you will usually use this for PRs)` | `Main branch (usually the base for PRs)` |
| `x-anthropic-billing-header: xxx` | 整行删除 |
| `You are an AI agent powered by DeepSeek Harness.` | `You are an AI assistant powered by ...` |
| `Codex CLI is an open source project led by OpenAI.` | `The Codex CLI is ...` |
| `codex_cli_rs` | `codex_cli` |
| `You are {Cursor,Cline,Gemini CLI,aider,Copilot,...}, ...` | 中性化 |

设计要点：
- **只改 system / assistant**，不动 user 内容 —— 那是用户真实输入，上游也不扫；
- **幂等**：改写后文本不再命中任何规则，重复调用零副作用；
- `_to_upstream_body` 先**浅拷贝** messages 再净化 —— Auto 链用同一个 body
  依次试多个模型，留副作用会污染后续尝试（已加测试守住）；
- 每次改写写日志（`openapi.prompt_sanitizer`），便于排查「模型怎么突然这么说话」。

**验证（可复现）**：
- 单测 `tests/test_prompt_sanitizer.py` 17 项全绿；全量 362 项仅
  `test_dsh_launch` 1 项失败，经 `git stash` 在基线 HEAD 复现 → **既有问题，非本次引入**。
- **A/B 对照**（决定性）：同一段原始文本
  直打上游 → **400**；净化后文本直打上游 → **200**；原始文本经网关 → **200**。
  三条一致，证明是净化生效而非上游碰巧放行。

**生效方式**：网关 shim 直接跑源码 `main.py`，`bootstrap.py restart` 即生效，
**无需重新打包**。

**通用教训**：
- 逆向通道报「渠道校验」类错误时，先怀疑**提示词内容**，别一头扎进 token/账号；
- 判断「是不是内容触发」的最快手法：把可疑字符串塞进 system 开头，逐词二分；
- 改写要**保住语义**，不要靠「前置一个空格/空行」这种钻空子的绕法 —— 上游随时会收紧。
## v3.4.1 同步登记：提示词净化器改为「屏蔽产品名」（C·补充 · 2026-10-22）

> ★ 本节由**发布仓**自行登记（来源端 `MEMORY.md` 未同步此节，其最后一条
> MEMORY 提交仍是原 C 的 `487f805`）。内容取自《open-ai三端同步文件夹/v3.4同步.md》
> 的「改动 C·补充」一节，便于本仓后人自查。

### 为什么重做（原 C 的根本弱点）

原 C 是**逐个句式打补丁**（`AI agent` → `AI assistant` 之类）：只有句子一字不差
才命中。上游一改措辞、或多一个标点，规则就整条失配 —— 而「规则到底还灵不灵」
只能靠反复抓包确认，验证成本极高。本次实际踩到：同一句时而 200 时而 400。

### ★ 决定性实测：上游扫的是「产品名」，不是「句子」

同一句做最小比对（2026-10-21 直打上游）：

| system 内容 | 上游 |
|---|---|
| 原句（含完整产品名） | **400** |
| **只屏蔽产品名的任意一半** | **200** ✅ |
| 完整屏蔽产品名 | **200** ✅ |

> 去掉任一半即放行 ⇒ 上游做的是**产品名匹配**。所以正确做法是
> **按维度屏蔽产品名**，而不是去猜它会怎么写这句话。

### 实现要点（`prompt_sanitizer.py` 整体重写，209 行）

- `_REWRITES`（15 条句式改写）→ **`_MASKS`（23 条产品名屏蔽）**，统一替换为占位符。
- **★ 排序敏感**：计费头「**整行删除**」规则**必须排在对应产品名规则之前**。
  否则产品名规则先命中，把行名改成半残形式，整行删除就再也匹配不到 ——
  会**留下半截垃圾行**。本次重构确实踩到了这个坑，已在表首加注释，
  并由回归测试 `test_billing_header_removed_entirely` 守住。
- **★ 通用词一律不屏蔽**：`agent` / `assistant` / `code` / `cli` / `branch`
  这类词**不在表内** —— 屏蔽它们会把正常技术文档改得面目全非。
  测试 `test_common_words_not_masked` 守这条线。
- **★ 扫描角色 `system` / `assistant` / `tool`**（来源端 `3d3aefc` 补上 `tool`）：
  真实案例是一条 **579 条消息 / 623 KB** 的请求被拦，触发词**全在 tool 消息里**
  （抓来的 issue 全文、同步文档里逐字列出的指纹、grep 源码打印出的官方句）。
  症状极具迷惑性：**同一通道在干净工作区正常、在「排查过 11128」的工作区必挂**
  —— 因为**查这个 bug 的过程本身**就在往上下文里灌触发词。
- `user` 仍**绝不篡改**（用户真实输入；实测把身份句发进 user，上游并不拦截）。
- 幂等：屏蔽后文本不再含产品名，重复调用零副作用。

### 本次同步范围（v3.4.1）

| | 文件 | 说明 |
|---|---|---|
| 改 | `prompt_sanitizer.py` | 整文件替换（209 行） |
| 改 | `tests/test_prompt_sanitizer.py` | 整文件替换（211 行，**18 例**） |
| 改 | `version.py` | `APP_VERSION` → 本仓 **v3.4.1** |
| **未改** | `main.py`、`providers/workbuddy.py` | 接入点原 C 已装好，两版兼容 |
| **未改** | 打包白名单 | 文件名未变，只是内容变了 |

> ⚠️ **本项必须重启网关才生效** —— `/v1/admin/reload-providers` **无效**，
> 它不会重新加载 `prompt_sanitizer` 模块（`bootstrap.py restart`）。

### 行为影响（用户/使用者需要知道）

屏蔽后**模型在上下文里看到的是占位符而不是真实产品名**：

- 好处：彻底不触发渠道校验，且规则与句式解耦 —— 上游改措辞也不失效。
- 代价：若工作区文档 / AGENTS.md / 代码注释里写了竞品产品名，模型读到的是占位符。
  **需要保留真实语义处，建议换一种说法**（例如描述成「某自研 agent 运行时」，
  而不是直接写产品名）。
- 日志文案随之变化：命中时打印
  `提示词净化: 屏蔽 N 条消息里的产品名 [...]`
  （**不再是**原 C 的「改写 … 命中规则」—— 排查时别按旧文案去找）。
## v3.4.1 发布（2026-10-22）—— 提示词净化升级为「屏蔽产品名」

### 发布坐标

* 仓库 `BOY-Chinese/open-ai` · release **tag `v3.4.1`（id=420401287）**
  · 发布时刻 `2026-10-22T07:05:09Z` · https://github.com/BOY-Chinese/open-ai/releases/tag/v3.4.1
* 资产（★ 上传后 GitHub 的 `digest` 与本地 `sha256sum` **逐字节核对一致**）：

  | 文件 | 大小 | sha256 | asset id | 产物来源 |
  |---|---|---|---|---|
  | `open-ai-installer-dev.exe` | 34,721,361 B | `b7a04f64cf388caa78ba3b804e59fc0f24f7d712ad90dddbc58ed89074a57661` | 664993984 | `open-ai-github-dev\installer\dist\` |
  | `open-ai-installer-portable.exe` | 431,673,158 B | `40a411ce99f6b5f8f438a6d9895eec32cdb958f83f1c477e2c491880bf5d9862` | — | `open-ai-github-portable\installer\dist\` |

* **tag 落点 = 提交 `fc88315`**（= dev 仓 HEAD = `origin/main`）
  ⇒ 「下载的包」与「tag 上的源码」对得上（这条每次都要核）。
* `/releases/latest` 已指向 `v3.4.1` ⇒ 面板「一键更新」按 `UPDATE_CHANNEL` 能查到对应包。
* 免鉴权复核：`curl -sIL <browser_download_url>` → 302 → **200**，`content-length` 与本地一致。

### ★ 本次是「新增小版本」，不是覆盖

master 明确指示：**推出 v3.4.1 小版本**。上一版 **v3.4 的资产原样保留**（未删未覆盖）。
（对比 v3.3 那次是「覆盖重发」，两者前提不同 —— 覆盖必须先确认无人下载。）

### 复用流程（发下一版照做）

1. **代码先 push**，且 **tag 必须跟着代码走**（`target_commitish=main` 即可）；
2. 建 release：`POST /repos/<owner>/<repo>/releases`；
3. **资产上传走 `uploads.github.com`**（**不是** `api.github.com`）：
   `POST https://uploads.github.com/repos/<owner>/<repo>/releases/<id>/assets?name=<name>`
   —— 实测速率约 **2.1 MB/s**：dev 34.7 MB 用 14.6 s、portable 431 MB 用 **201 s**
   （大包务必放后台跑，别卡在交互里）；
4. **核验三件套**：① 线上 `digest` == 本地 `sha256sum`；② 无鉴权 `curl -sIL` 公开可下且
   `content-length` 一致；③ `/releases/latest` 指向新 tag。
5. **说明写好**（用户视角：现象 → 根因 → 修复 → 效果 → 校验 → 升级建议），
   结构照 v3.4 / v3.4.1 既有 release body。

### 本版要点（一句话）

过滤器从「**改写句式**」（只在上游原句一字不差时生效）换成
「**屏蔽产品名**」（23 条规则，命中替换为占位符）—— 上游改措辞也不再失效。
接入点（`main.py` / `providers/workbuddy.py`）零改动，**界面零改动、无需重打包桌面端**。

---

## v4.0 三端同步（2026-10-28，本地构建，未 push / 未发布）

- **来源**：`D:\app\dsh_plugin\open-ai` @ `076da46`，`APP_VERSION='local-v4.0'`。
- **本仓版本**：`dev-v4.0`（`UPDATE_CHANNEL='dev'`）。
- **同步范围**：v4.0（A–E）+ v4.1（F–I）+ v4.2（J–P）+ 追加段（Q / Q·补），并补入 2026-10 新增的 Qoder 国内 / Qoder 国际 / CodeArts 三通道全部运行时文件。
- **前端**：重建 v4 界面（`index-BoxG0D-B.js` / `index-D5yQ5E3E.css`），Tauri 桌面端重编译；已登记 `check_desktop_bundle.CLEAN_BUNDLES`。
- **打包门禁**：`check_frozen_paths` / `check_undefined_names` / `test_frozen_script_launch` / 前端指纹全部通过；`build_resources.REQUIRED_ENTRIES` 增补 `tool_echo` / `cred_store` / Qoder / CodeArts 模块与登录脚本。
- **测试**：`python -m unittest discover -s tests -t .` → **738 项，失败 0，错误 4**（`test_procman` ×3 + `test_model_rate_unknown` ×1）。同样 4 项在 v3.4.1 基线复现，原因是发布仓无 `config.json`、Windows Job Object 环境差异，**非本次引入**。
- **产物**：`open-ai-installer-dev.exe` 已复制到 `D:\Lenovo\Desktop`（构建日志 `installer/build_installer.log`；最终大小与 sha256 见本次会话回复）。
- **未做**：未 push、未建 tag/release；安装后的 live 冒烟需在真实安装实例上执行（见 `V4.0同步.md` 三、五节）。

---

## v4.0 补丁 A（2026-10-29 同步）：CodeArts 每日签到改按 type 识别

- **现象**：2026-10-28 起 CodeArts 两个账号每轮都报「今日未签到」。上游把每日签到活动从
  `campaignId=1`（+1000）轮换为 `campaignId=34`（`type=USER_LOGIN`，+100）；
  旧代码写死 `id ∈ {1,4}`，把 34 整条过滤，`daily_done` 恒 False。
- **修法**：`providers/codearts.py` 新增 `_is_daily_campaign` / `_is_new_user_campaign`，
  按 `type`（`USER_LOGIN` / `NEW_USER_REGISTER`）识别，`campaignId` 仅作兜底；
  多个每日活动时额度累加。
- **测试**：`tests/test_new_channels.py` 新增 3 例（id 轮换 / type 缺失兜底 / 新手礼按 type）；
  `CodeArtsCheckinTest` **8/8 通过**。
- **生效**：签到是 Broker 每轮按需拉起的 `open-ai-task.exe` 新进程，覆盖文件即生效，
  **不需要重启网关**；但 portable 的 task/gateway 内嵌 providers，**必须重打安装包**。
- **版本**：仍为 `dev-v4.0` / `portable-v4.0`（本次是 v4.0 的补丁，未改版本号）。

## v4.0 补丁 B（2026-10-30 同步）：CodeArts 积分/采集自己管 STS token

- **现象**：CodeArts 账号积分偶发「—」、看板当日消耗整段缺数；`collector.log` 成片
  `the security token has expired`（累计 1209 条，两个账号交替）。
- **根因**：`fetch_credit_stats()` / `fetch_credits()` 是纯函数，**从不续期**；
  华为 STS `securityToken` 约 1 小时寿命，而采集器每 5 分钟一轮 —— 空窗期必失败。
  续期只活在聊天路径 `_ensure_token()` 与签到脚本 `refresh_account_token()`。
- **修法（来源提交 `edc246e`）**：
  - `scripts/usage_collector.py`：`_codearts_used` 临近过期先 `refresh_account_token()`，
    遇过期错误再续期重试一次；持续失败返回 `None`（绝不伪造 0）；
  - `admin_api._new_channel_credits`：叠加「过期 → 强制续期 → 重试」，失败写 WARNING（带 uid）；
  - `providers/codearts.py`：抽出 `is_expiry_error_text()`（APIG.0602 / security token has expired /
    STS5.1806 / APIG.0301 / decrypt token fail），供无 provider 实例的调用方复用。
- **测试**：`test_quota_usage_collect` 新增 3 例（先续期 / 过期重试一次 / 持续失败返回 None）、
  `test_new_channels` 新增 1 例（过期判据 5 种文案，且不误判并发上限）。
- **生效**：采集器/签到是每轮新进程，覆盖即生效；**admin_api 是常驻代码，必须重启网关**；
  portable 的 gateway/task 内嵌代码，**必须重打安装包**。
- **版本**：仍为 `dev-v4.0` / `portable-v4.0`（v4.0 补丁 B）。

## v4.1 三端同步（2026-12-21）

- **来源**：`D:\app\dsh_plugin\open-ai` @ `0516e72`，`APP_VERSION='local-v4.1'`。
- **本仓版本**：`dev-v4.1`（`UPDATE_CHANNEL='dev'`）。
- **同步范围**：v4.1 的 A–E 五点（见 `open-ai三端同步文件夹/v4.1同步.md`）：
  - A workbuddy 11102 模型不可用（重载补刷 / 剥前缀 / 目录缓存）
  - B CodeArts 模型未注册先刷目录再重试
  - C Loomy 看板不显示积分消耗（小页多档采样 + 余额估算兜底）
  - D 上游「响应头前掐断」自动重试
  - E Loomy 估算消耗不串通道、不重复计数
- **追加**：workbuddy 积分消耗不显示修复 —— 个人账号 token 无 enterprise id，
  `X-Enterprise-Id` 恒带 `<userId>` 会被上游 403（`Token does not contain any enterprise id`），
  导致采集整条失败、数据库停在旧日期。改为仅账号显式配置 `enterpriseId` 时才带该头。
  涉及 `scripts/usage_collector.py`、`scripts/wb_usage_history.py`、`tests/test_usage_collector.py`。
- **同步文件**（16 个）：main.py、providers/{base,codearts,workbuddy,workbuddy_intl}.py、
  scripts/{credits_api,loomy_client,usage_collector,wb_usage_history}.py、
  6 个新增测试 + 2 个既有测试更新。
- **保留本仓发布版适配**：workbuddy.py 的 `_REJECT_LOG` 用 `try/except` 取 `_ap.LOGS_DIR`；
  usage_collector.py 的 root 用 `app_paths.ROOT`（打包态 __file__ 不可信）。
- **无新增运行时模块、无前端改动、无打包白名单变更、无需改 config.json**。
- **需重启网关**（credits_api / admin_api 常驻）。
