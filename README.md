# Mod Studio — Minecraft AI 模组开发平台

最终用户只用浏览器（电脑或安卓手机）：创建项目 → AI（Claude Code）编写代码并生成纹理/GUI → 平台用固定命令真实构建并校验 JAR →
由 Claude 调用预装的游戏测试 MCP 启动游戏检查本次 JAR → 下载 JAR；之后可以随时回到项目继续开发、上传 `latest.log`/崩溃报告让 AI 修复。

> * 1.20.1 Forge、1.21.1 NeoForge、1.20.1 Fabric 三个首批 profile，以及 2026-11-04 加入的 **1.7.10 Forge**（GTNH RetroFuturaGradle 模板，Java 8），已在沙箱中**真实构建通过**并通过 JAR 结构/元数据/资源校验；另有实验性的 **Fabric 1.21.1**（可选择，界面标为“未验证/实验性”）。
> * 预装两个系统 MCP：`@mcdxai/minecraft-dev-mcp@1.3.0`（反编译、映射、Mixin/AT 校验、JAR 分析；**没有**游戏测试工具），以及
>   按管理员决定（2026-10-30）加入的 `minecraft-mod-mcp@0.4.20`（启动/管理 Minecraft 客户端与服务端，截图、界面、输入、命令等 46 个工具），
>   由后者负责游戏测试。游戏测试的结论只来自 MCP 的真实返回和它所启动游戏的日志，详见下文“游戏测试”。
> * 当前部署已接入真实模型供应商（管理员在 `.env` 填写地址、密钥和模型），并已用真实 Claude Code 完成任务、构建与游戏测试；
>   新部署仍需管理员用自己的凭据运行“供应商兼容性检查”。自动化测试和浏览器端到端测试使用 `tests/fake_anthropic.py` 的假模型接口，
>   只验证控制流程，不代表任何真实供应商通过验证。

文档：[ARCHITECTURE.md](ARCHITECTURE.md)（架构、隔离与威胁模型）· [COMPATIBILITY.md](COMPATIBILITY.md)（版本/Loader/Java/MCP/CLI）

> 本仓库包含源代码和可复现的自动化测试；作者本机的验证记录、运行记录、论文材料与开发提示词不随仓库发布。

## 快速开始：配置与启动

下面是在一台新电脑上从压缩包部署的完整步骤（Windows 原生方式，作者的机器就是这样运行的；Linux 见本节末尾）。

### 1. 准备

- Windows 10/11，已安装 **Docker Desktop**（WSL2 后端）并能正常运行 `docker info`；
- **Python ≥ 3.10**，`python` 在 PATH 里（只用来运行调度器，不需要安装任何包）；
- 磁盘至少约 30 GB 空闲（沙箱镜像约 3.3 GB，每个项目还有自己的 Gradle/Minecraft 缓存）；
- 能访问 Docker Hub、npm、GitHub、Maven 仓库与 Mojang 下载服务器（构建镜像和首次构建模组时要下载）；
- 一个 Anthropic 兼容的模型接口（官方 API 或中转站）：地址、密钥和模型名。

### 2. 取得代码

把仓库克隆或把发布压缩包解压到一个固定位置，例如 `C:\modstudio`，以下命令都在这个目录里执行（PowerShell）：

```powershell
cd C:\modstudio
```

### 3. 配置 `.env`

```powershell
copy .env.example .env
python -c "import secrets; print(secrets.token_urlsafe(48))"   # 运行两次，得到两个随机值
mkdir C:\Users\<你的用户名>\modstudio-data                      # 数据目录：数据库、项目源码、构建产物都在这里
notepad .env
```

在 `.env` 里填写（其余项保持默认即可）：

| 变量 | 填什么 |
| --- | --- |
| `MODSTUDIO_SECRET_KEY` | 第一个随机值（网页会话签名用） |
| `MODSTUDIO_SUPERVISOR_TOKEN` | 第二个随机值（调度器访问网页内部接口用） |
| `MODSTUDIO_HOST_DATA_DIR` | 数据目录，**用正斜杠**，如 `C:/Users/<你的用户名>/modstudio-data` |
| `MODSTUDIO_AGENT_UID` / `MODSTUDIO_AGENT_GID` | Windows 上都填 `1000` |
| `MODSTUDIO_CACHE_VOLUMES` | `1`（推荐，Docker 命名卷里快得多）或 `0`；也接受 `true`/`yes`/`on`。详见下文“项目缓存放在哪里” |
| `ANTHROPIC_BASE_URL` | 模型接口地址（中转站地址），**不要**带 `/v1` |
| `ANTHROPIC_AUTH_TOKEN` **或** `ANTHROPIC_API_KEY` | 密钥，**只填其中一个**：多数中转站用 `ANTHROPIC_AUTH_TOKEN`（发 `Authorization: Bearer`），Anthropic 风格的 Key 用 `ANTHROPIC_API_KEY`（发 `X-Api-Key`） |
| `ANTHROPIC_MODEL` | 模型名，如 `claude-opus-5-5`（以你的接口支持的为准） |
| `MODSTUDIO_PORT`（可选） | 网页端口，默认 `8000` |
| `MODSTUDIO_PRICE_*`（可选） | 计费单价（美元/百万 token），见下文“计费” |

`.env` 里是密钥，不要提交到 Git、不要发给别人。

#### 项目缓存放在哪里（`MODSTUDIO_CACHE_VOLUMES`）

每个项目第一次构建时要下载 Gradle 依赖和 Minecraft，这些文件放在该项目的缓存里，之后复用。有两种放法：

| 值 | 行为 |
| --- | --- |
| `0`（`.env.example` 与代码的默认值） | **绑定挂载**：缓存放在数据目录里，在资源管理器里可见、可直接备份：`<数据目录>/projects/<项目ID>/gradle/`（Gradle）和 `<数据目录>/projects/<项目ID>/mcp-cache/`（MCP 下载的 Minecraft 等）。 |
| `1`（推荐） | **Docker 命名卷**：每个项目两个卷 `ms-gradle-<项目ID>`、`ms-mcp-<项目ID>`，分别挂到容器的 `/cache/gradle`、`/cache/mcp`。在 Docker Desktop（Windows/macOS）上比绑定挂载快得多，因为大量小文件不再经过绑定挂载层。 |

判定在 `supervisor/runner_supervisor.py`：去掉首尾空格并转小写后，值属于 `1`、`true`、`yes`、`on` 才算开启；
其他任何值（`0`、`false`、`no`、`off`、空值、`2`、`enabled`、拼错的词）都按关闭处理，不报错。因此 `MODSTUDIO_CACHE_VOLUMES=TRUE`
也有效，但**建议统一写 `1`**：`scripts/prewarm_gradle_cache.sh` 只认字面量 `1`，写 `true` 时它会把预热种子写到绑定挂载目录，
而不是 Docker 卷（supervisor 两种位置都能找到种子，只是与预期不一致）。

- **生效时间**：supervisor 每次启动新任务容器前重新读取 `.env`，所以改完不需要重启，从下一个任务开始生效；已经存在的缓存不会自动搬迁。
- **一项目一缓存**：卷和目录都按项目 ID 隔离，项目之间不共享可写缓存（种子是只读复制一份）。卷带标签 `modstudio.project=<项目ID>`。
- **预热**：`scripts/prewarm_gradle_cache.sh` 按当前值把每个 profile 的 Gradle 种子放到 `ms-gradle-seed-<profile>` 卷（`1`）或
  `<数据目录>/shared/gradle-seed/<profile>/`（其他值）；每个项目缓存**第一次创建时**复制一份种子。预热只构建固定模板，不经过 Agent。
- **切换**：从 `0` 改成 `1`，新任务会新建空卷并重新下载（有种子则复制种子）；原来的 `gradle/`、`mcp-cache/` 目录仍在磁盘上，可手动删除。
  从 `1` 改回 `0` 同理，旧卷不会自动删除。
- **清理**：这些卷不是 Compose 文件里声明的，`docker compose down` / `down -v` 不会删除它们；`docker volume prune` 会删除所有未使用的卷
  （包括它们，谨慎使用）。项目没有运行中的任务时，可以只删该项目的两个卷：
  `docker volume rm ms-gradle-<项目ID> ms-mcp-<项目ID>`。删除只影响缓存，源码、会话和已发布的 JAR 不受影响，下次构建会重新下载。
  查看：`docker volume ls --filter label=modstudio.project`；占用：`docker system df -v`。
- **建议**：Windows 原生调度器、或 Docker Desktop + WSL2 后端 → `1`；Linux 宿主两种都行（`0` 便于直接查看和备份缓存）。

### 4. 构建镜像（首次约 10–20 分钟）

```powershell
docker compose build web devenv
```

它会下载并校验固定版本的 Claude Code、两个 MCP、JDK、模组模板和桥接模组；任何一项校验失败构建都会停下并报错。

### 5. 启动

```powershell
powershell -ExecutionPolicy Bypass -File scripts\start.ps1
```

脚本会：Docker Desktop 没运行就先启动它 → 启动网页容器并等它就绪 → 启动调度器（`run\supervisor.log`，关掉窗口也不会停）。
启动时会问数据库放在哪里：直接回车 = Windows 数据文件夹（默认）；也可以带参数 `-Db folder` 或 `-Db volume`（见下文“数据库位置”）。

### 6. 创建管理员账号（只需一次）

```powershell
docker compose exec web python -m modstudio.cli create-user admin --admin    # 按提示输入两次密码；没有默认密码
```

### 7. 打开网页并检查模型接口

浏览器打开 <http://127.0.0.1:8000/>，用 admin 登录。进入“管理”页：
- “调度器”面板应显示“在线”（离线说明调度器没启动，见下方常见问题）；
- 点“执行供应商兼容性检查”确认模型接口可用（**会调用一次付费模型**）。四项（消息、流式、工具调用、辅助模型）都通过才算可用。

之后在“管理”页底部的表单里为其他人创建普通账号；用户登录后点“新建”即可开始做模组（见下文“最终用户使用流程”）。

### 日常命令

```powershell
powershell -ExecutionPolicy Bypass -File scripts\start.ps1 -Db folder    # 启动（已在运行的部分不会重复启动）
powershell -ExecutionPolicy Bypass -File scripts\stop.ps1                # 停止网页和调度器（正在运行的任务下次启动时重新接管）
docker compose build web devenv                                          # 更新代码或配置后重建镜像，再运行一次 start.ps1
docker compose logs -f web                                               # 网页日志；调度器日志在 run\supervisor.log
```

修改 `.env` 后重新运行 `start.ps1`（或 `docker compose up -d web`）才会生效；`docker compose restart` **不会**重新读取 `.env`。

### 常见问题

| 现象 | 原因与处理 |
| --- | --- |
| 网页打得开，但任务一直“排队中” | 调度器没在运行：看 `run\supervisor.log` / `run\supervisor.err.log`，再运行一次 `start.ps1` |
| `start.ps1` 报 Docker 未就绪 | 手动打开 Docker Desktop，等它显示运行中后再试 |
| 端口被占用 | 改 `.env` 的 `MODSTUDIO_PORT`，同时把 `MODSTUDIO_INTERNAL_URL` 改成同一端口 |
| 供应商检查失败 | 核对 `ANTHROPIC_BASE_URL`（不带 `/v1`）、密钥只填了一个、模型名是否被接口支持 |
| 第一次构建模组很慢 | 正常：首次要下载 Gradle 依赖和 Minecraft（Forge 1.20.1 约 10 分钟，Forge 1.7.10 10–25 分钟），之后约 1 分钟 |
| 想让手机访问 | 把 `MODSTUDIO_BIND` 改成局域网地址，并在前面加 HTTPS 反向代理（见下文“首次部署”） |

### Linux

```bash
scripts/init_env.sh          # 生成 .env（随机密钥、数据目录 ~/modstudio-data、当前 uid/gid）
nano .env                    # 填写 ANTHROPIC_BASE_URL、ANTHROPIC_AUTH_TOKEN 或 ANTHROPIC_API_KEY（只填一个）、ANTHROPIC_MODEL
scripts/build_images.sh      # 构建镜像
scripts/start.sh             # 启动网页 + 调度器（停止：scripts/stop.sh）
docker compose exec web python -m modstudio.cli create-user admin --admin
```

更详细的说明（WSL2、反向代理、配置生效方式、运维命令）见下面各节。

## 组成

| 组件 | 运行位置 | 作用 |
| --- | --- | --- |
| `app.py`（FastAPI + SQLite + 原生前端） | Compose 中的 `web` 容器（非 root、只读根文件系统、无 Docker Socket） | 认证、项目权限、任务队列、事件/SSE、上传、构建复核与发布、下载 |
| `supervisor/runner_supervisor.py` | **宿主机**（Linux，或 Windows 上启用 Docker Desktop 集成的 WSL2） | 轮询 web 内部接口，用 docker CLI 为每个任务创建/监视/销毁一个开发容器 |
| 开发容器镜像 `modstudio-devenv` | 每个任务一个，结束即删除 | Claude Code 2.1.312、minecraft-dev 与 minecraft-mod 两个 MCP、JDK 8/17/21/25、Xvfb+evilwm+Mesa、`mcart`/`mcres` 美术与资源工具、`runner` |

**单独执行 `docker compose up` 不够**：它只启动 web；没有 supervisor 就没有任务会被执行。用 `scripts/start.sh` 同时启动两者。

## 首次部署（管理员）

前提：Docker（Linux）或 Docker Desktop（Windows，后端为 WSL2）；宿主机 Python ≥ 3.10、`curl`、`bash`。最终用户不需要安装任何东西。

### Linux

```bash
git clone https://github.com/mnmododo715923716/modstudio.git ~/modstudio && cd ~/modstudio
scripts/init_env.sh          # 生成 .env（随机密钥/调度器令牌、数据目录 ~/modstudio-data、当前 uid/gid）
nano .env                    # 填写模型供应商（见下节）
scripts/build_images.sh      # 构建 web 与开发镜像（会真实安装/注册/握手 MCP，校验 npm 完整性；约 5–10 分钟）
scripts/prewarm_gradle_cache.sh   # 可选但推荐：可信预热每个 profile 的 Gradle 缓存种子（只构建固定模板，无 Agent）
scripts/start.sh             # 启动 web + supervisor
docker compose exec web python -m modstudio.cli create-user admin --admin   # 交互输入密码（无默认密码）
```

浏览器打开 `http://127.0.0.1:8000/`。要让手机访问：把 `.env` 的 `MODSTUDIO_BIND` 改成局域网地址或 `0.0.0.0`，
**并在前面加 HTTPS 反向代理**（设置 `MODSTUDIO_COOKIE_SECURE=1`，并在代理上屏蔽外部访问 `/internal/`，supervisor 直接走 `127.0.0.1`）。

### Windows（推荐 WSL2）

1. Docker Desktop → Settings → Resources → **WSL Integration**：为你的发行版（如 Debian/Ubuntu）打开集成，使 WSL 内能运行 `docker`。
2. 在 **WSL2 的 Linux 文件系统**里克隆仓库并放数据（如 `/home/you/modstudio`、`/home/you/modstudio-data`）。不要用 `/mnt/c/...`：
   Windows 盘的权限、换行和性能都会出问题（`init_env.sh` 会警告）。脚本都是 LF 换行（`.gitattributes` 强制）。
3. 在 WSL 终端里执行与 Linux 完全相同的步骤。数据实际位于 WSL 发行版的虚拟磁盘中，可在资源管理器 `\\wsl.localhost\<发行版>\home\you\modstudio-data` 查看。
4. 在 `.env` 设置 `MODSTUDIO_CACHE_VOLUMES=1`：每个项目的 Gradle/MCP 缓存放进各自的 Docker 命名卷（`ms-gradle-<pid>`、
   `ms-mcp-<pid>`，仍是一项目一卷、不共享），避免大量小文件经过绑定挂载（实测在 Windows 盘绑定挂载上 Forge 首次构建明显变慢）。
   取值、切换与清理见上文“项目缓存放在哪里”。
5. supervisor 需要随 WSL 常驻：WSL 启用 systemd（`/etc/wsl.conf` 中 `[boot] systemd=true`）后使用 `deploy/modstudio-supervisor.service`，
   或每次登录运行 `scripts/start.sh`。

**Windows 原生（调度器用 Windows 的 Python，本机即是这样运行）**：在仓库目录执行
```
powershell -ExecutionPolicy Bypass -File scripts\start.ps1   # Docker Desktop 未运行时先启动它，再启动网页和调度器；已运行的部分不重复启动
powershell -ExecutionPolicy Bypass -File scripts\stop.ps1    # 停止调度器和网页（运行中的任务容器继续，重启后被重新接管）
```
调度器通过 WMI 创建，不依附于执行脚本的窗口，关闭窗口不会停止它；日志在 `run\supervisor.log`。

**数据库位置（每次启动时选）**：`start.ps1` 会问数据库放在哪里，直接回车 = Windows 数据文件夹（默认）；也可以直接带参数：
```
powershell -ExecutionPolicy Bypass -File scripts\start.ps1 -Db folder   # 默认：<数据目录>\db\modstudio.sqlite，在 Windows 里可见
powershell -ExecutionPolicy Bypass -File scripts\start.ps1 -Db volume   # Docker 卷 /db：Docker Desktop 上比 Windows 文件夹快约 300 倍（作者本机实测）
```
- 数据库在 Docker 卷里时，每 **4 次微调或 1 次大调** 后自动复制一份到 `<数据目录>\db\volume-backups\`（保留最近
  `MODSTUDIO_DB_BACKUP_KEEP` 份，默认 10）。**大调** = 新建项目任务，或本轮源码改动 ≥10 个文件 / ≥300 行（任务前后两次提交的
  Git 差异）；其余任务（开发、修复）为微调。移入卷时也会先备份一份。管理页“Web”面板显示当前位置、最近备份和待备份任务数。
- 两个方向切换都会把**最新**的数据库带过去：`<数据目录>\db\location.json` 记着哪份是当前的；被替换的旧文件改名为
  `*.moved-*` / `*.replaced-*` 保留（每种最近 3 份）。
- 如果卷被删掉（`docker compose down -v`、重置 Docker Desktop），下次以 volume 启动会从最新备份恢复（备份之后的改动会丢失）。
- 不用 start.ps1 时：shell 里设 `MODSTUDIO_DB_DIR=/db` 再 `docker compose up -d web` = 卷；不设 = 文件夹。Git Bash 会把 `/db` 改写成 Windows 路径，需加 `MSYS2_ENV_CONV_EXCL=MODSTUDIO_DB_DIR`。

> 作者的验证机器上 Debian WSL 尚未开启 Docker 集成，因此端到端测试是 supervisor 运行在 Windows 原生 Python、数据放在 Windows 盘上完成的
> （同一份代码与 docker CLI 调用）；WSL2 路径的部署步骤未在本机实测。

## 模型供应商（必须由管理员填写）

`.env` 中 **只填一个** 凭据：

| 变量 | 发送的请求头 | 适用 |
| --- | --- | --- |
| `ANTHROPIC_AUTH_TOKEN` | `Authorization: Bearer <值>` | 多数第三方 Anthropic 兼容网关 |
| `ANTHROPIC_API_KEY` | `X-Api-Key: <值>` | Anthropic 风格的 Key |

两者同时填写时平台报配置错误（两种认证头含义不同，平台不猜）；若确有需要，用 `MODSTUDIO_PROVIDER_AUTH=auth_token|api_key` 明确选择，
另一个不会传进任务容器。另需 `ANTHROPIC_BASE_URL`（不含 `/v1`）与 `ANTHROPIC_MODEL`。平台会把 `ANTHROPIC_DEFAULT_HAIKU/SONNET/OPUS_MODEL`
与 `CLAUDE_CODE_SUBAGENT_MODEL` 默认设为同一个模型，避免 CLI 后台请求供应商没有的模型；对非 anthropic.com 地址默认
`CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS=1`。实测：即便如此，Claude Code 2.1.312 仍会发送
`anthropic-beta: claude-code-20250219,interleaved-thinking-2025-05-14,effort-2025-11-24`，供应商必须接受或忽略该请求头。

填好后在网页“管理 → 执行供应商兼容性检查”（**会调用付费模型**；普通健康检查从不调用模型）。它分别验证 `/v1/messages`、
流式 SSE 事件序列、`tool_use`→`tool_result` 往返、辅助模型，以及（可选）图像输入。只有前四项全部通过才视为 Claude Code 兼容。

**密钥可见性**（2026-11-07 起）：供应商密钥**不进入任务容器**。Claude 在沙箱内拥有任意 Shell 权限，所以任务容器只拿到
凭据代理的地址（`http://modstudio-llmproxy:8080/anthropic`）和一个**本任务专用的令牌**：用 `MODSTUDIO_PROXY_KEY` 签名，到任务截止时间
（加 10 分钟）失效，只有平台内部任务网络上的代理认它。代理（Compose 服务 `llmproxy`）持有真实密钥，只转发模型接口路径
（`/v1/...`，图像接口为 `/v1/images/...`），端口不对外开放，也只拿到它需要的几个环境变量。代理没有就绪时调度器不领取任务，
绝不退回到把真实密钥交给容器。`MODSTUDIO_PROXY_KEY` 由 `start.ps1` / `start.sh` / `init_env.sh` 自动生成；
设置 `MODSTUDIO_PROVIDER_PROXY=0` 可恢复旧行为（不推荐）。仍然建议使用可单独吊销、有额度上限的供应商 Key：
任务在运行期间仍能通过代理消耗额度。密钥同样不进入镜像、构建参数、数据库、Git、源码导出、网页、日志或错误返回。

### 修改配置后如何生效

| 改动 | 操作 |
| --- | --- |
| 模型/Key/Base URL/限额等 `.env` 值 | `docker compose up -d web`（重建 web 容器；**`docker compose restart` 不会重新读取 `.env`**）。supervisor 每次启动新任务容器前都会重新读取 `.env`，无需重启；已在运行的任务保持旧值 |
| `MODSTUDIO_SUPERVISOR_TOKEN`、`MODSTUDIO_INTERNAL_URL`、`MODSTUDIO_HOST_DATA_DIR` | 重建 web（同上）并 `scripts/supervisor.sh restart` |
| `config/mcp.json`、`config/skills.lock.json`、`config/toolchain.json`、profiles | `scripts/build_images.sh`；新任务自动使用新镜像，并由容器启动脚本幂等同步到各项目配置 |

不要为了换模型或续接项目重装环境：项目数据、会话与缓存都在数据目录中。

## supervisor 的启动、停止与故障恢复

```bash
scripts/supervisor.sh start|stop|restart|status|logs|foreground
```

* 停止 supervisor **不会**杀死正在运行的任务容器；重新启动后它按标签找到这些容器并“接管”（从数据库记录的事件游标继续转发），
  已结束的容器则补报结果并删除。
* supervisor 失联期间任务不会被重复派发（平台从不重新排队已派发的任务）。重新上线后，若某任务分配给它却已没有容器（例如宿主机重启），
  该任务被标记为 `interrupted`，源码、日志与会话保留，用户可直接再次提交继续。
* 永久丢失的调度器：管理员确认容器已不存在后，在“管理 → 最近任务”点“标记中断”。
* 宿主机重启后：`scripts/start.sh`。注意“重启后恢复项目和会话”≠“从已终止进程的指令位置继续执行”——被打断的任务以 `interrupted` 结束，
  下一次提交会用同一项目会话（`--resume`）和磁盘上的源码继续。

## 日常运维命令

```bash
scripts/stop.sh [--cancel-tasks]                    # 停止（默认不杀运行中的任务容器）
scripts/selfcheck.sh offline                        # 版本、权限设置、claude mcp list、MCP 握手、Xvfb/GLX
scripts/selfcheck.sh mcp-call list_minecraft_versions   # 一次真实 MCP 工具调用
scripts/selfcheck.sh permissions                    # 全自动放行端到端检查（会调用 .env 中的模型！）
scripts/selfcheck.sh build forge-1.20.1             # 在一次性容器中初始化并真实构建模板
scripts/mcp_check.sh [tool]                         # MCP 注册/握手/工具清单
scripts/backup.sh                                   # 在线备份到 ./backups（数据库一致性快照 + 项目/会话/产物）
scripts/restore.sh <archive> <新的空目录>            # 恢复到空目录，再把 .env 指向它
docker compose exec web python -m modstudio.cli disk-report     # 各项目磁盘占用与配额
docker compose exec web python -m modstudio.cli prune --task-days 30   # 清理旧任务的临时输出（已发布产物保留）
docker compose exec web python -m modstudio.cli set-password <用户> # 重置密码
docker compose exec web python -m modstudio.cli delete-project <项目ID> [--purge]   # 隐藏项目；--purge 只删除该项目自己的目录
docker compose logs -f web ; scripts/supervisor.sh logs
docker ps --filter label=modstudio.task              # 正在运行的任务容器
```

升级镜像：`git pull && scripts/build_images.sh && docker compose up -d web`。旧任务容器使用旧镜像跑完；数据库迁移在 web 启动时自动执行。

## 游戏测试

构建与校验通过后，平台进入测试阶段，只做环境准备：
- 游戏数据目录 `~/.minecraft` 指向本项目自己的缓存；
- 预置游戏内桥接模组：v0.4.20 release 加平台补丁 modstudio.1（修复截图、命令、游戏模式等，见下文和 `vendor/README.md`），
  按 sha256 固定，不让 MCP 运行时去下载最新 release；
- 把本次 JAR 放进 `~/.minecraft/mods`，并清掉其中的旧 JAR；
- 把 Xvfb 的 `DISPLAY`/`XAUTHORITY` 传给 Claude 和 MCP。

之后由 Claude 直接调用 `minecraft-mod` 的工具启动并检查游戏。判定规则写在 `config/mcp.json → game_test_pass_rule`，只看真实结果：
1. 游戏由 `launch_minecraft`/`serve` 启动成功，并且 `get_minecraft_status` 返回 `connected: true`；
2. 至少一种观察手段成功：界面查询、玩家/世界信息或截图（纯色的空白截图不算）；
3. 该游戏的日志里出现本模组的 Mod ID；
4. 出现加载错误界面、`ModLoadingException` 或新的崩溃报告，判为**失败**，交给 Agent 在修复预算内修复后重新构建、复测；
5. 显示或 GLFW 初始化失败、桥接模组一直没连上这类问题，判为**测试环境错误**，不消耗修复轮数，构建保留为“候选·未完成测试”。

只有测试通过的构建才会成为“最新已验证版本”。游戏日志、崩溃报告和 MCP 返回会作为证据归档在“游戏测试”页。
首次测试某个版本时，MCP 会下载 Minecraft 和 Loader（实测 1.20.1 Forge 约 4 分钟），之后复用本项目缓存。

## 压力测试

`tests/load/stress.js`（k6）。**只对测试实例运行**：它会创建项目，并以调度器身份投递假事件。需要：
- 测试账号 `load01..load50`（`cli create-user --password-stdin`）；
- 该实例的 `MODSTUDIO_SUPERVISOR_TOKEN`；
- 停止该实例的调度器。

```
k6 run -e BASE=http://127.0.0.1:8765 -e USERS=50 -e PASSWORD=... -e SUP_TOKEN=... -e OUT=summary.json tests/load/stress.js
python tests/load/compare.py 之前=old.json 之后=summary.json      # 生成对比表
```
压测数字只代表作者本机的软硬件与网络条件，不作为容量承诺。Docker Desktop（Windows/macOS）上数据库放在 Docker 卷里比放在绑定挂载的
数据目录快约 300 倍：启动时选 `-Db volume`（见“首次部署 / Windows 原生”）。

## 计费

每次 Claude Code 运行（开发、修复、游戏测试）结束时，平台记录它的 token 用量并按单价算出费用。
- **在哪看**：
  - “我的项目”页顶部显示总费用，每个项目卡片显示该项目费用；
  - “项目信息”页列出该项目各任务的费用；
  - 任务结束消息里写“本轮费用”；
  - 管理页列出所有用户、所有项目（含已删除）的费用与总额；
  - “一句话生成需求”的费用不属于任何项目，计入总额，并单独显示为“需求草稿”。
- **用量来源**：Claude Code 自己的统计（stream-json `result` 事件里本次运行的用量）。运行被超时或取消时没有该事件，改从会话记录里
  按 API 消息逐条统计。不用 Claude Code 报告的 `total_cost_usd`：那是按 Anthropic 官方价格表估算的。
- **单价**：在 `.env` 中设置，单位为美元/百万 token：
  - `MODSTUDIO_PRICE_INPUT_PER_MTOK=4.8`
  - `MODSTUDIO_PRICE_OUTPUT_PER_MTOK=24`
  - 缓存写入 $6、缓存读取 $0.24（不设置时分别按输入价的 125% 和 5% 计）；可用 `MODSTUDIO_PRICE_CACHE_WRITE/READ_PER_MTOK` 单独设置。
    Claude Code 每次调用都会重发上下文，输入里绝大部分是缓存读取，所以这两个价格对总额影响很大。
- **改价**：每条记录保存当时的单价，修改单价只影响之后的记录。若是更正错误单价，可用
  `docker compose exec web python -m modstudio.cli reprice-usage --dry-run`（预览）/ 去掉 `--dry-run`，按当前单价重算全部记录。
- **补录历史**：启用计费之前的任务可从已保存的会话记录补录（只补没有记录的任务，可重复执行）：
  `docker compose exec web python -m modstudio.cli backfill-usage --dry-run`（预览），去掉 `--dry-run` 写入。

## 接入其他提供游戏测试能力的 MCP

1. 把你的 MCP 构建打包：在其源码目录 `npm pack`，把 `.tgz` 放到 `vendor/mcp/`。
2. 编辑 `config/mcp.json`：`tarball: "vendor/mcp/<文件>.tgz"`，并在 `game_test_tools` 中列出它的游戏测试工具名（以 `tools/list` 为准）；
   如需机器判定，填写 `game_test_pass_regex`/`game_test_fail_regex`（MCP 返回 JSON 且带 `passed`/`success`/`status` 字段时可不填）。
3. `scripts/build_images.sh`：镜像构建会以运行 Claude 的用户 `claude mcp add --scope user` 注册、`claude mcp list` 检查、并做真实
   initialize/tools/list 握手；配置的工具不在 `tools/list` 里时，平台报告“MCP 版本/安装源不匹配”，不会自行编写测试系统。
4. `scripts/mcp_check.sh <工具名>` 做一次真实调用；之后任务会在构建通过后让 Claude 直接调用这些工具测试本次 JAR，平台只记录真实返回。

MCP 运行在 JDK 21（`JAVA_HOME=/opt/jdk/21`，与构建/游戏 Java 独立），缓存在每个项目自己的 `mcp-cache/`。

## Skills

默认清单为空（没有经过核实的来源）。管理员：

```bash
python3 scripts/skills.py list
python3 scripts/skills.py add-github <名称> --repo OWNER/REPO --ref <40 位 commit> --path skills/<名称> [--scope global|project]
python3 scripts/skills.py remove <名称>
scripts/build_images.sh
```

镜像构建用固定版本 `skills@1.7.4`、`--copy` 模式安装（不留指向镜像外的符号链接）；任务容器启动时只同步平台管理的 Skills，
不动会话、用户数据和项目设置。普通网页用户不能修改系统 MCP 或 Skills。

## 最终用户使用流程

1. **创建项目**：“新建”→ 选择版本组合（标注“已验证构建/已验证加载/未验证”，不可用组合禁用）→ 填模组名、Mod ID 和需求 → 提交后立即返回，
   对话页实时显示阶段、AI 回复、构建结果（关闭网页任务照常运行）。
   **一句话生成需求（可选）**：在“一句话生成需求”框里写一句话（如“做一台把矿石加工成两倍粉末的机器”），点“生成详细需求”。
   平台用同一个模型供应商和模型（一次普通的 Messages API 调用，不启动 Claude Code）按选定版本扩写成详细需求：概述、功能清单、方块与物品、
   合成与获取、界面、数值与平衡、美术风格、验收标准、不在本次范围，并建议模组名、Mod ID 和简介，列出它替你做的假设和建议你确认的问题。
   结果只填进表单，不创建任何东西；你审核、修改后点“创建并开始开发”才交给 Claude Code。表单里已有需求时，重新生成会先询问是否替换。
   每次生成通常需要 30 秒到 2 分钟，费用计入你的用量（“需求草稿”），每人每小时最多 20 次。
2. **下载**：“构建与下载”页显示每个构建的状态（已验证 / 候选·未完成测试 / 测试失败）、SHA-256、目标版本、所需前置（如 Fabric API）与安装位置。
3. **再次进入**：数天后打开同一项目，聊天、源码版本（每个任务的起止提交）、构建历史都在；继续提交需求会恢复同一个 Claude 会话。
4. **日志修复**：在对话页上传 `latest.log`/`debug.log`/崩溃报告，勾选后选择“根据日志修复”提交；会生成新构建，旧 JAR 仍可下载。
5. **素材预览**：“素材预览”页以像素化方式显示项目纹理（含 GUI），需要改色/改样式直接在对话里描述。
6. **源码导出**：“项目信息”页可导出源码 ZIP（可含 Git 历史）。
   **Claude 思考强度**：新建项目时选择，之后可在“项目信息”页随时修改：低 / 中 / 高 / 很高 / 最高（对应 `claude --effort`
   的 low / medium / high / xhigh / max），默认“最高”。越高越仔细，但越慢、费用越高；修改从下一个任务开始生效，
   每次 Claude 运行用的强度记录在技术日志的“Claude 开始”事件里。
7. **需要你决定**：遇到必须由你选择、且没有合理默认的方向（例如两种互斥的玩法），AI 会先做完能做的部分，然后停下。
   本轮不构建、不测试，任务状态为“需要你决定”，对话里出现一张卡片：问题、2–6 个选项（可能标出“推荐”）和“其他想法”输入框。
   点一个选项或写下想法，就会作为下一轮需求提交，接着同一个 Claude 会话继续开发。之后再回复，卡片会显示“已回答”。

## 开发与测试

```bash
# Linux / macOS
python -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q          # 179 个单元/接口/编排测试，全部通过

# Windows PowerShell
python -m venv .venv
.venv\Scripts\pip install -r requirements-dev.txt
.venv\Scripts\python -m pytest -q     # 172 通过、7 跳过；7 个是仅 POSIX 的符号链接/进程组测试，在 Linux 容器里一并通过

python tests/e2e/run_e2e.py --env-file <测试 env> --admin-password-file <pw> --out report.json   # 需运行中的部署 + 测试模式假模型
```

当前测试数量：179 个（Windows 上 172 通过、7 跳过；Linux 容器中 179 个全部通过）。

Gradle 缓存种子（`scripts/prewarm_gradle_cache.sh`）：在一次性沙箱中只构建固定模板，把得到的 Gradle home 保存为
`ms-gradle-seed-<profile>` 卷（缓存卷模式）或 `数据目录/shared/gradle-seed/<profile>/`。项目缓存**第一次创建时**由 supervisor
复制一份种子进去——每个项目仍有自己独立的可写缓存。作用：首次构建从约 10 分钟（Forge 冷启动）降到 1–2 分钟，并且不再依赖
构建时的大量外网下载（实测本机代理会间歇性中断 Java 的 TLS 握手）。更新镜像或 profile 后重新执行。

可选的只读预热依赖缓存：把可信构建得到的 `caches/modules-2` 放到 `数据目录/shared/gradle-ro/`，并在 profile 的 `gradle.ro_dep_cache`
设为 `true` 时由平台最终构建使用（`GRADLE_RO_DEP_CACHE`）。实测 Fabric Loom 1.19.3 会向缓存目录写 `*.loom-target.att` 而失败，
因此三个首批 profile 默认均不启用；Forge/NeoForge 启用后的效果未验证。

`tests/fake_anthropic.py` 是**测试模式**的脚本化假模型接口：只用于验证控制流程（真实 CLI 的权限、工具执行、会话恢复、修复循环、取消），
不代表任何真实模型或供应商通过验证。

## 已知限制（摘要，完整见 ARCHITECTURE.md）

* 游戏测试依赖第三方 `minecraft-mod-mcp`（v0.4.20）。它的游戏内桥接模组在本沙箱有几处上游缺陷：
  截图全黑或为 null、`execute_command` 不可用、gamemode 恒为 survival、按钮无文字、Fabric 上找不到游戏实例。
  平台用补丁 modstudio.1 修复了这些问题（`vendor/mcp/minecraft-mod/`，构建镜像时从固定的上游 release 生成，MCP 服务端不变），
  已在 NeoForge 1.21.1、Forge 1.20.1、Fabric 1.20.1、Fabric 1.21.1 实测。
  仍有几处上游行为未改，例如窗口固定 854×480、Forge/Fabric 上按钮列表为空。这些和替代做法列在 `config/mcp.json → agent_notes`，
  会自动告诉 Claude，详见 COMPATIBILITY.md。
* Docker Desktop（WSL2 内核）上的容器里，`CLAUDE_CODE_EVEN_MORE_DANGEROUSLY_SKIP_PERMISSIONS` 无效（官方已知：无法查询 Windows 注册表），
  对工作目录本身/其父目录/HOME 的 `rm` 仍会被拒绝；其他所有工具调用均自动放行。原生 Linux 宿主未实测。
* `AskUserQuestion` 与 MCP 中标记 `requiresUserInteraction` 的工具官方不可自动批准。实测 Claude Code 2.1.312 无人值守（`-p`）时不向模型提供
  AskUserQuestion，硬调用会得到错误结果 `No such tool available`（不是权限拒绝）。需要你选择方向时，AI 会在回复末尾写一个决定块，
  网页显示“需要你决定”卡片（见“最终用户使用流程”）。
* 该平台面向单机、受控账户；未经独立安全评估，不推荐直接开放给不可信的公众作为多租户服务。
