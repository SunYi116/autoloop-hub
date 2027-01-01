# Dashboard UI & Bombadil Exploratory Fuzzing

## Sub-features
- 三机 AI 拓扑与协作流监控页（`dashboard/monitor.html`、`dashboard/monitor.js`、`dashboard/monitor.css`、`dashboard/styles.css`）
- 零外部依赖隔离 Mock 靶场（`scripts/mock_dashboard_server.py`）与 Bombadil LTL 属性规约（`docs/verification/monitor.bombadil.ts`）

## How to trigger
- 改动 `dashboard/` 任意前端文件后，先对静态 JS 跑 `node --check`，再对着隔离 mock 靶场跑一轮 Bombadil 探索性压测（严禁指向线上真实中台）。

## Verification commands & side effects
```bash
node --check dashboard/monitor.js
python3 scripts/mock_dashboard_server.py dashboard 18432 &
SRV_PID=$!
trap "kill $SRV_PID 2>/dev/null || true" EXIT
npx --yes @antithesishq/bombadil browser fuzz \
  --headless --no-screenshots --time-limit-fuzz 25s --time-limit-run 10s --parallelism 2 \
  http://127.0.0.1:18432/monitor docs/verification/monitor.bombadil.ts
```
- 必须确认的副作用：全程 `0` 未捕获异常、`0` 控制台报错、`0` HTTP 4xx/5xx、无 `undefined`/`NaN` 文本泄漏、机器卡片与 SVG 流水线在随机点击/维护置灰/清冷却/切换视口后仍保持完整渲染。

## Gotchas
- 严禁将 Bombadil 指向真实运行中的中台端口（`13351`），探索器会随机点击维护/路由按钮触发真实状态修改。
- `mock_dashboard_server.py` 默认将 `/`, `/tasks`, `/cards` 302 重定向到 `/monitor`，避免侧边栏导航链接触发误报 404。
