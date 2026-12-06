# Windows 11 新机 / 重装后接入指南（多机接入可选参考）

> **单机用户提示**：如果你只在 Windows 这一台电脑上使用 `autoloop-hub`，只需装好 Python 3.11+ 和 Git 后直接运行 `python scripts/setup.py`，**无需配置 OpenSSH、Tailscale 或远程 Hub 接入**。以下第 1、3 节仅适用于需要将 Windows 作为**多机节点**接入远程中台的场景。

## 1. 开启 OpenSSH Server（仅多机远程管理可选，解决中文 Windows 公钥拒签）

全新 Windows 11 上系统自带的 `Add-WindowsCapability` 偶发卡在 Windows Update，可用微软官方 `winget` 安装，并用**通用 SID**（`*S-1-5-32-544` / `*S-1-5-18`）避免中文组名导致的 `StrictModes` 拒签：

```powershell
winget install --id Microsoft.OpenSSH.Preview -e --accept-package-agreements --accept-source-agreements
Start-Service sshd
Set-Service -Name sshd -StartupType Automatic

$key = "<your-ed25519-public-key>"
New-Item -ItemType Directory -Force -Path "C:\ProgramData\ssh" | Out-Null
[IO.File]::WriteAllText("C:\ProgramData\ssh\administrators_authorized_keys", "$key`n", [Text.ASCIIEncoding]::new())
takeown /f "C:\ProgramData\ssh\administrators_authorized_keys" /a | Out-Null
icacls "C:\ProgramData\ssh\administrators_authorized_keys" /inheritance:r /grant "*S-1-5-32-544:(F)" /grant "*S-1-5-18:(F)" | Out-Null

Remove-NetFirewallRule -Name "OpenSSH-Server-In-TCP" -ErrorAction SilentlyContinue
New-NetFirewallRule -Name "OpenSSH-Server-In-TCP" -DisplayName "OpenSSH Server (sshd)" -Profile Any -Enabled True -Direction Inbound -Protocol TCP -Action Allow -LocalPort 22
Restart-Service sshd
```

- 排查提示：若 `ssh` 报 `Permission denied`，先在 Windows 跑 `whoami` 核对真实用户名（微软账号登录时常为邮箱前 5 位，而非电脑名）。
- 若经虚拟组网传大文件时 `scp`（SFTP 模式）卡死，改用 `scp -O`（传统 SCP 协议）可绕过 MTU 分片卡顿。

## 2. 运行环境与接入中台

- `agent-autoloop` 原生运行 `.ts` 需要 **Node.js 24+**（旧版 Node 会被 `install.ps1` 拒绝）。
- 可按需将 Git、Node.js 24、Python 3.12（勾选 `Include_tcltk=1`）装到非系统盘，减少 C 盘占用。
- **多机模式**接入远程中台：
  ```powershell
  powershell -NoProfile -ExecutionPolicy Bypass -File install.ps1 join "http://<hub-ip>:13350" --worker <worker-name> --key "<worker-key>"
  ```
- 接入完成后，共享记忆会自动同步到 `%USERPROFILE%\.agent-autoloop\memory\current.json`。

## 3. 组网（Tailscale）与代理并存注意事项（仅多机可选）

- 在 Windows 防火墙放行入站 **UDP 41641**（`Profile Any`），可解决 `NAT traversal setup failure` 导致退化为慢速中继的问题。
- 在代理客户端路由规则中：将 Tailscale CGNAT 网段加入 `direct` 直连；**切勿将 `tailscale.com` / `tailscale.io` 控制面域名设为直连**（部分网络环境下直连控制面会导致掉线）。

## 4. 跨机同步自定义 Skills 的安全边界（仅多机可选）

- 纯 Markdown 自定义 Skills（不含密钥）可按需同步到目标机器的工具目录（如 `%USERPROFILE%\.gemini\config\skills\`）。
- **严禁跨机复制任何 AI 客户端的登录态、凭据或设备配置目录**，每台机器保持独立登录。
