# Names for the V821

Thread link: https://lore.kernel.org/r/20261227111623.4047143-1-ascodeasice@gmail.com

The naming mail was sent on 2026-12-27 to the sunxi maintainers, with the linux-sunxi
and linux-arm-kernel lists and Randolph Lin of Andes in Cc. No maintainer has answered yet. **All names below are provisional.**

| name | block (address in the BSP devicetree) | status |
|---|---|---|
| `sun300i` | SoC prefix | provisional |
| `allwinner,sun300i-v821-pinctrl` | PIO, 0x42000000 | provisional |
| `allwinner,sun300i-v821-r-pinctrl` | second PIO (PL), 0x42000540 | provisional |
| `allwinner,sun300i-v821-ccu` | CCU, 0x42001000 | provisional |
| `allwinner,sun300i-v821-aon-ccu` | second clock block, 0x4a010000 | provisional |
| `allwinner,sun300i-v821-mmc` | SD/MMC, 0x44020000 and 0x44021000 | provisional |

Addresses:
[sun300iw1p1.dtsi](https://github.com/Allwinner-Technology/bsp/blob/8bd39a11cbed347483cf7a606163d7575563b8ce/configs/linux-5.4-ansc/sun300iw1p1.dtsi)
lines 221 (0x4a010000), 239 (0x42001000), 268 (0x42000000),
451 (0x42000540), 919 (0x44020000) and 971 (0x44021000).

The [topic page](https://hackmd.io/@sysprog/B1bwbiEx7g) names the block at 0x4a010000 `r-ccu`. The mail proposes
`aon-ccu`, after the BSP node `aon_ccu`, because this block has its own PLLs and feeds
the main CCU. The r-ccu on other SoCs is the PRCM CCU.

## What the mail asks

1. Whether the `sun300i` prefix and the five compatible strings (pinctrl,
   r-pinctrl, ccu, aon-ccu, mmc) are fine.
2. Whether the MMC compatible should use `allwinner,sun20i-d1-mmc` as a fallback
   if the D1 configuration works on the V821. This has not been tested on the board.
3. Whether Allwinner also plans to post pinctrl, CCU or MMC patches (asked to
   Randolph Lin of Andes).

## Why sun300i

- The vendor calls the SoC family `sun300iw1`: see the file names
  `pinctrl-sun300iw1.c` and `ccu-sun300iw1-app.c` in the
  [public BSP](https://github.com/Allwinner-Technology/bsp/tree/8bd39a11cbed347483cf7a606163d7575563b8ce/drivers).
- SyterKit, an independent project, selects `SOC_SUN300IW1` for the Avaota F1
  ([boards/avaota-f1/Kconfig](https://github.com/YuzukiHD/SyterKit/blob/61ac087b0ffdb82a7e6a5bf868948df14af381ca/boards/avaota-f1/Kconfig)).
- The Andes A27L2 binding patch says "Allwinner V821 sun300i SoC"
  (https://lore.kernel.org/r/20261116003937.1776888-1-minachou@andestech.com ,
  read from the lore git mirror).
- Mainline does not use the `wN` part. Andre Przywara wrote on 2024-06-02:
  "'sun55iw3' is a CPU die identifier only used in Allwinner's BSP kernels,
  mainline uses a different naming scheme."
  (https://lore.kernel.org/r/20240602211509.67df243e@minigeek.lan , read from the
  lore git mirror). Dropping `w1` to get `sun300i` is inferred from this and
  from names such as `sun55i-a523`.
