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
