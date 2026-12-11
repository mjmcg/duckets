# Duckets: rules for every agent

These rules apply to every agent working in this repo (Claude Code, Hermes, GitHub Copilot or
any other), whatever model it runs. They sit on top of the owner's personal standards. If a task
brief and these rules disagree, these rules win: stop and say so.

Duckets is a self-hosted app for one household's investments, retirement and tax planning.
Design, plans and task briefs live outside the repo, in the owner's Notebook
(`~/Code/Notebook/Duckets/`). Agent tasks are in `~/Code/Notebook/Duckets/tasks/`; read that
folder's `README.md` before starting one.

## Privacy: the hard rules

The owner's real financial and personal data must never reach this repo, and must not be read by
an agent at all.

- **Never read, print, copy, summarise or search** `~/.config/duckets/` (the private denylist) or
  any real financial file on the machine: Quicken files and exports, statements, brokerage CSVs,
  tax documents. If a task seems to need one, stop and ask the owner. Real data is handled only in
  the owner's own sessions.
- **Only made-up data in the repo.** Tests and fixtures use invented accounts, tickers (`vti`,
  `abc`, `fund`, `cf`) and round amounts. Every file under `tests/engine/fixtures/duckets/`
  starts with `# DUCKETS-SYNTHETIC-DATA (made-up facts)`.
- **Never bypass the data guard.** It runs on every commit and push (`scripts/install-hooks.sh`
  installs it once per clone; it needs `gitleaks`). Never use `--no-verify` or `-n`, never change
  `core.hooksPath`, and never edit the guard, its hooks or the CI workflow to get a commit
  through. If the guard refuses a commit, stop and report the file and line it names. It never
  prints the matched text, and you must not try to find out what it was.

## Git

- Work only on the branch your brief names. Create it from `origin/main` unless the brief says
  otherwise.
- Push only that branch. Never commit or push to `main`, never force-push, never merge, and never
  open a pull request. The owner merges after review.
- Change only the files your brief lists. If the work needs another file, stop and report.
- Commit messages follow the existing style (`fix(engine): ...`, `test(engine): ...`,
  `docs(engine): ...`): a short subject, then a body saying why. End each message with a trailer
  naming the agent and model, for example `Agent: Hermes (GPT-6.2 Sol)`.

## How to work

- Python 3.12 or later, managed by `uv`. Before every push, all three must pass:

  ```bash
  uv run pytest -q
  uv run ruff check .
  uv run ruff format --check .
  ```

- **Test first.** Write the test the brief names, run it, and watch it fail for the reason the
  brief gives. Only then change the code. A test that passes before the change proves nothing:
  say so in your result.
- Money and quantities are `Decimal`, never `float`.
- `duckets.engine` imports only the standard library. A test enforces this.
- Files ported from Wealthfolio keep their AGPL header and their row in `CREDITS.md`.
- Ruff's line length is 100.
- Don't refactor, rename or "improve" anything the brief doesn't ask for. Note it in your result
  instead.

## Where things are

| What | Where |
|---|---|
| Portfolio engine (a port of Wealthfolio's) | `src/duckets/engine/`, documented in its `README.md` |
| Engine tests and scenarios | `tests/engine/`; Wealthfolio's under `fixtures/wealthfolio/`, Duckets' under `fixtures/duckets/` |
| Data guard | `scripts/guard/` |
| Attribution | `CREDITS.md` |
