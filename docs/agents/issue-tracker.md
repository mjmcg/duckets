# Issue tracker: Notebook task briefs

Duckets doesn't use GitHub Issues. Work is tracked as task briefs in the owner's Notebook, outside
this repo: `~/Code/Gitea/matt/notebook/Duckets/tasks/`. Read that folder's `README.md` before touching a
brief; it has the brief template, the status values and the workflow.

## Conventions

- One task per file: `~/Code/Gitea/matt/notebook/Duckets/tasks/<id>-<slug>.md`, with ids like `p6-04`.
- Specs and plans live in `~/Code/Gitea/matt/notebook/Duckets/plans/`; foundation specs in
  `~/Code/Gitea/matt/notebook/Duckets/foundation/`.
- Each brief has a `**Status:**` line near the top. Use the values in the tasks `README.md`;
  `triage-labels.md` lists the triage roles' strings.
- Briefs, specs and plans are Planner work (`AGENTS.md`, "Roles"). Another role reads them and
  changes only its own brief's status, Result and Evidence.
- The Notebook is its own git repo: `git pull --rebase` first, commit only the files you changed,
  and push to its `main` right away.

## When a skill says "publish to the issue tracker"

Only a Planner does this: write a brief from the template in the tasks `README.md`, add its row to
`~/Code/Gitea/matt/notebook/Duckets/ROADMAP.md`, then commit and push the Notebook. Any other role stops and asks the owner.

## When a skill says "fetch the relevant ticket"

Read the brief at the path or id the owner gives.
