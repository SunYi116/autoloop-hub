# 可选模块（仅多机协作场景）：SyncBox 非代码文件同步

> **单机用户请直接跳过本模块**：如果你只在 1 台电脑上使用 `autoloop-hub`，完全不需要安装 Syncthing 或创建 `SyncBox`。本模块仅面向**多台设备协同办公**（如主力笔记本 + 家用台式机 + 常驻服务器）且希望跨机实时共享非代码文件的用户。

`autoloop-hub` 的多机模式默认同步「代码（Git）」与「文本记忆（`~/.agent-autoloop/memory/current.json`）」。如果你还需要在多台设备的 AI 之间无摩擦传递**截图、Word/PPT 文档、PDF 或图表素材**，可以按需启用本可选方案。

## 1. 为什么采用「Git + SyncBox」双轨制？

| 文件类型 | 推荐存放位置 | 原因 |
| :--- | :--- | :--- |
| **代码仓库、LaTeX / Markdown 源码** | **Git + GitHub** | 文本增量压缩极省空间、可 `git diff` 审查；**严禁把 `.git` 仓库放进同步盘**，避免 `.git/index.lock` 冲突 |
| **Word（`.docx`）、PPT（`.pptx`）、截图、PDF、图表** | **`SyncBox/`（Syncthing，可选）** | 二进制文件塞进 Git 会永久膨胀；放同步目录原地覆盖同一文件名（不建 `_v1/_v2`），开启 **30 天分级历史版本**防误改 |
| **大模型权重（`.pt` / `.safetensors`）、大型数据集** | **算力机本地** | 不进 Git 也不进同步目录，避免塞爆主力机硬盘 |
| **登录态、凭据、聊天数据库** | **各自本机独立保存** | 严禁跨机同步设备指纹或实时 SQLite 数据库 |

## 2. 按需初始化目录与 `.stignore`

```bash
# 通用开发者预设（inbox / downloads / docs / assets），可选加 --install-gitignore
python3 optional/syncbox/init_syncbox.py --preset general --install-gitignore

# 科研/学术预设（inbox / downloads / papers/{refs,figures} / coursework / slides）
python3 optional/syncbox/init_syncbox.py --preset research --install-gitignore

# 自定义目录与路径（如 Windows 非系统盘）
python optional/syncbox/init_syncbox.py --root D:\SyncBox --subdirs inbox,docs,slides
```

## 3. Syncthing 多机配对与 30 天历史版本建议

1. 在需要同步的设备上安装 Syncthing（macOS `brew install syncthing`；Linux 官方二进制 + `systemd --user`；Windows 官方二进制 + Startup 自启）。
2. 各端互相添加设备 ID 时，若走内网/Tailscale，**地址逐条添加** `tcp://<peer-ip>:22000` 和 `dynamic`（注意 `syncthing cli` 中不要用逗号拼在同一条地址里）。
3. 共享文件夹 `id=syncbox`，并开启 **Staggered File Versioning（30 天）**：
   ```bash
   syncthing cli config folders syncbox versioning type set staggered
   syncthing cli config folders syncbox versioning params set maxAge 2592000
   ```
4. 放行各端防火墙 **TCP/UDP 22000**；同局域网会自动直连，跨网可经 VPN/Tailscale 或中继同步。
