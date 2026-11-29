<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from "vue";
import { api, humanBytes, type CacheStats } from "@/api/client";
import StatCard from "@/components/StatCard.vue";

const data = ref<CacheStats | null>(null);
const error = ref("");
const loading = ref(true);
let controller: AbortController | null = null;

async function load() {
  loading.value = true;
  error.value = "";
  controller?.abort();
  controller = new AbortController();
  try {
    data.value = await api.cache(controller.signal);
  } catch (e) {
    if ((e as Error).name !== "AbortError") error.value = String((e as Error).message || e);
  } finally {
    loading.value = false;
  }
}
onMounted(load);
onUnmounted(() => controller?.abort());

const stats = computed<CacheStats>(() => data.value ?? {});
const usedPct = computed(() => {
  // 后端给了就直用（已处理好「未设上限」的情况），否则本地兜底算一次
  if (typeof stats.value.used_pct === "number") return stats.value.used_pct;
  const max = stats.value.max_bytes || 0;
  if (!max) return 0;
  return Math.min(100, Math.round(((stats.value.bytes || 0) / max) * 100));
});
const capped = computed(() => (stats.value.max_bytes || 0) > 0);
</script>

<template>
  <div>
    <h1 class="page-title">缓存</h1>
    <p class="page-sub">磁盘缓存占用与清理统计 · <button class="ghost" @click="load">刷新</button></p>

    <div v-if="loading" class="state">加载中……</div>
    <div v-else-if="error" class="state error">加载失败：{{ error }}</div>
    <template v-else>
      <div class="card" style="margin-bottom: 16px">
        <div class="stat-label">容量水位（{{ capped ? usedPct + "%" : "未设上限" }}）</div>
        <div class="meter" style="height: 12px">
          <span :style="{ width: usedPct + '%' }" />
        </div>
        <div class="stat-hint">
          <template v-if="capped">
            已用 {{ humanBytes(stats.bytes) }} / 上限 {{ humanBytes(stats.max_bytes) }}
            · 超过上限会按最后访问时间自动淘汰旧文件
          </template>
          <template v-else>
            已用 {{ humanBytes(stats.bytes) }} · 当前未设上限（建议在 `.env` 里配置 MIRROR_MAX_CACHE_BYTES）
          </template>
        </div>
      </div>
      <div class="grid">
        <StatCard label="缓存占用" :value="humanBytes(stats.bytes)" />
        <StatCard label="单文件上限" :value="humanBytes(stats.max_file_bytes)" hint="超过则不落盘，仍正常转发" />
        <StatCard label="LRU 淘汰" :value="humanBytes(stats.evicted_bytes)" hint="因容量上限被驱逐" />
        <StatCard label="过期清扫" :value="humanBytes(stats.swept_bytes)" hint="TTL 到期清理" />
      </div>
    </template>
  </div>
</template>
