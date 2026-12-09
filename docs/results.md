# Results for seeded cloud runs

`bh results plan` fixes what a comparison will measure before any game is launched.
`bh results report` then turns the seeded runs that played it into files anyone can read
and check. No file the report writes holds a seed, a seed reference or the plan's salt.

## The plan

```
bh results plan --conditions conditions.yaml (--panel panel.json | --count N) --replicates R
```

- **Conditions.** Each condition is one arm of the comparison: a name, the agent, the model
  it requests (none for a baseline), its config, deck, stake and the harness commit its
  runs use. The plan records each condition's resolved deck and stake, its knowledge
  condition (the config's `skills`: `balatro-guide-v1` is the primary condition and `none`,
  rules only, the ablation) and its config digest. The config digest is the digest of the
  public config a run freezes in its manifest, after its deck and stake are applied as the
  worker applies them.
- **Making the plan.** Make the plan from a checkout at the conditions' harness commit. The
  public config includes the model presets, which come from code, so a plan made at another
  commit may compute a different digest. Its runs then read as unplanned: the report fails
  closed rather than counting them.
- **Seeds.** Seeds come from a private panel file, or are generated with `bh seeds`'s
  generator into the plan's private folder.
- **Labels.** Each seed gets a public label, S01 to Snn. The order comes from the system's
  random source, so a label says nothing of its seed.
- **Commitment.** The commitment is HMAC-SHA256, keyed with a fresh 32-byte salt, over the
  canonical JSON of the label-to-seed list sorted by label. The list (`map.json`) and the
  salt (`salt.json`) go under the seeded private root, in `results/<plan_id>/`, each created
  exclusively at 0600. The public plan, `<data-dir>/results/<plan_id>/plan.json`, holds the
  plan ID, its creation time, the conditions, the labels, the replicate count and the
  commitment. Publishing the map and salt later lets anyone recompute the commitment and
  check that the labels were fixed before the runs.

## Run facts

When a seeded run's store is imported, the controller writes the run's facts to
`<data-dir>/cloud/facts/<run_id>.json`. Each file is created whole and never rewritten. It
holds:

- the closing reason, when it is a known terminal code, else `unknown`;
- the model the provider served: its ID, `none` with no provider response, or `mixed`;
- the config digest;
- the knowledge condition;
- the protocol version.

A run imported before facts existed, or whose facts couldn't be written (logged as
`RUN_FACTS_UNWRITTEN`), reads as unknown.

## Matching runs to the plan

A run fills a slot (condition × label × replicate) when all of these match the condition:

- its bound seed maps to the label;
- its requested model;
- its deck and stake;
- its harness commit;
- its config digest.

The report lists a run as unplanned, with the reason, and counts it nowhere, when it:

- started before the plan;
- has a seed outside the plan;
- has no facts, facts that can't be read, or facts without a config digest
  (`facts_missing`);
- matches no condition or more than one.

A facts file that can't be read is also listed by run ID.

A condition and label's attempts fill its replicates in the order they started, and each
replicate closes at its first valid game. Attempts after every replicate closed are surplus:
listed with a count, and counted only in the all-attempt cost.

## Metrics

Per condition:

- **Wins.** Ante 8 wins over valid games. A valid game ends in WIN, GAME_LOSS,
  AGENT_PROTOCOL_FAILURE, AGENT_ABORT or BUDGET_EXHAUSTED: the batch accounting's rule,
  unchanged.
- **Intervals.**
  - A Wilson 95% interval.
  - The seed-cluster bootstrap 95% interval, which resamples labels with 10,000 draws from a
    fixed random state.
  - The bootstrap's diagnostic, which says when every seed's mean is the same and the
    interval has collapsed.
- **Coverage.** Valid games over planned slots, and the bounds on the win rate if every
  missing slot had lost or won.
- **Endings by category.** One closed set: win, game_loss, agent_protocol, agent_abort,
  budget, context_limit, token_limit, provider, native, harness, setup, interrupted,
  operator, invalid_evaluation and unknown. Context-limit and token-limit endings have their
  own categories and are not valid games.
- **Ante reached.** A histogram over valid games, as a secondary result.
- **Cost.** Each game's cost is its Droplet's settled cost plus its measured model spend.
  The report gives the mean, median and max over valid games, and the all-attempt total,
  surplus included. An unsettled run is counted, not priced.

Between each pair of conditions, the report gives the seed-paired win difference, with the
counts of pairs each side won alone and a seed-cluster bootstrap interval.

The pinning block gives, per condition:

- the requested model and every served model, flagged when one differs;
- the harness commits and native fingerprints;
- the certificate generations;
- the protocol versions, as the facts record them, or marked declared where they say
  unknown.

The report has no composite score, no 0–100 number and no cost per win.

## Outputs

```
bh results report PLAN_ID [--output DIR]
```

The default directory is `reports/generated/results/<plan_id>/`, which git ignores. It
holds:

- `results.json`, schema `public-results-v1`;
- `conditions.csv`;
- `seeds.csv`: label × condition × replicate → outcome category, or `missing`;
- a static `index.html`, with no scripts and nothing fetched;
- `SHA256SUMS`.

The files are rendered into a hidden directory beside the output. Every byte is searched for
each seed, each seed reference and the salt, both as stored and in lower case. Any hit
deletes everything and the command fails with `RESULTS_PRIVACY_SCAN_FAILED`. Otherwise the
directory is renamed into place. An existing output directory is refused.

## Reproducibility

Keys are sorted, floats have six places and the only time in any file is the plan's own.
The same ledger, facts and plan give byte-identical files on every run, so `SHA256SUMS`
identifies a result exactly.
