import type { Study } from "../api/client";
import { agentStyle } from "./benchmarkColor";
import { money, when } from "./cloudFormat";
import { ParetoFront, type PlotRow } from "./ParetoFront";

const percent = new Intl.NumberFormat("en", { style: "percent", maximumFractionDigits: 1 });

// The report publishes the rate and mean cost of covered games. Only rank
// conditions when those measurements cover the exact same slots in this plan.
function chart(study: Study) {
  const cohorts = new Set<string>();
  const rows: PlotRow[] = study.conditions.map((condition) => {
    const preset = condition.name;
    const model = study.models.find((group) => group.conditions.includes(preset));
    const covered = study.slots.filter((slot) => slot.condition === preset && slot.state === "covered")
      .map((slot) => [slot.label, slot.replicate, slot.deck].join("/")).sort();
    const costs = condition.cost_per_valid_game_usd;
    const priced = costs.games === condition.covered && condition.covered > 0
      && covered.length === condition.covered && costs.mean !== null && condition.covered_games_win_rate !== null;
    if (priced) cohorts.add(covered.join(","));
    return { preset, model: model?.model ?? null, effort: model?.reasoning_effort ?? null,
      agent: "No model", cost: priced ? costs.mean : null,
      rate: condition.covered_games_win_rate, front: null };
  });
  const priced = rows.filter((p): p is PlotRow & { cost: number; rate: number } =>
    p.cost !== null && p.rate !== null);
  if (priced.length >= 2 && cohorts.size === 1) {
    for (const p of priced) {
      p.front = !priced.some((q) => q.cost <= p.cost && q.rate >= p.rate &&
        (q.cost < p.cost || q.rate > p.rate));
    }
  }
  const note = priced.length < 2
    ? "One result so far. Compare two configurations on the same games to see the front."
    : cohorts.size > 1 ? "These conditions cover different games, so they are shown without a ranking."
    : "The line shows the best win rate at each budget on the same covered games.";
  return { rows, note };
}

export function StudyScores({ study }: { study: Study }) {
  const { rows, note } = chart(study);
  return <>
    <p className="muted">Published study · {when(study.computed_at)}{study.stale && " · Stale"}</p>
    {study.conditions.map((condition, i) => {
      const row = rows[i];
      const cost = condition.cost_per_valid_game_usd;
      return <article key={condition.name} className="study-score" style={agentStyle(row)}>
        <h3>{[row.model ?? row.agent, row.effort, condition.name].filter(Boolean).join(" · ")}</h3>
        <dl>
          <div><dt>Games covered</dt><dd>{condition.covered} / {condition.planned}</dd></div>
          <div><dt>Wins</dt><dd>{condition.wins}</dd></div>
          <div><dt>Win rate on covered games</dt><dd>{row.rate === null ? "—" : percent.format(row.rate)}</dd></div>
          <div><dt>Mean game cost</dt><dd>{cost.mean === null ? "—" : money(cost.mean)}</dd></div>
        </dl>
        {cost.games < condition.covered &&
          <small>Costs available for {cost.games} of {condition.covered} covered games. Point pending.</small>}
      </article>;
    })}
    <ParetoFront rows={rows} note={note} axis="Mean model + worker cost per covered game (USD)"
      empty="Waiting for covered games with measured costs. Unpriced games stay out of the chart." />
  </>;
}
