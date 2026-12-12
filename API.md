# 豆包调度中心 API

默认地址 http://127.0.0.1:8771 。在线文档见 /docs，OpenAPI 结构见 /openapi.json。生成接口使用 Seedance JSON 和 Bearer 鉴权。可信节点通过 X-Node-Instance 安装实例登记，免填密钥。管理接口使用本实例签发的管理员密钥。

## 额度与用量

每把调用方密钥有独立的预付秒数。新旧密钥首次启用计费时从 0 秒开始；后续重启保留余额。升级前的任务继续执行，历史任务不补扣。管理员在「API 管理 → 额度与明细」调整可用秒数并查看每笔记录。

| 操作 | 规则 |
| --- | --- |
| 创建任务 | 成功入队与扣费在同一事务中完成。每提交 1 秒视频扣 1 秒，余额不足返回 HTTP 402，Seedance 错误码为 `InsufficientBalance` |
| 重试或查询 | Seedance 可带 `Idempotency-Key`（最长 128 字符），同一把密钥、同一份请求重复提交返回原 ID；参数冲突返回 409。省略时，每次成功建单独立扣费。查询、回调和下载免费 |
| 取消 | 管理员通过 Hub 取消，或执行端操作员主动取消，确认后一次性退还原扣秒数。调用方自行取消、任务失败或超时保留扣费 |
| 撤销密钥 | 保留原账户的流水。同名重新签发使用独立账户和余额 |

调用方用 `Authorization: Bearer <调用方密钥>` 请求 `GET /platform/v1/usage`，可见自身 `balance_seconds`（余额）、`calls`（建单数）、`charged_seconds`（累计扣费）、`refunded_seconds`（累计退还）和 `used_seconds`（净用量）。`entries` 包含建单、退还、管理员调整记录，`offset` 分页，每页最多 50 条。该端点为 Hub 扩展。

管理员从 `GET /admin/state` 的 `keys[].account_id` 获取额度账户编号，使用管理员 Bearer 密钥访问以下接口。

| 方法与路径 | 作用 |
| --- | --- |
| `GET /admin/billing/{account_id}?offset=0` | 分页查看某把密钥的余额与流水，包括已撤销的密钥 |
| `POST /admin/billing/{account_id}/adjustments` | JSON 示例 `{"delta_seconds":60,"note":"补充额度","request_id":"credit-001"}`。负值扣减；同一调整重试须复用原编号，扣减超余额或同编号参数冲突返回 409 |
| `POST /admin/jobs/{jid}/cancel` | 使用管理台队列里的任务编号取消。已绑定节点的任务等待执行端确认后退还，未确认时可查询任务及账单 |

## Seedance

在管理台「API 管理」签发调用方密钥，保存为 `ARK_API_KEY`，请求头使用 `Authorization: Bearer $ARK_API_KEY`。Hub 新生成的密钥采用 `ark-<UUID>-<随机后缀>`，仅在签发它的 Hub 使用。[方舟密钥格式说明](https://console.volcengine.com/ark/region%3Acn-beijing/docs/quick-start-beginner)

本机 SDK Base URL 为 `http://127.0.0.1:8771/api/v3`。

| 方法 | 路径 | 返回 |
| --- | --- | --- |
| POST | `/api/v3/contents/generations/tasks` | 发送 JSON，成功返回 `{"id":"cgt-…"}` |
| GET | `/api/v3/contents/generations/tasks/{id}` | 当前状态，成功时含 `content.video_url` |
| GET | `/api/v3/contents/generations/tasks` | `total` 和 `items`，支持 `page_num`、`page_size`、`filter.status`、`filter.model`、`filter.service_tier` 及可重复的 `filter.task_ids` |
| DELETE | `/api/v3/contents/generations/tasks/{id}` | 排队中可取消，运行中返回 409，已结束可删除 |

```python
import os
from volcenginesdkarkruntime import Ark

ark = Ark(base_url="http://127.0.0.1:8771/api/v3", api_key=os.environ["ARK_API_KEY"])
tasks = ark.content_generation.tasks
task = tasks.create(
    model="doubao-seedance-2-0-260128",
    content=[{"type": "text", "text": "镜头跟随一只纸船顺流而下"}],
    duration=5,
    ratio="16:9",
    # callback_url="https://your-app.example/video-events",
)
result = tasks.get(task_id=task.id)
if result.status == "succeeded":
    print(result.content.video_url)
```

### cURL 快速接入

将 `HUB_URL` 设为调用方可达的 Hub 根地址，`ARK_API_KEY` 设为管理员签发并充值的调用方密钥。以下示例需要 Bash 和 jq。

```bash
export HUB_URL='http://127.0.0.1:8771'
read -rs -p '调用方密钥 ' ARK_API_KEY
export ARK_API_KEY
auth=(-H "Authorization: Bearer $ARK_API_KEY")
curl -fsS "${auth[@]}" "$HUB_URL/api/v3/models" | jq .
curl -fsS "${auth[@]}" "$HUB_URL/platform/v1/usage" | jq .balance_seconds

tasks="$HUB_URL/api/v3/contents/generations/tasks"
id=$(curl -fsS "${auth[@]}" -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: paper-boat-01' "$tasks" \
  -d '{"model":"doubao-seedance-2-0-260128","content":[{"type":"text","text":"纸船顺流而下"}],"duration":5}' | jq -er .id)
curl -fsS "${auth[@]}" "$tasks/$id" | jq .
curl -fsS "${auth[@]}" "$tasks?page_num=1&page_size=20&filter.status=queued" | jq .
```

排队和运行期间可以轮询同一任务。成功后读取 `content.video_url`，或使用 `curl -fL "${auth[@]}" "$HUB_URL/platform/v1/tasks/$id/video" -o output.mp4` 下载自己的归档文件。取消排队任务使用 `curl -X DELETE "${auth[@]}" "$tasks/$id"`。再次删除终态任务会移除调用方对记录和结果的访问。

### 输入、模型和素材

`GET /api/v3/models` 返回当前密钥有权限使用的模型 ID，包括已登记但暂时离线的执行渠道。调度台「平台设置」显示各渠道的模式、时长和参数。建单时，至少一个渠道须同时支持请求中的所有条件。派发时会再次检查目标节点。旧 Windows 管理工具默认配置为 `doubao-seedance-2-0-260128`，识别文生视频、首帧、首尾帧和多参考图。升级后的本机管理工具可通过处理限额接口的 `seedance_models` 声明更多能力。

| content 类型 | role | 输入约定 |
| --- | --- | --- |
| `text` | 省略 | 使用 `text` 字段传提示词 |
| `image_url` | `first_frame`、`last_frame`、`reference_image` | 单图默认首帧，首尾帧各一张，参考图按传入顺序处理，最多 9 张 |
| `video_url` | `reference_video` | 全模态渠道支持最多 3 段参考视频 |
| `audio_url` | `reference_audio` | 全模态渠道支持最多 3 段参考音频，搭配参考图片或视频 |

图片支持 PNG、JPEG、WebP，单图至多 15 MiB。音视频接受可解析的 MP4、MOV、MP3、WAV、M4A，单文件至多 50 MiB；上游模型可以有更严格的限制。单任务素材合计至多 150 MiB，全模态最多 12 个参考项。使用 HTTP(S) URL、带正确 MIME 的 Base64 data URL、预上传返回的 URL 或 `asset://<id>`。远程素材异步准备，网络暂时不可用会重试，内容校验失败可从任务 `error` 查看原因。

```bash
curl -fsS "${auth[@]}" -F 'file=@frame.png;type=image/png' "$HUB_URL/platform/v1/assets"
```

上传响应包含 `id`、`url`、`mime_type`、`bytes`。`GET /platform/v1/assets/{id}` 需要原调用密钥。全模态建单示例如下，其中的三个 ID 替换为实际上传返回的值。

```json
{
  "model": "doubao-seedance-2-0-260128",
  "content": [
    {"type":"text","text":"按参考视频中的运镜展示图中的纸船，并参考环境声"},
    {"type":"image_url","role":"reference_image","image_url":{"url":"asset://IMAGE_ID"}},
    {"type":"video_url","role":"reference_video","video_url":{"url":"asset://VIDEO_ID"}},
    {"type":"audio_url","role":"reference_audio","audio_url":{"url":"asset://AUDIO_ID"}}
  ],
  "duration": 5, "ratio": "16:9", "resolution":"720p", "generate_audio":true, "watermark":false
}
```

`duration` 省略时为 5 秒，`ratio` 省略时为 16:9。模型、时长、比例、分辨率、生成音轨和水印按执行渠道校验。固定随机种子、样片、固定镜头、输出尾帧、按帧数建单等未接入的选项会返回参数错误。Hub 以视频秒数计费，`GET /platform/v1/usage` 提供真实用量。建单校验错误遵循 `{"error":{"code":"…","message":"…"}}`。无权限为 403，余额不足为 402，超限为 429。升级前的调用密钥仍可查询自己原有的任务。

### 回调和结果

提供 `callback_url` 后，Hub 会投递 queued、running、succeeded、failed、expired 状态的查询快照，收到 HTTP 2xx 后完成。每个事件失败后最多再投递三次，同一任务按顺序投递。服务重启会继续处理未确认的事件。接收端应保存已处理的事件 ID，在同一业务事务中去重。

使用自己的 Bearer 密钥请求 `GET /platform/v1/callback-signing-key` 获取独立签名 secret。读取原始请求字节，验证时间戳（例如允许 5 分钟偏差）和 HMAC 后再处理 JSON。

```python
import hashlib, hmac, time

def verify(headers, raw_body, secret):
    stamp = headers["X-Hub-Timestamp"]
    event_id = headers["X-Hub-Event-Id"]
    if not stamp.isdecimal() or abs(time.time() - int(stamp)) > 300:
        return False
    message = (stamp + "." + event_id + ".").encode() + raw_body
    expected = "sha256=" + hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, headers["X-Hub-Signature"])
```

Hub 将节点回传的文件原样归档，保存成功后发布 succeeded。新归档任务的响应使用建单时的时长和比例；如果指定了分辨率或生成音轨，也返回对应的任务参数。持有 `content.video_url` 可在成功后 24 小时内直接下载。之后可凭原密钥访问 `GET /platform/v1/tasks/{id}/video`，直到文件按保留策略移除。轮询和下载与 Webhook 投递独立。可以在 `HUB_SEEDANCE_ALLOWED_ORIGINS` 中逐项配置允许的内网素材和回调源。外部素材 GET 的每次重定向都会重新校验地址，回调 POST 禁止重定向。

协议参考见[方舟创建任务](https://docs.volcengine.com/docs/ark/create-video-generation-task-api)、[查询任务](https://docs.volcengine.com/docs/ark/get-video-generation-task-api)、[分页查询](https://docs.volcengine.com/docs/ark/list-video-generation-tasks-api)和[取消或删除](https://docs.volcengine.com/docs/ark/cancel-or-delete-video-generation-tasks-api)。

## 节点协议

Windows Agent 对接顺序如下。下面的控制与上传路径供 Worker 使用。外部调用方始终通过 Seedance 任务接口提交和查询。

1. 向 `POST /agent/heartbeat` 发送实例凭据、容量、负载、账号列表和 `models`。每个模型填写 `id`、本地 `executor_model`、`modes`、`durations`、`ratios`、`resolutions`、`generate_audio` 和 `watermark`。最后两项填可实际执行的布尔值数组，空数组表示不接受该选项。
2. 经管理员批准后使用 `POST /agent/claim` 领取 `job_id`，随后调用 `POST /agent/begin/{job_id}` 确认绑定。领取后、绑定前可以续租或释放预留。
3. 读取 `GET /agent/jobs/{job_id}` 的 `request` 获取执行用的 Seedance JSON。Hub 将模型映射为节点配置的执行模型名，并把已校验的参考素材换成临时 URL。也可从 `assets` 使用序号逐一读取二进制。原 Windows 管理工具适配器使用 `fields` 和 `assets`，继续调用本机已有的执行引擎。
4. 使用 `POST /agent/jobs/{job_id}/report` 上报阶段、可选的 `progress`（0～100）、错误或实际使用的账号。执行端应保存建单意图以及本地任务 ID，重启后通过 `/agent/work` 恢复同一任务。
5. 生成完成后，向 `fields.result_push_url`（`POST /worker/results/{number}`）发送 multipart 表单，文件字段为 `file`，请求头为 `X-Hub-Result-Token: <fields.result_push_token>`。Hub 的 2xx 表示完成确认，上传失败可向原地址重试。单独上报进度完成不会发布成功状态。



| 方法、路径 | 用途 |
| --- | --- |
| POST /agent/heartbeat | 首次连接或申请被拒后再次连接会提交新的审批申请，等待期间返回 423。批准后周期上报电脑名、容量、占用、接单状态和账号摘要 |
| POST /agent/reapply | 已删除的电脑手动重新申请接入。申请被拒后可再次提交，待审批时重复提交返回同一状态 |
| POST /agent/claim | 获取短期预留，响应 job_id 或 null |
| POST /agent/begin/{job_id} | 确认绑定，过期或暂停返回 409。须在访问本机建单 API 前成功完成 |
| GET /agent/work | 当前节点需恢复、上报或处理指令的任务 |
| GET /agent/jobs/{job_id} | 获取原表单字段与素材清单 |
| GET /agent/jobs/{job_id}/assets/{seq} | 按序下载单张输入图片 |
| POST /agent/jobs/{job_id}/report | 上报生成、账号及回传状态 |
| POST /agent/jobs/{job_id}/command | 获取原任务待执行指令 |
| POST /agent/commands/{id}/result | 持久化指令结果 |

新节点首次连接时通过持久化的 X-Node-Instance 自动发起申请，管理员在「电脑节点」批准后即可接单。GET /agent/connection-test 测试当前来源是否允许免密钥连接。跨节点读取任务、素材和回传令牌均返回 404。心跳仅同步账号显示名称、管理工具账号 ID、暂停标记、额度摘要，以及已读取的豆包号 `doubao_id`（供全局账号池显示和搜索）和单向摘要 `identity`（供重复识别和跨机互斥）。旧节点只上报摘要时仍可参与重复筛选。相同摘要有已知豆包号时，账号池会展示该号码。Agent 不读取或传送浏览器 Cookie、绑定手机号或配置目录。

## 管理 API

请求携带 `Authorization: Bearer <Hub 管理员密钥>`。密钥由服务器上的 `bash start.sh admin-token` 签发或轮换。缺少、错误或已轮换的密钥返回 401。

| 方法、路径 | 用途 |
| --- | --- |
| PUT /admin/auto-dispatch?enabled=false | 持久化全局自动派发开关。GET /admin/state 的 auto_dispatch 返回当前值 |
| PUT /admin/nodes/{node}/priority | JSON 包含 priority（0～100，数值越大越优先） |
| PUT /admin/jobs/{jid}/pin | 将等待任务移至中央队列最前 |
| PUT /admin/jobs/{jid}/target | JSON 包含 node，传电脑编号指定目标或传 null 解除指定 |
| POST /admin/dispatch | jobs 为 1～100 个任务编号的数组。dispatched 为已预留任务到电脑的映射，skipped 逐项说明原因。按置顶、入队顺序分配 |
| GET /admin/state?offset=0 | 汇总指标、节点、账号、100 条任务、密钥元数据和最近 200 条日志。queue=true 按派发队列顺序分页 |
| PUT /admin/node-requests/{id}/{decision} | 使用 /admin/state 的 node_requests 中的申请 ID。approve 批准建档，reject 拒绝本次申请。重连产生新的申请 ID，须单独审批 |
| PUT /admin/nodes/{node}/pause?paused=true | 暂停接单；传 false 恢复 |
| DELETE /admin/nodes/{node} | 删除电脑，撤销节点密钥并清理账号摘要和专属回传地址。预留任务退回队列，历史任务保留原节点编号。仍有绑定任务待完成、待回传或有待执行指令时返回 409 |
| POST /admin/keys | 签发 Seedance 调用方密钥。JSON 包含 name，role 默认且仅允许 client。可选 existing 用于复用已有调用密钥。响应中的明文只展示一次 |
| DELETE /admin/keys/{role}/{name} | 撤销调用方密钥，或撤销升级前已签发的旧版节点密钥。撤销已有的旧版节点密钥会暂停对应节点 |

`nodes[].delivered_video_seconds` 是该执行节点累计归档成功的视频时长（秒）。Hub 完成视频持久化后，按任务的 `duration` 计入一次。该汇总覆盖全部任务页。

节点表显示 `nodes[].today_delivered_video_seconds`，仅统计该节点在北京时间当天确认回传的视频秒数，无回传时为 0。`report_day` 返回此次统计对应的日期，点击秒数可查看该节点当天的时长清单。

管理员可通过 `GET /admin/video-durations?day=2026-12-11` 查询时长清单。按 Hub 首次收到成功回传确认的北京时间自然日归属，历史任务使用最早的成功回传日志时间。缺少确认时间的旧记录仅计入节点累计时长。可选参数 `node` 限定执行节点，`offset` 用于翻页。JSON 返回当天筛选范围内的总条数 `count`、总秒数 `seconds` 和最多 100 条明细 `rows`。加上 `format=csv` 可导出筛选范围内的全部明细。

密钥、原始表单和图片不会出现在管理总览响应中。


## 平台管理扩展

这些接口使用管理员 Bearer 密钥。管理台「平台设置」提供用户、密钥策略、模型、调用日志、回调日志和全局并发上限。

| 方法与路径 | 参数或用途 |
| --- | --- |
| `GET /admin/platform?offset=0` | 平台配置，最近 50 条回调，按 offset 分页的调用日志 |
| `POST /admin/platform/users` | `{"name":"工作室","enabled":true}` |
| `PUT /admin/platform/users/{id}`、`DELETE /admin/platform/users/{id}` | 改名、启停或删除。删除用户会禁用关联的密钥 |
| `PUT /admin/platform/keys/{account_id}` | 整体更新密钥策略，示例见下方。签发密钥时也可把同一对象放在 `POST /admin/keys` 的 `policy` 字段 |
| `PUT /admin/platform/models/{model}` | `{"enabled":false}` 停止该模型的新建任务 |
| `PUT /admin/platform/nodes/{node}/legacy-models` | 为旧 Windows 节点填写实际可用模型列表，字段见 Worker 样例配置。限传统文字和图片能力 |
| `PUT /admin/platform/settings` | `{"max_inflight":8}` 持久化全局并发上限 |
| `GET /admin/platform/tasks/{id}` | 查询已保存的原请求、执行历史、成品 SHA-256 和实际结果元数据。升级前的任务可能缺少历史明细 |

```json
{"user_id":1,"enabled":true,"expires_at":1893456000,"models":["doubao-seedance-2-0-260128"],"concurrency":2,"rpm":60,"daily_seconds":900}
```

`models:null` 表示所有开放模型，空数组禁止建单。三个额度的 0 表示不限。RPM 按密钥使用滚动 60 秒窗口，并发计算已受理且未结束的任务。每日用量按 UTC 自然日统计成功建单提交的秒数。每把密钥独立拥有任务、素材、余额和流水，同一用户名下的密钥也分别隔离。

节点使用现有心跳、领取、绑定、上报和回传凭据。`PUT /agent/leases/{job_id}` 续租预留或绑定任务，`DELETE /agent/leases/{job_id}` 释放执行前预留。预留过期可重新派发，已开始执行的任务在原节点恢复，心跳自动刷新绑定租约。

### 管理员任务详情与媒体

以下路径中的 `{id}` 可以填 Hub 的 `job_id` 或 Seedance 的 `task_id`。在管理端地址发送 `Authorization: Bearer <管理员密钥>`。任务队列和时长清单通过 `can_play` 标识有可读归档的记录。S3 对象大小检查在列表中最多缓存 30 秒，打开详情与读取媒体时重新检查。

| 方法与路径 | 返回内容 |
| --- | --- |
| `GET /admin/platform/tasks/{id}` | 任务标识、调用方、节点、已记录的执行账号、时间、提示词、参数来源、素材、执行记录、归档与探测结果 |
| `GET /admin/platform/tasks/{id}?raw=true` | 单独返回脱敏后的完整原始提交，包括内联 Base64。未保存原请求的历史任务返回 404 |
| `GET /admin/platform/tasks/{id}/assets` | 按提交顺序排列的素材。每项包含从 0 开始的 `seq`、`kind`、`role`、`mime`、字节数与文件状态 |
| `GET /admin/platform/tasks/{id}/assets/{seq}` | 从 Hub 素材存储流式读取指定序号的文件。任务副本缺失时可读取同一调用方已上传的原件 |
| `GET /admin/platform/tasks/{id}/video` | 从本地归档或 S3 流式读取 MP4。尚未归档或已清理返回 404，存储暂不可用返回 503 |
| `POST /admin/platform/tasks/{id}/playback-token` | 返回 `url` 和 Unix 秒数 `expires_at`。默认签发视频播放链接，有效期 600 秒 |

详情的 `request` 是用户提交值，大段 Base64 以折叠标记代替。`defaults` 保存建单时采用的默认值，`prompt_parameters` 保存从提示词后缀解析的选项，`requirements` 是调度要求。`worker_parameters` 为 Hub 保存的节点任务字段，结合 `worker_bound` 判断是否已有节点执行记录。新归档的 `result` 为空对象，旧归档保留已有的成品探测值。历史记录缺少的字段返回 `null` 或空集合。原始请求视图和导出均对凭据、外部 URL 的路径与查询参数脱敏。

`archive.state` 可为 `available`（可读）、`pending`（等待回传）、`unarchived`（已结束但未归档）、`archive_failed`（最近归档尝试失败且尚无可读归档）、`removed`（已清理）、`missing`（文件缺失）、`incomplete`（大小不符）、`unavailable`（存储暂不可读）或 `unrecorded`（无归档记录）。执行记录中的 `elapsed_seconds` 为距提交时间的秒数，`since_previous_seconds` 为与上一条记录的间隔。

签发接口的 JSON 可传 `{"purpose":"play"}`、`{"purpose":"download"}`，指定素材时再加入 `"seq":0`。浏览器将返回的相对路径接到管理端根地址即可使用。签名限定任务、资源、用途和到期时间，过期或改动后返回 403。下载用途返回附件响应。两个媒体接口都支持单段 `Range: bytes=0-1023`、开放结尾和后缀范围。部分响应返回 206、`Content-Range` 和 `Content-Length`，无效范围返回 416。

```bash
curl -fsS -H "Authorization: Bearer $HUB_ADMIN_KEY" \
  "$HUB_URL/admin/platform/tasks/$id"
curl -fsS -X POST -H "Authorization: Bearer $HUB_ADMIN_KEY" \
  -H 'Content-Type: application/json' -d '{"purpose":"play"}' \
  "$HUB_URL/admin/platform/tasks/$id/playback-token"
```


### 管理员任务队列

`GET /admin/task-queue` 支持组合查询参数 `status`、`caller`、`node`、`q`、`page` 和 `page_size`。状态采用 Seedance 的六种任务状态，调用方和节点筛选值分别取自返回的 `callers[].id`、`nodes[].id`。关键词匹配任务 ID、提示词、标题或提交模型。响应包含全库状态计数 `counts`、筛选后总数 `total`、实际页码和当前页 `items`。每次最多返回 100 条摘要。节点实际上报的百分比位于 `snapshot.progress`。

`GET /admin/platform/tasks/{id}/thumbnail` 使用管理员 Bearer 鉴权，返回从可读归档中提取的 JPEG。历史文件首次访问时生成并缓存缩略图。无可读归档返回 404，提帧失败返回 503。
