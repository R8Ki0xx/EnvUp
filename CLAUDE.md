# EnvUp

需求以 docs/PRD.md 为准。进度与决策记录在 docs/PROGRESS.md。

- 按 M1 → M5 顺序推进；V1 验收全部通过前不写 V2 代码。
- 代码注释和提交信息用英文；面向用户的 CLI 文案放在 `src/envup/i18n/`，默认中文。
- 单元测试：`uv run pytest`；端到端（需要 Docker）：`uv run pytest -m docker`。
