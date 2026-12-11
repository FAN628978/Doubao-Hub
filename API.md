# 豆包调度中心 API

默认地址 http://127.0.0.1:8771 。在线文档见 /docs，OpenAPI 结构见 /openapi.json。H3 调用方与管理控制台使用各自的授权。可信节点通过 X-Node-Instance 安装实例登记，免填密钥。管理接口使用本实例签发的管理员密钥。

## 额度与用量

同一调用方密钥在 Seedance 和 MyH3 共享预付秒数。新旧密钥首次启用计费时从 0 秒开始；后续重启保留余额。升级前的任务继续执行，历史任务不补扣。管理员在「API 管理 → 额度与明细」调整可用秒数并查看每笔记录。

| 操作 | 规则 |
| --- | --- |
| 创建任务 | 成功入队与扣费在同一事务中完成。每提交 1 秒视频扣 1 秒，余额不足返回 HTTP 402，Seedance 错误码为 `InsufficientBalance` |
| 重试或查询 | MyH3 用原幂等键或固定任务编号重试。Seedance 可带 `Idempotency-Key`（最长 128 字符），同一把密钥、同一份请求重复提交返回原 ID；参数冲突返回 409。省略时，每次成功建单独立扣费。查询、回调和下载免费 |
| 取消 | 管理员通过 Hub 取消，或执行端操作员主动取消，确认后一次性退还原扣秒数。调用方自行取消、任务失败或超时保留扣费 |
| 撤销密钥 | 保留原账户的流水。同名重新签发使用独立账户和余额 |

调用方用 `Authorization: Bearer <调用方密钥>` 请求 `GET /api/v3/usage`，可见自身 `balance_seconds`（余额）、`calls`（建单数）、`charged_seconds`（累计扣费）、`refunded_seconds`（累计退还）和 `used_seconds`（净用量）。`entries` 包含建单、退还、管理员调整记录，`offset` 分页，每页最多 50 条。该端点为 Hub 扩展。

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

**输入**　支持文生视频、首帧、首尾帧和 1～9 张参考图。图片通过 `{"type":"image_url","image_url":{"url":"…"},"role":"first_frame"}` 放入 `content`。角色可选 `first_frame`（单图默认）、`last_frame`、`reference_image`。图片支持 HTTP(S) URL 及 PNG/JPEG/WebP 的 Base64 data URL，尺寸和大小限制同 MyH3。纯图片任务使用默认提示词“根据输入图像生成视频”。

**参数**　支持 `model`、`content`、`ratio`、`duration`、`callback_url`、`execution_expires_after`、`safety_identifier`。旧式提示词后缀 `--ratio`、`--duration` 也可使用。节点按具体时长调度，省略时使用 5 秒。Seedance 2.0 / 2.5 系列模型 ID 映射到节点模型名称，实际可用版本取决于管理工具。视频/音频参考、固定随机种子、分辨率、水印、音轨控制、智能时长和返回尾帧等需要执行端支持，目前指定这些选项会收到参数错误。错误为 `{"error":{"code":"…","message":"…"}}`。

**回调和视频下载**　提供 `callback_url` 后，Hub 在 `queued`、`running`、`succeeded`、`failed`、`expired` 状态变化时向该地址 POST JSON。正文与该时刻查询同一任务的响应一致。成功时读取 `content.video_url`，失败时读取 `error.code` 和 `error.message`。接收端返回 HTTP 2xx 确认收到。终态通知发送失败时最多额外重试三次，重启后继续投递。接收端可按任务 ID 和状态去重。取消的任务可查询到 `cancelled`。

下载链接持有者可直接 GET 视频，有效期 24 小时。跨机部署时，`HUB_SEEDANCE_BASE_URL` 设置为调用方可访问的 Hub 根地址。内网图片或 Webhook 地址需在 `HUB_SEEDANCE_ALLOWED_ORIGINS` 中填写协议、主机和端口，例如 `http://192.168.1.20:8080`。节点回传到 Hub 后即可查询下载，与 Webhook 是否成功独立。

协议参考：[方舟创建视频生成任务](https://console.volcengine.com/ark/region%3Acn-beijing/docs/create-video-generation-task-api)、[查询视频生成任务](https://console.volcengine.com/ark/region%3Acn-beijing/docs/get-video-generation-task-api)。

## MyH3

| 方法 | 路径 | 返回 |
| --- | --- | --- |
| GET | /docs | H3 连通性探测。同一调用密钥无效时返回 401 |
| POST | /api/v1/videos | multipart/form-data。202 表示任务已持久化 |
| GET | /api/v1/videos/{job_id} | 原任务的生成状态与回传状态 |
| POST | /api/v1/videos/generations/{job_id}/start | 向原节点传递执行请求 |
| POST | /api/v1/videos/generations/{job_id}/recall | 原节点从已有关联会话召回结果 |
| POST | /api/v1/videos/generations/{job_id}/cancel?confirm_cancel=true | 定向取消 |
| GET | /health | 未认证的 Hub 存活检查 |

**建单字段**

| 字段 | 约定 |
| --- | --- |
| prompt | 必填，1～10000 字 |
| job_id | 可选。H3 首次执行通常传 job_ 加正整数。改派版本由 Hub 分配兼容编号 |
| idempotency_key | 建议填写，最长 128 字。原样下发本机。H3 传 h3-video-task-{执行标识} |
| mode | text2video、image2video、first_last_frame、reference_images |
| reference / first_frame / last_frame | 文生视频无图；首帧一个；首尾帧各一个；参考图为 1～9 个同名 reference 文件，保留顺序 |
| ratio、duration | 默认 16:9 和 4 秒。时长须在 1～60 秒内 |
| model、project_name、episode_name、shot_name、task_name | 兼容 H3 字段。实际模型由管理工具决定 |
| submit_mode、auto_start | 可选。省略时使用原管理工具设置 |
| result_push_url、result_push_token | MyH3 提交完整 HTTP(S) 回传 URL，可带 h3_execution。公网回传由 MyH3 签发单任务令牌，节点按原地址和令牌回传。 |
| account_id | 跨电脑调用时留空。本机执行前分配账号 |

素材支持 PNG、JPEG、WEBP，单图最多 15 MiB，宽高均在 128～8192 像素范围内。非法参数返回 422，图片过大返回 413。同幂等键和相同生成参数返回原 job_id；不同生成参数、已占用任务编号，或已绑定节点后替换回传凭据，返回 409。固定任务编号的请求在没有幂等键时也可安全重试；两者均省略表示创建新的独立任务。

```json
{"job_id":"job_42","status":"queued","status_url":"/api/v1/videos/job_42","delivery_state":"","duration":4}
```

轮询字段包括 status、submit_mode、duration、delivery_state。节点上报后还包括 account_id、error_code、error_message、delivery_attempts、delivery_next_retry_at 和 accepted。downloaded 表示管理工具已有本地归档；delivered 表示 H3 已确认回传。H3 当前版本在建单后等待回推，文件接收端为 H3 的 POST /api/v1/doubao-results/{id}，视频字段为 file，凭据为 X-Doubao-Push-Token。Hub 不提供 MP4 拉取接口。

节点在线时，控制请求等待实际执行结果约 13 秒。未确认返回 504；节点离线时返回 503。已绑定任务的取消会保留至节点重连，H3 收到 2xx 才能据此确认原节点已执行取消。未绑定任务可立即取消。401 表示调用方凭据无效，404 表示找不到任务，409 表示状态冲突或任务未分配。召回和启动发生超时后应先查询原任务。

## 节点协议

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
| POST /admin/keys | 签发 MyH3 或 Seedance 调用方密钥。JSON 包含 name，role 默认且仅允许 client。可选 existing 用于复用已有调用密钥。响应中的明文只展示一次 |
| DELETE /admin/keys/{role}/{name} | 撤销调用方密钥，或撤销升级前已签发的旧版节点密钥。撤销已有的旧版节点密钥会暂停对应节点 |

`nodes[].delivered_video_seconds` 是该执行节点累计成功回传到 H3 的视频时长（秒）。同一任务上报 `downloaded` 和 `delivery_state=delivered` 后，按任务的 `duration` 计入一次。该汇总覆盖全部任务页。

节点表显示 `nodes[].today_delivered_video_seconds`，仅统计该节点在北京时间当天确认回传的视频秒数，无回传时为 0。`report_day` 返回此次统计对应的日期，点击秒数可查看该节点当天的时长清单。

管理员可通过 `GET /admin/video-durations?day=2026-12-11` 查询时长清单。按 Hub 首次收到成功回传确认的北京时间自然日归属，历史任务使用最早的成功回传日志时间。缺少确认时间的旧记录仅计入节点累计时长。可选参数 `node` 限定执行节点，`offset` 用于翻页。JSON 返回当天筛选范围内的总条数 `count`、总秒数 `seconds` 和最多 100 条明细 `rows`。加上 `format=csv` 可导出筛选范围内的全部明细。

密钥、原始表单和图片不会出现在管理总览响应中。
