# Credits

Duckets uses and adapts work from these open-source projects. Every copied or ported file keeps its
original copyright notice and names its source file and commit.

| Source | License | What was used | Files |
|---|---|---|---|
| [Wealthfolio](https://github.com/afadil/wealthfolio) at `b756a98` | AGPL-3.0 | Portfolio engine (`crates/portfolio-engine`), ported to Python; its engine scenarios and goldens | see below |
| [Wealthfolio](https://github.com/afadil/wealthfolio) at `b756a98` | AGPL-3.0 | Market data (`crates/market-data`): price providers and registry, ported to Python | see below |
| [Wealthfolio](https://github.com/afadil/wealthfolio) at `b756a98` | AGPL-3.0 | UI separator (`packages/ui/src/components/ui/separator.tsx`), adapted to a native divider | `frontend/src/components/ui/separator.tsx` |
| [hardkoded/quicken-skills](https://github.com/hardkoded/quicken-skills) at `2d14295` | MIT | Empty Quicken for Mac 9.x schema, for test fixtures | `tests/quicken/quicken-schema.sql` |
| [SecLists](https://github.com/danielmiessler/SecLists) at `f0ab72480bfda61feaa9131f6ef2f08a0dea78d6` | MIT | `Passwords/Common-Credentials/10-million-password-list-top-100000.txt`, filtered to passwords of 12–1024 characters and case-folded | `src/duckets/auth/data/common-passwords.txt` |
| [sqlcipher3](https://github.com/coleifer/sqlcipher3) 0.6.5 | zlib | Python driver for encrypted databases, installed as a dependency | none copied |
| [SQLCipher](https://github.com/sqlcipher/sqlcipher) 4.20.0, by Zetetic LLC | BSD-3-Clause | Database encryption, included in `sqlcipher3`'s builds | none copied; notice below |

### Wealthfolio portfolio engine

Ported from `crates/portfolio-engine/src/` at commit `b756a987c23852221c9af1f385296a2ee92d8d90`.
Each file's header says what was changed for Duckets. `facts.py`, `results.py`, `errors.py` and
`run.py` are Duckets' own, with field names that follow Wealthfolio's.

| Duckets file | Wealthfolio source |
|---|---|
| `src/duckets/engine/arith.py` | `arith.rs`, `model/scalar.rs`, constants of `project.rs` |
| `src/duckets/engine/canonical.py` | `model/canonical.rs`, `model/policy.rs` |
| `src/duckets/engine/diagnostics.py` | `diagnostics.rs` |
| `src/duckets/engine/normalize.py` | `normalize.rs` |
| `src/duckets/engine/events.py` | `model/event.rs` |
| `src/duckets/engine/compile.py` | `compile.rs` |
| `src/duckets/engine/resolve.py` | `resolve.rs` |
| `src/duckets/engine/state.py` | `model/state.rs` |
| `src/duckets/engine/lots.py` | `project.rs` (lot algebra) |
| `src/duckets/engine/transfers.py` | `project.rs` (transfers and same-instant ordering) |
| `src/duckets/engine/adjust.py` | `project.rs` (returns of capital, notional distributions) |
| `src/duckets/engine/project.py` | `project.rs` |
| `src/duckets/engine/value.py` | `value.rs` |
| `tests/engine/test_normalize.py` | `normalize.rs` (its tests) |
| `tests/engine/test_compile.py` | `compile.rs` (its tests) |
| `tests/engine/test_resolve.py` | `normalize.rs` (one test) |
| `tests/engine/fixtures/wealthfolio/` | `crates/portfolio-engine/tests/fixtures` (scenarios and kernel goldens, copied) |
| `scripts/engine/import_wealthfolio_fixtures.py` | Duckets' own; copies the fixtures above |

### Wealthfolio market data

Adapted from `crates/market-data/src/` at commit `b756a987c23852221c9af1f385296a2ee92d8d90`.
Each file's header says what was changed for Duckets. The tests and synthetic JSON fixtures are
Duckets' own.

| Duckets file | Wealthfolio source |
|---|---|
| `src/duckets/prices/__init__.py` | `provider/traits.rs`, `registry/provider_registry.rs` (package scope) |
| `src/duckets/prices/provider.py` | `provider/traits.rs` |
| `src/duckets/prices/registry.py` | `registry/provider_registry.rs`, `registry/circuit_breaker.rs` |
| `src/duckets/prices/yahoo.py` | `provider/yahoo/mod.rs` |
| `src/duckets/prices/finnhub.py` | `provider/finnhub/mod.rs` |

### SQLCipher

From [SQLCipher's license](https://github.com/sqlcipher/sqlcipher/blob/v4.20.0/LICENSE.md):

> Copyright (c) 2025, ZETETIC LLC
> All rights reserved.
>
> Redistribution and use in source and binary forms, with or without modification, are permitted
> provided that the following conditions are met:
>
> - Redistributions of source code must retain the above copyright notice, this list of conditions
>   and the following disclaimer.
> - Redistributions in binary form must reproduce the above copyright notice, this list of
>   conditions and the following disclaimer in the documentation and/or other materials provided
>   with the distribution.
> - Neither the name of the ZETETIC LLC nor the names of its contributors may be used to endorse or
>   promote products derived from this software without specific prior written permission.
>
> THIS SOFTWARE IS PROVIDED BY ZETETIC LLC ''AS IS'' AND ANY EXPRESS OR IMPLIED WARRANTIES,
> INCLUDING, BUT NOT LIMITED TO, THE IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A
> PARTICULAR PURPOSE ARE DISCLAIMED. IN NO EVENT SHALL ZETETIC LLC BE LIABLE FOR ANY DIRECT,
> INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT LIMITED TO,
> PROCUREMENT OF SUBSTITUTE GOODS OR SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS
> INTERRUPTION) HOWEVER CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT
> LIABILITY, OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE OF THIS
> SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.
