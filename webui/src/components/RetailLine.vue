<script setup lang="ts">
import { computed } from 'vue'
import type { ItemRow } from '../api'
import {
  fmtRetail,
  retailDiscountText,
  retailInfoOf,
  retailTone,
  retailToneClass,
  retailTitle,
} from '../lib/format'

const props = defineProps<{
  item: ItemRow
  compact?: boolean
}>()

const retail = computed(() => retailInfoOf(props.item))
const title = computed(() => retailTitle(props.item))
</script>

<template>
  <p
    v-if="retail"
    class="flex flex-wrap items-center gap-1 leading-none"
    :class="compact ? 'text-[9.5px]' : 'text-[10px]'"
    :title="title"
  >
    <span class="text-muted">{{ compact ? '一手' : '一手价' }} {{ fmtRetail(retail.price) }}</span>
    <span
      v-if="retail.discount !== null"
      class="num rounded-full border px-1.5 py-[1px] leading-none"
      :class="[retailToneClass(retailTone(retail.discount)), compact ? 'text-[9px]' : 'text-[9.5px]']"
    >
      {{ retailDiscountText(retail.discount) }}
    </span>
  </p>
</template>
