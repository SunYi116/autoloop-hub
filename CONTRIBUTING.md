# 贡献与协作指南（PR 提交流程）

欢迎提 Issue 反馈使用问题，或直接提 Pull Request 贡献新功能与平台适配！

## 1. 提交 PR 前必做自检

在本地改完代码后，先跑这两条命令，确保跨平台兼容且**零隐私泄露**：

```bash
python3 scripts/sanitize_check.py
PYTHONPATH="hub:memory" AUTOLOOP_GITHUB_OWNER="<your-github>" AUTOLOOP_DEFAULT_REPO="<your-github>/<your-repo>" python3 -m unittest -v hub/test_tasks.py
```

> Windows PowerShell 可用 `py -3 scripts/sanitize_check.py`，并用 `$env:PYTHONPATH="hub;memory"` 运行单测。

## 2. PR 审查与合入机制

1. **三端自动 CI**：每次提 PR 都会在 GitHub Actions 自动跑通 **Ubuntu / macOS / Windows** 三端语法检查、脱敏守卫与单元测试。
2. **中台自动代码审查**：仓库维护者会在 PR 上添加 `deliver-review` 标签，触发中台 Codex 进行分级只读审查（普通文件 `high`，涉及 `scripts/sanitize_check.py`、`scripts/setup.py`、`hub/hub_config.py`、`configs/**` 等高危文件重点复核），并直接在 PR 评论区给出「挡上线 / 建议」分级意见。
3. **修改与合入**：按审查意见修复并补齐对应单测（或静态守卫）后，CI 全绿即可由维护者合入。

## 3. 安全红线

- 严禁提交真实内网/Tailscale IP、本机绝对路径（如个人家目录）、个人 GitHub 账号/邮箱、API Key / Token / Webhook 或私有项目专用规则。
- 新增功能请优先通过 `~/.agent-autoloop/hub-config.json` 或 `collab-config.json` 解耦配置，确保 Windows / macOS / Linux 三端与单机模式均能开箱运行。
