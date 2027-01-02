# Autoloop Hub · 全平台多模型协同与 Agent 自动化中台

> **人的注意力是最宝贵的资产。**
> 当你同时开 3–5 个 AI 聊天窗口，一边催这个写代码、一边让那个改方案、再手动把报错贴给第三个查 Bug 时，其实不是 AI 在给你打工，而是你在给 AI 当“人工消息中转站”。
>
> 这套系统的核心目标只有一句话：
> **把每个模型放回它最擅长的位置，把重复流程自动化，把电脑环境与个人项目彻底解耦，让人只出现在「提需求」和「最后拍板（批奏折）」两个节点。**

---

## 一、从“聊天式”到“中台式”：这套系统解决什么问题？

| 维度 | 传统聊天式用法 | Autoloop Hub 中台用法 |
| :--- | :--- | :--- |
| **启动方式** | 人是一切的起点，不开窗口就不干活 | 支持手动一键协同，也支持 PR/Issue/定时事件自动触发 |
| **模型使用** | 单一模型包打天下，遇到偏科反复返工 | **总调度 + 独立军师 + 硬核执行/铁面审查**各司其职 |
| **人类介入点** | 每走一小步就被追问“要不要继续” | **先问清单**明确红线：清单外直接做完实测，只在关键节点请示 |
| **电脑与环境** | 换一台电脑或换系统就满屏报错 | **Windows / macOS / Linux 全适配**，单机/多机自动切换 |
| **记忆与规则** | 换个工具或新开对话就要把偏好重新说一遍 | 共享记忆 + 多端规则自动同步，记住「已定的事」和「定了不做的事」 |

### 全景工作流架构

```mermaid
flowchart LR
    U["人类：提需求 / 最后拍板"] --> C["总调度 Coordinator<br/>(Claude / Opus / Gemini)"]
    E["外部信号（可选）<br/>GitHub PR · Issue · 定时巡检"] --> C

    C -->|"1. 背靠背独立规划（不喂草稿）"| G["军师 / 文案<br/>Gemini (agy-ask)"]
    C -->|"2. 接口定死的硬核开发 / 排障"| X["硬核执行 / 铁面审查<br/>Codex (codex-worker)"]
    G -->|"方案对比 & 文案润色"| C
    X -->|"代码 Diff & 分级审查结论"| C

    X -.->|"审查僵局"| A["跨模型仲裁<br/>(gemini_arbiter)"]
    A -->|"MUST_FIX / OVERRIDE_OK"| C

    C -->|"命中先问清单 / 最终验收"| U
    C <-->|"读写偏好与项目结论"| M["共享记忆 & 多端规则层<br/>remember · shared-rules.md"]
```

### 三层协同分工：实时摇人 / 交接白板 / 后台流水线

仓库里的工具不是互相替代，而是按**“干活中 / 交接班 / 无人值守”**拆成三层：

| 层次 | 对应能力 | 像什么 | 解决什么问题 |
| :--- | :--- | :--- | :--- |
| **1. 实时协作层** | `agy-ask` / `codex-worker` / `collab-dispatch` | **同步对讲机（当场摇人）** | 正在交互窗口里干活，**立刻**让 Gemini 背靠背出方案、或让 Codex 查 Bug / 审 diff；单次同步调用，问完即止，不负责跨天记进度 |
| **2. 跨端状态层** | GitHub `agent-handoff` Issue + `.github/workflows/handoff-sync.yml` | **挂在仓库里的公共白板** | 补齐**多端交互窗口之间**以及**交互端 ↔ 后台中台之间**的断层；由 GitHub 原生 Actions 驱动（0 额度、不依赖常驻中台），PR 创建/合入自动留痕，多端 AI 接手前读板、跑完里程碑写回同一张 Issue |
| **3. 后台流水线层** | Autoloop 中台（`tasks.db` / `worker.py` / `autofix.py`） | **24h 无人值守工厂** | 合盖离开后按任务队列自动写代码、跑隔离校验、开 PR、分级审查/修复、僵局仲裁与合入巡检 |

> **共享记忆（`remember`）vs 仓库交接板（`agent-handoff`）**：`remember` 只存跨项目的**长期偏好、红线与全局规则**；具体仓库的高频进展、最新 SHA、实验结果与下一棒待决策项写在仓库自己的 `agent-handoff` Issue 里，既不撑爆记忆，又让单机/多机/后台所有 Agent 共用同一份真相。

---

## 二、御三家性格公式：为什么不靠单一模型？

多模型协同本质上是**管理学问题**——搞清楚每个模型的“性格”，放在最合适的位置上，扬长避短：

| 岗位 | 推荐模型 / 工具 | 性格公式（强项 + 短板） | 在本套系统里的职责 |
| :--- | :--- | :--- | :--- |
| **总调度（大管家）** | **Claude Code（默认首选）**；未安装时可自动回落 Antigravity Opus / Gemini | 理解半截话能力强、架构与前端审美在线；偶尔偷懒漏边界 | 听懂人的真实意图、拆解任务、派活给下属、验收 diff 并用“人话”汇报 |
| **独立军师 / 文案** | Gemini（`agy-ask`） | 沟通舒服、有灵性、全局规划与文档/PPT 结构极佳；细节执行偏粗心 | **背靠背独立出方案**（不喂主控草稿防回声室）、润色汇报与项目书、审查僵局仲裁 |
| **硬核后端 / 铁面审查** | GPT / Codex（`codex-worker`） | 后端、算法、查修 Bug、找边界漏洞极强；沟通较生硬 | 接口定死的独立模块开发、只读排障、**分级代码审查**（只拦真错，不挑风格） |

> **没订全三家也能直接用！**
> 哪怕你目前只有 1 个或 2 个模型（例如只有 Antigravity，或只有 Codex + Claude），运行 `python3 scripts/setup.py` 会自动扫描你电脑上实际安装了什么，只点亮可用模型并自动选定大管家；以后新订了模型，一条 `collab-dispatch switch-coordinator <provider>` 即可无痛换帅。

---

## 三、全平台 & 个人项目彻底解耦（对号入座）

每个人的电脑系统、订阅情况、机器数量、代码仓库和团队规范都不同，因此本仓库把**“电脑环境”与“个人项目”完全抽离出代码**：

| 解耦维度 | 你可能的情况 | 本仓库如何自动适配 |
| :--- | :--- | :--- |
| **操作系统（客户端 & 中台）** | **Windows / macOS / Linux / WSL2**<br>（中台不限 Linux，三端都能当主控机） | `scripts/setup.py` 纯 Python 跨平台安装；`hub/hub_config.py` 统一封装跨平台文件锁（POSIX `fcntl` / Windows `msvcrt`）、`PATH` 解析与系统临时目录，零硬编码路径 |
| **机器拓扑** | **单机模式**（只有 1 台主力机）<br>**多机模式**（主力机 + 任意系统常驻中台） | `remember` 未配置 `AUTOLOOP_HUB_SSH` 时自动走本地模式；`publish_shared_memory.py` 未配置 `~/.agent-autoloop/nodes.json` 时自动只更新本机，**单机零报错** |
| **个人代码仓库与规则** | 每个人仓库路径、高危文件、测试命令不同 | 全部抽离至 `~/.agent-autoloop/hub-config.json`（`allowed_paths` / `blocked_paths` / `high_risk_paths` / `forbidden_files` / `verify_commands`），代码里零个人项目硬编码 |
| **已装模型与 Agent** | 任意 1/2/3 家订阅组合 | 自动扫描 `PATH` 与常见目录生成 `collab-config.json`；`sync_agent_rules.py` 默认只同步本机已安装工具的配置文件，不强行建空目录 |

### 4 种常见使用姿势（按需渐进，不用一步到位）

| 你的现状 | 推荐起步方式 | 需要配置的文件 |
| :--- | :--- | :--- |
| **A. 只有 1 台电脑 + 1–2 个模型** | 单机极速版（5 分钟跑通多模型 CLI + 本地记忆） | 运行 `setup.py` 自动生成，几乎零手改 |
| **B. 1 台主力机 + 订齐多家模型** | 单机满血版（双模型并行规划 + Codex 分级审查 + 三端规则同步） | `collab-config.json` + `shared-rules.md` |
| **C. 主力机 + 闲置电脑（Win/Mac/Linux 均可）** | 24h 无人值守中台版（PR 自动审查/修复/仲裁 + 合入核实） | 额外填写 `hub-config.json` + 接入 `agent-autoloop` |
| **D. 多台设备切换办公（家/公司/服务器，可选）** | 跨机共享记忆与规则同步版（按需叠加 `optional/syncbox/` 非代码文件同步） | 额外设置 `AUTOLOOP_HUB_SSH` + `nodes.json`（可选 `optional/syncbox/`） |

---

## 四、30 秒上手：直接交给你的 Agent 装（推荐）

不用自己一行行抄命令、也不用管自己是 Windows、macOS 还是 Linux。把仓库克隆下来后，直接把下面这段话发给你的 **Claude Code / Antigravity / Codex / Cursor**：

> **复制这段提示词发给你的 Agent：**
>
> 「请先打开 `autoloop-hub` 仓库，完整阅读里面的 `README.md` 和 `INSTALL.md`。先运行 `python3 scripts/setup.py --json`（Windows 可用 `py -3`）探测我这台电脑的环境，用人话告诉我发现了哪些可用工具，问我确认是单机用还是多机用、要不要同步通用规则，然后再照着装好并做一次真实试跑。跑通以后，问问我平时最想自动化或让双模型把关的一件事，帮我配好第一条规则。」

### 如果你想手动安装（3 条命令）

```bash
git clone <this-repo-url> autoloop-hub
cd autoloop-hub
python3 scripts/setup.py          # Windows 可用 py -3 scripts/setup.py；自动探测 OS 与本机 CLI
collab-dispatch status            # 核对本机已点亮的模型、路径与默认大管家
```

---

## 五、三份核心配置 + 逐句“人话翻译”

运行 `scripts/setup.py` 后，会在 `~/.agent-autoloop/` 下自动为你生成 3 份可自由编辑的本地配置（均与代码解耦，互不覆盖）：

### 1. 多模型调度配置：`~/.agent-autoloop/collab-config.json`

```json
{
  "roles": {
    "coordinator": "claude_cli",
    "strategist_copy": "agy_gemini",
    "rigorous_executor": "codex_local"
  },
  "providers": {
    "claude_cli": { "kind": "claude", "bin": "claude", "model": "opus", "enabled": true },
    "agy_gemini": { "kind": "agy", "bin": "agy", "model": "gemini-4-neon-high", "enabled": true },
    "codex_local": { "kind": "codex", "bin": "codex", "model": "gpt-6.2-sol", "effort": "high", "enabled": true }
  }
}
```

**翻译成人话就是：**
- `roles` 管**岗位分工**：平时谁当总指挥（`coordinator`）、谁当军师改文案（`strategist_copy`）、谁干硬核开发和代码审查（`rigorous_executor`）。
- `providers` 管**具体工具在哪、开没开**：路径可以是命令名（如 `"codex"`），也可以是自动探测出的完整路径；还没订阅的模型设为 `"enabled": false` 即可。
- 默认由 **Claude Code（`claude_cli`）** 担任大管家；若本机未安装 Claude，运行 `setup.py` 会自动回落到 `agy_gemini` / `codex_local`，也可随时通过 `collab-dispatch switch-coordinator <provider>` 一行换帅。

### 2. 项目与中台策略配置：`~/.agent-autoloop/hub-config.json`

```json
{
  "owner": "<your-github>",
  "owner_id": 0,
  "default_repo": "<your-github>/<your-repo>",
  "repos": {
    "<your-github>/<your-repo>": {
      "allowed_paths": ["src/**", "tests/**", "docs/**", "README.md"],
      "blocked_paths": [".env", ".env.*", "*.pem", "*.key", "*.pt", "*.ckpt"],
      "high_risk_paths": ["src/auth/**", "src/billing/**", "configs/production*.json"],
      "forbidden_files": [],
      "pinned_files": {"configs/approved.json": "<sha256>"},
      "vm_profile": "",
      "verify_commands": ["pytest -q"],
      "memory_doc": "project.md"
    }
  }
}
```

**翻译成人话就是：**
- `allowed_paths` / `blocked_paths`：给自动开发和自动修复划好**电子围栏**——哪些目录允许 AI 改，哪些文件（密钥、环境变量、大模型权重）碰都不许碰。
- `high_risk_paths`：**分级审查升档清单**——普通文件默认 `high` 档审查省额度，一旦 PR 改到了鉴权、计费、生产配置等高危路径，自动升档 `xhigh` 深度审查。
- `forbidden_files` / `verify_commands`：PR 合入 `main` 后，`post_merge_verify.py` 自动拉取最新主干，检查有没有违规文件、跑一遍你的测试命令，**全绿静默零打扰，失败才告警**（同一提交的同一失败只告警一次）。
- `pinned_files`：已获批准的红线文件按 SHA-256 锁定——文件存在本身不算违例，只有内容偏离批准哈希或被删除才告警，避免已批准文件在之后每个提交上反复误报。
- `vm_profile`：隔离 VM CPU 检查用哪套命令（`vm-ci.py --profile`），默认取仓库名；`vm-ci-poll.py --repo owner/repo` 每个仓库各配一条定时规则。
- `codex_provider` / `selfheal_repo`（可选）：支持为所有中台 Codex worker 与 `delivery` 审查统一透传自定义 OpenAI 兼容网关（仅通过环境变量名引用 API Key，不落盘明文密钥），以及指定 Tier-2 异常自愈 PR 的目标仓库。
- `notifications.attention_only`（可选，环境变量 `AUTOLOOP_ATTENTION_ONLY_FEISHU=1|0` 优先级高于配置）：设为 `true` 后，常规 PR 提交、审查建议与合入汇报（`worker.py` / `delivery-autofix.ts`）静默留档供修复 AI 与值班主管处理，飞书仅推送真正需要主人投入注意力的 `ask` 决策卡与告警。

### 3. 多端共享规则与「先问清单」：`~/.agent-autoloop/shared-rules.md`

编辑完运行 `python3 ~/.agent-autoloop/bin/sync_agent_rules.py`，自动同步到你本机已安装的 `CLAUDE.md` / `AGENTS.md` / `GEMINI.md`：

- **先问清单（Ask-first List）**：只有**删数据、停服、花钱、对外发消息、改产品/实验主线方向、新建或轮换密钥、修改权限**必须先请示；**清单之外直接查清、改全、实测、交结果**，绝不走一步问一句“要不要继续”。
- **纠偏升级阶梯（防“屎山”）**：
  1. **能机械拦截的写成检查**：每次被你纠正或审查退回，优先在当次 PR 固化为单元测试、类型检查或静态守卫（报错写清改法），严禁靠删测试过关；
  2. **能靠结构防错的改结构**：调整接口或目录边界，让错误写法从根本上写不出来；
  3. **文字规则只作兜底**：只写做什么/不做什么，不堆事故流水账；一旦被自动检查守住，就删掉对应文字。
- **决策记忆**：把「已定的事（带日期与原话）」和「定了不做的事」沉淀进记忆或文档，防止 Agent 反复弹窗确认已经拍过板的事。

---

## 六、第一天就能抄的 6 个实战场景

### 场景 1：大方案背靠背并行规划（防一言堂与盲区）
```bash
collab-dispatch plan --file docs/spec.md "给这个需求出架构方案、里程碑与风险边界"
```
Gemini 独立出方案（不看别人草稿）+ Codex 独立抓边界漏洞与实现风险，大管家核对后合并给你拍板。

### 场景 2：提 PR 前让 Codex 做“分级代码审查”
```bash
# 普通改动用默认 high 推理（省 30%–50% 额度）
codex-worker --mode review --cwd . "只读审查当前 git diff，严格区分挡上线与建议"

# 涉及资金、权限、数据防泄漏等高危文件，一键升档 xhigh
codex-worker --mode review --xhigh --cwd . "高危合同与安全审查"
```
只拦会算错结果、丢数据、越权、泄露凭据或导致崩溃的**真错**，不拿代码风格浪费你的注意力。

### 场景 3：汇报、PPT、项目书与“人话文案”润色
```bash
agy-ask --copy --file docs/release-notes.md "改写成面向非技术用户的更新说明，只写发生了什么和要做什么"
agy-ask --ppt --file docs/progress.md "整理成 8 页阶段汇报 PPT 大纲"
agy-ask --proposal --file notes.md "起草一份带量化验收指标的项目书"
```
严格忠于原始事实与数字，绝不编造指标，缺失数据自动标 `[待补]`。

### 场景 4：复杂 Bug 根因深挖 & 独立后端模块派活
```bash
# 只读排障（不改文件、不提交，只找根因与最小复现）
codex-worker --mode debug --cwd . "定位并发写入偶尔丢状态的原因，并给出验证步骤"

# 接口已定死的独立模块开发（限制在当前目录，不 push）
codex-worker --mode dev --cwd . "按 docs/api.md 实现限流中间件及单元测试"
```

### 场景 5：跨会话 / 跨设备共享记忆（单机开箱即用，多机自动广播）
```bash
remember profile "回复默认简明中文，先给结论再给细节"
remember project "后端测试统一用 pytest -q，禁止跳过集成测试"
remember list
```
- **单机用户**：直接读写本机记忆，零额外依赖。
- **跨端异步交接板（0 额度、不依赖中台）**：将 [`.github/workflows/handoff-sync.yml`](.github/workflows/handoff-sync.yml) 复制到任意仓库并建 1 张带 `agent-handoff` 标签的开放 Issue，即可在每次 PR 创建/合入时由 GitHub Actions 自动追加标准化日志（标题、SHA、核心改动文件与摘要）；多端 Agent 接手前读该 Issue、跑完里程碑后用 `gh issue comment` 回复即可（详见 [`docs/agent-handoff-protocol.md`](docs/agent-handoff-protocol.md)）。
- **多机用户**：设置 `AUTOLOOP_HUB_SSH=user@your-hub`（Windows OpenSSH / macOS / Linux 均可）并在中台配置 `~/.agent-autoloop/nodes.json`，一条命令自动广播同步到所有登记设备。

### 场景 6：进阶 24 小时常驻自动化中台（Windows / macOS / Linux 全适配）
无论你用的是 **Windows 电脑、Mac Mini 还是 Linux 服务器**，都可以搭配开源内核 [`KKKKhazix/agent-autoloop`](https://github.com/KKKKhazix/agent-autoloop) 与本仓库 `hub/` 脚本，构建无人值守的工程闭环：
- **四项硬核保障（人话版）**：
  1. **挂起零消耗**：发完请示就“游戏存档”下班，不空轮询、不烧 Token，等你拍板后再读档接续原对话；
  2. **任务与事件账本**：本地 SQLite 任务台账（`tasks.db`），断电或网络抖动重启后不重跑、不漏单；
  3. **指令与数据分离**：外部 Issue/PR 评论作为证据输入，配合电子围栏（`allowed_paths` / `blocked_paths`）防越权修改；
  4. **有界重试与自动续跑**：审查退回最多有限轮自动修复（`autofix.py`），僵局触发 Gemini 跨模型仲裁（`gemini_arbiter.py`）；额度耗尽自动挂起并在刷新后恢复（`cron_quota_resume.py`），绝不无限烧钱死循环；网络抖动、GitHub TLS 断连、Codex 服务连不上、工作机被杀等基础设施故障不再停在台账等人点：任务按 10/30/60 分钟退避自动排回队列（最多 3 次，全程写入 history），预算用完才发带「继续任务」按钮的决策卡；每个需要人处理的暂停都必有卡片，不会静默卡死；
  5. **执行反哺规划闭环 & 人话推荐决策卡**：所有需要人工拍板的飞书/Lark 卡片统一 4 段排版（含具体越界路径/数量线索与 `（推荐）` 选项），后台轮询默认静音不刷屏；执行结果通过 **三级有界闭环（Re-plan Gate）** 按影响级别自动分流，避免每次小改动都重做全套双模型规划：

| 影响级别 | 触发条件（由执行回执 `PLAN_IMPACT:` / 验收证据判定） | 中台动作 |
| :--- | :--- | :--- |
| **L0 `none`（符合预期）** | 指标达标、接口未变、CI/VM 全绿 | **不重规划**，直接按原 DAG 推进下一个 `develop` 任务，仅同步摘要到台账与 README。 |
| **L1 `minor`（局部微调）** | 小接口签名变化、边界条件补充、不改核心主线 | **不开双模型大会**，由大管家（默认 Claude）读完 PR/结果后，直接微调下一条待办任务的 `goal` / `acceptance`。 |
| **L2 `major`（触发增量重规划）** | ① 关键验收/实验门禁未通过或大幅超预期；② 实作发现原设计假设不成立；③ 需改合同、预算或受保护文件 | **自动暂停下游依赖任务**，同时发一张「保持暂停 / 按原计划恢复下游」决策卡，通过 `python3 hub/tasks.py replan-brief <id>` 打包极短的 **Delta Brief**（原假设 vs 最新 SHA/实测结果 vs 受影响下游任务），触发 **大管家 + Gemini 并行增量重规划**（只答：留什么、改什么、砍/加什么）→ 你拍板后更新 `tasks.db` 再放行。 |
- **零 Token 定时巡检**（Windows 任务计划程序 / macOS `launchd` / Linux `cron` 均可）：
  - `post_merge_verify.py`：主干有新合入才拉取并跑验收命令，无新提交零开销直接退出；
  - `cron_neat_freak_check.py`：每周检查记忆长度、规则一致性与文档漂移，自动清理“历史包袱”；
  - `cron_pr_batch_claude_digest.py`：每合入 N 个 PR（默认 3 个）自动向当前开放的 `agent-handoff` Issue 发布脱敏英文批量审计摘要（配置路径 `~/.agent-autoloop/pr_batch_digest.json`，模板见 `configs/pr-batch-digest.example.json`，亦支持环境变量 `AUTOLOOP_DIGEST_REPOS` / `AUTOLOOP_DIGEST_BATCH_SIZE`）；
  - `cron_experiment_archive_guard.py`：每 15 分钟扫描已完赛实验目录（`*DONE*`，支持 JSONL 及纯 JSON），原子校验生成只读快照备份并在超期未归档时发一次性提醒（支持 `AUTOLOOP_WORK_DIR` / `AUTOLOOP_ARCHIVE_GRACE_SECONDS` / `AUTOLOOP_BIN`）；
  - `cron_watchdog.py`（**三级自愈闭环**）：每 10 分钟零 Token 巡检——① 自动同步最新 Codex 可用模型并重试 `delivery` / 任务台账中的瞬时网络与超时故障（Tier 1）；② 提取日志中命中中台代码的 Python `Traceback`，自动脱敏路径/内网 IP/Token 后按指纹 24h 去重排队自愈修复 PR（Tier 2，走三平台 CI + 独立审查）；③ 监控部署后 30 分钟运行期健康与各仓 `main` CI 回归，异常时自动回滚或自动排入 `git revert` 修复单（Tier 3）；
  - `scripts/safe_deploy_hub.py`（**金丝雀热更新与一键回滚**）：定时拉取 `main`，核验改动路径白名单、备份当前快照并覆盖更新线上脚本后执行 5 点金丝雀自检（语法、防泄露、隔离单测、`cron_watchdog.py --dry-run`）；金丝雀自检失败或超时自动按部署前快照恢复回滚并清理新增文件，亦支持 `--rollback` 一键回退。
- **Antigravity 侧边栏一体控制台（`apps/mcp-app/` v3.2）**：MCP App 插件，一屏整合「总览 & 路线图 / 三机拓扑 / 任务台账 / 飞书卡片实况与 0 Token 自动分析 / GitHub PR 进程与 `agent-handoff` 交接板 / 实验指标对比」；兼容 `agent-autoloop v1.13.1`（支持 `ops/delivery.json` 中 `check.follow_main: false` 防多 PR 互相作废、高/中/低三级风险清单、多仓并发轮询与限额修复），同时保留本仓库独有的 Gemini 跨模型仲裁与三级重规划闸门。

---

## 七、常用命令速查表

| 命令 | 作用 |
| :--- | :--- |
| `python3 scripts/setup.py --check` | 只读探测本机 OS、Python、PATH 与已安装 CLI |
| `python3 scripts/setup.py` | 跨平台安装 CLI、生成本机 `collab-config.json` / `hub-config.json` / `shared-rules.md` |
| `collab-dispatch status` | 查看当前大管家、可用 Provider 与真实可执行路径状态 |
| `collab-dispatch switch-coordinator <name>` | 一键切换大管家（如 `agy_opus`、`agy_gemini`、`claude_cli`） |
| `collab-dispatch plan "需求"` | 并行触发 Gemini 规划 + Codex 审视 |
| `agy-ask [--plan\|--review\|--copy\|--ppt\|--proposal] [--ssh <host>]` | 调用 Gemini / Opus 做规划、评审、润色、PPT 或项目书（单机默认，加 `--ssh` 跨机，`--local` 强制本地） |
| `codex-worker --mode [review\|debug\|plan\|dev] [--ssh <host>] [--cwd '<dir>']` | 调用 Codex 做分级代码审查（支持 `--xhigh`）、排障、方案审视或独立开发（支持跨机 `--ssh`） |
| `python3 hub/tasks.py replan-brief <task-id>` | 基于上游 `major` 执行结果生成中性 Delta Brief，供双模型并行增量重规划 |
| `python3 hub/tasks.py resume-downstream <task-id>` | Delta Re-plan 确认原计划仍成立后，把因该上游 `major` 结果暂停的下游任务一次性放回队列 |
| `python3 hub/delivery-entry.py poll\|deliver [owner/repo]` | 同一入口服务 `hub-config.json` 里启用的任意仓库（每个仓库各配一条 poll/deliver 规则，无需复制包装脚本）；任务 PR 是否自动挂 `deliver`/`autofix` 由该仓库的 `auto_deliver_labels` 决定，PR 合入后台账自动转 `done` 并放行下游 |
| `python3 hub/gpu_worker.py` | GPU 实验车道：每 2 分钟一轮，持有 GPU 租约（`gpu_lease`，默认 `locks/gpu.lock`）时一次只跑一个 `kind: experiment` 任务；支持启动前磁盘/RAM/依赖预检（`run_preflight()`）、实验期间自动暂停非关键常驻服务并在 `finally` 恢复（`yield_gpu_services()`，如 5060 持久 Chrome/MCP）、按 `experiment_runners` 执行，常规批次可按策略自动验收（`should_auto_accept()`），终测进台账 `review` 等本人拍板；与规划/开发运行位互不阻塞 |
| `python3 hub/experiment_dag.py enqueue-pipeline\|summarize ...` | 声明式实验后半圈 DAG 管线：实验自动验收后按依赖触发下游评测、执行红线门禁并推送飞书对比卡 |
| `python3 hub/cron_watchdog.py [--dry-run]` | 零 Token 停摆看门狗与三级自愈入口：动态模型同步、Tier-1 瞬时自动重试、Tier-2 脱敏 Traceback 自愈排队、Tier-3 部署后 30 分钟自动回滚及合入后 `main` CI 回归自动排入 `git revert` 修复任务单 |
| `python3 hub/cron_doctor.py [--skip-llm] [--auto-ff] [--emit-alert] [--json]` | 每日全链路体检探针（VM 档位、模型通道、记忆/脑库与仓漂移检查；只读防误派 `develop` 护栏与阻塞 PR Gemini 二诊由 `scheduler_worker.py` 执行） |
| `python3 hub/housekeeper.py [--dry-run] [--emit-alerts] [--json]` | 跨平台存储/日志/内存定时清道夫（受 `housekeeper.enabled` 控制）：安全清理超时残缺下载、Syncthing `.stversions` 回收站、SyncBox 收件箱暂存二进制、已完成/过期工作目录与 `repairs/head-*` checkout、按前缀保留部署/配置备份及原地截断超大日志；剩余硬盘/RAM/Swap 越阈值按 6h 去重告警 |
| `python3 hub/browser_session_watch.py [--cdp-url <url>]` | 只读持久登录态 Chrome 巡检与 SyncBox 下载桥（仅允许回环 CDP，禁代理/禁重定向，默认输出 JSON，永不绕过登录或验证码）：检测会话过期发人工接管提醒、轻量页面变更监控、下载文件建 `<10` 行文本索引卡并按 TTL/容量上限自动裁剪 |
| `python3 hub/skill_registry.py list\|match\|audit\|sync` | 解耦中台 Skill 注册表与动态演化：私有脑库技能覆盖公有基线、按需匹配（空闲 `on_demand` 零常驻 Token）及定期消融除草审计 |
| `python3 hub/ruminate_reviews.py [--days 30] [--min-count 2]` | 零 Token 离线审查退回反刍：扫描 `repairs/` 与 `tasks.db` 历史，聚合同类高频退回并输出脱敏的候选静态守卫/单测清单 |
| `python3 hub/scheduler_worker.py [--digest] [--deterministic] [--dry-run]` | DeepSeek 驱动值班主管（默认走 DeepSeek、Codex 只读兜底，零耗 Gemini）：生成 `ops-state.json`，经 Python 硬护栏执行 5 个白名单动作（建单/调优/安全重试/中文简报/升级拍板），支持模糊需求 4 行反问对齐、`lint-backlog.md` 复现 ≥2 次自动升格守卫任务及聚合批量批复卡（`全按推荐` / `1A 2B 3跳过`），科研仓自动降级为 `plan` 草案；`--digest` 或存在待批复项时自动汇总镜像教练建议与周度记忆精编提案并去重推送至国内飞书私聊 |
| `python3 hub/reflect_worker.py` / `python3 hub/brain_index.py [--check]` | 合入后自动反思与闭环检索（写 `<50` 行脱敏教训卡片 + 追加 `lint-backlog.md` + 重建 `brain/index.md` 纯 `[[wikilink]]` 索引；`worker.py` / `plan_worker.py` 开工前按仓库作用域检索 `brain/lessons/`，硬隔离个人目录） |
| `python3 hub/ops_inbox.py add\|routine ...` | 统一多端收件箱入口（AGY / Codex / 飞书 / `todos.md` 通用）：写入带 `[owner/repo]` 或 `[routine]` 的待办，或直接入队 `kind='routine'` 非代码日常任务（自动按 `.pptx`/`.docx`/`.pdf`/MN5 推理 `mac-desktop` vs `linux-text` 能力标签） |
| `python3 hub/routine_worker.py [--capability ...]` | 非代码日常车道执行器（`tasks/locks/routine.lock`，独立于 GitHub PR 与 KVM VM，受 `hub-config.json` 中 `routine.enabled` 开关控制）：按节点能力标签领取 `kind='routine'`，按需加载 `brain/preferences/`、`skill_registry` 与作品索引，经 `routine_verifier.py` 独立机械/视觉验收自修闭环后输出统一 4 行收口交付卡 |
| `python3 hub/feishu_ops_chat.py [--once-json ...]` | 飞书双向多轮对话与传文件 Agent（监听 `im.message.receive_v1`，`feishu_chat.enabled=true` 且**必须配置 `owner_open_ids` 白名单**，空名单 fail-closed 拒收）：支持滑动多轮记忆、`text`/`post`/`file`/`image` 附件受控落盘与大小/磁盘前置校验、`message_id` 幂等去重及批量批复 |
| `python3 hub/brain_sync.py [--no-push] [--force]` / `python3 hub/memory_funnel.py [run-weekly]` | 温层私有 Git 脑库零冲突同步（默认 `brain_sync.enabled=false` 关闭；白名单暂存纯文本笔记与技能，强制忽略 `brain/index.md`/二进制/凭据，校验 `add`/`commit`/`push` 返回码）+ 两级 `neat-freak` 个人记忆漏斗（`run-weekly` 调 Gemini/Codex 生成周度精编提案写入 `latest_memory_funnel_proposal.md` 并汇入聚合卡） |
| `python3 hub/repo_sync.py [--force] [--dry-run] [--json]` | 全账号 GitHub 仓库自动发现与统一纳管（默认 `repo_sync.enabled=false` 关闭）：通过 `gh repo list` 自动把新仓库按安全默认边界（`proposal_only` + `auto_deliver_labels=false`）写入 `hub-config.json`（绝不覆盖已有仓库自定义配置），并输出统一台账 `state/repos-inventory.json` 供值班主管全景纳管 |
| `python3 hub/harvest_collector.py --harvest-dir <dir>` | v3.0 全本地 Agent（AGY / Codex / Claude Code）与网页导出包 `exports/` 零 Token 增量采集器（剥离大段工具输出、脱敏写入主机独立 JSONL、自动 14 天轮转，并提取高摩擦锚点供镜像教练复盘） |
| `python3 hub/self_profile.py --brain-dir <dir> init\|load` | v3.0 活人物画像（`brain/self/{identity.md,now.md,timeline/}`，严格私有隔离、永不注入工程 PR 链路）+ 夜间 4 路分流 + 镜像教练（0 锚点不硬凑、日评走 Codex / 周季复盘走 Gemini） |
| `python3 hub/mobile_intake.py [--force]` | v3.0 手机 iOS 快捷指令「投喂中台」私有 Webhook（默认 `mobile_intake.enabled=false` 关闭；强制 Bearer Token fail-closed 鉴权、限流与体积上限，`health_summary` 仅保留聚合指标，脱敏落盘 `harvest/mobile/`） |
| `python3 hub/cron_neat_freak_check.py --audit-memory [--json]` | 零 Token 共享记忆预审（`meditate` 早退门槛 `< 3`）：检查 0 字节/损坏、行数膨胀、重复要点及失效仓库路径引用 |
| `python3 scripts/mock_dashboard_server.py dashboard 18432` | 启动零外联隔离 Mock 看板靶场，搭配 `docs/verification/monitor.bombadil.ts` 跑 Bombadil 探索性 UI 压测 |
| `python3 scripts/safe_deploy_hub.py --repo-dir <dir> [--rollback]` | 5 点金丝雀安全部署与快照恢复回滚（白名单 diff 校验 + 隔离单测 + 看门狗干跑 + `deployed_files.json` 新增文件追踪清理） |
| `python3 hub/reviews.py [--repo owner/repo]` | 轮询本人在 PR 上的 `/autoloop revise <40 位 head SHA>` 指令并发出修复事件；每个仓库各配一条定时规则（不带 `--repo` 时为默认仓库，并负责全部仓库的合入后台账结算）。`reviews` 表按 `repo` 区分，不同仓库的同号 PR 互不串线；老数据升级时按评论链接回填 `repo` |
| `python3 hub/tasks.py not-before <task-id> <ISO时间\|none>` | 给排队中（ready/blocked）的任务加日期门禁（如代码封板日），到点前不会被领取；任务 JSON 也可直接写 `"not_before": "2027-01-03T00:00:00+08:00"`（必须带时区） |
| `remember [list\|profile\|project\|update\|delete]` | 维护共享记忆（自动适配单机本机模式 / 多机中台模式） |
| `python3 ~/.agent-autoloop/bin/sync_agent_rules.py` | 将 `shared-rules.md` 同步到本机已安装的 Claude/Codex/Gemini 规则文件 |
| `python3 scripts/sanitize_check.py` | 提交前全量校验 Python 语法 + 拦截私网 IP/路径/密钥泄露 |

---

## 八、仓库目录结构

```text
autoloop-hub/
├── .github/workflows/
│   ├── ci.yml                   # Ubuntu / macOS / Windows 跨平台 CI + 隐私防泄漏守卫
│   └── handoff-sync.yml         # 跨端异步交接 GitHub Action（PR 创建/合入自动写 agent-handoff Issue）
├── README.md                    # 本文档（理念、架构、解耦设计、实战场景与速查）
├── INSTALL.md                   # 写给 Agent 的自动环境探测与安装引导说明书
├── collab/                      # 本机多模型协作 CLI（跨平台）
│   ├── collab-dispatch          # 动态路由 / 并行规划 / 一键切换大管家
│   ├── agy-ask                  # Gemini / Opus 独立规划、评审、文案/PPT/项目书（单机默认，加 --ssh 切跨机）
│   ├── codex-worker             # Codex 开发、排障、规划与分级审查（单机默认，加 --ssh / --cwd 切跨机）
│   └── remote_ask.py            # agy-ask / codex-worker 共用执行引擎（本地直跑或 SSH 跨机转发）
├── memory/                      # 共享记忆与多端规则同步（单机/多机自适应）
│   ├── remember                 # 统一入口（有 AUTOLOOP_HUB_SSH 走中台，无则走本地）
│   ├── remember.py              # 记忆 CRUD 与修订管理
│   ├── shared_memory.py         # 记忆编译与本地安装
│   ├── publish_shared_memory.py # 本地发布 + 按 nodes.json 可选多机广播
│   ├── sync_agent_rules.py      # 多端规则同步（自动按本机已装 Agent 筛选）
│   └── shared-memory-windows.ps1
├── hub/                         # 进阶：全平台中台自动化脚本（Windows / macOS / Linux）
│   ├── hub_config.py            # 统一读取 hub-config.json + 跨平台文件锁与路径解析
│   ├── tasks.py / worker.py / plan_worker.py / scheduler_worker.py / lane_policy.py / step_graph.py
│   ├── ops_inbox.py / routine_worker.py / routine_verifier.py / feishu_ops_chat.py / skill_registry.py
│   ├── brain_sync.py / memory_funnel.py / harvest_collector.py / self_profile.py / mobile_intake.py / repo_sync.py
│   ├── autofix.py / codex_failover.py / channel_failover.py / delivery-autofix.ts / delivery-entry.py / reviews.py
│   ├── gemini_bridge.py / gemini_arbiter.py / claude_bridge.py
│   ├── post_merge_verify.py / reflect_worker.py / brain_index.py / browser_session_watch.py / housekeeper.py
│   ├── cron_quota_resume.py / cron_neat_freak_check.py / cron_doctor.py / ruminate_reviews.py
│   ├── cron_pr_batch_claude_digest.py / cron_experiment_archive_guard.py / cron_watchdog.py
│   ├── gpu_worker.py / experiment_dag.py / ai_router.py / quotas.py / telemetry.py / monitor_data.py / receipt_triage.py
│   └── test_*.py                # 全量跨平台回归单测（含 test_housekeeper / test_gpu_worker / test_phase2/3 等）
├── configs/                     # 脱敏配置模板（复制后按本机环境与项目填写）
│   ├── collab-config.example.json
│   ├── hub-config.example.json  # 个人仓库、白名单、高危审查路径、清道夫与合入核实命令
│   ├── browser-sites.example.json # 可选：持久登录 Chrome 会话监控与页面变更白名单模板
│   ├── shared-rules.example.md  # 多端共享规则与先问清单模板
│   ├── nodes.example.json       # 可选：多机同步节点清单
│   ├── gitignore.global.example # 可选：全局 Git 忽略模板（LaTeX/Office/缓存/权重）
│   ├── channels-dual-feishu-lark.example.json # 可选：国内飞书 + 国际版 Lark 双通道模板
│   └── hub-env.example.env
├── optional/                    # 可选扩展模块（仅多机协作等进阶场景按需启用，单机无需安装）
│   └── syncbox/                 # 仅多机可选：跨机非代码文件同步（Syncthing + 30天历史版本 + 双轨规范）
│       ├── README.md
│       └── init_syncbox.py
├── docs/                        # 进阶与跨平台实战指南
│   ├── feature-map/hub-core.md  # 冷启动核心模块 Doctor + 验收面速查
│   ├── verification/            # 按模块拆分的 Verification Feature Map（固定 4 节验收合同）
│   ├── agent-handoff-protocol.md # 跨端异步交接协议（GitHub Actions + agent-handoff Issue 接入指南）
│   ├── small-project-co-dev.md  # 小项目多模型共同开发与互相审查（单机直接 ask + 可选跨机 SSH / SyncBox）
│   ├── agent-handoff-template.md # 知识分层（单机即用/多机可选）+ 新机/新 AI 交接 Prompt 模板
│   └── windows-bootstrap.md     # Windows 11 接入指南（含多机可选 OpenSSH/Node 24/Tailscale 避坑）
├── skills/                      # 可直接导入 Agent 的技能说明（SOP 与按需精简技能）
│   ├── arch-how/SKILL.md        # 实探源码架构解释与六维批评 SOP
│   ├── multi-model-collab/SKILL.md
│   ├── autoloop-ops/SKILL.md
│   ├── reframe/SKILL.md         # 按需：直觉转精确工程术语
│   ├── in-your-own-words/SKILL.md # 按需：复杂任务开工前 10 秒复述对齐
│   ├── unslop/SKILL.md          # 按需：带稳定编号的去 AI 味总表
│   └── verify-feature-map/SKILL.md # 按需：冷启动 Doctor + 行为级实证验收
└── scripts/
    ├── setup.py                 # 跨平台环境探测与一键安装器
    ├── install-local.sh         # macOS/Linux 快捷入口（调用 setup.py）
    ├── safe_deploy_hub.py       # 5 点金丝雀安全部署与自动/手动回滚
    ├── mock_dashboard_server.py # 零外联隔离 Mock 看板靶场（供 Bombadil 探索压测）
    ├── patch_delivery_dynamic_model.py # 为 delivery 审查注入动态模型与 provider 透传
    └── sanitize_check.py        # 提交前防泄露 + Python 语法全量校验
```

---

### 三机 AI 路由、看板流动图与双端 App（2026-12-15 新增）
- `hub/ai_router.py` + `hub/test_ai_router.py` + `configs/routing-policy.example.json`：三机 AI 账号池防乒乓熔断、异构审查互斥、角色级模型/思考强度切换（默认 `gpt-6.3-astra` / `agy-neon`）与 `owner_decision` / `ai_blocked` 分流。
- `dashboard/`：升级版 `/monitor` 三机 AI 账号用量拓扑与三模型协作动态 SVG 流动图。
- `apps/macos/`：原生 macOS `Autoloop.app`（Swift `WKWebView` + 菜单栏常驻 + 自动保活隧道）。
- `apps/mcp-app/`：Antigravity 侧边栏 & 全局边栏 `Autoloop` 完整三标签 MCP App 插件。

## 九、常见问题排查（FAQ）

- **Q1：Windows 上没有 `python3` 命令怎么办？**
  使用 `py -3 scripts/setup.py` 或 `python scripts/setup.py` 即可；安装器会在 `%USERPROFILE%\.local\bin` 下自动生成 `.cmd` 包装脚本。
- **Q2：`collab-dispatch status` 显示某个模型 `bin:MISSING`？**
  说明该 CLI 未安装或不在常见目录。先确认本机是否已安装（如 `which codex` / `where codex`），再把真实路径填进 `~/.agent-autoloop/collab-config.json`，或直接重跑 `python3 scripts/setup.py --force-config`。
- **Q3：我只有一台电脑，不想折腾 SSH 和远程服务器，能用吗？**
  完全可以。不要设置 `AUTOLOOP_HUB_SSH`，也不用建 `nodes.json`，所有 CLI（`collab-dispatch`、`agy-ask`、`codex-worker`、`remember`、`sync_agent_rules.py`）和本地中台都会自动以纯单机模式运行。
- **Q4：我想分享给朋友或二次开发，怎么保证不泄露隐私？**
  推送前运行 `python3 scripts/sanitize_check.py`，自动检查全部 Python 语法并拦截私网/Tailscale IP、本机绝对路径、个人账号与密钥/Token。

---

## 十、反馈问题与贡献 PR

遇到跨平台兼容问题、新想法或想补充新的模型/规则适配，欢迎直接提 Issue 或 Pull Request（流程详见 [`CONTRIBUTING.md`](CONTRIBUTING.md)）：
- 每次 PR 会自动触发 **Ubuntu / macOS / Windows 三端 CI + 防隐私泄露守卫**；
- 维护者打上 `deliver-review` 标签即可触发中台 Codex 自动分级审查，修完即可合入。

---

## 致谢与灵感来源

- 自动化中台内核与“极简内核 + 万物皆插件 + 交给 Agent 安装”的工程范式致敬开源项目 [**`KKKKhazix/agent-autoloop`**](https://github.com/KKKKhazix/agent-autoloop) 与数字生命卡兹克关于多模型协同与 Agent 自动化的实践分享。
- 本仓库在其理念之上，整理了全平台（Windows / macOS / Linux）多模型本地调度 CLI、单机/多机自适应共享记忆与规则同步，以及与个人项目彻底解耦的可裁剪中台脚本。
