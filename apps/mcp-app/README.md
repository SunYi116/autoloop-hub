# Autoloop Monitor · Antigravity 侧边栏 MCP App 插件（v3.2）

将 Autoloop 中台、飞书卡片自动分析、GitHub PR 实况与 `agent-handoff` 跨端交接板、以及实验指标对比集成到 Antigravity 右侧边栏与全局视图。

## 6 个内置标签页
1. **总览 & 路线图**：实时 KPI（总进度、运行中、需拍板/开放飞书卡、待验收）、四角色路由与可勾选路线图；
2. **三机拓扑**：多机 AI 槽位健康/额度、动态 SVG 协作流水线、一键置灰/恢复/切流/改模型强度；
3. **任务台账**：按需筛选（默认隐藏 AI 内部阻塞）、一键重试/验收；
4. **飞书卡片 & 分析**：实时读取中台 `cards` / `recentCards`，内置 0 Token 本地根因诊断（缺 `处理：` 说明、两轮挡上线、仲裁超时、超过 48h 陈旧告警），支持一键发进当前对话让 Agent 深度处理；
5. **GitHub 实况 & 交接**：同屏查看所有纳管仓库的 `main` 最新 commit、进行中 PR 的 CI 逐项进度、最近已合入 PR、以及同仓库 `agent-handoff` Issue 评论流与 `SyncBox/inbox/` 接力草稿；
6. **实验 & 消融**：读取 `~/.agent-autoloop/experiments.json`（或 `AUTOLOOP_EXPERIMENTS_FILE`）渲染自定义实验与消融对比进度条。

## 安装步骤（3 条命令）
```bash
cp -r optional/autoloop-monitor ~/.gemini/config/plugins/autoloop-monitor
cd ~/.gemini/config/plugins/autoloop-monitor
npm install && npm run build
```

### 配置说明（全部与代码解耦）
- `AUTOLOOP_DASHBOARD_URL`：中台看板地址（默认 `http://127.0.0.1:13351`）；即使中台离线，「GitHub 实况 & 交接」与「实验 & 消融」仍可独立工作。
- `AUTOLOOP_GITHUB_REPOS`：逗号分隔的 GitHub 仓库列表（例如 `owner/repo-a,owner/repo-b`）；未设置时自动读取 `~/.agent-autoloop/hub-config.json` 的 `repos` 键。
- `AUTOLOOP_EXPERIMENTS_FILE`：可选 JSON 路径（默认 `~/.agent-autoloop/experiments.json`），格式：`{"projects": [{"id": "demo", "label": "Demo", "groups": [{"title": "Main", "rows": [{"arm": "Ours", "sr": 90.3, "detail": "...", "highlight": true}]}]}]}`。
