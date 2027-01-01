# Three-Machine AI Topology & Animated 3-Model Collaboration Dashboard

Minimalist Fintrack-inspired (`unslop-dashboard`) interactive console for `/monitor`, with pure-white hairline surfaces, warm-to-cool sidebar shell, WCAG AA `4px` status pills, and CSP-safe SVG micro-bars (zero inline `style=` attributes, zero external CDNs):

1. **Three-Machine AI Account Columns**: Displays Linux Hub, Mac, and Windows nodes as `#f9f9fb` board columns with per-account usage (today / 7d rounds, tokens, CSP-safe SVG quota bar, reset countdown) and one-click maintenance/failover toggles.
2. **Animated 3-Model Collaboration Pipeline**: Single hero-motion SVG flow diagram connecting the active executing machine/AI slot to the current stage of the 6-step workflow (`Plan → Develop → Check/CI → Heterogeneous Review → Arbiter → Merge`). Automatically turns orange dashed on cross-machine/cross-model failover.
3. **Route Controls & Failover Log**: Lock or auto-route each role (`plan`, `develop`, `review`, `arbiter`), switch role model/effort profiles, and inspect recent failover/cooldown events.

## Wiring into `dashboard/server.py`
Copy `hub/ai_router.py` into `~/.agent-autoloop/bin/`, copy `configs/routing-policy.example.json` to `~/.agent-autoloop/routing_policy.json`, copy `dashboard/styles.css` and `dashboard/monitor.{html,css,js}` into `~/.agent-autoloop/dashboard/`, and expose two routes in `server.py`:

```python
import ai_router

# In do_GET:
if self.path == '/api/topology':
    return self.send(200, scrub(ai_router.topology_snapshot()))

# In do_POST (after CSRF check):
if self.path == '/api/topology':
    return self.send(200, scrub(ai_router.mutate_topology(body)))
```
