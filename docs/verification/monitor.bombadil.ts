import { always, now } from "@antithesishq/bombadil";
import { extract } from "@antithesishq/bombadil/browser";
export * from "@antithesishq/bombadil/browser/defaults";

const bodyText = extract((state) => state.document.body?.innerText || "");
const errorVisible = extract((state) => {
  const el = state.document.getElementById("monitor-error");
  return Boolean(el && !el.hidden && (el.textContent || "").trim().length > 0);
});
const machineCardsCount = extract(
  (state) => state.document.querySelectorAll("#machines-grid .machine-card").length
);
const flowSvgPopulated = extract((state) => {
  const svg = state.document.getElementById("flow-svg");
  return Boolean(svg && svg.innerHTML.trim().length > 0);
});
const loaded = extract((state) => {
  const conn = state.document.getElementById("connection");
  return Boolean(conn && (conn.textContent || "").includes("已连接"));
});

export const noUndefinedOrNaNText = always(
  now(() => {
    const txt = bodyText.current;
    return !/\b(?:undefined|NaN)\b/.test(txt);
  })
);

export const noMonitorErrorBanner = always(now(() => !errorVisible.current));

export const machinesAlwaysRenderedAfterLoad = always(
  now(() => {
    if (!loaded.current) return true;
    return machineCardsCount.current >= 1 && flowSvgPopulated.current;
  })
);
