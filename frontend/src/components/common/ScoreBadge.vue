<template>
  <span class="score-badge" :class="scoreClass">{{ score }}</span>
</template>

<script setup lang="ts">
import { computed } from 'vue'
const props = defineProps<{ score: number }>()
const scoreClass = computed(() => {
  if (props.score >= 8) return 'score-high'
  if (props.score >= 6.5) return 'score-mid'
  return 'score-low'
})
</script>

<style scoped>
.score-badge {
  display: inline-block;
  padding: 2px 8px;
  border-radius: 4px;
  font-weight: 700;
  font-size: 13px;
}
.score-high { background: #fef0f0; color: #f56c6c; }
.score-mid { background: #fdf6ec; color: #e6a23c; }
.score-low { background: #f4f4f5; color: #909399; }
</style>
