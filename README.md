# defib

Universal camera recovery tool - shocking dead devices back to life.

A modern, async Python tool for recovering bricked IP cameras via UART serial
and network protocols. Supports HiSilicon, Goke, and other SoC families.

## Web UI (No Install Needed)

**[Launch Web Recovery Tool](https://openipc.github.io/defib/)** — works directly
in Chrome/Edge/Opera using the WebSerial API. Just open the page, select your
chip and firmware, connect your USB-serial adapter, and go.

## Installation (CLI)

defib is not published on PyPI — install it from the repository:

```bash
uv tool install git+https://github.com/OpenIPC/defib
# or
pipx install git+https://github.com/OpenIPC/defib
```

To run it once without installing anything (swap in your own chip and port):

```bash
uvx --from git+https://github.com/OpenIPC/defib defib burn -c hi3516ev300 -p /dev/ttyUSB0 -t
```

## Quick Start

```bash
# List supported chips (120+)
defib list-chips

# List available serial ports
defib ports

# Recover a device via UART using a raw device path
defib burn -c hi3516ev300 -f u-boot.bin -p /dev/ttyUSB0

# Recover a device via UART using a stable alias
defib burn -c hi3516ev300 -f u-boot.bin -p /dev/uart-orangepi5plus

# Interactive TUI
defib tui

# Network recovery via TFTP
defib network -f firmware.bin --nic eth0

# JSON output for AI agents / automation
defib burn -c gk7205v200 -f u-boot.bin --output json
```

## Boot a Linux FIT from RAM

`burn` already uploads U-Boot to RAM. For a console, use `burn -f u-boot.bin -t`.
To continue to Linux, supply a self-contained FIT with a kernel, DTB and
initramfs. Use an OpenIPC build that stops at `OpenIPC # ` on UART boot
and supports `bootm` and the selected transfer command.

```bash
defib burn -c hi3519dv500 -p "$PORT" -f ./u-boot.bin \
  --fit ./image.itb --fit-addr 0x44000000
```

The example uses a tested DV500 RAM layout. Choose a staging address in
free RAM for the entire FIT. The kernel's FIT `load` and `entry` properties
describe where U-Boot unpacks and starts the kernel. They do not specify
where to put the FIT itself.

On Hi3519DV500, `burn --fit` disables automatic execution after transfer,
enables FIT verification and limits relocation to the first 128 MiB.
It sets initramfs arguments for ttyAMA0 unless the loader already provides
`rdinit=/init` without a flash root. These settings apply to the current
session. The command never runs `saveenv`. Plain `burn` and `install`
leave this setup to the loader.

The transfer uses YMODEM by default. To serve the same bytes via TFTP on
UDP 1069, add `--host-ip "$HOST_IP" --device-ip "$BOARD_IP"`. Configure the
host address first. Only the specified device IP can request `ram.itb`.
Use a trusted network. The addresses and TFTP settings are temporary.
After `bootm`, defib waits for `Booting Linux`. Use `--fit-ready "my init marker"`
to wait for a later console message, or `-t` for the terminal.
The selected loader and kernel determine flash access.
Use a trusted RAM-only initramfs when testing without modifying storage.

## Grain Media GM8126

**Untested on hardware.** Recovery is over USB, through the updater the SoC
starts by itself when flash has no valid header (or when the boot straps say
USB). The camera's USB port must be wired as a device. It takes SPI NOR up to
16 MiB; nothing is uploaded and no vendor file is needed.

```bash
pip install 'defib[grainmedia]'
defib dump-flash -c gm8126 -o backup.bin
defib install -c gm8126 --firmware openipc.gm8126-nor-lite.tgz --uboot u-boot-gm8126-nor.bin
defib restore -c gm8126 -i backup.bin
```

`install` and `restore` first save the whole flash to
`gm8126-backup-<time>.bin` in the current directory, and refuse to write if
the updater does not read flash back. The backup may hold Wi-Fi keys. The
flash header is written last, so an interrupted run leaves a camera that
enters the updater again. `install` keeps the environment and `rootfs_data`
unless `--wipe-env` / `--wipe-rootfs-data` is given. An erased chip needs its
size: `--nor-size 8`, or `--size 8MB` on `dump-flash`. There is no reset
command: power-cycle the camera at the end. `burn` has no equivalent here.

Dumps are in flash order, as a programmer clip reads them. One read through
the vendor's U-Boot has every 32-bit word reversed, and `restore` refuses it.

Linux needs root or a udev rule for `1233:5677`; Windows needs the WinUSB
driver on that device.

## SigmaStar SSC335, SSC333, SSC337

The console pins of these SoCs double as an I2C port to the flash, so a camera
is read and written without desoldering, also when its bootloader is gone. It
takes a **CH347T** programmer in mode 1 (`1a86:55db`); a USB-UART adapter
cannot do it. SPI NOR up to 16 MiB. Tested on an Anjoy MC-J10 (SSC335) only.

Use 3.3 V, disconnect the UART adapter, and power the camera from its own
supply. On programmer boards with a ZIF socket these are the pins of the I2C
memory ("24") half:

| CH347T | "24" socket pin | Camera console |
|---|---|---|
| SDA (chip pin 12) | 5 | TX |
| SCL (chip pin 11) | 6 | RX |
| GND | 4 | GND |

```bash
uv tool install 'defib[sigmastar] @ git+https://github.com/OpenIPC/defib'
defib dump-flash -c ssc335 -o backup.bin
defib install -c ssc335 --firmware openipc.ssc335-nor-lite-split.tgz
defib restore -c ssc335 -i backup.bin
```

If nothing answers, check the camera's power, then swap TX and RX.

The [web page](https://openipc.github.io/defib/) backs up and writes without an
install, through WebUSB in Chrome, Edge, or Opera: pick the chip, connect the
programmer, save the backup, then write OpenIPC's U-Boot or a whole-chip backup.
The camera stays stopped until you write or press "Restart camera"; if the tab
was closed, cut the camera's power once.

Every command resets the camera twice: once to stop it, so that it does not use
the flash meanwhile, and once to start it at the end. `install` and `restore`
first save the whole flash to `<chip>-backup-<time>.bin` in the current
directory (it may hold Wi-Fi keys). After an interrupted write, run the same
command again. 8 MB takes about 4 minutes to read; `--i2c-speed 100` is slower
and helps with long wires.

`install` over the vendor's firmware replaces the whole flash and prints the
`ethaddr` of the vendor's U-Boot. The camera may use another MAC address (the
MC-J10 does), so note it from the label or your router first. Over OpenIPC
`install` keeps the environment unless `--wipe-env`, and `rootfs_data` unless
`--wipe-rootfs-data` or the new firmware moves it.

Linux needs root or this udev rule; Windows needs the WinUSB driver on
interface 2 of the programmer:

```
SUBSYSTEM=="usb", ATTR{idVendor}=="1a86", ATTR{idProduct}=="55db", TAG+="uaccess"
```

Save it as `/etc/udev/rules.d/70-ch347.rules` and replug the programmer.

## Xiongmai XM530V200

Backs the flash up from the camera's own password-gated U-Boot (it prints
`CPU: XM550V200WX2`) without writing to it. defib gets past the password,
loads OpenIPC's RAM build of U-Boot with `loady`, starts it with `bootm`,
then reads the flash there and `tftpput`s it to a TFTP server defib runs
itself. The file is kept only if its CRC32 matches the one the board
computed. 8 MiB takes about 30 s, against an hour of `md.b` over the UART.

```bash
defib dump-flash -p /dev/ttyUSB0 -c xm530v200 \
    --chainload u-boot-xm530v200-ram.img \
    --tftp 192.168.1.2 --device-ip 192.168.1.20 --tftp-port 6969 -o backup.bin
```

`--tftp` is this host's address as the camera sees it. `--device-ip` is a
free address on the same network for the camera, used for this session
only. With `--tftp-port` above 1023 no root is needed. The camera must be
on Ethernet. Start it powered off (or at its `U-Boot>` prompt) and power it
on when asked. `--chainload` takes the uImage that OpenIPC/u-boot's
`build.sh xm530v200-ram` writes. That build never clears the flash's write
protection on probe, and has no saved environment or autoboot.

`--tftp` also works on its own, from any running OpenIPC U-Boot that has
`tftpput` (port 69 unless that U-Boot has `CONFIG_TFTP_PORT`).

## Novatek

NT98560/561/562/566, NT98321/323 and NT98532/533 get OpenIPC U-Boot started
from RAM, with nothing written to flash.

**Over Ethernet** (XM and other boards with the boot straps at flash): with no
valid loader in flash, the mask ROM falls through to Ethernet boot. defib
answers its DHCP and serves the loader and the pack over TFTP; the serial
console is only used to stop U-Boot's autoboot.

```bash
sudo defib burn -c nt98562 -p /dev/ttyUSB0 --nic eth0   # then power the board on
```

defib's DHCP answers only the ROM's and the loader's `00:00:00:xx:xx:xx`
MACs, at once and by broadcast, so it can share a network with a DHCP
server. It needs root for ports 67 and 69 (stop any TFTP server on this host
first). `--host-ip` defaults to the NIC's own address (else 192.168.1.10 is
added for the run) and `--device-ip` to `.251` on that /24.

**Over UART**, with the boot straps at UART:

```bash
defib burn -c nt98566 -p /dev/ttyUSB0          # or --nand for a SPI NAND board
```

Power the board on with the boot straps at UART (BS = 0xC; 4 on NT9832x).
defib sends the write loader to the mask ROM, then the pack to the write
loader, which starts OpenIPC U-Boot from RAM. Both come from
`novatek-recovery.tar.gz` on OpenIPC/u-boot's `novatek` release, or `-f`.

A blank flash does not get the ROM to UART on a normal network: its auto-boot
goes flash, SD, then Ethernet, and once a DHCP server answers it waits for
TFTP with no timeout. Only with no DHCP offer does it go on to USB and then
UART, about 100 s after power-on.

The write loader stage has run on an NT98562. The ROM stage follows a dump
of the NA51089 ROM's UART handler but has not run on silicon. The ROM's UART
may not be the console: NT98533's ROM guide says UART1, while its write
loader serves UART0, and A revisions of the NT9832x use UART1. The NT9852x
family has no UART boot in its SDK.

## Full Firmware Install (UART + TFTP)

Flash a complete OpenIPC release (U-Boot + kernel + rootfs) in one command:

```bash
defib install -c hi3516ev300 \
  --firmware openipc.hi3516ev300-nor-lite-split.tgz \
  -p /dev/uart-IVG85HG50PYA-S \
  --power-cycle --nor-size 8
```

The install command orchestrates the entire process:
1. Extracts and verifies the firmware tarball (MD5 checksums)
2. Resolves U-Boot from OpenIPC releases (or uses cached/local copy)
3. Reaches an OpenIPC U-Boot shell through boot ROM or a registered stock-U-Boot bootstrap
4. Detects the flash and selects the standard OpenIPC layout
5. Starts a multi-file TFTP server and configures U-Boot networking
6. Flashes U-Boot and the firmware with CRC32 verification: the kernel and
   rootfs into fixed slots, or, from a `-split.tgz` package, one `firmware.bin`
   where the boot area ends (0x50000), which the kernel divides at boot
7. Saves the boot environment and resets

Requires root for TFTP port 69 and NIC IP assignment. Standard 8/16/32 MiB
NOR layouts are selected from U-Boot flash detection; `--nor-size` remains an
explicit override.

hi3516ev200, hi3516ev300, hi3518ev300, hi3516dv200, gk7205v500/v510/v530, the
gk7205v200 family and hi3516cv300/ev100 take their U-Boot from OpenIPC/u-boot,
published once per flash type as
`u-boot-<chip>-nor.bin` and `u-boot-<chip>-nand.bin`. `install` picks the build
from `--nand`; `burn` loads the NOR build unless `--nand` is given. On NAND
these SoCs use a UBI-only layout:

| Offset | Size | Contents |
|--------|------|----------|
| `0x000000` | 768K | boot: `u-boot-<chip>-nand.bin` |
| `0x0C0000` | 256K | env |
| `0x100000` | rest of chip | ubi: volume `rootfs` (`rootfs.ubifs.<board>`, with the kernel as `/boot/fitImage`), plus `rootfs_data` |

```bash
defib install -c hi3516ev300 --nand \
  --firmware openipc.hi3516ev300-nand-lite.tgz \
  -p /dev/ttyUSB0 --power-cycle
```

The NAND U-Boot's default environment defines `mtdparts`, `bootcmd` and
`bootargs` for this layout, so the installer leaves them alone: it writes U-Boot,
erases the `ubi` partition (`nand erase.part ubi`) and fills it the way the
U-Boot's own `fwupd` does: `ubi part ubi`, a `rootfs` volume of the image's size
plus 4 MiB (the exact size if that does not fit), `rootfs_data` taking the rest,
then `ubi write` of `rootfs.ubifs.<board>` and a read-back CRC check. It then
resets the environment to the U-Boot defaults (`env default -a`), restores the
camera's `ethaddr` and saves. The `kernel` and `rootfs-data` stages are no-ops
on this layout: both live inside UBI. Packages built before
OpenIPC/firmware#3253 also carry the whole UBI device, `rootfs.ubi.<board>`;
from those the installer writes that image raw with `nand write.trimffs`.
gk7205v510/v530 NAND packages are published under board `gk7205v500`.
Before erasing anything the installer reads the chip's size and bad blocks
(`nand bad`), and refuses a bad block in the boot area or an image that does not
fit the good blocks after `0x100000` (for `rootfs.ubifs`, with UBI's own
reserved blocks counted).

hi3519dv500 uses the same NAND layout. Its boot area holds the signed NAND boot
image, `u-boot-hi3519dv500-<variant>-nand.bin` (383 KiB), the one
`burn --nand` loads, so give the board variant:

```bash
defib install -c hi3519dv500:dmeb --nand \
  --firmware openipc.hi3519dv500-nand-ultimate.tgz \
  -p /dev/ttyUSB0 --power-cycle
```

`install --nand` on any other chip still uses the older split layout (raw
kernel partition, `mtdparts` and `bootcmd` set by the installer).

gk7202v300, gk7205v200, gk7205v300 and gk7605v100 take their U-Boot from
OpenIPC/u-boot (`openipc-hisilicon`), also published per flash type. That NOR
U-Boot works out the layout at every boot, so `install` loads its default
environment (`env default -a`, keeping the camera's `ethaddr`) instead of
writing `mtdparts` and `bootcmd`. Besides the fixed-slot package, their firmware
ships a split NOR package, `openipc.<board>-nor-<variant>-split.tgz`, and
`install` recognises it by its contents:

| Offset | Size | Contents |
|--------|------|----------|
| `0x000000` | 256K | boot: `u-boot-<chip>-nor.bin` |
| `0x040000` | 64K | env |
| `0x050000` | rest of chip | firmware: `firmware.bin.<board>` (the uImage, then the squashfs at the next 64 KiB); the kernel divides it into `kernel`, `rootfs` and `rootfs_data` at boot, from its own device tree |

On NOR, hi3516cv608/cv610/cv613 and hi3519dv500/hi3516dv500 ship only the split
package, one build per family (`openipc.hi3516cv6xx-nor-lite-split.tgz`,
`openipc.hi3519dv500-nor-ultimate-split.tgz`). Their boot partition holds
the signed boot image, `u-boot-<chip>[-<variant>]-nor.bin`. hi3519dv500's
image is 383 KiB, so its board puts the env at `0x80000` (256K) and the
firmware at `0xC0000`. Each board's boot area is data in `defib.firmware`
(`NOR_BOOT_AREAS`), and `install` writes `firmware.bin` where it ends.

```bash
defib install -c gk7205v300 \
  --firmware openipc.gk7205v300-nor-ultimate-split.tgz \
  -p /dev/ttyUSB0 --power-cycle
```

The `rootfs` stage writes `firmware.bin` where the boot area ends and erases
the rest of the chip, so the first boot starts with an empty overlay; the
`kernel` and `rootfs-data` stages have nothing of their own to do. Any U-Boot
that loads the kernel from there boots the image -- the kernel ignores whatever `mtdparts`
and `root=` it passes -- so a plan without the `uboot` stage needs no more than
that. See the [OpenIPC wiki](https://github.com/OpenIPC/wiki/blob/master/en/nor-split-layout.md)
for the layout itself.

Targets that must bootstrap through a stock U-Boot use an explicit U-Boot
variant. For example, HiWatch DS-I203 uses:

```bash
defib install -c hi3518ev100:hiwatch-ds-i203 \
  --firmware hi3518ev100_lite_hiwatch-ds-i203-nor.tgz \
  --wipe-env -p /dev/ttyUSB0
```

For such selectors, Defib resolves the published U-Boot variant through the
normal OpenIPC release/cache mechanism. Hikvision Ctrl+U / `HKVS #` / YMODEM
handling lives in `defib.vendors.hikvision`. The registry also carries any
installer-only runtime environment required to complete the migration (for the
DS-I203, `phyaddru=3` so the chainloaded U-Boot can use TFTP). These values are
transient and disappear when Defib replaces the old persistent environment.
The `env` stage on a stock-U-Boot NOR migration requires explicit
`--wipe-env`; Defib refuses that destructive environment migration otherwise,
and restores the captured factory `ethaddr`. Other selected stages can be run
without wiping the environment.

Generic NOR installs preserve the existing `rootfs_data` overlay by default.
Add `--wipe-rootfs-data` when a clean persistent overlay is desired; Defib
erases the region and verifies the erased contents by CRC before continuing.
When an exact `--stage` plan is used, that plan must include
`--stage rootfs-data`; `--skip-stage rootfs-data` conflicts with an explicit
wipe. Registered stock-U-Boot migrations retain their existing `rootfs_data`
cleanup behavior.

The release U-Boot owns boot-critical hardware initialization such as DDR
cold-init and RAM probing limits. Defib owns the layout it actually flashes: it
detects NOR capacity, selects the standard OpenIPC 8/16/32 MiB layout, and
persists the matching `mtdparts` before the first Linux boot (except on the
gk7205v200 family above, whose U-Boot sets `mtdparts` itself). Device runtime
policy such as `osmem`, Linux PHY parameters and sensor selection belongs to the
firmware/device profile. An explicit local U-Boot can still be supplied with
`--uboot`.

For development and hardware bring-up, `install` can run a selected subset of
the destructive stages without changing the default production flow. Repeat
`--stage` to build an exact plan, or repeat `--skip-stage` to subtract from the
normal full install. Available stages are `uboot`, `kernel`, `rootfs`,
`rootfs-data`, `env`, and `reset`.

```bash
# On a device that already boots OpenIPC U-Boot, re-run only persistent
# environment migration/verification. No TFTP starts and U-Boot/kernel/rootfs
# are left untouched. Exact stage selection does not imply the final reset
# unless `--stage reset` is also present.
defib install -c hi3518ev100:hiwatch-ds-i203 \
  --firmware hi3518ev100_lite_hiwatch-ds-i203-nor.tgz \
  --uboot u-boot-hi3518ev100-ddr3-256m-universal.bin \
  --wipe-env --stage env -p /dev/ttyUSB0 -d

# Starting from genuine stock U-Boot, include the bootloader write before env.
defib install -c hi3518ev100:hiwatch-ds-i203 \
  --firmware hi3518ev100_lite_hiwatch-ds-i203-nor.tgz \
  --uboot u-boot-hi3518ev100-ddr3-256m-universal.bin \
  --wipe-env --stage uboot --stage env -p /dev/ttyUSB0 -d

# Generic NOR install with a clean persistent overlay.
defib install -c hi3516ev200 \
  --firmware openipc.hi3516ev200-nor-lite.tgz \
  --wipe-rootfs-data -p /dev/ttyUSB0

# Full production plan except kernel/rootfs writes.
defib install -c hi3518ev100:hiwatch-ds-i203 \
  --firmware hi3518ev100_lite_hiwatch-ds-i203-nor.tgz \
  --wipe-env --skip-stage kernel --skip-stage rootfs -p /dev/ttyUSB0
```

`--stage` and `--skip-stage` are mutually exclusive. On a registered stock
U-Boot target, if Defib actually had to chainload OpenIPC U-Boot from the
factory bootloader, a partial persistent plan must include the `uboot` stage;
this prevents an accidental kernel/rootfs/environment migration while leaving
the factory bootloader installed. Later partial stages are available once the
device already boots OpenIPC U-Boot.

## Flash Dump Restore

Restore a full flash dump (e.g., vendor firmware backup) to a device.
Supports NOR, NAND, and eMMC — auto-detected from U-Boot.

```bash
# Restore from a directory of mtd partition files
defib restore -c hi3516av200 -i /path/to/dump/ \
  -p /dev/uart-hi3516av200 --power-cycle

# Restore a single flash image to NOR
defib restore -c hi3516ev300 -i flash_dump.bin \
  -p /dev/ttyUSB0 --flash-type nor --power-cycle

# Use a custom U-Boot binary (e.g., vendor or custom build)
defib restore -c hi3516av200 -i /path/to/dump/ \
  --uboot /path/to/u-boot.bin -p /dev/ttyUSB0 --power-cycle

# Restore directly from an ipctool backup file
defib restore -c hi3516av200 -i backup.bin \
  --uboot /path/to/u-boot.bin -p /dev/ttyUSB0 --power-cycle
```

ipctool backup files (`.bin` with YAML header) are auto-detected. Partition
layout, names, and UBI volume metadata are extracted from the embedded YAML —
no manual `--mtdparts` needed.

The restore process:
1. Burns U-Boot to RAM via boot ROM protocol
2. Detects post-boot mode (download command protocol or U-Boot shell)
3. Auto-detects flash type (NAND/NOR/eMMC) from U-Boot
4. Sets up networking and starts a TFTP server
5. Transfers each partition to RAM and writes to flash
6. Resets the device

For NAND devices, writes are automatically page-aligned (2KB).
Handles both `tftpboot` and `tftp` U-Boot commands transparently.

## Features

- All 3 HiSilicon/Goke UART protocols (Standard, V500, CV6xx)
- 120+ supported SoC chips
- Full firmware install via UART + TFTP with CRC32 verification
- Reusable stock U-Boot bootstrap implementations plus release U-Boot variants
- Multiple interfaces: CLI, TUI, Web UI, JSON for automation
- Multi-file TFTP server with filename-based routing
- UART session capture/replay (.dcap format)
- Friendly serial-port discovery for multi-UART setups
- macOS serial workaround (ACK byte correction)
- Cross-platform: Linux, macOS, Windows

## Automated Power Cycling

Defib can automatically power-cycle devices, eliminating manual intervention
for recovery loops and research workflows.  The backend is selected via
`DEFIB_POWER_TYPE`:

### MikroTik RouterOS PoE switch (default)

```bash
export DEFIB_POWER_TYPE=routeros           # optional, the default
export DEFIB_POE_HOST=192.168.88.1
export DEFIB_POE_USER=admin
export DEFIB_POE_PASS=

defib burn -c hi3516ev300 -p /dev/uart-IVG85HG50PYA-S --power-cycle -b

# Burn and open serial terminal to see boot output (Ctrl-C to exit)
defib burn -c hi3516ev300 -p /dev/uart-IVG85HG50PYA-S --power-cycle -t
```

### OpenIPC Vectis UART bridge

[Vectis](https://github.com/OpenIPC/vectis) is a USB/Ethernet UART bridge
that exposes the camera's UART over TCP and drives camera power via the
bridge's RTS/DTR lines.  Vectis ≥ 1.2.0 speaks [RFC 2217][rfc2217] (Telnet
COM Port Control Option) on the listener: the data path is binary safe
and modem-control lines are commanded out-of-band as `SET-CONTROL`
sub-options instead of in-band magic bytes.  Defib uses the same TCP
connection for the UART and the reset:

[rfc2217]: https://datatracker.ietf.org/doc/html/rfc2217

```bash
export DEFIB_POWER_TYPE=vectis
export DEFIB_VECTIS_HOST=172.17.32.17
export DEFIB_VECTIS_PORT=35240             # optional, the upstream default

defib burn -c hi3516cv300 -p rfc2217://172.17.32.17:35240 --power-cycle -b
```

The `rfc2217://` URL scheme routes the UART through pyserial's RFC 2217
client (which handles RFC 854 escaping for `0xFF` and the `SET-CONTROL`
DTR/RTS pulse for reset).  An older Vectis without RFC 2217 support is
still reachable via the legacy `tcp://host:port` URL and the in-band
`Ctrl+P` reset trigger.

Smoke-test the bridge first with `telnet` (which negotiates RFC 2217)
or with `socat` (which stays in legacy raw mode):

```bash
telnet 172.17.32.17 35240
# Or, legacy raw mode:
socat -,raw,echo=0 TCP:172.17.32.17:35240
```

> Note: Vectis only emits a fixed-width reset pulse, so it does not
> work with `defib restore` (which needs independent
> `power_off`/`power_on`).
>
> Note: tight-loop bootrom catching needs a low-RTT link to Vectis.
> Over a high-RTT WAN link the bootrom's `0x20`-marker / `0xAA`-ack
> window can close before the round-trip completes; running Vectis
> on the same host as defib (or close to it on a LAN) is recommended.

### Tasmota smart plug

Any plug running [Tasmota](https://tasmota.github.io/) (or a firmware that
speaks the same `/cm?cmnd=` HTTP API) in front of the camera's power supply.
Each switch is confirmed from the plug's reply, so a cycle that did not
happen is an error rather than a silent no-op:

```bash
export DEFIB_POWER_TYPE=tasmota
export DEFIB_TASMOTA_HOST=192.168.1.50
export DEFIB_TASMOTA_RELAY=1               # optional, multi-relay devices only
export DEFIB_TASMOTA_USER=admin            # optional, if a web password is set
export DEFIB_TASMOTA_PASSWORD=secret

defib burn -c gk7205v500 -f u-boot-gk7205v500-nand.bin -p /dev/ttyUSB0 --power-cycle -t
```

On a mains plug, leave the default 3 s off time alone: a camera brick can
hold enough charge to ride through a shorter gap.

### Generic HTTP relay

Any relay that turns on and off with a plain GET request — for example a
small local bridge in front of a cloud-only smart switch:

```bash
export DEFIB_POWER_TYPE=http
export DEFIB_HTTP_POWER_ON_URL=http://127.0.0.1:8090/relay/on
export DEFIB_HTTP_POWER_OFF_URL=http://127.0.0.1:8090/relay/off
export DEFIB_HTTP_POWER_TIMEOUT=10         # optional, seconds per request

defib agent upload -c hi3516ev300 -p /dev/ttyUSB0 --power-cycle
```

The cycle is timed on the host, so it inherits the relay's latency.
`agent upload --power-cycle` copes with that by starting the handshake while
the camera is still off and re-cycling once if the bootrom does not answer.

Both are single-outlet controllers: `--poe-port` does not apply, and like
Vectis they do not work with `defib restore`.

### USB hub port (uhubctl)

For boards powered from a USB port: a hub with per-port power switching
(`ppps`) can cut VBUS to that one port.  Defib drives
[uhubctl](https://github.com/mvp/uhubctl), so it needs to be installed and
allowed to talk to the hub (its udev rule, or run it via sudo).  Find the
port by listing the hubs with `uhubctl`, then switching candidate ports off
one at a time (`uhubctl -l 3-2.3 -p 3 -a off`) until the console goes quiet:

```bash
export DEFIB_POWER_TYPE=uhubctl
export DEFIB_UHUBCTL_LOCATION=3-2.3        # hub location as `uhubctl` lists it
export DEFIB_UHUBCTL_PORT=3
export DEFIB_UHUBCTL_COMMAND="sudo uhubctl"  # optional, default `uhubctl`

defib burn -c hi3519dv500:dmebpro -p /dev/ttyUSB2 --power-cycle -b
```

A USB 3 hub shows up as two hubs (e.g. `3-2` and `4-2`); either location
works, and uhubctl switches both.  Each switch is confirmed from uhubctl's
reported port status, but that is what the hub *says*: a hub that gangs VBUS
in hardware reports `off` and keeps the board powered, so check once that the
board really goes dark.  Leave the UART adapter on a different port, or the
console drops with the power.

The `-t` flag auto-detects the post-boot mode:
- **Normal U-Boot shell** (e.g. hi3516ev300): a two-way serial terminal — your
  keystrokes go to the board and its output comes back. Ctrl-C exits the
  terminal rather than being sent on to U-Boot.
- **Download command mode** (e.g. hi3516av200): interactive `defib>` prompt that wraps commands in HiSilicon's XHEAD/XCMD protocol, enabling flash operations on devices that enter `download_process()` after serial boot

```bash
# Interactive download command mode (hi3516av200 enters this automatically)
defib burn -c hi3516av200 -p /dev/ttyUSB0 --power-cycle -t
# defib> nand info
# Device 0: nand0, sector size 128 KiB
# [OK]
# defib> nand erase 0x200000 0x800000
# [OK]
```

The `--power-cycle` flag connects to the RouterOS API, auto-discovers the PoE
port by matching the serial device name against switch interface comments, and
power-cycles the device before recovery. A continuous ACK mechanism ensures the
bootrom is caught even on fast-booting devices where the bootrom window is <100ms.

Tested on real hardware with CRS112-8P-4S:

| Camera | SoC | Serial Port |
|--------|-----|-------------|
| IVGHP203Y-AF | hi3516cv300 | `/dev/uart-IVGHP203Y-AF` |
| IVG85HG50PYA-S | hi3516ev300 | `/dev/uart-IVG85HG50PYA-S` |

## Flash Agent (High-Speed Recovery)

Defib includes a bare-metal flash agent that runs directly on the SoC,
replacing U-Boot in the boot chain. It communicates over a COBS binary
protocol at 921600 baud for high-speed flash operations.

### One-Command Firmware Install

Flash a complete firmware image via UART in a single command:

```bash
defib agent flash -c hi3516ev300 -i firmware.bin -p /dev/ttyUSB0
```

Power-cycle the camera when prompted. The command handles everything:
1. Uploads the bare-metal agent via boot protocol
2. Switches to 921600 baud for high-speed transfer
3. Streams firmware directly to flash (skips 0xFF sectors)
4. Verifies CRC32 of the written data
5. Reboots the device

Typical 8MB OpenIPC firmware on 16MB flash: **~2 minutes** total (upload +
flash + verify + boot). No network required — just a USB-serial adapter.

### Other Agent Commands

```bash
# Upload agent only (for manual operations)
defib agent upload -c hi3516ev300 -p /dev/ttyUSB0

# Dump the entire flash (address and size auto-detected)
defib agent read -p /dev/ttyUSB0 -o flash_dump.bin

# Query device info (flash size, RAM base, JEDEC ID, agent version)
defib agent info -p /dev/ttyUSB0

# Write data back to flash
defib agent write -p /dev/ttyUSB0 -i flash_dump.bin

# Scan flash health (bad sectors, stuck bits)
defib agent scan -p /dev/ttyUSB0
```

Address defaults to flash base (`0x14000000`) and size is auto-detected
from the device. Override with `-a` and `-s` if needed. Use `--no-verify`
to skip the CRC32 check, or `--output json` for automation. See
[agent/README.md](agent/README.md) for protocol details and supported chips.

## Testing with QEMU

Defib can be tested end-to-end against the
[qemu-hisilicon](https://github.com/OpenIPC/qemu-hisilicon) emulator without
physical hardware. When QEMU starts without `-kernel`, it emulates the HiSilicon
boot ROM serial protocol.

```bash
# Terminal 1: start QEMU in fastboot mode
qemu-system-arm -M hi3516ev300 -m 64M -nographic \
    -chardev socket,id=ser0,path=/tmp/qemu-hisi.sock,server=on,wait=off \
    -serial chardev:ser0

# Terminal 2: recover via socket (auto-downloads OpenIPC U-Boot)
defib burn -c hi3516ev300 -p socket:///tmp/qemu-hisi.sock
```

The `socket://` transport prefix connects defib directly to QEMU's chardev Unix
socket. All three protocol phases (DDR init, SPL, U-Boot) transfer with full
CRC-16 validation. After the upload, QEMU starts the CPU and U-Boot output
appears on the same connection.

Supported: all Standard protocol chips (hi3516cv300, hi3516ev200, hi3516ev300,
hi3518ev300, gk7205v200, gk7205v300, etc.). V500 and CV6xx protocol emulation
is not yet available in QEMU.

## License

MIT
