# INSTALL.md（写给 Agent 的自动安装与环境适配指南）

> 本文档主要供用户本地的 AI Agent（Claude Code / Antigravity / Codex / Cursor 等）阅读执行。
> 如果你是人类用户，直接把 `README.md` 顶部的「一键安装提示词」发给你的 Agent 即可，无需手动逐条敲命令。

---

## 核心原则：先探测环境，再按需安装（绝不假设用户的电脑配置）

每个人的电脑系统（macOS / Linux / Windows / WSL）、已订阅的模型 CLI、以及机器数量（单机 vs 多机）都不一样。**严禁套用写死路径或假设用户有远程 Linux 服务器。**

---

## 第 1 步：探测本机环境（只读）

先运行跨平台环境探测脚本，拿到结构化 JSON：

```bash
python3 scripts/setup.py --json
```

> Windows 若无 `python3` 命令，改用 `py -3 scripts/setup.py --json` 或 `python scripts/setup.py --json`。

根据输出结果向用户简短汇报 3 件事（用人话，不要刷屏）：
1. 识别到的系统与 Python 版本；
2. 已找到哪些可用 CLI（`agy` / `codex` / `claude` / `gh` / `node` / `agent-autoloop`），哪些未安装；
3. 询问用户 2 个轻量问题后再继续：
   - **问题 A（机器拓扑）**：你现在是**只在这台电脑上用（单机模式）**，还是有一台 **24 小时常驻机/Linux 服务器（多机中台模式）**？
   - **问题 B（规则同步）**：要不要把仓库里的通用「先问清单 + 防屎山规则」模板同步到你本机已安装的 Agent 配置里（如 `CLAUDE.md` / `AGENTS.md` / `GEMINI.md`）？

---

## 第 2 步：执行本机安装（跨平台通用）

用户确认后运行：

```bash
python3 scripts/setup.py
```

该脚本会自动完成：
1. 安装 `collab-dispatch`、`agy-ask`、`codex-worker`、`remember` 到 `~/.agent-autoloop/bin/` 并在 `~/.local/bin/` 建立可执行入口（Windows 自动生成 `.cmd` 包装器）；
2. 根据本机真实探测到的路径生成 `~/.agent-autoloop/collab-config.json`，并自动启用已安装的模型、挑选最合适的默认 `coordinator`；
3. 生成可自由编辑的 `~/.agent-autoloop/shared-rules.md`（若已存在则不覆盖）。

若 `~/.local/bin` 不在 `PATH` 中，主动帮用户查出对应 Shell 配置文件（`~/.zshrc` / `~/.bashrc` / Windows 用户环境变量）并提示或经确认后加入 `PATH`。

---

## 第 3 步：跑一遍“真能用”的试跑验证

安装完成后，依次执行以下检查并把结果用人话告诉用户：

1. **检查调度配置**：
   ```bash
   collab-dispatch status
   ```
   确认至少有 1 个 Provider 显示 `[ON]` 与 `bin:OK`。
2. **做一个轻量真机试跑**（根据本机已启用的 Provider 任选其一，耗时几秒，确认认证与网络都通）：
   - 若 `agy_gemini` 可用：`agy-ask "用一句话说明今天适合做什么技术整理"`
   - 若 `codex_local` 可用：`codex-worker --mode debug "检查当前目录结构并一句话概括"`
   - 若都未登录：明确告诉用户运行对应 CLI 登录（如 `agy login` / `codex login` / `claude login`），不要替用户绕过登录。
3. **验证本地共享记忆**（单机模式无需 SSH）：
   ```bash
   remember status || python3 ~/.agent-autoloop/bin/remember.py list
   ```
4. **若用户同意同步多端规则**：
   ```bash
   python3 ~/.agent-autoloop/bin/sync_agent_rules.py
   ```
   （脚本默认只同步本机已存在配置目录的 Agent，不会强行创建用户没装的工具目录。）

---

## 第 4 步：仅当用户选择了“多机中台模式”时才执行

如果用户有第二台常驻机（Linux / Mac Mini / 云服务器）想要 24h 自动接管 PR 审查与跨机记忆同步：
1. 在常驻机上安装开源内核 [`KKKKhazix/agent-autoloop`](https://github.com/KKKKhazix/agent-autoloop)；
2. 复制 `configs/hub-env.example.env` 为本地私有 `.env`（**严禁提交到任何 Git 仓库**），填好 `AUTOLOOP_LINUX_SSH` 与 GitHub 信息；
3. 复制 `configs/nodes.example.json` 为 `~/.agent-autoloop/nodes.json`，按用户真实的机器清单删改节点（单机用户跳过此步）；
4. 按需把 `hub/` 中需要的自动化脚本（任务调度、PR 审查/自动修复、仲裁、额度恢复）接入常驻机的 `rules.json` 或 cron。

---

## 第 5 步：收尾引导（帮用户写出第一条真实工作流）

试跑全部通过后，不要直接结束对话，而是主动问用户一句：
> 「这套环境已经在本机跑通了。你平时最常想交给 AI 自动处理、或者最想让双模型一起把关的事是什么？（比如：写方案前双模型背靠背评审、提 PR 前让 Codex 铁面审查、或者记住你常用的项目规范）告诉我一个，我帮你配好第一条现成指令或规则。」
