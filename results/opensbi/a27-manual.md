# Andes A27: privileged specification version

No Andes document found so far states which privileged specification version the A27 implements. No CSR reports the version either.

What the board shows (Avaota F1, V821, mvendorid 0x31e, marchid 0x80000a27):
- Reading or clearing `mstatush` (CSR 0x310) raises an illegal-instruction exception (mcause 2).
- `mcountinhibit` (added in privileged spec v1.11) can be read.
- `menvcfg` (added in v1.12) raises an illegal-instruction exception.
- OpenSBI prints "Boot HART Priv Version : v1.11" on this board (f1.log, line 76). OpenSBI derives this by probing CSRs.

So the commit message of v1 describes the missing `mstatush` as observed on the A27. It does not claim a specification version for the core.
