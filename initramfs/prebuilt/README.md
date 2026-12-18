# prebuilt — why there are binaries in here

`busybox` and the libgpiod tools below are rv32imac / ilp32 soft-float static ELFs, checked straight into the repo.
They are here because **the distro riscv64 cross toolchain cannot build rv32 userspace**.

Arch's `riscv64-linux-gnu-gcc` depends on `riscv64-linux-gnu-glibc`, and that package
ships only `ld-linux-riscv64-lp64d.so.1` — none of its 1559 files is an `ilp32` or
`rv32` runtime. The package description's "Cross compiler for 32-bit and 64-bit RISC-V"
refers to binutils' BFD target coverage, not to having an rv32 libc. Actually trying it
stops at:

```
riscv64-linux-gnu-ld: cannot find crt1.o: No such file or directory
riscv64-linux-gnu-ld: cannot find -lc
```

The kernel, OpenSBI and `a27_stub` are unaffected: all three are freestanding
throughout and link neither libc nor libgcc (the kernel's `__ashldi3` and friends come
from `CONFIG_GENERIC_LIB_*`, OpenSBI's 64-bit division from `lib/utils/libquad/`). So
userspace is the only piece that needs a prebuilt.

## The file

| File | Size | sha256 |
|---|---|---|
| `busybox` | 1670248 | `12a7a01837e7e3ff5f6c8a663d810c674081e12a84413b9a7876568a4228f092` |

It is:

```
ELF 32-bit LSB executable, UCB RISC-V, RVC, soft-float ABI, statically linked
Tag_RISCV_arch: rv32i2p0_m2p0_a2p0_c2p0
```

The ABI has to match the `riscv,isa-extensions = "i","m","a","c"` declared in
`dts/sun300i-v821-avaota-f1.dts`. A hard-float (ilp32d) build SIGILLs on the `fsd` instruction in
glibc's `__sigsetjmp`: the dts does not declare F/D, so the kernel never enables the
FPU and the first floating-point instruction is an illegal instruction.

## Rebuilding it yourself

You need a toolchain with an rv32 static libc. Two options:

**XuanTie (what was originally used; the hardware-verified binary came from it)**

```sh
# busybox 1.33.2, configured from config/busybox-rv32.config
make CROSS_COMPILE=<xuantie>/bin/riscv64-unknown-linux-gnu- -j$(nproc)
```

**zig (one package brings its own musl source, no multilib problem; not yet verified
on hardware)**

```sh
zig cc -target riscv32-linux-musl -mcpu=generic_rv32+m+a+c -static -Os ...
```

busybox 1.33.2 is from 2021 and does not pin `-std`, so building it with gcc 15 runs
into the gnu23 default (`bool`/`true`/`false` become keywords); add `-std=gnu11` to
`CONFIG_EXTRA_CFLAGS`.

## libgpiod v2 tools

`gpiodetect`, `gpioinfo`, `gpioget`, `gpioset` and `gpiomon` are libgpiod 2.3.2, for
the pinctrl test of the term-project spec (it uses `gpioinfo`, `gpioset`, `gpioget
--numeric` and `gpiomon --edges both --debounce-period`, and wants libgpiod v2 on the
root filesystem). They go to `/bin` through `initramfs/initramfs.list.in`.
`gpionotify` is left out because nothing uses it.

| File | Size | sha256 |
|---|---|---|
| `gpiodetect` | 51864 | `a933c73db3d152ce75a14cacb1d758edefe765f364373ff6e58b866f6e5a61cb` |
| `gpioinfo` | 56788 | `83b3fd6a8619a355851bfb6403eda47cab341f33d0d8da3e7c5c67c78073ad5b` |
| `gpioget` | 63360 | `1858fcf6fec8119c236a1c9109633b9788c5099d2f9a0e3734275b52924b7b89` |
| `gpioset` | 70504 | `5489e507c75cfe943f619c4a1e605520607d945e5993f370f1699b906706df1b` |
| `gpiomon` | 79984 | `2967b90ffa90272ead2eb698e0b522dc47345a4929dea96bb1b86eaae73add73` |

Each one is:

```
ELF 32-bit LSB executable, UCB RISC-V, RVC, soft-float ABI, version 1 (SYSV), statically linked, stripped
Tag_RISCV_arch: "rv32i2p1_m2p0_a2p1_c2p0_zmmul1p0_zaamo1p0_zalrsc1p0_zca1p0"
```

The extra names in the arch string are the sub-extensions that newer specs split out of
M and A (zmmul, zaamo, zalrsc) and C (zca); they add no instructions beyond IMAC, and
`objdump -d` of every tool finds no floating-point instruction.

They are built with zig 0.17.1 (official `zig-x86_64-linux-0.17.1.tar.xz`, sha256
`3581863e3cbcfd0fce0efc682ce7e9e93da96668a977791d356a26d2a7e9b17a`), which brings its own
musl and compiler-rt for riscv32, so no rv32 sysroot is needed:

```sh
sh scripts/build-libgpiod.sh <path>/zig <path>/libgpiod-2.3.2.tar.xz <empty work dir>
```

The script checks the tarball's sha256 (the tarball's signature by Bartosz Golaszewski,
key `91E5132DE5B5461D7BA265FC059D2ECBFF3684C3`, verifies too), builds with meson
(`-Os`, `-static`, `--gc-sections`) and strips with binutils, because `zig objcopy`
cannot strip riscv32 (`error: unimplemented`). Two builds from different work
directories gave the same sha256 for all five files.

Not verified on hardware yet; QEMU `virt` runs them (see the libgpiod commit message).
