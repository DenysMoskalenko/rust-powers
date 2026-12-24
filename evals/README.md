# Evaluation Scenarios

One file per skill: `evals/<skill>.md`. These are the acceptance tests for skill behaviour.
A change that alters what a good agent response looks like updates the matching file in the
same commit.

Drafts written during authoring live in `tmp/evals/<skill>.md` and are moved here during
integration. Only `evals/` is tracked.

## Format

`scripts/validate_skills.py` parses every file, so the headings and labels below are exact:
the same characters, the same case, a plain hyphen in `Eval N - name`, a colon after each
bold label, and `-> ` followed by a backticked skill name on every should-not-load line.

```markdown
# <skill-name>

### Triggering

**Should load**

1. <prompt a user would actually type>
2. ... (five or more, including the crate and API names a reader arrives with)

**Should not load**

1. <prompt> -> `<skill-that-should-win>`
2. ... (five or more, each naming the owning skill)

### Eval 1 - <short name>

**Prompt**: <what the user asks>

**Fixture**: scaffold

**Must produce**:

- <observable, checkable property of a good answer>

**Must not produce**:

- <the specific wrong pattern this eval exists to catch>

### Probe 1 - <short name>

**Prompt**: <a realistic request that tempts the one mistake this probe exists to catch>

**Fixture**: scaffold

**Wrong answer**: `<JavaScript regex matching the mistake in code, never in a warning about it>`

**Right answer**: `<JavaScript regex that a correct answer contains>`
```

What the validator checks: one `### Triggering` heading; a `**Should load**` block with at
least five `N. ` lines; a `**Should not load**` block with at least five `N. ` lines, each
containing `` -> `skill` ``; at least three `### Eval N - <name>` headings, each followed by
the three labelled lines `**Prompt**:`, `**Must produce**:`, `**Must not produce**:`; every
`### Probe N - <name>` block has `**Prompt**:` and backticked `**Wrong answer**:` and
`**Right answer**:` lines (without the second, an empty reply passes); a `**Fixture**:` line,
where present, is `scaffold` or `empty`.

`**Note**:` is optional and written for maintainers. The prompt ends at the next `**` label, so a
note placed after `**Prompt**:` never reaches the model under test: put there what a reader of the
eval needs to know and the model must not be told.

`**Fixture**:` is optional. It says what the working directory holds when the case runs:
`scaffold` (the default) is a copy of `skills/rust-scaffolding/assets/app/`, with the skill's
add-when-needed crate uncommented in `Cargo.toml` for rust-nats and rust-redis; `empty` is an
empty directory, the default for rust-scaffolding. The copy leaves out the template's `AGENTS.md`
and `CLAUDE.md`, so a case tests the descriptions and not that load line. The crate versions live
in that `Cargo.toml`, so prompts do not name them.

Rules:

- Should-not-load prompts must name the skill that should win instead. That is how
  ownership boundaries get tested, not just asserted.
- "Must produce" items are observable in the answer: a named API, a file path, a specific
  rule being applied. Not "is helpful".
- "Must not produce" is the point of the eval. Write the failure you actually saw or
  expect, not a generic warning.
- An eval never contradicts its skill or a sibling skill. The status a skill maps an error
  to, the file a rule lives in, and the skill that owns a topic are read from the skills,
  not remembered.
- Should-load prompts use the words a user types, not phrases copied from the description.
  Should-not-load prompts are near misses: a request a sibling owns that shares words with
  this skill.
- A probe tests one rule the skill states, `## Important` rules first. Its wrong-answer regex
  matches the mistake in code (`route\(\s*"[^"]*/:`), so an answer that warns against the
  mistake still passes.

## Running the suite

`make evals` turns these files into cases for `claude plugin eval` and runs them. Every run is
a billed model call on your account, so the suite is not part of `make check` or CI: run it
before a release, when a new model ships, and after any description change.

`scripts/build_eval_cases.py` writes a clean copy of the plugin to the gitignored
`evals/.run/`, with one case per prompt under `evals/.run/cases/<skill>/`:

- every should-load prompt checks that the skill fired;
- every should-not-load prompt checks that it did not fire and that the named sibling did;
- every eval gets one judged grader per `Must produce` and `Must not produce` line, run with and
  without the plugin, so the score difference shows what the skill adds;
- every probe gets a regex grader, run with and without the plugin.

Pass options through `EVAL_ARGS`, for example
`make evals EVAL_ARGS="--model <full-model-id> --tag rust-nats"`; without `--model` the result does
not record which model ran. Each case is tagged with its skill and one of `trigger`, `eval` or
`probe`. Results land in `evals/.run/cases/results/`;
`python3 scripts/summarize_evals.py <result.json>...` turns `--json` output into the per-case
summary kept in `maintenance/`. An eval's score is the share of its Must lines met; broken Must not
lines, which an empty reply passes, have their own count, and Δ loaded leaves out the runs where the
skill never fired. A run whose paid graders were skipped, or that failed before it was graded, is left
out of the mean and counted in the last column; an arm with no graded run has no Δ.

A rebuild replaces everything under `evals/.run/` except the `results/` directories. `--out` takes
an unused path or one this script made before.

Costs and limits, from the September 2026 run on Opus 5.5 (`maintenance/eval-results-2026-09-23.md`):

- The full suite at two runs per arm cost about $300, and judge calls were about an eighth of
  that. `--max-cost-usd` caps the agent runs but not the judge calls, so set it that much lower.
- The default Haiku judge failed about 25 bullets that the reply plainly satisfied, mostly in
  replies over 15 KB. Before you act on a small Δ, re-grade with `--judge-model sonnet`, and
  keep each Must line a single requirement that can be checked on its own.
- Trigger cases don't need a baseline arm: pass `--ablation none --tag trigger`.

## Grading files from an editable run

The regular suite only reads replies, so nothing in it proves that the code compiles. Two opt-in
cases under `artifacts/` let the agent write files: `rust-scaffolding.artifact` scaffolds a
hyphenated `library-svc`, and `axum-service.artifact` adds a route to a small service with its own
error type and tuned limit, which must both survive. Neither has been run on a model yet.

After the usual approval of case, arms and cost cap, run one case and keep its workspaces:

```bash
python3 scripts/build_eval_cases.py
claude plugin eval evals/.run --eval-dir artifacts --case axum-service.artifact \
  --runs 1 --ablation with-without --scaffold --keep-temp --allow-tools Write Edit \
  --max-cost-usd "$CAP" --no-publish
```

`rust-scaffolding.artifact` also needs `Bash` in `--allow-tools`, and `--ablation none`: its grader
checks for the template's own files and names, which no baseline could guess. The regex grader inside each case
is only a smoke signal. The result comes from building the directory that `--keep-temp` printed
for each arm, which runs the agent's code, so use a sandbox:

```bash
python3 scripts/grade_eval_workspace.py existing "$WORKSPACE"
python3 scripts/grade_eval_workspace.py greenfield "$WORKSPACE"   # needs Docker or TEST_DATABASE_URL
```
