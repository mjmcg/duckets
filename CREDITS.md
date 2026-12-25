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
| [Hanken Grotesk](https://github.com/marcologous/hanken-grotesk), from [`@fontsource/hanken-grotesk`](https://www.npmjs.com/package/@fontsource/hanken-grotesk) 6.0.0 | OFL-1.1 | The app's font, installed as a dependency and included in the built app | none copied; notice below |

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

### Hanken Grotesk

From the `LICENSE` file in `@fontsource/hanken-grotesk` 6.0.0:

> Copyright 2021 The Hanken Grotesk Project Authors
> (https://github.com/marcologous/hanken-grotesk)
>
> This Font Software is licensed under the SIL Open Font License, Version 1.1.
> This license is copied below, and is also available with a FAQ at:
> http://scripts.sil.org/OFL
>
> **SIL OPEN FONT LICENSE Version 1.1 - 26 February 2007**
>
> PREAMBLE
>
> The goals of the Open Font License (OFL) are to stimulate worldwide
> development of collaborative font projects, to support the font creation
> efforts of academic and linguistic communities, and to provide a free and
> open framework in which fonts may be shared and improved in partnership
> with others.
>
> The OFL allows the licensed fonts to be used, studied, modified and
> redistributed freely as long as they are not sold by themselves. The
> fonts, including any derivative works, can be bundled, embedded,
> redistributed and/or sold with any software provided that any reserved
> names are not used by derivative works. The fonts and derivatives,
> however, cannot be released under any other type of license. The
> requirement for fonts to remain under this license does not apply
> to any document created using the fonts or their derivatives.
>
> DEFINITIONS
>
> "Font Software" refers to the set of files released by the Copyright
> Holder(s) under this license and clearly marked as such. This may
> include source files, build scripts and documentation.
>
> "Reserved Font Name" refers to any names specified as such after the
> copyright statement(s).
>
> "Original Version" refers to the collection of Font Software components as
> distributed by the Copyright Holder(s).
>
> "Modified Version" refers to any derivative made by adding to, deleting,
> or substituting -- in part or in whole -- any of the components of the
> Original Version, by changing formats or by porting the Font Software to a
> new environment.
>
> "Author" refers to any designer, engineer, programmer, technical
> writer or other person who contributed to the Font Software.
>
> PERMISSION & CONDITIONS
>
> Permission is hereby granted, free of charge, to any person obtaining
> a copy of the Font Software, to use, study, copy, merge, embed, modify,
> redistribute, and sell modified and unmodified copies of the Font
> Software, subject to the following conditions:
>
> 1\) Neither the Font Software nor any of its individual components,
> in Original or Modified Versions, may be sold by itself.
>
> 2\) Original or Modified Versions of the Font Software may be bundled,
> redistributed and/or sold with any software, provided that each copy
> contains the above copyright notice and this license. These can be
> included either as stand-alone text files, human-readable headers or
> in the appropriate machine-readable metadata fields within text or
> binary files as long as those fields can be easily viewed by the user.
>
> 3\) No Modified Version of the Font Software may use the Reserved Font
> Name(s) unless explicit written permission is granted by the corresponding
> Copyright Holder. This restriction only applies to the primary font name as
> presented to the users.
>
> 4\) The name(s) of the Copyright Holder(s) or the Author(s) of the Font
> Software shall not be used to promote, endorse or advertise any
> Modified Version, except to acknowledge the contribution(s) of the
> Copyright Holder(s) and the Author(s) or with their explicit written
> permission.
>
> 5\) The Font Software, modified or unmodified, in part or in whole,
> must be distributed entirely under this license, and must not be
> distributed under any other license. The requirement for fonts to
> remain under this license does not apply to any document created
> using the Font Software.
>
> TERMINATION
>
> This license becomes null and void if any of the above conditions are
> not met.
>
> DISCLAIMER
>
> THE FONT SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND,
> EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO ANY WARRANTIES OF
> MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT
> OF COPYRIGHT, PATENT, TRADEMARK, OR OTHER RIGHT. IN NO EVENT SHALL THE
> COPYRIGHT HOLDER BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY,
> INCLUDING ANY GENERAL, SPECIAL, INDIRECT, INCIDENTAL, OR CONSEQUENTIAL
> DAMAGES, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING
> FROM, OUT OF THE USE OR INABILITY TO USE THE FONT SOFTWARE OR FROM
> OTHER DEALINGS IN THE FONT SOFTWARE.
