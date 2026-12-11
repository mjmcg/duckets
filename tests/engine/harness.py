"""Scenario harness: load Wealthfolio-format scenarios and goldens, and compare engine results.

The scenario schema and its defaults follow Wealthfolio's tests/support/mod.rs
(Scenario::raw_facts). Duckets extends it with `business_date:` and `lots:` on an activity, and
`opening_states:`.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from pathlib import Path
from typing import Any

import yaml

from duckets.engine.facts import (
    Policy,
    RawAccount,
    RawActivity,
    RawAsset,
    RawFacts,
    RawLotAssignment,
    RawObservedPosition,
    RawObservedSnapshot,
    RawOpeningLot,
    RawOpeningState,
    RawQuote,
)

FIXTURES = Path(__file__).parent / "fixtures"
WF = FIXTURES / "wealthfolio"
DUCKETS = FIXTURES / "duckets"
SCOPE = yaml.safe_load((WF / "SCOPE.yaml").read_text())
# The sections compared against goldens; Task 5 adds valuations.
ALL_SECTIONS = ("keyframes", "lots", "disposals", "valuations")
SECTIONS: tuple[str, ...] = ALL_SECTIONS

LOT_FIELDS = (
    "id", "asset_id", "open_date", "open_activity_id", "close_date", "close_activity_id",
    "original_quantity", "remaining_quantity", "original_cost_basis", "remaining_cost_basis",
    "cost_per_unit", "fee_allocated", "tax_allocated", "split_ratio", "is_closed",
)  # fmt: skip
DISPOSAL_FIELDS = (
    "id", "activity_id", "lot_id", "asset_id", "date", "quantity", "proceeds", "cost_basis",
    "realized_pnl",
)  # fmt: skip
VALUATION_FIELDS = (
    "date", "cash_balance", "investment_market_value", "total_value", "cost_basis", "value_status",
)  # fmt: skip
POSITION_FIELDS = ("quantity", "average_cost", "total_cost_basis")


class _TextLoader(yaml.SafeLoader):
    """Safe YAML with numbers and timestamps left as their source text (exact decimals)."""


_KEEP_AS_TEXT = {"int", "float", "timestamp"}
_TextLoader.yaml_implicit_resolvers = {
    first: [(tag, rx) for tag, rx in resolvers if tag.rsplit(":", 1)[-1] not in _KEEP_AS_TEXT]
    for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}


def _yaml(text: str) -> Any:
    return yaml.load(text, Loader=_TextLoader)  # noqa: S506 - a SafeLoader subclass


def _dec(value: Any) -> Decimal | None:
    return None if value is None else Decimal(str(value).strip())


def _day(value: Any) -> date:
    return date.fromisoformat(str(value))


def parse_instant(raw: str) -> datetime:
    """RFC 3339 instant; a bare YYYY-MM-DD means 12:00 UTC (as Wealthfolio's harness)."""
    raw = str(raw)
    if "T" in raw:
        return datetime.fromisoformat(raw).astimezone(UTC)
    return datetime.combine(_day(raw), datetime.min.time().replace(hour=12), UTC)


def scenario_path(sid: str) -> Path:
    (path,) = WF.glob(f"scenarios/*/{sid}.yaml")
    return path


def load_scenario(path: Path) -> tuple[RawFacts, dict]:
    raw = _yaml(path.read_text())
    pol = raw["policy"]
    account_ccy = {a["id"]: a["currency"] for a in raw.get("accounts") or []}
    asset_ccy = {a["id"]: a["quote_ccy"] for a in raw.get("assets") or []}
    accounts = tuple(
        RawAccount(
            id=a["id"],
            currency=a["currency"],
            account_type=a.get("account_type", "SECURITIES"),
            tracking_mode=a.get("tracking_mode", "TRANSACTIONS"),
            is_archived=bool(a.get("is_archived", False)),
            cost_basis_method=a.get("cost_basis_method"),
        )
        for a in raw.get("accounts") or []
    )
    assets = tuple(
        RawAsset(
            id=a["id"],
            quote_currency=a["quote_ccy"],
            kind=a.get("kind", "INVESTMENT"),
            instrument_type=None
            if a.get("instrument_type", "EQUITY") == "NONE"
            else a.get("instrument_type", "EQUITY"),
            contract_multiplier=_dec(a.get("contract_multiplier")),
            alternative=bool(a.get("alternative", False)),
        )
        for a in raw.get("assets") or []
    )
    activities = []
    for a in raw.get("activities") or []:
        if "business_date" in a:
            timestamp: datetime | date = _day(a["business_date"])
            created = parse_instant(a["created_at"]) if a.get("created_at") else None
        else:
            timestamp = parse_instant(a["date"])
            created = parse_instant(a["created_at"]) if a.get("created_at") else timestamp
        flow = ((a.get("metadata") or {}).get("flow")) or {}
        activities.append(
            RawActivity(
                id=a["id"],
                account_id=a["account"],
                activity_type=a["type"],
                timestamp=timestamp,
                asset_id=a.get("asset"),
                activity_type_override=a.get("override"),
                subtype=a.get("subtype"),
                status=a.get("status", "POSTED"),
                created_at=created,
                quantity=_dec(a.get("quantity")),
                unit_price=_dec(a.get("unit_price")),
                amount=_dec(a.get("amount")),
                fee=_dec(a.get("fee")),
                tax=_dec(a.get("tax")),
                currency=a.get("currency") or account_ccy[a["account"]],
                fx_rate=_dec(a.get("fx_rate")),
                source_group_id=a.get("source_group_id"),
                external_transfer=flow.get("is_external"),
                source_system=a.get("source_system"),
                is_user_modified=bool(a.get("is_user_modified", False)),
                updated_at=created if isinstance(timestamp, date) else timestamp,
                lot_assignments=tuple(
                    RawLotAssignment(lot_id=str(x["lot"]), quantity=_dec(x["quantity"]))
                    for x in a.get("lots") or []
                ),
            )
        )
    quotes = tuple(
        RawQuote(
            asset_id=q["asset"],
            day=_day(q["day"]),
            close=_dec(q["close"]),
            currency=q.get("currency") or asset_ccy.get(q["asset"], ""),
            source=q.get("source", "MANUAL"),
        )
        for q in raw.get("quotes") or []
    )
    snapshots = []
    for s in raw.get("observed_snapshots") or []:
        positions = []
        for p in s.get("positions") or []:
            qty, avg = _dec(p["quantity"]), _dec(p.get("average_cost")) or Decimal(0)
            positions.append(
                RawObservedPosition(
                    asset_id=p["asset"],
                    quantity=qty,
                    average_cost=avg,
                    total_cost_basis=qty * avg,
                    currency=p.get("currency") or "",
                )
            )
        snapshots.append(
            RawObservedSnapshot(
                account_id=s["account"],
                date=_day(s["date"]),
                positions=tuple(positions),
                cash={c: _dec(v) for c, v in (s.get("cash") or {}).items()},
                source=s.get("source", "MANUAL_ENTRY"),
            )
        )
    openings = tuple(
        RawOpeningState(
            account_id=o["account"],
            date=_day(o["date"]),
            cash={c: _dec(v) for c, v in (o.get("cash") or {}).items()},
            lots=tuple(
                RawOpeningLot(
                    id=str(lot["id"]),
                    asset_id=lot["asset"],
                    acquired=_day(lot["acquired"]),
                    quantity=_dec(lot["quantity"]),
                    cost_basis=_dec(lot["cost_basis"]),
                    fee=_dec(lot.get("fee")) or Decimal(0),
                )
                for lot in o.get("lots") or []
            ),
        )
        for o in raw.get("opening_states") or []
    )
    facts = RawFacts(
        policy=Policy(
            as_of=_day(pol["as_of"]),
            base_currency=pol.get("base_currency", "USD"),
            timezone=pol.get("timezone", "UTC"),
        ),
        accounts=accounts,
        assets=assets,
        activities=tuple(activities),
        quotes=quotes,
        observed_snapshots=tuple(snapshots),
        opening_states=openings,
    )
    return facts, raw


def load_golden(path: Path) -> dict:
    """The golden's `baseline`, with every scalar as text (as captured)."""
    text = path.read_text()
    body = text.split("\n---\n", 2)[-1]  # skip the copy header and insta's header
    return _yaml(body)["baseline"]


def fmt_decimal(value: Decimal) -> str:
    """Rust `round_dp(8)` (banker's rounding), trailing zeros trimmed, zero as "0"."""
    with localcontext() as wide:  # 1e20 at 8 places needs 29 digits; round_dp keeps it
        wide.prec = 60
        rounded = value.quantize(Decimal("1e-8"), rounding=ROUND_HALF_EVEN)
    if rounded.is_zero():
        return "0"
    return format(rounded.normalize(), "f")


def _text(value: Any) -> Any:
    if isinstance(value, Decimal):
        return fmt_decimal(value)
    if isinstance(value, date):
        return value.isoformat()
    return value


def _pick(record: Any, fields: tuple[str, ...]) -> dict:
    if isinstance(record, dict):
        # A golden states only what its capture wrote: a holdings keyframe's positions carry
        # quantity and total cost, no average.
        return {f: _text(record[f]) for f in fields if f in record}
    return {f: _text(getattr(record, f)) for f in fields}


def _keyframe(frame: Any) -> dict:
    get = frame.get if isinstance(frame, dict) else lambda k: getattr(frame, k)
    positions = get("positions") or {}
    out = {
        "date": _text(get("date")),
        "cash": {c: _text(v) for c, v in (get("cash") or {}).items()},
        "positions": {a: _pick(p, POSITION_FIELDS) for a, p in positions.items()},
    }
    if not isinstance(frame, dict) or "cost_basis" in frame:  # holdings captures write none
        out["cost_basis"] = _text(get("cost_basis"))
    return out


def project_golden(baseline: dict, sections: tuple[str, ...] = ALL_SECTIONS) -> dict:
    """The compared shape of a golden. `source` is not taken: Wealthfolio's capture writes a
    constant CALCULATED for every keyframe, so it carries nothing to compare."""
    accounts = {}
    for aid, acc in (baseline.get("accounts") or {}).items():
        out = {}
        if "keyframes" in sections:
            out["keyframes"] = [_keyframe(k) for k in acc.get("keyframes") or []]
        if "lots" in sections:
            out["lots"] = [_pick(x, LOT_FIELDS) for x in acc.get("lots") or []]
        if "disposals" in sections:
            out["disposals"] = [_pick(x, DISPOSAL_FIELDS) for x in acc.get("disposals") or []]
        if "valuations" in sections:
            out["valuations"] = [_pick(x, VALUATION_FIELDS) for x in acc.get("valuations") or []]
        accounts[aid] = out
    return {"accounts": accounts}


def project_result(result: Any, sections: tuple[str, ...] = ALL_SECTIONS) -> dict:
    """The compared shape of an EngineResult."""
    accounts = {}
    for aid, acc in result.accounts.items():
        out = {}
        if "keyframes" in sections:
            out["keyframes"] = [{**_keyframe(k), "source": k.source} for k in acc.keyframes]
        if "lots" in sections:
            out["lots"] = [_pick(x, LOT_FIELDS) for x in acc.lots]
        if "disposals" in sections:
            ordered = sorted(acc.disposals, key=lambda d: (d.date, d.activity_id, d.id))
            out["disposals"] = [_pick(x, DISPOSAL_FIELDS) for x in ordered]
        if "valuations" in sections:
            out["valuations"] = [_pick(x, VALUATION_FIELDS) for x in acc.valuations]
        accounts[aid] = out
    return {"accounts": accounts}


def assert_subset(actual: Any, expected: Any, path: str = "") -> None:
    """Check values recursively, requiring exact keys for cash and positions maps and subset
    keys elsewhere. Lists must match in length and item by item."""
    if isinstance(expected, dict):
        assert isinstance(actual, dict), f"{path or '<root>'}: expected a mapping, got {actual!r}"
        if path.rsplit(".", 1)[-1] in ("cash", "positions"):
            assert actual.keys() == expected.keys(), (
                f"{path}: keys {list(actual)!r} != expected {list(expected)!r}"
            )
        for key, value in expected.items():
            where = f"{path}.{key}" if path else str(key)
            assert key in actual, f"{where}: missing"
            assert_subset(actual[key], value, where)
    elif isinstance(expected, list):
        assert isinstance(actual, list), f"{path}: expected a list, got {actual!r}"
        assert len(actual) == len(expected), (
            f"{path}: length {len(actual)} != expected {len(expected)}"
        )
        for i, (a, e) in enumerate(zip(actual, expected, strict=True)):
            assert_subset(a, e, f"{path}[{i}]")
    else:
        assert actual == expected, f"{path}: {actual!r} != expected {expected!r}"
