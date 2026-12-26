<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { RouterLink } from 'vue-router'
import {
  getChatConversations,
  getChatMessages,
  markChatRead,
  runChatMonitor,
  sendChatReply,
  suggestChatReply,
  type ChatConversation,
  type ChatMessage,
  type ChatMessagesResult,
} from '../api'
import { errorMessage, useAsyncData } from '../lib/useAsync'
import { fmtStamp, timeAgo } from '../lib/format'
import { toast } from '../lib/toast'
import Icon from '../components/Icon.vue'
import PageHeader from '../components/PageHeader.vue'
import Skeleton from '../components/Skeleton.vue'
import StateBlock from '../components/StateBlock.vue'

const { data: convData, loading, error, reload: reloadConversations } = useAsyncData(() =>
  getChatConversations(),
)

const conversations = computed<ChatConversation[]>(() => convData.value?.items ?? [])
const selectedId = ref('')
const selected = computed(() => conversations.value.find((item) => item.item_id === selectedId.value) ?? null)
const detail = ref<ChatMessagesResult | null>(null)
const detailLoading = ref(false)
const replyText = ref('')
const acceptedSuggestionId = ref<number | null>(null)
const sending = ref(false)
const suggesting = ref(false)
const monitoring = ref(false)
const requestId = ref('')
let latestDetail = 0
let timer = 0

const contactEnabled = computed(() => convData.value?.contact_enabled === true)
const autoSuggest = computed(() => convData.value?.auto_suggest === true)
const monitorEnabled = computed(() => convData.value?.monitor_enabled === true)

const observed = computed(() => {
  const rows = detail.value?.messages ?? []
  const meTexts = new Set<string>()
  const items: Array<{ key: string; direction: string; text: string; created_at: string }> = []
  for (const message of rows) {
    if (message.role !== 'observed') continue
    if (message.direction === 'me') meTexts.add(message.text.trim())
    items.push({
      key: `m${message.id}`,
      direction: message.direction,
      text: message.text,
      created_at: message.created_at,
    })
  }
  // 通过本程序发出的消息记在审计表里；补全会话前也要能看到自己发过的话
  for (const audit of detail.value?.audit ?? []) {
    if (audit.status !== 'sent') continue
    if (meTexts.has(audit.text.trim())) continue
    items.push({
      key: `a${audit.id}`,
      direction: 'me',
      text: audit.text,
      created_at: audit.created_at,
    })
  }
  items.sort((a, b) => a.created_at.localeCompare(b.created_at))
  return items
})
const suggestions = computed<ChatMessage[]>(() =>
  (detail.value?.messages ?? [])
    .filter((message) => message.role === 'suggestion' && message.state === 'draft')
    .slice()
    .reverse(),
)

function newRequestId(): string {
  return `chat:${Date.now()}:${Math.random().toString(36).slice(2, 8)}`
}

async function loadDetail(itemId: string, markRead = true): Promise<void> {
  const token = ++latestDetail
  detailLoading.value = true
  try {
    const result = await getChatMessages(itemId)
    if (token !== latestDetail) return
    detail.value = result
    if (markRead) {
      await markChatRead(itemId)
      await reloadConversations()
    }
  } catch (problem) {
    if (token === latestDetail) toast.error(errorMessage(problem))
  } finally {
    if (token === latestDetail) detailLoading.value = false
  }
}

async function selectConversation(item: ChatConversation): Promise<void> {
  selectedId.value = item.item_id
  replyText.value = ''
  acceptedSuggestionId.value = null
  requestId.value = newRequestId()
  await loadDetail(item.item_id)
}

async function refresh(): Promise<void> {
  await reloadConversations()
  if (selectedId.value) await loadDetail(selectedId.value, false)
}

async function triggerMonitor(): Promise<void> {
  if (monitoring.value) return
  monitoring.value = true
  try {
    const result = await runChatMonitor()
    if (result.skipped) {
      toast.info(`本轮未监听：${result.reason ?? '稍后再试'}`)
    } else {
      const count = Number(result.new ?? 0)
      toast.success(count ? `监听到 ${count} 条新回复` : '监听完成，没有新回复')
    }
    await refresh()
  } catch (problem) {
    toast.error(errorMessage(problem))
  } finally {
    monitoring.value = false
  }
}

async function generateSuggestion(): Promise<void> {
  if (!selectedId.value || suggesting.value) return
  suggesting.value = true
  try {
    const result = await suggestChatReply(selectedId.value)
    replyText.value = result.text
    acceptedSuggestionId.value = result.suggestion_id
    await loadDetail(selectedId.value, false)
    toast.success('AI 建议已生成，可以编辑后发送')
  } catch (problem) {
    toast.error(errorMessage(problem))
  } finally {
    suggesting.value = false
  }
}

function acceptSuggestion(message: ChatMessage): void {
  replyText.value = message.text
  acceptedSuggestionId.value = message.id
  toast.info('已填入输入框，你可以改完再发')
}

async function sendReply(): Promise<void> {
  const text = replyText.value.trim()
  if (!text || !selectedId.value || sending.value) return
  if (!contactEnabled.value) {
    toast.error('发送总开关还没开：设置 → AI 与阈值 → 允许给卖家发消息')
    return
  }
  sending.value = true
  try {
    const result = await sendChatReply(
      selectedId.value,
      text,
      acceptedSuggestionId.value,
      requestId.value || newRequestId(),
    )
    if (result.ok) {
      toast.success('已发送')
      replyText.value = ''
      acceptedSuggestionId.value = null
      requestId.value = newRequestId()
      await loadDetail(selectedId.value, false)
      await reloadConversations()
    } else if (result.code === 'unconfirmed') {
      toast.error(result.error || '消息可能已发出，请去闲鱼确认，不要重发')
    }
  } catch (problem) {
    toast.error(errorMessage(problem))
  } finally {
    sending.value = false
  }
}

watch(
  conversations,
  (list) => {
    if (!selectedId.value && list.length) {
      void selectConversation(list[0])
    }
  },
  { immediate: true },
)

onMounted(() => {
  timer = window.setInterval(() => {
    if (document.visibilityState === 'visible') void refresh()
  }, 20000)
})
onBeforeUnmount(() => window.clearInterval(timer))
</script>

<template>
  <div>
    <PageHeader title="会话" subtitle="只读监听闲鱼 IM，识别卖家新回复；AI 只生成草稿，真实发送由你决定。">
      <template #actions>
        <button type="button" class="btn btn-secondary btn-sm h-8" :disabled="monitoring" @click="triggerMonitor">
          <Icon :name="monitoring ? 'loader' : 'scan'" :size="13" :class="monitoring ? 'spin' : ''" />
          {{ monitoring ? '监听中…' : '立即监听' }}
        </button>
        <RouterLink to="/settings" class="btn btn-ghost btn-sm h-8">
          <Icon name="sliders" :size="13" />
          会话设置
        </RouterLink>
      </template>
    </PageHeader>

    <section class="mt-4 grid gap-3 sm:grid-cols-3" aria-label="会话状态">
      <div class="surface-card px-4 py-3">
        <div class="flex items-center gap-2 text-[10.5px] text-muted">
          <Icon name="bell" :size="13" />
          未处理回复
        </div>
        <div class="num mt-1 text-[24px] font-semibold leading-none text-ink">{{ convData?.unseen ?? 0 }}</div>
      </div>
      <div class="surface-card px-4 py-3">
        <div class="flex items-center gap-2 text-[10.5px] text-muted">
          <Icon name="scan" :size="13" />
          只读监听
        </div>
        <div class="mt-2 flex items-center gap-1.5 text-[13px] font-medium" :class="monitorEnabled ? 'text-jade' : 'text-muted'">
          <span class="h-1.5 w-1.5 rounded-full" :class="monitorEnabled ? 'bg-jade' : 'bg-grey'" />
          {{ monitorEnabled ? '已开启' : '已关闭' }}
        </div>
      </div>
      <div class="surface-card px-4 py-3">
        <div class="flex items-center gap-2 text-[10.5px] text-muted">
          <Icon name="chat" :size="13" />
          AI 回复建议
        </div>
        <div class="mt-2 flex items-center gap-1.5 text-[13px] font-medium" :class="autoSuggest ? 'text-jade' : 'text-muted'">
          <span class="h-1.5 w-1.5 rounded-full" :class="autoSuggest ? 'bg-jade' : 'bg-grey'" />
          {{ autoSuggest ? '自动生成草稿' : '手动生成' }}
        </div>
      </div>
    </section>

    <div class="mt-4 grid gap-4 lg:grid-cols-[340px_minmax(0,1fr)]">
      <!-- 会话列表 -->
      <section class="surface-card overflow-hidden">
        <div class="flex items-center justify-between border-b border-line px-4 py-3">
          <h2 class="text-[13px] font-semibold text-ink">最近会话</h2>
          <span class="num text-[10.5px] text-muted">{{ conversations.length }} 个</span>
        </div>
        <div v-if="loading" class="space-y-2 p-3">
          <Skeleton v-for="n in 5" :key="n" class="h-16 w-full" />
        </div>
        <div v-else-if="error" class="p-4">
          <StateBlock tone="error" title="会话列表加载失败" :text="error" />
        </div>
        <div v-else-if="!conversations.length" class="p-6 text-center">
          <Icon name="chat" :size="28" class="mx-auto text-grey" />
          <p class="mt-2 text-[12px] text-ink-2">还没有监听到会话</p>
          <p class="mt-1 text-[10.5px] leading-relaxed text-muted">
            保持闲鱼账号已登录，点右上角「立即监听」或等下一个监听周期。
          </p>
        </div>
        <div v-else class="max-h-[620px] overflow-y-auto">
          <button
            v-for="item in conversations"
            :key="`${item.item_id}:${item.seller_id}`"
            type="button"
            class="block w-full border-b border-line px-4 py-3 text-left transition-colors last:border-b-0"
            :class="selectedId === item.item_id ? 'bg-paper-2' : 'hover:bg-paper-2/50'"
            @click="selectConversation(item)"
          >
            <div class="flex items-start gap-2">
              <div class="min-w-0 flex-1">
                <div class="flex items-center gap-1.5">
                  <span class="truncate text-[12.5px] font-medium text-ink">
                    {{ item.seller_nick || item.title || '未知卖家' }}
                  </span>
                  <span
                    v-if="item.new_count"
                    class="num inline-flex h-4 min-w-4 shrink-0 items-center justify-center rounded-full bg-red px-1 text-[9px] font-semibold text-white"
                  >
                    {{ item.new_count }}
                  </span>
                </div>
                <p class="mt-0.5 truncate text-[10.5px] text-muted">{{ item.title || item.item_id }}</p>
                <p class="mt-1 truncate text-[11px] text-ink-2">{{ item.last_text || '（暂无消息）' }}</p>
              </div>
              <span class="num shrink-0 text-[9.5px] text-muted">{{ timeAgo(item.last_at) }}</span>
            </div>
          </button>
        </div>
      </section>

      <!-- 会话详情 -->
      <section class="surface-card flex min-h-[520px] flex-col overflow-hidden">
        <div v-if="!selected" class="flex flex-1 items-center justify-center p-10 text-center">
          <div>
            <Icon name="chat" :size="34" class="mx-auto text-grey" />
            <p class="mt-3 text-[13px] text-ink-2">从左边选一个会话</p>
            <p class="mt-1 text-[11px] text-muted">查看卖家回复和 AI 建议草稿</p>
          </div>
        </div>

        <template v-else>
          <header class="flex flex-wrap items-start justify-between gap-3 border-b border-line px-4 py-3">
            <div class="min-w-0">
              <h2 class="truncate text-[13.5px] font-semibold text-ink">{{ selected.title || selected.item_id }}</h2>
              <p class="mt-0.5 text-[10.5px] text-muted">
                {{ selected.seller_nick || '未知卖家' }} · 卖家 ID {{ selected.seller_id }}
              </p>
            </div>
            <div class="flex items-center gap-2">
              <a
                v-if="selected.link"
                :href="selected.link"
                target="_blank"
                rel="noreferrer"
                class="btn btn-ghost btn-sm h-7"
              >
                <Icon name="external" :size="12" />
                商品页
              </a>
              <RouterLink
                :to="`/items?search=${encodeURIComponent(selected.item_id)}`"
                class="btn btn-ghost btn-sm h-7"
              >
                商品详情
              </RouterLink>
            </div>
          </header>

          <div class="flex-1 overflow-y-auto px-4 py-4">
            <div v-if="detailLoading && !detail" class="space-y-3">
              <Skeleton v-for="n in 4" :key="n" class="h-12 w-2/3" />
            </div>
            <div v-else-if="!observed.length" class="py-10 text-center text-[11.5px] text-muted">
              还没有监听到这个会话的消息
            </div>
            <div v-else class="space-y-3">
              <div
                v-for="message in observed"
                :key="message.key"
                class="flex"
                :class="message.direction === 'me' ? 'justify-end' : 'justify-start'"
              >
                <div
                  class="max-w-[78%] rounded-[12px] px-3 py-2 text-[12px] leading-relaxed"
                  :class="message.direction === 'me' ? 'bg-ink text-paper' : 'bg-paper-2 text-ink'"
                >
                  <p class="whitespace-pre-wrap">{{ message.text }}</p>
                  <p class="mt-1 text-[9px] opacity-60">{{ fmtStamp(message.created_at) }}</p>
                </div>
              </div>
            </div>

            <div v-if="suggestions.length" class="mt-5 space-y-2 border-t border-line pt-4">
              <div class="flex items-center gap-1.5 text-[10.5px] font-medium text-muted">
                <Icon name="chat" :size="12" />
                AI 建议草稿（不会自动发送）
              </div>
              <div
                v-for="suggestion in suggestions"
                :key="suggestion.id"
                class="rounded-[12px] border border-ochre/30 bg-cream/60 p-3"
              >
                <p class="whitespace-pre-wrap text-[12px] leading-relaxed text-cream-ink">{{ suggestion.text }}</p>
                <div class="mt-2 flex items-center justify-between gap-2">
                  <span class="num text-[9px] text-muted">{{ fmtStamp(suggestion.created_at) }}</span>
                  <button type="button" class="btn btn-secondary btn-sm h-7" @click="acceptSuggestion(suggestion)">
                    <Icon name="pencil" :size="11" />
                    采纳并编辑
                  </button>
                </div>
              </div>
            </div>
          </div>

          <footer class="border-t border-line bg-console/60 p-3">
            <div v-if="!contactEnabled" class="mb-2 flex items-start gap-1.5 rounded-[8px] bg-cream px-2.5 py-2 text-[10.5px] leading-relaxed text-cream-ink">
              <Icon name="alert" :size="13" class="mt-0.5 shrink-0" />
              发送总开关未开启。生成/查看建议不受影响；要真实发送，请到设置里打开「允许给卖家发消息」。
            </div>
            <div class="flex items-end gap-2">
              <textarea
                v-model="replyText"
                class="field min-h-[64px] flex-1 resize-y text-[12px]"
                placeholder="写一句回复，或点上方「AI 建议」生成草稿…"
                @input="requestId = requestId || newRequestId()"
              ></textarea>
              <div class="flex shrink-0 flex-col gap-1.5">
                <button
                  type="button"
                  class="btn btn-secondary btn-sm h-8"
                  :disabled="suggesting || !selectedId"
                  @click="generateSuggestion"
                >
                  <Icon :name="suggesting ? 'loader' : 'chat'" :size="12" :class="suggesting ? 'spin' : ''" />
                  AI 建议
                </button>
                <button
                  type="button"
                  class="btn btn-primary btn-sm h-8"
                  :disabled="sending || !replyText.trim() || !contactEnabled"
                  @click="sendReply"
                >
                  <Icon :name="sending ? 'loader' : 'send'" :size="12" :class="sending ? 'spin' : ''" />
                  {{ sending ? '发送中' : '发送' }}
                </button>
              </div>
            </div>
          </footer>
        </template>
      </section>
    </div>
  </div>
</template>
