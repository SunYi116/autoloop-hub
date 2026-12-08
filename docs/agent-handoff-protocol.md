# 跨端异步交接协议（Agent Handoff Protocol）

用于消除 Mac Antigravity、Windows Claude、Linux Codex 等多端交互式 Agent 之间的人工复制传话，零 Token 成本且跨任意 GitHub 仓库通用。

## 1. 新仓库 1 分钟接入步骤
1. 复制本仓库的 `.github/workflows/handoff-sync.yml` 到目标仓库。
2. 在目标仓库创建标签与置顶交接 Issue：
   ```bash
   gh label create agent-handoff --repo <OWNER>/<REPO> --color 0E8A16 --force
   gh issue create --repo <OWNER>/<REPO> --label agent-handoff \
     --title "[Agent Handoff] 实时状态与跨端异步交接板" \
     --body "本 Issue 为所有交互式与后台 Agent 的统一异步交接板。"
   ```

## 2. 自动与手动协作规则
- **PR 自动记录（0 额度）**：每当任意 PR 创建或合入时，`handoff-sync.yml` 自动向仓库中带 `agent-handoff` 标签的开放 Issue 追加标准化记录（PR 编号、标题、分支、SHA、核心改动文件列表、PR 摘要与链接），自动过滤同名标签 PR，不写死仓库名与 Issue 编号。
- **各端读写规范**：
  - 接手任务前先读取：`gh issue list --repo <OWNER>/<REPO> --label agent-handoff --state open` + `gh issue view <NUM> --comments`；
  - 完成离线/GPU 里程碑、审查结论或需要另一端拍板时，直接 `gh issue comment <NUM> --body "..."` 写回同一张 Issue。
