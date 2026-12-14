import { useState } from "react";
import type { BenchmarkScore } from "../api/client";
import { agentColor, modelFamily } from "./benchmarkColor";
import { money } from "./cloudFormat";
import "./pareto.css";

type Row = BenchmarkScore["rows"][number];
type Point = { cost: number; rate: number; front: boolean; rows: Row[] };
const rate = new Intl.NumberFormat("en", { style: "percent", maximumFractionDigits: 1 });
const ticks = [0, 1, 2, 3, 4];
function label(row: Row, compact = false) {
  const redundant = compact && row.model && modelFamily(row.model) === row.preset;
  return [row.model ?? row.agent, row.effort, redundant ? null : row.preset].filter(Boolean).join(" · ");
}
const price = (value: number) => value > 0 && value < 0.000001 ? "$" + value.toExponential(1) : money(value);

// Exact ties share a marker and keep every name in the key.
function points(rows: Row[]) {
  const groups = new Map<string, Point>();
  for (const row of rows) {
    const cost = row.paired_model_usd_per_game;
    if (cost == null || row.paired_win_rate == null || row.on_frontier == null) continue;
    const key = cost + "/" + row.paired_wins;
    const point = groups.get(key) ?? { cost, rate: row.paired_win_rate, front: row.on_frontier, rows: [] as Row[] };
    point.rows.push(row);
    groups.set(key, point);
  }
  return [...groups.values()].sort((a, b) => a.cost - b.cost || b.rate - a.rate);
}

function markerPaint(rows: Row[]) {
  const colors = [...new Set(rows.map(agentColor))];
  if (colors.length === 1) return colors[0];
  const slice = 100 / colors.length;
  return "conic-gradient(" + colors.map((color, i) => color + " " + i * slice + "% " + (i + 1) * slice + "%").join(", ") + ")";
}

function tickSize(maximum: number) {
  if (!maximum) return 0;
  const scale = 10 ** Math.floor(Math.log10(maximum / 4));
  return ([1, 2, 2.5, 5, 10].find((n) => n * scale * 4 >= maximum) ?? 20) * scale;
}

export function ParetoFront({ run }: { run: BenchmarkScore }) {
  const [selected, setSelected] = useState<string | null>(null);
  const [hover, setHover] = useState<string | null>(null);
  if (run.rows.length < 2) return null;
  const groups = points(run.rows);
  const priced = groups.reduce((sum, p) => sum + p.rows.length, 0);
  if (priced < 2) return <p className="muted">The Pareto front needs two agents with scored games on the same seeds and settled model costs.</p>;

  const step = tickSize(groups[groups.length - 1].cost);
  const plot = groups.map((point, i) => ({
    ...point, x: step ? 25 * point.cost / step : 50, y: 100 * (1 - point.rate),
    number: i + 1, id: point.rows.map((row) => label(row)).join(", "), paint: markerPaint(point.rows),
  }));
  const front = plot.filter((p) => p.front);
  // The best observed result changes only at a measured price. Don't interpolate.
  const path = front.map((p, i) => i ? "H " + p.x + " V " + p.y : "M " + p.x + " " + p.y).join(" ") + " H 100";
  const active = plot.find((p) => p.id === (hover ?? selected));
  const controls = (p: typeof plot[number]) => ({
    "aria-pressed": p.id === selected,
    "aria-label": [p.id, price(p.cost) + " per game", rate.format(p.rate) + " wins", p.front ? "On Pareto front" : "Dominated"].join(", "),
    "data-front": p.front, "data-active": p === active,
    onMouseEnter: () => setHover(p.id), onMouseLeave: () => setHover(null),
    onClick: () => setSelected(p.id === selected ? null : p.id),
  });

  return <figure className="pareto" aria-label="Pareto front">
    <figcaption>
      <h3>Pareto front</h3>
      <div className="pareto-key"><span>On the front</span><span>Dominated</span></div>
    </figcaption>
    <p>{step ? "The line shows the best win rate within each model budget" : "All plotted agents have zero model cost"}
      {" across " + run.paired + (run.paired === 1 ? " shared seed." : " shared seeds.")}
      {" "}Within each model family, lighter shades mean higher effort.
      {priced < run.rows.length && " Agents with unsettled costs are omitted."}</p>
    <div className="pareto-body">
      <div className="pareto-chart">
        <div>Win rate</div>
        <div className="pareto-plot">
          {ticks.map((t) => <div key={t} className="pareto-y" style={{ bottom: t * 25 + "%" }}><span>{t * 25}%</span></div>)}
          {(step ? ticks : [0]).map((t) => <div key={t} className="pareto-x" data-minor={t % 2 === 1} style={{ left: (step ? t * 25 : 50) + "%" }}><span>{price(t * step)}</span></div>)}
          {step > 0 && front.length > 0 && <svg aria-hidden="true" viewBox="0 0 100 100" preserveAspectRatio="none">
            <path d={path + " V 100 H " + front[0].x + " Z"} fill="#abc7e3" opacity=".08" />
            <path d={path} fill="none" stroke="#abc7e3" strokeWidth="2" vectorEffect="non-scaling-stroke" />
          </svg>}
          {active && <div className="pareto-guide" style={{ left: active.x + "%", top: active.y + "%" }} />}
          {plot.map((p) => <button type="button" key={p.id} className="pareto-pin" {...controls(p)}
            style={{ left: p.x + "%", top: p.y + "%", background: p.paint }}>{p.number}</button>)}
        </div>
        <div className="pareto-axis">Mean model cost per game (USD)</div>
      </div>
      <div className="pareto-agents">
        {plot.map((p) => <button type="button" key={p.id} {...controls(p)}>
          <span className="pareto-number" style={{ background: p.paint }}>{p.number}</span>
          <span>{p.rows.map((row) => <strong key={label(row)} style={{ color: agentColor(row) }}>{label(row, true)}</strong>)}
            <span>{price(p.cost)} per game · {rate.format(p.rate)} wins</span>
          </span>
        </button>)}
      </div>
    </div>
  </figure>;
}
