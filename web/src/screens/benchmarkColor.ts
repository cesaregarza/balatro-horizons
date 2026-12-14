import type { CSSProperties } from "react";
import type { AgentRun } from "../api/client";

type Series = Pick<AgentRun, "model" | "effort">;

// Keep a family recognizable across releases, presets, and launch order.
const hues = new Map([["luna", 258], ["sol", 74], ["terra", 163], ["astra", 326]]);
// Raise perceptual lightness and ease the chroma toward the light end.
const tones = new Map([
  ["none", "64% 0.14"], ["minimal", "67% 0.15"], ["low", "70% 0.16"],
  ["medium", "79% 0.14"], ["high", "86% 0.11"], ["xhigh", "91% 0.08"], ["max", "95% 0.05"],
]);

function familyHue(model: string) {
  const family = model.toLowerCase().replace(/^.*[/:]/, "")
    .replace(/^(?:gpt-\d+(?:\.\d+)*|claude)-/, "").replace(/-\d+(?:[.-]\d+)*$/, "");
  // Give unrecognized families a stable hue without keeping a palette per launch.
  return hues.get(family) ?? [...family].reduce((hue, ch) => (hue * 31 + ch.charCodeAt(0)) % 360, 0);
}

export function agentColor({ model, effort }: Series) {
  if (!model || model === "unknown") return "#afc0d6";
  const tone = tones.get(effort ?? "") ?? "78% 0.075";
  return `oklch(${tone} ${familyHue(model)})`;
}

export function agentStyle(series: Series) {
  return { "--agent-color": agentColor(series) } as CSSProperties;
}
