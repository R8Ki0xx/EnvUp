# EnvUp 进度记录

需求以 [PRD.md](PRD.md) 为准。每个里程碑单独分支，完成后合并到 `main`。

## M1 骨架与扫描器（分支 `m1-scanner`）

| 验收项 | 状态 | 验证方式 |
| --- | --- | --- |
| `uv tool install .` 可安装，`envup --help` 正常 | ✅ | 安装到临时工具目录后实际运行 |
| `envup doctor` 报告 Docker 可用性、版本、架构 | ✅ | Windows 11 + Docker Desktop 29.5.3 实测；异常分支用单元测试 |
| Node / Python / Java 检测器，`scan --json` 输出合法 ProjectProfile | ✅ | 单元测试 |
| ≥10 个样例项目，快照测试 | ✅ | 15 个，`tests/snapshots/` |

### 决策与偏差

- 项目名与命令名沿用 `envup`（PRD 待定问题）。发布前仍需查 PyPI / GitHub 重名。
- Go 检测器（PRD 标为可选）V1 未做；检测器是插件，新增 `scanner/go.py` 和模板即可。
- `ProjectProfile` 在示例结构之外增加了 `findings`（逐项置信度与依据）、`packages`（依赖清单）、`build_command`、`stage`。
- 置信度低于 0.6 的项在报告中标黄。
- 除 `.env`、`*.pem`、`*.key`、`id_rsa*`、`credentials*` 外，还把 `.env.*`、`*.env`、`*.p12`、`*.jks`、`.netrc` 等视为密钥文件；`.env.example` / `.sample` / `.template` 例外。
- Python 3.10 需要 `tomli`（`tomllib` 3.11 才进标准库）。
- Node 默认版本 22、Python 3.12、Java 21（项目没有声明版本时，置信度 0.4）。
- npm/pnpm workspaces 只给出提醒，V1 不做专门支持。
- 过程偏差：PRD 要求先写样例和测试再写检测器，实际是在同一阶段一起完成的。

## M2 模板生成（分支 `m2-generator`）

| 验收项 | 状态 | 验证方式 |
| --- | --- | --- |
| Vite、Next.js、Express、FastAPI、Django、Flask、Spring Boot 模板 | ✅ | `templates/<语言>/<框架>.Dockerfile.j2`（继承同语言基础模板，另有 NestJS） |
| compose 加入 MySQL、PostgreSQL、Redis、MongoDB | ✅ | 单元测试 |
| 生成 .dockerignore、.env.example、devcontainer.json、envup.yaml、ENVUP.md | ✅ | 对全部样例项目做规则测试 |
| 覆盖前询问并备份到 .envup/backup/ | ✅ | 单元测试 |

### 决策与偏差

- `envup.yaml` 在示例之外增加了 `build`、`stage`、`env`、`environment`、`depends_on`、`system_packages`，都可手改。
- `envup generate` 增加 `[path]` 参数和 `--rescan`（忽略现有 envup.yaml 重新扫描）。
- 非交互环境下遇到要覆盖的文件且没有 `--force`：整次生成不写任何文件。仅换行符（CRLF/LF）或头部版本号不同不算冲突。
- 已有的 `.env.example` 只在末尾追加缺失的变量名，原内容保留。
- Dev Container 需要额外一个 `.devcontainer/compose.devcontainer.yaml`（切到 dev 阶段并挂载源码）。
- `.devcontainer/devcontainer.json` 与 `ENVUP.md` 的“生成标记”分别用 `//` 和 HTML 注释（这两种格式不支持 `#`）。
- 数据库使用仅限本地开发的默认密码 `${ENVUP_DB_PASSWORD:-envup}`，不向宿主机暴露端口；连接变量在 compose `environment` 里指向容器，优先级高于 `.env`。
- 默认只有 Vite 用开发阶段运行，其余框架构建后运行。
- `.dockerignore` 的 `credentials*` 收窄为常见数据文件名，避免误排除 `credentials.py` 之类的源码（扫描器仍然从不读取任何 `credentials*`）。
- 没有 `mvnw` 的 Maven 项目在构建阶段用 apt 安装 Maven（官方镜像清单里没有 maven 镜像）；没有 `gradlew` 的项目下载固定版本 Gradle。

## M3 验证（分支 `m3-verify`，已合并）

| 验收项 | 状态 | 验证方式 |
| --- | --- | --- |
| `verify --no-fix` 完成 build → up → 健康检查 → down | ✅ | 真实 Docker 端到端测试 |
| 端到端：至少 8 个样例项目一次验证通过 | ✅ | 15/15 个样例在一次完整运行中全部首次通过（2026-11-28，Windows 11 + WSL2） |
| 失败时中文给出失败阶段和关键日志 | ✅ | 单元测试；Gradle 失败时实际看到过阶段与日志 |

端到端中发现的问题：Gradle 样例第一次因访问插件仓库时 TLS 连接偶发中断而失败（同一地址用 curl 连续访问也复现过一次）。Java 模板已加下载重试，诊断规则把这类报错归为网络问题。网络不稳定时首次验证仍可能失败。

除“任意 HTTP 响应”之外，另外手工确认了应用确实连上依赖服务：MySQL（Django、Spring Boot）、PostgreSQL（FastAPI）、MongoDB（Express）、Redis（FastAPI、Spring Boot）。

### 决策

- 验证使用单独的 compose 项目名 `<名称>-envup-verify`，结束时连同数据卷删除，不影响用户自己 `envup up` 的容器和数据。
- 宿主机端口被占用时，本次验证临时映射到空闲端口。
- 带 healthcheck 的服务等待 healthy；有端口的服务要求任意 HTTP 响应；其余要求连续运行 15 秒。健康等待最长 180 秒。
- `--timeout` 是每一轮构建加启动的时限。

## M4 LLM 补全与自动修复（分支 `m4-llm`）：还差真实 LLM 验收

| 验收项 | 状态 | 验证方式 |
| --- | --- | --- |
| OpenAI 兼容和 Anthropic 两个 Provider | **部分** | 请求和响应格式用模拟传输测试；没有用真实密钥调用过 |
| 脱敏单元测试覆盖 3.6 所有格式 | ✅ | `tests/unit/test_llm.py` |
| 故意写错的配置 3 轮内自动修复跑通 | **部分** | 错误 Node 版本、缺系统库两个场景在真实 Docker 上通过，但修复内容由脚本给出，不是真实 LLM |
| 每轮显示 diff、记录存到 `.envup/runs/` | ✅ | 单元测试与端到端 |

补齐验收（需要你自己的 API Key，会产生费用）：

```powershell
$env:ENVUP_API_KEY = "..."      # 以及 ENVUP_BASE_URL / ENVUP_MODEL / ENVUP_PROVIDER
$env:ENVUP_E2E_LLM = "1"        # 测试里视为同意命令改动
uv run pytest -m docker tests/e2e/test_autofix_e2e.py
```

### 决策

- Anthropic 默认模型 `claude-opus-5-5`，`anthropic-version: 2026-10-21`；仅官方地址时开启服务端拒答回退。OpenAI 兼容接口不设默认模型（PRD 待定问题）。
- 非本机的接口地址强制 https。
- LLM 可修改：`compose.yaml`、`envup.yaml`、Dockerfile、`.dockerignore`（且必须带生成标记）；不可修改 devcontainer 文件。输出经过 `policy.py` 检查。
- 内置规则（缺 arm64 镜像时加 `platform: linux/amd64`）不需要 LLM。

## M5 打磨与发布（分支 `m5-polish`）：还差 macOS 实测

| 验收项 | 状态 |
| --- | --- |
| `init` 一条龙、全程中文提示 | ✅ 前后端组合样例实跑通过 |
| `up`、`down`、`commit` | ✅ 实跑通过（`down --volumes` 后无残留，`commit` 只提交生成文件） |
| 所有命令支持 `--json` | ✅ |
| README 中英双语 | ✅ |
| Windows（WSL2）实测 | ✅ Windows 11，Docker Desktop 29.5.3 |
| macOS（Apple Silicon）实测 | **未完成**，需要在 Mac 上执行 |

实测中修复：Windows 把空设备也报告为终端，导致带 `--yes` 时仍弹出确认；现在用控制台模式判断。

Dev Container：叠加配置能启动、源码挂载和依赖可用；未在 VS Code 里实际 “Reopen in Container”。

流程偏差：PRD 要求上一个里程碑验收通过再进入下一个。M3 因 Docker 故障一时无法验收，期间先写了 M4、M5 的代码，各放在独立分支上，验收通过的才合并。

### 决策

- `init` 增加 `--force`、`--max-retries`、`--timeout`；`verify` 增加 `--keep`、`--no-llm`。
- 非交互环境运行 `init` / `commit` 必须加 `--yes`。
- 命令行用法错误返回 1（2 保留给 Docker 不可用）。
- `commit` 只提交带生成标记的文件；`.gitignore` 仅在改动全部来自 envup 时纳入。

## 安全自查（PRD 第 8 节第 8 条）

已修复并加回归测试（`tests/unit/test_security_review.py`）：

1. `.env.distributed` 一类文件名曾被当作示例文件而读取。
2. `commit` 检查 `.devcontainer/` 时可能打开其中的密钥文件。
3. compose 读取 `.env` 出错时的报错可能引用文件内容，现在整行屏蔽。
4. LLM 的 Dockerfile 检查可被续行注释、heredoc、`ONBUILD` 绕过。
5. 保留用户自己的 `.dockerignore` 时 `.env` 可能进镜像，现在给出警告。
6. `.env.example` 里的长随机密钥值现在会被拒绝。

遗留风险（需要产品决定，见 README）：

- 应用把非常见格式的密钥打印到日志时，脱敏可能漏掉，日志会发给 LLM。
- 用户同意应用的命令仍会在带 `.env` 变量的容器里执行。

### 命令改动需要确认（2026-11-28，经用户同意）

PRD 3.4 描述的是显示 diff 后直接应用。现在涉及执行内容的修改要先确认，默认否：Dockerfile 的 `RUN`、`CMD`、`ENTRYPOINT`、`HEALTHCHECK`、`SHELL`；compose 的 `command`、`entrypoint`、`healthcheck`、`build.args`；`envup.yaml` 的 `start`、`build`、`system_packages`；以及能加载代码的环境变量。

- 无法交互时按“拒绝”处理（比“仅终端里询问”更严格的选择），`--allow-command-changes` 可显式放行。
- 补缺失系统库这类常见修复也需要确认一次。
- 只改镜像版本、端口、普通环境变量的修复仍然全自动。

## V2

按 PRD 要求，V1 全部验收通过前不编写 V2 代码。
