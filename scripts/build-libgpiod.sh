#!/bin/sh
# Rebuild the libgpiod v2 tools in initramfs/prebuilt/ (rv32imac / ilp32 soft-float,
# static, musl).
#
# Usage: build-libgpiod.sh <zig> <libgpiod-2.3.2.tar.xz> <work dir>
#   zig:       path to the zig binary (tested with 0.17.1, official x86_64-linux tarball)
#   tarball:   https://mirrors.edge.kernel.org/pub/software/libs/libgpiod/libgpiod-2.3.2.tar.xz
#   work dir:  an empty scratch directory; the source is unpacked and built there
#
# Why zig: the distro riscv64-linux-gnu-gcc has no rv32 libc (initramfs/prebuilt/README.md),
# and zig carries musl and compiler-rt for riscv32 itself, so nothing else is needed.
# The ABI must be ilp32 soft-float for the same reason as busybox: the dts declares no
# F/D, so the first FP instruction is an illegal instruction.
#
# Nothing here is wired into make: the binaries are checked in (like busybox) so that
# building the kernel does not need zig. Run this only to refresh them, then update the
# sha256 table in initramfs/prebuilt/README.md.
set -eu

[ $# -eq 3 ] || { sed -n '4,8p' "$0"; exit 2; }
ZIG=$(readlink -f "$1"); TARBALL=$(readlink -f "$2"); WORK=$3
TOP=$(cd "$(dirname "$0")/.." && pwd)
OUT=$TOP/initramfs/prebuilt

VERSION=2.3.2
SHA256=dc48fb87cd72019745acb201599caf559556b5d913844df0ed011067d19e9a6b
TOOLS="gpiodetect gpioinfo gpioget gpioset gpiomon"
TARGET="-target riscv32-linux-musl -mcpu=generic_rv32+m+a+c"

echo "$SHA256  $TARBALL" | sha256sum -c -

mkdir -p "$WORK"
WORK=$(cd "$WORK" && pwd)
rm -rf "$WORK/libgpiod-$VERSION" "$WORK/build"
tar xJf "$TARBALL" -C "$WORK"

# Each element is one argv word, so the -target pair and -mcpu stay separate.
cat > "$WORK/cross.ini" <<EOF
[binaries]
c = ['$ZIG', 'cc', $(for w in $TARGET; do printf "'%s', " "$w"; done | sed 's/, $//')]
ar = ['$ZIG', 'ar']
ranlib = ['$ZIG', 'ranlib']

[host_machine]
system = 'linux'
cpu_family = 'riscv32'
cpu = 'rv32imac'
endian = 'little'
EOF

# Fixed paths and no timestamps make the output depend only on the inputs.
export ZIG_GLOBAL_CACHE_DIR="$WORK/zig-cache" ZIG_LOCAL_CACHE_DIR="$WORK/zig-cache"
export SOURCE_DATE_EPOCH=0

meson setup "$WORK/build" "$WORK/libgpiod-$VERSION" \
	--cross-file "$WORK/cross.ini" \
	--buildtype=minsize -Db_ndebug=true \
	--default-library=static -Dprefer_static=true \
	-Dc_args="['-ffunction-sections','-fdata-sections']" \
	-Dc_link_args="['-static','-Os','-Wl,--gc-sections']" -Db_pie=false \
	-Dtools=enabled -Dgpioset-interactive=disabled -Dtests=disabled \
	-Dbindings-cxx=disabled -Dbindings-glib=disabled -Ddbus=disabled \
	-Dintrospection=disabled -Dsystemd=disabled

ninja -C "$WORK/build" -j2 $(for t in $TOOLS; do printf 'tools/%s ' "$t"; done)

for t in $TOOLS; do
	# zig objcopy cannot strip riscv32 ("error: unimplemented"); binutils can.
	"${CROSS:-riscv64-linux-gnu-}strip" -o "$OUT/$t" "$WORK/build/tools/$t"
	chmod 0755 "$OUT/$t"
done

cd "$OUT"
file $TOOLS
sha256sum $TOOLS
