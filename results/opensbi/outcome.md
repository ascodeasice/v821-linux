# OpenSBI patch: outcome

Outcome: applied (v1).

- Posted 2026-12-03 06:49 UTC: https://lists.infradead.org/pipermail/opensbi/2026-December/011232.html
- Anup Patel replied 2026-12-21 00:34 PST with "Reviewed-by" and "Applied this patch to the riscv/opensbi repo.": https://lists.infradead.org/pipermail/opensbi/2026-December/011368.html
- No change was requested, so there is no v2.
- Upstream commit: `3397a05e1dc279413b9c23ceba7cc5cfe21bb11f`, "firmware: fw_base: access mstatush only on harts that have it", committed by Anup Patel on 2026-12-21 06:04 UTC: https://github.com/riscv-software-src/opensbi/commit/3397a05e1dc279413b9c23ceba7cc5cfe21bb11f
- On 2026-12-22 the commit was on the master branch, with 11 newer commits after it (GitHub compare of the commit with master).

## Specification clause

- Clause: section 3.1.6, "Machine Status Registers (mstatus and mstatush)", RISC-V Privileged Architectures V20211203 (Machine ISA 1.12). The preface of that version lists, among the changes since version 1.11: "Defined the mandatory RV32-only CSR mstatush". The v1.11 document does not contain the word `mstatush`.
- The v1 commit message says "since privileged spec v1.12" without the section number, so it is recorded here. What is known about the A27 manual is in [a27-manual.md](a27-manual.md).
