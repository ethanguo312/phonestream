# PhoneStream 架构与扩展指南（Architecture）

> 会话由 [Session](../src/phonestream/core/session.py) 编排，CLI 和 [MCP](../src/phonestream/mcp_server.py) 共用命令分派和策略判断。

---

## 1. 模块布局（对应当前代码）

| 路径 | 职责与当前实现 |
| :--- | :--- |
| [`src/phonestream/config.py`](../src/phonestream/config.py) / [`config.toml`](../src/phonestream/config.toml) | 加载内置默认配置与 `~/.config/phonestream/config.toml` 覆写；自动探测 `~/.omlx/settings.json` 的端口与密钥；校验 Profile URL、`sensitive_app_policy`、`transport`；提供 `[decision]` 与 `[decision_profiles.*]` 配置节。 |
| [`src/phonestream/cli.py`](../src/phonestream/cli.py) | CLI 入口（`phonestream` / `pstream`），统一输出 JSON 与退出码（`0`/`1`/`2`/`3`）；通过 `FileLock`（`<state>/<serial_hash>/control.lock`）串行化单设备控制；当前已注册原语与自检命令，见第 5 节。 |
| [`src/phonestream/doctor.py`](../src/phonestream/doctor.py) | 本地环境体检（`adb`、设备在线、`ADBKeyboard`、`scrcpy-server` 缓存、平台 OCR 依赖、默认 Profile `/models` 探活）；`--fetch-server` 触发服务端拉取缓存。 |
| `src/phonestream/transport/` | 传输与输入层：`adb.py`（ADB 命令封装）、`server.py`（`scrcpy-server` 缓存管理）、`scrcpy.py`（独立随机 `scid` 的 `scrcpy` 帧流与触控通道）、`daemon.py`（单设备回环守护进程与 90s 空闲回收）、`device.py`（`Device` 自动降级、`AdbFastTransport`、`FrameDiffWatcher`、`SessionImeManager`）。 |
| `src/phonestream/perception/` | 本地感知层：`ocr.py`（macOS Apple Vision OCR / 非 macOS `RapidOCR`）、`tree.py`（`UiTreeReader` 读取无障碍控件树，并按当前帧尺寸缩放坐标）。 |
| `src/phonestream/router/` | 路由与策略层：`registry.py`（`DeepLinkRegistry`，合并内置与 `~/.config/phonestream/deeplinks.toml`）、`policy.py`（`Privacy` 敏感上下文判定与本地回退、`Router` 连续停滞升级状态机）。 |
| `src/phonestream/models/` | 模型接入层：`client.py`（HTTP 推理客户端）、`adapters.py`（`autoglm`、`qwen_vl`、`generic_openai` 三套输出解析与坐标缩放适配器，支持 `pixel` / `1000` / `999` 坐标与可选 `marks` SoM 标号）。 |
| `src/phonestream/core/` | 核心控制与扩展底座：`actions.py`（`Controls` 原语执行、坐标校验与安全拦截）、`guard.py`（`classify` 绿/黄/红三级动作分类）、`store.py`（会话目录、原子写入与 `snapshot` 独占截图保存）、`events.py`（`EventBus`、`ControlEvent`、`StreamEvent`）、`state.py`（`StateEncoder`、`StateFingerprinter`、`TrajectoryHook`）。 |

---

## 2. 分层执行链路（含 Tier 1.5 可选决策层）

```mermaid
flowchart LR
    IN["目标 / 原语输入"] --> T0["Tier 0: DeepLink / Intent<br/>(router/registry.py)"]
    T0 -->|未命中或 --no-deeplink| T1["Tier 1: OCR / UI Tree<br/>(perception/ocr.py, tree.py)"]
    T1 -->|需决策| T15["Tier 1.5 (可选): System One 决策层<br/>([decision], OCR 后 VLM 前)"]
    T1 -->|禁用决策层| T2["Tier 2: Fast VLM<br/>(models/adapters.py)"]
    T15 -->|未直接决策/需视觉| T2
    T2 -->|连续停滞 >= escalate_after_stalls| T3["Tier 3: Strong VLM<br/>(受 Privacy 策略约束)"]
    T0 & T1 & T15 & T2 & T3 --> GUARD["Guardrail: green / yellow / red<br/>(core/guard.py)"]
    GUARD --> ACT["Transport 注入 + FrameDiffWatcher<br/>(transport/device.py)"]
```

### 各层职责与约束

1. **Tier 0 — DeepLink / Intent（`router/registry.py`）**：匹配应用别名与搜索模板，直接下发 `am start` Intent/URI；`run` 支持 `--no-deeplink` 禁用。
2. **Tier 1 — 确定性快路径（`perception/` + `core/actions.py`）**：
   - `tap-text` 先查当前帧 OCR 结果，未命中时再以 `0.15s` 超时回查无障碍控件树；多匹配直接报 `Ambiguous text target`，不盲点。
   - `tree` 返回的节点 `bounds` 会自动从设备物理分辨率缩放到当前帧像素坐标系。
3. **Tier 1.5（可选）— System One 决策层（`config.toml` `[decision]`）**：
   - 位于 **Tier 1 OCR 之后、Tier 2 VLM 之前**，用于低延迟快速判断（如高置信度红灯拦截 `red_threshold = 0.70`、任务完成 `done_threshold = 0.90`、候选动作直选 `choice_threshold = 0.85`，超时预算 `timeout_ms = 350`）。
   - 默认 `profile = ""`（`enabled = "auto"`），先运行只读本地规则，未配置时跳过决策模型；用户可按需在 `config.toml` 中启用 `laya`（本地）、`jev`、`decider` 或 `decider_flash` 等 `[decision_profiles.*]`，并遵守本地隐私回退配置。
   - 本地规则仅处理明确的文字存在性或系统开关查询。命中后直接返回带证据来源的结果，未命中仍按原顺序回退。开关状态来自本次 UI 树，不缓存。
4. **Tier 2 / Tier 3 — VLM 路由与协议适配（`router/policy.py` + `models/adapters.py`）**：
   - `Router` 结合 `StateFingerprinter`（感知哈希 + OCR 词袋摘要）检测是否取得界面进展；连续停滞达到 `escalate_after_stalls`（默认 `2`）或动作重复/模型自报 `uncertain` 时，从 `vlm_fast` 升级至 `vlm_strong`。
   - `Privacy.select()` 在触发敏感包名或敏感目标词且 `sensitive_app_policy = "enforce_local"`（未传 `--allow-cloud-sensitive`）时，强制回退到 `local_fallback_profile`（且校验其确为本地回环地址、非 `3425` 代理端口）。
   - `models/adapters.py` 已实现三类适配器，均统一输出归一化后的当前帧像素坐标：
     - `autoglm`：解析 `do(...)` / `finish(...)`（AST 字面量解析，不执行代码）；
     - `qwen_vl`：兼容 MAI-UI（`<tool_call>` / `<answer>`）、GELab-Zero（Tab 分隔 `action:...`）、UI-TARS（`Action: func(...)`）；
     - `generic_openai`：解析结构化 JSON，默认 `pixel` 坐标，支持通过 `marks` 字典解析 Set-of-Mark（`som`）标号。

---

## 3. 传输、坐标系与文件约定

- **传输与共存（`transport/daemon.py`, `transport/device.py`）**：
  - `Device` 在 `transport != "adb"` 且本地已缓存 `scrcpy-server` 时优先连接单设备回环守护进程 `daemon.Client`；若启动或取帧异常则自动回退 `AdbFastTransport`（`adb exec-out screencap -p` + `adb shell input`）。
  - 守护进程按设备序列号哈希隔离状态目录（`~/.local/state/phonestream/<sha256[:24]>/`），通过 `daemon.lock` / `spawn.lock` 互斥、随机 32 字节令牌鉴权，并在 90 秒无请求后自动退出释放设备连接。
  - `scrcpy` 会话使用独立随机 `scid`，不干扰宿主机上其他 `scrcpy` 投屏会话。
- **坐标系约定（严格统一为当前帧像素）**：
  - `frame` 输出当前帧尺寸 `size: [width, height]`；
  - `tap <x> <y>` 与 `swipe <x1> <y1> <x2> <y2>` 接受的坐标均为**当前帧像素**，`Controls.inject()` 严格校验 `0 <= x < frame_width`、`0 <= y < frame_height`。
- **截图写入保护（`core/store.py`）**：
  - `frame -o <path>` 仅接受 `.png` / `.jpg` / `.jpeg`，且通过 `open(path, "xb", ...)` 以 `0o600` 权限独占创建，**不会覆盖已有文件**。
- **端侧常驻无障碍守护进程（`transport/a11y.py` + `transport/a11y_server/A11yServer.java`）**：通过 `app_process` 启动零 APK 安装、零手动授权的 `UiAutomation` 内存常驻进程（`FLAG_DONT_SUPPRESS_ACCESSIBILITY_SERVICES` 共存，随机 32 字节令牌鉴权，90 秒空闲自动退出），`dump` / `focus` 耗时从冷启 `uiautomator dump` 的秒级降至毫秒级，并支持基于 `OnAccessibilityEventListener` 的事件驱动等待（`wait_change` / `wait_node`）；对隐藏无障碍树的应用（如微信）自动回退 `scrcpy` + 540px Apple Vision OCR。
- **Trace-to-Skill 轨迹 JIT 编译器（`core/skills.py`，`[skills]` 可配置）**：首次执行成功的多步轨迹自动编译为分辨率无关的结构化定位技能（`package` + `resource-id` / 文本 / 相对区域锚点 + 引号槽位参数化）；再次执行同类任务时按事件驱动回放（每步强制经过 `[guard]` 护栏），任意步骤失配自动回退 VLM 自愈，含读取意图的任务总是在到达目标页后执行实时读屏（绝不返回陈旧缓存答案）。
- **OS 只读壳层快路径（`models/local_decision.py`）**：对纯只读系统状态查询（电量、亮度、蓝牙/WLAN/飞行模式状态）在未要求打开设置页时直接读取 Android 系统值，零界面跳转。
- **会话级中文输入（`SessionImeManager`）**：
  - 纯可打印 ASCII 文本直接走 `adb shell input text`；
  - 非 ASCII 文本在会话内首次输入时切至 `ADBKeyboard` 并通过 `ADB_INPUT_B64` 广播输入，在 `finally` 中恢复原默认输入法。

---

## 4. 安全护栏与会话状态

- `core/guard.py` 的 `GuardPolicy` + `classify_detail(action, items, goal, policy=...)` 对目标、动作负载与 OCR 文本做 NFKC + URL 解码归一化后执行分级（仓库默认 `guard.mode = "strict"`，仅通过本地 `~/.config/phonestream/config.toml` 配置，绝不通过 MCP/模型入参放宽）：
  - **四档预设模式（`[guard].mode`）**：
    - `strict`（开源默认）：全屏扫描 `RED`/`YELLOW`、被动观察与空 OCR 均拦截、黄灯需 `--auto-confirm`、红灯强制 `paused_takeover`（退出码 `2`）。
    - `balanced`：改为目标控件作用域（`match_scope = "target"`），允许被动浏览/滚动与空 OCR，黄灯仍需确认，点击红灯目标拦截。
    - `trusted`（本机主力机信任模式）：自动放行黄灯与日常页面（如微信“朋友权限”、订单详情展示），仅对极偶尔的不可逆高危动作（`CRITICAL_RED`：立即支付/确认转账/付款码/密码/验证码输入/生物识别/无障碍与设备管理器/恢复出厂）暂停；可配合 `trusted_devices = ["<adb_serial>"]` 绑定设备、`critical_action = "confirm"` 改为单步可恢复确认，以及 `[guard.package_overrides."<pkg>"]` 为银行/支付 App 单独回落 `strict`。
    - `off`：关闭关键词与空 OCR 护栏（仅限专用测试机；默认仍保留 `respect_model_takeover = true`）。
  - **细粒度覆写与词表定制**：支持 `red_ignore_terms`（最长优先掩码剔除，如屏蔽“朋友权限”不影响“授予权限”）、`red_downgrade_to_yellow`、`red_extra_terms`、`critical_extra_terms`、`yellow_ignore_terms`、`yellow_extra_terms` 以及按包名通配覆写。

---

## 5. CLI 与扩展接口边界

- **当前 `src/phonestream/cli.py` 已实现命令**：`doctor [--fetch-server]`、`frame [-o]`、`ocr`、`tree`、`wait-idle`、`open-url`、`tap-text`、`type`、`tap`、`swipe`。
- **会话与工具接口**：
  - 会话命令：`sessions`、`run`（`--no-deeplink`、`--allow-cloud-sensitive`、`--auto-confirm`、`--max-steps`、`--profile`）、`interrupt SESSION_ID [--goal 新目标]`、`resume SESSION_ID [--auto-confirm]`；
  - 评测计划：`bench --json`（仅查看评测计划）；
  - MCP Server：`mcp`（基于 `stdio` 传输，与 CLI 原语及会话命令对齐）。
- **V2 / 可选进阶交互层（默认关闭，零侵入原有 CLI/MCP/ADB）**：
  - **事件总线与本地 SSE 服务（`core/events.py` + `server.py`）**：`EventBus` 实时广播含 `step / frame_size / action / points / guard_level` 的结构化事件；可选 `pstream serve` 仅绑定 `127.0.0.1` 并强制随机 Bearer Token，提供异步 `POST /sessions`、`GET /sessions/{id}/events`（SSE）、`POST /sessions/{id}/override` 与 `/resume`；MCP 同步提供可选非阻塞 `phone_start_run` / `phone_session_status`。
  - **物理触屏即接管与只标注模式（`transport/touch.py` + `--guide-only`）**：可选 `--touch-takeover` 监听物理触屏 `/dev/input/eventX`（与 `scrcpy` 的 Framework 层注入天然隔离），真人触屏立即转入 `paused_takeover`；`--guide-only` 只推理并输出目标坐标与护栏等级，不注入任何动作。
  - **状态编码与轨迹钩子（`core/state.py`）**：`StateEncoder` 协议与默认 `StateFingerprinter` 负责无模型依赖的状态差分；`TrajectoryHook`（默认由 `general.trajectory = false` 关闭）在 `sensitive=True` 时硬跳过落盘，仅记录脱敏状态转移，为后续扩展隐空间编码器或预测器预留接口。
  - **协议层双工实时流（可选扩展）**：未来可在 `models/` 旁路接入官方公开全双工实时流协议（如 Google `gemini-live-duplex-1` / Gemini Live API WebSocket & WebRTC、OpenAI Realtime），通过 `EventBus` 与现有本地 `oMLX` / HTTP VLM / System One 保持可插拔并存，不强依赖付费 Live API。
  - **设备端独立伴生 APK（可选扩展）**：未来可新增可选 Android 伴生应用（基于 `MediaProjection` 抓屏 + `AccessibilityService` 注入操作），实现脱离电脑 ADB/USB 线的端侧独立运行，与现有 `ScrcpyTransport` / `AdbFastTransport` 共享同一套 `Transport` 抽象。

---

## 6. 扩展方式

- 新协议在 `models/client.py` 定义提示与坐标约定，在 `models/adapters.py` 将响应解析为受限动作字典。添加合法样本、越界与非法表达式测试。模型输出不能直接调用 ADB。
- [SystemOneDecisionClient](../src/phonestream/models/decision.py) 将安全、完成度和导航问题合并到一次请求中。敏感场景下禁止通过 VLM 的云端例外绕过决策层本地锁。配置 `[decision].local_fallback_profile` 可指定备用本地决策服务。
- 语音接入可在同一事件循环订阅 `bus.subscribe()`。用 `bus.submit(ControlEvent("StepOverride", text))` 送入已确认的最终语音指令，或传入 `UserInterrupt` 停止。订阅队列最多保留 64 条事件，结束后调用 `bus.unsubscribe(queue)`。分片转写事件已预留，V1 不执行半句话。
- 自定义状态模型实现 `StateEncoder.encode(image, items)`，构造 `Session(..., encoder=...)` 注入。当前实现保留感知哈希及散列文本集合，轨迹只记录动作类型与坐标；散列值仍可能泄露信息，默认关闭。

## 7. 相关文档

- [README.md](../README.md)
- [docs/SPEC.md](SPEC.md)
- [skills/phonestream/SKILL.md](../skills/phonestream/SKILL.md)
