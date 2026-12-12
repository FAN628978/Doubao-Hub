const stateNames = {
  available:'可用', pending:'等待回传', missing:'文件已丢失', removed:'已清理',
  unavailable:'暂时无法读取存储', incomplete:'文件不完整', unrecorded:'无 Hub 归档记录',
  unarchived:'任务已结束，未归档', archive_failed:'归档失败',
}
const labels = {
  model:'模型', duration:'时长（秒）', ratio:'比例', resolution:'分辨率', mode:'生成模式',
  generate_audio:'生成音频', watermark:'水印', execution_expires_after:'执行期限（秒）',
  service_tier:'服务等级', seed:'种子', output_format:'输出格式', submit_mode:'提交模式',
  auto_start:'自动开始', draft:'草稿', return_last_frame:'返回尾帧', expires_after:'执行期限（秒）',
}

export async function mediaUrl(request, id, purpose, seq = null) {
  const result = await request('/admin/platform/tasks/' + encodeURIComponent(id) + '/playback-token',
    'POST', {purpose, seq})
  return '.' + result.url
}

export function saveLink(url, name) {
  const a = document.createElement('a')
  a.href = url
  a.download = name
  a.referrerPolicy = 'no-referrer'
  document.body.append(a)
  a.click()
  a.remove()
}

export async function downloadMedia(request, id, seq=null) {
  const url = await mediaUrl(request, id, 'download', seq)
  const res = await fetch(url, {headers:{Range:'bytes=0-0'}, cache:'no-store', redirect:'error'})
  if (!res.ok) {
    const error = await res.json().catch(()=>null)
    throw new Error(error?.detail || '无法下载文件（HTTP '+res.status+'）')
  }
  await res.body?.cancel()
  saveLink(url, seq===null ? id+'.mp4' : '')
  return url
}

export const taskDetail = {
  template: '#task-detail-view',
  props: {job:String, initialTab:Number, playRequest:Number, request:Function, drawer:Boolean},
  emits: ['close'],
  data() {
    return {d:null, tab:this.initialTab, tabs:['提交参数','参考素材','生成视频','执行记录','原始 JSON'],
      playOnOpen:this.initialTab===2, error:'', notice:'', urls:{}, videoUrl:'', zoom:null, raw:null, page:0, expanding:false, busy:false}
  },
  computed: {
    path() { return '/admin/platform/tasks/' + encodeURIComponent(this.job) },
    jsonText() {
      if (this.raw !== null) return this.raw
      return JSON.stringify(this.d?.request, (k,v) => typeof v === 'string' && v.startsWith('data:') ?
        '[Base64 已折叠，共 ' + v.length + ' 个字符]' : v, 2)
    },
    groups() {
      const {content, ...submitted} = this.d.request || {}
      return [
        ['用户提交', submitted], ['提示词中的执行选项', this.d.prompt_parameters],
        ['提交时的默认参数', this.d.defaults], ['生成要求', this.d.requirements],
        [this.d.worker_bound ? '已绑定节点的执行参数' : '调度参数（尚无执行确认）', this.d.worker_parameters],
        ['任务表已记录参数', this.d.recorded_task_parameters],
      ]
    },
  },
  mounted() { this.load() },
  watch: {
    playRequest() {
      if (this.tab === 2 && this.$refs.player?.readyState >= 1) {
        this.playVideo(this.$refs.player)
        return
      }
      this.playOnOpen = true
      this.select(2)
    },
  },
  methods: {
    closeZoom(event) { if (this.zoom) { this.zoom = null; event.preventDefault() } },
    label(k) { return labels[k] || k },
    state(k) { return stateNames[k] || k },
    fmt(t) { return t ? new Date(t * 1000).toLocaleString('zh-CN', {hour12:false}) : '未记录' },
    bytes(n) { return n == null ? '未记录' : n.toLocaleString() + ' B' },
    async load() {
      this.busy = true
      this.error = ''
      try { this.d = await this.request(this.path); await this.loadTab() }
      catch(e) { this.error = e.message }
      finally { this.busy = false }
    },
    async select(tab) {
      this.tab = tab
      this.error = this.notice = ''
      try { await this.loadTab() } catch(e) { this.error = e.message }
    },
    async loadTab() {
      if (!this.d) return
      if (this.tab === 2 && this.d.archive.state === 'available' && !this.videoUrl)
        this.videoUrl = await mediaUrl(this.request, this.job, 'play')
      if (this.tab === 1) {
        await Promise.all(this.d.assets.filter(a=>a.state==='available' && !this.urls[a.seq]).map(async a=>{
          this.urls[a.seq] = await mediaUrl(this.request, this.job, 'play', a.seq)
        }))
      }
    },
    startVideo(event) {
      if (!this.playOnOpen) return
      this.playOnOpen = false
      this.playVideo(event.target)
    },
    async playVideo(player) {
      try { await player.play(); this.notice = '' }
      catch(e) {
        if(e.name === 'NotAllowedError') this.notice = '浏览器需要手动播放，请点击播放器上的播放键。'
        else if(e.name !== 'AbortError') this.mediaError()
      }
    },
    mediaError() { this.error = '媒体读取失败。可重新获取播放凭据并检查文件状态。' },
    async retry() { this.urls = {}; this.videoUrl = ''; await this.load() },
    async download(seq=null) {
      this.notice = '正在准备下载…'
      try { await downloadMedia(this.request, this.job, seq); this.notice = '已请求浏览器下载文件。' }
      catch(e) { this.notice = ''; this.error = e.message }
    },
    async copy(value) {
      try {
        if (navigator.clipboard?.writeText) await navigator.clipboard.writeText(value)
        else {
          const area = document.createElement('textarea')
          area.value = value
          this.$refs.panel.append(area)
          area.select()
          const ok = document.execCommand('copy')
          area.remove()
          if (!ok) throw new Error('浏览器未允许复制')
        }
        this.notice = '已复制'
      } catch(e) { this.error = e.message }
    },
    async rawAction(action) {
      if (action === 'expand' && this.raw !== null) { this.raw = null; this.page = 0; return }
      this.expanding = true
      try {
        const value = this.raw ?? JSON.stringify(await this.request(this.path + '?raw=true'), null, 2)
        if (action === 'copy') await this.copy(value)
        else if (action === 'download') {
          const url = URL.createObjectURL(new Blob([value], {type:'application/json'}))
          saveLink(url, this.job + '.json')
          setTimeout(()=>URL.revokeObjectURL(url),60000)
        } else { this.raw = value; this.page = 0 }
      } catch(e) { this.error = e.message }
      finally { this.expanding = false }
    },
  },
}
