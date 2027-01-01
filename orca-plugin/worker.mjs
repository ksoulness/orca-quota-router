import { execFile } from 'node:child_process'
import { existsSync } from 'node:fs'
import { readFile } from 'node:fs/promises'
import { delimiter, dirname, join, resolve } from 'node:path'
import { homedir } from 'node:os'
import { fileURLToPath } from 'node:url'
import { promisify } from 'node:util'

const execFileAsync = promisify(execFile)
const PLUGIN_DIR = dirname(fileURLToPath(import.meta.url))
const ROOT = resolve(PLUGIN_DIR, '..')
const CONFIG_FILE = join(ROOT, 'config.json')
const QUOTA_OUT = join(ROOT, 'out', 'unified-quota-live.json')
const QUOTA_SNAPSHOT_FILE = join(ROOT, 'out', 'last-quota-snapshot.json')
const SUPERVISE_OUT = join(ROOT, 'out', 'supervise-bots-live.json')
const MODEL_CHATS_OUT = join(ROOT, 'out', 'model-chats-live.json')
const FAILED_QUEUES_OUT = join(ROOT, 'out', 'failed-queues-live.json')
const PATROL_OUT = join(ROOT, 'out', 'patrol-findings-live.json')
const AUTO_ROLLOVER_OUT = join(ROOT, 'out', 'auto-rollover-state.json')
const RESET_SIGNALS_OUT = join(ROOT, 'out', 'reset-signals.json')
const ORDERS_OUT = join(ROOT, 'out', 'orders-live.json')

function resolveOrcaBinDir() {
  const candidates = [
    join(dirname(process.execPath), 'resources', 'bin'),
    join(dirname(process.execPath), '..', 'bin'),
    process.env.LOCALAPPDATA ? join(process.env.LOCALAPPDATA, 'Programs', 'Orca', 'resources', 'bin') : ''
  ].filter(Boolean)
  for (const dir of candidates) {
    if (existsSync(join(dir, 'orca.exe')) || existsSync(join(dir, 'orca'))) {
      return dir
    }
  }
  return ''
}

const ORCA_BIN_DIR = resolveOrcaBinDir()
const ORCA_EXE = ORCA_BIN_DIR && existsSync(join(ORCA_BIN_DIR, 'orca.exe'))
  ? join(ORCA_BIN_DIR, 'orca.exe')
  : 'orca'

// Windows OpenSSH 需要 %PROGRAMDATA%（系统 ssh_config + known_hosts）与 %SystemRoot%；
// Orca 插件 worker 跑在 Electron 风格的精简 env 里，正好少了 PROGRAMDATA —— ssh 会在
// ~12ms 内 exit 255 且 stderr 全空（表现为「15ms 秒退 255、什么都查不到」）。这里按
// SystemDrive / USERPROFILE 把 ssh 与 python 会用到的几个变量补齐。
function ensureWindowsEnv(env) {
  if (process.platform !== 'win32') return env
  const lookup = (name) => {
    const key = Object.keys(env).find((k) => k.toLowerCase() === name.toLowerCase())
    const value = key ? String(env[key] || '').trim() : ''
    return value || ''
  }
  const put = (name, value) => {
    if (value && !lookup(name)) env[name] = value
  }
  let home = lookup('USERPROFILE') || lookup('HOME')
  if (!home) {
    try {
      home = homedir()
    } catch {
      home = ''
    }
  }
  const drive = lookup('SYSTEMDRIVE') || (home.length >= 2 && home[1] === ':' ? home.slice(0, 2) : 'C:')
  const systemRoot = lookup('SYSTEMROOT') || `${drive}\\Windows`
  put('SystemRoot', systemRoot)
  put('WINDIR', systemRoot)
  put('SYSTEMDRIVE', drive)
  put('PROGRAMDATA', `${drive}\\ProgramData`)
  put('COMSPEC', `${systemRoot}\\system32\\cmd.exe`)
  put('USERPROFILE', home)
  put('HOME', home)
  return env
}

export function childEnv() {
  const pathKey = Object.keys(process.env).find((k) => k.toLowerCase() === 'path') || 'PATH'
  const existing = process.env[pathKey] || ''
  const nextPath = ORCA_BIN_DIR && !existing.toLowerCase().includes(ORCA_BIN_DIR.toLowerCase())
    ? `${ORCA_BIN_DIR}${delimiter}${existing}`
    : existing
  return ensureWindowsEnv({ ...process.env, [pathKey]: nextPath, PYTHONIOENCODING: 'utf-8' })
}

let stopTimer = null

function cleanError(err) {
  if (!err) return 'unknown error'
  const stderr = typeof err.stderr === 'string' ? err.stderr.trim() : ''
  const stdout = typeof err.stdout === 'string' ? err.stdout.trim() : ''
  const msg = stderr || err.message || stdout || String(err)
  // Python tracebacks put the real exception on their LAST line; a plain head
  // slice hides it. Keep a short head for context plus the tail for the cause.
  if (msg.length <= 800) return msg
  return `${msg.slice(0, 200)}\n...\n${msg.slice(-590)}`
}

async function runPython(scriptName, args = [], timeoutMs = 180_000) {
  const scriptPath = join(ROOT, scriptName)
  const { stdout } = await execFileAsync('python', [scriptPath, ...args], {
    cwd: ROOT,
    timeout: timeoutMs,
    maxBuffer: 8 * 1024 * 1024,
    windowsHide: true,
    env: childEnv()
  })
  return stdout
}

async function runOrca(args = [], timeoutMs = 30_000) {
  const { stdout } = await execFileAsync(ORCA_EXE, args, {
    cwd: ROOT,
    timeout: timeoutMs,
    maxBuffer: 4 * 1024 * 1024,
    windowsHide: true,
    env: childEnv()
  })
  return stdout
}

async function readJsonSafe(filePath) {
  try {
    const raw = await readFile(filePath, 'utf-8')
    return JSON.parse(raw.replace(/^\uFEFF/, ''))
  } catch {
    return null
  }
}

// 面板绝不能闪回「暂无快照」：QUOTA_OUT 读失败（并发重写 / 瞬时缺失 / 半截 JSON）时
// 依次回退到「本进程上一次成功读到的配额」和「out/last-quota-snapshot.json（带快照时间）」。
let lastValidQuota = null
let lastQuotaOrigin = ''
let logLine = () => {}

export function quotaFromSnapshot(snapshot) {
  if (!snapshot || typeof snapshot !== 'object') return null
  const lastKnown = snapshot.last_known && typeof snapshot.last_known === 'object' ? snapshot.last_known : {}
  const providers = snapshot.providers && typeof snapshot.providers === 'object' ? snapshot.providers : {}
  const gptWeekly = lastKnown['gpt-sol'] || providers['gpt-sol'] || null
  const wb2apiLast = lastKnown.wb2api || null
  return {
    generated_at: snapshot.captured_at || null,
    restored_from_snapshot: true,
    entries: [],
    sources: [],
    last_known: { gpt_sol_weekly: gptWeekly || null, wb2api: wb2apiLast || null },
    wb2api: wb2apiLast
      ? { enabled: true, status: 'error', error: 'snapshot_only', last_known: wb2apiLast }
      : { enabled: false, status: 'disabled' },
    routing: { decision: { status: 'stale' } }
  }
}

export function resolveQuota({ live, memory, snapshot }) {
  if (live && typeof live === 'object') return { quota: live, origin: 'live' }
  if (memory && typeof memory === 'object') return { quota: memory, origin: 'memory' }
  const restored = quotaFromSnapshot(snapshot)
  if (restored) return { quota: restored, origin: 'snapshot' }
  return { quota: null, origin: 'none' }
}

export function summarizeResetHistory(resetSignals, limitPerProvider = 5) {
  const rawSignals = resetSignals && typeof resetSignals === 'object' ? resetSignals.signals : null
  const list = Array.isArray(rawSignals)
    ? rawSignals
    : (rawSignals && typeof rawSignals === 'object' ? Object.values(rawSignals) : [])
  const normalized = list
    .filter((rec) => rec && typeof rec === 'object')
    .map((rec) => ({
      event_id: rec.event_id || '',
      provider: rec.provider || '',
      kind: rec.kind || '',
      certainty: rec.certainty || '',
      action: rec.action || '',
      status: rec.status || '',
      reset_at: rec.reset_at || null,
      updated_at: rec.updated_at || rec.first_seen_at || null,
      summary: rec.summary || '',
      source: rec.source || ''
    }))
    .sort((a, b) => String(b.updated_at || '').localeCompare(String(a.updated_at || '')))
  return {
    gpt: normalized.filter((r) => r.provider === 'gpt-sol').slice(0, limitPerProvider),
    gemini: normalized.filter((r) => r.provider === 'gemini-neon').slice(0, limitPerProvider),
    all: normalized.slice(0, limitPerProvider * 2)
  }
}

export function summarizeTemporaryBoostPool(config, quota, nowMs = Date.now()) {
  const boost = config?.execution_routing?.temporary_boost_pool
  if (!boost || typeof boost !== 'object') return null
  const enabled = boost.enabled === true
  const choice = typeof boost.choice === 'string' ? boost.choice.trim() : ''
  const selected = choice ? config?.diy?.layers?.execution?.choices?.[choice] : null
  const agent = selected && typeof selected.agent === 'string' ? selected.agent : ''
  const model = selected && typeof selected.model === 'string' ? selected.model : ''
  const display = selected && typeof selected.display === 'string' ? selected.display : ''
  const expiresAt = typeof boost.expires_at === 'string' ? boost.expires_at.trim() : null
  const hasTz = Boolean(expiresAt && /(?:Z|[+-]\d{2}:\d{2})$/i.test(expiresAt))
  const expiryMs = hasTz ? Date.parse(expiresAt) : NaN
  const validExpiry = Number.isFinite(expiryMs) && nowMs < expiryMs
  const maxConcurrency = Number.isInteger(boost.max_concurrency) && boost.max_concurrency > 0
    ? boost.max_concurrency
    : null
  const yieldToSingleSprint = boost.yield_to_single_sprint !== false
  const decision = quota?.routing?.decision || {}
  const db = quota?.routing?.dynamic_budget || {}
  const sprintActive = Boolean(decision.sprint_active || db.sprint_active)
  const simultaneous = Boolean(decision.simultaneous_reset || db.simultaneous_reset)
  const sprintProvider = decision.sprint_provider || db.sprint_provider || ''
  const yieldingNow = Boolean(
    yieldToSingleSprint && sprintActive && !simultaneous &&
    (sprintProvider === 'gemini-neon' || sprintProvider === 'gpt-sol')
  )
  const active = Boolean(enabled && choice && validExpiry && agent && model)
  return {
    enabled,
    active,
    choice,
    agent,
    model,
    display,
    expires_at: expiresAt,
    max_concurrency: maxConcurrency,
    yield_to_single_sprint: yieldToSingleSprint,
    yielding_now: yieldingNow
  }
}

export function summarizeOrders(ordersLive, limit = 3) {
  const counts = { dispatched: 0, succeeded: 0, failed: 0, unknown: 0 }
  const rawList = Array.isArray(ordersLive?.orders) ? ordersLive.orders : null
  if (!rawList) {
    return { total: 0, counts, recent: [], updated_at: ordersLive?.updated_at || null }
  }
  const normalized = rawList
    .filter((o) => o && typeof o === 'object')
    .map((o, idx) => {
      const rawStatus = typeof o.status === 'string' ? o.status.trim().toLowerCase() : ''
      const status = rawStatus === 'dispatched' || rawStatus === 'succeeded' || rawStatus === 'failed'
        ? rawStatus
        : 'unknown'
      counts[status] += 1
      return {
        idx,
        dispatch_id: typeof o.dispatch_id === 'string' ? o.dispatch_id : '',
        title: typeof o.title === 'string' ? o.title : '',
        choice: typeof o.choice === 'string' ? o.choice : '',
        model: typeof o.model === 'string' ? o.model : '',
        merge_mode: typeof o.merge_mode === 'string' ? o.merge_mode : '',
        status,
        launched_at: typeof o.launched_at === 'string' ? o.launched_at : null
      }
    })
  const recent = [...normalized]
    .sort((a, b) => {
      const ta = a.launched_at ? Date.parse(a.launched_at) : NaN
      const tb = b.launched_at ? Date.parse(b.launched_at) : NaN
      if (Number.isFinite(ta) && Number.isFinite(tb) && tb !== ta) return tb - ta
      if (a.launched_at !== b.launched_at) return String(b.launched_at || '').localeCompare(String(a.launched_at || ''))
      return b.idx - a.idx
    })
    .slice(0, Math.max(0, limit))
    .map(({ idx, ...rest }) => rest)
  return {
    total: normalized.length,
    counts,
    recent,
    updated_at: typeof ordersLive?.updated_at === 'string' ? ordersLive.updated_at : null
  }
}

export async function loadState() {
  const [config, quotaLive, quotaSnapshot, supervise, modelChats, failedQueues, patrol, autoRollover, resetSignals, ordersLive] = await Promise.all([
    readJsonSafe(CONFIG_FILE),
    readJsonSafe(QUOTA_OUT),
    readJsonSafe(QUOTA_SNAPSHOT_FILE),
    readJsonSafe(SUPERVISE_OUT),
    readJsonSafe(MODEL_CHATS_OUT),
    readJsonSafe(FAILED_QUEUES_OUT),
    readJsonSafe(PATROL_OUT),
    readJsonSafe(AUTO_ROLLOVER_OUT),
    readJsonSafe(RESET_SIGNALS_OUT),
    readJsonSafe(ORDERS_OUT)
  ])
  const picked = resolveQuota({ live: quotaLive, memory: lastValidQuota, snapshot: quotaSnapshot })
  if (picked.origin === 'live') lastValidQuota = picked.quota
  if (picked.origin !== lastQuotaOrigin) {
    lastQuotaOrigin = picked.origin
    if (picked.origin === 'memory' || picked.origin === 'snapshot') {
      logLine(`quota source fell back to ${picked.origin} (generated_at=${picked.quota?.generated_at || 'unknown'})`)
    }
  }
  const quota = picked.quota
  const dynamicBudget = quota?.routing?.dynamic_budget || null
  const quotaSurges = Array.isArray(quota?.quota_surges) ? quota.quota_surges : []
  const resetHistory = summarizeResetHistory(resetSignals, 5)
  const temporary_boost_pool = summarizeTemporaryBoostPool(config, quota)
  const orders_summary = summarizeOrders(ordersLive, 3)
  return {
    root: ROOT,
    config,
    quota,
    quotaOrigin: picked.origin,
    dynamicBudget,
    quotaSurges,
    resetSignals,
    resetHistory,
    temporary_boost_pool,
    orders_summary,
    supervise,
    modelChats,
    failedQueues,
    patrol,
    autoRollover,
    loadedAt: new Date().toISOString()
  }
}

function formatShortTime(iso) {
  if (!iso) return ''
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return ''
  const mm = String(d.getMonth() + 1).padStart(2, '0')
  const dd = String(d.getDate()).padStart(2, '0')
  const hh = String(d.getHours()).padStart(2, '0')
  const mi = String(d.getMinutes()).padStart(2, '0')
  return `${mm}-${dd} ${hh}:${mi}`
}

function quotaSource(state, name) {
  const sources = Array.isArray(state?.quota?.sources) ? state.quota.sources : []
  return sources.find((s) => s && s.name === name) || null
}

export function summarizeStatusBar(state) {
  const entries = Array.isArray(state?.quota?.entries) ? state.quota.entries : []
  const qf = state?.config?.diy?.quota_fields || {}
  const rp = state?.config?.routing_policy || {}
  const gptThreshold = Number(
    qf.gpt_pro_weekly_min_remaining_percent ?? rp.sol_weekly_min_remaining_percent ?? state?.quota?.threshold_percent ?? 10
  )

  const rawAllowedPlans = Array.isArray(rp.sol_allowed_plans)
    ? rp.sol_allowed_plans.map((p) => String(p || '').trim().toLowerCase()).filter(Boolean)
    : ['pro', 'plus']
  const plusDisabled = rp.plus_disabled === true
  const allowedPlans = new Set(rawAllowedPlans.filter((p) => !(plusDisabled && p === 'plus')))
  const allAllowedSol = entries.filter((e) => {
    if (!e || e.provider !== 'gpt-sol' || e.status !== 'ok') return false
    const plan = String(e.plan || '').trim().toLowerCase()
    return allowedPlans.size === 0 || (plan && allowedPlans.has(plan))
  })
  const activeProSol = allAllowedSol.filter((e) => e.active !== false)
  const solEntries = activeProSol.length > 0 ? activeProSol : allAllowedSol
  const solWeekly = solEntries.find((e) => e.window === 'weekly') || solEntries[0] || null
  const sol5h = solEntries.find((e) => e.window === '5h') || null

  const gemWeekly = entries.find((e) => e && e.provider === 'gemini-neon' && e.window === 'weekly' && e.status === 'ok') || null
  const genTime = formatShortTime(state?.quota?.generated_at)
  const db = state?.dynamicBudget || state?.quota?.routing?.dynamic_budget || null
  const sprintActive = Boolean(db?.sprint_active)
  const sprintProvider = db?.sprint_provider === 'gemini-neon' ? 'Neon' : (db?.sprint_provider === 'gpt-sol' ? 'Sol' : '')
  const solRow = db?.['gpt-sol'] || {}
  const budgetPart = solRow.budget_tier
    ? ` · 档位 ${solRow.budget_tier} · 底线 ${solRow.dynamic_floor != null ? `${Math.round(Number(solRow.dynamic_floor) * 10) / 10}%` : '—'}`
    : ''

  if (!solWeekly || solWeekly.remaining_percent == null) {
    const magpieSrc = quotaSource(state, 'magpie.quota')
    const lastGpt = state?.quota?.last_known?.gpt_sol_weekly || null
    const lastPct = lastGpt && lastGpt.remaining_percent != null ? Math.round(Number(lastGpt.remaining_percent)) : null
    if (magpieSrc && magpieSrc.ok === false) {
      // magpie.quota 明确失败（exit_code=255:xxx 之类）：报失败而不是笼统的「待刷新」，
      // 有上次成功读数就带上「上次 N%」，绝不留空白。
      const reason = String(magpieSrc.error || 'error')
      const failText = lastPct !== null ? `GPT: 上次 ${lastPct}%（拉取失败）` : 'GPT: 拉取失败'
      const text = sprintActive ? `冲刺${sprintProvider} · ${failText}` : failText
      const lastStr = lastPct !== null ? ` · 上次 ${lastPct}%（${formatShortTime(lastGpt.captured_at)}）` : ''
      return {
        text: text.slice(0, 64),
        tone: 'warning',
        tooltip: `Magpie GPT 额度拉取失败（${reason}）${lastStr} · 点面板「刷新额度」重试${budgetPart}`.slice(0, 256)
      }
    }
    const lastHint = lastPct !== null ? `上次 ${lastPct}%（${formatShortTime(lastGpt.captured_at)}）· ` : ''
    return {
      text: sprintActive ? `冲刺${sprintProvider} · GPT 待刷新` : 'GPT: 待刷新',
      tone: 'neutral',
      tooltip: `Magpie GPT 额度未采集 · ${lastHint}点击打开 Quota Router 面板（0 Token）${budgetPart}`.slice(0, 256)
    }
  }

  const wRem = Math.round(Number(solWeekly.remaining_percent))
  const effectiveFloor = Number(solRow.dynamic_floor ?? gptThreshold)
  const h5HardFloor = Number(rp.short_window_min_remaining_percent ?? 2)
  const h5Rem = sol5h && sol5h.remaining_percent != null ? Number(sol5h.remaining_percent) : null
  const h5Part = h5Rem != null ? ` · 5h ${Math.round(h5Rem)}%` : ''
  const unavailable = wRem < effectiveFloor || (h5Rem != null && h5Rem <= h5HardFloor)
  const baseText = unavailable ? `GPT 周${wRem}% · 不可用` : `GPT 周${wRem}%${h5Part}`
  const text = sprintActive ? `冲刺${sprintProvider} · ${baseText}` : baseText
  const tone = unavailable ? 'danger' : (sprintActive ? 'warning' : wRem < 30 ? 'warning' : 'success')

  const resetStr = formatShortTime(solWeekly.reset_at)
  const gemStr = gemWeekly && gemWeekly.remaining_percent != null ? ` | Gemini 周${Math.round(Number(gemWeekly.remaining_percent))}%` : ''
  const timeStr = genTime ? ` | 更新 ${genTime}` : ''
  const sprintStr = sprintActive ? ` | ⚡冲刺 ${sprintProvider}${db?.sprint_reset_at ? ` 重置 ${formatShortTime(db.sprint_reset_at)}` : ''}` : ''
  const tooltip = `GPT 周余量 ${wRem}%${h5Part}${resetStr ? `（重置 ${resetStr}）` : ''}${unavailable ? ` < 动态底线 ${effectiveFloor}%` : ''}${budgetPart}${sprintStr}${gemStr}${timeStr} · 点击打开面板`

  return { text: text.slice(0, 64), tone, tooltip: tooltip.slice(0, 256) }
}

export default function activate(orca) {
  logLine = (msg) => {
    try {
      orca.log(msg)
    } catch {
      /* logging must never break a refresh */
    }
  }
  let refreshingQuota = null
  let scanningBots = null
  let scanningModelChats = null
  let switchingChats = null
  let scanningQueues = null
  let clearingQueues = null

  async function pushStatusBar(state) {
    if (!orca.host.has('statusBar.update')) return
    const bar = summarizeStatusBar(state)
    try {
      await orca.host.call('statusBar.update', {
        id: 'route',
        text: bar.text,
        icon: 'zap',
        tone: bar.tone,
        tooltip: bar.tooltip
      })
    } catch (err) {
      orca.log(`statusBar.update failed: ${cleanError(err)}`)
    }
  }

  async function refreshQuota() {
    if (refreshingQuota) return refreshingQuota
    refreshingQuota = (async () => {
      await runPython('collect_quota.py', ['--out', QUOTA_OUT], 180_000)
      const state = await loadState()
      await pushStatusBar(state)
      orca.panels.post('qr.updated', state)
      return state
    })().finally(() => {
      refreshingQuota = null
    })
    return refreshingQuota
  }

  async function scanBots() {
    if (scanningBots) return scanningBots
    scanningBots = (async () => {
      await runPython('supervise_bots.py', ['--out', SUPERVISE_OUT], 180_000)
      const state = await loadState()
      orca.panels.post('qr.updated', state)
      return state
    })().finally(() => {
      scanningBots = null
    })
    return scanningBots
  }

  async function scanModelChats() {
    if (scanningModelChats) return scanningModelChats
    scanningModelChats = (async () => {
      await runPython('scan_model_chats.py', ['scan', '--out', MODEL_CHATS_OUT], 120_000)
      const state = await loadState()
      orca.panels.post('qr.updated', state)
      return state
    })().finally(() => {
      scanningModelChats = null
    })
    return scanningModelChats
  }

  async function batchSwitchChats(input) {
    if (switchingChats) {
      throw Object.assign(new Error('已有批量切换任务正在进行中，请稍候'), { code: 'busy' })
    }
    const target = typeof input?.target === 'string' ? input.target.trim().toLowerCase() : ''
    if (!['gemini', 'neon', 'gpt', 'sol', 'claude', 'lite', 'free', 'dsh'].includes(target)) {
      throw Object.assign(new Error('目标仅支持 gemini、gpt、claude、lite、free 或 dsh'), { code: 'invalid_params' })
    }
    const ownerApproved = input?.ownerApproved === true
    const sessionIds = Array.isArray(input?.sessionIds)
      ? input.sessionIds.map((s) => String(s || '').trim()).filter(Boolean)
      : []
    const fromFamily = typeof input?.fromFamily === 'string' ? input.fromFamily.trim().toLowerCase() : ''
    if (target === 'claude' && !ownerApproved) {
      throw Object.assign(new Error('切换到 Claude 属于手动专属操作，需要显式确认'), { code: 'invalid_params' })
    }
    if (target === 'claude' && sessionIds.length === 0) {
      throw Object.assign(new Error('禁止按家族全量切往 Claude，请先勾选具体聊天'), { code: 'invalid_params' })
    }
    if (sessionIds.length === 0 && !['gpt', 'gemini', 'claude', 'dsh', 'lite', 'free'].includes(fromFamily)) {
      throw Object.assign(new Error('请先勾选聊天或指定切换来源家族'), { code: 'invalid_params' })
    }

    const args = ['batch-switch', '--to', target]
    if (ownerApproved) args.push('--owner-approved')
    if (sessionIds.length > 0) {
      args.push('--sessions', sessionIds.join(','))
    } else {
      args.push('--from-family', fromFamily)
    }

    switchingChats = (async () => {
      const out = await runPython('scan_model_chats.py', args, 600_000)
      const switchResult = JSON.parse(out)
      // Re-scan live models after batch switch so panel immediately reflects updated state.
      await runPython('scan_model_chats.py', ['scan', '--out', MODEL_CHATS_OUT], 120_000)
      const state = await loadState()
      orca.panels.post('qr.updated', state)
      return { switchResult, state }
    })().finally(() => {
      switchingChats = null
    })
    return switchingChats
  }

  orca.panels.handle('qr.state', async () => {
    const state = await loadState()
    await pushStatusBar(state)
    return state
  })

  orca.panels.handle('qr.refreshQuota', async () => refreshQuota())

  orca.panels.handle('qr.scanBots', async () => scanBots())

  async function scanFailedQueues() {
    if (scanningQueues) return scanningQueues
    scanningQueues = (async () => {
      await runPython('manage_queues.py', ['scan', '--out', FAILED_QUEUES_OUT], 120_000)
      const state = await loadState()
      orca.panels.post('qr.updated', state)
      return state
    })().finally(() => {
      scanningQueues = null
    })
    return scanningQueues
  }

  async function clearFailedQueues(input) {
    if (clearingQueues) {
      throw Object.assign(new Error('正在清理失败队列，请稍候'), { code: 'busy' })
    }
    const sessionIds = Array.isArray(input?.sessionIds)
      ? input.sessionIds.map((s) => String(s || '').trim()).filter(Boolean)
      : []
    const allFailed = Boolean(input?.allFailed)
    if (sessionIds.length === 0 && !allFailed) {
      throw Object.assign(new Error('缺少 sessionIds 或 allFailed 参数'), { code: 'invalid_params' })
    }
    const args = ['clear']
    if (sessionIds.length > 0) args.push('--sessions', sessionIds.join(','))
    else args.push('--all-failed')

    clearingQueues = (async () => {
      const out = await runPython('manage_queues.py', args, 120_000)
      const clearResult = JSON.parse(out)
      await runPython('manage_queues.py', ['scan', '--out', FAILED_QUEUES_OUT], 120_000)
      const state = await loadState()
      orca.panels.post('qr.updated', state)
      return { clearResult, state }
    })().finally(() => {
      clearingQueues = null
    })
    return clearingQueues
  }

  orca.panels.handle('qr.scanModelChats', async () => scanModelChats())

  orca.panels.handle('qr.batchSwitchChats', async (input) => batchSwitchChats(input))

  orca.panels.handle('qr.scanFailedQueues', async () => scanFailedQueues())

  orca.panels.handle('qr.clearFailedQueues', async (input) => clearFailedQueues(input))

  orca.panels.handle('qr.contextLevels', async (input) => {
    const bot = typeof input?.bot === 'string' ? input.bot.trim() : ''
    const args = ['levels']
    if (bot) args.push('--bot', bot)
    const out = await runPython('rollover_analysis.py', args, 180_000)
    return JSON.parse(out)
  })

  orca.panels.handle('qr.inspectChat', async (input) => {
    const sessionId = typeof input?.sessionId === 'string' ? input.sessionId.trim() : ''
    if (!sessionId) {
      throw Object.assign(new Error('缺少 sessionId'), { code: 'invalid_params' })
    }
    const out = await runPython('switch_chat.py', ['inspect', '--session', sessionId], 45_000)
    return JSON.parse(out)
  })

  orca.panels.handle('qr.openChat', async (input) => {
    const chatId = typeof input?.chatId === 'string' ? input.chatId.trim() : ''
    const bot = typeof input?.bot === 'string' ? input.bot.trim() : ''
    if (!chatId) {
      throw Object.assign(new Error('缺少 chatId'), { code: 'invalid_params' })
    }
    const args = ['bot', 'chats', 'open', chatId, '--focus', '--json']
    if (bot) args.push('--bot', bot)
    const out = await runOrca(args, 20_000)
    return JSON.parse(out)
  })

  orca.panels.handle('qr.saveQuota', async (input) => {
    const neon = Number(input?.neonWeekly)
    const sol = Number(input?.solWeekly)
    if (!Number.isFinite(neon) || neon < 0 || neon > 100 || !Number.isFinite(sol) || sol < 0 || sol > 100) {
      throw Object.assign(new Error('阈值必须是 0–100 之间的数字'), { code: 'invalid_params' })
    }
    await runPython('configure_router.py', [
      'set-quota',
      '--neon-20x-weekly', String(neon),
      '--gpt-pro-weekly', String(sol)
    ], 30_000)
    const state = await loadState()
    orca.panels.post('qr.updated', state)
    return state
  })

  orca.panels.handle('qr.savePremiumPolicy', async (input) => {
    const mode = typeof input?.mode === 'string' ? input.mode.trim().toLowerCase() : ''
    if (!['suggest', 'auto', 'off'].includes(mode)) {
      throw Object.assign(new Error('顶配升档模式仅支持 suggest、auto 或 off'), { code: 'invalid_params' })
    }
    await runPython('configure_router.py', ['set-premium-mode', '--mode', mode], 30_000)
    const state = await loadState()
    orca.panels.post('qr.updated', state)
    return state
  })

  orca.panels.handle('qr.saveLayers', async (input) => {
    const layers = Array.isArray(input?.updates) ? input.updates : []
    if (layers.length === 0) {
      throw Object.assign(new Error('缺少分层配置参数'), { code: 'invalid_params' })
    }
    for (const item of layers) {
      const args = ['set-layer', String(item.layer)]
      if (item.choice) args.push('--choice', String(item.choice))
      if (item.defaultChoice) args.push('--set-default-choice', String(item.defaultChoice))
      if (typeof item.redirectDshToHelium === 'boolean') {
        args.push('--redirect-dsh-to-helium', item.redirectDshToHelium ? 'true' : 'false')
      }
      if (item.agent) args.push('--agent', String(item.agent))
      if (item.model) args.push('--model', String(item.model))
      if (item.effort) args.push('--effort', String(item.effort))
      if (typeof item.enabled === 'boolean') {
        args.push('--enabled', item.enabled ? 'true' : 'false')
      }
      await runPython('configure_router.py', args, 30_000)
    }
    const state = await loadState()
    orca.panels.post('qr.updated', state)
    return state
  })

  orca.commands.register('open', async () => {
    try {
      await runOrca(['plugin', 'open', 'local.quota-router', '--panel', 'quota-router'], 15_000)
      return '已打开 Quota Router 面板。'
    } catch (err) {
      orca.log(`plugin open failed: ${cleanError(err)}`)
      if (orca.host.has('commands.run')) {
        await orca.host.call('commands.run', { action: 'sidebar.right.toggle' })
      }
      return 'Quota Router 位于右侧边栏。'
    }
  })

  orca.commands.register('refresh', async () => {
    const state = await refreshQuota()
    return summarizeStatusBar(state).text
  })

  let autoTimer = null
  let autoRunning = false

  async function runAutoRolloverCycle() {
    if (autoRunning) return
    autoRunning = true
    try {
      const cfg = await readJsonSafe(CONFIG_FILE)
      if (cfg?.auto_rollover?.enabled === false) return
      const out = await runPython('rollover_analysis.py', ['auto'], 180_000)
      const res = JSON.parse(out)
      if (Array.isArray(res?.triggered) && res.triggered.length > 0) {
        orca.log(`auto-rollover triggered: ${res.triggered.map((t) => `${t.bot}:${t.layer}`).join(', ')}`)
      }
    } catch (err) {
      orca.log(`auto-rollover failed: ${cleanError(err)}`)
    } finally {
      autoRunning = false
    }
  }

  function scheduleAutoRollover(delayMs) {
    autoTimer = setTimeout(async () => {
      await runAutoRolloverCycle()
      const cfg = await readJsonSafe(CONFIG_FILE)
      const mins = Math.max(15, Number(cfg?.auto_rollover?.interval_minutes ?? 120))
      scheduleAutoRollover(mins * 60 * 1000)
    }, delayMs)
  }

  let quotaTimer = null

  function scheduleQuotaRefresh(delayMs) {
    quotaTimer = setTimeout(async () => {
      try {
        await refreshQuota()
      } catch (err) {
        orca.log(`auto quota refresh failed: ${cleanError(err)}`)
      }
      scheduleQuotaRefresh(15 * 60 * 1000)
    }, delayMs)
  }

  const initTimer = setTimeout(() => {
    void loadState().then(async (state) => {
      await pushStatusBar(state)
      const genAt = state?.quota?.generated_at ? Date.parse(state.quota.generated_at) : 0
      const ageMs = genAt ? Date.now() - genAt : Infinity
      scheduleQuotaRefresh(ageMs > 10 * 60 * 1000 ? 4000 : 15 * 60 * 1000)
    }).catch((err) => {
      orca.log(`init loadState failed: ${cleanError(err)}`)
      scheduleQuotaRefresh(10_000)
    })
  }, 800)

  // First silent 0-token watermark check 3 minutes after plugin start, then every interval_minutes (default 120m).
  scheduleAutoRollover(3 * 60 * 1000)

  stopTimer = () => {
    clearTimeout(initTimer)
    if (quotaTimer) clearTimeout(quotaTimer)
    quotaTimer = null
    if (autoTimer) clearTimeout(autoTimer)
    autoTimer = null
  }
}

export function deactivate() {
  stopTimer?.()
  stopTimer = null
}
