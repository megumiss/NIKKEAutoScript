<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import type { CalendarItem } from './eventCalendarLayout'

const props = defineProps<{
  item: CalendarItem
  category: string
  status: string
  warning: boolean
  subtype: string
  timings: { label: string; value: string; emphasis?: boolean }[]
  placeholder: string
  eager?: boolean
}>()

const failed = ref<string[]>([])
const layers = computed(() => {
  const item = props.item
  if (item.banner_mode === 'pass_composite') {
    return [
      { kind: 'background', url: item.background_url },
      { kind: 'character', url: item.character_url },
      { kind: 'logo', url: item.banner_url },
    ].filter(layer => layer.url)
  }
  return item.banner_mode === 'image' && item.banner_url ? [{ kind: 'banner', url: item.banner_url }] : []
})
const visibleLayers = computed(() => layers.value.filter(layer => !failed.value.includes(layer.kind)))
watch(layers, () => { failed.value = [] })
</script>

<template>
  <article class="calendar-activity" :data-category="item.category">
    <div class="activity-art" :data-mode="item.banner_mode">
      <img v-for="layer in visibleLayers" :key="`${layer.kind}:${layer.url}`" :class="`art-${layer.kind}`"
        :src="layer.url" alt="" :loading="eager ? 'eager' : 'lazy'" decoding="async" referrerpolicy="no-referrer"
        @error="failed.push(layer.kind)" />
      <span v-if="!visibleLayers.length" class="activity-placeholder">{{ placeholder }}</span>
    </div>
    <div class="activity-body">
      <div class="activity-badges">
        <span class="activity-category">{{ category }}</span>
        <span v-if="subtype" class="activity-category">{{ subtype }}</span>
        <span class="activity-status" :class="{ 'is-warning': warning }">{{ status }}</span>
      </div>
      <h3>{{ item.title }}</h3>
      <p v-if="item.subtitle && item.subtitle !== item.title" class="activity-subtitle">{{ item.subtitle }}</p>
      <dl class="activity-times">
        <div v-for="timing in timings" :key="timing.label">
          <dt>{{ timing.label }}</dt><dd :class="{ emphasis: timing.emphasis }">{{ timing.value }}</dd>
        </div>
      </dl>
    </div>
  </article>
</template>

<style scoped>
.calendar-activity { min-width:0; overflow:hidden; border:1px solid var(--border); border-radius:10px; background:var(--calendar-subtle); }
.activity-art { position:relative; display:grid; width:100%; aspect-ratio:3 / 1; place-items:center; overflow:hidden; border-bottom:1px solid var(--border); background:var(--calendar-item-wash); }
.activity-art img { position:absolute; display:block; }
.art-banner, .art-background { inset:0; width:100%; height:100%; object-fit:contain; }
.art-background { object-fit:cover; }
.art-character { top:-16%; left:0; width:49%; height:165%; object-fit:cover; object-position:top center; }
.art-logo { top:12%; right:5%; width:47%; height:76%; object-fit:contain; }
.activity-placeholder { padding:8px; color:var(--text-2); font-size:12px; text-align:center; }
.activity-body { padding:14px; }
.activity-badges { display:flex; flex-wrap:wrap; align-items:center; gap:6px; margin-bottom:9px; }
.activity-category, .activity-status { padding:3px 8px; border-radius:6px; font-size:11px; font-weight:650; line-height:1.4; }
.activity-category { background:var(--calendar-item-wash); color:var(--text); }
.activity-status { display:inline-flex; align-items:center; gap:5px; margin-inline-start:auto; color:var(--text-2); }
.activity-status::before { width:5px; height:5px; border-radius:50%; content:''; background:currentColor; }
.activity-status.is-warning { padding:3px 8px; color:var(--calendar-alert); background:var(--yellow-soft); }
.activity-body h3 { font-size:17px; font-weight:600; line-height:1.45; overflow-wrap:anywhere; }
.activity-subtitle { margin-top:5px; color:var(--text-2); font-size:12px; line-height:1.6; overflow-wrap:anywhere; }
.activity-times { margin-top:12px; padding:2px 10px; border-radius:8px; background:var(--calendar-surface); font-size:12px; line-height:1.5; font-variant-numeric:tabular-nums; }
.activity-times > div { display:flex; flex-wrap:wrap; align-items:baseline; justify-content:space-between; gap:3px 10px; padding:8px 0; }
.activity-times > div + div { border-top:1px solid var(--border); }
.activity-times dt { color:var(--text-2); }
.activity-times dd { margin:0; text-align:end; }
.activity-times .emphasis { color:var(--accent-2); font-size:13px; font-weight:700; }
</style>
