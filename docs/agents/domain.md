# Domain docs

How the engineering skills consume Duckets' domain documentation. Duckets has one context, and its
domain docs live in the owner's Notebook, not in this repo.

## Before exploring, read these

- **`~/Code/Gitea/matt/notebook/Duckets/GLOSSARY.md`**: the domain terms.
- **`~/Code/Gitea/matt/notebook/Duckets/adr/`**: read ADRs that touch the area you're about to work in.
- **`~/Code/Gitea/matt/notebook/Duckets/foundation/`**: the foundation specs (accounts, transactions,
  securities, security, …), which define how core concepts behave.

If any of these don't exist, don't block ordinary implementation or suggest creating them merely as setup. However, when a Planner's work settles behavior for a core concept, record the missing foundation spec as "not specified" and surface it to the owner before the design is settled (`AGENTS.md`, "Planner"). The `/domain-modeling` skill creates them lazily when terms or decisions actually get resolved, and only a Planner writes them (`AGENTS.md`, "Roles").

## Use the glossary's vocabulary

When your output names a domain concept (in a brief title, a refactor proposal, a hypothesis, a
test name), use the term as defined in `GLOSSARY.md`. Don't drift to synonyms the glossary
explicitly avoids.

If the concept you need isn't in the glossary yet, that's a signal: either you're inventing
language the project doesn't use (reconsider) or there's a real gap (note it for
`/domain-modeling`).

## Flag ADR conflicts

If your output contradicts an existing ADR or foundation spec, surface it explicitly rather than
silently overriding:

> _Contradicts ADR-0007 (…), but worth reopening because…_
