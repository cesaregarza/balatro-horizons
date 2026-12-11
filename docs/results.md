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

### A panel of inputs, each with its own deck (`results-plan-v2`)

A panel can instead list inputs, each a seed with its own deck and a role:

```
{"inputs": [{"seed": "...", "deck": "RED", "role": "primary"},
            {"seed": "...", "deck": "RED", "role": "reserve"}, ...]}
```

- **IDs.** IDs follow role and order, with no shuffle: S01 on for the primaries and R01 on
  for the reserves, each in the order the panel lists them. That order is the study's, and
  the commitment fixes it.
- **Refusals.** Each has its own code: a malformed list (`RESULTS_INPUTS_INVALID`), an
  unknown deck (`RESULTS_INPUT_DECK_UNKNOWN`), a seed that appears twice
  (`RESULTS_INPUT_SEED_REPEATED`), and a reserve with no primary of its deck, or no primary
  at all (`RESULTS_RESERVE_WITHOUT_PRIMARY`). Since IDs are derived, a repeated ID can only
  come from a changed file, and verification refuses it with `RESULTS_MAP_LABELS_REPEATED`.
  The study's limits, such as how many reserves a deck has, belong to the panel; no limit
  is checked in code.
- **Conditions.** A condition in a v2 plan names no deck: it takes each input's. Naming one
  is refused with `RESULTS_CONDITION_DECK_SET_BY_INPUTS`. Each deck is admitted on its own,
  from a freshly loaded config, and the condition records `config_digests`, one digest per
  deck, in place of a single digest. Its `deck` is null.
- **Commitment.** The private list holds each input's ID, seed, deck and role, and the
  commitment covers all four. The public plan lists each input's ID, deck and role under
  `inputs`. Verification checks that list against the committed private list, and refuses
  any difference with `RESULTS_PLAN_INPUTS_NOT_THE_MAP`. A changed deck, role or seed, or
  two inputs exchanged, fails the commitment; moved entries fail the labels check.
- **Study policy.** A v2 panel may add `"study_policy": "no-soul-v1"`. The plan then names
  it, and the commitment covers the canonical JSON of `{"inputs": the sorted list,
  "study_policy": the policy}`, so a stripped or changed policy fails with
  `RESULTS_COMMITMENT_MISMATCH`. An unknown policy is refused when the plan is made and
  when it is read (`RESULTS_STUDY_POLICY_UNKNOWN`), and a policy on a panel of seeds or a
  v1 plan with `RESULTS_STUDY_POLICY_NEEDS_INPUTS`. A v2 plan without one commits to its
  list alone, as before. The plan's policy only counts; the check runs on a batch launched
  with `--soul-check`, as [the cloud runner](cloud-runner.md) describes. How a plan with a
  policy counts is under [Study policy counting](#study-policy-counting).
- **Launching.** Launch one seeded batch per deck, with `--deck` set to that deck, from a
  private seed file holding that deck's primaries in ID order. A run matches its input by
  its bound seed. No path here launches a reserve: a reserve runs only when a substitution
  makes it an input in its own right.
- **Older plans.** A panel of seeds, or `--count`, still makes a `results-plan-v1` plan,
  and a v1 plan loads, verifies and reports as before.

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
  unreadable one as `unknown`;
- for a run launched under the study policy, `soul_check`, the coverage marker: the check,
  the policy and how many observations it read, written only when the game's attestation
  names this run, its record's policy and the imported fresh episode that ended in a valid
  game's outcome (`WIN`, `GAME_LOSS`, `AGENT_PROTOCOL_FAILURE`, `AGENT_ABORT` or
  `BUDGET_EXHAUSTED`), and whose summary holds that attestation's completed digest, as
  [the cloud runner](cloud-runner.md) describes. Every other run's facts have no such key,
  so their bytes are as before. Only a plan with a study policy counts it.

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
- matches no condition or more than one;
- in a v2 plan, has a reserve's seed (`reserve_not_substituted`).

In a v2 plan, a run matches a condition only on its input's own deck, taken from the
verified private list. Its recorded deck, when there is one, must be that deck, and its
config digest must be the condition's digest for that deck. A run on another deck matches
nothing. Only primaries have slots, so a v2 condition plans primaries × replicates, paired
by input ID and replicate.

A facts file that can't be read is also listed by run ID. Make the report once every
launched run is imported: a run still in flight has no facts yet, and reads
`facts_missing`.

A condition and label's attempts fill its replicates in the order they started, and each
replicate closes at its first valid game. Attempts after every replicate closed are surplus:
listed with a count, and counted only in the measured attempt subtotal.

### Study policy counting

A plan with a study policy counts so that no later attempt can rescue a slot. Only the
original primaries are planned: nothing here retries, resumes, redraws or substitutes.

- **Which slot a run is.** From what was written at its launch, never from its facts: its
  label from its private record and bound seed, its condition from the ledger's requested
  model, harness commit and config path (unset is `configs/smoke.yaml`) and the private
  record's deck and stake, which a run launched without them fits either way. So a
  policy plan refuses a condition whose `config` isn't in the one form a launch accepts
  and records (`RESULTS_CONFIG_PATH_NOT_CANONICAL`), when it is made and when it is read.
- **Runs out of the plan.** One that started before the plan, whose ledger launch facts
  fit no condition, whose seed isn't the plan's, or that is a reserve's, is listed under
  `unplanned_runs` with why. The ledger's proof is asked first, so a run whose private
  record is lost but that the ledger shows is another launch stays unplanned.
- **Runs that can't be placed.** One with no private record (`private_record_missing`), a
  record that can't be read or validated (`private_record_unreadable`), an unreadable seed
  (`seed_unavailable`), or launch facts that fit more than one condition
  (`condition_ambiguous`), is listed under `unassignable_attempts` with why. It could have been the first attempt at replicate 1 of any slot it fits (its own
  label when its seed reads, else every primary). Each such slot still open, or closed by
  an attempt that started after it, is `unresolved`: never covered, paired or counted in
  the covered rate, whatever order the runs arrived in. A slot that closed before it is
  untouched. It never produces a win, and the range never passes `planned`.
- **When a slot closes.** At its first attempt, except one shown not to have played: its
  start was never sent, or the private record judged it unplayed and its outcome is known
  and isn't a stop. An attempt not yet judged, or judged unplayed with no outcome, which
  could be a stop not yet home, holds the slot. Either Soul stop always closes it. Later
  attempts at a closed slot are surplus.
- **Its state.** By the closing attempt: `covered` when it ended in a valid result and its
  facts are readable, carry the condition's config digest for the deck and the policy's
  marker; `uncovered` for a valid result otherwise; `stopped` after a Soul stop, which is
  never refilled; and `incomplete` after any other ending, an unknown one included. A
  slot with no closing attempt is `open`. Missing or unreadable evidence never leads to a
  substitution.
- **What is observed.** Only a covered game is an observed win or loss. Each condition
  gives `planned`, `covered` and the count of each state, and `win_count_range`: from the
  covered wins (`low`), every other slot a loss, to the covered wins plus every slot not
  covered (`high`), as counts out of `planned` with their rates beside. The range is the
  headline. `covered_games_win_rate`, with its Wilson interval, is the covered games' own
  rate, secondary and never the panel's; `valid`, `win_rate`, `wilson_95` and
  `missing_outcome_bounds` are left out.
- **Slots not covered.** `unresolved_slots` lists every slot neither covered nor open, by
  the run that makes it so, with its reason, its evidence and its cost and cost status.
  The evidence is the first that holds: `facts_missing` (missing, unreadable or with no
  digest) or `facts_mismatch` (another config digest), then for a stop `durable` or
  `receipt_unwritten`, then `no_marker`, or `no_valid_result` when the facts carry the
  marker but the game ended without a valid result; an unresolved slot's is `unassignable` or
  `unbound_replicate`, below.
- **Pairs.** Only a slot covered under both conditions pairs; each side's other slots are
  counted by state under `unpaired`. Each deck's row gives the same counts.
- **Replicates.** Nothing binds an attempt to a replicate at launch, and a relaunch of
  replicate 1 looks the same as replicate 2. So under a policy only replicate 1 is ever
  filled. Every later attempt at a condition and label is surplus, and while one exists
  that label's later replicates are `unresolved`, listed by the first such attempt with
  evidence `unbound_replicate`; with none they are `open`. Replicates after the first are
  never scored or paired until an attempt-to-replicate binding exists, and that binding
  is a prerequisite for a multi-replicate study. A plan may still declare them.

A published report is never rewritten: a report's output that exists is refused
(`RESULTS_OUTPUT_EXISTS`). Facts that arrive later change no published report; a report
made after them, to a new output, is a revision under its own record, never a
replacement, and the slots its runs closed are the same. A later reserve for a stopped slot
would be a separate, audited revision under its own go.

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
  own categories and are not valid games. A Soul stop is soul_stop or
  soul_check_unreadable by its outcome, and never a valid game; the two columns appear,
  together, only in a report with at least one, so a report without one reads as before.
- **Ante reached.** A histogram over valid games, as a secondary result.
- **Rounds reached.** Under `secondary`: a histogram of the rounds valid games reached,
  with the count of valid games that recorded no round, and of those that recorded no ante,
  each left out of its measure.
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
counts of pairs each side won alone and a seed-cluster bootstrap interval. Pairs are matched
by label and replicate.

Each pair also gets a `comparison` block, read from the conditions' resolved settings:

- **Isolated:** the two differ in exactly one of knowledge condition, stake, deck and
  model (the `axis`), and every other setting is shown equal: the served model snapshot,
  the reasoning effort, both caps, the protocol version, the harness commit and the native
  fingerprint.
- **Confounded:** one of the four differs, and `also_differs` names the other settings
  that differ or can't be shown equal. A harness commit difference confounds like any
  other; no equivalence of two commits is applied silently.
- **Not compared:** they differ in none of the four, or in two or more
  (`differing_axes`). The win difference is still given, but the page marks the pair
  "not compared" and it gets no progress measures.

Shown equal means equal on evidence. The served snapshot is the one dated snapshot every
counted run's facts name: a name ending in a `-YYYY-MM-DD` or `-YYYYMMDD` suffix with a real
date, by the facts' own rule, whether the provider resolved a requested alias to it or a
requested dated snapshot was echoed back. An undated alias echoed back is not evidence,
since the provider may serve any snapshot under it, and neither is a requested name or a
receipt of `mixed`, `unknown`, `different` or no response. Two heuristic conditions, which
request no model, match. The pinning block still lists every receipt as served.
With the model as the axis, the snapshot is left out. The protocol version and the native
fingerprint must each be one value across the condition's counted runs, and a condition
with no runs shows none of them. The reasoning effort is read from the agent's model
entry in the condition's own config at its pinned harness commit, with the deck, stake and
caps applied as the plan applied them; it counts only when that config's digest is the
condition's recorded one, which every counted run matched. Otherwise it reads `unknown`.

For a compared pair, `secondary` holds two progress measures, `rounds_reached` and
`ante_reached`, below the Ante 8 win measures and labelled secondary. Over the pairs where
both games are valid and both recorded the value, each gives:

- the mean of left minus right;
- how many pairs it used, how many valid pairs it left out for a missing value, and how
  many planned pairs lacked two valid games;
- how many pairs each side was higher in, and the ties;
- a seed-cluster bootstrap interval and its diagnostic.

By a predeclared reporting convention, the interval is given only from five matched pairs
up. Below five, the difference and every count are given and the diagnostic says
`fewer_than_minimum_pairs`; with no pairs, there is no difference either.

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
  the conditions table has the same columns as `conditions.csv`, the paired table
  includes each pair's comparison and its bootstrap interval and diagnostic, and a
  secondary section gives each compared pair's progress measures;
- `SHA256SUMS`.

A v2 report also gives each condition's planned slots, attempts, valid games and wins per
deck, and the screened mix of primaries and reserves per deck. It carries the headline "A
result for this screened, deck-weighted panel, not random <stake>", naming the conditions'
stake. For the comparisons, a per-input condition's deck is the ID-to-deck map, and its
reasoning effort is read unknown unless every deck's digest matches and all decks give one
effort.

Under a study policy, `conditions.csv` and the conditions table take the slot states, the
win-count range and the covered games' rate in place of the valid games, their rate and the
missing-outcome bounds. The page opens with each condition's fixed-panel win counts and a
table of every stopped or uncovered slot, `seeds.csv` names an uncovered slot `uncovered`,
and the paired table counts each side's unpaired slots.

Before anything is read from the runs, the report checks the plan's private files against
its commitment: each field has its type (each file an object, the labels a list of objects
with a string label and a seed in the panel's format, the salt a hex string), both files
name the plan, the salt is 32 bytes, the map's labels and seeds are each unique, its labels
are the plan's, the algorithm and salt length are the plan's, and the commitment
recomputes. Each failure refuses with its own code (`RESULTS_PLAN_FILES_UNREADABLE`,
`RESULTS_PLAN_FILES_MALFORMED`, `RESULTS_PLAN_FILES_OTHER_PLAN`,
`RESULTS_SALT_LENGTH_INVALID`, `RESULTS_MAP_LABELS_REPEATED`, `RESULTS_MAP_SEEDS_REPEATED`,
`RESULTS_MAP_LABELS_NOT_THE_PLAN_S`, `RESULTS_COMMITMENT_FORMAT_INVALID`,
`RESULTS_COMMITMENT_VALUE_INVALID` or `RESULTS_COMMITMENT_MISMATCH`). A v2 plan also refuses
public inputs that differ from the private list (`RESULTS_PLAN_INPUTS_NOT_THE_MAP`). The
schema field itself isn't committed, so a plan whose schema isn't v2 but whose private
entries hold more than a label and a seed, or a v2 plan whose entries hold only a label and
a seed, is refused with `RESULTS_PLAN_SCHEMA_NOT_THE_MAP`.

The files are rendered in memory first. Every byte is searched for each seed, each seed
reference and the salt, both as stored and in lower case. Any hit fails the command with
`RESULTS_PRIVACY_SCAN_FAILED` before any directory or file is created. Otherwise the files
are written into a hidden directory beside the output, created owner-only, which then gets
the ordinary mode and is renamed into place. An existing output directory is refused.

## Reproducibility

Keys are sorted, floats have six places and the only time in any file is the plan's own.
The same ledger, facts and plan give byte-identical files on every run, so `SHA256SUMS`
identifies a result exactly.
