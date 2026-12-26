# AFXX 配置

本文说明配置选择、字段默认值、环境初始化和恢复约束。日常命令流程见 [README](../README.md)，完整示例见 [带注释的 YAML 模板](../afxx/resources/config.example.yaml)。

## 创建和选择配置

```bash
afxx config init --source /absolute/path/graph-autofusion --output ~/.config/afxx/config.yaml
```

`config init` 在终端中引导填写源码目录、远端环境、构建和软件配置；有默认值的选项可直接回车接受。Python 3.11 由工具自动准备。LLVM/LLD 由远端提供，MLIR 源码构建和专项测试在提交时检查配置。完整问答流程见[交互式创建配置](#交互式创建配置)。生成的文件保留模板注释，已有文件不会被覆盖；私人配置不要纳入版本控制。

默认配置路径为 `~/.config/afxx/config.yaml`，可用 `--config` 覆盖。CLI 与 MCP 按操作读取所需字段：

- `case`、`platform`、`retest list`，以及除 `verify submit` 外的 issue 命令：只校验平台地址、agent_id、本地 token 路径和本地状态目录，不要求 NPU、LLVM、CANN 或 Python 环境配置，也不检查 npussh 登录。
- `deploy list/status、replay list/status`、`deploy wait`、`env status`、`replay evidence list/fetch`：先通过本地索引定位已有任务，再使用该任务保存的 `config.yaml` 连接原 NPU、读取原目录；不按新版完整配置 schema 重新校验历史文件。运行中任务也属于已有任务。当前配置只提供可选的 `local.state_dir`，默认 `~/.local/state/afxx`；默认配置文件不存在也可查询。自定义状态目录需要用 `--config` 指向含该路径的 YAML，不能从另一目录自动发现记录。
- 环境操作、新部署、新复跑、client 管理和 `verify submit`：继续使用当前完整配置。查询旧记录不会切换或还原远端运行环境。

已有分组不能通过修改当前配置迁移到另一 NPU 或工作目录后继续提交新轮次；应使用新分组。冻结配置及本地索引用于查询定位，不应删除。提交尚未写出配置时，只能按分组记录的原目标检查状态；找不到本地任务记录时不会猜测当前远端目录。


配置使用 YAML 普通映射、列表和标量。日期、版本号使用带引号的字符串。加载器拒绝重复键、自定义标签、合并键及不支持的数据类型。路径填写绝对路径，配置中的 `~`、`$HOME` 不展开。远端运行路径采用字母、数字及 `_./+-`，避免空格和 shell 元字符。

## 目录与默认值

`afxx_root` 推导远端目录，显式配置的路径覆盖对应默认值。源码同步目标应使用专用目录，首次同步要求目录为空。

```text
<afxx_root>/
├── python/                       托管 Python 3.11、引导 uv 及下载缓存
├── venv/                         Python 3.11 环境
├── Ascend/cann/                  CANN home
├── graph-autofusion/
│   └── build/                    编译缓存
├── workflow-state/<job-id>/      任务配置、日志、报告及 AF run 包
├── workflow-results/<job-id>/    本次 AFXX replay 证据目录
└── workflow-env-state/           当前环境清单、锁文件和共享 wheel
```

| 配置项 | 默认行为 |
| --- | --- |
| `local.source_dir` | 必填，本地 graph-autofusion 源码仓库的绝对路径 |
| `local.state_dir` | 本机 `~/.local/state/afxx` |
| `runtime.venv_dir` | `<afxx_root>/venv` |
| `cann.install_root` | `<afxx_root>/Ascend`，CANN home 为其下的 cann/ |
| `remote.source_dir` | `<afxx_root>/graph-autofusion` |
| `remote.state_dir` | `<afxx_root>/workflow-state` |
| `python_env.state_dir` | `<afxx_root>/workflow-env-state` |
| `replay.results_dir` | `<afxx_root>/workflow-results` |
| 编译并行度 | `build.jobs` 配置正整数时直接使用；留空或省略时按远端有效 CPU 核数自动计算，最多 32，失败回退到 8 |
| `replay.batch_timeout_seconds` | 300 |
| `sync.include_ignored_paths` / `exclude_paths` | 空列表，相对于源码根目录的精确路径 |

Python 3.11 由工具自动准备。LLVM 和 LLD 由远端提供给 MLIR 源码构建和专项测试。修改 afxx_root 只影响路径推导；创建新环境应使用新目录，已有 venv 和编译缓存包含绝对路径。

## 初始化和更新环境

```bash
afxx env init --config ~/.config/afxx/config.yaml
afxx env check
```

init 自动上传配置和工具，在 `<afxx_root>/python/` 内准备独立 Python 3.11，无需预装系统 Python 3.11。引导阶段使用 curl 从 PyPI 下载固定版本 uv wheel，校验 SHA-256 后只取其中的 uv 可执行文件，再由 uv 下载托管 Python。下载过程不依赖系统 Python 的 SSL 或 SQLite。

在安装 CANN 和创建目标 venv 前，逐项检查 Python 版本、ssl、ctypes、venv、ensurepip、SQLite >=3.35，并实际创建临时 venv 验证 pip。失败停止初始化，任务状态为 `python_bootstrap` / `PYTHON_BOOTSTRAP_FAILED`，详情写入 `result.json` 的 `base_python` 字段。检查通过后准备 CANN，创建专用 venv，安装 uv、torch、torch_npu、AFX execution 依赖和 AF Python 依赖。

Python 环境锁包含 `nnsmith-autofusex==0.1.2.post2`，venv 内使用 uv 0.11.32。默认复用已经准备好的托管 Python，不在 update 时自动升级解释器；已有 venv 继续使用其原基础解释器。冻结配置保留实际 Python 补丁版本，恢复托管环境时按该版本下载。`python_env.base_python` 和 `uv_bin` 仅作为显式外部工具覆盖项，不需要日常填写。托管下载需要远端能够访问 PyPI 和 uv 的 Python 分发源。

普通 init 要求目标 venv 尚不存在，且环境状态目录没有其他环境清单。失败会保留现场和 invalid 标记。init/update 默认实时跟随远端日志，结束后输出 JSON 摘要。`--detach` 仅提交任务，后续用 status 查询。

| Python 选项 | 含义 |
| --- | --- |
| `torch_version` | 精确版本，默认 `2.10.0+cpu`；torch_npu 系列由此推导 |
| `torch_npu.date` | latest 或 YYYYMMDD；latest 从 UTC 当天回查最多 31 天 |
| `triton_ascend.version` | 默认 `latest`；可指定精确版本，或将 `triton_ascend` 设为 `null` 跳过安装，从华为云 nightly 额外索引获取兼容 wheel |
| `afx.version` | 默认 `latest`，从 PyPI 获取最新兼容正式版；可指定精确发布版本 |
| `index_url` | 普通 Python 包索引，null 使用 uv 默认索引 |
| `torch_index_url` | Torch 索引覆盖；带 +cpu 默认使用阿里云 `https://mirrors.aliyun.com/pytorch-wheels/cpu`（flat 索引），可指定其他 Simple 索引，例如 `https://download.pytorch.org/whl/cpu`；init/update 均保留覆盖值。已有锁文件继续使用已锁定的下载地址 |
| `torch_npu.url_template` | Daily 下载源覆盖，默认来自 package_sources.json |
| `torch_npu.sha256` | 可选预期哈希，校验 Daily 压缩包 |
| `stable_requirements` | 完整稳定依赖覆盖，与 torch_version 二选一 |

`tf_env` 配置默认随模板启用，`enabled: true` 时 `afxx env init` 会继续安装独立 TF 环境；缺少 Python 3.7/conda 时会自动下载 Miniconda3-py37 安装到 `<root>/python`。`root` 默认 `<afxx_root>/envs/tf`，`python` 指定 Python 3.7.5~3.7.13 解释器，`plugin_whl` 指向匹配 CANN 版本的 `npu_bridge` wheel；aarch64 还需 `tensorflow_whl`。`enabled: false` 关闭。已有配置未包含 `tf_env` 时 init 不会自动安装；显式执行 `afxx env update --tf` 会按默认配置更新 TF 环境，无需修改配置文件。

### Agent CLI 安装

`agent_cli` 配置默认随模板启用，`env init/update` 会在远端同时安装 CANNBot 和 Codex，安装过程只依赖 Node.js/npm，不读取 TF/PyTorch 选择，也不受用例执行或问题回归开关控制。两个 CLI 使用独立的 `<afxx_root>/agent-cli/node_modules`，不写入框架 venv。

```yaml
agent_cli:
  enabled: true
  root: null                 # 默认 <afxx_root>/agent-cli
  provider: cannbot          # 客户端默认 CLI；也可设为 codex
  model: null                # CANNBot 默认 cannbot/auto；Codex 默认使用 CLI 当前模型
  timeout_seconds: 300
  cannbot_version: "1.2.3"
  codex_version: "0.167.2"
  npm_registry: null         # 可选 HTTPS 镜像
```

安装器校验两个 npm 包的实际版本和二进制路径，写入 `agent-cli.json`；相同版本重复执行不会重新安装。`provider` 只更新 `~/.local/share/autofusex/agent.json` 中默认使用的 CLI，不会重复安装另一个包。已有配置缺少 `agent_cli` 时保持不安装，`enabled: false` 明确关闭。

只安装/检查 Agent CLI、不更新任何框架组件：

```bash
afxx env update --agent-cli
```

`env check` 的环境快照包含两个 CLI 的安装状态，但不会为检查而调用付费模型。模型凭证继续由 CLI 本机登录态或安全环境管理，不进入 afxx 配置、任务快照或日志。AFX Worker 启动后再执行最小模型探测。

**从平台同步已初始化的环境**

```bash
afxx env sync --dry-run       # 读取平台配置，检查远端 Python 和 OBS 包信息，不安装
afxx env sync                 # 交互确认后更新默认环境
afxx debug env sync           # 更新别名 debug 对应的实例
```

从 `platform.url` 的公开接口 `GET /api/environment-config` 读取一次配置，不需要登录或发送 token。校验远端 Python 精确版本后，先按 `env update` 更新 Torch、Torch-NPU、Triton、Triton Ascend、CANN Toolkit 和 OPS，再按 `deploy --ci-package` 安装 Graph Autofusion。Triton 基础版本与构建日期组合为 `3.6.0+dev20261202` 这样的 Ascend 版本。当前仅支持 Toolkit 与 OPS 同日、CANN 不降级、流水线 PR 3175。Python 不匹配时停止，不替换解释器。不会回写共享配置或主动升级 AFX。

MCP 使用 `afxx_run(command="env sync", arguments=["--dry-run"])`，通过 `afxx_operation_status` 查询回执。向用户展示目标版本和包更新时间，经确认后将 `--confirm-package <ci_package.confirmation>` 传给同一环境的 `env sync`；目标版本、实例或包身份变化须重新确认。如需关闭占用环境的客户端，获得授权后加 `--stop-client`。CLI 持续等待两个阶段，不支持 `--detach`。更新失败不启动部署；部署失败不撤销已成功的更新，可根据 `update_job_id` 和部署的 `workflow_id`、`run` 分别查询。中断 CLI 不取消已提交的远端任务，但不会继续提交后续阶段。
`env init` 使用上述版本配置创建环境。`env update` 只使用配置定位目标环境和包源，以已安装环境清单为基础应用显式更新参数，不把配置中的旧版本重新装回去，默认不改写用户配置。

```bash
# 检查当前环境，不更新任何包
afxx env check
# 更新一个或多个选定组件
afxx env update --afx latest
# 更新成功后，将实际版本写回本次使用的配置文件
afxx env update --afx latest --save-config
afxx env update --torch-npu 20261123
afxx env update --torch 2.10.0+cpu --torch-npu latest
# Toolkit；或 Toolkit + 同批次 OPS
afxx env update --cann latest
afxx env update --cann 20261123 --ops
```

`--torch` 使用精确版本；变更 torch 必须同时指定 `--torch-npu`，Daily 按目标 torch 版本匹配。只更新 torch_npu 时匹配实际已安装 torch。Python 更新允许解析所选组件所需的依赖，未选择的 torch、torch-npu、AFX、Triton Ascend 保持版本不变，依赖冲突在安装前报错。选定包哈希未变化时跳过。必须指定至少一个组件；未指定时直接报错，不创建任务或连接远端。仅检查环境时使用 `afxx env check`。

Triton Ascend 默认以 `latest` 随 init 安装；配置 `python_env.triton_ascend: null` 可跳过安装，或运行 `afxx env update --triton-ascend [VERSION]` 单独安装/更新。省略版本等同 `latest`；下载使用 `--extra-index-url=https://mirrors.huaweicloud.com/ascend/repos/pypi/nightly`，本体下载的基础索引以及 wheel 声明的普通直接依赖（如 triton、pandas）使用华为云 PyPI 镜像；其他包继续沿用原配置，torch 与受管理组件保留专用来源。沿用 pip 的兼容版本选择，不额外开启 `--pre`。实际版本和 wheel SHA 写入环境清单与依赖锁，`--save-config` 可回写精确版本；失败复用原有回滚流程。安装不会自动切换 replay 后端。

CANN 更新只接受日期或 latest，不允许降级；`--ops` 必须同时提供 `--cann`。OPS 型号使用配置覆盖或自动探测，先确定 Toolkit 发布目录再查对应 OPS，缺包在安装前失败，不回退到其他批次。未指定 OPS 时保留现有 OPS 并记录其原批次，已知跨越不兼容主版本则要求一起更新。NNAL 不在本次更新范围内。Toolkit/OPS 使用官方升级接口，所有目标 run 包先下载并校验，成功后清理安装包，失败保留现场。跨版本组件兼容性仍需实际环境验证。

### 环境更新限制与失败恢复

Python 更新失败时尝试用本次更新前的实际环境基线回滚；一旦开始 CANN 安装，不承诺自动回滚，失败标记环境 invalid 并保留报告与安装日志。成功后保存实际版本、来源和哈希。

更新要求 ready 的受管理环境；按实际目标路径核对归属，不因连接别名或等价符号链接变化而拒绝。Python 包与旧记录不一致时，记录 environment_drift，并按实际版本重建回滚基线；缺失的锁或 wheel 尝试重新获取，无法建立基线则在安装前返回 UPDATE_BASELINE_UNAVAILABLE。AFX 自行升级后，更新 torch-npu 不会将其恢复到旧记录版本。

依赖解析优先保留已装版本，允许所选组件的依赖按需变化，但保护未选择的 torch、torch-npu、AFX；安装后核对解析计划并执行加载检查。CANN-only 更新不要求 Python 锁或 wheel 缓存有效，也不刷新 Python 环境锁；任务配置仅冻结 CANN 选择，后续 Python 更新再核对实际清单。不会同步 token。

组件更新提交前检查目标 venv 占用；更新 CANN 时也检查 CANN 目录。仅当占用全部属于同一个已识别的 AFX daemon、其 supervisor 或子进程时，终端询问是否完整关闭客户端（默认否）。脚本/MCP 必须显式传 `--stop-client` 表示授权；未授权返回 `CLIENT_SHUTDOWN_CONFIRMATION_REQUIRED` 和进程信息，不提交更新。其他进程占用返回 `ENVIRONMENT_IN_USE`，不自动杀进程。

远端在执行前重新核对获授权客户端的 home、PID 和进程启动时间，持有生命周期锁完成 shutdown，对关闭前已确认身份的占用进程最多等待 60 秒退出，再确认占用已清空后更新。新进程、PID 身份变化或等待超时均拒绝更新，并保持客户端停止，不立即尝试恢复。成功或失败但环境已回滚到 ready 时，自动恢复同一 home 的 daemon，不主动开启 fuzz；原平台工作负载配置保留。原先无客户端占用时不额外启动客户端。回滚失败或 CANN 升级中断导致环境非 ready 时保持停止，结果中的 `client_coordination` 说明原因；恢复失败单独报错，不把环境更新成功当作客户端恢复成功。

```bash
afxx env update --afx latest --stop-client
# MCP：afxx_run(command="env update", arguments=["--afx", "latest", "--stop-client"])
```


包源默认值及 OPS 映射集中在 [package_sources.json](../afxx/environment/package_sources.json)。

## CANN 准备

init 在创建 venv 前检查安装根目录。存在 `cann/set_env.sh` 和 `cann/compiler/version.info` 时复用安装；根目录不存在或为空时按配置下载安装；目录非空但标志不完整时直接报错。

| CANN 选项 | 行为 |
| --- | --- |
| `date` | latest 选择最新完整发布；YYYYMMDD 选择当天最新完整发布 |
| `install_root` | 安装根目录覆盖 |
| `ops` | null/auto 根据 npu-smi 完整型号查映射；指定系列直接选包；none 跳过 OPS |
| `ops_compatibility` | 扩展 package_sources.json 中的型号映射；未知型号需要核实后补充 |
| `nnal` | 默认 false，需要 ATB/SiP 时启用 |
| `driver_library_dirs` | 可选覆盖；省略或空列表时，从 npu-smi 实际位置、/etc/ascend_install.info 和 /usr/local/Ascend/driver 自动探测已有驱动库，保留继承的 LD_LIBRARY_PATH，仅用于 npu-smi 子进程，不安装驱动 |
| `repository_url` | CANN 包源覆盖 |
| `auto_install` | 默认 true，允许空目录安装 |

Toolkit、所需 OPS 和可选 NNAL 必须属于同一完整发布。下载到 `/tmp/af-cann-<job>-<随机后缀>/`，执行包校验并记录 SHA-256，安装成功后清理下载包。失败保留现场；临时目录受系统清理策略影响。驱动和固件由机器环境提供。

## 平台连接

模板默认启用 platform 节，确认 HTTPS 地址和 agent_id；token 文件路径通常保持 null 使用默认值。两端使用同一平台用户的 Bearer token。凭据文件放在源码目录外，远端文件权限需为 0600。

```yaml
platform:
  url: "https://autofuse.online"
  agent_id: "af-repair-agent"
  token_file: "/absolute/local/path/agent.token"
  remote_token_file: "/absolute/remote/path/agent.token"
  client_token_file: "/absolute/remote/path/client.token"
```

AFXX 的 token 需要 `issue` 权限。远端独立运行的 AFX 客户端使用自己的 client token，需要 `upload/retest` 权限；不要将默认只具备客户端权限的 token 用于 AFXX 领取和提交问题。

`platform.client_token_file` 为远端已有 token 文件路径，首次初始化 client 时必填；已有 managed client 可以复用其保存的凭据。AFX >= 0.4.1 公开 init/start/status 管理客户端，设备由 AFX 配置和调度器管理。客户端目录由远端 AFX 自身解析（AUTOFUSEX_HOME、active-home 指针或系统默认目录）。start 默认只启动 daemon；stop/restart 直接委托 afx stop/restart，restart 可能按 AFX 配置启动执行会话；复测遵循 AFX 已有配置和平台控制；已有 client 的 endpoint、token 和设备配置由 AFX 管理。AFXX 不自动停止或重启驻留进程。详见 README 的 AFX 常驻客户端章节。

## Job 环境快照

deploy/replay/check 在远端开始执行时保留提交的 `config.yaml`，并现场采集 `environment.json`：Python 版本和解释器路径、已安装 Python 包版本及安装来源（包含安装元数据已有的包哈希）、CANN 路径和版本、实际加载的 AF 库路径和哈希。采集失败的项目写入 errors，不使用旧 init/update 清单补作当前值。

日常任务不再比对配置与 init/update 清单，也不要求缓存 wheel 或旧锁文件存在。必需依赖无法加载仍会报错；replay 不再引用部署记录。环境快照用于追溯，不能单凭版本列表保证精确重建；未发布 wheel 的原始来源可能需要另外保存。

日常 deploy 编译前只检查构建所需 Python 依赖，安装后才检查 torch、torch_npu、AFX 导入及 AF 库加载身份；旧 AF 库导入失败不阻止编包，安装后检查失败则部署失败；replay 检查用例执行及 seed/results 接口。全量依赖一致性检查（pip check）在 init/update 和 env check 中执行。replay 的 environment.json/submitter_runtime 是启动端记录，执行环境来自 attempt.contexts.environment 并保存于 execution_environments。

安装 AF 前只检查本次包安装清单中的共享库是否被可见进程加载，不阻止仅使用其他 CANN 库的进程。init/update 共用入口在目标 venv 已存在时仍检查整个 venv 的占用。

## 从冻结配置重建环境

将成功 init/update 任务的 config.yaml 取回本地，执行 `init --config /absolute/path/config.yaml`。目标 venv 要求尚不存在。异地重建时调整运行、状态和源码路径，保留 environment_lock 和包来源。

恢复使用内嵌 Python 依赖锁、实际 Daily 日期、CANN 发布号及包哈希。基础 Python 版本必须匹配，包源或共享 wheel 需仍可访问。外部 CANN 缺少安装收据时，只记录可探测的版本信息，恢复需准备相应安装。源码、seed 和运行结果按各自产物保存。

MCP 默认读取同一固定配置；需要覆盖时，通过调用的 `config` 字段、`arguments` 中的 `--config`，或启动 `afxx mcp --config ...` 提供。

## Fuzz replay 与定位证据

AFXX 使用 AFX 0.13.4+ 的 `afx replay <seed...>`，一次提交整批 seed × 后端到 client 共享复测队列，不依赖活动 fuzz run 或本机 seed 历史。设备和并发由 client 调度。

AFXX workflow_id/run 保存 AFX request_id、队列路径、task/attempt ID、结果摘要和日志。任务关联直接来自 AFX 公共 replay 回执；结果通过 `afx results list <database> --attempt <id>` 精确读取，不再直接读取队列表。

dump 默认关闭，仅由 CLI `--dump` 或 MCP `dump=true` 为本次复跑开启。配置不再接受 `replay.dump`，旧配置需删除该项。使用 `replay evidence list/fetch --workflow-id ID --run N` 按需读取远端产物；不自动复制整个共享 dump 目录。新增或发生文件变化的 worker 目录仅标为候选证据，只有诊断中的明确路径才能关联到 attempt；文件种类及保留期限由 AFX 管理，缺少 IR/kernel 时仍需报告证据缺口。

seed 顺序提交；设备选择和并发由 AFX 管理，AFXX 不接受 `replay.devices` 或 `replay.workers` 配置。编译线程由 AFX 管理，AFXX 不接受 `replay.compile_threads` 配置；batch_timeout_seconds 限制单 seed 提交及等待时间，超时保留回执，不自动重提。

## 平台连接

新配置默认启用 platform。交互式 `config init` 默认询问是否提供 token，选择是后校验身份并通过 SSH 同步到配置的 NPU；选择否可先初始化环境。随后使用 `afxx platform login` 隐藏输入或复用已有 token，并校验平台身份。`env init` 不询问 token，也不因缺少 token 阻止环境安装。配置 platform.url 和 agent_id 后：

- platform.token_file 省略、null 或空字符串时，默认 `~/.config/afxx/auth/afx.token`。
- platform.remote_token_file 留空时，默认 `<afxx_root>/auth/afx.token`。
- platform.client_token_file 留空时，复用 remote_token_file；显式指定时两处都会收到同一个 token。

登录时复用本地 token；文件不存在时仅在交互终端隐藏输入一次，保存为 0600，再通过 `/api/me` 验证身份。已存在但为空或不可读的文件会报错，不静默覆盖。本地 token 必须位于同步源码目录之外。token 由平台签发，AFXX 不签发、不轮换；用户需具有相应领取、验证、上传和复测权限，具体权限仍由平台接口检查。

存在本地 token 时，环境 init 成功后通过 SSH 标准输入同步到远端，文件权限为 0600，token 内容不进入命令参数、配置快照、job 文件或日志。相同 token 复用；任一目标已有不同 token 时停止，不覆盖原凭据。配置文件只保存路径。

普通 env init 在返回前完成同步。`--detach`、MCP 或中途停止查看日志的任务，需要后续 `env status` / `env status --wait` 确认成功并同步；仅提交任务不表示 token 已就绪。缺少本地 token 时返回 auth.state=not_configured，可随后执行 `afxx platform login --sync`；登录命令非交互运行时需预先提供 token 文件。dry-run 不读取、不输入、不同步 token；update 不触发凭据同步。

成功结果的 auth.state 为 ready。凭据同步失败时返回 PLATFORM_CREDENTIAL_SYNC_FAILED 或 PLATFORM_CREDENTIAL_CONFLICT，并保留 job_id、environment_state=success；修正文件/权限后查询同一 init job 重试，不重新初始化 venv。续查使用本地 job 的冻结配置定位凭据文件，重复同步不会重写相同内容。不要把另一环境的配置用于恢复本任务。

### Replay 结果与上传

默认沿用 client 上传配置；`--no-upload` 明确禁止本批上传，并使用独立数据库。两种模式都由共享复测队列调度。不接受 `upload` 配置节或 `--upload` 参数。

允许上传时由 client 同步，AFXX 不重复补传；`upload.state=delegated` 表示委托 client，不代表服务端已确认。client 配置禁止上传时，回执会明确记录 `upload.state=disabled`。

AFXX 不创建独立执行调度器，也不调用 `afx sync once` 补传。独立结果库只改变数据保存位置，不改变调度路径。

AFX 仅接受 `python_env.afx.version`（默认 `latest`），不再接受 wheel 路径、URL 或用户配置的 sha256。下载包的实际哈希仍自动记录在环境清单与 environment_lock 中，用于缓存校验和冻结恢复；冻结配置将 latest 展开为实际版本。

`env update --save-config` 仅在更新成功后回写选中组件的实际版本/日期（`latest` 展开为具体值），保留注释和其他字段。更新 torch_npu 时也记录匹配的 torch 版本。dry-run 不写文件；`--detach` 或 MCP 提交后，由后续 `env status` / 等待终态完成本地回写。回写目标是提交时使用的配置文件；等待期间文件被编辑则报冲突，不覆盖编辑，远端成功的更新不因此回滚。重复查询复用回写结果。

单个 `cann.date` 无法表达不同批次的 Toolkit 和 OPS。若选用 `--save-config` 会产生这种组合，则安装前拒绝；使用 `--cann DATE --ops --save-config` 同批更新，或省略回写参数。

AFX 公共 CLI 暂未暴露完整 AF 加载身份和 NNSmith 源码校验；这些探测仍在适配层调用新版 execution/workloads 模块。client 操作与结果查询使用公开 CLI。

源码同步将 `*.egg-info/` 视为 Python 打包产物：不纳入本地快照，远端已有内容保留且不触发未管理文件冲突。其他未管理源码仍会阻止同步。

### 自动编译并行度

`build.jobs` 配置为正整数时，deploy 直接使用指定的 -j，不进行资源探测，也不应用自适应的 32 上限；原有配置可继续使用。留空（null）或省略时，deploy 在远端启动 build.sh 前计算 -j：有效 CPU 核数取主机逻辑 CPU 数、进程 affinity 和 cgroup CPU 配额的最小值，最终并行度为 min(有效 CPU 核数, 32)，至少为 1。支持 cgroup v1/v2 及可见父层限制。CPU 探测异常时固定回退到 -j 8，并记录警告。不再读取内存预算或按每个进程 4 GiB 限制并行度。

实际 jobs、资源依据和警告写入 job.log 与构建阶段 status，成功后保存在部署 result.json 的 build_resources 中。不依赖 NPU 卡数，不在构建过程中动态调整；并行度不受内存限制。显式配置时 build_resources.source 为 config；0、负数、布尔值、字符串和小数会被拒绝。

### 一份配置选择多个环境

使用 `npussh@0.2.6`，重复执行 `npussh login` 添加账号，用 `npussh list` 查看账号、环境名和环境 ID。在 `~/.config/afxx/config.yaml` 中使用以下顶层字段：

```yaml
default_environment: npu1
environments:
  npu1: {account: "alice", environment: "train"}
  npu2: {account: "bob", environment: "train", afxx_root: "/mnt/workspace/afxx-workspace"}
```

```bash
afxx npu1 env update --torch-npu 20261201
afxx npu2 client status
afxx npu1 deploy --workflow-id F001
afxx npu1 deploy status --workflow-id F001 --run 1
```

环境名是本地别名，不能与顶层命令同名。省略前缀使用 `default_environment` 指向的别名，与显式指定该别名共享历史。旧配置未设置 `default_environment` 时继续使用原 `connection` 和原历史目录。命名环境独立指定 `environment`，不继承默认账号。可选 `account` 对应列表第一列，不是 Linux 用户。可选 `afxx_root` 覆盖共享远端根目录。源码、工具链、平台凭据和版本配置共享；`env update` 只操作选中实例，显式 `--save-config` 写回共享版本。

命名环境的历史在 `<local.state_dir>/environments/<env_name>/`。领取、部署、复跑、验证和查询使用相同前缀；同名工作流在不同别名下单独编号。历史记录仍指向提交时的实例。MCP 使用 `env_name="npu1"`，例如 `afxx_client(action="status", env_name="npu1")`；`afxx_operation_status` 仍只需操作 ID。

指定账号或列表包含多个账号时，AFXX 精确匹配环境名、环境 ID 或 DevStage ID，要求选中的环境 ID 在列表中唯一。SSH、文件传输和新任务历史使用解析出的环境 ID。重名、账号无匹配或列表不完整时请检查 `npussh list`。普通离线预演不校验账号；CI 包预览需连接目标。

### 交互式创建配置

终端执行 `afxx config init`，填写源码目录后自动读取 `npussh list`，显示账号、环境名、状态和 ID。输入 `2,3` 选择多台实例，回车全选（包括异常实例）。为所选实例逐一设置别名，再选择默认别名，回车默认第一项。`--account` 可限制展示的账号；同一账号存在重名实例时保存环境 ID。列表读取失败时不写文件，可用 `--environment` 指定单个目标跳过列表查询。该模式自动使用合法环境名作为别名，否则使用 `npu1`。

随后填写共享的 `afxx_root`（默认 `/mnt/workspace/afxx-workspace`），选择是否启用 MLIR 源码部署构建。LLVM/LLD 路径可以留空。启用 MLIR 的源码部署及 `test --module mlir` 需要 `build.llvm_build_dir` 和 `build.lld_bin`。环境管理、客户端操作等通用命令可使用未配置这两个路径的配置。关闭 MLIR 部署时，也可在初始化命令中显式保存工具链路径供专项测试使用。旧配置未填写 enable_mlir 时默认 true。

已有命令行参数会跳过对应询问。必填项空输入、无效环境名或路径会重新询问；EOF 不写文件，已有配置绝不覆盖。源码目录检查在本机进行；远端路径只做格式检查；选择提供 token 后会连接 NPU 同步凭据。交互填写 GCC bin 目录、Torch 版本、Torch NPU 日期、AFX 版本、Triton Ascend 开关（默认安装）及版本、CANN 安装根目录/日期/OPS/NNAL，以及 agent_id；平台地址沿用默认值，不额外询问。引导镜像统一询问是否配置（默认否），选择是后分别填写 uv wheel 与 CPython 根地址，留空沿用默认源。配置写入后询问是否提供平台 token（默认是），只同步到默认环境，其他环境可运行 `afxx npu2 platform login --sync`；登录或同步失败时配置仍保留，可使用 `afxx platform login --sync` 重试。

交互提示走 stderr，结果 JSON 走 stdout。`config init` 仅通过 CLI 执行，不通过 MCP 调用；脚本可使用非交互参数生成完整配置：

```bash
afxx config init --non-interactive --source /absolute/path/graph-autofusion \
  --environment DevEnv_example --afxx-root /mnt/workspace/afxx-workspace \
  --mlir --llvm-build-dir /mnt/workspace/llvm --lld-bin /usr/bin/ld.lld-14
# 关闭 MLIR 部署时改用 --no-mlir。仍可保存两个路径供 MLIR 专项测试使用。
```

`--output` 指定新文件位置。非交互仅传 --source 仍可生成待编辑模板，返回 ready=false；通用配置填齐并通过校验后返回 ready=true。LLVM/LLD、远端依赖和平台凭据按所选命令检查。

### 部署源码覆盖

`local.source_dir` 保留为默认源码目录。`afxx deploy --source /absolute/path/to/worktree` 优先使用指定目录，仅覆盖本次部署并记录进冻结配置，不回写用户配置。MCP 对应 `afxx_deploy(source=...)`；worktree 无需复制配置文件。

### GCC 工具链覆盖

可选 `build.gcc_bin_dir` 指定远端 gcc/g++ 所在目录，例如 `/mnt/workspace/env/gcc-13.3.0/bin`。AFXX 设置 CC 为该目录的 gcc、CXX 为 g++，同时将该目录前置到 PATH（去除该目录的重复项），使直接调用 gcc/g++ 与 CC/CXX 一致；省略或 null 时保留环境默认值。该项不依赖 MLIR 开关，不安装编译器，也不自动清理 CMake 缓存或检查版本。切换已有 build 的编译器前需清理 build 目录，再重新部署。

### 初始化引导下载镜像

`python_env.index_url` 是 Python 依赖索引，不控制 uv 引导 wheel 或 CPython 发行包。可分别配置：

```yaml
python_env:
  uv_download_mirror: https://repo.huaweicloud.com/repository/pypi
  python_install_mirror: null
```

- `uv_download_mirror`：HTTPS 根地址，拼接 PyPI 元数据中的 `/packages/...` 文件路径，不是 `/simple` 索引。仍从 PyPI JSON 获取版本元数据及 SHA256，镜像内容必须与原 wheel 一致；下载失败或校验失败直接报错，不静默切回原源。
- `python_install_mirror`：HTTPS 根地址，替换 `https://github.com/astral-sh/python-build-standalone/releases/download`，镜像应保留其 `/<发布日期>/<归档文件名>` 结构。AFXX 显式传递 `UV_PYTHON_INSTALL_MIRROR`，不受清理继承环境变量或 `--no-config` 影响。参考 [uv 下载镜像约定](https://docs.astral.sh/uv/configuration/environment/#uv_python_install_mirror)。

两项均可省略或设为 `null`。uv wheel 默认使用华为云 `https://repo.huaweicloud.com/repository/pypi`，CPython 保持 uv 默认源。普通包 `python_env.index_url` 省略或为 null 时也使用华为云 `/repository/pypi/simple`，并通过 `UV_DEFAULT_INDEX` 显式传递给 uv。旧配置中的显式自定义地址保留。已有合格的 uv/Python 会继续复用；新配置只影响后续需要下载的新任务，不能改变正在执行的任务快照。

### 环境异常时手动配置

高级项不在常规交互中逐一询问。先查看失败阶段和日志，再编辑本次 `--config` 文件（默认 `~/.config/afxx/config.yaml`），只调整与问题对应的字段：

| 问题 | 可检查的配置 |
| --- | --- |
| 基础 Python 能力或 uv 引导失败 | `python_env.base_python`、`uv_bin`，均为远端可执行文件绝对路径；Python 仍须通过 SSL/SQLite/venv 能力检查 |
| 下载慢或源不可达 | `python_env.index_url`、`uv_download_mirror`、`python_install_mirror`；CANN 包使用 `cann.repository_url` |
| 安装或状态目录不可写 | `afxx_root`、`local.state_dir`、`python_env.python_dir`、`python_env.state_dir`；迁移历史任务目录前先核对已有记录 |
| CANN 路径或驱动动态库缺失 | `cann.install_root`、`cann.driver_library_dirs`；仅在自动探测失败且确认实际路径后覆盖 |
| 源码同步范围不符 | `sync.include_ignored_paths`、`sync.exclude_paths` |
| 复跑超时 | `replay.batch_timeout_seconds` |

修改配置只影响后续新任务；历史任务查询仍使用冻结配置。不要为绕过校验随意指向另一套 Python/CANN；失败 init 的恢复先确认原任务已结束。

根目录配置使用 `afxx_root`，命令行对应 `config init --afxx-root`。CANN 安装目录问答默认显示 `<afxx_root>/Ascend`，可手动覆盖。旧配置的 `workflow_root` 和旧参数 `--workflow-root` 仍兼容；配置文件不要同时填写两个根目录字段。

### init 耗时统计

`env init` 结束时在远端 `job.log` 输出阶段耗时和总耗时，失败时也会输出已执行阶段。统计覆盖远端 Python 引导、等待环境锁、Python 检查、CANN 准备/安装、venv 创建、工具准备、包下载、依赖解析、包安装、环境验证和记录；不包含本地提交与后续凭据同步。明细同时保存在任务目录的 `timing.json`。强制杀进程或机器退出时可能无法生成最终摘要。

`env init` 和 `env update --cann` 共用 CANN 安装日志规则：安装器 stdout/stderr 写入本次任务目录的 `cann-install.log`；`job.log` 仅显示组件开始、完成和耗时。失败时额外输出错误、完整日志路径及当前组件末尾最多 40 行 / 16 KiB 日志。

CANN 准备耗时细分为 `cann_hardware_detect`（硬件/OPS 探测）、`cann_release_select`（版本及包选择）、`cann_download_<组件>`（下载）、`cann_check_<组件>`（哈希与安装包自校验），组件为 toolkit、ops、nnal；未执行的组件不显示。

普通 Python 包以 `python_env.index_url` 为首选源（默认华为镜像），第一轮仅访问主源；只有 uv 明确报告包不存在或所需版本不可用时，才加入 PyPI 官方源重试一次，并在主日志说明回退原因。网络错误、认证错误及其他依赖冲突直接报错，不触发回退。重试使用 `unsafe-first-match`，仍优先选择主源的兼容版本；Torch 和 Triton Ascend 依赖的显式专用源绑定保持不变。精确版本约束不放宽，最终下载地址及哈希仍由 uv 写入锁文件。此策略不保证绕过网络错误，也不能恢复所有源都已不可获取的版本。

包下载失败返回 `ARTIFACT_DOWNLOAD_FAILED`，HTTP 错误包含状态码、下载地址和原因（`error_details.http_status/url/reason`）。404 表示该下载地址不存在，应核对日期、版本和 URL 模板；指定日期不会自动改装其他日期。网络错误保留异常类型，不回显服务器响应正文或带凭据的重定向地址。
