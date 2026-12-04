<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import {
  adjudicateItem,
  contactItem,
  followupItem,
  getItem,
  setFeedback,
  setItemSold,
  type FeedbackValue,
  type ItemDetailPayload,
  type ItemRow,
  type MessageRecord,
} from '../api'
import { useAsyncData } from '../lib/useAsync'
import { toast } from '../lib/toast'
import {
  dealRef,
  flagTone,
  fmtMoney,
  fmtNumber,
  fmtRatio,
  fmtRetail,
  fmtStamp,
  fmtYears,
  scoreTone,
  soldLabel,
  timeAgo,
  toneText,
  verdictChip,
} from '../lib/format'
import BreakdownRow from './BreakdownRow.vue'
import Drawer from './Drawer.vue'
import Icon from './Icon.vue'
import InlineNote from './InlineNote.vue'
import LineChart, { type ChartPoint } from './LineChart.vue'
import MedianBar from './MedianBar.vue'
import ScoreMark from './ScoreMark.vue'
import StateBlock from './StateBlock.vue'
import Thumb from './Thumb.vue'

const props = defineProps<{
  open: boolean
  itemId: string | null
  initial?: ItemRow | null
  watchId?: number | null
}>()

const emit = defineEmits<{
  (event: 'close'): void
  (event: 'updated', payload: { itemId: string; feedback: FeedbackValue }): void
  (event: 'sold', payload: { itemId: string; sold: boolean }): void
  (event: 'reviewed'): void
}>()

const {
  data: detailData,
  loading: detailLoading,
  error: detailError,
  reload: reloadDetail,
} = useAsyncData<ItemDetailPayload>(async () => {
  const id = props.itemId
  if (!id) throw new Error('缺少商品 id')
  return getItem(id, props.watchId ?? undefined)
}, { immediate: false })

watch(
  [() => props.open, () => props.itemId, () => props.watchId],
  ([open, id]) => {
    if (!open || !id) return
    // 先清掉旧详情：否则切换商品/关注时，加载期间会短暂显示上一条的数据
    detailData.value = null
    void reloadDetail()
  },
)

const initialRow = computed<ItemRow | null>(() =>
  props.initial && props.initial.item_id === props.itemId ? props.initial : null,
)
const item = computed<ItemRow | null>(() => {
  const detail = detailData.value?.item
  if (detail && detail.item_id === props.itemId) return detail
  return initialRow.value
})
const bestScore = computed(() => {
  const selected = detailData.value?.selected_score ?? null
  if (selected) return selected
  // 只有没指定关注时，才允许退回「最高分那条」
  return props.watchId == null ? detailData.value?.scores[0] ?? null : null
})
const score = computed(() => bestScore.value?.score ?? initialRow.value?.score ?? null)
const verdict = computed(() => bestScore.value?.verdict ?? initialRow.value?.verdict ?? null)
const reasons = computed(() => bestScore.value?.reasons_json ?? initialRow.value?.reasons_json ?? [])
const flags = computed(() => bestScore.value?.flags_json ?? initialRow.value?.flags_json ?? [])
const breakdown = computed(() => bestScore.value?.breakdown_json ?? initialRow.value?.breakdown_json ?? {})
const llm = computed(() => bestScore.value?.llm ?? initialRow.value?.llm ?? null)
const median = computed(() => bestScore.value?.market_median ?? initialRow.value?.market_median ?? null)
const p25 = computed(() => bestScore.value?.market_p25 ?? initialRow.value?.market_p25 ?? null)
const dealLine = computed(() => dealRef(p25.value, median.value))
const discount = computed(() => bestScore.value?.discount_pct ?? initialRow.value?.discount_pct ?? null)
const seller = computed(() => detailData.value?.seller ?? null)
const snapshots = computed(() => detailData.value?.snapshots ?? [])
const messages = computed<MessageRecord[]>(() => detailData.value?.messages ?? [])
const followups = computed(() => detailData.value?.followups ?? [])

const images = computed(() => (item.value?.pics_json ?? []).filter(Boolean))
const itemLink = computed(() =>
  item.value?.link || (item.value ? `https://www.goofish.com/item?id=${item.value.item_id}` : ''),
)

// 顺序与后端 BREAKDOWN_ORDER 一致；「整机」是旧数据里的键名，统一显示成「非整机」
const breakdownOrder = ['价格', '成色', '卖家', '新鲜度', '竞争', '加分项', '风险', '匹配', '整机', '非整机', '封顶']
const breakdownRows = computed(() =>
  breakdownOrder.flatMap((key) => {
    const value = breakdown.value[key]
    const label = key === '整机' ? '非整机' : key
    return typeof value === 'number' ? [{ label, value }] : []
  }),
)
// 封顶是汇总项，不参与条形图缩放，否则其它维度会被压成一条线
const maxBreakdown = computed(() => Math.max(
  1,
  ...breakdownRows.value.filter((row) => row.label !== '封顶').map((row) => Math.abs(row.value)),
))

const snapshotPoints = computed<ChartPoint[]>(() =>
  [...snapshots.value]
    .reverse()
    .map((snap) => ({ label: fmtStamp(snap.seen_at).slice(6), value: snap.price, volume: snap.want_cnt })),
)

const aiVerdict = computed(() => verdictChip(llm.value?.verdict))
const aiStale = computed(() => Boolean(bestScore.value?.llm_stale ?? initialRow.value?.llm_stale))
const aiConflictText = computed(() => {
  const current = llm.value?.verdict
  const ruleScore = score.value
  if (!current || aiStale.value || ruleScore === null) return ''
  if (current === 'skip' && ruleScore >= 65) return `规则分 ${ruleScore}（${verdict.value || '看好'}），AI 判定放弃`
  if (current === 'buy' && ruleScore < 50) return `规则分只有 ${ruleScore}，AI 判定值得买`
  return ''
})
const aiScore = computed(() => bestScore.value?.llm_ai_score ?? llm.value?.ai_score ?? null)
const retailInfo = computed(() => {
  const data = llm.value
  if (!data) return null
  const model = (data.product_model ?? '').trim()
  const price = data.retail_price ?? null
  if (!model && price === null) return null
  // 折扣按当前标价复算，价格降过也不会拿旧结论里的折扣
  const current = item.value?.price ?? null
  const discount = price !== null && current !== null && current > 0
    ? Math.round(((price - current) / price) * 1000) / 10
    : (data.retail_discount_pct ?? null)
  return {
    model: model || '型号未识别',
    price,
    year: data.product_year ?? null,
    basis: (data.retail_price_basis ?? '').trim() || (price !== null ? 'AI 估算' : ''),
    source: (data.retail_price_source ?? 'field').trim() || 'field',
    url: (data.retail_price_url ?? '').trim(),
    modelConfidence: data.product_model_confidence ?? null,
    confidence: data.retail_confidence ?? null,
    discount,
    bonus: data.retail_bonus ?? 0,
    note: (data.retail_note ?? '').trim() || (price === null ? '这次没给出一手价' : ''),
  }
})
const retailDiscountText = computed(() => {
  const value = retailInfo.value?.discount
  if (value === null || value === undefined) return ''
  return value >= 0 ? `比一手价低 ${value.toFixed(1)}%` : `高于一手价 ${Math.abs(value).toFixed(1)}%`
})
const aiScoreTitle = computed(() => {
  const base = llm.value?.ai_score_base
  const bonus = llm.value?.retail_bonus ?? 0
  if (base === null || base === undefined || !bonus) return ''
  return `AI 基础分 ${base}，一手折扣修正 ${bonus > 0 ? '+' : ''}${bonus}`
})
const discountLabel = computed(() => {
  const value = discount.value
  if (value === null || value === undefined) return ''
  return value >= 0 ? `低于下四分位 ${value.toFixed(1)}%` : `高于下四分位 ${Math.abs(value).toFixed(1)}%`
})
const chipTone: Record<string, string> = {
  jade: 'border-jade/50 text-jade',
  ochre: 'border-ochre/50 text-ochre',
  red: 'border-red/50 text-red',
  muted: 'border-line text-muted',
}

const feedback = ref<FeedbackValue>('')
const saving = ref(false)
const soldBusy = ref(false)
const aiBusy = ref(false)
const copied = ref(false)
const linkCopied = ref(false)
const followupDraft = ref('')
const followupBusy = ref(false)
const followupError = ref('')

watch(
  item,
  (value) => {
    feedback.value = (value?.feedback ?? '') as FeedbackValue
  },
  { immediate: true },
)

async function mark(value: Exclude<FeedbackValue, ''>): Promise<void> {
  const current = item.value
  if (!current || saving.value) return
  const next: FeedbackValue = feedback.value === value ? '' : value
  const previous = feedback.value
  feedback.value = next
  saving.value = true
  try {
    await setFeedback(current.item_id, next)
    emit('updated', { itemId: current.item_id, feedback: next })
    toast.success(
      next === '' ? '已取消标记' : `已标记为${next === 'good' ? '值得聊' : next === 'bad' ? '不合适' : '已成交'}`,
    )
    if (next === 'deal' || previous === 'deal') {
      // 成交标记会改变在售状态：刷新抽屉和背后的列表
      emit('sold', { itemId: current.item_id, sold: next === 'deal' })
      await reloadDetail()
    }
  } catch (problem) {
    feedback.value = previous
    toast.error(problem instanceof Error ? problem.message : '标记没保存上，再试一次。')
  } finally {
    saving.value = false
  }
}

async function toggleSold(): Promise<void> {
  const current = item.value
  if (!current || soldBusy.value) return
  const next = !current.sold_at
  soldBusy.value = true
  try {
    await setItemSold(current.item_id, next)
    toast.success(next ? '已标记为已售，商品库里会收起' : '已恢复为在售')
    emit('sold', { itemId: current.item_id, sold: next })
    await reloadDetail()
  } catch (problem) {
    toast.error(problem instanceof Error ? problem.message : '状态没保存上，再试一次。')
  } finally {
    soldBusy.value = false
  }
}

async function runAiReview(): Promise<void> {
  const current = item.value
  if (!current || aiBusy.value) return
  aiBusy.value = true
  try {
    const result = await adjudicateItem(
      current.item_id,
      props.watchId ?? bestScore.value?.watch_id ?? undefined,
    )
    await reloadDetail()
    emit('reviewed')
    if (result.llm?.error) toast.error(`AI 没跑通：${result.llm.error}`)
    else toast.success('AI 复核完成')
  } catch (problem) {
    toast.error(problem instanceof Error ? problem.message : 'AI 复核失败，再试一次。')
  } finally {
    aiBusy.value = false
  }
}

async function submitFollowup(): Promise<void> {
  const current = item.value
  const text = followupDraft.value.trim()
  if (!current || !text || followupBusy.value) return
  followupBusy.value = true
  followupError.value = ''
  try {
    const result = await followupItem(
      current.item_id,
      text,
      props.watchId ?? bestScore.value?.watch_id ?? undefined,
    )
    followupDraft.value = ''
    await reloadDetail()
    emit('reviewed')
    if (result.llm?.error) toast.error(`AI 没跑通：${result.llm.error}`)
    else toast.success('AI 已结合卖家回复更新判断')
  } catch (problem) {
    followupError.value = problem instanceof Error ? problem.message : '提交失败，再试一次。'
  } finally {
    followupBusy.value = false
  }
}

async function copyAsk(text: string | undefined): Promise<void> {
  if (!text) return
  try {
    await navigator.clipboard.writeText(text)
    copied.value = true
    toast.success('已复制问卖家的话')
    window.setTimeout(() => {
      copied.value = false
    }, 1500)
  } catch {
    toast.error('复制失败，浏览器不允许访问剪贴板')
    copied.value = false
  }
}

async function copyLink(): Promise<void> {
  if (!itemLink.value) return
  try {
    await navigator.clipboard.writeText(itemLink.value)
    linkCopied.value = true
    toast.success('链接已复制')
    window.setTimeout(() => {
      linkCopied.value = false
    }, 1500)
  } catch {
    toast.error('复制失败，浏览器不允许访问剪贴板')
  }
}

// ------------------------------------------------------------------ 发给卖家（写操作）
const CONTACT_MAX_LEN = 500
const contactOpen = ref(false)
const contactStep = ref<'edit' | 'confirm'>('edit')
const contactDraft = ref('')
const contactBusy = ref(false)
const contactRequestId = ref('')
const contactError = ref('')

watch(
  item,
  () => {
    // 换商品就收起发送面板，避免把上一条的草稿发给下一个卖家
    contactOpen.value = false
    contactStep.value = 'edit'
    contactBusy.value = false
    contactError.value = ''
    followupDraft.value = ''
    followupError.value = ''
  },
)

const contactRecipient = computed(() => item.value?.seller_nick || item.value?.seller_id || '该卖家')
const contactOverflow = computed(() => contactDraft.value.length > CONTACT_MAX_LEN)
const recentSameText = computed(() => {
  const text = contactDraft.value.trim()
  if (!text) return false
  const dayAgo = Date.now() - 24 * 3600 * 1000
  return messages.value.some(
    (record) =>
      record.status === 'sent' &&
      record.text.trim() === text &&
      new Date(record.created_at).getTime() > dayAgo,
  )
})

function openContact(): void {
  if (!llm.value?.ask_seller) return
  contactDraft.value = llm.value.ask_seller
  contactRequestId.value = crypto.randomUUID()
  contactStep.value = 'edit'
  contactError.value = ''
  contactOpen.value = true
}

function closeContact(): void {
  if (contactBusy.value) return
  contactOpen.value = false
  contactStep.value = 'edit'
  contactError.value = ''
}

function stepToConfirm(): void {
  if (!contactDraft.value.trim() || contactOverflow.value) return
  contactStep.value = 'confirm'
  contactError.value = ''
}

function backToEdit(): void {
  contactStep.value = 'edit'
  contactError.value = ''
}

async function confirmContact(): Promise<void> {
  const current = item.value
  const text = contactDraft.value.trim()
  if (!current || !text || contactBusy.value || contactOverflow.value) return
  if (!contactRequestId.value) contactRequestId.value = crypto.randomUUID()
  contactBusy.value = true
  contactError.value = ''
  try {
    const result = await contactItem(
      current.item_id,
      text,
      contactRequestId.value,
      props.watchId ?? bestScore.value?.watch_id ?? undefined,
    )
    if (result.ok) {
      toast.success(result.duplicate ? '这条刚才已经发过了，没有重复发送' : `已发送给 ${contactRecipient.value}`)
      contactOpen.value = false
      contactStep.value = 'edit'
      await reloadDetail()
    } else {
      // unconfirmed：可能已发出，提示去闲鱼确认，别重复发
      toast.info('消息可能已经发出去了：去闲鱼 App 里确认一下，别再点一次，以免重复打扰卖家。')
      contactOpen.value = false
      contactStep.value = 'edit'
      await reloadDetail()
    }
  } catch (problem) {
    const message = problem instanceof Error ? problem.message : '发送失败，再试一次。'
    contactError.value = message
    toast.error(message)
    // 失败后回到编辑步，幂等键保留：用户重试还是同一次请求，不会发出两条
    contactStep.value = 'edit'
  } finally {
    contactBusy.value = false
  }
}

const contactStatusLabel: Record<string, string> = {
  sent: '已发出',
  unconfirmed: '未确认',
  failed: '失败',
  blocked: '被拦',
}

const contactStatusClass: Record<string, string> = {
  sent: 'text-jade',
  unconfirmed: 'text-ochre',
  failed: 'text-red',
  blocked: 'text-red',
}

const feedbackOptions: Array<{ value: Exclude<FeedbackValue, ''>; label: string }> = [
  { value: 'good', label: '值得聊' },
  { value: 'bad', label: '不合适' },
  { value: 'deal', label: '已成交' },
]

function feedbackClass(value: Exclude<FeedbackValue, ''>): string {
  if (feedback.value !== value) return ''
  if (value === 'good') return 'border-jade bg-jade/10 text-jade'
  if (value === 'bad') return 'border-red bg-red/10 text-red'
  return 'border-ink bg-ink/5 text-ink'
}
</script>

<template>
  <Drawer
    :open="open"
    title="商品详情"
    :subtitle="itemId ?? undefined"
    @close="emit('close')"
  >
    <div v-if="detailError && !item" class="px-6 py-6">
      <StateBlock
        kind="error"
        title="详情没读出来"
        :description="detailError"
      >
        <button type="button" class="btn btn-ghost" @click="reloadDetail()">
          <Icon name="refresh" :size="13" /> 重试
        </button>
      </StateBlock>
    </div>

    <div v-else-if="!item" class="space-y-4 px-6 py-6">
      <div class="skel h-[86px] w-full"></div>
      <div class="skel h-4 w-4/5"></div>
      <div class="skel h-4 w-2/5"></div>
      <div class="skel h-24 w-full"></div>
      <div class="skel h-32 w-full"></div>
    </div>

    <template v-else>
      <div v-if="detailError" class="border-b border-line px-6 py-3">
        <InlineNote tone="error">
          详情只读到缓存，部分内容可能不全：{{ detailError }}
          <button type="button" class="ml-1 underline underline-offset-2" @click="reloadDetail()">重试</button>
        </InlineNote>
      </div>

      <section class="border-b border-line px-6 py-5">
        <div v-if="images.length" class="flex gap-2 overflow-x-auto pb-1">
          <a
            v-for="(pic, index) in images.slice(0, 8)"
            :key="`${pic}-${index}`"
            :href="pic"
            target="_blank"
            rel="noreferrer"
            class="shrink-0"
            :title="`查看第 ${index + 1} 张原图`"
          >
            <Thumb :src="pic" :alt="`商品图 ${index + 1}`" size-class="h-[86px] w-[86px]" :icon-size="18" />
          </a>
        </div>
        <p v-else class="text-[12px] text-ink-2">这条没有抓到图片，去原页面看实拍更稳。</p>
      </section>

      <section class="border-b border-line px-6 py-5">
        <h3 class="text-[18px] font-semibold leading-snug tracking-[-0.02em] text-ink">{{ item.title }}</h3>
        <p class="mt-1.5 flex flex-wrap items-center gap-x-2 gap-y-1 text-[11.5px] text-ink-2">
          <span v-if="item.area">{{ item.area }}</span>
          <span v-if="item.seller_nick" class="text-muted">卖家 {{ item.seller_nick }}</span>
          <span class="text-muted">{{ item.publish_at ? `${timeAgo(item.publish_at)}发布` : '发布时间未知' }}</span>
        </p>

        <div class="mt-3 flex flex-wrap items-end gap-x-2.5 gap-y-1.5">
          <span class="num text-[34px] font-semibold leading-none tracking-[-0.03em] text-ink">
            {{ fmtMoney(item.price, '未标价') }}
          </span>
          <span v-if="item.original_price" class="num text-[12px] leading-none text-muted line-through">
            原价 {{ fmtMoney(item.original_price) }}
          </span>
          <span
            v-if="discountLabel"
            class="rounded-full border px-2 py-[3px] text-[10.5px] leading-none"
            :class="(discount ?? 0) >= 0 ? 'border-jade/50 text-jade' : 'border-red/50 text-red'"
          >
            {{ discountLabel }}
          </span>
        </div>

        <div class="mt-3 max-w-[320px]">
          <MedianBar :price="item.price" :median="dealLine" />
        </div>

        <div class="mt-3 flex flex-wrap items-center gap-x-4 gap-y-1 text-[11px] text-ink-2">
          <span>想要 {{ fmtNumber(item.want_cnt, '未知') }}</span>
          <span
            v-if="item.sold_at"
            class="inline-flex items-center gap-1 rounded-full border border-ink/30 bg-ink/5 px-2 py-[2px] text-[10.5px] leading-none text-ink"
          >
            {{ soldLabel(item) }}
            <template v-if="item.sold_source === 'manual'"> · 人工</template>
          </span>
          <span v-else>状态 {{ item.status || '未知' }}</span>
          <span v-if="item.transport_fee === 0">包邮</span>
          <span v-else-if="item.transport_fee">运费 {{ fmtMoney(item.transport_fee) }}</span>
        </div>

        <div class="mt-3 flex flex-wrap items-center gap-2">
          <button type="button" class="btn btn-quiet btn-sm" :disabled="soldBusy" @click="toggleSold">
            {{ soldBusy ? '保存中…' : item.sold_at ? '恢复在售' : '标记已售' }}
          </button>
          <span class="text-[10px] text-muted">
            {{ item.status_checked_at ? `在售状态复核于 ${timeAgo(item.status_checked_at)}` : '还没复核过在售状态' }}
          </span>
        </div>
      </section>

      <section class="border-b border-line px-6 py-5">
        <div class="flex items-baseline justify-between gap-4">
          <h3 class="text-[14.5px] font-semibold tracking-[-0.01em] text-ink">价格轨迹</h3>
          <span class="num text-[10px] text-muted">共 {{ snapshots.length }} 次记录</span>
        </div>
        <div v-if="snapshotPoints.length >= 2" class="mt-3">
          <LineChart :points="snapshotPoints" :height="104" aria-label="这条商品的价格轨迹" />
        </div>
        <p v-else class="mt-2 text-[12px] leading-relaxed text-ink-2">
          还没记到第二次价格。同一条商品被扫到两轮后，这里会画出它降没降价。
        </p>
      </section>

      <section class="border-b border-line px-6 py-5">
        <div class="flex items-start justify-between gap-4">
          <div>
            <h3 class="text-[14.5px] font-semibold tracking-[-0.01em] text-ink">评分构成</h3>
            <p class="mt-1 text-[11px] text-ink-2">价格 + 成色 + 卖家 + 新鲜度 + 竞争 + 加分 - 风险 - 匹配，最后统一封顶</p>
          </div>
          <ScoreMark :score="score" :verdict="verdict" size="lg" stack />
        </div>

        <div v-if="breakdownRows.length && typeof score === 'number'" class="mt-4 space-y-1.5">
          <BreakdownRow
            v-for="(row, index) in breakdownRows"
            :key="row.label"
            :label="row.label"
            :value="row.value"
            :max="maxBreakdown"
            :index="index"
          />
          <div class="mt-2 flex items-center justify-between border-t border-line pt-2 text-[11px]">
            <span class="text-ink-2">
              规则总分 <span class="text-[9.5px] text-muted">含基础分，逐项相加后取整</span>
            </span>
            <span class="num text-ink">{{ score }} 分</span>
          </div>
        </div>
        <p v-else class="mt-3 text-[12px] text-ink-2">这条还没评分，等下一轮扫描。</p>

        <div v-if="reasons.length" class="mt-5">
          <h4 class="text-[11.5px] text-ink-2">理由</h4>
          <ol class="mt-2 border-t border-line">
            <li
              v-for="(reason, index) in reasons"
              :key="index"
              class="flex gap-3 border-b border-line/70 py-2 text-[12px] leading-relaxed text-ink"
            >
              <span class="num mt-[1px] shrink-0 text-[10px] text-grey">
                {{ String(index + 1).padStart(2, '0') }}
              </span>
              <span>{{ reason }}</span>
            </li>
          </ol>
        </div>

        <div v-if="flags.length" class="mt-4 flex flex-wrap gap-1.5">
          <span
            v-for="flag in flags"
            :key="flag"
            class="rounded-full border border-line px-2 py-[2px] text-[10px]"
            :class="{
              'text-red': flagTone(flag) === 'red',
              'text-jade': flagTone(flag) === 'jade',
              'text-ink-2': flagTone(flag) === 'muted',
            }"
          >
            {{ flag }}
          </span>
        </div>
      </section>

      <section class="border-b border-line px-6 py-5">
        <div class="flex items-center justify-between gap-4">
          <h3 class="text-[14.5px] font-semibold tracking-[-0.01em] text-ink">AI 复核</h3>
          <div class="flex flex-wrap items-center justify-end gap-2">
            <button type="button" class="btn btn-quiet btn-sm" :disabled="aiBusy" @click="runAiReview">
              <Icon name="refresh" :size="12" />
              {{ aiBusy ? '复核中…' : llm ? '重新复核' : '让 AI 复核' }}
            </button>
            <span v-if="llm?.model" class="num text-[10px] text-muted">
              {{ llm?.model }}<template v-if="llm?.prompt_version"> · {{ llm?.prompt_version }}</template>
            </span>
            <span
              v-if="llm && !llm.error"
              class="rounded-full border px-2 py-[2px] text-[10px] leading-none"
              :class="chipTone[aiVerdict.tone]"
            >
              {{ aiVerdict.label }}
            </span>
            <span
              v-if="aiScore !== null"
              class="num rounded-full border border-line px-2 py-[2px] text-[10px] leading-none text-ink-2"
              :title="aiScoreTitle || 'AI 综合分，用于「AI 优先」排序'"
            >
              AI {{ aiScore }}
            </span>
            <span
              v-if="llm?.images_used"
              class="rounded-full border border-line px-2 py-[2px] text-[10px] leading-none text-ink-2"
              :title="`本次把 ${llm.images_used} 张实拍图一起发给了模型`"
            >
              已看 {{ llm.images_used }} 张图
            </span>
            <span
              v-else-if="llm?.vision_fallback"
              class="rounded-full border border-ochre/50 px-2 py-[2px] text-[10px] leading-none text-ochre"
              :title="llm?.vision_error || '模型不支持图片，已退回纯文字'"
            >
              图片未发送
            </span>
          </div>
        </div>

        <div v-if="aiStale" class="mt-3 rounded-[10px] border border-ochre/40 bg-ochre/5 px-3 py-2">
          <p class="text-[11.5px] leading-relaxed text-ochre">
            这条的 AI 结论已过期：价格、描述、成色或卖家信息变过。点右上角「重新复核」再判断，别拿旧结论做决定。
          </p>
        </div>
        <div v-else-if="aiConflictText" class="mt-3 rounded-[10px] border border-line bg-paper-2 px-3 py-2">
          <p class="text-[11.5px] leading-relaxed text-ink-2">
            规则分与 AI 看法不一致：{{ aiConflictText }}。两边依据都在下面，看完再定。
          </p>
        </div>

        <template v-if="llm && !llm.error">
          <p v-if="llm?.summary" class="mt-2.5 text-[12.5px] leading-relaxed text-ink">{{ llm?.summary }}</p>
          <p v-if="llm?.condition" class="mt-1 text-[11.5px] leading-relaxed text-ink-2">
            成色判断：{{ llm?.condition }}
          </p>

          <div v-if="retailInfo" class="mt-3 rounded-[10px] border border-line bg-paper px-3 py-2.5">
            <div class="flex items-start justify-between gap-2">
              <div class="flex items-center gap-1.5">
                <p class="text-[10.5px] tracking-[0.08em] text-muted">型号 / 一手价</p>
                <span
                  v-if="retailInfo.source === 'web'"
                  class="rounded-full border border-line px-1.5 py-[1px] text-[9px] leading-none text-ink-2"
                >
                  联网查价
                </span>
              </div>
              <span
                v-if="retailInfo.bonus"
                class="num rounded-full border px-2 py-[2px] text-[10px] leading-none"
                :class="retailInfo.bonus > 0 ? 'border-jade/50 text-jade' : 'border-red/50 text-red'"
                :title="`一手折扣对 AI 分的修正（上限 ±6）`"
              >
                折扣修正 {{ retailInfo.bonus > 0 ? '+' : '' }}{{ retailInfo.bonus }}
              </span>
            </div>
            <p class="mt-1 text-[12.5px] leading-relaxed text-ink">
              {{ retailInfo.model }}
              <span v-if="retailInfo.year" class="text-muted"> · {{ retailInfo.year }} 年</span>
            </p>
            <p v-if="retailInfo.price !== null" class="mt-0.5 text-[11.5px] leading-relaxed text-ink-2">
              一手价 {{ fmtRetail(retailInfo.price) }}
              <template v-if="retailInfo.discount !== null">
                · 现价 {{ fmtMoney(item?.price) }} · {{ retailDiscountText }}
              </template>
            </p>
            <p
              v-if="retailInfo.basis || retailInfo.confidence || retailInfo.note"
              class="mt-0.5 text-[10.5px] leading-relaxed text-muted"
            >
              {{ retailInfo.basis }}
              <template v-if="retailInfo.modelConfidence"> · 型号置信度 {{ Math.round(retailInfo.modelConfidence * 100) }}%</template>
              <template v-if="retailInfo.confidence"> · 价格置信度 {{ Math.round(retailInfo.confidence * 100) }}%</template>
              <template v-if="retailInfo.note"> · {{ retailInfo.note }}</template>
              <a
                v-if="retailInfo.url"
                :href="retailInfo.url"
                target="_blank"
                rel="noreferrer"
                class="ml-1 underline decoration-line underline-offset-2 hover:text-ink"
              >查看来源</a>
            </p>
          </div>

          <div
            v-if="llm?.image_findings?.length"
            class="mt-3 rounded-[10px] border border-ochre/40 bg-ochre/5 px-3 py-2.5"
          >
            <p class="text-[10.5px] tracking-[0.08em] text-ochre">图片里看到的</p>
            <ul class="mt-1.5 space-y-1">
              <li
                v-for="(entry, index) in llm?.image_findings ?? []"
                :key="index"
                class="flex gap-2 text-[11.5px] leading-relaxed text-ink"
              >
                <Icon name="alert" :size="10" class="mt-[3px] shrink-0 text-ochre" />
                <span>{{ entry }}</span>
              </li>
            </ul>
          </div>

          <p v-if="llm?.reply_analysis" class="mt-2.5 rounded-[10px] bg-paper px-3 py-2 text-[11.5px] leading-relaxed text-ink-2">
            卖家回复判断：{{ llm?.reply_analysis }}
          </p>

          <div v-if="llm?.ask_seller" class="mt-3 border-l-2 border-red bg-paper-2/60 px-3 py-2.5">
            <div class="flex items-start justify-between gap-2">
              <p class="text-[10.5px] tracking-[0.08em] text-muted">该问卖家什么</p>
              <div class="flex items-center gap-1">
                <button
                  type="button"
                  class="btn btn-quiet btn-sm -mt-1 px-1.5"
                  @click="openContact"
                >
                  <Icon name="send" :size="12" />
                  发给卖家
                </button>
                <button
                  type="button"
                  class="btn btn-quiet btn-sm -mr-1 -mt-1 px-1.5"
                  @click="copyAsk(llm?.ask_seller)"
                >
                  <Icon name="copy" :size="12" />
                  {{ copied ? '已复制' : '复制' }}
                </button>
              </div>
            </div>
            <p class="mt-1 text-[12.5px] leading-relaxed text-ink">{{ llm?.ask_seller }}</p>

            <div v-if="contactOpen" class="mt-3 border-t border-line pt-3">
              <template v-if="contactStep === 'edit'">
                <label class="text-[10.5px] tracking-[0.08em] text-muted" for="contact-draft">
                  发给 {{ contactRecipient }}
                </label>
                <textarea
                  id="contact-draft"
                  v-model="contactDraft"
                  rows="4"
                  class="field mt-1.5 w-full resize-none text-[12.5px] leading-relaxed"
                  :class="{ 'border-red': contactOverflow }"
                  placeholder="想问卖家什么，改好再发"
                ></textarea>
                <div class="mt-1.5 flex items-center justify-between gap-3">
                  <span class="num text-[10px]" :class="contactOverflow ? 'text-red' : 'text-muted'">
                    {{ contactDraft.length }}/{{ CONTACT_MAX_LEN }}
                  </span>
                  <div class="flex items-center gap-1.5">
                    <button type="button" class="btn btn-ghost btn-sm" @click="closeContact">取消</button>
                    <button
                      type="button"
                      class="btn btn-quiet btn-sm"
                      :disabled="!contactDraft.trim() || contactOverflow || contactBusy"
                      @click="stepToConfirm"
                    >
                      下一步 <Icon name="arrowRight" :size="12" />
                    </button>
                  </div>
                </div>
              </template>

              <template v-else>
                <div class="rounded-[10px] border border-red/40 bg-red/5 px-3 py-2.5">
                  <p class="text-[11.5px] leading-relaxed text-red">
                    将真实发送给 {{ contactRecipient }}，内容无法撤回。发送用的是你的闲鱼账号，频率太高可能被平台限制。
                  </p>
                  <p v-if="recentSameText" class="mt-1 text-[11px] leading-relaxed text-red">
                    注意：24 小时内已经给这位卖家发过一模一样的话。
                  </p>
                </div>
                <p class="mt-2.5 rounded-[10px] bg-paper px-3 py-2 text-[12.5px] leading-relaxed text-ink">
                  {{ contactDraft }}
                </p>
                <div class="mt-2.5 flex items-center justify-between gap-3">
                  <span class="num text-[10px] text-muted">确认后不可撤回</span>
                  <div class="flex items-center gap-1.5">
                    <button type="button" class="btn btn-ghost btn-sm" @click="backToEdit">返回修改</button>
                    <button
                      type="button"
                      class="btn btn-primary btn-sm"
                      :disabled="contactBusy"
                      @click="confirmContact"
                    >
                      <Icon name="send" :size="12" />
                      {{ contactBusy ? '发送中…' : '确认发送' }}
                    </button>
                  </div>
                </div>
              </template>

              <p v-if="contactError" class="mt-2 text-[11px] leading-relaxed text-red">{{ contactError }}</p>
              <p v-if="contactBusy" class="mt-2 flex items-center gap-1.5 text-[11px] text-muted">
                <Icon name="loader" :size="12" class="animate-spin" /> 正在用你的账号打开会话并发送，大约需要十几秒…
              </p>
            </div>

            <ul v-else-if="messages.length" class="mt-3 space-y-1.5 border-t border-line pt-2.5">
              <li
                v-for="record in messages.slice(0, 3)"
                :key="record.id"
                class="flex items-baseline gap-2 text-[11px] leading-relaxed"
              >
                <span class="num shrink-0 text-muted">{{ fmtStamp(record.created_at).slice(6) }}</span>
                <span
                  class="shrink-0"
                  :class="contactStatusClass[record.status] ?? 'text-muted'"
                  :title="record.reason ?? undefined"
                >
                  {{ contactStatusLabel[record.status] ?? record.status }}
                </span>
                <span class="min-w-0 flex-1 truncate text-ink-2" :title="record.text">{{ record.text }}</span>
              </li>
            </ul>
          </div>

          <div class="mt-4 border-t border-line pt-3">
            <div class="flex items-center justify-between gap-3">
              <h4 class="text-[11px] text-ink-2">卖家回复 · 让 AI 再判断</h4>
              <span class="text-[9.5px] text-muted">只分析，不发消息</span>
            </div>
            <div v-if="followups.length" class="mt-2 space-y-2">
              <template v-for="entry in followups" :key="entry.id">
                <div v-if="entry.role === 'seller'" class="flex justify-end">
                  <p class="max-w-[88%] rounded-[10px] rounded-br-[3px] bg-ink px-3 py-2 text-[11.5px] leading-relaxed text-paper">
                    {{ entry.text }}
                  </p>
                </div>
                <div v-else class="max-w-[92%] rounded-[10px] rounded-bl-[3px] border border-line bg-paper-2 px-3 py-2">
                  <div class="flex flex-wrap items-center gap-1.5">
                    <span
                      v-if="entry.payload?.verdict"
                      class="rounded-full border px-1.5 py-[1px] text-[9.5px] leading-none"
                      :class="chipTone[verdictChip(entry.payload.verdict).tone]"
                    >
                      {{ verdictChip(entry.payload.verdict).label }}
                    </span>
                    <span class="text-[9.5px] text-muted">AI</span>
                  </div>
                  <p class="mt-1 text-[11.5px] leading-relaxed text-ink">{{ entry.text }}</p>
                  <p
                    v-if="entry.payload?.ask_seller"
                    class="mt-1 text-[10.5px] leading-relaxed text-ink-2"
                  >
                    下一句：{{ entry.payload.ask_seller }}
                  </p>
                </div>
              </template>
            </div>
            <textarea
              v-model="followupDraft"
              rows="3"
              class="field mt-2.5 w-full resize-none text-[12px] leading-relaxed"
              placeholder="把卖家在闲鱼里的回复粘贴到这里，例如「电池健康 92%，无拆修，可以验机」"
              :disabled="followupBusy"
            ></textarea>
            <div class="mt-1.5 flex items-center justify-between gap-3">
              <span class="num text-[10px]" :class="followupDraft.length > 2000 ? 'text-red' : 'text-muted'">
                {{ followupDraft.length }}/2000
              </span>
              <button
                type="button"
                class="btn btn-quiet btn-sm"
                :disabled="!followupDraft.trim() || followupDraft.length > 2000 || followupBusy"
                @click="submitFollowup"
              >
                <Icon name="send" :size="12" />
                {{ followupBusy ? '分析中…' : '结合回复分析' }}
              </button>
            </div>
            <p v-if="followupError" class="mt-1.5 text-[11px] leading-relaxed text-red">{{ followupError }}</p>
          </div>

          <div v-if="llm?.missing_info?.length" class="mt-4">
            <h4 class="text-[11px] text-ink-2">还缺的信息</h4>
            <ul class="mt-1.5 space-y-1">
              <li
                v-for="(entry, index) in llm?.missing_info ?? []"
                :key="index"
                class="flex gap-2 text-[11.5px] leading-relaxed text-ink"
              >
                <span class="mt-[7px] h-px w-2 shrink-0 bg-grey" aria-hidden="true"></span>
                <span>{{ entry }}</span>
              </li>
            </ul>
          </div>

          <div v-if="llm?.risks?.length" class="mt-4">
            <h4 class="text-[11px] text-ink-2">可能的风险</h4>
            <ul class="mt-1.5 space-y-1">
              <li
                v-for="(entry, index) in llm?.risks ?? []"
                :key="index"
                class="flex gap-2 text-[11.5px] leading-relaxed text-ink"
              >
                <Icon name="alert" :size="11" class="mt-[3px] shrink-0 text-red" />
                <span>{{ entry }}</span>
              </li>
            </ul>
          </div>

          <p v-if="llm?.confidence" class="mt-4 text-[10.5px] text-muted">
            模型置信度 <span class="num">{{ Math.round((llm?.confidence ?? 0) * 100) }}%</span>
          </p>
        </template>

        <p v-else-if="llm?.error" class="mt-2.5 text-[12px] leading-relaxed text-red">
          AI 这次没跑通：{{ llm?.error }}
        </p>

        <p v-else class="mt-2.5 text-[12px] leading-relaxed text-ink-2">
          这条还没做过 AI 复核。点右上角「让 AI 复核」，只分析这一条，不碰其它候选，也不会自动重复调用。
        </p>
      </section>

      <section class="border-b border-line px-6 py-5">
        <h3 class="text-[14.5px] font-semibold tracking-[-0.01em] text-ink">卖家</h3>
        <template v-if="seller">
          <div class="mt-1.5 flex items-baseline gap-2">
            <span class="text-[13px] text-ink">{{ seller.nick || item.seller_nick || '匿名卖家' }}</span>
            <span class="text-[11px] text-muted">{{ seller.city || '' }}</span>
          </div>
          <dl class="mt-3 grid grid-cols-2 gap-x-5 gap-y-2 text-[11.5px]">
            <div class="flex items-baseline justify-between gap-2 border-b border-line/70 pb-1">
              <dt class="text-muted">信用</dt>
              <dd class="text-ink">{{ seller.credit_text || '暂无' }}</dd>
            </div>
            <div class="flex items-baseline justify-between gap-2 border-b border-line/70 pb-1">
              <dt class="text-muted">芝麻</dt>
              <dd class="text-ink">{{ seller.zhima ? '已认证' : '未认证' }}</dd>
            </div>
            <div class="flex items-baseline justify-between gap-2 border-b border-line/70 pb-1">
              <dt class="text-muted">注册</dt>
              <dd class="num text-ink">{{ fmtYears(seller.reg_days) }}</dd>
            </div>
            <div class="flex items-baseline justify-between gap-2 border-b border-line/70 pb-1">
              <dt class="text-muted">在售</dt>
              <dd class="num text-ink">{{ fmtNumber(seller.item_count) }}</dd>
            </div>
            <div class="flex items-baseline justify-between gap-2 border-b border-line/70 pb-1">
              <dt class="text-muted">已售</dt>
              <dd class="num text-ink">{{ fmtNumber(seller.sold_count) }}</dd>
            </div>
            <div class="flex items-baseline justify-between gap-2 border-b border-line/70 pb-1">
              <dt class="text-muted">24h 回复率</dt>
              <dd class="num text-ink">{{ fmtRatio(seller.reply_ratio) }}</dd>
            </div>
            <div class="flex items-baseline justify-between gap-2 border-b border-line/70 pb-1">
              <dt class="text-muted">好评率</dt>
              <dd class="num text-ink">{{ fmtRatio(seller.good_ratio) }}</dd>
            </div>
            <div class="flex items-baseline justify-between gap-2 border-b border-line/70 pb-1">
              <dt class="text-muted">评价</dt>
              <dd class="num text-ink">{{ fmtNumber(seller.rate_total) }} 条</dd>
            </div>
          </dl>
          <div v-if="seller.tags?.length" class="mt-3 flex flex-wrap gap-1.5">
            <span
              v-for="tag in seller.tags"
              :key="tag"
              class="rounded-full border border-line px-2 py-[2px] text-[10px] text-ink-2"
            >
              {{ tag }}
            </span>
          </div>
        </template>
        <template v-else>
          <div class="mt-1.5 flex flex-wrap items-baseline gap-x-2 gap-y-1">
            <span class="text-[13px] text-ink">{{ item.seller_nick || '匿名卖家' }}</span>
          </div>
          <p class="mt-2 text-[12px] leading-relaxed text-ink-2">
            缓存里还没有卖家画像（信用 / 注册年限 / 回复率）。等下一轮详情抓取，或先点「打开闲鱼」看原页面。
          </p>
        </template>
      </section>

    </template>

    <template v-if="item" #footer>
      <div class="flex flex-wrap items-center gap-2">
        <a :href="itemLink" target="_blank" rel="noreferrer" class="btn btn-primary">
          打开闲鱼
          <Icon name="external" :size="13" />
        </a>
        <button type="button" class="btn btn-ghost h-9 px-3 text-[11.5px]" @click="copyLink">
          <Icon :name="linkCopied ? 'check' : 'link'" :size="13" />
          {{ linkCopied ? '已复制' : '复制链接' }}
        </button>
        <span class="mx-0.5 h-4 w-px bg-line" aria-hidden="true"></span>
        <button
          v-for="option in feedbackOptions"
          :key="`f-${option.value}`"
          type="button"
          class="btn btn-ghost h-8 rounded-full px-2.5 text-[11.5px]"
          :class="feedbackClass(option.value)"
          :disabled="saving"
          @click="mark(option.value)"
        >
          {{ option.label }}
        </button>
        <span v-if="score !== null" class="num ml-auto text-[10.5px]" :class="toneText(scoreTone(score))">
          {{ score }} 分
        </span>
      </div>
    </template>
  </Drawer>
</template>
