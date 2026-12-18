import { useState, type CSSProperties, type ReactNode } from "react";
import type { BenchmarkScore, PositionGame } from "../api/client";
import { Bars } from "./Bars";
import { agentColor, markerStyle } from "./benchmarkColor";
import { ParetoFront, stepMoney, tickSize, winRate, type Measure, type PlotRow } from "./ParetoFront";
import { gameChoiceLabel } from "./run-library/RunConfiguration";

type Row = BenchmarkScore["rows"][number];
// One agent in one launch: its games in position order, so position j is the same game in
// every launch of a group.
type Series = { id: string; name: string; number: number; color: string; row: Row; games: PositionGame[]; run: BenchmarkScore };
export type Group = BenchmarkScore["group"] & { series: Series[] };

const UTC = { year: "numeric", month: "short", day: "2-digit", timeZone: "UTC" } as const;
const day = new Intl.DateTimeFormat("en-GB", UTC);
const minute = new Intl.DateTimeFormat("en-GB", { ...UTC, hour: "2-digit", minute: "2-digit", hourCycle: "h23" });
const share = new Intl.NumberFormat("en", { style: "percent", maximumFractionDigits: 0 });
const depth = new Intl.NumberFormat("en", { maximumFractionDigits: 3 });
// A second channel beside color, one per series, so lines tell apart without the legend.
const DASHES = ["", "7 4", "2 3", "9 3 2 3", "4 4", "12 4"];
export const meanAnte: Measure = { label: "Mean ante", ceiling: (highest) => highest <= 4 ? 4 : highest <= 6 ? 6 : 8,
  tick: String, describe: (value) => "mean ante " + depth.format(value) };
const ENDS = [["win", "Win", "#7fc29b"], ["game_loss", "Game loss", "#d98c8c"], ["agent_stop", "Agent stop", "#c9b46b"],
  ["budget_stop", "Budget stop", "#c792d9"], ["failure", "Failure", "#e0a45f"], ["not_scored", "Not scored", "#8b97a8"]] as const;
// Antes 1 to 8, then the win, evenly spaced along an axis.
const STEPS = Array.from({ length: 9 }, (_, i) => i + 1);
const stepLabel = (step: number) => step < 9 ? String(step) : "Win";
const along = (step: number) => ((step - 1) * 100) / (STEPS.length - 1);
const QUARTERS = [0, 0.25, 0.5, 0.75, 1];

const scored = (game?: PositionGame) => !!game && (game.result === "win" || game.result === "game_loss" || game.result === "other");
// A win cleared ante 8 whether or not its ante was recorded; any other game's depth is its
// ante, or unknown.
const anteOf = (game: PositionGame) => game.ante ?? (game.result === "win" ? 8 : null);
const known = (game?: PositionGame) => !!game && anteOf(game) !== null;
// Steps along the ante axis, with the win one step past ante 8.
const reached = (game: PositionGame) => game.result === "win" ? 9 : anteOf(game)!;
const lowCost = (game: PositionGame) => game.model_usd ?? 0;
const held = (game: PositionGame) => game.held_usd ?? 0;
const highCost = (game: PositionGame) => lowCost(game) + held(game);
const mean = (values: number[]) => values.reduce((sum, v) => sum + v, 0) / values.length;
const games = (count: number, kind: string) => count + " " + kind + (count === 1 ? " game" : " games");

function end(game: PositionGame) {
  if (game.result !== "other") return game.result;
  return game.ending === "AGENT_ABORT" ? "agent_stop" : game.ending === "BUDGET_EXHAUSTED" ? "budget_stop" : "failure";
}

export function groupsOf(runs: BenchmarkScore[]) {
  const groups = new Map<string, Group>();
  for (const run of [...runs].filter((r) => r.group && r.positions).sort((a, b) => a.created_at.localeCompare(b.created_at))) {
    const group: Group = groups.get(run.group.label) ?? { ...run.group, series: [] };
    run.rows.forEach((row, i) => group.series.push({
      id: run.created_at + "/" + i, row, run, number: group.series.length + 1, color: agentColor(row),
      name: [row.model ?? row.agent, row.effort, !run.combined && minute.format(new Date(run.created_at))].filter(Boolean).join(" · "),
      games: run.positions.map((p) => p.games[i]),
    }));
    groups.set(run.group.label, group);
  }
  return [...groups.values()].sort((a, b) => Number(b.verified) - Number(a.verified) || b.label.localeCompare(a.label));
}

const groupName = (g: Group) => [g.stake && gameChoiceLabel(g.stake) + " Stake", g.games + " games",
  "from " + day.format(new Date(g.label))].filter(Boolean).join(" · ") + (g.verified ? "" : " (not verified)");

export function ModelBreakdown({ groups }: { groups: Group[] }) {
  const [picked, setPicked] = useState("");
  const group = groups.find((g) => g.label === picked) ?? groups[0];
  if (!group) return null;
  return <section className="panel breakdown" aria-label="Model breakdown">
    <h2>Model breakdown</h2>
    {groups.length > 1 && <label>Stake and games<select value={group.label} onChange={(event) => setPicked(event.target.value)}>
      {groups.map((g) => <option key={g.label} value={g.label}>{groupName(g)} · {[...new Set(g.series.map((s) => s.row.model ?? s.row.agent))].join(", ")}</option>)}
    </select></label>}
    {!group.verified && <p className="muted">This launch’s games couldn’t be checked against other launches, so it’s shown on its own.</p>}
    <Breakdown key={group.label} series={group.series} />
  </section>;
}

function Breakdown({ series }: { series: Series[] }) {
  const [hidden, setHidden] = useState<string[]>([]);
  const [measure, setMeasure] = useState<"win" | "ante" | null>(null);
  const shown = series.filter((s) => !hidden.includes(s.id));
  // Charts 1 and 5 compare only positions every shown series scored.
  const shared = shown.length ? shown[0].games.map((_, j) => j).filter((j) => shown.every((s) => scored(s.games[j]))) : [];
  // Depth comparisons also need every shown series' depth at the position.
  const deep = shared.filter((j) => shown.every((s) => known(s.games[j])));
  const ante = measure ? measure === "ante" : !shown.some((s) => s.games.some((g) => g?.result === "win"))
    || (deep.length > 0 && new Set(shown.map((s) => s.row.model)).size > 1);
  const compared = ante ? deep : shared;
  const toggle = (id: string) => setHidden(hidden.includes(id) ? hidden.filter((h) => h !== id) : [...hidden, id]);
  const choices = <fieldset className="breakdown-series"><legend>Series</legend>
      {series.map((s) => <label key={s.id}><input type="checkbox" checked={!hidden.includes(s.id)} onChange={() => toggle(s.id)} />
        <Key series={s} />{s.name}</label>)}
    </fieldset>;
  return <>
    {series.length > 4 ? <details className="series-picker">
      <summary>Compare models · {shown.length} of {series.length} shown</summary>{choices}
    </details> : choices}
    <fieldset className="breakdown-measure"><legend>Frontier measure</legend>
      <label><input type="radio" name="frontier-measure" checked={!ante} onChange={() => setMeasure("win")} />Win rate</label>
      <label><input type="radio" name="frontier-measure" checked={ante} onChange={() => setMeasure("ante")} />Mean ante</label>
    </fieldset>
    <ParetoFront title="Frontier" rows={frontier(shown, compared, ante)} measure={ante ? meanAnte : winRate}
      axis="Model cost per game, high end (USD)"
      note={games(compared.length, "shared") + (ante ? ", scored with a known ante by every shown series." : ", scored by every shown series.")}
      empty="No shared scored games with settled costs yet." />
    <div className="breakdown-charts">
      <Reach series={shown} />
      <Ends series={shown} />
      <CostDots series={shown} />
      {shown.length > 1 && shown.length <= 4 && <HeadToHead series={shown} shared={deep} />}
    </div>
    {shown.length > 4 && <details className="series-picker">
      <summary>Head to head · {shown.length * (shown.length - 1) / 2} pairs</summary>
      <HeadToHead series={shown} shared={deep} />
    </details>}
    {new Set(shown.map((s) => s.run.created_at)).size > 1 && <PositionGrid series={shown} />}
  </>;
}

function PositionGrid({ series }: { series: Series[] }) {
  return <details className="series-picker">
    <summary>Compare by position · {series[0].games.length} games per series</summary>
    <p className="muted">Each number is the ante reached. A dash means the depth is unknown or the game was not scored.</p>
    <div className="table-wrap"><table className="position-grid" aria-label="Ante by position">
      <thead><tr><th scope="col">#</th>{series.map((s) =>
        <th scope="col" key={s.id} aria-label={s.name} title={s.name}><Key series={s} /></th>)}</tr></thead>
      <tbody>{series[0].run.positions.map(({ position }, i) => <tr key={position}>
        <th scope="row">{position}</th>
        {series.map((s) => {
          const g = s.games[i];
          const step = scored(g) && known(g) ? reached(g) : null;
          return <td key={s.id} title={s.name} style={step ? {
            backgroundColor: `color-mix(in srgb, ${s.color} ${step * 6}%, transparent)`,
          } : undefined}>{step == null ? "—" : stepLabel(step)}</td>;
        })}
      </tr>)}</tbody>
    </table></div>
  </details>;
}

function Key({ series }: { series: Series }) {
  return <span className="breakdown-key" style={markerStyle(series.row)}>{series.number}</span>;
}

// The summary and breakdown use the same positions for both depth and cost.
export function panelDepth(run: BenchmarkScore) {
  const series = groupsOf([run])[0]?.series;
  if (!series?.length) return null;
  const shared = run.positions.map((_, j) => j)
    .filter((j) => series.every((s) => scored(s.games[j]) && known(s.games[j])));
  return shared.length ? { points: frontier(series, shared, true), count: shared.length } : null;
}

// Cheapest first, best at a price first, on the high end of each cost range, as the server
// ranks a single launch.
function frontier(shown: Series[], shared: number[], ante: boolean): PlotRow[] {
  const rows = shown.map((s) => {
    const played = shared.map((j) => s.games[j]);
    const settled = played.length > 0 && played.every((g) => g.settled);
    return { ...s.row, name: s.name, number: s.number, front: null as boolean | null,
      cost: settled ? mean(played.map(highCost)) : null, low: settled ? mean(played.map(lowCost)) : null,
      rate: !played.length ? null : ante ? mean(played.map((g) => anteOf(g)!)) : mean(played.map((g) => Number(g.result === "win"))) };
  });
  let best = [-Infinity, -Infinity];
  for (const row of rows.filter((r) => r.cost !== null && r.rate !== null).sort((a, b) => a.cost! - b.cost! || b.rate! - a.rate!)) {
    const score = [row.rate!, -row.cost!];
    if (score[0] > best[0] || (score[0] === best[0] && score[1] > best[1])) best = score;
    row.front = score[0] === best[0] && score[1] === best[1];
  }
  return rows;
}

// The frontier's plot frame: titled axes, gridlines and tick labels, with the marks inside.
function Frame({ y, x, yTitle, xTitle, children }: {
  y: [string, number][]; x: [string, number][]; yTitle: string; xTitle: string; children: ReactNode;
}) {
  return <div className="pareto-chart breakdown-frame">
    <div>{yTitle}</div>
    <div className="pareto-plot">
      {y.map(([label, at]) => <div key={at} className="pareto-y" style={{ bottom: at + "%" }}><span>{label}</span></div>)}
      {x.map(([label, at]) => <div key={at} className="pareto-x" style={{ left: at + "%" }}><span>{label}</span></div>)}
      {children}
    </div>
    <div className="pareto-axis">{xTitle}</div>
  </div>;
}

const dash = (s: Series) => DASHES[(s.number - 1) % DASHES.length];
const anteAxis = STEPS.map((step) => [stepLabel(step), along(step)] as [string, number]);

function Reach({ series }: { series: Series[] }) {
  const lines = series.map((s) => {
    const played = s.games.filter((g) => scored(g) && known(g));
    const shares = STEPS.map((step) => played.filter((g) => reached(g) >= step).length / (played.length || 1));
    return { s, played, shares, unknown: s.games.filter((g) => scored(g) && !known(g)).length };
  }).filter((line) => line.played.length || line.unknown);
  // A series none of whose depths is known stays in the legend but draws no line.
  const drawn = lines.filter((line) => line.played.length);
  // Each share sits on its own ante's label and holds until the next, so a drop lands on the
  // ante that fewer games reached.
  const ends = new Map<number, number>();
  return <figure className="breakdown-chart" aria-label="How far runs get">
    <figcaption><h3>How far runs get</h3>Share of each series’ scored games of known depth that reached each ante.</figcaption>
    <Frame y={QUARTERS.map((q) => [share.format(q), q * 100])} x={anteAxis}
      yTitle="Share of scored games" xTitle="Ante reached">
      <svg viewBox="0 0 100 100" preserveAspectRatio="none">
        {drawn.map(({ s, shares }) => <path key={s.id} data-series={s.number} fill="none" stroke={s.color} strokeWidth="2"
          strokeDasharray={dash(s) || undefined} vectorEffect="non-scaling-stroke"
          aria-label={s.name + ": " + shares.map((v, i) => (i < 8 ? "ante " + (i + 1) : "win") + " " + share.format(v)).join(", ")}
          d={shares.map((v, i) => (i ? "H " + along(i + 1) + " V " : "M 0 ") + 100 * (1 - v)).join(" ")} />)}
      </svg>
      {drawn.map(({ s, shares }) => {
        const last = shares[shares.length - 1];
        const stacked = ends.get(last) ?? 0;
        ends.set(last, stacked + 1);
        return <span key={s.id} className="breakdown-key breakdown-end" aria-hidden="true"
          style={{ ...markerStyle(s.row), bottom: last * 100 + "%", left: `calc(100% - ${9 + stacked * 20}px)` }}>{s.number}</span>;
      })}
    </Frame>
    <ul className="breakdown-legend">{lines.map(({ s, played, unknown }) => <li key={s.id}><Key series={s} />
      <svg className="breakdown-dash" viewBox="0 0 24 4" aria-hidden="true"><line x1="0" y1="2" x2="24" y2="2" stroke={s.color} strokeWidth="2" strokeDasharray={dash(s) || undefined} /></svg>
      {s.name} · {played.length ? games(played.length, "scored") + (unknown ? ", " + unknown + " with an unknown ante left out" : "")
        : games(unknown, "scored") + ", none with a known ante"}</li>)}</ul>
  </figure>;
}

function Ends({ series }: { series: Series[] }) {
  return <figure className="breakdown-chart" aria-label="How runs end">
    <figcaption><h3>How runs end</h3>Every game of each series that ended or will not run.</figcaption>
    {series.map((s) => {
      const ended = s.games.filter((g) => g && g.result !== null);
      return <div key={s.id} className="breakdown-ends">
        <span><Key series={s} />{games(ended.length, "final")}</span>
        <div>{ENDS.map(([code, label, color]) => {
          const count = ended.filter((g) => end(g) === code).length;
          return count > 0 && <span key={code} role="img" aria-label={label + " " + count} title={label + " " + count}
            style={{ flexGrow: count, background: color }}>{count}</span>;
        })}</div>
      </div>;
    })}
    <ul className="breakdown-legend">{ENDS.map(([code, label, color]) => <li key={code}><span className="breakdown-swatch" style={{ background: color }} />{label}</li>)}</ul>
  </figure>;
}

function CostDots({ series }: { series: Series[] }) {
  const priced = series.flatMap((s) => s.games.filter((g) => scored(g) && g.settled).map((g, i) => ({ s, g, i })));
  const dots = priced.filter(({ g }) => known(g));
  const unknown = priced.length - dots.length;
  const step = tickSize(Math.max(...dots.map(({ g }) => highCost(g)), 0));
  const ticks = step ? [0, 1, 2, 3, 4] : [0];
  // Dots read at the axis's precision, so two costs a tick apart never read the same.
  const cost = stepMoney(step);
  return <figure className="breakdown-chart" aria-label="Cost against progress">
    <figcaption><h3>Cost against progress</h3>Model cost of each game, high end, against the ante it reached. {games(dots.length, "scored")} with a settled cost{unknown > 0 && "; " + unknown + " left out with an unknown ante"}; a ring marks a held charge.</figcaption>
    <Frame y={anteAxis} x={ticks.map((t) => [cost(t * step), step ? t * 25 : 50])}
      yTitle="Ante reached" xTitle="Model cost per game, high end (USD)">
      {dots.map(({ s, g, i }) => <span key={s.id + "/" + i} className="breakdown-dot" role="img" data-held={held(g) > 0}
        aria-label={cost(highCost(g)) + " model cost, ante " + anteOf(g) + (g.result === "win" ? ", won" : "")
          + (held(g) > 0 ? ", includes held charges" : "") + ", " + s.name}
        style={{ left: (step ? (25 * highCost(g)) / step : 50) + "%", bottom: along(Math.max(1, reached(g))) + "%",
          ...markerStyle(s.row) } as CSSProperties}>{s.number}</span>)}
    </Frame>
  </figure>;
}

function HeadToHead({ series, shared }: { series: Series[]; shared: number[] }) {
  const pairs = series.flatMap((a, i) => series.slice(i + 1).map((b) => [a, b] as const));
  return <figure className="breakdown-chart breakdown-pairs" aria-label="Head to head">
    <figcaption><h3>Head to head</h3>Who got further on each of {games(shared.length, "shared")} with a known ante.</figcaption>
    {pairs.map(([a, b]) => {
      const further = (x: Series, y: Series) => shared.filter((j) => reached(x.games[j]) > reached(y.games[j])).length;
      const tied = shared.filter((j) => reached(a.games[j]) === reached(b.games[j])).length;
      return <Bars key={a.id + b.id} title={a.number + " · " + a.name + " vs " + b.number + " · " + b.name}
        rows={[["#" + a.number + " further", further(a, b)], ["#" + b.number + " further", further(b, a)], ["Tied", tied]]} />;
    })}
  </figure>;
}
