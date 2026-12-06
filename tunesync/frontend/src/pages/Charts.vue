<template>
  <div class="page">
    <div class="page-header">
      <div>
        <h2 class="page-title">热歌榜单</h2>
        <div class="page-subtitle">
          各平台实时榜单 → 每晚 00:00 自动下载刮削并推送为歌单；缺歌自动补齐，歌单名带日期，旧日期快照自动清理
        </div>
      </div>
    </div>

    <!-- 配置卡 -->
    <el-card shadow="never" class="cfg-card">
      <div class="cfg-row">
        <div class="cfg-item cfg-grow">
          <span class="cfg-label">推送目标（可多选）</span>
          <el-select v-model="config.targets" multiple collapse-tags style="width: 220px"
                     @change="saveConfig">
            <el-option label="Navidrome" value="navidrome" />
            <el-option label="飞牛音乐" value="feiniu" />
          </el-select>
        </div>
        <div class="cfg-item">
          <span class="cfg-label">歌单保留首数 (Top N)</span>
          <el-input-number v-model="config.top_n" :min="1" :max="100" :step="5" @change="saveConfig" />
        </div>
        <div class="cfg-item">
          <span class="cfg-label">缺歌自动下载刮削</span>
          <el-switch v-model="config.download_missing" @change="saveConfig" />
        </div>
        <div class="cfg-spacer" />
        <el-button type="primary" :loading="syncing" :icon="Refresh" @click="doSync">立即同步</el-button>
      </div>

      <!-- 按类型勾选 -->
      <div class="type-block">
        <div class="type-head">
          <span class="cfg-label">推送类型（勾选要推送的榜单类型，空 = 全部）</span>
          <div class="type-actions">
            <el-button link type="primary" size="small" @click="selectAllTypes">全选</el-button>
            <el-button link type="info" size="small" @click="clearTypes">清空</el-button>
          </div>
        </div>
        <div v-loading="typesLoading" class="type-chips">
          <button
            v-for="t in types"
            :key="t.name"
            class="type-chip"
            :class="{ on: config.chart_types.includes(t.name) }"
            @click="toggleType(t.name)"
          >
            {{ t.name }}
            <span class="type-plat">{{ t.platforms.map(p => platIcon(p)).join('') }}</span>
          </button>
          <span v-if="!typesLoading && !types.length" class="muted">加载类型中…</span>
        </div>
      </div>

      <div class="sync-status">
        <template v-if="status.updated_at">
          <span>上次同步：{{ status.updated_at }}</span>
          <span v-if="status.ok !== undefined" class="ok">· 成功 {{ status.ok }}/{{ status.total }} 张</span>
          <span v-if="status.local !== undefined" class="muted">· 本地命中 {{ status.local }}</span>
          <span v-if="status.downloaded !== undefined" class="muted">· 新下载 {{ status.downloaded }}</span>
          <span v-if="status.skipped !== undefined" class="muted">· 跳过 {{ status.skipped }}</span>
        </template>
        <span v-if="syncing" class="syncing">
          <el-icon class="is-loading"><Loading /></el-icon> 同步进行中…
        </span>
        <span v-if="!status.updated_at && !syncing" class="muted">尚未同步过，点「立即同步」生成首批榜单歌单</span>
      </div>
      <div v-if="status.errors && status.errors.length" class="err-box">
        <div v-for="e in status.errors" :key="e" class="err-line">⚠ {{ e }}</div>
      </div>
    </el-card>

    <!-- 平台卡片：展开后加载该平台榜单 -->
    <el-collapse v-model="expanded" class="plat-collapse">
      <el-collapse-item v-for="p in platforms" :key="p.key" :name="p.key">
        <template #title>
          <div class="plat-title">
            <span class="plat-icon">{{ p.icon }}</span>
            <span class="plat-name">{{ p.name }}</span>
            <el-tag v-if="!p.supported" type="info" size="small" effect="plain">暂未接入</el-tag>
            <span v-if="p.supported && chartData[p.key]?.charts" class="plat-count">
              {{ chartData[p.key].charts.length }} 个榜单
              <template v-if="selectedCount(p.key)">· 已选 {{ selectedCount(p.key) }}</template>
            </span>
          </div>
        </template>

        <el-alert v-if="!p.supported" :title="p.reason" type="info" :closable="false" />

        <div v-else v-loading="chartData[p.key]?.loading" class="charts-wrap">
          <div v-if="chartData[p.key]?.error" class="muted">{{ chartData[p.key].error }}</div>
          <div v-else-if="chartData[p.key]?.charts" class="chart-chips">
            <button
              v-for="c in chartData[p.key].charts"
              :key="c.id"
              class="chart-chip"
              :class="{ on: isSelected(c) }"
              @click="openPreview(p, c)"
            >
              <span class="chip-name">{{ c.name }}</span>
              <span class="chip-disp">{{ dispName(c.name) }}</span>
            </button>
          </div>
          <el-empty v-else description="展开以加载榜单" />
        </div>
      </el-collapse-item>
    </el-collapse>

    <!-- 歌曲预览抽屉 -->
    <el-drawer v-model="preview.visible" :title="previewTitle" size="420px" direction="rtl">
      <div v-loading="preview.loading">
        <el-alert type="info" :closable="false" class="preview-hint">
          同步时写入的歌单名（带日期，每晚刷新）：
          <b>{{ previewPlaylistName }}</b>
        </el-alert>
        <el-table :data="preview.tracks" max-height="62vh" size="small" border stripe>
          <el-table-column type="index" label="#" width="44" />
          <el-table-column prop="title" label="歌名" min-width="140" show-overflow-tooltip />
          <el-table-column prop="artist" label="歌手" min-width="110" show-overflow-tooltip />
        </el-table>
        <el-empty v-if="!preview.loading && !preview.tracks.length" description="该榜单暂无曲目" />
      </div>
    </el-drawer>
  </div>
</template>

<script setup>
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { Loading, Refresh } from '@element-plus/icons-vue'
import {
  getChartConfig, getChartList, getChartPlatforms, getChartStatus, getChartTracks,
  getChartTypes, putChartConfig, syncCharts, toastError,
} from '../api.js'

// 与后端 display_name 对齐的前缀剥离（用于判断某榜单是否属于勾选类型）
const PREFIXES = ['网易云音乐', '云音乐·', '云音乐', 'QQ音乐', '酷狗音乐',
  '音乐馆', '巅峰榜·', '巅峰榜', '网易云', '酷狗']
function dispName(name) {
  let n = (name || '').trim()
  for (const p of PREFIXES) {
    if (n.startsWith(p)) { n = n.slice(p.length).trim(); break }
  }
  return n || name
}
const PLAT_ICON = { wy: '🎵', tx: '🐧', kg: '🐶' }
const platIcon = (k) => PLAT_ICON[k] || ''

const platforms = ref([])
const types = ref([])
const typesLoading = ref(false)
const config = reactive({
  targets: ['navidrome'], chart_types: [], top_n: 30, download_missing: true,
})
const expanded = ref([])
const chartData = reactive({}) // 平台 key -> { loaded, loading, charts, error }
const status = ref({})
const syncing = ref(false)

const preview = reactive({ visible: false, platform: null, chart: null, tracks: [], loading: false })

const todayStr = computed(() => {
  const d = new Date()
  return `${d.getMonth() + 1}月${d.getDate()}日`
})
const previewTitle = computed(() => (preview.chart ? preview.chart.name : '榜单预览'))
const pushAll = computed(() => config.chart_types.length === 0)
const previewPlaylistName = computed(() =>
  preview.platform && preview.chart
    ? `${preview.platform.icon}[${dispName(preview.chart.name)}]${preview.platform.name}-${todayStr.value}`
    : '')

function isSelected(chart) {
  return pushAll.value || config.chart_types.includes(dispName(chart.name))
}
function selectedCount(key) {
  const cs = chartData[key]?.charts
  if (!cs) return 0
  return cs.filter(isSelected).length
}

async function loadPlatforms() {
  const data = await getChartPlatforms()
  platforms.value = data.platforms || []
  for (const p of platforms.value) {
    if (!(p.key in chartData)) {
      chartData[p.key] = { loaded: false, loading: false, charts: null, error: '' }
    }
  }
}

async function loadTypes() {
  typesLoading.value = true
  try {
    const r = await getChartTypes()
    types.value = r.types || []
  } catch (e) {
    toastError(e, '加载榜单类型失败')
  } finally {
    typesLoading.value = false
  }
}

async function loadConfig() {
  const c = await getChartConfig()
  config.targets = c.targets && c.targets.length ? c.targets : ['navidrome']
  config.chart_types = c.chart_types || []
  config.top_n = c.top_n
  config.download_missing = c.download_missing !== false
}

async function loadStatus() {
  try {
    status.value = await getChartStatus()
  } catch {
    status.value = {}
  }
}

async function saveConfig() {
  const body = {
    targets: config.targets,
    chart_types: config.chart_types,
    top_n: config.top_n,
    download_missing: config.download_missing,
  }
  try {
    await putChartConfig(body)
  } catch (e) {
    toastError(e, '保存配置失败')
  }
}

function toggleType(name) {
  const i = config.chart_types.indexOf(name)
  if (i >= 0) config.chart_types.splice(i, 1)
  else config.chart_types.push(name)
  saveConfig()
}
function selectAllTypes() {
  config.chart_types = types.value.map((t) => t.name)
  saveConfig()
}
function clearTypes() {
  config.chart_types = []
  saveConfig()
}

async function loadCharts(key) {
  const d = chartData[key]
  if (!d || d.loading || d.loaded) return
  d.loading = true
  d.error = ''
  try {
    const r = await getChartList(key)
    d.charts = r.charts || []
    d.loaded = true
  } catch (e) {
    d.error = toastError(e, '加载榜单失败')
  } finally {
    d.loading = false
  }
}

watch(expanded, (keys) => {
  for (const k of keys) {
    const d = chartData[k]
    if (d && !d.loaded && !d.loading) loadCharts(k)
  }
})

async function openPreview(p, c) {
  preview.platform = p
  preview.chart = c
  preview.tracks = []
  preview.visible = true
  preview.loading = true
  try {
    const r = await getChartTracks(p.key, c.id, config.top_n)
    preview.tracks = r.tracks || []
  } catch (e) {
    toastError(e, '加载曲目失败')
  } finally {
    preview.loading = false
  }
}

async function doSync() {
  if (syncing.value) return
  syncing.value = true
  const before = status.value?.updated_at || ''
  try {
    await syncCharts()
  } catch (e) {
    toastError(e, '同步失败')
    syncing.value = false
    return
  }
  const timer = setInterval(async () => {
    try {
      const st = await getChartStatus()
      status.value = st || {}
      if ((st?.updated_at || '') !== before) {
        clearInterval(timer)
        syncing.value = false
      }
    } catch {
      /* 继续轮询 */
    }
  }, 2500)
  setTimeout(() => {
    clearInterval(timer)
    syncing.value = false
  }, 600000)
}

onMounted(async () => {
  await loadPlatforms()
  await loadTypes()
  await loadConfig()
  await loadStatus()
})
</script>

<style scoped>
.page { padding: 18px 22px 40px; }
.page-header { margin-bottom: 16px; }
.page-title { margin: 0; font-size: 20px; font-weight: 600; }
.page-subtitle { margin-top: 4px; color: #909399; font-size: 13px; }

.cfg-card { margin-bottom: 16px; border-radius: 10px; }
.cfg-row { display: flex; align-items: flex-end; flex-wrap: wrap; gap: 18px; }
.cfg-item { display: flex; flex-direction: column; gap: 6px; }
.cfg-grow { flex: 0 0 auto; }
.cfg-label { font-size: 12px; color: #606266; }
.cfg-spacer { flex: 1; }

.type-block { margin-top: 16px; border-top: 1px solid #f0f0f0; padding-top: 14px; }
.type-head { display: flex; align-items: center; justify-content: space-between; }
.type-actions { display: flex; gap: 4px; }
.type-chips { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 10px; }
.type-chip {
  border: 1px solid #dcdfe6; background: #fff; border-radius: 16px;
  padding: 5px 12px; cursor: pointer; font-family: inherit; font-size: 13px;
  color: #303133; display: inline-flex; align-items: center; gap: 5px; transition: all .15s;
}
.type-chip:hover { border-color: #409eff; }
.type-chip.on { background: #409eff; border-color: #409eff; color: #fff; }
.type-plat { font-size: 12px; opacity: .8; }

.sync-status {
  margin-top: 14px; font-size: 13px; color: #303133;
  display: flex; align-items: center; gap: 8px; flex-wrap: wrap;
}
.sync-status .ok { color: #67c23a; }
.sync-status .muted { color: #909399; }
.sync-status .syncing { color: #409eff; display: inline-flex; align-items: center; gap: 4px; }
.err-box { margin-top: 10px; padding: 8px 12px; background: #fef0f0; border-radius: 6px; }
.err-line { color: #f56c6c; font-size: 12px; line-height: 1.7; }

.plat-collapse { border-radius: 10px; overflow: hidden; }
.plat-title { display: flex; align-items: center; gap: 10px; }
.plat-icon { font-size: 18px; }
.plat-name { font-weight: 600; }
.plat-count { color: #909399; font-size: 12px; }

.charts-wrap { min-height: 40px; }
.chart-chips { display: flex; flex-wrap: wrap; gap: 10px; }
.chart-chip {
  border: 1px solid #dcdfe6; background: #fff; border-radius: 18px;
  padding: 7px 14px; cursor: pointer; display: flex; flex-direction: column;
  align-items: flex-start; line-height: 1.3; transition: all 0.15s; font-family: inherit;
}
.chart-chip:hover { border-color: #409eff; background: #ecf5ff; }
.chart-chip.on { border-color: #409eff; background: #ecf5ff; }
.chip-name { font-size: 13px; color: #303133; }
.chip-disp { font-size: 11px; color: #a8abb2; margin-top: 2px; }
.preview-hint { margin-bottom: 12px; }
.muted { color: #909399; }
</style>
