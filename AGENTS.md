# Autoloop-Hub Agent Instructions

## Project Overview
`autoloop-hub` is a sanitized, public multi-machine AI orchestration and delivery hub template supporting Linux / macOS / Windows collaboration, 3-machine AI failover routing, animated collaboration dashboards, and native/MCP apps.

## 审查要点
1. **绝对零泄露（最高红线）**：严禁在任何代码、配置模板、文档或测试中出现内网 IP（`192.168.*`、`10.*`、`172.16-31.*`、`100.64-127.*`）、私有主机名、本机绝对路径（`/home/<user>/`、`/Users/<user>/`、`C:\Users\...`）、API Key、Webhook URL 或真实账号凭据；所有改动必须通过 `python3 scripts/sanitize_check.py`。
2. **路由与安全边界**：`hub/ai_router.py` 必须保持账号池冷却防乒乓、异构审查互斥与显式能力标签过滤；看板变更接口（POST `/api/topology` 等）必须保留 Origin + CSRF 校验，不得绕过权限或静默放宽校验。
3. **测试与兼容性**：Python 逻辑改动需补齐 `unittest` 回归测试（如 `hub/test_ai_router.py`、`hub/test_tasks.py`）；前端 JS 须通过 `node --check` 且零外部 CDN 硬依赖。
4. **文档同步**：新增目录、配置字段或脚本入口时，同步更新 `README.md` 与对应 `configs/*.example.json`。
