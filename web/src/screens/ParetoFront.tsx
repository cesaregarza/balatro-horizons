import { useLayoutEffect, useRef, useState, type CSSProperties } from "react";
import type { AgentRun } from "../api/client";
import { agentColor, markerStyle, modelFamily } from "./benchmarkColor";
import { cents } from "./cloudFormat";
import "./pareto.css";

// `cost` places the point; a lower `low` means the cost is a range up to `cost`. `rate` is
// the measure's value; `name`, when given, replaces the agent's label, and `number`, when every
// row has one, replaces the marker's place in cost order.
export type PlotRow = Pick<AgentRun, "model" | "agent" | "preset" | "effort"> & {
  cost: number | null; low?: number | null; rate: number | null; front: boolean | null; name?: string; number?: number;
};
// The vertical axis: its label, its top value, a tick label and a point's description.
export type Measure = { label: string; ceiling: (highest: number) => number; tick: (value: number) => string; describe: (value: number) => string };
type Point = { cost: number; rate: number; front: boolean | null; rows: PlotRow[] };
const rate = new Intl.NumberFormat("en", { style: "percent", maximumFractionDigits: 1 });
const ticks = [0, 1, 2, 3, 4];
export const winRate: Measure = { label: "Win rate", ceiling: () => 1, tick: (value) => rate.format(value),
  describe: (value) => rate.format(value) + " wins" };
function label(row: PlotRow, compact = false) {
  if (row.name) return row.name;
  const redundant = compact && row.model && modelFamily(row.model) === row.preset;
  return [row.model ?? row.agent, row.effort, redundant ? null : row.preset].filter(Boolean).join(" · ");
}
const price = (value: number) => value > 0 && value < 0.000001 ? "$" + value.toExponential(1) : cents(value);
const low = (row: PlotRow) => row.low ?? row.cost!;
// A held amount in plain decimals with two significant digits, never in exponent form.
const increment = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD",
  maximumSignificantDigits: 2 }).format;
// Both ends of a range with the fewest digits, up to six places, that still tell them apart.
// Ends that differ past six places show the low end plus the held increment, so a held charge
// never reads as an exact price; only equal ends show one number.
function span(from: number, to: number) {
  if (from === to) return price(to);
  for (let digits = 2; digits <= 6; digits++) {
    const format = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD",
      minimumFractionDigits: digits, maximumFractionDigits: digits }).format;
    if (format(from) !== format(to)) return digits === 2 ? price(from) + "–" + price(to) : format(from) + "–" + format(to);
  }
  return cents(from) + " + " + increment(to - from) + " held";
}
const perGame = (row: PlotRow) => span(low(row), row.cost!) + " per game";
// Each distinct range at a point, with the agents it belongs to when they differ.
function ranges(p: Point, compact = false) {
  const shown = [...new Set(p.rows.map(perGame))];
  return shown.length === 1 ? shown
    : p.rows.map((row) => label(row, compact) + ": " + perGame(row));
}

// Agents at the same plotted point share a marker and keep every name and range in the key.
function points(rows: PlotRow[]) {
  const groups = new Map<string, Point>();
  for (const row of rows) {
    const { cost, rate, front } = row;
    if (cost == null || rate == null) continue;
    const key = cost + "/" + rate;
    const point = groups.get(key) ?? { cost, rate, front, rows: [] as PlotRow[] };
    point.rows.push(row);
    groups.set(key, point);
  }
  return [...groups.values()].sort((a, b) => a.cost - b.cost || b.rate - a.rate);
}

function Ranges({ point, describe }: { point: Point; describe: Measure["describe"] }) {
  const lines = ranges(point, true);
  const wins = describe(point.rate);
  return lines.length === 1 ? <span>{lines[0]} · {wins}</span>
    : <>{lines.map((line) => <span key={line}>{line}</span>)}<span>{wins}</span></>;
}

function markerPaint(rows: PlotRow[]): CSSProperties {
  if (rows.length === 1) return markerStyle(rows[0]);
  // Ties have a shared pin. The key shows each member's own effort marker.
  const colors = rows.map(agentColor);
  const slice = 100 / colors.length;
  return { backgroundImage: "conic-gradient(" + colors.map((color, i) =>
    color + " " + i * slice + "% " + (i + 1) * slice + "%").join(", ") + ")" };
}

// Keep the actual cost and result at the end of a short leader when the
// numbered circles would cover each other, especially on phone screens.
function offsets(points: { x: number; y: number }[], width: number, height: number) {
  const anchors = points.map((p) => ({ x: p.x * width / 100, y: p.y * height / 100 }));
  const placed: { x: number; y: number }[] = [];
  return anchors.map((point) => {
    const { x, y } = point;
    const near = anchors.filter((q) => q !== point && Math.hypot(x - q.x, y - q.y) < 30);
    // Fan labels out from the cluster, trying nearby slots before a longer
    // leader. Leave the actual observation visible at the end of each line.
    const away = Math.atan2(near.reduce((v, q) => v + y - q.y, 0), near.reduce((v, q) => v + x - q.x, 0));
    for (let radius = near.length ? 30 : 0; radius <= 30 * anchors.length; radius += 30) {
      for (const turn of [0, 1, -1, 2, -2, 3, -3, 4]) {
        const angle = away + turn * Math.PI / 4;
        const dx = radius * Math.cos(angle), dy = radius * Math.sin(angle);
        const left = x + dx, top = y + dy;
        if (left < 0 || left > width || top < 0 || top > height) continue;
        if (anchors.some((q) => q !== point && Math.hypot(left - q.x, top - q.y) < 17)) continue;
        if (placed.every((q) => Math.hypot(left - q.x, top - q.y) >= 30)) {
          placed.push({ x: left, y: top });
          return { dx, dy, radius, angle };
        }
      }
    }
    placed.push({ x, y });
    return { dx: 0, dy: 0, radius: 0, angle: 0 };
  });
}

export function tickSize(maximum: number) {
  if (!maximum) return 0;
  const scale = 10 ** Math.floor(Math.log10(maximum / 4));
  return ([1, 2, 2.5, 5, 10].find((n) => n * scale * 4 >= maximum) ?? 20) * scale;
}

// A cost axis's tick format: enough places that each multiple of the step reads differently,
// and never fewer than cents.
export function stepMoney(step: number) {
  const places = [2, 3, 4, 5, 6].find((d) => Math.abs(Math.round(step * 10 ** d) - step * 10 ** d) < 1e-9) ?? 6;
  const format = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", minimumFractionDigits: places, maximumFractionDigits: places });
  return (value: number) => format.format(value);
}

type PlotProps = { rows: PlotRow[]; axis: string; note: string; empty: string; title?: string; measure?: Measure };

export function ParetoFront({ rows, axis, note, empty, title = "Pareto front", measure = winRate }: PlotProps) {
  const [selected, setSelected] = useState<string | null>(null);
  const [hover, setHover] = useState<string | null>(null);
  const frame = useRef<HTMLDivElement>(null);
  const [size, setSize] = useState({ width: 0, height: 0 });
  useLayoutEffect(() => {
    const observer = new ResizeObserver(([entry]) => setSize(entry.contentRect));
    observer.observe(frame.current!);
    return () => observer.disconnect();
  }, []);
  const groups = points(rows);
  const priced = groups.reduce((sum, p) => sum + p.rows.length, 0);
  const ranked = priced >= 2 && groups.every((p) => p.front !== null);
  const step = tickSize(groups.at(-1)?.cost ?? 0);
  const tick = step && step < 0.000001 ? price : stepMoney(step);
  const ceiling = measure.ceiling(Math.max(0, ...groups.map((p) => p.rate)));
  const plot = groups.map((point, i) => ({
    ...point, x: step ? 25 * point.cost / step : 50, y: 100 * (1 - point.rate / ceiling),
    number: point.rows.every((row) => row.number) ? point.rows.map((row) => row.number).join(",") : String(i + 1), id: point.rows.map((row) => label(row)).join(", "), paint: markerPaint(point.rows),
  }));
  const front = plot.filter((p) => p.front);
  const drawFront = ranked && step > 0 && front.length > 1;
  const shift = offsets(plot, size.width, size.height);
  // The best observed result changes only at a measured price. Don't interpolate.
  const path = front.map((p, i) => i ? "H " + p.x + " V " + p.y : "M " + p.x + " " + p.y).join(" ") + " H 100";
  const active = plot.find((p) => p.id === (hover ?? selected));
  const controls = (p: typeof plot[number]) => ({
    "aria-pressed": p.id === selected,
    "aria-label": [p.id, ...ranges(p), measure.describe(p.rate),
      ranked && (p.front ? "On Pareto front" : "Dominated")].filter(Boolean).join(", "),
    "data-front": ranked ? p.front : undefined, "data-active": p === active,
    onMouseEnter: () => setHover(p.id), onMouseLeave: () => setHover(null),
    onClick: () => setSelected(p.id === selected ? null : p.id),
  });

  return <figure className="pareto" aria-label={title}>
    <figcaption>
      <h3>{title}</h3>
      {ranked && <div className="pareto-key"><span>On the front</span><span>Dominated</span></div>}
    </figcaption>
    {priced > 0 && <p>{note}{drawFront && " Steps show the best observed result at each budget."}</p>}
    {priced > 1 && <div className="effort-scale">
      <span>Model color</span><span>None</span>
      {["none", "low", "medium", "high", "xhigh", "max"].map((effort) =>
        <i key={effort} aria-hidden="true" style={markerStyle({ model: null, effort })} />)}
      <span>Max effort</span>
    </div>}
    <div className="pareto-body">
      <div className="pareto-chart">
        <div>{measure.label}</div>
        <div className="pareto-plot" data-crowded={groups.length > 3} ref={frame}>
          {ticks.map((t) => <div key={t} className="pareto-y" style={{ bottom: t * 25 + "%" }}><span>{measure.tick(t * ceiling / 4)}</span></div>)}
          {priced > 0 && (step ? ticks : [0]).map((t) => <div key={t} className="pareto-x" data-minor={t % 2 === 1} style={{ left: (step ? t * 25 : 50) + "%" }}><span>{tick(t * step)}</span></div>)}
          {drawFront && <svg aria-hidden="true" viewBox="0 0 100 100" preserveAspectRatio="none">
            <path d={path + " V 100 H " + front[0].x + " Z"} fill="#abc7e3" opacity=".08" />
            <path d={path} fill="none" stroke="#abc7e3" strokeWidth="2" vectorEffect="non-scaling-stroke" />
          </svg>}
          {active && <div className="pareto-guide" style={{ left: active.x + "%", top: active.y + "%" }} />}
          {plot.map((p, i) => shift[i].radius > 0 && <span key={p.id} className="pareto-leader" aria-hidden="true"
            style={{ left: p.x + "%", top: p.y + "%", height: shift[i].radius, transform: `rotate(${shift[i].angle - Math.PI / 2}rad)` }} />)}
          {plot.map((p, i) => <button type="button" key={p.id} className="pareto-pin" {...controls(p)}
            style={{ left: p.x + "%", top: p.y + "%", marginLeft: shift[i].dx, marginTop: shift[i].dy, ...p.paint }}>{p.number}</button>)}
        </div>
        <div className="pareto-axis">{axis}</div>
      </div>
      <div className="pareto-agents">
        {priced === 0 && <p className="pareto-empty">{empty}</p>}
        {plot.map((p) => <button type="button" key={p.id} {...controls(p)}>
          <span className="pareto-number" style={p.paint}>{p.number}</span>
          <span>{p.rows.map((row) => <strong key={label(row)} style={{ color: agentColor(row) }}>
            {p.rows.length > 1 && <i className="effort-small" aria-hidden="true" style={markerStyle(row)} />}
            {label(row, true)}</strong>)}
            <Ranges point={p} describe={measure.describe} />
            {p.rows.some((row) => low(row) < row.cost!) && <small>High end includes held charges</small>}
          </span>
        </button>)}
      </div>
    </div>
  </figure>;
}
