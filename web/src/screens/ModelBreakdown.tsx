import { useState, type CSSProperties } from "react";
import type { BenchmarkScore, PositionGame } from "../api/client";
import { Bars } from "./Bars";
import { agentColor } from "./benchmarkColor";
import { money } from "./cloudFormat";
import { ParetoFront, winRate, type Measure, type PlotRow } from "./ParetoFront";
import { gameChoiceLabel } from "./run-library/RunConfiguration";

type Row = BenchmarkScore["rows"][number];
// One agent in one launch: its games in position order, so position j is the same game in
// every launch of a group.
type Series = { id: string; name: string; number: number; color: string; dash: string; row: Row; games: PositionGame[] };
type Group = BenchmarkScore["group"] & { series: Series[] };

const UTC = { year: "numeric", month: "short", day: "2-digit", timeZone: "UTC" } as const;
const day = new Intl.DateTimeFormat("en-GB", UTC);
const minute = new Intl.DateTimeFormat("en-GB", { ...UTC, hour: "2-digit", minute: "2-digit", hourCycle: "h23" });
const share = new Intl.NumberFormat("en", { style: "percent", maximumFractionDigits: 0 });
const one = new Intl.NumberFormat("en", { maximumFractionDigits: 1 });
// A second channel beside color, so two launches of one agent stay apart.
const DASHES = ["", "6 3", "2 3", "8 3 2 3"];
const meanAnte: Measure = { label: "Mean ante", max: 8, tick: String, describe: (value) => "mean ante " + one.format(value) };
const ENDS = [["win", "Win", "#7fc29b"], ["game_loss", "Game loss", "#d98c8c"], ["agent_stop", "Agent stop", "#c9b46b"],
  ["budget_stop", "Budget stop", "#c792d9"], ["failure", "Failure", "#e0a45f"], ["not_scored", "Not scored", "#8b97a8"]] as const;
// Antes 1 to 8, then the win.
const STEPS = Array.from({ length: 9 }, (_, i) => i + 1);

const scored = (game?: PositionGame) => !!game && (game.result === "win" || game.result === "game_loss" || game.result === "other");
const reached = (game: PositionGame) => game.result === "win" ? 9 : game.ante ?? 0;
const attempts = (game: PositionGame) => [game, ...(game.replayed ? [game.replayed] : [])];
const lowCost = (game: PositionGame) => attempts(game).reduce((sum, a) => sum + (a.model_usd ?? 0), 0);
const held = (game: PositionGame) => attempts(game).reduce((sum, a) => sum + (a.held_usd ?? 0), 0);
const highCost = (game: PositionGame) => lowCost(game) + held(game);
const mean = (values: number[]) => values.reduce((sum, v) => sum + v, 0) / values.length;
const games = (count: number, kind: string) => count + " " + kind + (count === 1 ? " game" : " games");

function end(game: PositionGame) {
  if (game.result !== "other") return game.result;
  return game.ending === "AGENT_ABORT" ? "agent_stop" : game.ending === "BUDGET_EXHAUSTED" ? "budget_stop" : "failure";
}

function groupsOf(runs: BenchmarkScore[]) {
  const groups = new Map<string, Group>();
  for (const run of [...runs].filter((r) => r.group && r.positions).sort((a, b) => a.created_at.localeCompare(b.created_at))) {
    const group: Group = groups.get(run.group.label) ?? { ...run.group, series: [] };
    const launch = new Set(group.series.map((s) => s.id.split("/")[0])).size;
    run.rows.forEach((row, i) => group.series.push({
      id: run.created_at + "/" + i, row, number: group.series.length + 1, color: agentColor(row), dash: DASHES[launch % DASHES.length],
      name: [row.model ?? row.agent, row.effort, minute.format(new Date(run.created_at))].filter(Boolean).join(" · "),
      games: run.positions.map((p) => p.games[i]),
    }));
    groups.set(run.group.label, group);
  }
  return [...groups.values()].sort((a, b) => Number(b.verified) - Number(a.verified) || b.label.localeCompare(a.label));
}

const groupName = (g: Group) => [g.stake && gameChoiceLabel(g.stake) + " Stake", g.games + " games",
  "from " + day.format(new Date(g.label))].filter(Boolean).join(" · ") + (g.verified ? "" : " (not verified)");

export function ModelBreakdown({ runs }: { runs: BenchmarkScore[] }) {
  const groups = groupsOf(runs);
  const [picked, setPicked] = useState("");
  const group = groups.find((g) => g.label === picked) ?? groups[0];
  if (!group) return null;
  return <section className="panel breakdown" aria-label="Model breakdown">
    <h2>Model breakdown</h2>
    <label>Stake and games<select value={group.label} onChange={(event) => setPicked(event.target.value)}>
      {groups.map((g) => <option key={g.label} value={g.label}>{groupName(g)}</option>)}
    </select></label>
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
  const ante = measure ? measure === "ante" : !shown.some((s) => s.games.some((g) => g?.result === "win"));
  const toggle = (id: string) => setHidden(hidden.includes(id) ? hidden.filter((h) => h !== id) : [...hidden, id]);
  return <>
    <fieldset className="breakdown-series"><legend>Series</legend>
      {series.map((s) => <label key={s.id}><input type="checkbox" checked={!hidden.includes(s.id)} onChange={() => toggle(s.id)} />
        <Key series={s} />{s.name}</label>)}
    </fieldset>
    <fieldset className="breakdown-measure"><legend>Frontier measure</legend>
      <label><input type="radio" name="frontier-measure" checked={!ante} onChange={() => setMeasure("win")} />Win rate</label>
      <label><input type="radio" name="frontier-measure" checked={ante} onChange={() => setMeasure("ante")} />Mean ante</label>
    </fieldset>
    <ParetoFront title="Frontier" rows={frontier(shown, shared, ante)} measure={ante ? meanAnte : winRate}
      axis="Model cost per game, high end (USD)"
      note={games(shared.length, "shared") + ", scored by every shown series."}
      empty="No shared scored games with settled costs yet." />
    <div className="breakdown-charts">
      <Reach series={shown} />
      <Ends series={shown} />
      <CostDots series={shown} />
      {shown.length > 1 && <HeadToHead series={shown} shared={shared} />}
    </div>
  </>;
}

function Key({ series }: { series: Series }) {
  return <span className="breakdown-key" style={{ background: series.color }}>{series.number}</span>;
}

// Cheapest first, best at a price first, on the high end of each cost range, as the server
// ranks a single launch.
function frontier(shown: Series[], shared: number[], ante: boolean): PlotRow[] {
  const rows = shown.map((s) => {
    const played = shared.map((j) => s.games[j]);
    const settled = played.length > 0 && played.every((g) => g.settled);
    return { ...s.row, name: s.name, front: null as boolean | null,
      cost: settled ? mean(played.map(highCost)) : null, low: settled ? mean(played.map(lowCost)) : null,
      rate: !played.length ? null : ante ? mean(played.map((g) => g.ante ?? 0)) : mean(played.map((g) => Number(g.result === "win"))) };
  });
  let best = [-Infinity, -Infinity];
  for (const row of rows.filter((r) => r.cost !== null && r.rate !== null).sort((a, b) => a.cost! - b.cost! || b.rate! - a.rate!)) {
    const score = [row.rate!, -row.cost!];
    if (score[0] > best[0] || (score[0] === best[0] && score[1] > best[1])) best = score;
    row.front = score[0] === best[0] && score[1] === best[1];
  }
  return rows;
}

function Reach({ series }: { series: Series[] }) {
  const lines = series.map((s) => {
    const played = s.games.filter(scored);
    const shares = STEPS.map((step) => played.filter((g) => reached(g) >= step).length / (played.length || 1));
    return { s, played, shares };
  }).filter((line) => line.played.length);
  const x = (i: number) => (i * 100) / STEPS.length;
  return <figure className="breakdown-chart" aria-label="How far runs get">
    <figcaption><h3>How far runs get</h3>Share of each series’ scored games that reached each ante.</figcaption>
    <svg viewBox="0 0 100 50" preserveAspectRatio="none" className="breakdown-reach">
      {lines.map(({ s, shares }) => <path key={s.id} data-series={s.number} fill="none" stroke={s.color} strokeWidth="2"
        strokeDasharray={s.dash} vectorEffect="non-scaling-stroke"
        aria-label={s.name + ": " + shares.map((v, i) => (i < 8 ? "ante " + (i + 1) : "win") + " " + share.format(v)).join(", ")}
        d={shares.map((v, i) => (i ? "H " + x(i) + " V " : "M 0 ") + 50 * (1 - v)).join(" ") + " H 100"} />)}
    </svg>
    <div className="breakdown-steps">{STEPS.map((step) => <span key={step}>{step < 9 ? step : "Win"}</span>)}</div>
    <ul className="breakdown-legend">{lines.map(({ s, played }) => <li key={s.id}><Key series={s} />{s.name} · {games(played.length, "scored")}</li>)}</ul>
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
  const dots = series.flatMap((s) => s.games.filter((g) => scored(g) && g.settled).map((g, i) => ({ s, g, i })));
  const top = Math.max(...dots.map(({ g }) => highCost(g)), 0) || 1;
  return <figure className="breakdown-chart" aria-label="Cost against progress">
    <figcaption><h3>Cost against progress</h3>Model cost of each game, high end, against the ante it reached. {games(dots.length, "scored")} with a settled cost; a ring marks a held charge.</figcaption>
    <div className="breakdown-dots">
      {dots.map(({ s, g, i }) => <span key={s.id + "/" + i} className="breakdown-dot" role="img" data-held={held(g) > 0}
        aria-label={money(highCost(g)) + " model cost, ante " + (g.ante ?? 0) + (held(g) > 0 ? ", includes held charges" : "") + ", " + s.name}
        style={{ left: (100 * highCost(g)) / top + "%", bottom: (100 * (g.ante ?? 0)) / 8 + "%", background: s.color } as CSSProperties}>{s.number}</span>)}
    </div>
    <div className="breakdown-steps"><span>$0</span><span>{money(top)}</span></div>
  </figure>;
}

function HeadToHead({ series, shared }: { series: Series[]; shared: number[] }) {
  const pairs = series.flatMap((a, i) => series.slice(i + 1).map((b) => [a, b] as const));
  return <figure className="breakdown-chart breakdown-pairs" aria-label="Head to head">
    <figcaption><h3>Head to head</h3>Who got further on each of {games(shared.length, "shared")}.</figcaption>
    {pairs.map(([a, b]) => {
      const further = (x: Series, y: Series) => shared.filter((j) => reached(x.games[j]) > reached(y.games[j])).length;
      const tied = shared.filter((j) => reached(a.games[j]) === reached(b.games[j])).length;
      return <Bars key={a.id + b.id} title={a.number + " · " + a.name + " vs " + b.number + " · " + b.name}
        rows={[["#" + a.number + " further", further(a, b)], ["#" + b.number + " further", further(b, a)], ["Tied", tied]]} />;
    })}
  </figure>;
}
