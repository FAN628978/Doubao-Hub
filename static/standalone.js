import { dashboardOptions } from './hub.js?v=media-settings'

import { taskDetail } from './task-detail.js?v=queue2'

const storageKey = 'doubao-hub-admin:' + location.pathname
const session = Vue.reactive({
  token: sessionStorage.getItem(storageKey) || '',
  entered: '',
  error: '',
})

function logout(message = '') {
  sessionStorage.removeItem(storageKey)
  session.token = ''
  session.entered = ''
  session.error = message
}

async function fetchHub(path, method = 'GET', body, accept = 'application/json', signal) {
  const token = session.token
  const headers = { Accept: accept, Authorization: 'Bearer ' + token }
  if (body !== undefined) headers['Content-Type'] = 'application/json'
  const response = await fetch('.' + path, {
    headers, method, signal, body: JSON.stringify(body), cache: 'no-store', redirect: 'error',
  })
  if (!response.ok) {
    const detail = (await response.json().catch(() => null))?.detail
    const message = typeof detail === 'string' ? detail : '请求失败（HTTP ' + response.status + '）'
    if (response.status === 401 && token === session.token) logout(message)
    throw new Error(message)
  }
  return response
}

async function download(path, filename) {
  const response = await fetchHub(path, 'GET', undefined, path === '/docs' ? 'text/html' : '*/*')
  const link = document.createElement('a')
  link.href = URL.createObjectURL(await response.blob())
  link.download = filename || (path === '/docs' ? 'API.md' : path === '/deployment' ? 'README.md' : 'Doubao-Hub-Agent-Windows.zip')
  link.click()
  setTimeout(() => URL.revokeObjectURL(link.href), 60000)
}

const app = Vue.createApp({
  data: () => session,
  methods: {
    login() {
      session.token = session.entered
      sessionStorage.setItem(storageKey, session.token)
      session.entered = ''
      session.error = ''
    },
    logout,
  },
})
app.component('queue-thumbnail', {
  props: {job:String},
  emits: ['play'],
  data:()=>({url:'', failed:false}),
  template: `<button class="queue-thumb" aria-label="播放归档视频" @click="$emit('play',$event)">
    <img v-if="url" :src="url" alt=""><span v-if="!url && failed">预览不可用</span>
    <i v-else aria-hidden="true"></i></button>`,
  mounted(){
    if(!window.IntersectionObserver){this.load();return}
    this.observer=new IntersectionObserver(entries=>{
      if(entries.some(entry=>entry.isIntersecting)){this.observer.disconnect();this.load()}
    },{root:this.$el.closest('.queue-scroll'),rootMargin:'84px'})
    this.observer.observe(this.$el)
  },
  beforeUnmount(){this.observer?.disconnect();this.controller?.abort();if(this.url)URL.revokeObjectURL(this.url)},
  methods:{
    async load(){
      const controller=new AbortController()
      this.controller=controller
      try{
        const res=await fetchHub('/admin/platform/tasks/'+encodeURIComponent(this.job)+'/thumbnail',
          'GET',undefined,'image/jpeg',controller.signal)
        const blob=await res.blob()
        if(!controller.signal.aborted)this.url=URL.createObjectURL(blob)
      }catch(e){if(!controller.signal.aborted)this.failed=true}
    },
  },
})
app.component('task-detail', taskDetail)
app.component('dashboard', {
  ...dashboardOptions({
    request: async (path, method, body) => (await fetchHub(path, method, body)).json(),
    resource: download,
  }),
  emits: ['logout'],
  template: document.getElementById('dashboard-view').textContent,
})
app.mount('#app')
