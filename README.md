# Autoloop Hub · 多模型协同与 Agent 自动化中台

> **人的注意力是最宝贵的资产。**
> 同时开 3–5 个聊天窗口催不同 AI 干活，人很快就会变成给 AI 打工的“人工消息中转站”。
> 这套工具的核心目标只有一句话：**把多模型各放回最擅长的位置，把日常流程自动化，让人只出现在「提需求」和「最后拍板（批奏折）」两个节点。**

---

## 一、为什么不靠单一模型？（御三家性格公式）

每个大模型都有明显“偏科”，多模型协同本质上是**管理学问题**：搞清楚每个模型的性格，放在最合适的位置上。

| 角色定位 | 推荐模型 / 工具 | 性格特点（强项 + 短板） | 在本套系统里干什么 |
| :--- | :--- | :--- | :--- |
| **总调度（大管家）** | Claude Opus（或 Antigravity 内置 Opus / Gemini 平替） | 理解半截话能力强、架构与前端审美在线；偶尔偷懒漏边界 | 听懂人的需求、拆任务、派活给下属、验收 diff 并向人汇报 |
| **独立军师 / 文案** | Gemini（`agy-ask`） | 沟通舒服、有灵性、全局规划与文案结构极佳；细节执行偏粗心 | **背靠背独立出方案**（不喂主控草稿防回声室）、润色汇报/PPT、审查僵局仲裁 |
| **硬核后端 / 铁面审查** | GPT / Codex（`codex-worker`） | 后端、算法、查修 Bug、找边界漏洞极强；沟通较生硬 | 接口定死的独立模块开发、只读排障、**分级代码审查**（只拦真错，不挑风格） |

> **没订全三家也能用！**
> 哪怕你现在只有 1–2 个模型（比如只有 Antigravity，或只有 Codex + Claude），`scripts/setup.py` 会自动探测你电脑上实际装了什么，只启用可用模型并自动选好默认大管家；以后新订了模型，一条命令 `collab-dispatch switch-coordinator <provider>` 就能无痛换帅。

---

## 二、电脑环境彻底解耦（什么电脑都能用）

每个人的电脑、系统和机器数量都不一样，因此本仓库把**「电脑环境」与「协作逻辑」完全拆开**：

| 解耦维度 | 你可能的情况 | 本仓库如何自动适配 |
| :--- | :--- | :--- |
| **操作系统（客户端 & 中台）** | **Windows / macOS / Linux / WSL2**<br>（中台不限 Linux，三端都能当主控机） | `scripts/setup.py` 纯 Python 跨平台安装；`hub/hub_config.py` 统一封装跨平台文件锁（POSIX `fcntl` / Windows `msvcrt`）、`PATH` 解析与系统临时目录，零硬编码路径 |
| **机器拓扑** | **单机模式**（只有 1 台主力机）<br>**多机模式**（主力机 + 任意系统常驻中台） | `remember` 未配置 `AUTOLOOP_HUB_SSH` 时自动走本地模式；`publish_shared_memory.py` 未配置 `~/.agent-autoloop/nodes.json` 时自动只更新本机，**单机零报错** |
| **个人代码仓库与规则** | 每个人仓库路径、高危文件、测试命令不同 | 全部抽离至 `~/.agent-autoloop/hub-config.json`（`allowed_paths` / `blocked_paths` / `high_risk_paths` / `forbidden_files` / `verify_commands`），代码里零个人项目硬编码 |
| **已装模型与 Agent** | 任意 1/2/3 家订阅组合 | 自动扫描 `PATH` 与常见目录生成 `collab-config.json`；`sync_agent_rules.py` 默认只同步本机已安装工具的配置文件，不强行建空目录 |

---

## 三、30 秒上手：直接交给你的 Agent 装（推荐）

不用自己一行行抄命令、也不用管自己是 Mac 还是 Windows。把仓库克隆下来（或直接把下面这段话发给你的 **Claude Code / Antigravity / Codex / Cursor**）：

> **复制这段提示词发给你的 Agent：**
>
> 「请先克隆（或打开）`autoloop-hub` 仓库，完整阅读里面的 `README.md` 和 `INSTALL.md`。先运行 `python3 scripts/setup.py --json` 探测我这台电脑的环境，用人话告诉我发现了哪些可用工具，问我确认是单机用还是多机用、要不要同步通用规则，然后再照着装好并做一次真实试跑。跑通以后，问问我平时最想自动化或让双模型把关的一件事，帮我配好第一条规则。」

### 如果你想手动装（2 条命令）

```bash
git clone <this-repo-url> autoloop-hub
cd autoloop-hub
python3 scripts/setup.py          # 自动探测 OS 与本机 CLI，生成配置并安装命令
collab-dispatch status            # 核对本机已点亮的模型与默认大管家
```

---

## 四、核心配置 + 逐句“人话翻译”

### 1. 多模型调度配置：`~/.agent-autoloop/collab-config.json`

安装脚本会自动按你电脑的真实路径生成这份文件（模板见 `configs/collab-config.example.json`）：

```json
{
  "roles": {
    "coordinator": "agy_gemini",
    "strategist_copy": "agy_gemini",
    "rigorous_executor": "codex_local"
  },
  "providers": {
    "agy_gemini": { "kind": "agy", "bin": "agy", "model": "gemini-4-neon-high", "enabled": true },
    "codex_local": { "kind": "codex", "bin": "codex", "model": "gpt-6.2-sol", "effort": "high", "enabled": true },
    "claude_cli": { "kind": "claude", "bin": "claude", "model": "opus", "enabled": false }
  }
}
```

**翻译成人话就是：**
- `roles` 管**岗位分工**：平时谁当总指挥（`coordinator`）、谁当军师改文案（`strategist_copy`）、谁干硬核开发和代码审查（`rigorous_executor`）。
- `providers` 管**具体工具在哪、开没开**：路径可以是命令名（如 `"codex"`），也可以是完整路径；还没订阅的模型把 `enabled` 设为 `false`，随时订阅随时开。
- 以后订阅了 Claude Code，不用改代码，运行 `collab-dispatch switch-coordinator claude_cli` 一行切大管家。

### 2. 多端共享规则与「先问清单」：`~/.agent-autoloop/shared-rules.md`

模板见 `configs/shared-rules.example.md`，改完运行 `python3 ~/.agent-autoloop/bin/sync_agent_rules.py` 即可同步到本机已安装的 `CLAUDE.md` / `AGENTS.md` / `GEMINI.md`：

- **先问清单（Ask-first List）**：只把**删数据、停服、花钱、对外发消息、改主线方向、动密钥/权限**放进“必须先请示”；**清单之外直接查清、改全、实测、交结果**，彻底告别 Agent 走一步问一句“要不要继续”。
- **纠偏升级阶梯（防“屎山”）**：
  1. 能机械拦截的，优先在当次 PR 固化成**单元测试 / 类型检查 / 静态守卫**（报错写清改法）；
  2. 能靠结构防错的，调整接口或目录让错误写不出来；
  3. 文字规则只做兜底，一旦被自动检查完全守住，就把旧文字删掉。
- **决策记忆**：把「已定的事（带日期与原话）」和「定了不做的事」记进记忆或仓库文档，避免 Agent 反复弹窗打扰你。

---

## 五、第一天就能抄的 4 个实战场景

### 场景 1：大方案背靠背并行规划（防单一模型盲区）
```bash
collab-dispatch plan --file docs/spec.md "给这个需求出架构方案与风险边界"
```
Gemini 独立出方案（不看别人草稿）+ Codex 独立抓边界漏洞与实现风险，大管家汇总后再给你拍板。

### 场景 2：提 PR 前让 Codex 做“分级代码审查”
```bash
# 普通改动用默认 high 推理
codex-worker --mode review --cwd . "只读审查当前 git diff，严格区分挡上线与建议"

# 涉及资金、权限、数据防泄漏等高危文件，一键升档 xhigh
codex-worker --mode review --xhigh --cwd . "高危合同与安全审查"
```
只拦会算错结果、丢数据、越权或崩溃的**真错**，不拿代码风格浪费你的注意力。

### 场景 3：跨会话/跨端共享记忆（单机开箱即用，多机自动广播）
```bash
remember profile add "回复默认简明中文，先给结论再给细节"
remember project add my-app "后端测试统一用 pytest -q，禁止跳过集成测试"
remember list
```
- **单机用户**：直接读写本机记忆，零额外依赖。
- **多机用户**：设置环境变量 `AUTOLOOP_HUB_SSH=user@your-hub`（Windows OpenSSH / macOS / Linux 均可）并在中台配置 `~/.agent-autoloop/nodes.json`，一条命令自动广播同步到所有登记设备。

### 场景 4：进阶 24 小时常驻自动化中台（Windows / macOS / Linux 全适配，可选）
无论你用的是 **Windows 电脑、Mac Mini 还是 Linux 服务器**，都可以搭配开源内核 [`KKKKhazix/agent-autoloop`](https://github.com/KKKKhazix/agent-autoloop) 与本仓库 `hub/` 脚本，在 `~/.agent-autoloop/hub-config.json` 里填上你自己的仓库与规则，即可跑通无人值守闭环：
- **事件驱动**：GitHub Issue/PR、定时巡检（Windows 任务计划程序 / macOS `launchd` / Linux `cron` 均可）自动触发，无新事件零 Token 消耗；
- **PR 自动交付**：Codex 分级审查（命中 `high_risk_paths` 自动升档 `xhigh`）→ 退回自动修复（`autofix.py`）→ 僵局由 Gemini 跨模型仲裁（`gemini_arbiter.py`）→ 合入后自动跑 `verify_commands` 核实（`post_merge_verify.py`）；
- **安全护栏**：有界重试、额度耗尽自动挂起并在刷新后恢复（`cron_quota_resume.py`），绝不无限烧钱死循环。

---

## 六、仓库目录一览

```text
autoloop-hub/
├── README.md                    # 本文档（理念、解耦设计、上手指南）
├── INSTALL.md                   # 写给 Agent 的自动探测与安装说明书
├── collab/                      # 本机多模型协作 CLI（跨平台）
│   ├── collab-dispatch          # 动态路由 / 并行规划 / 一键切换大管家
│   ├── agy-ask                  # Gemini / Opus 独立规划、文案、PPT、项目书
│   └── codex-worker             # Codex 后端开发、排障、分级审查（high/xhigh）
├── memory/                      # 共享记忆与多端规则同步（单机/多机自适应）
│   ├── remember                 # 统一入口（有 SSH 走中台，无 SSH 走本地）
│   ├── remember.py              # 记忆 CRUD 与修订管理
│   ├── shared_memory.py         # 记忆编译与本地安装
│   ├── publish_shared_memory.py # 本地发布 + 按 nodes.json 可选多机广播
│   ├── sync_agent_rules.py      # 多端规则同步（自动按本机已装 Agent 筛选）
│   └── shared-memory-windows.ps1
├── hub/                         # 进阶：全平台中台自动化脚本（Windows / macOS / Linux）
│   ├── hub_config.py            # 统一读取 hub-config.json + 跨平台文件锁与路径解析
│   └── ...                      # 任务调度、PR 审查/修复、Gemini 仲裁、合入核实、额度恢复
├── configs/                     # 脱敏配置模板（复制后按本机环境与项目填写）
│   ├── collab-config.example.json
│   ├── hub-config.example.json  # 个人仓库、白名单、高危审查路径、合入核实命令
│   ├── shared-rules.example.md  # 多端共享规则与先问清单模板
│   ├── nodes.example.json       # 可选：多机同步节点清单
│   └── hub-env.example.env
├── skills/                      # 可直接导入 Agent 的技能说明（SOP）
│   ├── multi-model-collab/SKILL.md
│   └── autoloop-ops/SKILL.md
└── scripts/
    ├── setup.py                 # 跨平台环境探测与一键安装器
    ├── install-local.sh         # macOS/Linux 快捷入口（调用 setup.py）
    └── sanitize_check.py        # 提交前防泄露 + Python 语法全量校验
```

---

## 七、提交前安全自检

如果你基于本仓库做二次定制或分享给他人，推送前务必运行：

```bash
python3 scripts/sanitize_check.py
```

自动检查全部 Python 脚本语法，并拦截私网/Tailscale IP、本机绝对路径、个人账号与 Token/密钥，确保 **0 语法错误、0 敏感泄露**。

---

## 致谢与灵感来源

- 自动化中台内核与“极简内核 + 万物皆插件 + 交给 Agent 安装”的工程范式致敬开源项目 [**`KKKKhazix/agent-autoloop`**](https://github.com/KKKKhazix/agent-autoloop) 与数字生命卡兹克的多模型协同实践分享。
- 本仓库在其理念之上，整理了跨平台多模型本地调度 CLI、单机/多机自适应共享记忆与规则同步，以及一套可按需裁剪的实战中台脚本。
