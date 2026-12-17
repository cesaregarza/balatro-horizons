import type { CSSProperties } from "react";
import type { AgentRun } from "../api/client";

type Series = Pick<AgentRun, "model" | "effort">;

// Keep a family recognizable across releases, presets, and launch order.
const hues = new Map([
  ["luna", 258], ["sol", 74], ["terra", 163], ["astra", 326],
  ["fable", 24], ["opus", 294], ["sonnet", 207], ["haiku", 119],
]);
// Keep the same scale when an effort is missing or a series is hidden.
const fills = new Map([
  ["none", 0], ["minimal", 10], ["low", 20], ["medium", 40],
  ["high", 60], ["xhigh", 80], ["max", 100],
]);
export const effortFill = ({ effort }: Series) => fills.get(effort ?? "");

export function modelFamily(model: string) {
  return model.toLowerCase().replace(/^.*[/:]/, "")
    .replace(/^(?:gpt|claude)-(?:\d+(?:[.-]\d+)*-)?/, "").replace(/[-@]\d+(?:[.@-]\d+)*$/, "");
}

function familyHue(model: string) {
  const family = modelFamily(model);
  // Give unrecognized families a stable hue without keeping a palette per launch.
  return hues.get(family) ?? [...family].reduce((hue, ch) => (hue * 31 + ch.charCodeAt(0)) % 360, 0);
}

export function agentColor({ model }: Series) {
  if (!model || model === "unknown") return "#afc0d6";
  return `oklch(79% 0.135 ${familyHue(model)})`;
}

export function agentStyle(series: Series) {
  return { "--agent-color": agentColor(series) } as CSSProperties;
}

export function markerStyle(series: Series): CSSProperties {
  const fill = effortFill(series);
  return {
    backgroundColor: agentColor(series),
    // Unknown effort has stripes, so it can't be mistaken for None or Max.
    backgroundImage: fill === undefined
      ? "repeating-linear-gradient(135deg, transparent 0 2px, #162333 2px 5px)"
      : `linear-gradient(to top, transparent ${fill}%, #0f1926 ${fill}%)`,
    borderColor: agentColor(series),
  };
}
