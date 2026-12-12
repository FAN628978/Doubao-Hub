# 豆包调度中心

独立运行的 Linux 调度服务，包含网页管理台、SQLite 数据库和可下载的 Windows Agent。管理台登录、节点审批和任务队列在本机完成。视频由 Windows 上的豆包管理工具或单独配置的方舟 Worker 生成，结果由节点上传到 Hub，调用方从 Hub 下载。

## 首次启动

在装有 Bash、Python 3.11+、uv 和 FFmpeg（含 ffprobe）的 Linux 机器上，将整个项目放入任意目录，从项目目录运行以下命令。首次启动时 uv 按 `uv.lock` 安装依赖，管理台使用随项目附带的 Vue，无需 Node.js。

```bash
bash start.sh admin-token
bash start.sh
```

第一条命令显示管理员密钥，请保存后在浏览器打开 **http://127.0.0.1:8771/**，输入密钥登录。以后启动只需第二条命令。重新执行第一条命令会立即轮换密钥。服务健康检查地址为 `/health`。

如在远程服务器运行，可用 SSH 将服务器的 8771 端口转发到自己的电脑，例如 `ssh -L 8771:127.0.0.1:8771 用户@服务器`。在浏览器中仍使用上面的本机地址。

## 配置与迁移

默认监听环回地址。需要修改时将 `hub.env.example` 复制为 `hub.env`，调整后重启服务。脚本以项目目录为工作目录，`HUB_DATA` 默认指向其中的 `state/`。

- **部署空白实例**　复制项目源文件及锁文件。目标机器首次启动时会重建 `.venv/`，运行 `bash start.sh admin-token` 创建独立凭据。
- **迁移已有独立实例**　先停旧服务，再复制项目、`hub.env` 和完整的 `state/`，跳过 `.venv/` 及缓存。使用自定义 `HUB_DATA` 时另外迁移对应目录。管理员密钥、调用密钥、节点、队列和参考图都随数据库迁移。运行中的数据库应使用 SQLite 的 `.backup` 建立一致快照。新实例恢复后再将节点和调用方指向新地址。
- **后台运行**　在目标机器的最终目录运行 `bash install-service.sh`，安装当前用户的 `doubao-hub-standalone.service`。用 `systemctl --user status doubao-hub-standalone` 查看状态，用 `journalctl --user -u doubao-hub-standalone` 查看日志。移动目录后重新运行安装脚本以更新路径。

## Windows 节点

在执行电脑上安装 uv，启动本机豆包管理工具（默认 `127.0.0.1:8765`）。在管理台「电脑节点」下载并解压 Windows Agent，然后从解压目录运行以下命令，把示例地址、名称换成自己的值。

```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1 -HubUrl http://192.168.1.10:8771 -Name studio-01
```

局域网直连时，在 Hub 的 `hub.env` 中设置 `HUB_HOST` 为服务器局域网地址，`HUB_NODE_NETWORKS` 填写允许接入的节点 IP 或 CIDR（多个用逗号分隔）。也可在节点上通过 SSH 隧道连接 Hub。首次连接时，Agent 自动提交接入申请。在管理台「电脑节点」核对名称并批准，电脑即可接单。

安装目录为 `%LOCALAPPDATA%\DoubaoHubStandaloneAgent`。计划任务 `Doubao Hub Standalone Agent` 在用户登录时启动。管理工具要求本机 API 密钥时，安装命令加 `-LocalKey`。节点使用 HTTPS 服务地址时验证服务器证书，自建 CA 可通过 Agent 进程环境变量 `DOUBAO_CA_FILE` 指定 PEM 文件。公网节点反向代理只应将 HTTPS 的节点路径 `/agent/` 转发到 Hub 的 `/public-node/v1/agent/`，并将代理的直连 IP 加入 `HUB_NODE_NETWORKS`。该入口会验证节点实例凭据。切换同一台电脑的调度服务前，应先处理在途任务并停用原 Agent。

## 调用方额度

在管理台「API 管理」选中某把调用方密钥，打开「额度与明细」输入调整秒数。正数充值，负数扣减。新密钥和升级前的密钥初始余额均为 0 秒。建单成功即按提交的时长扣费，余额不足返回 HTTP 402。管理员可在「任务队列」取消任务，或由执行电脑的操作员取消。确认本端取消后，额度自动退回原密钥。调用方自行取消、任务失败或超时仍计费。电脑节点接入与额度独立。[明细查询及调整接口](API.md#额度与用量)

## Seedance 格式接入

在管理台「API 管理」签发调用方密钥，将方舟 SDK 的 `base_url` 设为 `http://127.0.0.1:8771/api/v3`、`api_key` 设为该密钥。视频由已审批的 Windows 节点生成。调用方可轮询任务，或使用 `callback_url` 接收状态 JSON，并从 `content.video_url` 下载 MP4。[请求示例与支持的参数](API.md#seedance)

跨机部署时，在 `hub.env` 设置 `HUB_SEEDANCE_BASE_URL` 为调用方可访问的 Hub 根地址。节点默认向同一地址上传，若使用独立的内网地址，可设置 `HUB_SEEDANCE_UPLOAD_BASE_URL`。两个配置值均填写根地址，不加 `/api/v3`。反向代理需转发调用路径 `/api/v3/`、平台路径 `/platform/v1/`，以及节点上传路径 `POST /worker/results/{编号}`。新配置重启后用于新任务。默认将 Seedance 视频持久化到 `HUB_DATA/seedance-videos/`。签名链接有效期为成功后 24 小时，调用方也可以凭原密钥下载归档。

## 在管理台查看任务与视频

「任务队列」支持按状态、调用方、执行电脑和关键词筛选全部任务，每页可选 25、50 或 100 条。表头固定，窄屏可横向滚动。点击任务名称打开右侧详情抽屉，点击归档视频缩略图直接播放。生成进度来自节点上报，缩略图由 FFmpeg 从归档 MP4 提取。待派发任务可勾选后批量派发，更多操作位于「⋯」菜单。

- **核对提交与执行**　可以复制完整提示词，对照提交参数、建单时的默认值、节点执行模型和成品探测值。原始 JSON 支持展开、复制及下载。大段 Base64 默认折叠，展示时分页。
- **查看参考素材**　图片可放大、下载，视频与音频可播放。预览读取 Hub 保存的文件，并按提交顺序标注首帧、尾帧或参考角色。
- **播放回传视频**　可读取的归档在列表显示「播放视频」和「下载视频」。播放器支持拖动、音量和全屏，可下载原 MP4。本地和 S3 均由 Hub 流式提供。页面会显示等待回传、归档失败、文件缺失或已清理等状态。
- **核对历史任务**　没有原请求或归档的任务仍可按 Hub 编号查看。缺失的默认值、执行阶段和媒体元数据按实际留存情况展示。服务启动时自动升级 SQLite，新增任务会记录参数来源。

浏览器通过管理端签发的十分钟短期链接读取单个媒体文件。长时间暂停后如提示读取失败，可点击「重新读取」。[管理员任务详情与媒体接口](API.md#管理员任务详情与媒体)

## 调度和恢复

节点汇报本机已占用的名额、排队量、处理上限、暂停状态、账号剩余额度。Hub 只在在线、接单且有可用额度和容量的节点上分配，优先选择优先级最高的合格电脑，同级按负载占比和最近派发时间轮转。Hub 以报告的额度做节点准入，最终账号、网页操作与平台实际额度仍由管理工具处理。已读取豆包号的账号以其摘要识别；若两台电脑共享已识别档案且有在途任务，Hub 会串行分配，以保留本机选号权。未读取身份的档案需由操作者确保各电脑独立授权。可在 hub.env 设置 HUB_MAX_INFLIGHT 约束整个 Hub 同时在途的任务数，默认 0 表示采用各节点限额。控制台“暂停接单”立即阻止新领取，在途任务继续上报和回传。

对由本机管理工具选号的节点，可在 `hub.env` 的 `HUB_ALLOW_EMPTY_ACCOUNTS` 中填写节点 ID，多个 ID 用逗号分隔。这些节点上报空账号列表时，Hub 按节点上报的空闲名额派发。上报了账号列表时，Hub 仍检查账号暂停状态和剩余额度。

「任务队列」顶部的「自动派发」默认开启，切换立即生效，重启后沿用上次设置。关闭后新任务继续入队，已派发任务仍由原电脑领取或执行，心跳、账号同步及回传照常进行。

两种状态下都能为等待中的任务置顶、指定电脑、单独派发或勾选后批量派发。指定电脑后任务只等待该电脑；选回「按优先级选电脑」可解除指定。批量操作按置顶和入队顺序逐项预留可用名额，并列出未派发的任务。指定电脑离线或没有合格账号时，任务留在队列中。

「电脑节点」可独立暂停接单、设置优先级（0～100，越大越优先）。Hub 根据电脑上报的本机处理能力和占用量计算空闲名额。人工派发沿用相同的账号、容量及全局在途限制。人工预留在节点领取时开始计时，节点离线、暂停或领取超时会释放预留。已确认绑定的任务继续在原电脑恢复。

45 秒未收到心跳即视为离线。初次领取的预留有效期为 20 秒，过期可交其他电脑。只有节点确认绑定之后才允许读取素材和回传令牌。此后的恢复固定回到原电脑。Agent 在本地记录提交意图，重启后先查询原 job_id 并核对幂等键。若执行端遗失记录、已有同名任务或提交回执无法确认，则显示待复查；先找原任务核实，避免重复生成。单节点 Agent 通过本机文件锁防止双开。

上传失败按原管理工具的重试时间处理。上传中的节点若异常退出，Agent 为原上传预留 660 秒后再恢复。重试始终使用本机归档结果。Hub 保存任务参数、素材和执行状态，节点上报失败或取消后更新对应的 Seedance 任务。控制指令在节点与 Hub 均有持久记录，结果不确定时需核对原任务。

## 平台部署和迁移

Hub 在一个 FastAPI 进程内提供 API Gateway、管理台、调度器、持久队列、素材准备及回调投递。管理员从「API 管理」签发密钥、充值，在「平台设置」创建用户、绑定密钥、设置有效期、模型名单、并发、RPM 和每日秒数。所有公开 Seedance 路径均在 `/api/v3` 下。素材、归档、额度和回调验签密钥在独立的 `/platform/v1` 下，Worker 协议见 [API 文档](API.md#节点协议)。

升级前先停止接收新任务并等待已绑定任务回传，旧版上传地址会在升级后停用。尚未开始的 Seedance 任务会迁移到新的上传路径，其他旧协议任务可在管理台核对并取消。然后停服务，备份 `hub.env` 和整个 `HUB_DATA` 目录，然后替换代码。执行 `bash start.sh migrate` 可单独应用幂等迁移，正常启动也会自动应用。原密钥、队列、余额和节点保持原有绑定。早期未记录的原始请求和执行细节无法历史回填。回滚请恢复成对的数据库备份与旧版本代码。使用 S3 时另行备份私有桶。

### Docker Compose 和 Nginx

需要 Docker Compose 2.24 或以上。空白实例从 `hub.env.example` 复制一份 `hub.env`，将 `HUB_SEEDANCE_BASE_URL` 设置为调用方可达的 HTTPS 根地址。运行以下命令创建服务和首个管理员凭据。

```bash
docker compose build
docker compose run --rm --no-deps hub python manage.py admin-token
docker compose up -d
docker compose ps
```

持久数据位于 `hub-data` 卷。管理台默认绑定宿主机 `127.0.0.1:8771`，可通过 SSH 隧道打开。Nginx 监听 `127.0.0.1:8080`，将站点现有 HTTPS 入口转发到此端口。外层代理也需允许大文件上传。容器配置仅将公开 API 和 Worker 入口映射至网关，Worker 的公网路径进入 Hub 的独立节点鉴权入口。若默认网段与宿主机冲突，同时修改 Compose 的子网、Nginx 固定 IP 和 `HUB_NODE_NETWORKS`。

### 生成结果存储

默认 `HUB_VIDEO_STORAGE=local`。使用 S3 或兼容对象存储时设置 `HUB_VIDEO_STORAGE=s3`、`HUB_S3_BUCKET`、`AWS_DEFAULT_REGION`，自建服务填写 `HUB_S3_ENDPOINT`。凭据使用 AWS 环境变量或实例角色，桶须允许服务读、写、删除对象。启动脚本会安装锁定的 s3 扩展，容器镜像已包含它。S3 上传并核对大小后才提交成功状态。平台保存文件摘要并代理下载，调用方使用相同的 Hub URL。已有 S3 对象须继续使用原桶和端点。文件默认保留至删除任务，`HUB_VIDEO_RETENTION_DAYS` 可设置一个正整数保留天数。

### 可选的方舟执行节点

现有 Windows 渠道继续使用自己的账号池。内置方舟 Worker 供已有方舟账户的部署使用，支持从上游下载结果并回传到本 Hub。启动后接单会消耗该方舟账户的实际额度。将 `agent/ark-worker.example.json` 复制为独立目录中的 `worker.json`，填写 Hub 地址、实际开通的模型、上游 endpoint ID 和已确认的参数能力。每个 Worker 使用独立目录保存本地接单日志。

```bash
read -rs -p '上游方舟密钥 ' ARK_UPSTREAM_KEY
export ARK_UPSTREAM_KEY
uv run --with httpx python agent/ark_worker.py --config /path/to/worker.json
```

在「电脑节点」批准新 Worker 后开始接单。示例中的 `account_seconds` 是该执行账号配置的单任务准入预算，真实消费由上游方舟账户记录。实例仅接 Seedance 任务。上游通过限于当前运行任务的签名 URL 读取参考素材，需能访问 `HUB_SEEDANCE_BASE_URL`。Worker 使用独立 HTTP 客户端下载成品，方舟密钥不会附带到素材、CDN、Hub 或 Webhook 请求。若上游建单已发出且回执不确定，任务进入待复查，避免重复生成和重复产生上游费用。

普通 Windows 节点继续从管理工具读取账号、负载、接单状态。管理工具可在 `GET /api/settings/processing-limit` 的 `seedance_models` 数组中按样例声明能力；旧节点可由管理员登记其实际可执行的模型 ID 和本地显示名称。离线节点的模型配置用于排队，派发仍要求节点在线且有可用账号和容量。

## 测试

```bash
uv run --frozen --group test python -m pytest -q
```

完整 SDK 和 S3 集成验证还可运行以下命令。测试使用隔离数据库、模拟 Worker 上游和 Moto 的 S3 服务。

```bash
uv run --frozen --group test --extra s3 --with volcengine-ark-runtime --with 'moto[s3]' python -m pytest -q
```

Vue 的许可证随附在 `static/Vue-LICENSE.txt`。
