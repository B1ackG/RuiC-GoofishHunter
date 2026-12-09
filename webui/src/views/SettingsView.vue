<script setup lang="ts">
import { computed, onBeforeUnmount, reactive, ref, watch } from 'vue'
import { RouterLink } from 'vue-router'
import {
  getAccounts,
  getLoginStatus,
  getSettings,
  importLogin,
  putSettings,
  restartService,
  startLogin,
  waitUntilHealthy,
  type Account,
  type ImportResult,
  type SettingsResult,
} from '../api'
import { errorMessage, useAsyncData } from '../lib/useAsync'
import { accountStatusInfo, fmtStamp } from '../lib/format'
import { toast } from '../lib/toast'
import FormField from '../components/FormField.vue'
import Icon from '../components/Icon.vue'
import InlineNote from '../components/InlineNote.vue'
import PageHeader from '../components/PageHeader.vue'
import SelectField from '../components/SelectField.vue'
import Skeleton from '../components/Skeleton.vue'
import StateBlock from '../components/StateBlock.vue'
import Toggle from '../components/Toggle.vue'

const {
  data: settingsData,
  loading: settingsLoading,
  error: settingsError,
  reload: reloadSettings,
} = useAsyncData<SettingsResult>(() => getSettings())
const {
  data: accountList,
  loading: accountsLoading,
  error: accountsError,
  reload: reloadAccounts,
} = useAsyncData<Account[]>(() => getAccounts())

const form = reactive<Record<string, string>>({})
const channels = ref<string[]>([])
const hasLlmKey = ref(false)
const hasTelegramToken = ref(false)
const hasSearchKey = ref(false)

const loginPhase = reactive<Record<string, { phase: 'idle' | 'waiting' | 'ok' | 'error'; message: string }>>({})
const newAccountName = ref('default')
const importAccount = ref('')
const importPath = ref('')
const importing = ref(false)
const importNote = ref<{ tone: 'ok' | 'error'; text: string } | null>(null)
const restarting = ref(false)

const timers = new Set<number>()

function later(callback: () => void, delay: number): void {
  const id = window.setTimeout(() => {
    timers.delete(id)
    callback()
  }, delay)
  timers.add(id)
}

const defaults: Record<string, string> = {
  notify_channels: '',
  ntfy_url: '',
  bark_url: '',
  telegram_token: '',
  telegram_chat: '',
  webhook_url: '',
  wecom_url: '',
  quiet_hours: '23:30-08:00',
  llm_enabled: '1',
  llm_auto: '0',
  llm_gate_alerts: '1',
  llm_competitor_n: '6',
  llm_vision_enabled: '1',
  llm_max_images: '3',
  search_enabled: '1',
  search_provider: 'deepseek',
  search_max_results: '5',
  contact_enabled: '0',
  chat_monitor_enabled: '1',
  chat_monitor_interval_sec: '300',
  chat_monitor_max_conversations: '10',
  chat_monitor_lookback_hours: '72',
  chat_auto_reply_enabled: '1',
  chat_auto_send_enabled: '0',
  chat_auto_send_min_score: '85',
  chat_auto_send_require_buy: '1',
  chat_auto_send_daily_limit: '10',
  chat_auto_send_interval_sec: '300',
  chat_greeting_template: '',
  chat_reply_style: '',
  llm_base_url: 'https://api.deepseek.com',
  llm_model: 'deepseek-flash',
  llm_top_n: '8',
  min_samples: '4',
}

watch(
  settingsData,
  (value) => {
    if (!value) return
    for (const key of Object.keys(defaults)) {
      const raw = (value as Record<string, unknown>)[key]
      form[key] = typeof raw === 'string' ? raw : defaults[key]
    }
    channels.value = (form.notify_channels || '')
      .split(',')
      .map((name) => name.trim())
      .filter(Boolean)
    hasLlmKey.value = value.has_llm_key === true
    hasTelegramToken.value = value.has_telegram_token === true
    hasSearchKey.value = value.has_search_key === true
    form.llm_api_key = ''
    form.telegram_token = ''
    form.search_api_key = ''
  },
  { immediate: true },
)

watch(
  accountList,
  (list) => {
    if (!list || list.length === 0) {
      importAccount.value = ''
      return
    }
    if (!list.some((account) => account.name === importAccount.value)) {
      importAccount.value = list[0].name
    }
  },
  { immediate: true },
)

const accountOptions = computed(() => {
  const list = accountList.value ?? []
  if (list.length === 0) return [{ value: '', label: '先建一个账号' }]
  return list.map((account) => ({ value: account.name, label: account.name }))
})

const channelDefs = [
  { value: 'ntfy', label: 'ntfy', hint: '推到 ntfy 主题，手机即时收到' },
  { value: 'bark', label: 'Bark', hint: 'iPhone 通知，填 Bark 地址' },
  { value: 'telegram', label: 'Telegram', hint: '机器人 Token + Chat ID' },
  { value: 'wecom', label: '企业微信', hint: '群机器人 webhook 地址' },
  { value: 'webhook', label: 'Webhook', hint: '自定义地址，POST 一条消息' },
]

const providerOptions = [
  { value: 'deepseek', label: 'DeepSeek 官方搜索（复用 AI Key）' },
  { value: 'bocha', label: '博查（中文电商）' },
  { value: 'tavily', label: 'Tavily' },
  { value: 'serper', label: 'Serper（Google）' },
]

const isDeepSeekProvider = computed(() => form.search_provider === 'deepseek')
const deepSeekBaseOk = computed(() =>
  /deepseek\.com/i.test(form.llm_base_url || 'https://api.deepseek.com'),
)
const needSearchKey = computed(() => !isDeepSeekProvider.value)

const noChannel = computed(() => channels.value.length === 0)
const quietHours = computed(() => form.quiet_hours || '23:30-08:00')

function toggleChannel(name: string): void {
  channels.value = channels.value.includes(name)
    ? channels.value.filter((channel) => channel !== name)
    : [...channels.value, name]
}

function chipClass(tone: string): string {
  if (tone === 'jade') return 'border-jade/50 text-jade'
  if (tone === 'red') return 'border-red/50 text-red'
  if (tone === 'ochre') return 'border-ochre/50 text-ochre'
  return 'border-line text-muted'
}

async function saveBlock(label: string, keys: string[], extra: Record<string, string> = {}): Promise<void> {
  const values: Record<string, string> = { ...extra }
  for (const key of keys) {
    const value = form[key] ?? ''
    if (key === 'llm_api_key' && !value.trim()) continue
    if (key === 'telegram_token' && !value.trim()) continue
    if (key === 'search_api_key' && !value.trim()) continue
    values[key] = value
  }
  try {
    await putSettings(values)
    await reloadSettings()
    toast.success(`${label}已保存`)
  } catch (problem) {
    toast.error(errorMessage(problem))
  }
}

function reloadAll(): void {
  void reloadSettings()
  void reloadAccounts()
}

function saveNotify(): Promise<void> {
  return saveBlock('通知设置', ['ntfy_url', 'bark_url', 'telegram_token', 'telegram_chat', 'wecom_url', 'webhook_url', 'quiet_hours'], {
    notify_channels: channels.value.join(','),
  })
}

function saveAi(): Promise<void> {
  return saveBlock('AI 设置', ['llm_enabled', 'llm_auto', 'llm_gate_alerts', 'llm_competitor_n',
    'llm_vision_enabled', 'llm_max_images', 'llm_base_url', 'llm_model', 'llm_api_key',
    'llm_top_n', 'min_samples', 'contact_enabled', 'search_enabled', 'search_provider',
    'search_max_results', 'search_api_key'])
}

function setLlmEnabled(value: boolean): void {
  form.llm_enabled = value ? '1' : '0'
}

function setLlmAuto(value: boolean): void {
  form.llm_auto = value ? '1' : '0'
}

function setLlmVision(value: boolean): void {
  form.llm_vision_enabled = value ? '1' : '0'
}

function setSearchEnabled(value: boolean): void {
  form.search_enabled = value ? '1' : '0'
}

// 门控影响「会不会收到推送」，和写操作开关一样拨动即存，避免以为开了其实没保存
const gateSaving = ref(false)

async function setLlmGate(value: boolean): Promise<void> {
  if (gateSaving.value) return
  const previous = form.llm_gate_alerts
  form.llm_gate_alerts = value ? '1' : '0'
  gateSaving.value = true
  try {
    await putSettings({ llm_gate_alerts: form.llm_gate_alerts })
    toast.success(value ? '已开启：AI 判定放弃时不推送' : '已关闭 AI 推送门控')
  } catch (problem) {
    form.llm_gate_alerts = previous
    toast.error(errorMessage(problem))
  } finally {
    gateSaving.value = false
  }
}

// 写操作的开关不能等「保存 AI 设置」：拨一下就落库，失败再拨回去
const contactSaving = ref(false)

async function setContactEnabled(value: boolean): Promise<void> {
  if (contactSaving.value) return
  const previous = form.contact_enabled
  form.contact_enabled = value ? '1' : '0'
  contactSaving.value = true
  try {
    await putSettings({ contact_enabled: form.contact_enabled })
    toast.success(value ? '已开启「允许给卖家发消息」' : '已关闭「允许给卖家发消息」')
  } catch (problem) {
    form.contact_enabled = previous
    toast.error(errorMessage(problem))
  } finally {
    contactSaving.value = false
  }
}

function saveChat(): Promise<void> {
  return saveBlock('会话设置', [
    'chat_monitor_interval_sec',
    'chat_monitor_max_conversations',
    'chat_monitor_lookback_hours',
    'chat_auto_send_min_score',
    'chat_auto_send_require_buy',
    'chat_auto_send_daily_limit',
    'chat_auto_send_interval_sec',
    'chat_greeting_template',
    'chat_reply_style',
  ])
}

const chatToggleSaving = ref(false)
async function setChatToggle(key: string, value: boolean): Promise<void> {
  if (chatToggleSaving.value) return
  const previous = form[key]
  form[key] = value ? '1' : '0'
  chatToggleSaving.value = true
  try {
    await putSettings({ [key]: form[key] })
    toast.success(value ? '已开启' : '已关闭')
  } catch (problem) {
    form[key] = previous
    toast.error(errorMessage(problem))
  } finally {
    chatToggleSaving.value = false
  }
}

function phaseTone(phase: string): 'ok' | 'error' | 'info' {
  if (phase === 'ok') return 'ok'
  if (phase === 'error') return 'error'
  return 'info'
}

async function startAccountLogin(name: string): Promise<void> {
  const target = name.trim()
  if (!target) return
  loginPhase[target] = { phase: 'waiting', message: '正在打开登录窗口…' }
  try {
    const result = await startLogin(target)
    if (!result.started) {
      loginPhase[target] = { phase: 'waiting', message: result.reason || '已经有一个登录窗口在等扫码' }
    }
    await reloadAccounts()
    await pollLogin(target)
  } catch (problem) {
    loginPhase[target] = { phase: 'error', message: errorMessage(problem) }
  }
}

async function pollLogin(name: string, startedAt = Date.now()): Promise<void> {
  if (Date.now() - startedAt > 5 * 60 * 1000) {
    loginPhase[name] = { phase: 'error', message: '等了 5 分钟没等到登录。关掉浏览器窗口，再点一次「打开登录窗口」。' }
    return
  }
  try {
    const state = await getLoginStatus(name)
    if (state.pending) {
      loginPhase[name] = { phase: 'waiting', message: state.detail || '等待扫码' }
      later(() => void pollLogin(name, startedAt), 2500)
      return
    }
    if (state.logged_in) {
      loginPhase[name] = { phase: 'ok', message: '登录成功，登录态已保存到本机' }
      toast.success(`「${name}」登录成功，登录态已保存`)
      await reloadAccounts()
      return
    }
    loginPhase[name] = { phase: 'idle', message: state.detail || '还没登录，再扫码一次' }
    await reloadAccounts()
  } catch (problem) {
    loginPhase[name] = { phase: 'error', message: errorMessage(problem) }
  }
}

async function doImport(): Promise<void> {
  const name = importAccount.value
  const path = importPath.value.trim()
  if (!name || !path) return
  importing.value = true
  importNote.value = null
  try {
    const result: ImportResult = await importLogin(name, path)
    importNote.value = {
      tone: result.logged_in ? 'ok' : 'error',
      text: result.logged_in
        ? `导入了 ${result.imported} 条 cookie，校验通过`
        : `导入了 ${result.imported} 条 cookie，但校验没过：${result.detail || '仍然不是登录状态'}`,
    }
    if (result.logged_in) toast.success('旧登录态已导入，校验通过')
    else toast.error('登录态导入了，但校验没过')
    await reloadAccounts()
  } catch (problem) {
    importNote.value = { tone: 'error', text: errorMessage(problem) }
  } finally {
    importing.value = false
  }
}

async function restartHunter(): Promise<void> {
  if (restarting.value) return
  restarting.value = true
  toast.info('正在重启服务，页面会停一两秒')
  try {
    await restartService()
  } catch {
    // 进程已经在关，连不上是正常的
  }
  const ok = await waitUntilHealthy()
  if (ok) {
    toast.success('服务已重启')
    window.location.reload()
    return
  }
  restarting.value = false
  toast.error('重启超时。到终端里看一眼，或手动 python -m hunter serve')
}

onBeforeUnmount(() => {
  for (const id of timers) window.clearTimeout(id)
  timers.clear()
})
</script>

<template>
  <div class="max-w-[1040px]">
    <PageHeader title="设置" subtitle="账号、通知、AI 与阈值。所有内容都只写进本机数据库。">
      <template #actions>
        <button type="button" class="btn btn-ghost" @click="reloadAll">
          <Icon name="refresh" :size="13" /> 重新读取
        </button>
      </template>
    </PageHeader>

    <div v-if="settingsLoading && !settingsData" class="mt-6 space-y-5">
      <div v-for="index in 3" :key="index" class="space-y-3 border-b border-line pb-6">
        <Skeleton width="8rem" height="1rem" />
        <Skeleton width="60%" height="0.7rem" />
        <Skeleton width="100%" height="2.25rem" />
        <Skeleton width="70%" height="0.7rem" />
      </div>
    </div>

    <StateBlock
      v-else-if="settingsError && !settingsData"
      kind="error"
      title="设置没读出来"
      :description="settingsError"
      class="mt-5"
    >
      <button type="button" class="btn btn-ghost" @click="reloadSettings()">重试</button>
    </StateBlock>

    <template v-else>
      <section class="surface-card mt-4 p-5 lg:p-6">
        <div class="flex flex-wrap items-end justify-between gap-3">
          <div>
            <h2 class="font-display text-[17px] font-semibold text-ink">本机服务</h2>
            <p class="mt-1 max-w-[62ch] text-[11.5px] leading-relaxed text-ink-2">
              Python 代码改过之后必须重启才会生效。点一下会关掉当前进程再拉起来，浏览器登录态还在。
            </p>
          </div>
          <button
            type="button"
            class="btn btn-primary"
            :disabled="restarting"
            @click="restartHunter"
          >
            <Icon :name="restarting ? 'loader' : 'refresh'" :size="13" :class="restarting ? 'spin' : ''" />
            {{ restarting ? '正在重启…' : '重启服务' }}
          </button>
        </div>
      </section>

      <section class="surface-card mt-4 p-5 lg:p-6">
        <div class="flex flex-wrap items-end justify-between gap-3">
          <div>
            <h2 class="font-display text-[17px] font-semibold text-ink">闲鱼账号</h2>
            <p class="mt-1 text-[11.5px] leading-relaxed text-ink-2">
              扫码一次，登录态存在本机的 profile 目录里。失效了再点一次就行。
            </p>
          </div>
        </div>

        <div v-if="accountsLoading && !accountList" class="mt-4 space-y-3">
          <Skeleton width="100%" height="3rem" />
          <Skeleton width="100%" height="3rem" />
        </div>

        <StateBlock
          v-else-if="accountsError && !accountList"
          kind="error"
          title="账号列表没读出来"
          :description="accountsError"
          class="mt-4"
        >
          <button type="button" class="btn btn-ghost" @click="reloadAccounts()">重试</button>
        </StateBlock>

        <div v-else-if="(accountList ?? []).length === 0" class="mt-4">
          <StateBlock
            title="还没有闲鱼账号"
            description="填一个账号名（只是本地标签，比如 default），点「打开登录窗口」，在弹出的浏览器里扫码。登录成功后账号会出现在下面。"
          >
            <input v-model="newAccountName" class="field w-[180px]" placeholder="default" aria-label="新账号名" />
            <button
              type="button"
              class="btn btn-primary"
              @click="startAccountLogin(newAccountName)"
            >
              <Icon v-if="loginPhase[newAccountName]?.phase === 'waiting'" name="loader" :size="13" class="spin" />
              <Icon v-else-if="loginPhase[newAccountName]?.phase === 'ok'" name="check" :size="13" />
              <Icon v-else name="scan" :size="13" />
              {{
                loginPhase[newAccountName]?.phase === 'waiting'
                  ? '重新打开窗口'
                  : loginPhase[newAccountName]?.phase === 'ok'
                    ? '已登录'
                    : '打开登录窗口'
              }}
            </button>
          </StateBlock>
          <div v-if="loginPhase[newAccountName]" class="mt-3">
            <InlineNote :tone="phaseTone(loginPhase[newAccountName]?.phase ?? 'idle')">
              {{ loginPhase[newAccountName]?.message }}
            </InlineNote>
          </div>
        </div>

        <template v-else>
          <div class="mt-3 border-t border-line">
            <div
              v-for="account in accountList ?? []"
              :key="account.id"
              class="flex flex-wrap items-start justify-between gap-3 border-b border-line/70 py-3.5"
            >
              <div class="min-w-0">
                <div class="flex flex-wrap items-center gap-2">
                  <span class="text-[13px] text-ink">{{ account.name }}</span>
                  <span
                    class="rounded-full border px-2 py-[2px] text-[10px] leading-none"
                    :class="chipClass(accountStatusInfo(account.status, account.logged_in).tone)"
                  >
                    {{ accountStatusInfo(account.status, account.logged_in).label }}
                  </span>
                  <span v-if="account.has_state" class="text-[10px] text-muted">登录态文件已存</span>
                </div>
                <p class="mt-1 text-[10.5px] leading-relaxed text-muted">
                  {{ account.last_ok_at ? `上次成功登录 ${fmtStamp(account.last_ok_at)}` : '还没成功登录过' }}
                  <span v-if="account.last_error" class="text-red"> · {{ account.last_error }}</span>
                </p>
                <div v-if="loginPhase[account.name]" class="mt-2">
                  <InlineNote :tone="phaseTone(loginPhase[account.name]?.phase ?? 'idle')">
                    {{ loginPhase[account.name]?.message }}
                  </InlineNote>
                </div>
              </div>
              <button
                type="button"
                class="btn btn-ghost btn-sm h-8"
                @click="startAccountLogin(account.name)"
              >
                <Icon v-if="loginPhase[account.name]?.phase === 'waiting'" name="loader" :size="12" class="spin" />
                <Icon v-else-if="loginPhase[account.name]?.phase === 'ok'" name="check" :size="12" class="text-jade" />
                <Icon v-else name="scan" :size="12" />
                {{
                  loginPhase[account.name]?.phase === 'waiting'
                    ? '重新打开窗口'
                    : loginPhase[account.name]?.phase === 'ok'
                      ? '已登录'
                      : '打开登录窗口'
                }}
              </button>
            </div>
          </div>

          <div class="mt-4 flex flex-wrap items-center gap-2">
            <span class="text-[11px] text-ink-2">再加一个账号：</span>
            <input v-model="newAccountName" class="field h-8 w-[160px]" placeholder="账号名" aria-label="新账号名" />
            <button
              type="button"
              class="btn btn-ghost btn-sm h-8"
              :disabled="loginPhase[newAccountName]?.phase === 'waiting'"
              @click="startAccountLogin(newAccountName)"
            >
              <Icon name="plus" :size="12" /> 打开登录窗口
            </button>
          </div>

          <div class="mt-6 border-t border-line pt-4">
            <h3 class="text-[12px] text-ink">导入旧登录态</h3>
            <p class="mt-1 text-[11px] leading-relaxed text-ink-2">
              从浏览器插件导出的 JSON 快照；导入后会立刻校验一次。
            </p>
            <div class="mt-2.5 flex flex-wrap items-center gap-2">
              <div class="w-[150px]">
                <SelectField v-model="importAccount" :options="accountOptions" small aria-label="导入到哪个账号" />
              </div>
              <input
                v-model="importPath"
                class="field h-8 min-w-[240px] flex-1 font-mono text-[11.5px]"
                placeholder="/Users/you/states/default.json"
                aria-label="旧登录态文件路径"
              />
              <button
                type="button"
                class="btn btn-ghost btn-sm h-8"
                :disabled="importing || !importAccount || !importPath.trim()"
                @click="doImport"
              >
                <Icon name="download" :size="12" /> {{ importing ? '导入中…' : '导入' }}
              </button>
            </div>
            <div v-if="importNote" class="mt-2">
              <InlineNote :tone="importNote.tone">{{ importNote.text }}</InlineNote>
            </div>
          </div>
        </template>
      </section>

      <section class="surface-card mt-4 p-5 lg:p-6">
        <div class="flex flex-wrap items-end justify-between gap-3">
          <div>
            <h2 class="font-display text-[17px] font-semibold text-ink">通知</h2>
            <p class="mt-1 text-[11.5px] leading-relaxed text-ink-2">
              只有过线的商品才推。静默时段内只落站内账本，不推手机。
            </p>
          </div>
        </div>

        <div class="mt-4 grid gap-2 sm:grid-cols-2">
          <button
            v-for="channel in channelDefs"
            :key="channel.value"
            type="button"
            role="checkbox"
            :aria-checked="channels.includes(channel.value)"
            class="flex items-start gap-2.5 rounded-[10px] border border-line px-3 py-3 text-left transition-colors duration-150 hover:bg-paper-2"
            :class="channels.includes(channel.value) ? 'bg-paper-2/60' : ''"
            @click="toggleChannel(channel.value)"
          >
            <span
              class="mt-[1px] flex h-[16px] w-[16px] shrink-0 items-center justify-center rounded-[5px] border"
              :class="
                channels.includes(channel.value)
                  ? 'border-ink bg-ink text-paper'
                  : 'border-line text-transparent'
              "
            >
              <Icon name="check" :size="10" />
            </span>
            <span class="min-w-0">
              <span class="block text-[12px] leading-none text-ink">{{ channel.label }}</span>
              <span class="mt-1 block text-[10.5px] leading-snug text-muted">{{ channel.hint }}</span>
            </span>
          </button>
        </div>

        <p v-if="noChannel" class="mt-2.5">
          <InlineNote tone="muted">一个渠道都没勾：过线的商品只会落在本站账本里，不会推手机。</InlineNote>
        </p>

        <div class="mt-4 grid gap-4 sm:grid-cols-2">
          <FormField v-if="channels.includes('ntfy')" label="ntfy 地址">
            <input v-model="form.ntfy_url" class="field font-mono text-[12px]" placeholder="https://ntfy.sh/your-topic" />
          </FormField>
          <FormField v-if="channels.includes('bark')" label="Bark 地址">
            <input v-model="form.bark_url" class="field font-mono text-[12px]" placeholder="https://api.day.app/your-key" />
          </FormField>
          <FormField v-if="channels.includes('wecom')" label="企业微信 webhook" class="sm:col-span-2">
            <input v-model="form.wecom_url" class="field font-mono text-[12px]" placeholder="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=..." />
          </FormField>
          <FormField v-if="channels.includes('webhook')" label="Webhook 地址" class="sm:col-span-2">
            <input v-model="form.webhook_url" class="field font-mono text-[12px]" placeholder="https://example.com/hook" />
          </FormField>

          <template v-if="channels.includes('telegram')">
            <FormField label="Bot Token" :help="hasTelegramToken ? '已保存；留空表示不改' : 'BotFather 给的那串 Token'">
              <input
                v-model="form.telegram_token"
                type="password"
                class="field font-mono text-[12px]"
                :placeholder="hasTelegramToken ? '已保存（留空不改）' : '123456:ABC...'"
                autocomplete="off"
              />
            </FormField>
            <FormField label="Chat ID">
              <input v-model="form.telegram_chat" class="field font-mono text-[12px]" placeholder="123456789" />
            </FormField>
          </template>

          <FormField
            label="静默时段"
            hint="只收不发"
            help="格式 23:30-08:00，可以跨午夜；留空表示不静默"
            class="sm:col-span-2 sm:max-w-[320px]"
          >
            <input v-model="form.quiet_hours" class="field num" placeholder="23:30-08:00" />
          </FormField>
        </div>

        <div class="mt-5 flex flex-wrap items-center justify-between gap-3 border-t border-line pt-3">
          <p class="text-[10.5px] leading-relaxed text-muted">
            当前静默：<span class="num">{{ quietHours }}</span>；这段时间里过线的商品只进账本，不打扰你。
          </p>
          <div class="flex items-center gap-3">
            <button type="button" class="btn btn-primary btn-sm h-8" @click="saveNotify">保存通知</button>
          </div>
        </div>
      </section>

      <section class="surface-card mt-3 p-5 lg:p-6">
        <div class="flex flex-wrap items-end justify-between gap-3">
          <div>
            <h2 class="font-display text-[17px] font-semibold text-ink">AI 与阈值</h2>
            <p class="mt-1 text-[11.5px] leading-relaxed text-ink-2">
              默认纯手动：在商品详情里点「让 AI 复核」只分析那一条。打开自动复核后，才会每轮挑 ≥60 分的前 N 条送 AI；阈值决定市场统计多可信才算数。
            </p>
          </div>
        </div>

        <div class="mt-4 flex items-center justify-between gap-4 border-b border-line pb-3.5">
          <div>
            <p class="text-[12.5px] text-ink">AI 复核</p>
            <p class="mt-0.5 text-[10.5px] text-muted">关掉后只跑规则分，节省接口调用</p>
          </div>
          <div class="flex flex-wrap items-center gap-2">
            <span class="text-[10.5px]" :class="form.llm_enabled === '1' ? 'text-jade' : 'text-muted'">
              {{ form.llm_enabled === '1' ? '开' : '关' }}
            </span>
            <Toggle
              :model-value="form.llm_enabled === '1'"
              label="AI 复核开关"
              @update:model-value="setLlmEnabled"
            />
          </div>
        </div>

        <div class="mt-4 flex items-center justify-between gap-4 border-b border-line pb-3.5">
          <div>
            <p class="text-[12.5px] text-ink">自动复核头部候选</p>
            <p class="mt-0.5 text-[10.5px] text-muted">关掉后不再每轮自动调用，只在商品详情里手动复核单条</p>
          </div>
          <div class="flex flex-wrap items-center gap-2">
            <span class="text-[10.5px]" :class="form.llm_auto === '1' ? 'text-jade' : 'text-muted'">
              {{ form.llm_auto === '1' ? '开' : '关' }}
            </span>
            <Toggle
              :model-value="form.llm_auto === '1'"
              label="自动 AI 复核"
              @update:model-value="setLlmAuto"
            />
          </div>
        </div>

        <div class="mt-4 flex items-center justify-between gap-4 border-b border-line pb-3.5">
          <div>
            <p class="text-[12.5px] text-ink">让 AI 看实拍图</p>
            <p class="mt-0.5 text-[10.5px] leading-relaxed text-muted">
              把商品图片一起发给多模态模型，核对成色、接口和拆修痕迹；模型不支持图片时会自动退回纯文字
            </p>
          </div>
          <div class="flex flex-wrap items-center gap-2">
            <span class="text-[10.5px]" :class="form.llm_vision_enabled === '1' ? 'text-jade' : 'text-muted'">
              {{ form.llm_vision_enabled === '1' ? '开' : '关' }}
            </span>
            <Toggle
              :model-value="form.llm_vision_enabled === '1'"
              label="让 AI 看实拍图"
              @update:model-value="setLlmVision"
            />
          </div>
        </div>

        <div class="mt-4 flex items-center justify-between gap-4 border-b border-line pb-3.5">
          <div>
            <p class="text-[12.5px] text-ink">AI 否决时不再推送</p>
            <p class="mt-0.5 text-[10.5px] leading-relaxed text-muted">
              只拦「有最新结论、判定放弃、置信度 ≥0.6」的条目；没复核过或结论过期的一律照推
            </p>
          </div>
          <div class="flex flex-wrap items-center gap-2">
            <span class="text-[10.5px]" :class="form.llm_gate_alerts === '1' ? 'text-jade' : 'text-muted'">
              {{ gateSaving ? '保存中…' : form.llm_gate_alerts === '1' ? '开' : '关' }}
            </span>
            <Toggle
              :model-value="form.llm_gate_alerts === '1'"
              :disabled="gateSaving"
              label="AI 否决时不再推送"
              @update:model-value="setLlmGate"
            />
          </div>
        </div>

        <div class="mt-4 flex items-center justify-between gap-4 border-b border-line pb-3.5">
          <div>
            <p class="text-[12.5px] text-ink">允许给卖家发消息 <span class="text-[10px] text-red">写操作</span></p>
            <p class="mt-0.5 text-[10.5px] leading-relaxed text-muted">
              默认关，拨动开关即保存。打开后才能在商品详情里把「该问卖家什么」一键发给卖家；用你的闲鱼账号真实发送、无法撤回，过于频繁可能被平台限制或封号
            </p>
          </div>
          <div class="flex flex-wrap items-center gap-2">
            <span class="text-[10.5px]" :class="form.contact_enabled === '1' ? 'text-red' : 'text-muted'">
              {{ contactSaving ? '保存中…' : form.contact_enabled === '1' ? '开' : '关' }}
            </span>
            <Toggle
              :model-value="form.contact_enabled === '1'"
              :disabled="contactSaving"
              label="允许给卖家发消息"
              @update:model-value="setContactEnabled"
            />
          </div>
        </div>

        <div class="mt-4 border-b border-line pb-3.5">
          <div class="flex items-center justify-between gap-4">
            <div>
              <p class="text-[12.5px] text-ink">AI 查不到一手价时联网查价</p>
              <p class="mt-0.5 text-[10.5px] leading-relaxed text-muted">
                用型号搜一次公开报价（京东/天猫等），再让模型从结果里提取一手价；只读搜索，不登录电商账号、不抓详情页。默认 DeepSeek 官方搜索，复用下方 AI Key，不需要额外搜索 Key；型号和标题会发给搜索服务。
              </p>
            </div>
            <div class="flex flex-wrap items-center gap-2">
              <span class="text-[10.5px]" :class="form.search_enabled === '1' ? 'text-jade' : 'text-muted'">
                {{ form.search_enabled === '1' ? '开' : '关' }}
              </span>
              <Toggle
                :model-value="form.search_enabled === '1'"
                label="联网查价"
                @update:model-value="setSearchEnabled"
              />
            </div>
          </div>
          <div class="mt-3 grid gap-4 sm:grid-cols-2">
            <FormField label="搜索服务" help="默认 DeepSeek 官方搜索；博查对中文电商更友好，Tavily / Serper 需要能访问境外接口">
              <SelectField v-model="form.search_provider" :options="providerOptions" aria-label="搜索服务" />
            </FormField>
            <FormField
              v-if="needSearchKey"
              label="搜索 API Key"
              :help="hasSearchKey ? '已保存；留空表示不改' : '还没保存过搜索 Key'"
            >
              <input
                v-model="form.search_api_key"
                type="password"
                class="field font-mono text-[12px]"
                :placeholder="hasSearchKey ? '已保存（留空不改）' : '博查 / Tavily / Serper 的 Key'"
                autocomplete="off"
              />
            </FormField>
            <FormField label="返回条数" help="每次最多取几条搜索结果（1-8），越多越准也越费 token">
              <input v-model="form.search_max_results" type="number" min="1" max="8" class="field num" />
            </FormField>
          </div>
          <p v-if="form.search_enabled === '1' && needSearchKey && !hasSearchKey" class="mt-2 text-[10.5px] text-ochre">
            还没填搜索 API Key，联网查价不会生效。
          </p>
          <p v-if="form.search_enabled === '1' && isDeepSeekProvider && !hasLlmKey" class="mt-2 text-[10.5px] text-ochre">
            DeepSeek 搜索复用 AI API Key，请先在下方填写 AI API Key（环境变量配置可忽略）。
          </p>
          <p v-if="form.search_enabled === '1' && isDeepSeekProvider && !deepSeekBaseOk" class="mt-1 text-[10.5px] text-ochre">
            当前 Base URL 不是 api.deepseek.com，DeepSeek 官方搜索不可用；请改回官方地址或切换搜索服务。
          </p>
          <p v-if="needSearchKey" class="mt-1 text-[10.5px] text-muted">
            旧搜索服务 Key 获取：
            <a class="underline decoration-line underline-offset-2 hover:text-ink" href="https://open.bocha.cn" target="_blank" rel="noreferrer">博查</a>
            ·
            <a class="underline decoration-line underline-offset-2 hover:text-ink" href="https://tavily.com" target="_blank" rel="noreferrer">Tavily</a>
            ·
            <a class="underline decoration-line underline-offset-2 hover:text-ink" href="https://serper.dev" target="_blank" rel="noreferrer">Serper</a>
          </p>
        </div>

        <div class="mt-4 grid gap-4 sm:grid-cols-2">
          <FormField label="Base URL" help="兼容 /chat/completions 的地址" class="sm:col-span-2">
            <input v-model="form.llm_base_url" class="field font-mono text-[12px]" placeholder="https://api.deepseek.com" />
          </FormField>
          <FormField label="模型">
            <input v-model="form.llm_model" class="field font-mono text-[12px]" placeholder="deepseek-flash" />
          </FormField>
          <FormField label="API Key" :help="hasLlmKey ? '已保存；留空表示不改' : '还没保存过 Key'">
            <input
              v-model="form.llm_api_key"
              type="password"
              class="field font-mono text-[12px]"
              :placeholder="hasLlmKey ? '已保存（留空不改）' : 'sk-...'"
              autocomplete="off"
            />
          </FormField>
          <FormField label="每轮复核条数" help="只在自动复核开启时生效，按分数取前 N 条">
            <input v-model="form.llm_top_n" type="number" min="0" class="field num" />
          </FormField>
          <FormField label="最少样本数" help="市场样本少于这个数就不比价">
            <input v-model="form.min_samples" type="number" min="1" class="field num" />
          </FormField>
          <FormField label="竞品条数" help="每次复核带几条同规格竞品进 prompt（1-8），越多越准也越费 token">
            <input v-model="form.llm_competitor_n" type="number" min="1" max="8" class="field num" />
          </FormField>
          <FormField label="实拍图张数" help="每次最多带几张图（0-5）；越多越准也越费 token">
            <input v-model="form.llm_max_images" type="number" min="0" max="5" class="field num" />
          </FormField>
        </div>

        <div class="mt-5 flex flex-wrap items-center justify-between gap-3 border-t border-line pt-3">
          <p class="max-w-[62ch] text-[10.5px] leading-relaxed text-muted">
            密钥不会回传前端：保存后输入框永远是空的，留空即保持原值。所有数据存在
            <span class="font-mono">~/.ruic-goofish-hunter</span>。
          </p>
          <div class="flex items-center gap-3">
            <button type="button" class="btn btn-primary btn-sm h-8" @click="saveAi">保存 AI 设置</button>
          </div>
        </div>
      </section>

      <section class="surface-card mt-4 p-5 lg:p-6">
        <div class="flex flex-wrap items-start justify-between gap-3">
          <div>
            <h2 class="font-display text-[17px] font-semibold text-ink">会话与自动私聊</h2>
            <p class="mt-1 max-w-[72ch] text-[11px] leading-relaxed text-muted">
              模仿 BossHunter 的自动发送 / 监听回复 / AI 回复，但沿用闲鱼的风控与审计。监听只读；AI 只生成草稿；所有真实发送仍受上方「允许给卖家发消息」总开关控制。自动化私聊可能被闲鱼限流或封号，请保守使用。
            </p>
          </div>
          <RouterLink to="/chat" class="btn btn-secondary btn-sm h-8">
            <Icon name="chat" :size="13" />
            打开会话页
          </RouterLink>
        </div>

        <div class="mt-5 space-y-4">
          <div class="flex items-center justify-between gap-4 border-b border-line pb-3.5">
            <div>
              <p class="text-[12.5px] text-ink">监听卖家回复 <span class="text-[10px] text-jade">只读</span></p>
              <p class="mt-0.5 text-[10.5px] leading-relaxed text-muted">
                定时打开闲鱼 IM 会话列表，识别新回复并提醒。不点击、不发送。默认开。
              </p>
            </div>
            <div class="flex items-center gap-2">
              <span class="text-[10.5px]" :class="form.chat_monitor_enabled === '1' ? 'text-jade' : 'text-muted'">
                {{ chatToggleSaving ? '保存中…' : form.chat_monitor_enabled === '1' ? '开' : '关' }}
              </span>
              <Toggle
                :model-value="form.chat_monitor_enabled === '1'"
                :disabled="chatToggleSaving"
                label="监听卖家回复"
                @update:model-value="setChatToggle('chat_monitor_enabled', $event)"
              />
            </div>
          </div>

          <div class="flex items-center justify-between gap-4 border-b border-line pb-3.5">
            <div>
              <p class="text-[12.5px] text-ink">AI 自动生成回复建议 <span class="text-[10px] text-jade">只读草稿</span></p>
              <p class="mt-0.5 text-[10.5px] leading-relaxed text-muted">
                检测到卖家新回复后，让 AI 结合聊天记录生成建议草稿；只在会话页展示，绝不自动发送。默认关，开启后复用上方 AI Key。
              </p>
            </div>
            <div class="flex items-center gap-2">
              <span class="text-[10.5px]" :class="form.chat_auto_reply_enabled === '1' ? 'text-jade' : 'text-muted'">
                {{ chatToggleSaving ? '保存中…' : form.chat_auto_reply_enabled === '1' ? '开' : '关' }}
              </span>
              <Toggle
                :model-value="form.chat_auto_reply_enabled === '1'"
                :disabled="chatToggleSaving"
                label="AI 自动生成回复建议"
                @update:model-value="setChatToggle('chat_auto_reply_enabled', $event)"
              />
            </div>
          </div>

          <div class="flex items-center justify-between gap-4 border-b border-line pb-3.5">
            <div>
              <p class="text-[12.5px] text-ink">自动给高分商品发开场白 <span class="text-[10px] text-red">写操作</span></p>
              <p class="mt-0.5 text-[10.5px] leading-relaxed text-muted">
                筛选高分且 AI 判 buy 的在售商品，用 AI 生成个性化开场白后自动发送。需要先开「允许给卖家发消息」，并受每日限额约束。默认关。
              </p>
            </div>
            <div class="flex items-center gap-2">
              <span class="text-[10.5px]" :class="form.chat_auto_send_enabled === '1' ? 'text-red' : 'text-muted'">
                {{ chatToggleSaving ? '保存中…' : form.chat_auto_send_enabled === '1' ? '开' : '关' }}
              </span>
              <Toggle
                :model-value="form.chat_auto_send_enabled === '1'"
                :disabled="chatToggleSaving"
                label="自动给高分商品发开场白"
                @update:model-value="setChatToggle('chat_auto_send_enabled', $event)"
              />
            </div>
          </div>
        </div>

        <div class="mt-4 grid gap-4 sm:grid-cols-2">
          <FormField label="监听周期（秒）" help="默认 300；越短越及时，也越容易触发风控">
            <input v-model="form.chat_monitor_interval_sec" type="number" min="60" class="field num" />
          </FormField>
          <FormField label="每轮最多翻几个会话" help="只读抓取也有频率限制，默认 10">
            <input v-model="form.chat_monitor_max_conversations" type="number" min="1" max="50" class="field num" />
          </FormField>
          <FormField label="自动发送最低规则分" help="默认 85；只给达到这个分数的商品发">
            <input v-model="form.chat_auto_send_min_score" type="number" min="0" max="100" class="field num" />
          </FormField>
          <FormField label="每天最多自动发几条" help="默认 10；达到额度当天不再自动发">
            <input v-model="form.chat_auto_send_daily_limit" type="number" min="1" max="100" class="field num" />
          </FormField>
          <FormField label="自动发送最小间隔（秒）" help="默认 300；两条之间至少隔多久">
            <input v-model="form.chat_auto_send_interval_sec" type="number" min="60" class="field num" />
          </FormField>
          <FormField label="是否要求 AI 判 buy" help="默认开；关闭后只要规则分够就发">
            <SelectField
              v-model="form.chat_auto_send_require_buy"
              :options="[
                { value: '1', label: '要求 AI = buy' },
                { value: '0', label: '不要求，只看规则分' },
              ]"
              aria-label="是否要求AI判buy"
            />
          </FormField>
          <FormField
            label="固定开场白模板"
            help="非空时自动发送优先用它，不调 AI；留空则按商品个性化生成"
            class="sm:col-span-2"
          >
            <textarea
              v-model="form.chat_greeting_template"
              class="field min-h-[70px] resize-y text-[12px]"
              placeholder="例如：你好，这台还在吗？想确认一下成色和是否拆修。"
            ></textarea>
          </FormField>
          <FormField label="回复风格偏好" help="可选，写进 AI prompt；例如：简洁、直接问重点，不要客套" class="sm:col-span-2">
            <input v-model="form.chat_reply_style" class="field text-[12px]" placeholder="例如：简短口语，不要重复问题" />
          </FormField>
        </div>

        <div class="mt-5 flex justify-end border-t border-line pt-3">
          <button type="button" class="btn btn-primary btn-sm h-8" @click="saveChat">保存会话设置</button>
        </div>
      </section>
    </template>
  </div>
</template>
