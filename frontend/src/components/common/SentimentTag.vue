<template>
  <el-tag :type="tagType" size="small">{{ sentiment }}</el-tag>
</template>

<script setup lang="ts">
import { computed } from 'vue'
const props = defineProps<{ sentiment: string }>()
const tagType = computed(() => {
  if (props.sentiment === '利好' || props.sentiment?.includes('好')) return 'success'
  if (props.sentiment === '利空' || props.sentiment?.includes('空')) return 'danger'
  return 'info'
})
</script>
