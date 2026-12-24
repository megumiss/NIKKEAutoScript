<script setup lang="ts">
export type MarkerKind = 'enemy' | 'boss' | 'ex' | 'mechanism' | 'elevator' | 'execution' | 'destination' | 'scout' | 'squad' | 'barrier' | 'collectible'
withDefaults(defineProps<{ kind: MarkerKind; state?: string; size?: number }>(), { state: 'visible', size: 22 })
</script>

<template>
  <svg class="campaign-marker" :class="[kind, state]" :width="size" :height="size" viewBox="-16 -16 32 32" aria-hidden="true">
    <template v-if="kind === 'enemy' || kind === 'boss' || kind === 'ex'">
      <path v-if="kind === 'enemy'" class="body-fill" d="M 0 11 L -11 -8 H 11 Z" />
      <path v-else class="body-line" :d="kind === 'boss' ? 'M 0 13 L -13 -9 H 13 Z' : 'M 0 12 L -12 -8 H 12 Z'" />
      <template v-if="kind === 'ex'">
        <path class="body-fill" d="M -1.7 -4 H 1.7 L 1.1 3 H -1.1 Z" /><circle class="body-fill" cy="7" r="1.8" />
      </template>
      <template v-else-if="kind === 'boss'">
        <path class="body-fill" d="M -6 -2.5 L -3.6 -1.6 A 4.3 4.3 0 1 1 3.6 -1.6 L 6 -2.5 L 4 0.8 L 3 0.8 L 3 4 L 1.8 4 L 1.8 3 L 0.6 3 L 0.6 4 L -0.6 4 L -0.6 3 L -1.8 3 L -1.8 4 L -3 4 L -3 0.8 L -4 0.8 Z" />
        <circle class="body-hole" cx="-1.8" cy="0.5" r="1.1" /><circle class="body-hole" cx="1.8" cy="0.5" r="1.1" />
      </template>
      <template v-if="state === 'engaged'">
        <circle class="status-badge" cx="10" cy="10" r="6" />
        <path class="status-glyph" d="M 7 10 L 9 12 L 13 8" />
      </template>
    </template>
    <template v-else-if="kind === 'mechanism'">
      <path class="body-line" d="M -6 -13 H 6 L 13 -6 V 6 L 6 13 H -6 L -13 6 V -6 Z" />
      <path v-if="state === 'on'" class="body-line" d="M -6 0 L -2 5 L 7 -5" />
      <g v-else><path class="body-line" d="M -4 -4 A 4 4 0 1 1 2 0 Q 0 1 0 4" /><circle class="body-fill" cy="8" r="1" /></g>
    </template>
    <template v-else-if="kind === 'elevator'">
      <path class="body-line" d="M -12 -5 L 0 -13 L 12 -5 V 5 L 0 13 L -12 5 Z" />
      <path class="body-line" d="M -4 7 V -7 M -8 -3 L -4 -7 L 0 -3 M 4 -7 V 7 M 0 3 L 4 7 L 8 3" />
    </template>
    <template v-else-if="kind === 'execution'">
      <circle class="target-ring execution-ring" r="11.5" />
      <path class="target-ticks" d="M 0 -15 V -10.5 M 0 10.5 V 15 M -15 0 H -10.5 M 10.5 0 H 15" />
    </template>
    <template v-else-if="kind === 'destination'">
      <circle class="target-ring destination-ring" r="12" />
      <path class="target-ticks" d="M -9 -9 L -6 -6 M 9 -9 L 6 -6 M -9 9 L -6 6 M 9 9 L 6 6" />
    </template>
    <template v-else-if="kind === 'scout'">
      <circle class="target-ring scout-ring" r="11" />
      <circle class="body-fill" r="2.2" />
      <path class="target-ticks" d="M 0 -14.5 V -9 M 0 9 V 14.5 M -14.5 0 H -9 M 9 0 H 14.5" />
    </template>
    <path v-else-if="kind === 'squad'" class="body-fill" d="M 0 -11 L 9 9 L 0 4.5 L -9 9 Z" />
    <template v-else-if="kind === 'collectible'">
      <path class="collectible-bg" d="M 0 -12 L 11 0 L 0 12 L -11 0 Z" />
      <path v-if="state === 'confirmed'" class="collectible-glyph" d="M -4.5 0.5 L -1.2 3.8 L 5 -3.2" />
      <path v-else-if="state === 'likely_collected'" class="collectible-glyph" d="M -3.5 -2.5 A 3.5 3.5 0 1 1 2 1 Q 0 2 0 4.5 M 0 7.2 V 7.4" />
      <path v-else-if="state === 'blocked_ex' || state === 'unreachable'" class="collectible-glyph" d="M -3.8 -3.8 L 3.8 3.8 M 3.8 -3.8 L -3.8 3.8" />
      <circle v-else class="collectible-dot" r="3" />
    </template>
    <template v-else>
      <path class="barrier-line" d="M -11 0 H 11" />
      <rect class="body-fill" x="-14" y="-3.5" width="5" height="7" rx="1" /><rect class="body-fill" x="9" y="-3.5" width="5" height="7" rx="1" />
    </template>
  </svg>
</template>

<style scoped>
.campaign-marker { display:inline-block; flex:none; vertical-align:middle; overflow:visible; color:#ff718e; filter:drop-shadow(0 0 1.4px rgba(8,14,20,.9)); }
.campaign-marker.destination { color:#c998ff; }
.campaign-marker.scout { color:#64e5ff; }
.campaign-marker.mechanism { color:#a6b5c4; }
.campaign-marker.mechanism.on { color:#64df9b; }.campaign-marker.elevator { color:#64e5ff; }
.campaign-marker.squad { color:#eaf6ff; }.campaign-marker.execution { color:#ffd166; }
.campaign-marker.collectible { color:#ffbe4f; }
.campaign-marker.collectible.confirmed { color:#4ade80; }
.campaign-marker.collectible.likely_collected { color:#7dd3fc; }
.campaign-marker.collectible.blocked_ex { color:#c998ff; }
.campaign-marker.collectible.unreachable { color:#ff6b7a; }
.collectible-bg { fill:rgba(16,27,39,.88); stroke:currentColor; stroke-width:2px; stroke-linejoin:round; vector-effect:non-scaling-stroke; }
.collectible-glyph { fill:none; stroke:currentColor; stroke-width:2px; stroke-linecap:round; stroke-linejoin:round; vector-effect:non-scaling-stroke; }
.collectible-dot { fill:currentColor; stroke:none; }
.body-fill { fill:currentColor; stroke:none; }
.body-hole { fill:#101b27; stroke:none; }
.body-line,.status-glyph,.target-ring,.target-ticks { fill:none; stroke:currentColor; stroke-width:1.8px; stroke-linejoin:round; stroke-linecap:round; vector-effect:non-scaling-stroke; }
.target-ring { stroke-width:2.1px; }
.destination-ring { stroke-dasharray:4.5 3.5; }
.scout-ring { stroke-dasharray:3 3; }
.target-ticks { stroke-width:1.6px; opacity:.9; }
.barrier-line { fill:none; stroke:currentColor; stroke-width:3.5px; stroke-linecap:round; vector-effect:non-scaling-stroke; }
.status-badge { fill:#1e2c39; stroke:currentColor; stroke-width:1px; vector-effect:non-scaling-stroke; }
.status-glyph { stroke-width:1.3px; }
/* 记住的敌人用空心呈现且不减淡：填充转描边，骷髅的眼洞（镂空色）随之隐藏 */
.remembered .body-fill { fill:none; stroke:currentColor; stroke-width:1.6px; stroke-linejoin:round; vector-effect:non-scaling-stroke; }
.remembered .body-hole { visibility:hidden; }
.engaged { opacity:.55; }
</style>
