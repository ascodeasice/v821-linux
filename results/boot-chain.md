# Boot chain of the Avaota F1

The board is booted over USB (FEL mode). Nothing is written to NOR flash or to the SD card. After a power cycle the board starts its factory firmware again.

Order at run time: boot ROM in FEL mode (E907 core), DRAM setup by `xfel ddr`, `scripts/felcpux.py` on the host releases the A27 core, `boot/a27_stub.S`, OpenSBI, Linux with a built-in initramfs, BusyBox shell.

| stage | repository | commit | build_command | output_file |
|---|---|---|---|---|
| OpenSBI | https://github.com/riscv-software-src/opensbi | `547a5bbda7c3ec0096a6c87809851f8c2df047d1` plus `patches/opensbi-01-v821-a27-port.patch` | `make fw` | `build/opensbi/build/platform/generic/firmware/fw_payload.bin` (contains the kernel and the devicetree) |
| bootloader | none on the board; the host does this job with `xfel` (https://github.com/xboot/xfel) and with `scripts/felcpux.py` and `boot/a27_stub.S` of this repository | xfel `7ef4ec63919ddd41e2cf2d87153078cdb6bf1c1d` (3 commits after v1.3.5); `felcpux.py` `4179407`; `a27_stub.S` `2c06dd5` | xfel: `make && sudo make install`; stub: `make stub` | `xfel`; `build/a27_stub.bin` (134 bytes, compared with `boot/a27_stub.bin.golden`) |
| kernel | https://github.com/torvalds/linux | `292ac9b693fa0ccb541abb54c60a8507507ce364` (v7.4-rc6), no patches, config `config/v821_rv32_defconfig` | `make kernel` | `build/kernel/arch/riscv/boot/Image` |
| devicetree | this repository, `dts/sun300i-v821-avaota-f1.dts` | `0820667` | `make dtb` (runs `dtc -O dtb -p 0x4000`) | `build/sun300i-v821-avaota-f1.dtb` |

`make check` builds all of it and runs the host-side checks. The Linux and OpenSBI commits are pinned in `pins.env`. The compiler is riscv64-linux-gnu-gcc 16.2.1 with binutils 2.47.

The project does not use the vendor boot chain (boot0, vendor OpenSBI, U-Boot), so there is no bootloader commit to record. The boot ROM is closed and its version is not known.

## How the outputs are installed

1. Hold the FEL button and replug the USB-OTG cable. `xfel version` must report V821.
2. Run `make boot`. It calls:
   ```sh
   python3 scripts/felcpux.py --fw=build/opensbi/build/platform/generic/firmware/fw_payload.bin --stub=build/a27_stub.bin --log=build/felcpux.log --secs=120
   ```
3. The script runs `xfel ddr`, writes `fw_payload.bin` to `0x80000000` and the stub to `0x83f00000` in DRAM, sets the A27 entry address, and takes the A27 out of reset.
4. OpenSBI starts Linux at `0x80400000` with the devicetree at `0x82200000` (`boot-chain-f1.log`, lines 80 and 81).

## Evidence

`boot-chain-f1.log` is the console of one boot on 2026-12-09. The build output and the host's file paths above and below the capture were removed; nothing else was changed.

- It shows OpenSBI v1.8 (line 37), `7.4.0-rc6-g292ac9b693fa` (line 99) and the shell prompt (line 206).
- It used the same kernel, OpenSBI patch, kernel config and devicetree content as the table. The devicetree was then at `boot/v821-min.dts`; commit `0820667` only moved it.
- The initramfs was older: the libgpiod tools were added on 2026-12-18. They have only run in QEMU, loaded as a separate `-initrd`. No image with them built in has been booted on the board yet.
- The console ends at `/ #`. There is no `login:` prompt, because `/init` starts a shell directly.

## Root filesystem

The root filesystem is an initramfs built into the kernel with `CONFIG_INITRAMFS_SOURCE`. The Makefile sets the option at build time, because it is an absolute path. The SD card is not used, so the MMC test may remove it.

- BusyBox 1.33.2, prebuilt for rv32 (`initramfs/prebuilt/README.md`).
- libgpiod 2.3.2: `gpiodetect`, `gpioinfo`, `gpioget`, `gpioset`, `gpiomon`. In QEMU `gpioget --version` prints `gpioget v2.3.2 (libgpiod v2.2.1)` (commit `f47b700`). It has not been run on the board yet.
- `CONFIG_DEBUG_FS=y` is set, and `/init` mounts debugfs on `/sys/kernel/debug`.

## Fixed clock rates

There is no V821 clock driver in this tree, so the devicetree gives rates as numbers.

| devicetree property | rate | source |
|---|---|---|
| `timebase-frequency` | 40000000 Hz | vendor devicetree, [`sun300iw1p1.dtsi` line 81](https://github.com/Allwinner-Technology/bsp/blob/8bd39a11cbed347483cf7a606163d7575563b8ce/configs/linux-5.4-ansc/sun300iw1p1.dtsi#L81). In `boot-chain-f1.log` two uptime reads around `sleep 5` differ by 5.10 s (lines 195 and 196). This compares the timer only with itself; it does not check the rate against another clock. |
| `serial@42500000` `clock-frequency` | 192000000 Hz | the factory kernel (Linux 5.4.220) prints `uart0, select set 0, baud 115200, uartclk 192000000 beyond rance[24000000, 120000000]` when it boots on this board (that log is not in this repository). The console is readable at 115200 baud with this value. |

The devicetree has no pin controller node yet.

## Serial console on the host

The console is UART0 at 115200 baud, connected to a USB serial adapter (`/dev/ttyUSB0`).

- During `make boot`, `felcpux.py` captures the console into `build/felcpux.log`. These lines have no host timestamps, which the CCU test will need.
