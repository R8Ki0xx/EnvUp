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
