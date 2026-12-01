#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LOCAL_BIN="${HOME}/.local/bin"
AUTOLOOP_DIR="${HOME}/.agent-autoloop"

mkdir -p "$LOCAL_BIN" "$AUTOLOOP_DIR/bin/collab"

for tool in collab-dispatch agy-ask codex-worker; do
  cp "$REPO_ROOT/collab/$tool" "$AUTOLOOP_DIR/bin/collab/$tool"
  chmod +x "$AUTOLOOP_DIR/bin/collab/$tool"
  ln -sf "$AUTOLOOP_DIR/bin/collab/$tool" "$LOCAL_BIN/$tool"
  echo "[OK] installed $LOCAL_BIN/$tool"
done

cp "$REPO_ROOT/memory/remember" "$AUTOLOOP_DIR/bin/remember"
chmod +x "$AUTOLOOP_DIR/bin/remember"
ln -sf "$AUTOLOOP_DIR/bin/remember" "$LOCAL_BIN/remember"
echo "[OK] installed $LOCAL_BIN/remember"

if [ ! -f "$AUTOLOOP_DIR/collab-config.json" ]; then
  cp "$REPO_ROOT/configs/collab-config.example.json" "$AUTOLOOP_DIR/collab-config.json"
  echo "[OK] created $AUTOLOOP_DIR/collab-config.json (请按需编辑其中的 bin 路径)"
else
  echo "[SKIP] $AUTOLOOP_DIR/collab-config.json 已存在，未覆盖"
fi

echo ""
echo "安装完成！请确保 $LOCAL_BIN 在你的 PATH 中，然后运行："
echo "  collab-dispatch status"
