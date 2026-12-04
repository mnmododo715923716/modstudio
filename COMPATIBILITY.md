# 兼容性与锁定版本（核查日期 2026-10-29）

状态含义：**已验证构建** = 在本平台沙箱内用 profile 固定命令真实构建出运行时 JAR 并通过平台 JAR/元数据/资源校验；
**已验证加载** = 还需通过 MCP 实际在游戏中加载（本次没有可用的游戏测试 MCP，因此**没有任何组合达到“已验证加载”**）；
**未验证/实验性** = 有完整 profile 但没有构建证据。未知组合在网页中禁用、在 API 中拒绝，绝不静默换版本。

## 首批 profiles

| 项 | forge-1.20.1 | neoforge-1.21.1 | fabric-1.20.1 |
| --- | --- | --- | --- |
| 状态 | **已验证构建** | **已验证构建** | **已验证构建** |
| Minecraft / Loader | 1.20.1 / Forge 47.4.28 | 1.21.1 / NeoForge 21.1.265 | 1.20.1 / Fabric Loader 0.20.1 + Fabric API 0.92.12+1.20.1 |
| 映射 | Mojang official（ForgeGradle） | Mojang + Parchment 2024.11.17 | Mojang（`loom.officialMojangMappings()`），remap 为 intermediary |
| 模板来源 | 官方 MDK `forge-1.20.1-47.4.28-mdk.zip`（maven.minecraftforge.net） | NeoForgeMDKs/MDK-1.21.1-ModDevGradle @ `e93d7f09d4eec12c76d1d7be9bf4eaad0246e9e0` | FabricMC/fabric-example-mod 分支 1.20.1 @ `cbac69685181b0104c2d1c94c4fb69bb51c8e685` |
| 模板 SHA-256 | `3a738a75…153c8906` | `1101d5f9…6e46e13` | `c52cc753…c059cbd` |
| 模板授权 | MDK 自带 LICENSE/CREDITS | TEMPLATE_LICENSE.txt | CC0-1.0 |
| 平台固定的改动 | ForgeGradle `[6.0,6.2)` → `6.0.54` | 无（已固定 moddev 2.0.148） | Loom `1.19-SNAPSHOT` → `1.19.3` |
| Gradle Wrapper | 8.8 | 9.2.1 | 9.8.2 |
| 运行 Gradle 的 JDK | 17 | 21 | **25**（Loom 1.19.3 插件变体要求 JVM 25，实测解析错误） |
| 编译 toolchain / 字节码 | toolchain 17 / Java 17 | toolchain 21 / Java 21 | `options.release=17` / Java 17 |
| 游戏运行 Java | 17 | 21 | 17 |
| 构建任务 | `clean build`（`--no-daemon`） | `clean build --no-configuration-cache` | `clean build --no-configuration-cache` |
| 必需任务（证明是运行时 JAR） | `:reobfJar`（重混淆后原位覆盖 `build/libs/<id>-<ver>.jar`） | `:jar` | `:remapJar`（`build/libs`；开发态 JAR 在 `build/devlibs`，永不发布） |
| 产物选择 | `build/libs/*.jar` 排除 sources/javadoc/dev/slim/api/all/plain，mtime ≥ 本次构建开始，恰好一个，否则失败 | 同左 | 同左；另检查类文件不引用 Mojang 命名的 `net/minecraft/...` 类 |
| 元数据 | `META-INF/mods.toml`（gradle.properties 展开） | `META-INF/neoforge.mods.toml`（src/main/templates 展开） | `fabric.mod.json`（平台生成，`${version}` 由 processResources 展开） |
| 资源格式 | pack_format 15，数据目录复数（`recipes/`） | pack_format 34，数据目录单数（`recipe/`） | pack_format 15，复数 |
| 必要依赖（玩家需安装） | Forge 47.x | NeoForge ≥ 21.1.265 | Fabric Loader ≥ 0.20.1、Fabric API |
| 构建证据 | verification/2026-10-29/build_forge-1.20.1.json | build_neoforge-1.21.1.json | build_fabric-1.20.1.json |

只读预热依赖缓存（`GRADLE_RO_DEP_CACHE`）：实测与 Fabric Loom 1.19.3 不兼容（Loom 在缓存 JAR 旁写 `*.loom-target.att`，
报 “Read-only file system”）；三个 profile 的 `gradle.ro_dep_cache` 默认均为关闭，每个项目使用独立的可写 Gradle 缓存。

Java 选择：构建子进程各自设置 `JAVA_HOME=/opt/jdk/<n>` 与 `PATH`，并以 `org.gradle.java.installations.paths=/opt/jdk/{8,17,21,25}`、
`auto-download=false`、`auto-detect=false` 固定 toolchain 来源；从不全局切换 JAVA_HOME，并发任务互不影响。JDK：Temurin
8u504-b01、17.0.20+8、21.0.12+8、25.0.4+7（`eclipse-temurin:*-jdk-jammy` 固定标签）。

## forge-1.7.10（2026-11-04 加入）

| 项 | forge-1.7.10 |
| --- | --- |
| 状态 | **已验证构建**（`modstudio-selfcheck --build-profile`，`verification/2026-11-04/forge-1.7.10/`） |
| Minecraft / Loader | 1.7.10 / Forge 10.13.4.1614 |
| 模板来源 | GTNewHorizons/ExampleMod1.7.10 @ `bf0843f5b29153ad76866d8390916b2e5b559e05`（MIT），RetroFuturaGradle（`gtnhconvention` 2.0.33）。官方 1.7.10 MDK（ForgeGradle 1.2 + Gradle 1.12）现已无法构建 |
| 模板 SHA-256 | `33a5fb45…750e1e2b`（`ExampleMod1.7.10-bf0843f5.zip`） |
| 平台固定的改动 | 关闭 Spotless 与 Checkstyle（会让格式不符的代码构建失败）；关闭模板的 Git 版本号（`gtnh.modules.gitVersion=false`），版本取 `modVersion` |
| Gradle Wrapper / 运行 Gradle 的 JDK | 9.7.1 / 25（模板的 daemon JVM 要求） |
| 编译 / 字节码 / 游戏 Java | Java 8 toolchain（Jabel：可用新语法、不可用 Java 9+ API）/ Java 8 / Java 8 |
| 构建任务 | `cleanJar cleanReobfJar build --no-configuration-cache`：**不执行 clean**。`build/` 里是反编译后的 Minecraft，重做一次在绑定挂载上需 12–20 分钟，增量构建 36–41 秒（实测）；只删除 JAR，保证每次都写出新的运行时 JAR |
| 产物 | `build/libs/<modId>-<version>.jar`（reobfJar，SRG 名）；排除 `-dev`、`-sources` |
| 元数据 | `mcmod.info`（`${modId}`/`${modVersion}` 由 processResources 展开）+ `@Mod`（`cpw.mods.fml.common.Mod`）；平台检查两者的 modid、版本、mcversion |
| 资源格式 | 没有 JSON 模型/方块状态/数据包；纹理 `textures/blocks|items`；语言文件 `lang/en_US.lang`、`zh_CN.lang`（键=值）；`mcart` 与资源校验按此规则工作 |
| 游戏测试 | minecraft-mod-mcp 的 1.7.10 桥接模组（同样打 modstudio.1 补丁）；MCP 服务端另有补丁（见 vendor/README.md），实测见 VERIFICATION §16 |
| 必要依赖（玩家需安装） | Forge 1.7.10-10.13.4.1614，Java 8 |

## 其他组合

| profile | 状态 | 说明 |
| --- | --- | --- |
| fabric-1.21.1 | 未验证/实验性 | 模板 FabricMC/fabric-example-mod 1.21.1 @ `4c472105…`（SHA-256 `cfe3150f…`），适配器单元测试通过，未做真实构建 |
| forge-1.12.2 | 暂不可用 | 需要 ForgeGradle 2.3 / Gradle 4.x / Java 8 与 mcmod.info 适配器；minecraft-dev MCP 不声明支持 1.12.2 |
| forge-1.16.5、fabric-1.16.5 | 暂不可用 | 未固定并验证模板（Forge 1.16.5 MDK 为字面量 mods.toml，需另一种适配模式） |
| forge-1.18.2、fabric-1.18.2 | 暂不可用 | 同上 |

扩展方式：在 `profiles/` 增加 JSON（模板 URL+SHA-256、Gradle/JDK、产物规则、元数据格式），必要时增加适配器模式；用
`scripts/selfcheck.sh build <profile>` 构建验证后再把 `status` 改为 `verified_build`。

## Claude Code CLI

* 锁定 `@anthropic-ai/claude-code@2.1.312`（npm integrity `sha512-/gx8byG8…`，镜像构建时比对 lockfile）。选择理由：
  `CLAUDE_CODE_EVEN_MORE_DANGEROUSLY_SKIP_PERMISSIONS` 需要 ≥ 2.1.311（权限文档）。
* 实测：`claude mcp add --scope user <name> -e K=V -- <cmd>`（`-e` 为可变参数，名称必须在前）；用户级 MCP 写入
  `$CLAUDE_CONFIG_DIR/.claude.json`；`claude mcp list` 会实际连接并显示 `✔ Connected`；stream-json 中 `system/init` 带
  `permissionMode`，`result` 带 `permission_denials`；`--resume` 在 `-p` 模式下保持同一 session_id。
* 会话保留：默认 30 天自动清理，平台设置 `cleanupPeriodDays=3650`（`MODSTUDIO_SESSION_RETENTION_DAYS`），会话文件在项目卷中并纳入备份。
* 文档来源：code.claude.com/docs/en/{cli-reference,headless,env-vars,permission-modes,settings-reference,sessions,managed-settings,mcp}。

## MCP（两个系统 MCP）

### minecraft-dev（开发辅助）

* `@mcdxai/minecraft-dev-mcp@1.3.0`（npm integrity `sha512-jMzpO6cw…`，2026-08-06 发布；GitHub main 最新提交
  b873a57 2026-10-21 也没有游戏测试工具）。要求 Node ≥ 18（镜像 Node 22.23.4）、Java 17+（独立使用 JDK 21）。
* 实际 tools/list（21 个）：analyze_mixin、analyze_mod_jar、compare_versions、compare_versions_detailed、decompile_minecraft_version、
  decompile_mod_jar、find_mapping、get_documentation、get_minecraft_source、get_registry_data、index_minecraft_version、index_mod、
  list_minecraft_versions、remap_mod_jar、search_documentation、search_indexed、search_minecraft_code、search_mod_code、
  search_mod_indexed、validate_access_transformer、validate_access_widener。
* 版本覆盖（README）：1.14–1.21.11（Yarn/Mojmap）与 26.1+（Mojmap）；**不覆盖 1.12.2**。MCP 的版本覆盖不等于平台支持范围。
* **没有游戏启动/观察/操作/测试工具**，所以不承担游戏测试。

### minecraft-mod（游戏测试，2026-10-30 按管理员决定加入）

* `minecraft-mod-mcp@0.4.20`（github.com/langyo/minecraft-mod-mcp，MIT OR Apache-2.0；npm integrity `sha512-01w2iYkB…`），
  握手报告 serverInfo `minecraft-mod-mcp 0.2.1`，46 个工具：launch_minecraft、serve、install_version、kill_minecraft、
  get_minecraft_status、screenshot、screenshot_to_file、get_player_info、get_world_info、debug_fields、get_screen_buttons、
  enumerate_widgets、click、press_key、type_text、execute_command 等。
* 游戏内桥接模组以 GitHub release v0.4.20 的资产为基础（sha256 见 `config/mcp.json`），加平台补丁 modstudio.1，覆盖
  1.20.1 Forge/Fabric、1.21.1 NeoForge/Fabric；不使用它默认的“运行时下载最新 release”。
* Java：通过 `JDK_8/17/21/25_HOME` 指向镜像内 JDK，不在运行时下载 Java。
* 实测（2026-10-30，沙箱容器，Xvfb + Mesa llvmpipe）：1.20.1 Forge 47.4.28 安装约 234 秒；启动后约 30 秒桥接模组连接（`connected: true`），
  界面为 TitleScreen；平台构建的 JAR 被加载（`Found valid mod file … {orepro2}` 与模组自己的 `common setup complete` 日志）。
  未打补丁的 v0.4.20 在这里 `screenshot`/`screenshot_to_file` 返回 `screenshot returned null`（原因与修复见下）。
* 进入世界：`serve` 只支持 vanilla/Paper/Spigot 服务端，不能加载 Forge/NeoForge/Fabric 模组；改用 launch_minecraft →
  enter_control_mode → 标题界面 Singleplayer → Create New World。
* **平台补丁 modstudio.1**（2026-10-30 按用户要求修复；MCP 服务端 npm 包不变）：游戏内桥接模组 v0.4.20 在本沙箱里有下列上游缺陷。
  补丁只改 `packages/common` 的 5 个类，镜像构建时对固定的 release JAR 重新编译这几个类并替换，其余条目保持原样；
  补丁文件、上游源文件和产物都按 sha256 固定（`vendor/mcp/minecraft-mod/`、`config/mcp.json → game_mod_patch`）。

  | 上游缺陷 | 原因 | 补丁后（实测见 VERIFICATION.md §8） |
  | --- | --- | --- |
  | 截图：NeoForge 1.21.1 全黑 854×480（1669 字节），Forge 1.20.1 与 Fabric 返回 `screenshot returned null` | 读窗口前缓冲；Mesa 软件渲染（Xvfb + llvmpipe）不保留前缓冲，读出全零。尺寸取自 MainTarget 的默认常量。Forge 按名字读不到窗口尺寸就放弃。Fabric 找不到 Minecraft 实例 | 通过 GL 找到主渲染目标的颜色纹理并读取，画面与 X 服务器上的窗口一致 |
  | `execute_command` 恒为 `no command method found` | 调用不存在的 `ParseResults.execute()`；后续回退在 1.19+ 均失效 | 在集成服务端线程以玩家身份执行（`execute as <uuid> at @s run …`，权限 4），返回 `output`；语法错误按原命令报告 |
  | `gamemode` 恒为 `survival`，`name` 为空 | 1.20+ 玩家对象上没有返回游戏模式的方法 | 读客户端游戏模式控制器的当前模式；名字取 authlib GameProfile |
  | Forge 1.20.1 世界内 `get_player_info` 为 `name: null`、命令报 `no player` | 玩家字段按名字查找（SRG 名 `f_91074_`） | 按形状查找玩家字段（GameProfile + 坐标） |
  | `get_screen_buttons` 的 label 全为空 | 只读 String 字段（1.12 的 displayString），1.13+ 按钮文字是聊天组件 | 读取组件文字 |
  | Fabric 上除状态外的工具全部失败 | 只按 `net.minecraft.client.MinecraftClient` 查找类，正式环境是 intermediary 名 `class_310` | 增加 `class_310` 查找 |

* 仍存在的上游行为（平台未改，写在 `agent_notes` 里告诉 Claude）：
  * `screenshot` 把整张 PNG 作为 base64 文本返回（约 40 万字符），超出 Claude Code 的 MCP 输出上限；应使用 `screenshot_to_file` 再读取图片。
    平台仍会解出其中的图片做空白检测和归档。
  * 窗口固定为默认 854×480，`launch_minecraft` 的 `width`/`height` 不生效。
  * MCP 只在启动后 120 秒内自动连接桥接模组；首次安装较慢时 `get_minecraft_status` 会一直 `connected: false`，
    调用任一游戏工具后才重新发现。
  * `get_screen_buttons` 的 `id` 恒为 0；Forge 1.20.1 与 Fabric 上按钮列表为空（按字段名查找），用截图坐标调用 `click`；
    Fabric 上的界面名是 intermediary 名（如 `class_442` 为标题界面）。
  * `press_key F2` 不会触发游戏截图。
* 版本覆盖（`list_supported_versions`）：1.7.2 起多个版本；平台仍只以 profile 列表为准。

## 模型供应商

没有真实供应商参与验证。Claude Code 需要：`POST /v1/messages`（含 `?beta=true` 查询参数）、SSE 流式事件、tool_use/tool_result、
`/v1/messages/count_tokens`（可选）；实测 2.1.312 即使设置 `CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS=1` 也发送
`anthropic-beta: claude-code-20250219,interleaved-thinking-2025-05-14,effort-2025-11-24`。若 MCP 返回图像且需模型理解，
还需支持 image 输入（供应商检查第 4 项）。

## 其他依赖

Web：python 3.14.10-alpine3.24（musl 1.2.6-r6、sqlite-libs 3.54.1 取自 Alpine edge；运行镜像不含 pip）、fastapi 0.162.0、uvicorn 0.54.0、python-multipart 0.0.32、httpx 0.28.1。
开发镜像（2026-11-04 起）：node 22.23.4-trixie-slim、skills 1.7.4（`--copy` 安装）、Pillow 13.0.0（Debian 13 python3.13 venv，
装完后卸载 pip）、Xvfb/xauth/x11-utils/mesa-utils/evilwm/libgl1-mesa-dri/libglx-mesa0/libegl1 等（Debian 13 软件源，Mesa 25.0.7
llvmpipe）。npm 依赖强制版本：adm-zip 0.6.1、zod 4.6.7（`config/toolchain.json` 的 `npm_overrides`）。最终镜像不含 npm/npx/corepack/yarn。
此前（bookworm）：Mesa 22.3.6、openbox、Pillow 11.3.0、python3.11。
