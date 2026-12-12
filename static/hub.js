import { downloadMedia } from './task-detail.js?v=queue2'
const labels = { queued:'排队中',ready:'待处理',opening:'打开网页',configuring:'配置中',uploading:'上传素材',submitting:'提交中',confirming:'确认中',generating:'生成中',downloading:'下载中',awaiting_manual_send:'待人工发送',needs_review:'待复查',downloaded:'已归档',failed:'失败',delivered:'已回传',pending:'回传中',not_requested:'未请求',waiting:'等待回传' }
export function dashboardOptions({ request, resource }) {
  return {
    data:()=>({pages:['运行总览','电脑节点','全局账号池','任务队列','负载均衡','API 管理','运行日志','时长清单','平台设置'],icons:['◈','▣','◎','≡','⇄','⌘','▤','◷','⚙'],page:'运行总览',durationDay:new Intl.DateTimeFormat('sv-SE',{timeZone:'Asia/Shanghai'}).format(new Date()),durationNode:'',durationReport:null,ready:false,err:'',s:{nodes:[],jobs:[],keys:[],logs:[],counts:{}},updated:'',filter:'',accountNode:'',duplicatesOnly:false,nodeFeedback:'',queueFeedback:'',selected:[],working:false,editingNode:'',priority:0,refreshId:0,offset:0,keyName:'',issued:'',billingId:null,billingReport:null,billingOffset:0,
      queue:{items:[],counts:{},total:0,nodes:[],callers:[],auto_dispatch:false},queueLoading:false,
      queueStates:{queued:'排队中',running:'执行中',succeeded:'已完成',failed:'失败',cancelled:'已取消',expired:'已过期'},
      qStatus:'',qCaller:'',qNode:'',qSearch:'',qSize:25,qPage:1,searchTimer:null,menuStyle:{},noteId:null,
      rowNotes:{},downloadBusy:{},cancelId:null,moreJob:null,detailJob:null,detailTab:0,detailPlay:0,platform:null,editNode:'',nodeProfiles:'',policy:null,policyModels:'',newUser:'',platformMessage:'',inflight:null,creditDelta:null,creditNote:'',creditRetry:null,creditBusy:false,creditMessage:'',timer:null,
      mediaDraft:{},mediaSaving:false,mediaMessage:''}),
    computed:{
      nodeLabels(){
        const entries = new Map(Object.entries(this.s.past_node_names || {}))
        for(const n of this.s.nodes)entries.set(n.id,n.name)
        for(const r of this.s.node_requests || []){
          if(!entries.has(r.node))entries.set(r.node,r.name)
        }
        return entries
      },
      accounts(){
        return this.s.nodes.filter(n=>!this.accountNode || n.id===this.accountNode)
          .flatMap(n=>n.accounts.map(a=>({...a,node:this.nodeLabel(n.id),nodeId:n.id,online:n.online,capacity:n.capacity})))
          .filter(a=>(!this.duplicatesOnly || a.duplicate) && this.matches(a.name,a.doubao_id,a.id,a.node,a.nodeId))
      },
      jobs(){return this.queue.items},
      waiting(){return this.jobs.filter(j=>j.phase==='waiting')},
      pageCount(){return Math.max(1,Math.ceil(this.queue.total/this.qSize))},
      summaryTiles(){
        const counts=this.queue.counts
        return [{key:'',label:'任务总数',value:Object.values(counts).reduce((a,b)=>a+b,0)},
          ...['queued','running','succeeded','failed'].map(key=>({key,label:this.queueStates[key],value:counts[key]||0}))]
      },
      menuItem(){return this.jobs.find(j=>j.id===this.moreJob)},
      cancelItem(){return this.jobs.find(j=>j.id===this.cancelId)},
      queueNote(){return this.noteId ? this.rowNotes[this.noteId] : null},
      logs(){
        return this.s.logs.map(e=>{
          let subject = e.subject
          if(e.category==='节点' || (e.category==='调度' && e.subject!=='全局'))subject=this.nodeLabel(e.subject)
          if(e.category==='密钥' && e.message.endsWith(' agent'))subject=this.keyLabel({role:'agent',name:e.subject})
          const message = e.message.replace(/^(执行节点 |预留节点 |重新申请接入，原节点 )(.+)$/,(_,prefix,id)=>prefix+this.nodeLabel(id))
          return {...e,displaySubject:subject,displayMessage:message}
        }).filter(e=>this.matches(e.category,e.subject,e.message,e.displaySubject,e.displayMessage))
      },
      metrics(){return [['在线节点',this.s.nodes.filter(n=>n.online).length,'共 '+this.s.nodes.length+' 台电脑'],['账号池',this.s.nodes.reduce((a,n)=>a+n.accounts.length,0),'最近一次同步'],['排队任务',this.s.counts.queued||0,'等待分配或本机执行'],['已下载视频',this.s.counts.downloaded||0,'本机归档完成']] }
    },
    methods:{
      nodeLabel(id){return id ? this.nodeLabels.get(id)?.trim() || '未命名电脑' : '待分配'},
      keyLabel(k){return k.role==='agent' && (this.nodeLabels.has(k.name) || /^pc-[a-f0-9]{32}$/.test(k.name)) ? this.nodeLabel(k.name) : k.name},
      matches(...items){return items.some(x=>String(x||'').toLowerCase().includes(this.filter.toLowerCase()))},
      fmt(t){return t?new Date(t*1000).toLocaleString('zh-CN',{hour12:false}):'—'},
      label(x){return labels[x]||x},nodeState(n){return !n.online?'离线':n.paused?'中心暂停':!n.capacity?'管理工具离线':!n.accepting?'本机暂停':'接单中'},
      go(p,accountNode=''){clearTimeout(this.searchTimer);this.detailJob=null;this.cancelId=null;this.moreJob=null;this.rowNotes={};this.page=p;this.billingId=null;this.billingReport=null;this.durationReport=null;this.durationNode=p===this.pages[7]?accountNode:'';this.selected=[];this.editingNode='';this.queueFeedback='';this.accountNode=p===this.pages[2]?accountNode:'';this.duplicatesOnly=false;this.nodeFeedback='';this.filter='';this.issued='';this.offset=0;this.refresh()},
      async openResource(path,filename){
        try{await resource(path,filename)}catch(e){this.err=e.message}
      },
      api: request,
      queueNodeName(id){
        if(!id)return '待分配'
        const node=this.queue.nodes.find(n=>n.id===id)
        if(!node)return id
        return node.deleted ? (node.name||id)+'（已删除 · '+id.slice(-8)+'）' : node.name||id
      },
      queueDate(t){return t?new Date(t*1000).toLocaleDateString('sv-SE'):'—'},
      queueTime(t){return t?new Date(t*1000).toLocaleTimeString('zh-CN',{hour12:false}):''},
      jobStatus(j){
        if(j.state==='running' && (j.status==='generating' || j.status==='queued'))return '生成中'
        if(j.phase==='preparing')return '准备素材'
        if(j.phase==='offered')return '待领取'
        if(j.state==='running' && j.status!=='running')return j.status==='downloaded'?'生成完成':this.label(j.status)
        return this.queueStates[j.state]||this.label(j.status)
      },
      deliveryLabel(j){
        if(j.delivery==='failed')return '回传失败'
        if(j.delivery==='delivered')return j.can_play?'已回传':'归档不可用'
        if(j.delivery==='pending')return j.snapshot.delivery_attempts?'回传中':'待回传'
        return j.delivery ? this.label(j.delivery) : '—'
      },
      queuePage(page){
        clearTimeout(this.searchTimer)
        this.qPage=Math.min(this.pageCount,Math.max(1,Math.trunc(Number(page))||1))
        this.selected=[]
        this.moreJob=this.cancelId=this.noteId=null
        this.queueFeedback=''
        if(this.$refs.queueScroll)this.$refs.queueScroll.scrollTop=0
        this.refresh()
      },
      searchQueue(){
        clearTimeout(this.searchTimer)
        this.searchTimer=setTimeout(()=>this.queuePage(1),220)
      },
      resetQueue(){this.qStatus=this.qCaller=this.qNode=this.qSearch='';this.queuePage(1)},
      drawerKey(event){
        if(!this.$refs.drawer){
          if(this.moreJob && event.key==='Escape')this.closeMore(true)
          return
        }
        if(event.key==='Escape' && !event.defaultPrevented){
          if(event.target.closest('.image-zoom'))return
          this.closeDetail()
          return
        }
        if(event.key!=='Tab')return
        const items=[...this.$refs.drawer.querySelectorAll('button:not(:disabled),a[href],input,select,textarea,[controls],summary')]
          .filter(el=>el.getClientRects().length)
        if(!items.length)return
        if(!this.$refs.drawer.contains(document.activeElement)){
          event.preventDefault();items[event.shiftKey?items.length-1:0].focus();return
        }
        if(event.shiftKey && (document.activeElement===items[0] || document.activeElement===this.$refs.drawer)){
          event.preventDefault();items.at(-1).focus()
        }else if(!event.shiftKey && document.activeElement===items.at(-1)){
          event.preventDefault();items[0].focus()
        }
      },
      toggleMore(id,event){
        const rect=event.currentTarget.getBoundingClientRect()
        this.menuStyle={right:Math.max(8,innerWidth-rect.right)+'px',
          ...(innerHeight-rect.bottom>216 ? {top:rect.bottom+4+'px'} : {bottom:innerHeight-rect.top+4+'px'})}
        this.moreTrigger=event.currentTarget
        this.moreJob=this.moreJob===id ? null : id
      },
      closeMore(restoreFocus=false){
        this.moreJob=null
        if(restoreFocus)this.moreTrigger?.focus()
      },
      outsideMore(event){
        if(this.moreJob && !event.target.closest?.('.more-trigger,.queue-menu'))this.closeMore()
      },
      revealDetail(id){
        this.$nextTick(()=>{
          if(this.$refs.drawer){this.$refs.drawer.focus();return}
          const panel=document.getElementById('task-detail-'+id)
          if(panel && panel.getBoundingClientRect().top>window.innerHeight-140)
            panel.scrollIntoView({block:'start'})
        })
      },
      toggleTask(id,event){
        this.detailTrigger=this.moreJob===id ? this.moreTrigger : event.currentTarget
        if(this.moreJob)this.closeMore(true)
        this.detailTab=0
        this.detailJob=this.detailJob===id ? null : id
        if(this.detailJob)this.revealDetail(id)
      },
      playTask(id,event){
        this.detailTrigger=event.currentTarget
        this.detailTab=2
        this.detailJob=id
        this.detailPlay++
        this.revealDetail(id)
      },
      closeDetail(){
        this.detailJob=null
        this.$nextTick(()=>this.detailTrigger?.focus())
      },
      async downloadTask(id){
        if(this.downloadBusy[id])return
        this.noteId=id
        this.downloadBusy[id]=true
        this.rowNotes[id]={text:'正在检查归档文件…'}
        try{
          const url=await downloadMedia(request,id)
          this.rowNotes[id]={text:'已请求浏览器下载原视频。',url}
        }catch(e){this.rowNotes[id]={text:e.message,error:true}}
        finally{delete this.downloadBusy[id]}
      },
      openNodeDurations(node){
        this.durationDay=this.s.report_day
        this.go(this.pages[7],node)
      },
      durationPath(){
        const params=new URLSearchParams({day:this.durationDay})
        if(this.durationNode)params.set('node',this.durationNode)
        return '/admin/video-durations?'+params.toString()
      },
      loadDurationPage(offset=0){this.offset=offset;this.durationReport=null;this.refresh()},
      exportDurations(){return this.openResource(this.durationPath()+'&format=csv','视频时长清单-'+this.durationDay+'.csv')},
      confirmedTime(t){return new Date(t*1000).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false})},
      async refresh(){const id=++this.refreshId;try{
        if(this.page===this.pages[3]){
          this.queueLoading=true
          const params=new URLSearchParams({page:this.qPage,page_size:this.qSize,status:this.qStatus,
            caller:this.qCaller,node:this.qNode,q:this.qSearch})
          const result=await this.api('/admin/task-queue?'+params)
          if(id!==this.refreshId)return
          this.queue=result
          this.queueLoading=false
          this.qPage=result.page
          this.selected=this.selected.filter(key=>result.items.some(j=>j.id===key && j.phase==='waiting'))
          this.err='';this.updated=new Date().toLocaleTimeString('zh-CN')
          return
        }
        if(this.page===this.pages[8]){
          const data=await this.api('/admin/platform?offset='+this.offset)
          if(id!==this.refreshId)return
          this.platform=data
          if(this.inflight===null)this.inflight=data.max_inflight
          this.err='';this.updated=new Date().toLocaleTimeString('zh-CN');return
        }
        if(this.page===this.pages[7]){
          if(this.durationDay){
            const report=await this.api(this.durationPath()+'&offset='+this.offset)
            if(id!==this.refreshId)return
            this.durationReport=report
          }
          this.err='';this.updated=new Date().toLocaleTimeString('zh-CN');return
        }
        const s=await this.api('/admin/state?offset='+this.offset+'&queue='+(this.page===this.pages[3]));if(id!==this.refreshId)return;this.s=s;
        if(this.page===this.pages[5] && this.billingId!==null){
          const detail=await this.api('/admin/billing/'+this.billingId+'?offset='+this.billingOffset)
          if(id!==this.refreshId)return
          this.billingReport=detail
        }
        this.selected=this.selected.filter(jid=>s.jobs.some(j=>j.id===jid && j.phase==='waiting'));
        if(this.accountNode && !s.nodes.some(n=>n.id===this.accountNode))this.accountNode='';
        this.ready=true;this.err='';this.updated=new Date().toLocaleTimeString('zh-CN')}catch(e){if(id===this.refreshId){this.err=e.message;this.queueLoading=false}}},
      async pause(n){try{await this.api('/admin/nodes/'+encodeURIComponent(n.id)+'/pause?paused='+(!n.paused),'PUT');await this.refresh()}catch(e){this.err=e.message}},
      editPriority(n){this.editingNode=n.id;this.priority=n.priority},
      async savePriority(n){
        try{
          await this.api('/admin/nodes/'+encodeURIComponent(n.id)+'/priority','PUT',
            {priority:this.priority})
          this.editingNode='';this.nodeFeedback='已保存「'+n.name+'」的优先级。';await this.refresh()
        }catch(e){this.nodeFeedback=e.message}
      },
      async queueAction(action,id=null,pending='正在处理…'){
        if(this.working)return
        this.working=true
        this.noteId=id
        this.queueFeedback=''
        const notify=(text,error=false)=>{
          if(id)this.rowNotes[id]={text,error}
          else this.queueFeedback=text
        }
        notify(pending)
        try{notify(await action())}catch(e){notify(e.message,true)}
        finally{await this.refresh();this.working=false}
      },
      toggleDispatch(){return this.queueAction(async()=>{
        const result=await this.api('/admin/auto-dispatch?enabled='+!this.queue.auto_dispatch,'PUT')
        return result.auto_dispatch?'自动派发已开启。':'自动派发已关闭。'
      })},
      setTarget(j,select){
        const node=select.value
        return this.queueAction(async()=>{
          try{await this.api('/admin/jobs/'+encodeURIComponent(j.id)+'/target','PUT',{node:node||null})}
          catch(e){select.value=j.target_node||'';throw e}
          return node?'已指定执行电脑 · '+this.queueNodeName(node):'已恢复按优先级派发。'
        },j.id,'正在更新派发目标…')
      },
      pin(j){return this.queueAction(async()=>{
        await this.api('/admin/jobs/'+encodeURIComponent(j.id)+'/pin','PUT')
        return '已移至待派发队列顶部。'
      },j.id,'正在置顶…')},
      dispatchJobs(ids,id=null){return this.queueAction(async()=>{
        const r=await this.api('/admin/dispatch','POST',{jobs:ids})
        this.selected=this.selected.filter(selected=>!r.dispatched[selected])
        if(id){
          if(r.skipped[id])throw new Error(r.skipped[id])
          return '已派发至 '+this.queueNodeName(r.dispatched[id])+'，等待节点领取。'
        }
        const skipped=Object.entries(r.skipped).map(([job,reason])=>job+'（'+reason+'）')
        return '已派发 '+Object.keys(r.dispatched).length+' 项。'+(skipped.length?'未派发：'+skipped.join('、'):'')
      },id,'正在分配执行节点…')},
      async reviewNode(r,decision){
        if(decision==='reject' && !confirm('拒绝「'+r.name+'」的接入申请？该电脑再次连接时需要重新审批。'))return
        try{
          await this.api('/admin/node-requests/'+r.id+'/'+decision,'PUT')
          this.nodeFeedback=decision==='approve'?'已为「'+r.name+'」建档，等待电脑上报心跳。':'已拒绝「'+r.name+'」的申请。'
          await this.refresh()
        }catch(e){this.nodeFeedback=e.message}
      },
      async deleteNode(n){
        if(!confirm('删除电脑「'+this.nodeLabel(n.id)+'」？该安装实例将无法自动重连，节点账号将从账号池移除。历史任务记录会保留。'))return
        try{
          await this.api('/admin/nodes/'+encodeURIComponent(n.id),'DELETE')
          this.nodeFeedback='已删除电脑「'+n.name+'」。'
          await this.refresh()
        }catch(e){this.nodeFeedback=e.message}
      },
      openBilling(account){
        this.billingId=account;this.billingOffset=0;this.billingReport=null
        this.creditDelta=null;this.creditNote='';this.creditRetry=null;this.creditMessage=''
        this.refresh()
      },
      billingPage(offset){this.billingOffset=offset;this.refresh()},
      async adjustCredit(){
        const delta=this.creditDelta, account=this.billingId, note=this.creditNote.trim()
        if(this.creditBusy || !Number.isInteger(delta) || !delta)return
        const previous=this.creditRetry
        if(!previous || previous.account!==account || previous.delta!==delta || previous.note!==note){
          const bytes=crypto.getRandomValues(new Uint8Array(16))
          this.creditRetry={account,delta,note,id:Array.from(bytes,b=>b.toString(16).padStart(2,'0')).join('')}
        }
        this.creditBusy=true
        try{
          const result=await this.api('/admin/billing/'+account+'/adjustments','POST',{
            delta_seconds:delta,note,request_id:this.creditRetry.id
          })
          if(this.billingId===account){
            this.creditMessage='已调整额度，余额 '+result.balance_seconds+' 秒。'
            this.creditRetry=null;this.creditDelta=null;this.creditNote='';this.billingOffset=0
          }
          await this.refresh()
        }catch(e){if(this.billingId===account)this.creditMessage=e.message}
        finally{this.creditBusy=false}
      },
      cancelJob(j){
        if(this.cancelId!==j.id || this.working)return
        this.cancelId=null
        return this.queueAction(async()=>{
          await this.api('/admin/jobs/'+encodeURIComponent(j.id)+'/cancel','POST')
          return '取消请求已确认。'
        },j.id,'正在等待取消确认…')
      },
      mediaValue(name){return this.mediaDraft[name] ?? this.platform.media_settings[name] ?? ''},
      async saveMediaSettings(){
        this.mediaSaving=true
        try{
          const changes=Object.fromEntries(Object.entries(this.mediaDraft).map(([key,value])=>[key,value.trim()||null]))
          await this.api('/admin/platform/media-settings','PUT',changes)
          Object.assign(this.platform.media_settings,changes)
          this.mediaDraft={}
          this.mediaMessage='设置已保存'
          await this.refresh()
        }catch(e){this.mediaMessage=e.message}
        finally{this.mediaSaving=false}
      },
      async platformAction(path,method,data){
        try{await this.api('/admin/platform'+path,method,data);this.platformMessage='已保存';await this.refresh();return true}
        catch(e){this.platformMessage=e.message;return false}
      },
      async addUser(){
        if(await this.platformAction('/users','POST',{name:this.newUser}))this.newUser=''
      },
      async renameUser(user){
        const name=prompt('用户名',user.name)?.trim()
        if(name)await this.platformAction('/users/'+user.id,'PUT',{name,enabled:Boolean(user.enabled)})
      },
      deleteUser(user){
        if(confirm('删除用户「'+user.name+'」并禁用其密钥？'))return this.platformAction('/users/'+user.id,'DELETE')
      },
      editNodeModels(node){
        this.editNode=node.id;this.nodeProfiles=JSON.stringify(node.profiles,null,2)
      },
      async saveNodeModels(){
        try{
          const profiles=JSON.parse(this.nodeProfiles)
          if(await this.platformAction('/nodes/'+encodeURIComponent(this.editNode)+'/legacy-models','PUT',profiles))this.editNode=''
        }catch(e){this.platformMessage=e.message}
      },
      editPolicy(key){
        this.policy={...key}
        this.policyModels=key.models===null?'*':key.models.join(', ')
        this.platformMessage=''
      },
      async savePolicy(){
        const {id,name,...policy}=this.policy
        policy.enabled=Boolean(policy.enabled)
        policy.models=this.policyModels.trim()==='*'?null:this.policyModels.split(',').map(s=>s.trim()).filter(Boolean)
        policy.expires_at=policy.expires_at||null
        if(await this.platformAction('/keys/'+id,'PUT',policy))this.policy=null
      },
      async issueKey(){try{const r=await this.api('/admin/keys','POST',{name:this.keyName,role:'client'});this.issued=r.key;this.keyName='';await this.refresh()}catch(e){this.err=e.message}},
      async revoke(k){if(!confirm('撤销 '+this.keyLabel(k)+' 的访问密钥？'))return;try{await this.api('/admin/keys/'+k.role+'/'+encodeURIComponent(k.name),'DELETE');await this.refresh()}catch(e){this.err=e.message}}
    },
    mounted(){document.addEventListener('keydown',this.drawerKey);document.addEventListener('pointerdown',this.outsideMore);this.refresh();this.timer=setInterval(()=>{if(this.ready&&!document.hidden)this.refresh()},5000)},beforeUnmount(){clearTimeout(this.searchTimer);document.removeEventListener('keydown',this.drawerKey);document.removeEventListener('pointerdown',this.outsideMore);clearInterval(this.timer)}
  }
}
