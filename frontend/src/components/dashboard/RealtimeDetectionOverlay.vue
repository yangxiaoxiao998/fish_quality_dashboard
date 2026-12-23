<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref, watch } from 'vue'

// 检测框叠加层：订阅云端实时结果，在摄像头画面上绘制鱼体检测框。
// bbox 坐标基于原始帧像素（frame_width/frame_height），
// 这里按 object-fit: contain 的 letterbox 规则换算到显示区域。

const props = withDefaults(
  defineProps<{
    sessionId?: string
    wsPath?: string
    enabled?: boolean
    // 画布需要与 img 元素精确对齐，由父组件传入 img 的 ref
    targetEl?: HTMLImageElement | null
  }>(),
  {
    sessionId: '',
    wsPath: '/ci/realtime/ws',
    enabled: true,
    targetEl: null,
  },
)

interface FishBox {
  bbox?: number[]
  confidence?: number
}

const canvasRef = ref<HTMLCanvasElement | null>(null)
let ws: WebSocket | null = null
let retryTimer: number | null = null
let closedByUs = false
let rafId = 0

// 最新一帧的检测结果
let latestFish: FishBox[] = []
let frameW = 0
let frameH = 0
let lastUpdate = 0
// 去重：只接受比当前已显示更新的 frame_id，避免多 WS 连接/乱序导致旧帧倒带
let lastFrameId = -1

function buildWsUrl(): string {
  const proto = window.location.protocol === 'https:' ? 'wss' : 'ws'
  const q = props.sessionId ? `?session_id=${encodeURIComponent(props.sessionId)}` : ''
  return `${proto}://${window.location.host}${props.wsPath}${q}`
}

function connect() {
  if (!props.enabled) return
  let socket: WebSocket
  try {
    socket = new WebSocket(buildWsUrl())
  } catch {
    return
  }
  ws = socket
  socket.onclose = () => {
    if (ws !== socket) return
    if (!closedByUs) scheduleReconnect()
  }
  socket.onmessage = (ev) => {
    if (ws !== socket) return
    try {
      const msg = JSON.parse(ev.data)
      if (msg.type !== 'result' || !msg.data) return
      const d = msg.data
      if (props.sessionId && d.session_id !== props.sessionId) return
      const frameId = Number(d.frame_id)
      if (!Number.isNaN(frameId) && frameId <= lastFrameId) return
      lastFrameId = frameId
      const p = d.prediction || {}
      if (Array.isArray(p.fish)) {
        latestFish = p.fish
        frameW = Number(p.frame_width) || 0
        frameH = Number(p.frame_height) || 0
        lastUpdate = performance.now()
      }
    } catch {
      /* ignore */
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
}

function draw() {
  rafId = requestAnimationFrame(draw)
  const canvas = canvasRef.value
  const img = props.targetEl
  if (!canvas || !img) return

  // 用 img 的显示尺寸作为画布尺寸
  const rect = img.getBoundingClientRect()
  const cw = Math.round(rect.width)
  const ch = Math.round(rect.height)
  if (cw <= 0 || ch <= 0) return
  if (canvas.width !== cw || canvas.height !== ch) {
    canvas.width = cw
    canvas.height = ch
  }
  const ctx = canvas.getContext('2d')
  if (!ctx) return
  ctx.clearRect(0, 0, cw, ch)

  // 超过 2 秒没有新结果则清空（避免残留旧框）
  if (performance.now() - lastUpdate > 2000) return
  if (!latestFish.length || !frameW || !frameH) return

  // object-fit: contain letterbox 换算
  const imgAspect = frameW / frameH
  const boxAspect = cw / ch
  let drawW: number, drawH: number, offX: number, offY: number
  if (boxAspect > imgAspect) {
    drawH = ch
    drawW = ch * imgAspect
    offX = (cw - drawW) / 2
    offY = 0
  } else {
    drawW = cw
    drawH = cw / imgAspect
    offX = 0
    offY = (ch - drawH) / 2
  }
  const sx = drawW / frameW
  const sy = drawH / frameH

  ctx.lineWidth = 2
  ctx.font = '13px sans-serif'
  ctx.textBaseline = 'top'
  for (const f of latestFish) {
    const b = f.bbox
    if (!b || b.length < 4) continue
    const bx1 = b[0] ?? 0
    const by1 = b[1] ?? 0
    const bx2 = b[2] ?? 0
    const by2 = b[3] ?? 0
    const x = offX + bx1 * sx
    const y = offY + by1 * sy
    const w = (bx2 - bx1) * sx
    const h = (by2 - by1) * sy
    ctx.strokeStyle = 'rgb(56 189 248)'
    ctx.strokeRect(x, y, w, h)
    const label =
      typeof f.confidence === 'number' ? `fish ${(f.confidence * 100).toFixed(0)}%` : 'fish'
    const tw = ctx.measureText(label).width + 8
    ctx.fillStyle = 'rgb(56 189 248 / 85%)'
    ctx.fillRect(x, Math.max(0, y - 18), tw, 18)
    ctx.fillStyle = '#0b1220'
    ctx.fillText(label, x + 4, Math.max(0, y - 17))
  }
}

onMounted(() => {
  connect()
  rafId = requestAnimationFrame(draw)
})
onBeforeUnmount(() => {
  disconnect()
  cancelAnimationFrame(rafId)
})
watch(
  () => [props.sessionId, props.enabled],
  () => {
    latestFish = []
    frameW = 0
    frameH = 0
    lastFrameId = -1
    disconnect()
    closedByUs = false
    connect()
  },
)
</script>

<template>
  <canvas ref="canvasRef" class="realtime-detection-canvas"></canvas>
</template>

<style scoped>
.realtime-detection-canvas {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  pointer-events: none;
  z-index: 3;
}
</style>
