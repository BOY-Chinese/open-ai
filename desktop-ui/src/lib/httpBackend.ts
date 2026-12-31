/**
 * HTTP 数据源 — 对接 open-ai 网关的管理面 (/v1/admin/*)
 *
 * 与 `mock.ts` 实现**完全相同的函数签名**（契约见 `./contract.ts`），
 * 因此页面无需改动即可在「真实后端」与「演示数据」之间切换。
 *
 * 鉴权与跨域：
 *  - 开发态：Vite dev server 把 /v1 代理到 127.0.0.1:8000 并注入 Bearer 密钥
 *  - 生产态：经 Tauri 命令读同一份 config.json，拿到真实地址与密钥
 *  两种形态下前端代码一致、产物中都不含密钥（见 `./gateway.ts`）。
 */
import { authHeaders, gatewayRuntime, invalidateGatewayRuntime } from './gateway'
import { filterModelView } from './modelCache'
import { CHANNEL_PREFIX } from '@/types/domain'
import { emitAccountsChanged } from './accountEvents'
import { followLoginLog, type LoginLogChunk } from './loginStream'
import type {
  Account,
  ApiKey,
  AutoChain,
  ChainCheckResult,
  Channel,
  ChannelFilter,
  DailyUsage,
  GatewayInfo,
  ModelEntry,
  SigninBundle,
  SigninStatus,
  TodayBundle,
  UpdateCheckResult,
  UpdatePhase,
  UpdateState,
  UsageRow,
  WeekBundle,
} from '@/types/domain'

export class ApiError extends Error {
  status: number
  constructor(status: number, message: string) {
    super(message)
    this.name = 'ApiError'
    this.status = status
  }
}

/** 统一请求：超时 + 错误归一化（把网关的 detail 转成可读文案） */
async function req<T>(
  path: string,
  init?: { method?: 'GET' | 'POST'; body?: unknown; timeoutMs?: number }
): Promise<T> {
  const { method = 'GET', body, timeoutMs = 20000 } = init ?? {}

  // 首次尝试 + 401 后重读配置再试一次。
  // 为什么需要重试：密钥来自 config.json，用户可能一边开着界面一边改它
  // （实测：「我换了 config.json，点刷新没反应」——旧密钥失配 → 401 →
  //  刷新失败 → 列表保持旧数据，看起来就像刷新按钮坏了）。
  for (let attempt = 0; attempt < 2; attempt++) {
    const rt = attempt === 0 ? await gatewayRuntime() : await invalidateGatewayRuntime()
    const headers: Record<string, string> = { ...(authHeaders(rt) ?? {}) }
    if (body) headers['Content-Type'] = 'application/json'

    const ctrl = new AbortController()
    const timer = setTimeout(() => ctrl.abort(), timeoutMs)

    try {
      const res = await fetch(`${rt.baseUrl}${path}`, {
        method,
        headers,
        body: body ? JSON.stringify(body) : undefined,
        signal: ctrl.signal,
        // 管理面数据必须实时：WebView2 / 中间层不允许返回缓存副本，
        // 否则「点刷新拿到的还是上一次的列表」
        cache: 'no-store',
      })

      // 密钥失配：重读 config.json 后再试一次（配置改了但界面还开着）
      if ((res.status === 401 || res.status === 403) && attempt === 0) {
        continue
      }

      if (!res.ok) {
        let detail = `HTTP ${res.status}`
        try {
          const j = await res.json()
          const d = j?.detail
          detail = typeof d === 'string' ? d : d?.message ?? JSON.stringify(d ?? j)
        } catch {
          /* 保留 HTTP 状态文案 */
        }
        if (res.status === 401 || res.status === 403) {
          detail = headers.Authorization
            ? `${detail}（已按 config.json 重新读取密钥仍被拒绝，请确认网关已重启以加载新的 api_keys）`
            : `${detail}（当前从 config.json 读不到任何密钥；缺配置文件时重启网关会自动生成一条「默认密钥」）`
        }
        throw new ApiError(res.status, detail)
      }
      return (await res.json()) as T
    } catch (e) {
      if (e instanceof ApiError) throw e
      if ((e as Error).name === 'AbortError') {
        throw new ApiError(408, '请求超时（网关无响应）')
      }
      // 带上实际请求地址：虚拟机排障时一眼能看出「打到哪儿去了」
      throw new ApiError(
        0,
        `无法连接网关${rt.baseUrl ? `（${rt.baseUrl}）` : ''}：${(e as Error).message}`
      )
    } finally {
      clearTimeout(timer)
    }
  }
  throw new ApiError(401, '网关拒绝鉴权（已重试）')
}

const q = (params: Record<string, string | number | undefined>) => {
  const sp = new URLSearchParams()
  for (const [k, v] of Object.entries(params)) {
    if (v !== undefined && v !== '' && v !== 'all') sp.set(k, String(v))
  }
  const s = sp.toString()
  return s ? `?${s}` : ''
}

/* ═══════════════ 本地视图偏好 ═══════════════ */

/** 模型隐藏/置顶偏好（后端模型目录无此字段，属前端视图状态） */
function readModelPrefs(): Record<string, Partial<ModelEntry>> {
  try {
    return JSON.parse(localStorage.getItem('open-ai.model-prefs') ?? '{}')
  } catch {
    return {}
  }
}

/* ═══════════════ 账号 ═══════════════ */

export const httpBackend = {
  async listAccounts(filter: ChannelFilter = 'all'): Promise<Account[]> {
    const [accRes, creditRes] = await Promise.all([
      req<{ accounts: Account[] }>(`/v1/admin/accounts${q({ channel: filter })}`),
      // 积分走缓存接口（不联网，毫秒级）；未刷新过时为空对象
      req<{ credits: Record<string, { credits: number; workCredits: number }> }>(
        '/v1/admin/accounts/credits' + q({ channel: filter })
      ).catch(() => ({ credits: {} as Record<string, { credits: number; workCredits: number }> })),
    ])
    return accRes.accounts.map((a) => {
      const c = creditRes.credits[a.id]
      return {
        ...a,
        // ★ 没有缓存条目 = 未知（后端对「无余额接口」的通道不写缓存），
        //   保持 null 让界面显示「—」；落 0 就是编数据。
        credits: c?.credits ?? null,
        workCredits: c?.workCredits ?? 0,
        refreshedAt: c ? Date.now() / 1000 : a.refreshedAt ?? 0,
      }
    })
  },

  /**
   * 刷新账号：先重新拉取列表，再触发一次联网积分刷新（真实余额）。
   * 联网较慢（逐账号请求上游），故给足超时并允许部分失败。
   */
  /**
   * 今日签到结果（只读本地流水库，毫秒级，不联网）。
   *
   * 返回体里**只包含签到成功的账号** —— 未出现即「今日未签到」，
   * 页面按缺席判定即可，不需要后端为每个账号补一条 false
   * （也让「真的没签到」和「接口没返回这个账号」走同一条渲染分支）。
   */
  async listSignin(filter: ChannelFilter = 'all'): Promise<SigninBundle> {
    const r = await req<{ signin: Record<string, SigninStatus>; day: string }>(
      `/v1/admin/accounts/signin${q({ channel: filter })}`
    )
    return { day: r.day ?? '', signin: r.signin ?? {} }
  },

  async refreshAccounts(filter: ChannelFilter = 'all'): Promise<Account[]> {
    await req('/v1/admin/accounts/credits/refresh', {
      method: 'POST',
      body: { channel: filter },
      timeoutMs: 120000,
    }).catch((e) => {
      // 积分刷新失败不应让整个操作失败：列表仍可用，余额保持旧值
      console.warn('[admin] 积分刷新失败：', (e as Error).message)
    })
    return this.listAccounts(filter)
  },

  /**
   * 给「今日尚未签到」的账号补一次签到。返回**刷新后的签到表**。
   *
   * 为什么由后端做判定：签到凭证在本地流水库 / Loomy 状态缓存里
   * （见 GET /accounts/signin 的说明），前端拿不到「谁还没签」的全貌；
   * 网关侧一次调用即可完成「判定 → 补签 → 回读」，且补签脚本幂等
   * （已签/活动未参与均为终态，重复跑无副作用）。
   *
   * 耗时：有未签账号时要联网（逐账号请求上游），故给到 180s；
   * 全部已签时后端不拉起脚本，毫秒级返回。
   */
  async refreshSignin(
    filter: ChannelFilter = 'all',
    force = false
  ): Promise<{ signin: SigninBundle; pending: string[]; ran: string[] }> {
    const r = await req<{
      signin?: Record<string, SigninStatus>
      day?: string
      pending?: string[]
      ran?: string[]
    }>('/v1/admin/accounts/signin/refresh', {
      method: 'POST',
      body: { channel: filter, force },
      timeoutMs: 180000,
    })
    return {
      signin: { day: r.day ?? '', signin: r.signin ?? {} },
      pending: r.pending ?? [],
      ran: r.ran ?? [],
    }
  },

  async reconnectAccounts(filter: ChannelFilter = 'all'): Promise<Account[]> {
    await req('/v1/admin/accounts/reconnect', {
      method: 'POST',
      body: { channel: filter },
    })
    return this.listAccounts(filter)
  },

  async toggleAccount(id: string): Promise<void> {
    await req('/v1/admin/accounts/toggle', { method: 'POST', body: { id } })
  },

  async deleteAccount(id: string): Promise<void> {
    await req('/v1/admin/accounts/delete', { method: 'POST', body: { id } })
  },

  /**
   * 添加账号：需要交互式登录（扫码/OIDC），无法由 HTTP 接口静默完成。
   * 这里拉起网关侧的登录脚本，由用户在浏览器完成。
   *
   * ★ 本方法**要等到登录脚本结束才返回**，脚本输出全程实时写进「操作日志」。
   *   这正是 v2.3 GUI 的形状：一次「添加账号」在日志里是**一个**操作块 ——
   *   分隔线 → 提示 → 脚本输出 → `[完成]`。若在这里 fire-and-forget 立刻返回，
   *   代理写下的 `[完成]` 会插在脚本输出**前面**，读起来变成
   *   「操作已完成，然后（莫名其妙地）又有一堆输出」。
   *
   *   调用方（账号列表页）因此**不应 await 本方法** —— 用户可能在浏览器里
   *   填两分钟密码，界面没理由锁在那儿；结束后的刷新走 `accountEvents` 通知。
   *   （v2.3 把整个流程放在 GUI 线程里，界面就是被卡住的。）
   */
  async addAccount(channel: Channel): Promise<Account> {
    // Loomy 走讯飞手机号短信验证码登录（loomy.xunfei.cn Web 端），非浏览器交互。
    // 正常路径已被界面拦截（「添加 Loomy 账号」弹出图形化向导），这里只是
    // 防御性兜底 —— 万一有调用方绕过向导，给出明确指引而不是悄悄失败。
    if (channel === 'Loomy') {
      throw new ApiError(
        501,
        'Loomy 请使用「添加 Loomy 账号」弹窗登录（手机号验证码），无需命令行'
      )
    }
    const script =
      channel === 'Trae' ? 'login_trae.py'
        : channel === 'WorkBuddy' ? 'login_workbuddy.py'
          : channel === 'WorkBuddy_IE' ? 'login_workbuddy_intl.py'
            // 2026-10 新增三通道：Qoder 国内/国际共用同一脚本（--realm 由后端
            // 按 channel 补参数），CodeArts 走华为云 OAuth2 PKCE。
            : channel === 'QoderCN' || channel === 'QoderIntl' ? 'login_qoder.py'
              : channel === 'CodeArts' ? 'login_codearts.py'
                : channel === 'Deveco' ? 'login_deveco.py'
                  : channel === 'JoyCode' ? 'login_joycode.py'
                  : ''
    const r = await req<{ logOffset?: number }>('/v1/admin/accounts/login', {
      method: 'POST',
      body: { channel, script },
      timeoutMs: 30000,
    })

    await followLoginLog({
      fetchChunk: (offset) => this.loginLog(channel, offset),
      startOffset: r.logOffset ?? 0,
      label: `${channel} 登录助手（${script}）`,
      onFinished: () => emitAccountsChanged(channel),
    })

    /**
     * 登录脚本已写完 config.json —— 这里必须让网关**重建 provider**。
     *
     * 为什么不能省（2026-10 实测）：所有通道都是「有账号才注册」。首次为某通道
     * 添加账号时，进程里根本没有该 provider 实例：模型列表为空、请求路由返回
     * None，界面上就是「账号加好了但模型用不了」，只能重启网关 —— 用户会以为
     * 这个通道没集成成功。
     *
     * 失败只告警不抛出：登录本身已经成功，重载是「让它立刻可用」的加速动作，
     * 最坏情况退回「重启网关后可用」，不该让一次成功的登录报错。
     */
    try {
      await this.reloadProviders()
    } catch (e) {
      console.warn('[admin] provider 热重载失败（重启网关后仍可用）：', (e as Error).message)
    }

    // 登录是异步的：返回占位对象，界面据此提示「已拉起登录助手」
    return {
      id: `${channel}:pending`,
      channel,
      name: '等待登录完成…',
      enabled: false,
      status: 'disconnected',
      credits: 0,
      workCredits: 0,
      refreshedAt: 0,
    }
  },

  /**
   * 让网关重新读取 config.json 并重建 provider（见后端 /v1/admin/reload-providers）。
   *
   * 调用时机：**一次登录跟随结束之后**（addAccount）。登录脚本此时已把新凭据写进
   * config.json，但运行中的网关仍持着旧 PROVIDERS —— 新通道在「有账号才注册」的
   * 规则下压根没有实例，不重载就看不到模型。
   */
  async reloadProviders(): Promise<string[]> {
    const r = await req<{ status?: string; providers?: string[] }>(
      '/v1/admin/reload-providers',
      { method: 'POST', body: {}, timeoutMs: 20000 }
    )
    return r.providers ?? []
  },

  /** 增量读取登录脚本输出（只读文件，不联网；见后端 /accounts/login/log） */
  async loginLog(channel: Channel, offset: number): Promise<LoginLogChunk> {
    return req<LoginLogChunk>(`/v1/admin/accounts/login/log${q({ channel, offset })}`, {
      timeoutMs: 10000,
    })
  },

  /* ═══════════════ API 密钥 ═══════════════ */

  async listApiKeys(): Promise<ApiKey[]> {
    const r = await req<{ apiKeys: ApiKey[] }>('/v1/admin/api-keys')
    return r.apiKeys
  },

  async createApiKey(): Promise<ApiKey> {
    const r = await req<{ name: string; key: string; createdAt: number }>(
      '/v1/admin/api-keys/create',
      { method: 'POST', body: {} }
    )
    // createdAt 由后端持久化到 config.json（此前是硬编码 0，
    // 前端一格式化就显示成 1970/01/01 —— 用户实测反馈的 bug）
    return {
      id: `key-${r.key.slice(-6)}`,
      name: r.name,
      key: r.key,
      createdAt: r.createdAt ?? 0,
    }
  },

  /** 注意：用 key 作为标识（密钥不可变且唯一） */
  async renameApiKey(id: string, name: string, key?: string): Promise<void> {
    await req('/v1/admin/api-keys/rename', {
      method: 'POST',
      body: { key: key ?? id, name },
    })
  },

  async deleteApiKey(id: string, key?: string): Promise<void> {
    await req('/v1/admin/api-keys/delete', {
      method: 'POST',
      body: { key: key ?? id },
    })
  },

  async getGateway(): Promise<GatewayInfo> {
    return req<GatewayInfo>('/v1/admin/gateway')
  },

  /* ═══════════════ 模型 ═══════════════ */

  /**
   * 拉取模型列表（全量）+ 积分倍率。
   *
   * 两点与「按 channel 请求」不同的取舍：
   *  1. **始终请求全量**（不带 channel）。后端这一步是内存读取（毫秒级），
   *     全量与单通道几乎同价；换来的是调用方手里永远有一份完整列表，
   *     切换通道/显隐筛选可以纯本地完成，不再各拉一次。
   *  2. **筛选交给 {@link filterModelView}**，与页面读取缓存走同一段代码，
   *     保证「缓存首帧」与「刷新后」结果一致。
   *
   * 注意：本函数**不写缓存** —— 缓存由模型列表页在拿到成功结果后统一落盘
   * （见 `lib/modelCache.ts`），这样「网络结果」与「本地乐观修改」两条路径
   * 只有一个写入点，不会互相覆盖。
   */
  async listModels(opts?: { channel?: ChannelFilter; showHidden?: boolean }): Promise<ModelEntry[]> {
    const r = await req<{ models: ModelEntry[] }>('/v1/admin/models')

    // 隐藏/置顶是「视图偏好」——后端模型目录由上游动态生成，无此字段，
    // 故叠加本地偏好（见 updateModels），保证刷新后仍生效
    const prefs = readModelPrefs()

    // 积分倍率需要联网（与模型目录分开的端点），失败则保持 0 并保留列表可用
    const rates = await req<{ rates: Record<string, Record<string, number>> }>(
      '/v1/admin/models/rates'
    ).catch(() => ({ rates: {} as Record<string, Record<string, number>> }))

    const merged = r.models.map((m) => {
      // 路由名去掉通道前缀即上游模型名，用它去倍率表里查。
      // ★ 前缀不能写死在正则里：新增通道（qdc-/qd-/ca-）时漏改，剥不掉前缀
      //   就会查不到倍率、整列显示「未知」。这里直接由 CHANNEL_PREFIX 生成。
      const channelPrefix = CHANNEL_PREFIX[m.channel as Channel] ?? ''
      const bare =
        channelPrefix && m.routeModelId.startsWith(channelPrefix)
          ? m.routeModelId.slice(channelPrefix.length)
          : m.routeModelId.replace(/^(tr-|wb-|wbie-|lm-|loomy-)/, '')
      const table = rates.rates[m.channel] ?? {}
      // ★ 不能用 `?? 0`：查不到（undefined）与「查到 0」是两回事。
      //   后端用 -1 作「倍率未知」哨兵（见 admin_api.RATE_UNKNOWN），
      //   这里先取到原始值再判三态，否则「未知」会又变成显示的 0.00。
      const raw = table[m.routeModelId] ?? table[bare] ?? table[m.name]
      const known = typeof raw === 'number' && raw >= 0
      const ratio = known ? raw : 0
      return {
        ...m,
        ratio,
        ratioKnown: known,
        ...(prefs[m.id] ?? {}),
      }
    })
    const all = merged.slice().sort((a, b) => Number(b.pinned) - Number(a.pinned))
    return filterModelView(all, opts?.channel ?? 'all', opts?.showHidden ?? false)
  },

  async refreshModels(): Promise<void> {
    await req('/v1/admin/models/refresh', { method: 'POST', body: {}, timeoutMs: 60000 })
  },

  /** 隐藏/置顶：写入本地视图偏好（后端无对应持久化字段） */
  async updateModels(ids: string[], patch: Partial<ModelEntry>): Promise<void> {
    const prefs = readModelPrefs()
    for (const id of ids) prefs[id] = { ...(prefs[id] ?? {}), ...patch }
    localStorage.setItem('open-ai.model-prefs', JSON.stringify(prefs))
  },

  /* ═══════════════ 积分 ═══════════════ */

  async getToday(channel: ChannelFilter = 'all'): Promise<TodayBundle> {
    const r = await req<{
      stats: { gained: number; used: number }
      rows: UsageRow[]
      updatedAt: number
    }>(`/v1/admin/credits/today${q({ channel })}`)
    return { stats: r.stats, rows: r.rows, updatedAt: r.updatedAt }
  },

  async getWeek(offset = 0, channel: ChannelFilter = 'all'): Promise<WeekBundle> {
    const r = await req<{
      stats: { gained: number; used: number }
      daily: DailyUsage[]
      startDay: string
      endDay: string
      offset: number
      updatedAt: number
    }>(`/v1/admin/credits/week${q({ offset, channel })}`)
    return r
  },

  /**
   * 催一次流水采集（usage_collector --collect，增量、幂等，联网但很快）。
   *
   * 为什么「刷新积分」必须先做这一步：看板的今日/本周数字**全部来自本地
   * 流水库**，而库是后台每 5 分钟采一次的快照。用户点刷新时若只重读接口，
   * 读到的还是同一份旧数据 —— 界面上就是「刷新了但数字没变」。
   *
   * 失败不致命：库中仍有上一次采集的数据，调用方据此继续刷新即可。
   */
  async refreshCredits(): Promise<void> {
    await req('/v1/admin/credits/refresh', { method: 'POST', body: {}, timeoutMs: 120000 })
  },

  /* ═══════════════ Auto 路由链 ═══════════════ */

  /** 全部路由链 + 后端当前可选模型（兜底用；主数据源走 listModels 的统一模型列表） */
  async getAutoChains(): Promise<{ chains: AutoChain[]; availableModels: string[] }> {
    return req<{ chains: AutoChain[]; availableModels: string[] }>('/v1/admin/auto-chain')
  },

  /** 整份保存路由链数组（启用/关闭、删除、编辑均提交全量） */
  async saveAutoChains(chains: AutoChain[]): Promise<void> {
    await req('/v1/admin/auto-chain', { method: 'POST', body: { chains } })
  },

  /** 添加新路由链：后端自动命名为「无名N」，返回建好后的全量链 */
  async createAutoChain(): Promise<{ chains: AutoChain[] }> {
    return req<{ chains: AutoChain[] }>('/v1/admin/auto-chain/create', { method: 'POST', body: {} })
  },

  /** 「检查」：向上游发极短探测请求。不传 model 检查整条链，传了只查一个模型 */
  async checkAutoChain(chainId: string, model?: string): Promise<{ results: ChainCheckResult[] }> {
    return req<{ results: ChainCheckResult[] }>('/v1/admin/auto-chain/check', {
      method: 'POST',
      body: { chainId, ...(model ? { model } : {}) },
      timeoutMs: 60000,
    })
  },

  /**
   * 「检查该模型」（模型列表右键）：对单个 routeModelId 发极短探测请求。
   *
   * 与 Auto 路由链的「检查」同核（后端同一个 auto_router.check_model），
   * 只是模型来自模型列表而非路由链 —— 无需 chainId，返回恒为单元素 results。
   * 探活上限 30s（后端 CHECK_TIMEOUT_CAP），前端超时留 60s 余量。
   */
  async checkModel(model: string): Promise<{ results: ChainCheckResult[] }> {
    return req<{ results: ChainCheckResult[] }>('/v1/admin/models/check', {
      method: 'POST',
      body: { model },
      timeoutMs: 60000,
    })
  },

  /* ═══════════════ Loomy 登录（图形化向导用） ═══════════════ */

  /**
   * 桌面通道（讯飞账号服务）发送短信验证码。
   *
   * 只有桌面通道的 session 能鉴权对话，积分记在本账号；Web 通道的 cookie
   * 只能查余额。因此界面默认走桌面通道。
   */
  async sendLoomyDesktopCode(
    phone: string
  ): Promise<{ ok: boolean; messageId?: string; error?: string }> {
    return req('/v1/admin/accounts/loomy/desktop-send-code', {
      method: 'POST',
      body: { phone },
    })
  },

  /** 桌面通道验证码登录：本账号 session 由网关写入 config.json */
  async loomyDesktopLogin(
    phone: string,
    code: string,
    messageId: string
  ): Promise<{ ok: boolean; userid?: string; name?: string; error?: string }> {
    return req('/v1/admin/accounts/loomy/desktop-login', {
      method: 'POST',
      body: { phone, code, messageId },
    })
  },

  /** 发送短信验证码（Web 通道，服务端校验手机号，{ok:false} 时带 error 文案） */
  async sendLoomyCode(
    phone: string
  ): Promise<{ ok: boolean; messageId?: string; error?: string }> {
    return req('/v1/admin/accounts/loomy/send-code', { method: 'POST', body: { phone } })
  },

  /** 验证码登录：cookie 会话由网关写入 config.json */
  async loomyWebLogin(
    phone: string,
    code: string,
    messageId: string
  ): Promise<{ ok: boolean; userid?: string; name?: string; error?: string }> {
    return req('/v1/admin/accounts/loomy/web-login', {
      method: 'POST',
      body: { phone, code, messageId },
    })
  },

  /** 校验某手机号的 Web 会话是否仍有效 */
  async checkLoomySession(phone: string): Promise<{ valid: boolean; nickname?: string }> {
    return req(`/v1/admin/accounts/loomy/session${q({ phone })}`)
  },

  /* ═══════════════ 设置 ═══════════════ */

  async getAutostart(): Promise<boolean> {
    const r = await req<{ enabled: boolean }>('/v1/admin/settings/autostart')
    return r.enabled
  },

  async setAutostart(enabled: boolean): Promise<void> {
    await req('/v1/admin/settings/autostart', { method: 'POST', body: { enabled } })
  },

  /**
   * 当前版本 / 通道 / 发布仓库。
   *
   * `repo` 由后端下发（`version.py` 的 UPDATE_REPO）—— 前端不再持有仓库常量，
   * 否则「检查更新」的提示文案在检查之前会显示一个占位假地址。
   */
  async getVersion(): Promise<{ current: string; latest?: string; repo?: string }> {
    return req<{ current: string; repo?: string }>('/v1/admin/version')
  },

  async checkUpdate(): Promise<UpdateCheckResult> {
    const r = await req<Partial<UpdateCheckResult>>(
      '/v1/admin/version/check',
      { method: 'POST', body: {}, timeoutMs: 30000 }
    )
    return {
      current: r.current ?? '',
      latest: r.latest ?? r.current ?? '',
      channel: r.channel ?? '',
      repo: r.repo ?? '',
      hasUpdate: !!r.hasUpdate,
      assetMissing: !!r.assetMissing,
      assetName: r.assetName ?? '',
      assetSize: r.assetSize ?? 0,
      notes: r.notes ?? '',
    }
  },

  /**
   * 一键更新第二步：让**后端**把本通道安装包下载到 `data/updates/`。
   *
   * 为什么不在前端下载：安装包 34MB（portable 400MB），浏览器 fetch 到内存
   * 再落盘既慢又吃内存；而后续 UAC 提权也必须由本机进程发起。前端只负责
   * 轮询进度（见 updateState）与在下载完成后弹确认框。
   */
  async startUpdateDownload(): Promise<{ phase: UpdatePhase; version: string }> {
    const r = await req<{ phase?: UpdatePhase; version?: string }>(
      '/v1/admin/version/download',
      { method: 'POST', body: {}, timeoutMs: 30000 }
    )
    return { phase: r.phase ?? 'downloading', version: r.version ?? '' }
  },

  async updateState(): Promise<UpdateState> {
    return req<UpdateState>('/v1/admin/version/update-state')
  },
}

export type HttpBackend = typeof httpBackend
