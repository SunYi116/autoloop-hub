# 知识分层与新机 / 新 AI 交接模板

## 1. 知识分层（单机即生效，多机按需扩展）

| 层级 | 存放位置 | 适用范围 | 放什么 |
| :--- | :--- | :--- | :--- |
| **1. 项目规则** | 仓库根目录 `AGENTS.md` / `CLAUDE.md` | 单机 & 多机 | 构建/测试命令、目录红线、当前状态（控制在 60 行内） |
| **2. 本机/跨机共享记忆** | `~/.agent-autoloop/memory/current.json` | 单机本机读写；多机可选经 Hub 广播 | 长期偏好、环境索引、跨会话教训与短指针 |
| **3. 代码与文本历史** | Git + GitHub（推荐配全局 `.gitignore_global`） | 单机 & 多机 | 代码、LaTeX/Markdown 源码、PR 审查与演进历史 |
| **4. 非代码文件同步（可选）** | `SyncBox/`（见 `optional/syncbox/README.md`） | **仅多机可选（单机无需启用）** | 截图、Word、PPT、参考 PDF、图表、`inbox/scratch.md` |

## 2. 新机 / 新 AI（Claude / Codex / Gemini）一键交接 Prompt 模板

在新机器或新安装的 AI 客户端中，直接复制下方模板发给 AI 即可快速对齐上下文（单机用户可删去「多机可选」条目）：

```markdown
你好，请先读取本机已同步的共享记忆文件，快速对齐我的全局规则、项目进展和协作习惯：

- 共享记忆路径：`~/.agent-autoloop/memory/current.json`（Windows 为 `%USERPROFILE%\.agent-autoloop\memory\current.json`）

### 我的通用协作约定
1. **代码与纯文本源码（含 LaTeX / Markdown）** 走 Git + GitHub（默认分支 `main`，已配全局 `.gitignore_global`）。
2. **安全与质量红线**：
   - 严禁在提交、PR 或公开文档中暴露内网 IP、私有主机名、凭据或本机绝对路径；
   - 删数据、停服、花钱、对外发消息、改主线方向、改密钥或权限前必须先请示我；
   - 每次被纠正或代码审查退回，尽量在当次 PR 内固化为单元测试或静态守卫检查，严禁删测试或放松断言。
3. **（可选·仅多机用户保留）非代码文档与截图** 统一放同步目录 `SyncBox/`，原地覆盖不建 `_v1/_v2` 副本，严禁把 `.git` 仓库放进同步盘。

请先读取 `current.json`，用 5–8 行简明总结你已掌握的当前环境、在研项目与规范，确认就绪后我们就开始干活。
```
