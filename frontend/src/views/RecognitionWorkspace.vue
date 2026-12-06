<script setup lang="ts">
import { computed } from 'vue'
import { useRoute } from 'vue-router'
import SolarProjects from '@/components/solar/SolarProjects.vue'
import RecognizeView from './RecognizeView.vue'

const route = useRoute()
const single = computed(() => route.query.mode === 'single' || Boolean(route.query.job))
const projectQuery = computed(() => {
  const query = { ...route.query }
  delete query.mode
  delete query.job
  return query
})
</script>

<template>
  <div class="recognition-workspace">
    <header v-if="!single">
      <div>
        <h1>项目自动识别</h1>
        <p>创建或打开项目，导入观测图像，再选择照片开始识别。</p>
      </div>
      <RouterLink :to="{ path: '/recognize', query: { ...projectQuery, mode: 'single' } }">单图识别与历史任务</RouterLink>
    </header>
    <RouterLink v-else class="back" :to="{ path: '/recognize', query: projectQuery }">返回项目识别</RouterLink>
    <RecognizeView v-if="single" />
    <SolarProjects v-else require-project-choice />
  </div>
</template>

<style scoped>
.recognition-workspace { display: flex; flex: 1; flex-direction: column; min-width: 0; min-height: 0; }
header { display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 12px; padding: 16px 24px; border-bottom: 1px solid var(--border); }
h1 { margin: 0; font-size: 21px; }
p { margin: 4px 0 0; color: var(--text-secondary); }
a { color: var(--accent); font-size: 13px; }
.back { align-self: flex-start; margin: 12px 24px 0; }
</style>
