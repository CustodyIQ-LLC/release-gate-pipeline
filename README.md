# release-gate-pipeline

Built and maintained by [CustodyIQ](https://custodyiq.net/). This is the release-gate pattern CustodyIQ runs in its own pipeline, rewritten with generic names so you can run it in yours.

It is for anyone who deploys by hand and wants gates instead: a release reaches production only after a chain of
checks, each of which refuses something specific, and a person approves a name that states exactly what will run.
The example target is GitHub Pages, so this repository deploys something real without a cloud account.

Companion repository: [release-gate-evidence](https://github.com/CustodyIQ-LLC/release-gate-evidence), a small runnable model of the same release practice that anyone can rerun.

Standard library Python (tested with 3.12, the `python3` of GitHub's `ubuntu-24.04` runner) and GitHub Actions
only. No dependencies to install.

```
python3 tests/run.py          # the whole test suite, under the commit guard
```

## What each gate refuses

| Gate | Where | It refuses |
| --- | --- | --- |
| Trigger and one queue | `deploy.yml` `on:` / `concurrency:` | any release that is not a push to `release/pages`; two releases at once |
| Release actor | `deploy.yml` job `gate` | deploying a run that anyone but the one release actor started (it still tests and builds, but asks for no approval) |
| Test suite | `ci.yml`, called by `deploy.yml` | a release whose suite did not pass in the same run |
| Skip proof | `gate/skip_proof.py` | skipping the full suite unless GitHub's own records prove a full pass on the identical tree; any doubt runs it in full |
| Commit guard | `tests/run.py`, `gate/git_wrapper.sh` | a test that reads Git, the ref or the commit without the `commit_dependent` mark (such tests must run even on a skip) |
| Change flags | `deploy.yml` job `change-flags` (inline) | an undeclared difference from the last successful deployment: no baseline, a state record that disagrees with it, a baseline that is not an ancestor, changed workflows, changed `gate/` code, a newer deployment that failed |
| Build and descent | `gate/build_release.py` | a release that does not descend from the running release recorded in `release-state.json`; a dirty or mismatched checkout; anything in the site that is not a plain file |
| Verify and intent | `gate/verify_release.py` | any release whose build, seal, merge-commit intent, parents, labels, flags or run-watcher state disagree. A refusal means no environment job and no approval request |
| Run watcher | `run-watcher.yml`, `gate/run_watch.py` | a release built on a push whose run never started within the time limit, unless declared; a push nobody watched (no record) |
| Approval name | `gate/verify_release.py` | nothing by itself: it builds the job name from verified values, opening words first, because a phone shows only the start |
| Environment approval | GitHub environment `github-pages` | deploying before the named reviewer approves (a setting you apply, below) |
| Approval check | `deploy.yml` job `deploy`, first step (inline) | going on unless this run's review history shows the configured approver approving this environment, and the approver did not start the run |
| Approved-name check | `deploy.yml` job `deploy`, second step (inline) | going on if the job GitHub is running does not carry verify's name, whole |
| Binding | `gate/operator.py bind` | using any credential before the downloaded build is proven to be the verified one |
| Steps in order | `gate/operator.py step` | any step that is not the next step of the verified operation |
| Time budget | `gate/operator.py` | starting a step past the job's deadline minus a reserve kept for the stop path |
| Live check and rollback | `gate/operator.py` + `actions/deploy-pages` | leaving a published site that does not match the build: it republishes the running release; if that fails, the release ends ESCALATED |
| Receipt | `gate/operator.py finish` | nothing: it always writes a hashed record of what ran, uploaded even on a stop |

The operation vocabulary is closed: `noop-probe` (the whole chain runs and is approved; nothing is deployed) and
`pages-deploy`. The build derives the operation from the content, and the intent must declare the same one.

## The run watcher

The run watcher runs in our pipeline. For every push into a release branch that comes with a pull request (the
pull request's head and the merge itself), `run-watcher.yml` records whether the run that push must start exists
within the limit in `gate/run_watch.json` (600 s here; 60 to 3600 allowed):

- **CONFIRMED**: the run exists. The job succeeds and uploads its record, `run-watch-<ci|deploy>-<commit>`.
- **NOT STARTED**: a complete read after the limit finds none. Final: a run that appears later is recorded as late.
  The job fails, uploads its record and posts ONE comment on the pull request (naming `alert_login` if you set it).
- **UNREADABLE**: the run lists could not be read after the limit. Treated like NOT STARTED.

The verify job reads the records for the release's two parents. It refuses unless both are CONFIRMED, or a NOT
STARTED is declared in the intent as `run-not-started` (the declaration then shows in the approval name). A push the
watcher never saw has no record: MISSING, a refusal. The alert can fail when GitHub itself is failing; the refusal
cannot, because it needs a record to pass.

## The practice outside the workflow

Some checks are made by whoever runs the release, before and after the pipeline's own gates. They ship here as
scripts in `practice/` (set `GITHUB_TOKEN` for a private repository):

| Script | What it does |
| --- | --- |
| `predict.py` | **Prediction filing.** Before a push, write down what its run must show (jobs, conclusions, log lines such as the test counts, the approval name, receipt values) and file it read-only with its digest. A prediction filed after the run was created is refused later. |
| `sweep.py` | **Sweep.** Before a push or merge: nothing queued, running or waiting, and the branch tips you depend on. |
| `status_gate.py` | **GitHub status gate.** Before a push: Actions operational and no open Actions or Webhooks incident on githubstatus.com. |
| `premerge_check.py` | **Pre-merge check.** Twelve GET-only checks of the release pull request, then (with `--merge`) one merge with the head pinned and the intent as the merge message. |
| `name_in_advance.py` | **Approval name in advance.** Build the merge commit locally, derive the exact approval name, file it; then compare it with the waiting job's name before approving. |
| `read_once.py` | **Read once at a set time.** Sleep once until the chosen time, read the run once, compare row by row with the prediction. Any difference stops. |
| `compare.py` | **Receipt compare.** Check the receipt's SHA256SUMS and compare its values with the prediction. |
| `record_state.py` | **The state record.** After a release, write the running state into `release-state.json` as a commit that rides the next release. |

## The state record

`release-state.json` names what runs now: `running_commit`, `running_label`, `site_tree` and `recorded_from_run`.
The next build refuses unless it descends from `running_commit`. The change flags compare it with GitHub's last
successful deployment, and any disagreement must be declared. A release therefore cannot start from something other
than what is running without saying so.

## How to adopt it

1. Copy this repository (or its `.github/workflows`, `gate/`, `practice/`, `tests/`, `release-state.json` and your
   own `site/`).
2. Edit `gate/release_config.json`:
   - `release_actor`: the one account that merges releases. A GitHub App's bot login (`your-app[bot]`) is best.
   - `approver`: the person who approves. It must be a different login.
   Until both are set, no run is deployable.
3. Optionally set `alert_login` in `gate/run_watch.json`.
4. Apply the settings below.
5. Create `release/pages` from `main`. Then open and merge one pull request into it, so that the watcher records the
   branch's first watched push. A release built directly on the branch-creation commit stops at verify (MISSING).
6. Release:
   1. Merge your work into `main`. CI runs.
   2. Open a pull request from `main` into `release/pages`.
   3. Render the intent with `verify_release.message()` and file your predictions.
   4. Run the sweep and the status gate.
   5. As the release actor, run `practice/premerge_check.py --merge`.
   6. When the deploy job waits, run `name_in_advance.py compare` and approve only on a match.
   7. Read the run once at the set time, and compare the receipt.
7. After a release:
   1. Fast-forward `main` to the release commit.
   2. Run `practice/record_state.py --receipt <receipt.zip> --git` and push `main`.
   The next release then carries the new state.

A first release has no baseline, and the whole pipeline is new. Its intent declares
`baseline-none,pipeline-changed,workflows-changed`.

## Settings to apply by hand

These live in GitHub's settings, not in the repository, so a run's record does not show them. Check them yourself.

- **Pages:** Settings, Pages, Source: **GitHub Actions**.
- **Environment `github-pages`:**
  - Required reviewer: the approver.
  - Prevent self-review: on.
  - Deployment branches: `release/pages` only.
  - No admin bypass.
- **Two rulesets on `release/pages`.** Keep them separate because a bypass actor skips every rule in its ruleset.
  - One with no bypass: require a pull request; required status check **`run-watcher`**; block force pushes and
    deletion.
  - One that restricts updates, with the release actor as its only bypass, so only the release actor can merge.
- **Code owners:** add a `CODEOWNERS` file that owns `.github/` and `gate/`, and require code-owner review on
  `main`. A change to either still shows in every later release as `workflows-changed` or `pipeline-changed`, which
  must be declared.
- **Private vulnerability reporting:** on (see `SECURITY.md`).

## Limits, stated plainly

- **Pushes without a pull request are not watched.** Only pushes that come with a pull request event get a record.
  A direct push to the release branch gets no record, and the next release from it stops (MISSING).
- **The watcher's clock starts at the event, not the push.** It counts from the pull request event's time. A head
  pushed long before the pull request was opened is judged from the event.
- **A merge conflict means no record.** GitHub starts no `pull_request` run for a pull request with a merge
  conflict, so there is no record and the release stops (MISSING).
- **A killed runner skips the stop path.** A signal the operator receives is recorded and handled. A runner that is
  killed outright runs no handler, so the next release sees `previous-failed` and must declare it.
- **The receipt's sums prove it was not changed afterwards.** The same job writes them, so they cannot prove that the
  job itself told the truth. Comparing the receipt with the prediction is a separate step.
- **Pages caches pages.** The live check adds a query string and `Cache-Control: no-cache` to read past the cache, for
  at most `confirm_wait_s`.

## Licence

MIT, copyright CustodyIQ LLC. See `LICENSE`.
