# 可选模块：三机 SyncBox 实时文件同步（Syncthing + Tailscale）

`autoloop-hub` 默认同步「代码（Git）」与「文本记忆（`~/.agent-autoloop/memory/current.json`）」。如果你的多机 AI 协作还涉及**截图、Word 作业、PPT、论文参考 PDF 与实验图表**，可按本模块启用轻量级 `SyncBox/` 实时同步。

## 1. 为什么用「Git + SyncBox」双轨制？

| 文件类型 | 推荐存放位置 | 原因 |
| :--- | :--- | :--- |
| **代码仓库、LaTeX 源码（`.tex` / `.bib` / `.md`）** | **Git + GitHub** | 文本增量压缩极省空间、可 `git diff` 审查；**严禁把 `.git` 仓库放进 Syncthing**，避免 `.git/index.lock` 冲突 |
| **Word（`.docx`）、PPT（`.pptx`）、截图、参考 PDF、实验图表** | **`SyncBox/`（Syncthing）** | 二进制文件塞进 Git 会永久膨胀；放 `SyncBox/` 原地覆盖同一文件名（不建 `_v1/_v2`），开启 **30 天分级历史版本**防误改 |
| **大模型权重（`.pt` / `.safetensors`）、大型数据集** | **算力机本地** | 不进 Git 也不进 `SyncBox`，避免塞爆笔记本硬盘 |
| **登录态、凭据、聊天数据库** | **各自本机独立保存** | 严禁跨机同步设备指纹或实时 SQLite 库 |

## 2. 一键初始化目录与 `.stignore`

```bash
# macOS / Linux（默认 ~/SyncBox），顺手配置全局 ~/.gitignore_global
python3 optional/syncbox/init_syncbox.py --install-gitignore

# Windows（推荐放在非系统盘，例如 D:\SyncBox）
python optional/syncbox/init_syncbox.py --root D:\SyncBox --install-gitignore
```

初始化后的标准目录分工：
- `inbox/` — 系统截图（可设为 macOS `screencapture` / Windows `Win+Shift+S` 默认保存目录）+ 跨机文字/报错草稿板 `scratch.md`
- `downloads/` — 浏览器下载目录（`.stignore` 已自动过滤 `.crdownload` / `.part` / `.dmg` / `.iso`）
- `papers/refs/` — 论文参考 PDF 与 `.bib`
- `papers/figures/` — 算力机产出的精选实验图表与汇总表
- `coursework/` — 课程作业与实验报告（按科目建子目录）
- `slides/` — PPT 与汇报素材

## 3. Syncthing 配对与 30 天历史版本建议

1. 在三台机器上安装 Syncthing（macOS `brew install syncthing`；Linux 官方二进制 + `systemd --user`；Windows 官方二进制 + Startup 自启）。
2. 各端互相添加设备 ID 时，**地址逐条添加** `tcp://<对方Tailscale-IP>:22000` 和 `dynamic`（注意 `syncthing cli` 中不要用逗号拼在同一条地址里）。
3. 共享文件夹 `id=syncbox`，并开启 **Staggered File Versioning（30 天）**：
   ```bash
   syncthing cli config folders syncbox versioning type set staggered
   syncthing cli config folders syncbox versioning params set maxAge 2592000
   ```
4. 放行各端防火墙 **TCP/UDP 22000**；局域网内设备会自动直连跑满带宽，跨网自动走 Tailscale。
