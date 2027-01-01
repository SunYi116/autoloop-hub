---
name: arch-how
description: >-
  Explain or critique an unfamiliar codebase or module architecture from real source code
  before planning or refactoring (inspired by poteto/how). Use when asked "how does X work",
  "梳理架构", "摸清这个模块怎么跑的", "critique this design", or before major cross-module
  re-planning.
---

# Arch-How：实探代码架构与六维批评 SOP

> 铁律：**只读源码，禁止靠文件名或目录名脑补调用链；没查清的链路必须明写 `Open Questions`，严禁糊弄。**

## 1. 模式分流
- **解释模式（默认）**：回答「这套系统/模块到底怎么工作」。
- **批评模式**：先完成解释，再做架构批评（不懂机制不评设计）。
- **复杂度分档**：
  - 单模块/小问题：单轮只读查清关键入口与数据流，直接输出。
  - 跨模块/大型子系统：拆成 **2–4 个互不重叠的只读探索视角**（入口与状态流 / 存储与协议 / 失败恢复与并发 / 外部依赖边界），并行只读探查后统一汇总。

## 2. 探索输出契约（必须包含 6 项）
1. **Components Found**：真实模块名与精确文件路径。
2. **Flow**：按真实符号写清端到端调用链（写 `worker.execute() -> prepare() -> run_model()`，**禁止**写“服务委托给处理器”这类空泛抽象话）。
3. **Files Read**：实际读过的文件路径清单。
4. **Boundaries**：状态所有权、进程/权限/网络边界与外部契约。
5. **Non-Obvious Things**：隐含假设、硬编码常量、未接线的死字段或隐式全局状态。
6. **Open Questions**：确实没追通的连接点，直接写「未能确认 X 如何连到 Y」。

## 3. 架构批评六维度（仅批评模式启用）
按以下 6 个维度评估，**禁止**报代码风格或无根据的“可以再抽象一层”：
1. **Abstraction Fit**（抽象贴合度）
2. **Data Model**（单一真相源与状态漂移）
3. **Boundary Discipline**（安全与输入边界）
4. **Evolution Readiness**（扩展改动半径）
5. **Complexity vs. Value**（复杂度收益比与死脚手架）
6. **Consistency**（是否只保留一种受支持范例）

每条发现须附级别（`structural | concern | observation`）、**Evidence**（具体文件与调用链）和 **Impact**，最终由主控收敛为 **Act on / Consider / Noted / Dismissed** 四档行动清单。
