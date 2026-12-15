# Three-Machine AI Topology & Animated 3-Model Collaboration Dashboard

Replaces the flat `/monitor` ("任务与模型用量") view with a unified interactive console:

1. **Three-Machine AI Account Cards**: Displays Linux Hub, Mac, and Windows nodes with per-account usage (today / 7d rounds, tokens, quota bar, reset countdown) and one-click maintenance/failover toggles.
2. **Animated 3-Model Collaboration Pipeline**: SVG flow diagram with animated particles connecting the active executing machine/AI slot to the current stage of the 6-step workflow (`Plan → Develop → Check/CI → Heterogeneous Review → Arbiter → Merge`). Automatically turns orange dashed on cross-machine/cross-model failover.
3. **Route Controls & Failover Log**: Lock or auto-route each role (`plan`, `develop`, `review`, `arbiter`) and inspect recent failover/cooldown events.

## Wiring into `dashboard/server.py`
Copy `hub/ai_router.py` into `~/.agent-autoloop/bin/`, copy `configs/routing-policy.example.json` to `~/.agent-autoloop/routing_policy.json`, copy `dashboard/monitor.{html,css,js}` into `~/.agent-autoloop/dashboard/`, and add two routes in `server.py`:

```python
import ai_router

# In do_GET:
if self.path == '/api/topology':
    return self.send(200, scrub(ai_router.topology_snapshot()))

# In do_POST (after CSRF check):
if self.path == '/api/topology':
    return self.send(200, scrub(ai_router.mutate_topology(body)))
```
