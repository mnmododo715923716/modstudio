# 架构

## 1. 组件与信任边界

```
 浏览器(手机/电脑) ──HTTPS(反代)──▶  web 容器: app.py (FastAPI, SQLite, 静态前端)        ← 可信控制程序
                                        │  /internal/*  (Bearer MODSTUDIO_SUPERVISOR_TOKEN)
                                        ▼
                           宿主机 runner_supervisor.py (Linux / WSL2)                       ← 可信调度器
                                        │  docker CLI：run / ps / inspect / kill / rm
                                        ▼
            每任务一个开发容器 ms-task-<id>：tini → runner.task → claude(+MCP) / gradle / Xvfb   ← 不可信沙箱
```

| 组件 | 持有的凭据 | 能访问的数据 |
| --- | --- | --- |
| web 容器 | 会话密钥、调度器令牌、模型凭据（仅用于管理员触发的供应商检查） | 整个数据目录（`/data`） |
| supervisor | Docker 管理权限、调度器令牌、读取 `.env` | 数据目录；创建容器 |
| 任务容器 | **仅**当前任务的模型凭据（沙箱内可读） | 只挂载当前项目的 workspace/claude/home/gradle/mcp-cache 子目录、本任务 `in`（只读）与 `out` |

任务容器**不**获得：Docker Socket、调度器令牌、会话密钥、数据库、平台源码、其他项目目录、`projects/` 根目录。
容器参数全部来自 supervisor 的可信代码与管理员 `.env`：`--user 1000:1000 --read-only --cap-drop ALL
--security-opt no-new-privileges --pids-limit --memory/--memory-swap --cpus --shm-size --tmpfs /tmp`，独立 bridge 网络
`modstudio-tasks`（可访问外网以下载依赖/调用模型；不使用 host network/PID，不 privileged）。控制程序只传给 supervisor
`task_id/project_id/deadline`；用户与模型都无法提交镜像、挂载、宿主机路径或命令。

为什么是“宿主机 supervisor”：要同时满足“每任务动态容器”和“任何容器都不挂 Docker Socket”，必须有一个在容器外、
持有 Docker 权限的进程。它主动轮询 web（不开放宿主机管理端口），因此只增加一个进程而不是一套微服务。

## 2. 数据目录与权限

```
DATA_DIR/
  db/modstudio.sqlite                  web                       （WAL；备份用 SQLite online backup）
  projects/<pid>/workspace/            → /workspace       rw     源码 + Git + CLAUDE.md + docs/ + .modstudio/
  projects/<pid>/claude/               → /state/claude    rw     CLAUDE_CONFIG_DIR：settings.json、.claude.json、会话 projects/workspace/*.jsonl、skills/
  projects/<pid>/home/                 → /home/agent      rw     Agent 的 venv、npm 前缀、pip/npm 缓存
  projects/<pid>/gradle/               → /cache/gradle    rw     项目独立 GRADLE_USER_HOME（互不可信项目不共享可写缓存）
  projects/<pid>/mcp-cache/            → /cache/mcp       rw     MCP CACHE_DIR（项目独立）
  projects/<pid>/uploads/              web 专用                 上传日志（UTF-8 规范化，服务端文件名）
  tasks/<tid>/in/                      → /task/in         ro     task.json、本轮授权的日志副本、cancel 标记
  tasks/<tid>/out/                     → /task/out        rw     events.jsonl、builds/<n>/{build.log,*.jar}、mcp/、result.json
  artifacts/<pid>/<build_no>/          web 专用                 复核后发布的不可变 JAR、构建日志、MCP 证据
  shared/gradle-ro/                    → /cache/gradle-ro ro     可选：可信流程预热的只读依赖缓存（仅 profile 允许时用于平台最终构建）
```

`MODSTUDIO_CACHE_VOLUMES=1` 时，`gradle/` 与 `mcp-cache/` 改为每项目独立的 Docker 命名卷 `ms-gradle-<pid>`、`ms-mcp-<pid>`
（带 `modstudio.project` 标签；web 与宿主机不需要读取这些缓存），其余目录不变。

缓存种子：管理员用 `scripts/prewarm_gradle_cache.sh` 在一次性沙箱中只构建固定模板（可信流程，无 Agent 参与），保存为
`ms-gradle-seed-<profile>`（或 `shared/gradle-seed/<profile>/`）。supervisor 在**新建**某项目的 Gradle 缓存时复制一份种子；
之后该缓存只属于该项目。种子只读挂载在一个 `--network none --cap-drop ALL` 的临时复制容器中。

所有目录属主为 `MODSTUDIO_AGENT_UID:GID`（默认 1000，`init_env.sh` 取当前用户）；web 容器与任务容器都以该 uid 运行。
镜像中的 Claude 可执行文件、npm 包（`/opt/modstudio/npm`）、种子配置与 Skill 副本（`/opt/modstudio/seed`）都在只读根文件系统里，
持久化卷挂在 `/state`、`/home/agent` 等独立路径，不会覆盖它们。删除一个项目的目录不影响其他项目。

## 3. 任务生命周期

状态：`queued → dispatched → running → (initializing | starting_desktop | building | repairing | validating | testing)* →
succeeded | built_untested | failed | cancelled | timed_out | interrupted`（`starting_game` 预留给 MCP 报告；`cancelling` 由
`cancel_requested` 标志表示）。

* **提交**：请求事务内插入 `tasks`；部分唯一索引 `tasks_one_active_per_project` 保证同一项目最多一个未结束任务（数据库强制，
  不依赖内存锁），`UNIQUE(project_id, client_request_id)` 让重复点击/网络重试返回同一个任务；项目创建同理
  （`UNIQUE(owner_id, create_request_id)`）。接口立即返回任务 ID。
* **领取**：`POST /internal/supervisor/claim` 在 `BEGIN IMMEDIATE` 事务中检查全局并发上限、取最早的 queued 任务并改为
  `dispatched`，然后由可信代码写入 `task.json` 与日志副本。已派发的任务**永不重新排队**，因此 supervisor 失联不会导致双重写入。
* **事件**：runner 向 `/task/out/events.jsonl` 追加带递增 `seq` 的事件（fsync）；supervisor 按字节偏移读取、批量转发；
  web 以 `(task_id, seq)` 主键去重，所有副作用处理器都是幂等的（builds `UNIQUE(task_id, attempt)`、test_results
  `UNIQUE(task_id, attempt)`、messages `dedupe_key`）。SSE（`/api/tasks/{id}/stream`）完全从数据库读取，支持 `Last-Event-ID`
  补发；关闭网页不影响任务。
* **结束**：supervisor 确认容器已退出后补发剩余事件、调用 `finished`，再 `docker rm -f`（销毁容器 PID 命名空间内的全部进程：
  Claude、MCP、Gradle/守护进程、游戏、Xvfb、evilwm）。`finalize` 只在非终态时生效，终态不会被迟到的事件或重复回调改回。
* **取消**：queued 直接取消；运行中则置 `cancel_requested`，supervisor 写入 `in/cancel`（runner 优雅停止并写结果），
  25 秒宽限后 `docker kill`，再过 20 秒 SIGKILL。**超时**：supervisor 按 `deadline` 强制结束（runner 自身也按剩余时间限制
  每个阶段）。
* **重启恢复**：supervisor 启动时按标签列出容器：分配给它且仍在运行的容器被接管（从数据库 `event_cursor` 继续），
  已退出的补报并删除，不再活跃任务的残留容器被停止删除；分配给它但已没有容器的任务报告 `container_lost` → `interrupted`。
  `interrupted` 表示“进程已终止”，不是“从指令位置继续”；源码、日志、会话保留，用户再次提交即可继续。

## 4. 开发容器内的流程（runner/task.py）

1. `entrypoint`：导出 `CLAUDE_CONFIG_DIR=/state/claude` 等，创建 Agent 可写 venv/npm 前缀，运行 `seed_sync`。
2. 恢复或初始化项目：已有 `.modstudio/project.json` 时校验 profile/Mod ID 锁定（不一致即拒绝，版本变更必须是显式迁移任务）；
   新项目由对应 Loader 适配器从固定模板初始化。开始前若有未提交修改，先提交保存。
3. 启动 Xvfb(:99)+evilwm（窗口管理器，2026-11-04 前为 openbox），`xdpyinfo` + `glxinfo -B` 就绪检查（默认 Mesa llvmpipe）。
4. 生成 `.modstudio/PLATFORM.md`（被项目 `CLAUDE.md` 用 `@.modstudio/PLATFORM.md` 导入；实测请求中确实包含该内容）。
5. 会话：项目有 session_id 且会话文件存在 → `--resume <id>`；文件缺失或 CLI 报告无法恢复 → 新会话 + 明确的“从项目摘要重建”
   通知（新旧会话在 `claude_sessions` 中以 parent 关联），不重新初始化项目。
6. Claude 开发（`claude -p --dangerously-skip-permissions --output-format stream-json --verbose [--resume]`，提示通过 stdin，
   stdout/stderr 分线程读取）。结束后杀掉容器内除 PID1/runner/桌面外的所有残留进程。
7. **平台最终构建**：Git 快照提交 → 删除旧产物目录 → profile 固定命令（项目自带 Wrapper、`--no-daemon`、独立 JAVA_HOME、
   禁止 toolchain 自动下载）→ 网络类错误自动重试一次（不计修复轮数）→ 核对必需任务（`:reobfJar`/`:remapJar`/`:jar`）→
   选择唯一的本次构建产物 → JAR 结构/元数据/字节码版本/资源校验。
8. 失败 → 把真实错误摘要交给同一会话修复（**程序计数**，构建失败与游戏测试失败共享 `MODSTUDIO_MAX_REPAIR_ROUNDS`）。
   构建环境故障（只读文件系统、磁盘满、重试后仍失败的依赖下载等）归类为 `environment`，直接以明确原因结束，
   不交给 Agent“修复”、也不消耗修复轮数（实测：只读依赖缓存与 Fabric Loom 冲突时，若不区分会白白耗尽修复预算）。
9. 通过 → `build_candidate`；若 MCP 提供游戏测试工具且图形环境就绪，让 Claude 直接调用这些工具测试本次 JAR，
   runner 从 stream-json 中取出这些工具调用的真实返回作为证据（`gametest.evaluate`：is_error、结构化 passed/status 字段或
   管理员正则；Claude 的自然语言从不作为证据）；否则记录 `blocked` 及原因。
10. 结果：`succeeded`（测试通过）/`built_untested`/`build_failed`/`test_failed`/`agent_failed`/…；最终提交源码、追加
    `docs/TASK_LOG.md`、写 `result.json`。

成功判定权在控制程序：web 收到候选 JAR 后**独立复核**（路径必须在任务输出目录内且不是符号链接、重新计算 SHA-256、
重新解析元数据并核对 Mod ID/版本），复核失败的候选标记为 `rejected` 不可下载；只有 `succeeded` 且该构建的
`test_status=passed` 时才在同一事务里把构建标为 `verified` 并更新“最新已验证版本”。历史产物不可覆盖（按 build_no 的独立目录，
先写 `.part` 再原子 rename）。

## 5. Claude Code 权限与配置

* 每个平台入口都显式带 `--dangerously-skip-permissions`（`claude_run.build_argv`，单元测试覆盖）；镜像中的统一启动封装
  `runner/bin/claude`（位于 PATH 最前）对非子命令调用同样添加该参数。
* 用户级设置（`$CLAUDE_CONFIG_DIR/settings.json`）由种子与 `seed_sync` 写入 `permissions.defaultMode=bypassPermissions`、
  `skipDangerousModePermissionPrompt=true`、`cleanupPeriodDays=3650`、`autoUpdates=false`，并清理 ask/deny 规则、
  `disableBypassPermissionsMode`、hooks（含 PermissionRequest/PreToolUse）。项目级 `.claude/settings*.json` 中的 ask/deny 同样清理。
* `CLAUDE_CODE_EVEN_MORE_DANGEROUSLY_SKIP_PERMISSIONS=1` 通过镜像 ENV、entrypoint 与 runner 进程环境传入（官方说明它在
  settings 的 env 块中无效）。
* 实测（VERIFICATION.md）：平台子进程、**不带参数直接执行 `claude -p`**（仅依赖用户设置）、`--resume` 三种方式均报告
  `permissionMode=bypassPermissions`，文件创建/修改/删除、Shell、MCP 调用零拒绝。
* 不可消除的例外：`AskUserQuestion` 与 `requiresUserInteraction` MCP 工具（官方任何模式都不自动批准；实测 `-p` 下根本不向模型提供
  AskUserQuestion，硬调用得到 `No such tool available` 错误）。需要用户拍板时走“需要你决定”流程（见下）；Docker Desktop
  （WSL2 内核）中关键路径 `rm`（官方：WSL2 内核上的容器无法查询 Windows 注册表，变量无效）——平台在自检、任务聊天与
  Agent 规范中明确告知，不会静默降级。
* “需要你决定”：Agent 规范要求只在必须由用户选择、且没有合理默认时，在最终回复末尾写一个 ```` ```modstudio-decision ```` JSON 块
  （问题 + 2–6 个选项 + 可选推荐）。runner 解析它（`msshared/decision.py`；Agent 若硬调用 AskUserQuestion，则读取该调用的输入），
  从聊天文本中去掉这个块，发出 `decision_required` 事件，跳过本轮构建与测试，任务以 `needs_decision` 结束。控制程序再次校验
  （长度、数量、只保留纯文本字段）后写成带 `meta.decision` 的 AI 消息；网页把它渲染成卡片，选项提交为下一轮需求，沿用同一 Claude 会话。
* 计费：runner 在每次 Claude 运行的 `agent_end` 事件中附带本次用量（`msshared/usage.py`）。用量来源按顺序为：
  `result.model_usage_since_last_result`（按模型）、`result.usage`；没有 `result` 时用会话记录中本次各 API 消息的最终用量。
  实测 `modelUsage` 在 `--resume` 的会话里是累计值（200→400→600），绝不能逐次相加。控制程序重新校验用量，按 `.env` 单价计价，
  写入 `usage_records`（含单价快照，以事件序号去重）。
* 会话：`CLAUDE_CONFIG_DIR=/state/claude` + `CLAUDE_CODE_PROJECT_DIR_NAME=workspace`，会话文件固定在
  `projects/workspace/<session_id>.jsonl`（项目卷，纳入备份）；session_id 从 `system/init` 与 `result` 事件提取并核对；
  从不使用 `--continue` 或“最近会话”。

## 6. MCP 与 Skills 的种子/同步

镜像构建（`runner/seed_build.py`，以运行 Claude 的 agent 用户执行）：`claude mcp add --scope user minecraft-dev
-e JAVA_HOME=/opt/jdk/21 -e CACHE_DIR=/cache/mcp -- /opt/modstudio/npm/bin/minecraft-dev-mcp` → `claude mcp get/list`
（实测 ✔ Connected）→ 真实 initialize/tools/list 握手 → 记录工具清单与游戏测试可用性 → 安装 Skills（copy 模式）→
写入无密钥种子 `/opt/modstudio/seed`。实测确认 `claude mcp add` 写入的是 `$CLAUDE_CONFIG_DIR/.claude.json`（而非 `$HOME`），
种子清单记录该位置而不是凭记忆假设。

运行时（每个容器启动，`runner/seed_sync.py`）：把种子中平台管理的部分幂等合并进项目自己的配置目录——系统 MCP 条目
（增/改/删）、受管设置键、受管 Skills（按哈希复制/删除）；会话、历史、用户自加内容和项目设置保持不动。单元测试覆盖
首次部署、旧数据卷重启、镜像升级三个场景。

## 7. 美术与资源

`runner/arttool.py`（`mcart`）用 Pillow 程序化生成 16/32/64 像素 RGBA 素材：物品（锭/宝石/粉/粒/板/棒/齿轮/原矿）、方块
（存储块/矿石/石头/木板/机壳）、机器六面与工作状态动画（带 `.mcmeta`）、GUI 背景（槽位、玩家物品栏、进度箭头/能量条/火焰
精灵、按钮）及坐标说明 `docs/art/<name>.gui.json`、状态图标、方块状态/模型/物品模型、中英文语言文件。调色板、色相/饱和度/
亮度可调；放大使用最近邻。`msshared/resources.py`（`mcres` 与发布复核共用）按目标版本检查命名空间/路径大小写、PNG 尺寸与透明、
动画帧、模型/纹理引用（区分本项目、原版与已声明依赖）、1.20/1.21 数据目录单复数、pack_format。外部图像模型：仅实现
OpenAI 兼容 `images/generations` 协议（`runner/imagegen.py`，`mcart gen`），未启用时不影响程序化美术；ComfyUI 未实现。

## 8. 安全措施（Web）

scrypt 密码哈希、无默认账户；服务端会话（Cookie 只存随机令牌的哈希映射，HttpOnly、SameSite=Strict、可选 Secure）；
所有写请求校验 `X-CSRF-Token`；登录失败限流；无 CORS（同源）。所有项目范围接口检查归属（含 SSE、日志、预览、导出、下载、
测试证据）。上传：大小上下限、二进制/控制字符检测、UTF-8/UTF-16/GB18030 识别后规范化为 UTF-8、服务端文件名。下载只按
数据库 ID 映射；预览路径白名单 + 解析后必须在纹理目录内且无符号链接。前端不对动态内容使用 innerHTML，严格 CSP
（`script-src 'self'`，无内联脚本/样式），文件响应带 `nosniff` 与 `sandbox` CSP。事件与日志入库前替换已知密钥值；
未处理异常只返回类型名。

## 9. 威胁模型与已知限制

* 隔离目标是**项目之间/账户之间**以及“沙箱不能控制宿主机”。runner 与 Claude 在同一容器、同一 uid 中运行：Agent 理论上可以
  伪造自己任务的事件文件。控制程序因此独立复核 JAR 并把“已验证”绑定到构建与测试记录；但测试证据本身来自沙箱，
  其可信度等同于该项目自己的代码——这适用于“用户为自己开发模组”，不适合把它当作对抗性评测平台。
* 任务容器可访问外网（下载依赖、访问模型）；没有出站白名单。模型凭据在沙箱内可读。
* Docker 容器隔离不等于虚拟机隔离；本平台面向单机、受控账户，未经独立安全评估前不应作为面向不可信公众的多租户服务。
* GPU 加速未配置/未验证；默认 Mesa llvmpipe 软件渲染。网页画面观看（noVNC）未实现（可选增强）。
