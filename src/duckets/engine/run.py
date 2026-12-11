"""The engine's entry point: facts in, per-account results out.

Stages, each a port of Wealthfolio's: normalize → compile → resolve → project → value.
"""

from __future__ import annotations

from decimal import localcontext

from duckets.engine.arith import CONTEXT
from duckets.engine.canonical import TrackingMode
from duckets.engine.compile import compile_ledger
from duckets.engine.facts import RawFacts
from duckets.engine.normalize import normalize
from duckets.engine.project import (
    holdings_accounts,
    lot_records,
    observed_frames,
    project,
    projected_accounts,
)
from duckets.engine.resolve import resolve_surfaces
from duckets.engine.results import AccountResult, EngineResult
from duckets.engine.value import value


def run(raw: RawFacts) -> EngineResult:
    """Runs the engine over `raw` as of `raw.policy.as_of`. Raises EngineError on facts the
    engine refuses outright (a currency other than USD, a duplicate id); everything it can
    work around becomes a diagnostic."""
    with localcontext(CONTEXT):
        normalized = normalize(raw)
        facts = normalized.facts
        as_of = facts.policy.as_of
        # The range runs from the earliest activity's business date (or as_of) to as_of.
        start = min((a.date for a in facts.activities), default=as_of)
        start = min(start, as_of)
        ledger = compile_ledger(facts)
        surfaces = resolve_surfaces(facts, start, as_of)
        bundle = project(ledger, facts, surfaces, start, as_of)
        lots = lot_records(bundle, facts)
        valuations, pricing = value(facts, surfaces, bundle, as_of)
        accounts = {}
        for id in projected_accounts(facts):
            disposals = sorted(
                bundle.disposals.get(id, []), key=lambda d: (d.date, d.activity_id, d.id)
            )
            accounts[id] = AccountResult(
                account_id=id,
                tracking_mode=str(facts.accounts[id].tracking or TrackingMode.TRANSACTIONS),
                keyframes=[f.keyframe() for f in bundle.keyframes[id]],
                lots=lots.get(id, []),
                disposals=disposals,
                valuations=valuations.get(id, []),
            )
        for id in holdings_accounts(facts):
            accounts[id] = AccountResult(
                account_id=id,
                tracking_mode=str(TrackingMode.HOLDINGS),
                keyframes=[f.keyframe() for f in observed_frames(facts, id, as_of)],
                valuations=valuations.get(id, []),
            )
        accounts = dict(sorted(accounts.items()))
        diagnostics = [
            *normalized.diagnostics,
            *ledger.diagnostics,
            *bundle.diagnostics,
            *pricing,
        ]
        return EngineResult(as_of=as_of, accounts=accounts, diagnostics=diagnostics)
