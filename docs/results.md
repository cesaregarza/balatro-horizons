# Results for seeded cloud runs

`bh results plan` fixes what a comparison will measure before any game is launched.
`bh results report` then turns the seeded runs that played it into files anyone can read
and check. No file the report writes holds a seed, a seed reference or the plan's salt.

## The plan

```
bh results plan --conditions conditions.yaml (--panel panel.json | --count N) --replicates R
```

- **Conditions.** Each condition is one arm of the comparison: a name, the agent, its
  config, deck, stake, the harness commit its runs use and, for a model run, both caps
  (`max_episode_cost_usd` and `max_batch_cost_usd`). The model is the one the agent's entry
  in the config names; the heuristic has none. The plan records each condition's model, its
  resolved deck and stake, its knowledge condition (the config's `skills`:
  `balatro-guide-v1` is the primary condition and `none`, rules only, the ablation) and its
  config digest. The config digest is the digest of the public config a run freezes in its
  manifest, after its deck and stake, and a model run's paid execution and caps, are
  applied as the worker's flags apply them.
- **Admission.** A plan can't change once it's made, so a condition the cloud would refuse
  to launch is refused here, with the cloud's own code, by the checks a launch of one run
  passes. Every agent but the heuristic is a model run: it needs both caps and an OpenAI
  model in the config whose paid limits pass (for example `MODEL_AGENT_UNKNOWN`,
  `MODEL_RUN_NOT_PAID`, `MODEL_REASONING_REPLAY_UNBOUNDED` or
  `EPISODE_CAP_BELOW_RESERVATION`). The heuristic takes no caps. An unknown deck or stake
  is refused too.
- **Making the plan.** The plan is made only from a clean checkout whose HEAD is every
  condition's harness commit; a dirty tree is refused with `HARNESS_TREE_DIRTY`, and another
  commit with `RESULTS_HARNESS_COMMIT_NOT_HEAD`. The public config includes the model
  presets, which come from code, so this is what makes the plan's digest the one its runs
  record.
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
- **Screen.** The exact bytes `plan.json` will hold are searched for every seed and the
  salt, as stored and in lower case, before the map, the salt or the plan is written. A hit
  (a condition's name, agent, config, deck or stake holding a seed) refuses with
  `RESULTS_PLAN_PRIVACY_SCAN_FAILED`. With `--count`, the generated panel is the only file
  written before the screen; a refusal removes the plan's private folder, so nothing is
  left.
- **Replicates.** Any count of one or more. A plan launches nothing: spend and
  parallelism are bounded at launch, by the cloud's caps, the shared ceiling and the live
  worker limit, and each launch needs the owner's go.

## Run facts

When a seeded run's store is imported, the controller writes the run's facts to
`<data-dir>/cloud/facts/<run_id>.json`. Each file is created whole and never rewritten. It
holds:

- the closing reason, when it is a known terminal code, else `unknown`;
- the model the provider served, kept only in a form the controller's record vouches for:
  the run's requested model, or that ID with a dated snapshot suffix (`-YYYY-MM-DD` or
  `-YYYYMMDD`, a real date). Any other ID is written as `different`, never as itself, and a
  run that requested no model has no trusted ID. Across a run's responses, `different`
  comes first: any untrusted ID makes it, even beside a response with no ID. Else `unknown`
  means a response with no valid ID, `none` no provider response, and `mixed` more than one
  trusted form;
- the config digest;
- the knowledge condition;
- the protocol version, kept only when it is one the harness writes (`agent-protocol-v1`
  today); any other is written as `different`, never as itself, and an absent or
  unreadable one as `unknown`.

What the worker's store names isn't trusted. Before the facts are written, their exact bytes
are searched for the run's seed, read from the binding the controller made, and its seed
reference, as stored and in lower case. Facts that hold either, or whose binding can't be
read, aren't written. The import still succeeds, and the log names only
`RUN_FACTS_UNWRITTEN` and the run ID.

A run imported before facts existed, or whose facts weren't written, reads as unknown.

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

A facts file that can't be read is also listed by run ID. Make the report once every
launched run is imported: a run still in flight has no facts yet, and reads
`facts_missing`.

A condition and label's attempts fill its replicates in the order they started, and each
replicate closes at its first valid game. Attempts after every replicate closed are surplus:
listed with a count, and counted only in the measured attempt subtotal.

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
- **Cost.** An attempt's cost is `measured` (its Droplet's settled cost, plus the measured
  spend of a model run) only when its Droplet settled and it either requested no model or
  has a spend record that is final, with no exposure and no open reservation. Every other
  attempt is the first of `unsettled` (no settled Droplet cost), `model_spend_missing` (a
  model run with no spend record) and `model_spend_partial` (a spend record that isn't
  final, or holds exposure or an open reservation, so its measured spend is only a floor).
  Zero model spend counts only for a run that requested no model. The per-game mean, median
  and max use measured valid games only, and `measured_attempt_cost_usd` is the subtotal of
  measured attempts, surplus included, blank when none is measured. Beside them, the report
  counts each other status and gives the coverage: measured games over valid games, and
  measured attempts over all attempts. An unmeasured attempt is left out of the figures, not
  priced, so read them with their coverage.

Between each pair of conditions, the report gives the seed-paired win difference, with the
counts of pairs each side won alone and a seed-cluster bootstrap interval.

The pinning block gives, per condition:

- the requested model and every served model as the facts record it. By the facts' own
  rule, `different` is flagged, and so is no response on a run that requested a model; the
  requested ID, its dated snapshots, `mixed` trusted forms and `unknown` are not, though
  `unknown` stays visible in the served-model counts;
- the harness commits and native fingerprints;
- the certificate generations;
- the protocol versions, as the facts record them: a known version, `different` or
  `unknown`.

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
- a static `index.html`, with no scripts and nothing fetched. It shows every metric above:
  the conditions table has the same columns as `conditions.csv`, and the paired table
  includes its bootstrap interval and diagnostic;
- `SHA256SUMS`.

Before anything is read from the runs, the report checks the plan's private files against
its commitment: each field has its type (each file an object, the labels a list of objects
with a string label and a seed in the panel's format, the salt a hex string), both files
name the plan, the salt is 32 bytes, the map's labels and seeds are each unique, its labels
are the plan's, the algorithm and salt length are the plan's, and the commitment
recomputes. Each failure refuses with its own code (`RESULTS_PLAN_FILES_UNREADABLE`,
`RESULTS_PLAN_FILES_MALFORMED`, `RESULTS_PLAN_FILES_OTHER_PLAN`,
`RESULTS_SALT_LENGTH_INVALID`, `RESULTS_MAP_LABELS_REPEATED`, `RESULTS_MAP_SEEDS_REPEATED`,
`RESULTS_MAP_LABELS_NOT_THE_PLAN_S`, `RESULTS_COMMITMENT_FORMAT_INVALID`,
`RESULTS_COMMITMENT_VALUE_INVALID` or `RESULTS_COMMITMENT_MISMATCH`).

The files are rendered in memory first. Every byte is searched for each seed, each seed
reference and the salt, both as stored and in lower case. Any hit fails the command with
`RESULTS_PRIVACY_SCAN_FAILED` before any directory or file is created. Otherwise the files
are written into a hidden directory beside the output, created owner-only, which then gets
the ordinary mode and is renamed into place. An existing output directory is refused.

## Reproducibility

Keys are sorted, floats have six places and the only time in any file is the plan's own.
The same ledger, facts and plan give byte-identical files on every run, so `SHA256SUMS`
identifies a result exactly.
