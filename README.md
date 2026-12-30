# pfiles-ci

Shared CI gate for **p-files** — version-agnostic Odoo code where one source
file expands to the right code for each edition.

A repo calls this workflow instead of copying it. The scripts live here, not
in the calling repo, so a fix reaches everyone.

---

## Why

A p-file is the source for **all** editions:

```
crm_lead.p.py ──preprocess -D VERSION=18.0──▶ crm_lead.py  (Odoo 18)
              ──preprocess -D VERSION=20.0──▶ crm_lead.py  (Odoo 20)
```

That gives one bug fix reaching every edition at once — and five ways to
break silently:

| Failure | Consequence |
|---|---|
| Output not regenerated after a p-file change | Odoo runs old code |
| Hand-edited output | Overwritten at the next expansion; the edit is lost |
| Source file with no p-counterpart | The file is never expanded |
| 20.0-specific code without `# #if` | Works on one edition, fails on another |
| p-files drifting apart between branches | Fixes get lost when someone edits another branch |

The gate measures all five. Without it, the failures surface when someone
happens to look.

## Why maintain one source instead of one branch per edition

Odoo ships a new edition every year. Each one is a maintenance obligation:
APIs move, view formats change, security data changes shape, modules are
renamed or removed. The changes are individually small — a renamed field, a
`view_mode` that became `list`, a CSV that gained a column — but they arrive
every year, in every module, and they must be handled whether or not anyone
asked for a new feature.

The usual answer is one branch per edition. It works, and then it does not.
A bug fix written on 18.0 has to be carried to 19.0 and 20.0 by hand. Past a
few modules the branches drift: a fix lands on one, is forgotten on another,
and the difference stays invisible until someone upgrades. The maintenance
cost is not the porting — it is keeping the ports in agreement.

A p-file turns that inside out. There is **one** source, and the edition
differences live inside it as a handful of directives:

```
    # #if VERSION >= "20.0"
    'security/ir.access.csv',
    # #else
    'security/ir.model.access.csv',
    # #endif
```

A bug is fixed once and reaches every edition at expansion time. The yearly
port stops being "copy the code and adapt it" and becomes "find the places
where this edition differs, and write them down". That is a smaller,
reviewable change — and the result is still a single file that keeps working
for the editions you already support.

The directives are also why this needs a gate. Once edition differences live
in conditionals inside one file, a mistake no longer looks like a broken
branch: it looks like a file that expands cleanly and then fails to load on
exactly one edition. That is what this workflow checks, per edition, on every
change.

---

## What it checks

Four gates plus a sync check:

| # | Gate | Asks | Fails when |
|---|---|---|---|
| 1 | **Coverage** | Is every source file a p-file or generated? | A hand-written file has no p-source |
| 2 | **Expansion** | Does committed output match the p-files? | Output is stale (`STALE`) |
| 3 | **Syntax** | Are the directives written correctly? | `#if` instead of `# #if` |
| 4 | **Build** | Does it compile and parse? | `compileall` or XML parse fails |
| — | **Sync** | Are the same p-files on every edition branch? | Drift between branches |

### A failing expansion is repaired, but never by the check itself

Gate 2 compares the committed output with the expansion of its own p-file. When
they differ the gate fails — as it must: shipping a database with un-expanded
code is wrong whichever of the two is newer.

Reporting is not fixing, though. The repair needs no judgement: **the p-file is
the source**, so the output is regenerated from it. That is a **separate
workflow**, `.github/workflows/pfiles-repair.yml`, woken by the failing run:

```yaml
on:
  workflow_run:
    workflows: ["pfiles"]      # the caller's top-level name
    types: [completed]
```

and it does the one mechanical half:

```bash
python .github/pfiles-expand.py --repo . --version "$VERSION" --write
```

then commits the regenerated output and verifies on the pushed tree.

**Why two workflows and not one run with `needs:`** — the red run has to stay
where the evidence is:

| | One run (`needs:`) | Two runs (`workflow_run`) |
|---|---|---|
| The red run | the repair runs *inside* it, and the run ends green | stays red, on the commit that actually had the drifted file |
| Which commit? | you have to open the run and read the jobs | the red run **is** the answer, and the repair run names the same SHA |
| The repair | a job in someone else's log | its own run, its own log, its own verdict |

The gate is check-only and read-only; `pfiles-repair.yml` is the only workflow
with `contents: write`. It repairs only when gate 2's job failed — a `sync`
failure means the *editions* disagree about a p-file, which one branch cannot
fix and which needs a human to choose a source branch.

What the repair deliberately does **not** do:

| It does not | Why |
|---|---|
| **write a p-file** | Lifting code from the output into the source is an active decision — is this new code, a bug fix, a version bump? — and belongs to a human or an agent reading the diff. Automation that guesses there would rewrite the source with its own output, and the point of p-files (one source, expanded per edition) would be gone. |
| **run `pfiles-sync --apply`** | That compares *branches*. On a single branch it answers `Nothing to do` (measured) and leaves the drift. Choosing a source branch (`--from`) is a human decision anyway. |
| **add files** | A p-file with no committed output is a coverage gap for gate 1 to report, not something to fill in. |

So the two halves of the rule: the gate always *reports* drift, and it
regenerates the *output* from the p-file. Whether the drift was new code worth
keeping is the one question it must never answer for you.

### The mail: what GitHub's own mail does not say

GitHub notifies on a red workflow (`notifications@github.com`). That mail says
*something* is red. It cannot be changed -- it is GitHub's -- and it does not
say which file, which branch, which module, or who pushed.

`pfiles-repair.yml` sends a mail of its own, built from the same findings the
gate failed on:

| Signal | Says |
|---|---|
| `sync` failed | which p-files/modules are missing on which branch, plus the commit, the author and the exact `--apply --from <branch>` command. No repair exists: choosing the source branch is a human decision |
| `expansion` failed | which output files differ from their p-file, plus the commit and the author. The repair has already run, so the mail is for information |

Mail is sent over SMTP and needs repo (or org) secrets:

```
SMTP_HOST   SMTP_PORT (default 587)   SMTP_USER   SMTP_PASS   SMTP_FROM
```

⚠ **Without `SMTP_HOST` it is a silent no-op.** A broken mail path must never
fail the gate -- the red run is already the evidence. So it can be rolled out
one repo at a time: a repo without the secrets still gets its gate, just no
mail of its own.

The recipient is the **author of the commit** (`%ae` of the triggering SHA),
with the committer shown too when it differs (a rebase or a bot has a different
committer). Git does not record who *pushed* -- that lives only in the server
log -- so the author is the closest there is.

### There is deliberately no install gate

The gate used to carry a fifth job, `install`: a per-edition matrix that
cloned OCB, started PostgreSQL and installed every module in a clean database.
It was never part of the p-file check — it grew in while the gate was being
built — and it turned the gate into a full Odoo installation: about 1h50m per
edition, needing Enterprise dependencies on the runner, and reporting
environment gaps that say nothing about the p-files. A red gate could mean
"your p-files drifted" or "the runner lacks langchain_core".

Removed 2026-12-30, agreed with the gate's author. The p-file check answers
whether the p-files are consistent and expand; whether the modules install is
a separate question, answered where the modules actually run.

`scripts/pfiles-install.sh` and its tests remain. It is still a runnable gate
for one module on demand:

```
.github/pfiles-install.sh 20.0 /tmp/expand/module module   # rc 0 OK, 4 ENV, 6 MODULE
```

### The manifest version names no edition

Gate 1 also checks the manifest of every p-file module. Its version is the
plain module version — `'1.0.0'` — on every edition, and no `#if VERSION`
chain. Odoo adds the series itself when it loads the module, in
`adapt_version()`:

```
adapt_version('1.0.0')  ->  '18.0.1.0.0'   on 18.0
                        ->  '20.0.1.0.0'   on 20.0
```

A literal prefix is not merely redundant:

* on its own edition `adapt_version()` passes it through, so the manifest just
  repeats what Odoo would have added;
* on any other edition the string does not start with that series, so
  `adapt_version()` prefixes it **again** → `20.0.18.0.1.0.0`, which fails its
  version regex and raises `ValueError`. `get_manifest()` re-raises for an
  installable module, so the **whole registry load** can fail.

An `#if VERSION` chain is not a fix either — it makes the p-file
edition-specific, which is the thing p-files exist to avoid.

Migrate a repo with:

```bash
.github/pfiles-manifest-version.py --repo . --check   # what would change
.github/pfiles-manifest-version.py --repo . --apply   # strip it
```

The migration **removes** the prefix. It does not write a chain, and it
collapses an existing chain into the single version line it produced.

### Environment error vs broken module

`pfiles-install.sh` distinguishes three outcomes:

| Outcome | Means | Fails? |
|---|---|---|
| **OK** | The module installed | No |
| **MODULE** | Odoo started, the module failed to load | **Yes** — code defect |
| **ENV** | Odoo/DB/dependency could not start | No, but counted and named |
| **MODULE (owner named)** | A data file in a *dependency* is broken | **Yes** — but the message names the dependency |

A missing dependency must not send the developer looking inside their own
module. The script reports how many of the total were proved, and an edition
where **no** module could be proved fails — a gate that achieved nothing must
not look like a gate that approved everything.

The classification is only worth something if it is **specific**. These four
cases all print a message naming the module under test, and only the last one
is that module's fault:

| What the log says | Real cause | Classified as |
|---|---|---|
| `You try to install module "x" that depends on module "y". But the latter module is not available` | `y` is not on the addons path | ENV, names `y` |
| `Unable to install module "y" ... external dependency is not met` | a pip/system package `y` needs is missing | ENV, names `y` and the package |
| `ModuleNotFoundError` raised from `y/...` | same thing, different traceback shape | ENV, names `y` and the package |
| `y` is `uninstallable` in the registry | `y` inherited a defect from something it needs | ENV, names `y` |
| `Invalid view type`, `xpath cannot be located`, `ValueError` in `x`'s own files | the module's code is wrong | **MODULE** |
| `Invalid view type`, `xpath cannot be located` in `y`'s files | a dependency's code is wrong, and `x` sits above it | **MODULE**, names `y` |

Getting this wrong is not cosmetic. When a missing Python package inside
`partner_builtwith` was reported as a defect in `crm_builtwith`, the developer
was sent to read their own code — which was correct — and CI mailed about a
module that was never broken.

The last row matters for the mail: Odoo installs the whole dependency chain, so
one broken view in a dependency fails every module above it. Each of them used
to get its own failure annotation, so one defect produced a mail per dependent
module. The edition still fails (the chain really is uninstallable), but the
message now names the file to open.

### The script tests the edition it names

The script checks out nothing itself; it reads the edition from its first
argument and refuses to run if the tree it is pointed at is a different
series. When the CI job existed it checked out **its own** edition branch
rather than the triggering one, so the 20.0 leg never tested an 18.0 tree.
That job is gone; if you call the script yourself, `PFILES_OCB_SRC` and the
edition argument are your responsibility.

### Local runs name their own interpreter

`pfiles-install.sh` runs `odoo-bin` with `$PYTHON`, which defaults to `python3`.
A run inside an Odoo venv is **not** right: PATH gives the system python, which
lacks `babel`/`decorator`, so `odoo-bin --version` crashes and the script
reports *"wrong edition would run"* for a tree that is perfectly fine.

```bash
PFILES_PYTHON=/opt/odoo/pfile/20.0/venv/bin/python \
PFILES_OCB_SRC=/opt/odoo/pfile/20.0/src \
PFILES_DB_FRESH=1 \
  .github/pfiles-install.sh 20.0 /tmp/expand/module module
```

### Pinned version

Callers **pin** a tag. That is deliberate: a change here does not reach
anyone until someone bumps, so a new version of the gate can be tried in one
repo at a time.

```yaml
uses: vertelab/pfiles-ci/.github/workflows/pfiles.yml@v4
```

The cost of pinning is drift: bump one caller and not the others, and the
repos run different gates and behave differently. That is not a reason to
stop pinning — it is a reason to make the bump mechanical.

`scripts/pfiles-gate-version.py` does that. It reads the highest tag here and
rewrites every caller to it:

```bash
# report drift, exit 1 if any
pfiles-gate-version.py --gate /path/to/pfiles-ci --check

# rewrite the callers' workflows, commit and push
pfiles-gate-version.py --gate /path/to/pfiles-ci --apply --push
```

It rewrites both the `uses:` line and any comment naming a tag, so the file
does not contradict itself. `@main` is treated as drift too — a caller that
follows `main` is not pinned, and a broken commit here would reach it
unreviewed.

Run it after tagging. A release is not done until every caller is on the new
tag and `--check` exits 0.

---

## Install in a new repo

Best done **alongside a porting effort** — the repo is being touched anyway,
and the gate immediately shows what remains.

### 1. The caller

Two files. First `.github/workflows/pfiles.yml` — the gate:

```yaml
name: pfiles

on:
  push:
    branches: ['*.0', 'ci/**', 'pfiles/**']
  pull_request:

jobs:
  pfiles:
    uses: vertelab/pfiles-ci/.github/workflows/pfiles.yml@v1
```

Second `.github/workflows/pfiles-repair.yml` — the repair that the failing
gate wakes (copy it from this repository verbatim):

```bash
cp .github/workflows/pfiles-repair.yml  <your-repo>/.github/workflows/
```

That is the whole file. No scripts are copied — they are fetched from this
repository.

⚠ **The repair file must be on the repo's DEFAULT branch.** A
`workflow_run` trigger is only read from there (GitHub: *"This event will only
trigger a workflow run if the workflow file exists on the default branch"*).
For `odoo-account` that is `14.0`, not `18.0` — put the file on the default
branch, not on the edition branch you happen to work on.

The repair names the gate workflow by its **name** (`pfiles`), not by file, so
the caller's top-level `name:` has to stay `pfiles` if the repair is to be
woken.

### 2. Which editions the repo supports

Create `.pfiles-ci`:

```yaml
pfiles-ci: 1
editions: 18.0 20.0
# deps: OCA/dms odoo-base     # repositories the modules depend on, if any
```

Check that the branches exist:

```bash
for e in 18.0 19.0 20.0; do
  git rev-parse --verify --quiet "origin/$e" >/dev/null && echo "$e exists"
done
```

An edition listed in the file but without a branch is a **configuration
error** — the job fails and says so. That is not the same as a broken module.

`deps:` names the repositories the modules depend on. A bare name is assumed
to belong to `vertelab`; `OCA/dms` is a full slug. They are cloned at the
same edition branch.

### 3. Allow-list what is not yet a p-file

```bash
git clone --depth 1 https://github.com/vertelab/pfiles-ci /tmp/pfiles-ci
python3 /tmp/pfiles-ci/scripts/pfiles-check.py --version 18.0 --print-allow . \
  | sudo tee .pfiles-allow
```

The allow-list should only **shrink**. Do not add lines for new code — make
it a p-file instead.

### 4. Wire up the local pre-check

```bash
git config core.hooksPath .githooks
```

The hook comes from Salt (`odoo.pfiles`) and expands p-files on commit. Check
that it is wired: `git config core.hooksPath` must answer `.githooks`, not
nothing.

### 5. Verify

```bash
git add .github/workflows/pfiles.yml .pfiles-ci .pfiles-allow
git commit -m "ci(pfiles): connect to the shared gate"
git push
```

The first run shows what remains. Red is expected if the repo is not migrated
yet — it is the list of work.

---

## Maintaining this repository

Change the scripts here, not in the calling repos.

```bash
# 1. Edit scripts/ or .github/workflows/pfiles.yml
# 2. Run the tests
python3 -m unittest discover -s tests
# 3. Verify against a real repo before tagging
# 4. Commit, tag, push the tag
git add -A && git commit -m "..."
git tag -a v5 -m "v5: what changed and why"
git push origin main v5
# 5. Move every caller to the new tag
scripts/pfiles-gate-version.py --gate . --apply --push
# 6. Confirm nothing is left behind
scripts/pfiles-gate-version.py --gate . --check
```

**Tags are immutable.** A tag is a reviewed copy; retagging it changes what
already-merged commits in the calling repos were judged by, with no commit
in those repos to show it happened. A fix gets a new number.

**Every caller moves in the same release.** Step 5 is not optional. Tagging
without bumping the callers means the fix reaches nobody; bumping some and
not others means the repos run different gates. `--check` exiting 0 is the
definition of a finished release.

### What must NOT live here

| File | Why it belongs to the repo |
|---|---|
| `.pfiles-ci` | `editions:` and `deps:` differ per repo |
| `.pfiles-allow` | the allow-list is the repo's own backlog |

---

## Files

```
.github/workflows/pfiles.yml   reusable workflow (workflow_call) -- the gate
.github/workflows/pfiles-repair.yml   the repair; copy into each repo
.github/workflows/test.yml     runs the test suite on every change
scripts/pfiles-check.py        coverage, expansion, security format
scripts/pfiles-editions.py     reads .pfiles-ci, lists the editions
scripts/pfiles-expand.py       expands per edition (--write = repair the output)
scripts/pfiles-install.sh      installs a module, separates ENV from MODULE
scripts/pfiles-sync.py         measures and repairs drift between branches
scripts/pfiles-notify.py       mails the pusher: file, branch, module, who
scripts/pfiles-gate-version.py moves every caller to the latest tag
tests/test_pfiles.py           145 tests, no pytest required
tests/test_gate_version.py     3 tests for the tag bump
```

## Tests

```bash
python3 tests/test_pfiles.py      # or: python3 -m pytest tests/ -q
```

They cover the parts that have actually gone wrong:

| Area | What is asserted |
|---|---|
| Naming | `.p` goes **before** the extension; the hint round-trips through the split |
| Edition profiles | 18/19 legacy, 20 modern, unknown edition skips the checks |
| Security files | wrong shape fails; the unlisted file for the other edition is harmless |
| Domains | `uid` fails on 20, `user.id` passes, and a domain split by commas is rejoined |
| Config | editions and deps parsing, comments, dedupe, missing branches |
| Sync | identical branches pass; a missing file and differing content are both reported |
| Install script | usage errors, and that a psql-less environment gives ENV, never OK |
| Language | no Swedish characters in the source |

The suite caught two real defects while it was being written: a `manifest`
variable lost during a translation, and a `reported` set that went missing the
same way. Both would have been silent crashes the moment the security checks
ran with a real manifest.

## See also

- `/skill:odoo-pfiles` — the p-file mechanics and the two workflows
- `docs/pfiles-ci.md` in `vertelab/plan` — the gates in detail
- `docs/pfiles-security-csv.md` — the security files for 18/19 vs 20
- `/srv/salt/README.md` — the hook and `core.hooksPath`
