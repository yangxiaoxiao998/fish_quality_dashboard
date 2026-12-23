/**
 * useRealtimeAnnotatedFrame - 订阅云端实时结果，提供"算法标注帧"URL。
 *
 * 设计：
 * - 与 useCameraJpegFramePolling 的原始帧并存：原始帧仍持续轮询作为兜底；
 * - 本 composable 提供 WS 回传的 annotated_frame_b64（含 mask/框/ID，与 grounded_sam 一致）；
 * - 播放抖动缓冲：服务端攒批导致标注帧成簇到达（每 ~0.6s 一次性来 3~4 帧），
 *   直接覆盖会表现为"一卡一卡"。这里把一簇帧入队后按固定间隔（默认 200ms）
 *   匀速播放，把突发熨平；队列超限丢最旧帧，避免延迟无界增长。
 * - 超时自动失效（回到原始帧）；Object URL 需释放，避免内存泄漏。
 */
import { onBeforeUnmount, ref, watch } from 'vue'

export interface UseRealtimeAnnotatedFrameOptions {
  sessionId?: () => string
  wsPath?: string
  /** 标注帧有效期（毫秒），超时回退原始帧 */
  staleMs?: number
  /** 匀速播放帧间隔（毫秒），用于把攒批成簇到达的帧熨平。<=0 关闭缓冲直接覆盖 */
  playIntervalMs?: number
  /** 播放队列最大长度，超出丢最旧帧，避免延迟无界增长 */
  maxQueue?: number
}

export function useRealtimeAnnotatedFrame(opts: UseRealtimeAnnotatedFrameOptions = {}) {
  const sessionId = opts.sessionId ?? (() => '')
  const wsPath = opts.wsPath ?? '/ci/realtime/ws'
  // 批处理攒批 64 帧 @25fps 时，标注帧到达间隔约 2.5~3s；staleMs 必须大于该间隔，
  // 否则每批之间都会清空标注帧、回退原始帧造成交替闪烁。默认 10s（对应 5-10s 积压缓冲）。
  const staleMs = opts.staleMs ?? 10000
  // 匀速播放：后端攒批使标注帧成簇到达（实测每 ~0.6s 一次性来 3~4 帧，
  // 真实内容跨度 ~0.38s），直接覆盖表现为顿挫。这里按 200ms 一张匀速放出。
  // 200ms 既能让一簇 3~4 帧刚好摊满一个 0.6s 周期，又与 5fps 推帧节奏对齐。
  const playIntervalMs = opts.playIntervalMs ?? 200
  // 队列上限：一簇最多 ~4 帧，留 8 帧余量。超过说明消费落后，丢最旧帧防延迟累积。
  const maxQueue = opts.maxQueue ?? 8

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

  // 播放队列：每个元素为已解码完毕、可立即显示的 Object URL。
  interface QueueItem {
    url: string
    frameId: number
  }
  const playQueue: QueueItem[] = []
  let playTimer: number | null = null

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
    let socket: WebSocket
    try {
      socket = new WebSocket(buildWsUrl())
    } catch {
      return
    }
    ws = socket
    socket.onopen = () => {
      if (ws !== socket) return
      connected.value = true
    }
    socket.onclose = () => {
      // 仅当这是"当前最新连接"时才处理：旧连接（被 disconnect 替换掉的）的
      // 异步 onclose 不得误触发重连，否则会并发拉起多条 WS 导致乱序/漏帧。
      if (ws !== socket) return
      connected.value = false
      if (!closedByUs) scheduleReconnect()
    }
    socket.onerror = () => {
      if (ws !== socket) return
      connected.value = false
    }
    socket.onmessage = (ev) => {
      // 旧连接的迟到消息直接丢弃，避免乱序覆盖新帧
      if (ws !== socket) return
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
        applyAnnotatedFrame(b64, frameId)
      } catch {
        /* ignore malformed */
      }
    }
  }

  function applyAnnotatedFrame(b64: string, frameId: number) {
    try {
      const raw = atob(b64)
      const len = raw.length
      const bytes = new Uint8Array(len)
      for (let i = 0; i < len; i++) bytes[i] = raw.charCodeAt(i)
      const blob = new Blob([bytes], { type: 'image/jpeg' })
      const url = URL.createObjectURL(blob)
      // 预解码成功后才入队，避免把坏帧送入播放队列
      const img = new Image()
      img.onload = () => {
        if (playIntervalMs <= 0) {
          // 缓冲关闭：直接覆盖（保留旧的即时行为）
          releaseUrl()
          currentObjectUrl = url
          frameUrl.value = url
          lastUpdate = performance.now()
          return
        }
        // 按 frameId 有序插入：异步解码完成顺序不定，避免播放时倒带
        let insertAt = playQueue.length
        while (insertAt > 0 && (playQueue[insertAt - 1]?.frameId ?? -1) > frameId) {
          insertAt -= 1
        }
        playQueue.splice(insertAt, 0, { url, frameId })
        // 队列超限丢最旧帧（连同其 URL），把延迟钉在有界范围内
        while (playQueue.length > maxQueue) {
          const dropped = playQueue.shift()
          if (dropped) URL.revokeObjectURL(dropped.url)
        }
        schedulePlayback()
      }
      img.onerror = () => {
        URL.revokeObjectURL(url)
      }
      img.src = url
    } catch {
      /* 解码失败忽略 */
    }
  }

  /** 定时匀速取出一帧显示；队列空了就停表，等下一簇到达再启动。 */
  function schedulePlayback() {
    if (playTimer !== null) return
    if (playQueue.length === 0) return
    // 首帧立即显示（避免刚凑齐一簇还要再等一个间隔），之后按 playIntervalMs 匀速。
    playNext()
    playTimer = window.setInterval(() => {
      if (playQueue.length === 0) {
        if (playTimer !== null) {
          clearInterval(playTimer)
          playTimer = null
        }
        return
      }
      playNext()
    }, playIntervalMs)
  }

  function playNext() {
    const item = playQueue.shift()
    if (!item) return
    releaseUrl()
    currentObjectUrl = item.url
    frameUrl.value = item.url
    lastUpdate = performance.now()
  }

  function clearPlayQueue() {
    while (playQueue.length > 0) {
      const dropped = playQueue.shift()
      if (dropped) URL.revokeObjectURL(dropped.url)
    }
    if (playTimer !== null) {
      clearInterval(playTimer)
      playTimer = null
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
    clearPlayQueue()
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
