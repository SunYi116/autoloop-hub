# 四层知识分工与新机 / 新 AI 交接模板

## 1. 四层知识放在哪（同一事实只在一处写全）

| 层级 | 存放位置 | 读者 | 放什么 |
| :--- | :--- | :--- | :--- |
| **1. 项目规则** | 仓库根目录 `AGENTS.md` / `CLAUDE.md` | 下一个操作该仓库的 Agent | 构建/测试命令、目录红线、当前状态（控制在 60 行内） |
| **2. 跨机共享记忆** | `~/.agent-autoloop/memory/current.json`（真源在 Hub） | 多台机器上的所有 AI | 长期偏好、机器/资源索引、跨会话教训与短指针 |
| **3. 代码与文本历史** | Git + GitHub | 人与 AI 溯源 | 代码、LaTeX 源码、PR 审查记录与演进过程 |
| **4. 非代码文档同步** | `SyncBox/`（可选 Syncthing） | 三机人与 AI | 截图、Word、PPT、参考 PDF、实验图表、`inbox/scratch.md` |

## 2. 新机 / 新 AI（Claude / Codex / Gemini）一键交接 Prompt 模板

重装系统或把新 AI 接入节点后，直接复制下面模板发给新 AI，它会在 1 轮内自动对齐全部上下文：

```markdown
你好，你现在运行在我的 <主机角色，如 Windows 11 台式机 / macOS 笔记本> 上。请先读取本机已同步的跨机共享记忆文件，快速对齐我的全局规则、项目进展和协作架构：

- 本机共享记忆路径：`~/.agent-autoloop/memory/current.json`（Windows 为 `%USERPROFILE%\.agent-autoloop\memory\current.json`）

### 我的多机协作约定
1. **代码与 LaTeX 源码**走 Git + GitHub（已配全局 `.gitignore_global`，默认分支 `main`）；严禁把 `.git` 仓库放进同步盘。
2. **非代码文档与截图**统一放同步目录 `SyncBox/`（`inbox/`、`downloads/`、`papers/{refs,figures}/`、`coursework/`、`slides/`），原地覆盖不建 `_v1/_v2` 副本。
3. **安全与质量红线**：
   - 严禁在提交、PR 或公开文档中暴露内网 IP、私有主机名、凭据或本机绝对路径；
   - 删数据、停服、花钱、对外发消息、改密钥/权限前必须先请示我；
   - 每次被纠正或审查退回，尽量在当次 PR 内固化为单元测试或静态守卫检查。

请先读取 `current.json`，用 5–8 行简明总结你已掌握的环境、在研主线与规范，确认就绪后我们开始干活。
```
