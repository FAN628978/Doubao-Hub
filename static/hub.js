const labels = { queued:'排队中',ready:'待处理',opening:'打开网页',configuring:'配置中',uploading:'上传素材',submitting:'提交中',confirming:'确认中',generating:'生成中',downloading:'下载中',awaiting_manual_send:'待人工发送',needs_review:'待复查',downloaded:'已归档',failed:'失败',delivered:'已回传',pending:'回传中',not_requested:'未请求',waiting:'等待回传' }
export function dashboardOptions({ request, resource }) {
  return {
    data:()=>({pages:['运行总览','电脑节点','全局账号池','任务队列','负载均衡','API 管理','运行日志','时长清单','平台设置'],icons:['◈','▣','◎','≡','⇄','⌘','▤','◷','⚙'],page:'运行总览',durationDay:new Intl.DateTimeFormat('sv-SE',{timeZone:'Asia/Shanghai'}).format(new Date()),durationNode:'',durationReport:null,ready:false,err:'',s:{nodes:[],jobs:[],keys:[],logs:[],counts:{}},updated:'',filter:'',accountNode:'',duplicatesOnly:false,nodeFeedback:'',queueFeedback:'',selected:[],working:false,editingNode:'',priority:0,refreshId:0,offset:0,keyName:'',issued:'',billingId:null,billingReport:null,billingOffset:0,
      platform:null,editNode:'',nodeProfiles:'',policy:null,policyModels:'',newUser:'',platformMessage:'',inflight:null,creditDelta:null,creditNote:'',creditRetry:null,creditBusy:false,creditMessage:'',timer:null}),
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
      waiting(){return this.jobs.filter(j=>j.phase==='waiting')},
      jobs(){return this.s.jobs.filter(j=>this.matches(j.title,j.id,j.node,j.target_node,this.nodeLabel(j.node||j.target_node),this.label(j.status),this.label(j.delivery)))},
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
      go(p,accountNode=''){this.page=p;this.billingId=null;this.billingReport=null;this.durationReport=null;this.durationNode=p===this.pages[7]?accountNode:'';this.selected=[];this.editingNode='';this.queueFeedback='';this.accountNode=p===this.pages[2]?accountNode:'';this.duplicatesOnly=false;this.nodeFeedback='';this.filter='';this.issued='';this.offset=0;this.refresh()},
      async openResource(path,filename){
        try{await resource(path,filename)}catch(e){this.err=e.message}
      },
      api: request,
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
        this.ready=true;this.err='';this.updated=new Date().toLocaleTimeString('zh-CN')}catch(e){if(id===this.refreshId)this.err=e.message}},
      async pause(n){try{await this.api('/admin/nodes/'+encodeURIComponent(n.id)+'/pause?paused='+(!n.paused),'PUT');await this.refresh()}catch(e){this.err=e.message}},
      editPriority(n){this.editingNode=n.id;this.priority=n.priority},
      async savePriority(n){
        try{
          await this.api('/admin/nodes/'+encodeURIComponent(n.id)+'/priority','PUT',
            {priority:this.priority})
          this.editingNode='';this.nodeFeedback='已保存「'+n.name+'」的优先级。';await this.refresh()
        }catch(e){this.nodeFeedback=e.message}
      },
      async queueAction(action){
        if(this.working)return
        this.working=true;this.queueFeedback=''
        try{this.queueFeedback=await action()}catch(e){this.queueFeedback=e.message}
        finally{await this.refresh();this.working=false}
      },
      toggleDispatch(){return this.queueAction(async()=>{
        const result=await this.api('/admin/auto-dispatch?enabled='+!this.s.auto_dispatch,'PUT')
        return result.auto_dispatch?'自动派发已开启。':'自动派发已关闭。'
      })},
      setTarget(j,node){return this.queueAction(async()=>{
        await this.api('/admin/jobs/'+encodeURIComponent(j.id)+'/target','PUT',{node:node||null})
        return '已更新 '+j.id+' 的派发目标。'
      })},
      pin(j){return this.queueAction(async()=>{
        await this.api('/admin/jobs/'+encodeURIComponent(j.id)+'/pin','PUT')
        return j.id+' 已置顶。'
      })},
      dispatchJobs(ids){return this.queueAction(async()=>{
        const r=await this.api('/admin/dispatch','POST',{jobs:ids})
        this.selected=this.selected.filter(id=>!r.dispatched[id])
        const skipped=Object.entries(r.skipped).map(([id,reason])=>id+'（'+reason+'）')
        return '已派发 '+Object.keys(r.dispatched).length+' 项。'+(skipped.length?'未派发：'+skipped.join('、'):'')
      })},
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
        if(!confirm('取消任务 '+j.id+'？确认由本端取消后，已扣秒数将退回原密钥。'))return
        return this.queueAction(async()=>{
          await this.api('/admin/jobs/'+encodeURIComponent(j.id)+'/cancel','POST')
          return '节点或调度中心已确认取消请求。'
        })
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
    mounted(){this.refresh();this.timer=setInterval(()=>{if(this.ready&&!document.hidden)this.refresh()},5000)},beforeUnmount(){clearInterval(this.timer)}
  }
}
