# Third-Party Notices

MemWeave is licensed under the MIT License. The full license text is in [LICENSE](LICENSE).

This file records upstream code and behavior that MemWeave directly copies, forks or adapts. It is part of the public source distribution and must be updated whenever upstream code is imported or modified.

## Basic Memory (removed)

- Upstream: https://github.com/basicmachines-co/basic-memory
- Upstream license: `AGPL-3.0-or-later`
- Status: **no Basic Memory source code is vendored or redistributed by MemWeave.**
- Background: earlier development snapshots vendored a pinned runtime subset under `src/basic_memory/`. The derived search index has since been replaced by a MemWeave-owned implementation in `src/memweave/search_index.py` that uses only Python's standard-library `sqlite3` module with WAL journaling and FTS5. No upstream Basic Memory file, schema, migration or adapter remains in this repository, and no AGPL obligation carries into the current distribution.
- Compatibility boundary: record formats are MemWeave's own Markdown frontmatter. Permalink generation, script n-gram tokenization and context projection are independently implemented from the documented behavior, not copied from upstream.

## planning-with-files

- Upstream: https://github.com/OthmanAdi/planning-with-files
- Fixed upstream commit: `dcdfb278de53fdb69b2067ea173dbb1de45345a3` (`master`, verified 2026-10-27)
- Upstream license: MIT
- Copyright: Copyright (c) 2026 Ahmad Adi and contributors.
- License text: [licenses/planning-with-files/LICENSE](licenses/planning-with-files/LICENSE)
- Adapted direct-use scope: selected task-plan/findings/progress lifecycle rules, session-start and prompt-submit context injection, stop gating, active-task resolution, and continuity Skill material. MemWeave expresses completion through task acceptance results and WorkUnit resolution; it does not claim upstream plan-hash attestation or the `check-complete` script.
- Integration location: MemWeave’s single task lifecycle, continuity Skill and unified Hook entry; not a separately installed planning product.
- Upstream sync method: pin the commit above, retain the MIT notice, review selected-file diffs before each update, and update this notice with the new commit and changed paths.

### planning-with-files adaptation manifest

- Adapted behavior from `skills/planning-with-files/SKILL.md`, `skills/planning-with-files/reference.md`, `skills/planning-with-files/templates/task_plan.md`, `templates/findings.md` and `templates/progress.md` at the pinned commit.
- MemWeave targets: `src/memweave/services.py` (task phases, WorkUnits, findings/progress/failures/verification/next-step), `src/memweave/context.py` (bounded WorkUnit recovery), `src/memweave/skills/memweave-continuity/SKILL.md` (single continuity lifecycle), and `src/memweave/static/index.html` (current/queued and phase/WorkUnit display).
- Fusion change: upstream separate planning files and per-host scripts are not shipped as a second product. Their persistence, recitation, failure logging, validation and recovery rules are represented by MemWeave task, WorkUnit and phase Markdown records under one MCP namespace.
- No planning-with-files script source was copied. The upstream `task_plan.md`/`findings.md`/`progress.md` file system, plan-hash attestation, `check-complete`/`gate-stop` scripts, ledger and multi-host adapters are not shipped. The upstream MIT text remains at `licenses/planning-with-files/LICENSE`.

## Distribution policy

- The MemWeave source is distributed under the MIT License.
- Runtime dependencies are limited to `mcp`, `filelock`, `pathspec`, `tomlkit` and `pydantic`; the search index adds no third-party dependency.
- Third-party names and links do not imply endorsement.

## Change record

- 2026-10-27: initial provenance record; upstream commits verified against the current branches. No upstream source files imported yet.
- 2026-10-27: imported Basic Memory `0.24.1`, recorded the 546-file source tree, local modification paths, one-process runtime boundary, and packaged upstream resources. planning-with-files remains license-only pending adaptation.
- 2026-10-27: adapted the pinned planning-with-files lifecycle and templates into MemWeave task/WorkUnit/phase records and the single continuity Skill; no upstream scripts were copied.
- 2026-11-02: pruned 278 vendored Basic Memory files that were outside the MemWeave runtime closure. The retained tree was 268 files, with six explicitly documented local modifications.
- 2026-12-13: removed the remaining vendored Basic Memory tree and its adapters, replaced the derived index with a native `sqlite3` WAL + FTS5 implementation, and relicensed MemWeave under MIT. planning-with-files attribution is unchanged.
