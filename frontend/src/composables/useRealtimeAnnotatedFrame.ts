/**
 * useRealtimeAnnotatedFrame - 订阅云端实时结果，提供"算法标注帧"URL。
 *
 * 设计：
 * - 与 useCameraJpegFramePolling 的原始帧并存：原始帧仍持续轮询作为兜底；
 * - 本 composable 提供 WS 回传的 annotated_frame_b64（含 mask/框/ID，与 grounded_sam 一致）；
 * - 标注帧按最新覆盖，超时自动失效（回到原始帧）；
 * - Object URL 需释放，避免内存泄漏。
 */
import { onBeforeUnmount, ref, watch } from 'vue'

export interface UseRealtimeAnnotatedFrameOptions {
  sessionId?: () => string
  wsPath?: string
  /** 标注帧有效期（毫秒），超时回退原始帧 */
  staleMs?: number
}

export function useRealtimeAnnotatedFrame(opts: UseRealtimeAnnotatedFrameOptions = {}) {
  const sessionId = opts.sessionId ?? (() => '')
  const wsPath = opts.wsPath ?? '/ci/realtime/ws'
  // 批处理攒批 64 帧 @25fps 时，标注帧到达间隔约 2.5~3s；staleMs 必须大于该间隔，
  // 否则每批之间都会清空标注帧、回退原始帧造成交替闪烁。默认 10s（对应 5-10s 积压缓冲）。
  const staleMs = opts.staleMs ?? 10000

  const frameUrl = ref('')
  const connected = ref(false)
  const fishCount = ref(0)

  let ws: WebSocket | null = null
  let retryTimer: number | null = null
  let closedByUs = false
  let currentObjectUrl: string | null = null
  let lastUpdate = 0
  let watchdog: number | null = null
  let lastFrameId = -1

  function releaseUrl() {
    if (currentObjectUrl) {
      URL.revokeObjectURL(currentObjectUrl)
      currentObjectUrl = null
    }
  }

  function buildWsUrl(): string {
    const proto = window.location.protocol === 'https:' ? 'wss' : 'ws'
    const sid = sessionId()
    const q = sid ? `?session_id=${encodeURIComponent(sid)}` : ''
    return `${proto}://${window.location.host}${wsPath}${q}`
  }

  function connect() {
    try {
      ws = new WebSocket(buildWsUrl())
    } catch {
      return
    }
    ws.onopen = () => {
      connected.value = true
    }
    ws.onclose = () => {
      connected.value = false
      if (!closedByUs) scheduleReconnect()
    }
    ws.onerror = () => {
      connected.value = false
    }
    ws.onmessage = (ev) => {
      try {
        const msg = JSON.parse(ev.data)
        if (msg.type !== 'result' || !msg.data) return
        const d = msg.data
        const sid = sessionId()
        if (sid && d.session_id !== sid) return
        const p = d.prediction || {}
        fishCount.value = typeof p.fish_count === 'number' ? p.fish_count : 0
        const b64 = p.annotated_frame_b64
        if (typeof b64 !== 'string' || !b64) return
        // 去重/排序：只接受比当前已显示更新的帧，避免回溯（旧帧晚到导致画面倒带）。
        // 服务端同步渲染后 frame_id/src_ts 严格有序，这里按 frame_id 兜底。
        const frameId = typeof d.frame_id === 'number' ? d.frame_id : Number(d.frame_id)
        if (!Number.isNaN(frameId) && frameId <= lastFrameId) return
        lastFrameId = frameId
        applyAnnotatedFrame(b64)
      } catch {
        /* ignore malformed */
      }
    }
  }

  function applyAnnotatedFrame(b64: string) {
    try {
      const raw = atob(b64)
      const len = raw.length
      const bytes = new Uint8Array(len)
      for (let i = 0; i < len; i++) bytes[i] = raw.charCodeAt(i)
      const blob = new Blob([bytes], { type: 'image/jpeg' })
      const url = URL.createObjectURL(blob)
      // 预解码成功后再切换，避免闪烁
      const img = new Image()
      img.onload = () => {
        releaseUrl()
        currentObjectUrl = url
        frameUrl.value = url
        lastUpdate = performance.now()
      }
      img.onerror = () => {
        URL.revokeObjectURL(url)
      }
      img.src = url
    } catch {
      /* 解码失败忽略 */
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
    releaseUrl()
    frameUrl.value = ''
  }

  function start() {
    disconnect()
    closedByUs = false
    lastFrameId = -1
    connect()
    if (watchdog === null) {
      watchdog = window.setInterval(() => {
        // 超过 staleMs 无新标注帧则清空，回退原始帧
        if (frameUrl.value && performance.now() - lastUpdate > staleMs) {
          releaseUrl()
          frameUrl.value = ''
        }
      }, 500)
    }
  }

  function stop() {
    disconnect()
    if (watchdog !== null) {
      clearInterval(watchdog)
      watchdog = null
    }
  }

  onBeforeUnmount(stop)

  // sessionId 变化时重连
  watch(sessionId, () => {
    if (!closedByUs) start()
  })

  return { frameUrl, connected, fishCount, start, stop }
}
