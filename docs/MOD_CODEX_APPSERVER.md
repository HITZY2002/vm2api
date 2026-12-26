# vm2api 二开魔改版 · 一号一 Docker + 官方 Codex App Server

> **基线版本**：[`dofastted/vm2api`](https://github.com/dofastted/vm2api) `v2.0.271`（提交 `5a64928d3b2c9e0d0653c96f52fe9337b0ccfd66`）  
> **当前发行**：`v2.0.271-appserver.2`  
> **许可声明**：本分支完整保留上游 [`LICENSE`](../LICENSE)（**仅限个人学习、研究、评估与非商用自建**）。第三方组件遵循各自开源协议（[Pelican Bicycle](https://github.com/iwyxdxl/gpttesticu) MIT、[Dubias](../scripts/local_vm2/dubias/LICENSE) MIT）。

---

## 一、项目定位

本分支是在原版 `vm2api` 调度与控制面平台之上做的深度二开分支，**核心目的是尽可能模仿官方登录与本地客户端的真实使用环境，从而减少模型降智与风控触发**。

为此，本分支将 OpenAI Codex 执行链路从「宿主机共享自制内核」改造为 **「一号一 Docker + 独立物理机画像 + 匹配终端会话环境 + 独立代理出口 + OpenAI 官方 `codex-app-server` 进程」**。

**重要声明**：本仓库**不包含、不分发**任何 OpenAI 官方闭源二进制（如 `codex-app-server`、`codex-exec-server`、`codex-code-mode-host` 等）。部署前需由使用者自行获取并挂载/安装到运行镜像中。

---

## 二、与原版 `vm2api` 的核心差异

| 维度 | 原版 `vm2api v2.0.271` | 本二开魔改版 (`v2.0.271-appserver.2`) |
| --- | --- | --- |
| **默认运行模式** | 支持 `host` / `docker` / `kvm`；默认共享 Rust 内核进程 | 强制 **一号一 Docker**（`VM2_NATIVE_ONLY=1`），每账号独立 PID/NET/MNT/IPC 命名空间与可写目录 |
| **上游推理执行者** | 自研闭源 `kin-codex-kernel` | **OpenAI 官方原版 `codex-app-server` 二进制**，在各自槽位 Docker 内以非 root（`65534:65534`）常驻运行 |
| **拟真层级** | 容器级基础网络/hostname/MAC 隔离 | **OS 层 + App/终端会话层双层拟真**：每槽只读 DMI、`os-release`、时区、`/proc` 画像 + 匹配终端环境（`TERMINAL_PROFILES`、`User-Agent`、独立 `CODEX_HOME` 与设备 ID、`clientInfo.name = "codex_cli_rs"`） |
| **生图 / 改图 / 搜索** | 经自制内核或网关路径 | 通过 `native_boot.py --account-op` 在对应槽位 Docker 与代理 netns 内非 root 执行，复用同槽物理机请求头并完整保留 `usage`；支持 `image_usage_v1`（按实际用量计费）与 GIF 参数透传 |
| **生图密钥与降智调度** | 平台池 `strict_pool` 在 `vm.owner_id = None` 与快照 `__platform__` 下易误拒 | ① `strict_pool` 与 `all_resources` 统一做平台归属归一化（保留跨租户隔离）；② 新增显式开关 **`codex.quota.prefer_degraded_for_images`**（设置 → OpenAI → 调度 → 更多设置 →「生图优先用降智号」，默认关闭），开启后仅生图优先调度可用降智受限槽位并在不可用时自动回退正常槽位 |
| **子 Agent 并发与稳定性** | 原生共享队列 | 按子线程隔离 App Server `thread` 与工具回调；有界槽位排队与事件背压合并防长输出 `native_event_queue_overflow`；`native_turn_failed` 防提前提交 HTTP 200 |
| **质量检测与评分插件** | 音频主动探测 + 被动观测 | 增加 **鹈鹕骑行 SVG 矩阵**、**Dubias 离线模型指纹与浏览器评分器**、**每槽滚动 24 小时 6 轮联合复核**（`audio-rule + dubias-v1`）、人工降智锁 + 疑似恢复标识、主动探测与真实被动统计彻底隔离 |
| **精简闭源付费模块** | 包含闭源 CRAG / `/wrap` 相关管理路由 | 已移除闭源付费依赖，保留开源核心控制面与调度平台 |
| **前端体验** | 默认列表/面板布局 | 配额卡片矩阵视图、分组树形视图、Sub2API SSO 适配（通过 `VITE_SAME_ORIGIN_HOSTS` 配置额外同源域名） |

---

## 三、核心魔改模块目录

```text
scripts/local_vm2/
├── isolated_kernel.py        # ABI 1 每槽位适配器（HTTP/UDS 服务、/internal/health、/internal/v1/describe、image_usage_v1）
├── native_boot.py            # 容器内官方 codex-app-server 启动器 + --account-op（生图/改图/搜索）+ 物理机终端画像
├── native_entrypoint.sh      # 容器入口脚本与只读挂载/环境初始化
├── native_protocol.py        # Responses API <-> App Server dynamicTools / custom / namespace 协议转换与错误分类
├── native_responses.py       # 流式 SSE / 事件增量合并与背压控制
├── native_rpc.py             # 官方 codex-app-server stdio JSON-RPC 生命周期与结构化观测（reroute / top_p）
├── slot_pool.py              # 单槽位线程/会话隔离、有界排队、冷却保护与工具续接状态机
├── dubias/                   # MIT Dubias 离线模型指纹评分 worker 与参考数据
└── tests/
    └── review_native.py      # 114 项原生协议、队列背压、子 Agent 并发、图像 usage 保留与拟真回归测试
```

其他主要改动目录：
- `crates/control-plane/vm2-slot/src/spec.rs`：Linux Docker 槽位只读 DMI / `os-release` / 时区 / `/proc` 画像挂载。
- `crates/control-plane/vm2-monitors/`：`pelican_bicycle.rs`、`dubias_fingerprint.rs`、联合复核策略 `quality/` 与 `openai_degraded.rs`。
- `crates/scheduler/scheduler-proto/`、`scheduler-core/`、`vm2-panel/`、`vm2-schedcfg/`、`vm2-sched-helpers/`：`codex.quota.prefer_degraded_for_images` 开关校验、快照投影与优先级排序。
- `crates/gateway/gateway-bin/src/p2_routes/image_routes.rs`、`gateway-store/src/runtime_view.rs`：`strict_pool` 平台归属归一化与 `VM2_NATIVE_ONLY=1` 下 `image_usage_v1` 能力声明。
- `web/src/features/`：鹈鹕画廊、Dubias 指纹面板、配额卡片与设置页「生图优先用降智号」开关。

---

## 四、自备官方 `codex-app-server` 与构建部署指引

### 1. 准备官方 `codex-app-server` 运行包（自行获取，不随仓库分发）

从你合法取得的官方 `@openai/codex`（Linux x86_64，本分支验证版本为 `0.179.0`）发行包中提取以下文件，按运行镜像布局放置于适配器目录 `adapter/official/`：

- `adapter/official/bin/codex-app-server`
- `adapter/official/bin/codex-exec-server`
- `adapter/official/bin/codex-code-mode-host`
- `adapter/official/codex-package.json`
- `adapter/official/codex-path/rg`
- `adapter/official/codex-resources/bwrap`

确保二进制具备可执行权限且容器以非 root 用户（`65534:65534`）可读取运行。

### 2. 关键环境变量

| 变量 | 说明 | 推荐值 |
| --- | --- | --- |
| `VM2_NATIVE_ONLY` | 强制所有 Codex 槽位使用 Docker + 官方 App Server，并启用 `image_usage_v1` 能力声明 | `1` |
| `VM2_NATIVE_WARMUP` | 启动时预热槽位适配器 | `1` |
| `VITE_SAME_ORIGIN_HOSTS` | 前端构建时可选填入额外的面板同源域名（逗号分隔，例如 `panel.example.com`） | 按需留空或填写 |

### 3. 本地构建与回归测试

```bash
# 运行原生协议适配器回归测试（114 项）
python3 -B scripts/local_vm2/tests/review_native.py

# 构建前端（如需指定同源域名可传 VITE_SAME_ORIGIN_HOSTS）
pnpm --dir web install --frozen-lockfile
pnpm --dir web build

# 构建与测试 Rust 工作区（需 Rust 1.98.1）
cargo build --release --locked --bin kin-gateway
cargo test --locked -p scheduler-proto -p scheduler-core -p vm2-schedcfg -p vm2-panel
```

### 4. 使用「生图优先用降智号」开关

部署完成后进入面板：
**设置 → OpenAI → 调度 → 展开「更多设置」 → 账号 → 「生图优先用降智号」**（默认关闭）。
- 开启后仅 `openai.images` 请求优先调度可用的 `openai_degraded_restricted` Codex 槽位；不可用/冷却/满载时自动回退正常槽位。
- 普通对话与 `openai.responses` 不受影响，仍严格屏蔽已降智限制的槽位。

---

## 五、上游致谢与说明

- 本分支基于 [`dofastted/vm2api`](https://github.com/dofastted/vm2api) 二次开发，通用修复（GIF/WS/`Retry-After`/Docker 物理机挂载、鹈鹕/Dubias/探测隔离）已按模块化原则拆分提交至上游 PR `#5221`（已合并）与 `#5223`。
- 若遇到与本魔改层无关的底层问题，请先对照上游 `v2.0.271` 确认。
