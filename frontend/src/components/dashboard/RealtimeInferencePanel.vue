<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'

// 云端实时推理结果面板。
// 通过 WebSocket 订阅 cloud_inference 的 /ci/realtime/ws 实时展示录制中每帧结论，
// 并在停止录制后通过 HTTP 拉取该 session 的持久化结果与标签统计。
// 旁路展示，不影响现有录制与（已默认关闭的）离线算法。

const props = withDefaults(
  defineProps<{
    sessionId?: string
    wsPath?: string
    httpBase?: string
    apiKey?: string
    maxItems?: number
  }>(),
  {
    sessionId: '',
    wsPath: '/ci/realtime/ws',
    httpBase: '/ci',
    apiKey: '',
    maxItems: 40,
  },
)

interface FishMetric {
  bbox?: number[]
  confidence?: number
  status?: string
  body_length_cm?: number | null
  body_length_no_tail_cm?: number | null
  body_height_cm?: number | null
  pred_weight_g?: number | null
  measure_error?: string
}

interface Prediction {
  label?: string
  confidence?: number
  fish?: FishMetric[]
  fish_count?: number
  measure_enabled?: boolean
  [k: string]: unknown
}

interface InferenceResult {
  session_id: string
  frame_id: number
  model: string
  status: string
  prediction: Prediction
  src_ts?: number
}

const connected = ref(false)
const results = ref<InferenceResult[]>([])
const totalCount = ref(0)
const labelCounts = ref<Record<string, number>>({})
const lastError = ref('')

let ws: WebSocket | null = null
let retryTimer: number | null = null
let closedByUs = false

function buildWsUrl(): string {
  const proto = window.location.protocol === 'https:' ? 'wss' : 'ws'
  const q = props.sessionId ? `?session_id=${encodeURIComponent(props.sessionId)}` : ''
  return `${proto}://${window.location.host}${props.wsPath}${q}`
}

function connect() {
  let socket: WebSocket
  try {
    socket = new WebSocket(buildWsUrl())
  } catch (e) {
    lastError.value = String(e)
    return
  }
  ws = socket
  socket.onopen = () => {
    if (ws !== socket) return
    connected.value = true
    lastError.value = ''
  }
  socket.onclose = () => {
    if (ws !== socket) return
    connected.value = false
    if (!closedByUs) scheduleReconnect()
  }
  socket.onerror = () => {
    if (ws !== socket) return
    lastError.value = '连接云端推理服务失败'
  }
  socket.onmessage = (ev) => {
    if (ws !== socket) return
    try {
      const msg = JSON.parse(ev.data)
      if (msg.type !== 'result' || !msg.data) return
      const data = msg.data as InferenceResult
      if (props.sessionId && data.session_id !== props.sessionId) return
      totalCount.value += 1
      const lbl = labelOf(data)
      labelCounts.value[lbl] = (labelCounts.value[lbl] || 0) + 1
      results.value.unshift(data)
      if (results.value.length > props.maxItems) {
        results.value = results.value.slice(0, props.maxItems)
      }
    } catch {
      /* ignore malformed */
    }
  }
}

function scheduleReconnect() {
  if (retryTimer !== null) return
  retryTimer = window.setTimeout(() => {
    retryTimer = null
    connect()
  }, 3000)
}

function disconnect() {
  closedByUs = true
  if (retryTimer !== null) {
    clearTimeout(retryTimer)
    retryTimer = null
  }
  ws?.close()
  ws = null
  connected.value = false
}

// 停止录制后：用已持久化结果补全展示（历史 + 统计）
async function loadPersisted() {
  if (!props.sessionId) return
  try {
    const headers: Record<string, string> = {}
    if (props.apiKey) headers['X-API-Key'] = props.apiKey
    const resp = await fetch(
      `${props.httpBase}/realtime/sessions/${encodeURIComponent(props.sessionId)}/results?limit=${props.maxItems}`,
      { headers },
    )
    if (!resp.ok) return
    const data = await resp.json()
    if (data.label_counts) labelCounts.value = data.label_counts
    if (Array.isArray(data.items)) {
      totalCount.value = Math.max(totalCount.value, data.total || 0)
      // 仅在无实时帧时用持久化数据回填，避免打断实时流
      if (results.value.length === 0) {
        results.value = data.items.map((it: any) => ({
          session_id: props.sessionId,
          frame_id: it.frame_id,
          model: it.model,
          status: it.status,
          prediction: { label: it.label, confidence: it.confidence },
          src_ts: it.src_ts,
        }))
      }
    }
  } catch {
    /* 静默：持久化查询失败不影响实时展示 */
  }
}

function labelOf(r: InferenceResult): string {
  const p = r.prediction || {}
  if (typeof p.fish_count === 'number') return `${p.fish_count} 条鱼`
  if (typeof p.label === 'string') return p.label
  if (typeof p.pred_weight_g === 'number') return `${(p.pred_weight_g as number).toFixed(1)}g`
  return r.status
}

function confidenceOf(r: InferenceResult): string {
  const c = (r.prediction || {}).confidence
  return typeof c === 'number' ? `${(c * 100).toFixed(1)}%` : ''
}

function fmtNum(v: unknown, digits = 1): string {
  return typeof v === 'number' ? v.toFixed(digits) : '--'
}

function fmtPct(v: unknown): string {
  return typeof v === 'number' ? `${(v * 100).toFixed(1)}%` : '--'
}

const labelSummary = computed(() =>
  Object.entries(labelCounts.value)
    .map(([k, v]) => `${k}: ${v}`)
    .join('  '),
)

onMounted(() => {
  connect()
  loadPersisted()
})
onBeforeUnmount(disconnect)
watch(
  () => props.sessionId,
  () => {
    results.value = []
    labelCounts.value = {}
    totalCount.value = 0
    disconnect()
    closedByUs = false
    connect()
    loadPersisted()
  },
)
</script>

<template>
  <div class="realtime-inference-panel">
    <div class="ri-header">
      <span class="ri-title">云端实时推理</span>
      <span class="ri-status" :class="connected ? 'on' : 'off'">
        {{ connected ? '已连接' : '未连接' }}
      </span>
      <span class="ri-count">累计 {{ totalCount }} 帧</span>
    </div>

    <div v-if="labelSummary" class="ri-summary">{{ labelSummary }}</div>
    <div v-if="lastError && !connected" class="ri-error">{{ lastError }}</div>

    <div v-if="results.length === 0" class="ri-empty">
      等待录制帧的实时推理结果…
    </div>

    <ul v-else class="ri-list">
      <li v-for="r in results" :key="`${r.session_id}-${r.frame_id}-${r.model}`" class="ri-item">
        <div class="ri-row">
          <span class="ri-frame">#{{ r.frame_id }}</span>
          <span class="ri-label" :class="r.status">{{ labelOf(r) }}</span>
          <span class="ri-conf">{{ confidenceOf(r) }}</span>
        </div>
        <div
          v-if="r.prediction && Array.isArray(r.prediction.fish) && r.prediction.fish.length"
          class="ri-fish"
        >
          <span
            v-for="(f, i) in r.prediction.fish.slice(0, 6)"
            :key="i"
            class="ri-fish-chip"
            :title="`bbox=${(f.bbox || []).map((n) => Math.round(n)).join(',')}`"
          >
            <template v-if="f.body_length_cm != null || f.pred_weight_g != null">
              🐟 长{{ fmtNum(f.body_length_cm) }}cm · 重{{ fmtNum(f.pred_weight_g) }}g
            </template>
            <template v-else>
              🐟 置信{{ fmtPct(f.confidence) }}
            </template>
          </span>
        </div>
      </li>
    </ul>
  </div>
</template>

<style scoped>
.realtime-inference-panel {
  background: rgb(12 28 48 / 72%);
  border: 1px solid rgb(64 158 255 / 25%);
  border-radius: 10px;
  padding: 10px 12px;
  color: #dbeafe;
  font-size: 13px;
}
.ri-header {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-bottom: 8px;
}
.ri-title {
  font-weight: 600;
  color: #7dd3fc;
}
.ri-status.on { color: #4ade80; }
.ri-status.off { color: #f87171; }
.ri-count { margin-left: auto; color: #93c5fd; }
.ri-summary {
  color: #a5b4fc;
  margin-bottom: 6px;
  font-size: 12px;
}
.ri-error { color: #fca5a5; margin-bottom: 6px; }
.ri-empty { color: #94a3b8; padding: 8px 0; }
.ri-list {
  list-style: none;
  margin: 0;
  padding: 0;
  max-height: 260px;
  overflow-y: auto;
}
.ri-item {
  padding: 5px 0;
  border-bottom: 1px solid rgb(148 163 184 / 12%);
}
.ri-row {
  display: flex;
  gap: 10px;
  align-items: center;
}
.ri-frame { color: #93c5fd; width: 64px; }
.ri-model { color: #cbd5e1; flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.ri-label.done { color: #4ade80; }
.ri-label.failed { color: #f87171; }
.ri-conf { color: #fbbf24; width: 64px; text-align: right; margin-left: auto; }
.ri-fish {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin: 4px 0 0 64px;
}
.ri-fish-chip {
  background: rgb(56 189 248 / 12%);
  border: 1px solid rgb(56 189 248 / 25%);
  border-radius: 6px;
  padding: 1px 6px;
  font-size: 12px;
  color: #bae6fd;
}
</style>
