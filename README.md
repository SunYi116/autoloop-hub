# Autoloop Hub — 多模型协同与 AI Agent 自动化研发中台

一套可直接复用的**多模型动态协同 + 后台 AI Agent 自动化研发中台**工具集：
- **本地开箱即用**：通过 `collab-dispatch` / `agy-ask` / `codex-worker` 在终端一键调用多模型并行规划、文案/PPT 润色、严谨代码审查与排错，支持一键切换总控大模型（Gemini / Antigravity Opus / Claude Code）；
- **跨机共享记忆与规则同步**：一条 `remember` 命令维护用户偏好与项目结论，自动同步多端 Agent 规则与共享记忆；
- **Linux 自动化任务中台**（基于开源底座 [`KKKKhazix/agent-autoloop`](https://github.com/KKKKhazix/agent-autoloop) v1.10.0 二次增强）：SQLite 任务台账与 DAG 依赖调度、Codex 后台领活开发、KVM 隔离 VM CPU 校验、独立双层审查（`挡上线` vs `建议`）、**Gemini 跨模型审查仲裁**、飞书交互卡片审批与超时一键恢复、PR 自动交付合入闭环。

---

## 1. 整体架构

```mermaid
flowchart TB
    U["开发者（Mac / 飞书）"] -->|"本地三模型协同"| C["collab/ CLI 工具链<br/>collab-dispatch · agy-ask · codex-worker"]
    U -->|"维护偏好与项目结论"| M["memory/ 共享记忆<br/>remember · publish_shared_memory · sync_agent_rules"]
    U -->|"下发需求 / 审批飞书卡片"| T[("hub/tasks.py<br/>SQLite 任务台账 + DAG")]

    T -->|"plan 规划单"| P["plan_worker.py<br/>Gemini / Claude 架构拆解"]
    T -->|"develop 开发单"| W["worker.py<br/>Codex 后台开发 + 自审修复"]
    W -->|"审阅分歧仲裁"| A["gemini_arbiter.py / gemini_bridge.py<br/>OVERRIDE_OK 放行 / MUST_FIX 发飞书卡"]
    W -->|"隔离 CPU 校验"| VM["vm-ci-poll.py<br/>临时 KVM 虚拟机跑单测"]
    VM -->|"提交草稿 PR"| D["delivery-autofix.ts + autofix.py<br/>独立审查 · 自动修复 · Owner 放行合入"]
    D -->|"合入后核验 & 额度恢复"| CRON["post_merge_verify.py · cron_quota_resume.py<br/>cron_neat_freak_check.py"]
```

---

## 2. 目录结构

| 目录 | 核心作用 | 适用场景 |
| :--- | :--- | :--- |
| [`collab/`](collab/) | 本地三模型协同 CLI：`collab-dispatch`、`agy-ask`、`codex-worker` | **推荐最先上手**，单机 5 分钟即可用 |
| [`memory/`](memory/) | 跨机动态记忆维护与规则同步：`remember`、`remember.py`、`shared_memory.py`、`publish_shared_memory.py`、`sync_agent_rules.py`、`shared-memory-windows.ps1` | 多端（Mac / Linux / Windows）保持统一偏好与项目结论 |
| [`hub/`](hub/) | Linux 自动化研发中台增强套件：任务台账、后台 Worker、跨模型仲裁、KVM VM 巡检、PR 自动修复与交付、额度自动恢复、合入后核验 | 有一台常开 Linux 机器，希望 Agent 7×24 后台领活提 PR |
| [`configs/`](configs/) | 脱敏配置模板：`collab-config.example.json`、`hub-env.example.env` | 复制后按需填入自己的模型路径、仓库与 GitHub 身份 |
| [`skills/`](skills/) | 配套 Agent Skills 模板：`multi-model-collab`、`autoloop-ops` | 放进 `~/.gemini/config/skills/` 或 `~/.claude/skills/` 即插即用 |
| [`scripts/`](scripts/) | `install-local.sh`（本地一键安装 CLI）、`sanitize_check.py`（隐私与语法静态检查） | 安装与提交前自检 |

---

## 3. 快速上手（分两档，按需启用）

### 第一档：10 分钟启用「本地三模型协同 CLI」（无需 Linux 服务器）

#### 前置条件
- Python 3.9+（macOS / Linux 均可）
- 按需安装本地 CLI：
  - **Codex CLI**（用于严谨开发/排错/审查）：已登录 `codex`
  - **Antigravity CLI (`agy`)**（用于 Gemini / Opus 规划与文案）：已登录 `agy`
  - **Claude Code CLI**（可选）：订阅后随时接入

#### 安装步骤
```bash
git clone https://github.com/<your-github>/autoloop-hub.git
cd autoloop-hub
bash scripts/install-local.sh
```

脚本会自动：
1. 将 `collab/collab-dispatch`、`collab/agy-ask`、`collab/codex-worker` 链接到 `~/.local/bin/`；
2. 复制 `configs/collab-config.example.json` 到 `~/.agent-autoloop/collab-config.json`（不覆盖已有文件）。

#### 修改本地配置
编辑 `~/.agent-autoloop/collab-config.json`，把各模型的 `bin` 路径改为你本机的实际路径（可用 `which agy codex claude` 查看），然后检查状态：
```bash
collab-dispatch status
```

#### 日常高频命令
```bash
# 1. 双模型并行规划 + 总控交叉合稿（Gemini 架构 + Codex 排雷 -> Coordinator 合并）
collab-dispatch plan --file context.md --cwd /path/to/repo --save-dir ./out "设计 XXX 模块"

# 2. 严谨后端开发 / 排错 / 分级代码审查（默认高推理，加 --xhigh 开最高档）
collab-dispatch work --cwd /path/to/repo "实现 XXX 功能并补齐单测"
collab-dispatch review --cwd /path/to/repo --xhigh "严格审查当前分支改动"
codex-worker --mode debug --cwd /path/to/repo "定位 XXX 报错根因"

# 3. 文案 / PPT / 项目书保真润色
collab-dispatch copy --file draft.md "面向技术评审，简洁客观"
collab-dispatch ppt --file results.md "10 页答辩 PPT 大纲"

# 4. 一键切换总控大模型（agy_gemini / agy_opus / claude_cli）
collab-dispatch switch-coordinator agy_opus
```

---

### 第二档：进阶部署「Linux 自动化研发中台 + 共享记忆」

如果你有一台常开 Linux 机器，可以配合开源底座 [`KKKKhazix/agent-autoloop`](https://github.com/KKKKhazix/agent-autoloop) 跑通 7×24 后台开发、KVM 隔离测试与 PR 自动交付。

#### 前置条件
- 在 Linux 机器上先按上游 [`KKKKhazix/agent-autoloop`](https://github.com/KKKKhazix/agent-autoloop) 文档安装基础版（`~/.agent-autoloop/app/`、`gh` CLI 已登录、Node 22+/24、可选飞书机器人与 KVM 隔离 VM）；
- 参考 [`configs/hub-env.example.env`](configs/hub-env.example.env) 准备你的个人配置。

#### 部署增强脚本
1. 将 `hub/` 和 `memory/` 下的脚本复制到 Linux 机器的 `~/.agent-autoloop/bin/`；
2. 在脚本中将以下占位符替换为你自己的信息（**切勿提交真实信息到公共仓库**）：
   - `<your-github>/<your-repo>`：你的目标 GitHub 仓库白名单；
   - `<your-name>` 与 `<your-id>+<your-github>@users.noreply.github.com`：你的 GitHub 署名身份；
   - `TRUSTED_OWNER_IDS`（`hub/delivery-autofix.ts`）：你的 GitHub 数字用户 ID（可通过 `gh api user --jq .id` 获取）；
   - `<linux-user>@<linux-host>`：你的 Linux 主控机 SSH 地址（Mac 端配置环境变量 `export AUTOLOOP_LINUX_SSH=<linux-user>@<linux-host>` 后即可直接用 `remember` 远程维护共享记忆）。
3. 将 `skills/multi-model-collab/SKILL.md` 和 `skills/autoloop-ops/SKILL.md` 复制到你的 Agent Skills 目录（如 `~/.gemini/config/skills/` 或 `~/.claude/skills/`），按需替换其中的机器地址与仓库名。

#### 中台核心增强亮点
- **任务台账与 DAG 调度（`hub/tasks.py`、`hub/worker.py`）**：支持 `plan` / `develop` 任务类型、`priority 0–3`、`depends_on` 依赖解锁、超时自动保护（`MODEL_TIMEOUT=900s` + 飞书一键恢复卡）、最多 3 轮定向修审；
- **Gemini 跨模型审查仲裁（`hub/gemini_arbiter.py` + `hub/worker.py`）**：当候选提交多次触发审查僵局时，自动由跨模型仲裁区分“真实阻断缺陷（`MUST_FIX`）”与“边缘吹毛求疵（`OVERRIDE_OK`）”，减少对人的打扰；
- **独立 PR 交付与自动修复（`hub/delivery-autofix.ts`、`hub/autofix.py`、`hub/vm-ci-poll.py`）**：给 PR 打上 `deliver` 标签即自动跑隔离 KVM CPU 校验（`isolated-vm-cpu`）与独立审查（`agent-review`），支持仓库 Owner `delivery-owner/<PR>` 放行与安全自动修复；
- **动态共享记忆与规则同源（`memory/remember.py`、`memory/sync_agent_rules.py`、`memory/publish_shared_memory.py`）**：自动拦截敏感信息/私有路径，一键把用户偏好与项目结论同步到多台机器。

---

## 4. 安全与自检

在修改或二次分发本仓库前，务必运行内置的隐私与语法守卫：

```bash
python3 scripts/sanitize_check.py
```

该脚本会检查：
1. 所有 `.py` 与 `collab/` 脚本的 Python 语法（`py_compile`）；
2. 全仓库是否误包含内网/Tailscale IP、个人绝对路径、真实 Token/API Key 或飞书会话 ID。

---

## 5. 致谢与说明

- 本仓库的后台事件调度、看板与 PR 交付底座基于开源项目 [`KKKKhazix/agent-autoloop`](https://github.com/KKKKhazix/agent-autoloop)（v1.10.0），在其之上进行了多模型协同 CLI、跨模型仲裁、共享记忆同步与工程稳定性二次增强。
- 仓库内所有配置、脚本与技能模板均已完成全量脱敏，不包含任何私有凭据、内网地址或业务数据。
