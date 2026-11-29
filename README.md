# D-Link DNS-345 — Debian Bookworm on a 2009 NAS

Run **Debian 12 (Bookworm)** with a modern kernel, SMB2/3, and SSH on a D-Link DNS-345 4-bay NAS.

This guide covers the complete process, including the solution to the undocumented `enaAutoRecovery` mechanism that prevents any boot customization, and a full brick recovery procedure using kwboot.

## Table of Contents

- [Why?](#why)
- [Hardware](#hardware)
- [Prerequisites](#prerequisites)
- [Architecture](#architecture)
- [Key Discoveries](#key-discoveries)
- [Mini-Tutorial: Your First Serial Connection](#mini-tutorial-your-first-serial-connection)
- [Step-by-Step Installation](#step-by-step-installation)
  - [Phase 1: Connect Serial Console](#phase-1-connect-serial-console)
  - [Phase 2: Get Shell Access](#phase-2-get-shell-access)
  - [Phase 3: Backup NAND](#phase-3-backup-nand-critical)
  - [Phase 4: Build Kernel Image](#phase-4-build-kernel-image-host-pc)
  - [Phase 5: Set Up TFTP Server](#phase-5-set-up-tftp-server-host-pc)
  - [Phase 6: Prepare Debian Rootfs](#phase-6-prepare-debian-rootfs)
  - [Phase 7: Flash Kernel to NAND](#phase-7-flash-kernel-to-nand)
  - [Phase 8: First Boot into Debian](#phase-8-first-boot-into-debian)
  - [Phase 9: Post-Installation](#phase-9-post-installation)
  - [Phase 10: Automatic Boot](#phase-10-automatic-boot-patch-u-boot)
  - [Phase 11: RAID 5](#phase-11-raid-5-optional)
  - [Phase 12: Samba SMB2/3](#phase-12-samba-smb23)
  - [Phase 13: Security Hardening](#phase-13-security-hardening)
  - [Phase 14: NFS Server](#phase-14-nfs-server)
  - [Phase 15: Web Dashboard](#phase-15-web-dashboard)
  - [Phase 16: Temperature-Based Fan Control](#phase-16-temperature-based-fan-control)
- [Brick Recovery](#brick-recovery)
- [U-Boot Binary Reference](#u-boot-binary-reference)
- [NAS Health](#nas-health)
- [Troubleshooting](#troubleshooting)
- [Future Work](#future-work)
- [Repository Files](#repository-files)
- [Credits](#credits)

## Why?

The DNS-345 ships with software from 2009:

| Component | Stock Version | Problem |
|-----------|--------------|---------|
| Kernel | 2.6.31 | No security updates since 2012 |
| Samba | 3.5.15 | SMB1 only — blocked by Windows 10+, macOS |
| OpenSSH | 5.0p1 | Deprecated algorithms, modern clients can't connect |
| glibc | 2.8 | Can't run any modern software |

After this guide, you'll have:
- **Kernel 6.5.7** with security updates
- **Samba 4.17** with SMB2/SMB3 (works with all modern clients)
- **NFSv4 server** sharing the same data tree as Samba
- **OpenSSH 9.2** with modern algorithms
- **Debian 12** with `apt` package manager
- **RAID 5** with 4 disks (~2.7TB usable)
- **Web dashboard** (port 8080) showing temps, RAID, SMART, services
- **Automatic fan control** — varies speed based on board temperature instead of running at max
- **Automatic boot** — no manual intervention needed

## Hardware

| Component | Details |
|-----------|---------|
| **NAS** | D-Link DNS-345, 4-bay |
| **SoC** | Marvell Kirkwood 88F6282 (Feroceon 88FR131, ARMv5TE) |
| **CPU** | 1.6 GHz single-core ARM |
| **RAM** | 512 MB DDR3 |
| **NAND** | 128 MB (Hynix, 128KB erase blocks, 2048-byte pages) |
| **SATA** | Marvell 88SX7042 PCI-Express (4 ports) |
| **Ethernet** | 2x Gigabit (Marvell mv643xx) |
| **UART** | JP1, five 2.54 mm plated through-holes (unpopulated, wave-filled with solder), VCC on position 3, 115200 8N1, 3.3V TTL |
| **I2C** | LM75 temperature sensor at 0x48 |

## Prerequisites

**Hardware you need:**
- USB-TTL serial adapter (3.3V, e.g. CH340, CP2102, FT232RL)
- 3 short solid-core wires (≈ 28 AWG) to solder onto the board, plus a soldering iron and thin solder — JP1 has no connector on a stock board
- 3 female-to-female jumper wires, 2.54 mm / 0.1" (the ordinary "Dupont" kind) to reach the adapter
- A computer on the same LAN (Linux, macOS, or Windows with WSL)

**Software you need on the host PC:**
- `picocom` or `minicom` — serial terminal
- `mkimage` (from u-boot-tools) — create kernel images
- `python3` — TFTP server
- `kwboot` (from u-boot-tools) — UART boot recovery (optional, needed only if bricked)

**On NixOS:**
```nix
environment.systemPackages = with pkgs; [ picocom ubootTools python3 ];
networking.firewall.allowedUDPPorts = [ 69 ]; # TFTP
```

**On Debian/Ubuntu:**
```bash
sudo apt install picocom u-boot-tools python3
```

## Architecture

### Boot Flow

```
Power On
  │
  ▼
┌──────────────────────────────────────────────────┐
│ Kirkwood Boot ROM                                │
│  ├── Check NAND block 0 header                   │
│  │   └── Valid? → Load U-Boot from NAND          │
│  └── No valid header? → UART boot mode (kwboot)  │
└──────────────────────────────────────────────────┘
  │
  ▼
┌──────────────────────────────────────────────────┐
│ U-Boot 1.1.4 (Marvell 3.5.9)                    │
│  ├── Read environment from NAND                  │
│  ├── enaAutoRecovery=yes ?                       │
│  │   ├── No  → Normal boot, bootdelay=3          │
│  │   └── Yes → Reset env, bootdelay=0            │
│  │            └── Run HARDCODED recovery bootcmd  │
│  │                                               │
│  │   ┌── STOCK recovery bootcmd ──────────────┐  │
│  │   │ Read D-Link image from mtd3 → bootm    │  │
│  │   │ If fail → read mini firmware from mtd4  │  │
│  │   │ If fail → drop to U-Boot prompt         │  │
│  │   └────────────────────────────────────────┘  │
│  │                                               │
│  │   ┌── PATCHED recovery bootcmd ────────────┐  │
│  │   │ Read Debian kernel from mtd1 → bootm   │  │
│  │   │ Boots Debian automatically ✓            │  │
│  │   └────────────────────────────────────────┘  │
└──────────────────────────────────────────────────┘
  │
  ▼
┌──────────────────────────────────────────────────┐
│ Linux 6.5.7 (Debian Bookworm)                    │
│  └── root=/dev/sda1 (SATA disk 1, partition 1)   │
└──────────────────────────────────────────────────┘
```

### NAND Layout (128 MB)

| Partition | MTD | Offset | Size | Contents |
|-----------|-----|--------|------|----------|
| U-Boot | mtd0 | 0x000000 | 1 MB | Bootloader (**do not touch** until Phase 10) |
| uImage | mtd1 | 0x100000 | 5 MB | Debian kernel (start) |
| ramdisk | mtd2 | 0x600000 | 5 MB | Debian kernel (end, ~1.2 MB used) |
| image | mtd3 | 0xB00000 | 102 MB | D-Link firmware (erased in Phase 7) |
| mini firmware | mtd4 | 0x7100000 | 10 MB | D-Link recovery (erased in Phase 7) |
| config | mtd5 | 0x7B00000 | 5 MB | D-Link config (unused) |

### Disk Layout

```
Disk      Partitions         Purpose
────      ──────────         ───────
sda       sda1 (4 GB)        Debian rootfs (ext3, mounted /)
          sda2 (rest)        RAID 5 member
sdb       sdb1 (full)        RAID 5 member
sdc       sdc1 (full)        RAID 5 member
sdd       sdd1 (full)        RAID 5 member

md0       RAID 5 (2.7 TB)    Data volume (ext4, mounted /srv/data)
```

**Physical bays do not map to device letters in order.** The four SATA ports are
wired to the bays out of sequence, so bay 1 is not `/dev/sda`. One machine
running 6.5.7 reported:

| Physical bay | SATA port | Linux device |
|---|---|---|
| Bay 1 | ata3 | `/dev/sdc` |
| Bay 2 | ata4 | `/dev/sdd` |
| Bay 3 | ata1 | `/dev/sda` |
| Bay 4 | ata2 | `/dev/sdb` |

The bay → port wiring is fixed by the board, but the port → letter step is
kernel probe order and is not a promise. Treat this table as a starting point
for *"which drawer do I pull out"*, never as something to put in a config file.
Confirm with `lsblk -o NAME,SIZE,SERIAL` and match on serial numbers.

If you add the optional USB backup rootfs (below), it appears as a further device — but do not assume which letter.

> **Note:** Device names may change between boots — see [Key Discovery #4](#4-disk-ordering-changes-with-new-kernel). Identify devices with `lsblk`, and **never hardcode `/dev/sdX` in a config file**. Under the 2.6.31 stock kernel the fourth RAID member enumerated as `sde`; under 6.5.7 it is `sdd`. A leftover `/dev/sde` line in `/etc/smartd.conf` is what silently kept SMART monitoring from ever starting on this build.

---

## Key Discoveries

These issues are **not documented anywhere** and were discovered the hard way. Each one can waste hours if you're not aware of it.

### 1. Wrong DTB — PCI-E SATA Not Detected

The DNS-345 uses a **PCI-Express SATA controller** (Marvell 88SX7042), NOT the Kirkwood integrated SATA. The obvious DTB choice `kirkwood-dns325.dtb` has PCI-E **disabled** — no disks are detected.

**Fix:** Use `kirkwood-ts419-6282.dtb` (QNAP TS-419) which has PCI-E enabled. Same 88F6282 SoC, and PCI-E SATA works perfectly.

### 2. Kernel Too Big for NAND Partition

The uImage with DTB is ~6.2 MB. The default `bootcmd` reads only 3 MB from mtd1 (5 MB partition). The kernel CRC check fails.

**Fix:** Read 6 MB spanning both mtd1 and mtd2: `nand read.e 0x800000 0x100000 0x600000`

### 3. enaAutoRecovery Defeats All Boot Customization

This is the biggest obstacle. The D-Link U-Boot has `enaAutoRecovery=yes` which:
- Resets **all** environment variables (your `saveenv` changes are lost)
- Forces `bootdelay=0` (no time to press a key)
- Runs a **hardcoded** recovery boot command from the binary itself (not from the environment)

`saveenv`, `fw_setenv`, patching the compiled-in default environment — **none of these work**. The recovery bootcmd is hardcoded in the U-Boot binary at offset `0x4FAAD`.

**Fix:** Patch the binary. The included `scripts/patch_uboot.py` replaces the hardcoded recovery bootcmd with one that boots Debian. See [Phase 10](#phase-10-automatic-boot-patch-u-boot).

### 4. Disk Ordering Changes with New Kernel

The old kernel (2.6.31) and the new kernel (6.5.7) detect disks in a different order. The disk that was `sda` under the old kernel might be `sdc` under the new one.

**Fix:** Use UUIDs in fstab and bootargs, or identify disks by size/serial with `lsblk`.

### 5. No Serial Download in U-Boot

This U-Boot has **no** `loady`, `loadb`, or `loadx` commands. You cannot transfer files over the serial console. The only way to transfer files to U-Boot is **TFTP over Ethernet**.

---

## Mini-Tutorial: Your First Serial Connection

**For readers with no electronics background.** This gets you from "a NAS and a screwdriver" to "text from the NAS appearing on my screen" in about twenty minutes. Nothing is soldered, nothing is irreversible, and every step tells you what you should see before moving on. Once you reach the end, the rest of this guide starts at [Phase 2](#phase-2-get-shell-access).

> *What are we doing?* Before any operating system runs, the NAS's boot loader talks over a tiny 3-wire serial port on the main board. Plug a cheap USB adapter onto it and your PC becomes the NAS's keyboard and screen. That is the only way to install anything on this machine.

### Step 1 — Gather the parts (≈ 5 €, plus a soldering iron if you have none)

| Part | What to search for | Notes |
|---|---|---|
| USB-to-TTL serial adapter | *"CH340 USB TTL 3.3V"* or *"CP2102 USB TTL"* | **Must be 3.3 V.** If it has a jumper or switch for 3.3 V / 5 V, set it to 3.3 V now and never touch it again. |
| Soldering iron + thin solder | *"soldering iron kit"*, *"0.6mm solder"* | Any cheap temperature-controlled iron is fine. JP1 is **unpopulated on a stock board** — five plated holes, filled with solder at the factory — so something has to be soldered in. Step 5 walks through it. |
| 3 short solid-core wires | *"28 AWG solid core wire"* | 10 cm each. Solid core, not stranded: it goes into a molten hole and stays put. |
| *Optional:* desoldering braid or a solder sucker | *"desoldering wick 2mm"* | Only if you want to clear the holes and fit a proper header instead of wires — see the alternative at the end of Step 5. |
| 3 female-to-female jumper wires | *"Dupont jumper wires female female"* | 2.54 mm / 0.1" — the ordinary kind. To go from your soldered wires (or a header, see Step 5) to the adapter. |
| Small Phillips screwdriver | — | For the six case screws. |

Do **not** buy anything labelled RS-232, DB9, or "serial cable" for PCs — that is a different, higher-voltage standard and will destroy the port.

### Step 2 — Prepare the PC

Install a serial terminal program (see [Prerequisites](#prerequisites) for the exact command on your system; on Debian/Ubuntu it is `sudo apt install picocom`).

Plug the USB adapter into the PC **with nothing wired to it yet**, then:

```bash
ls /dev/ttyUSB*
```

✅ **You should see** `/dev/ttyUSB0` (the number may differ — note it, you will type it in Step 7). If nothing appears, try another USB port or cable.

On Linux your user needs permission to use it. Do this once, then log out and back in:

```bash
sudo usermod -aG dialout "$USER"
```

### Step 3 — Open the case

**Unplug the NAS power cable.** Six screws hold the back panel; they are circled below. Two of them hide behind the HD1 and HD4 drive-tray latches, so slide those two trays out first. There are no screws under stickers or rubber feet.

<img src="images/back.jpg" alt="Back panel of the DNS-345 with the six screws circled" width="420">

*(Photographed with the unit on its top, so the printed labels read upside down. The screw positions are what matter.)*

✅ **You should see** the green main board once the panel comes away. You do **not** need to remove the board.

### Step 4 — Find the serial connector

Look just below the large Marvell chip, next to a small cylindrical capacitor, for the label **JP1**. On a stock board the connector is **not fitted** — the footprint is there, five plated through-holes in a row, and the factory wave-soldering has filled four of them with solder. (The white connector in our photos is one we soldered in ourselves; yours will look like a row of filled holes until Step 5.) The second position has no hole at all: it is a key, so a plug can never go on backwards.

<img src="images/d-link_dns-345_hardware_centre_top.jpg" alt="DNS-345 main board seen from above, serial connector circled" width="620">

<img src="images/dns_345_pcb_full.jpg" alt="DNS-345 main board in its cage, serial connector circled in red" width="620">

<img src="images/pcb_in_case.jpg" alt="Serial cable plugged into the connector, board still in the case" width="620">

If you ever doubt which end is which, the underside settles it. The copper ring around hole 1 is **square** — that is how board makers mark pin 1 — then a gap where position 2 would be, then three round ones:

<img src="images/d-link_dns-345_hardware_centre_bottom.jpg" alt="Underside of the board: square ring, gap, three round holes" width="620">

*Top and bottom board views: Hardware Centre review, annotation added. Full-board-in-cage photo: Le Comptoir du Hardware. The cable photo and the back panel are ours.*

✅ **You should see** one lone hole on one side of the empty slot (position 1) and three holes together on the other (positions 3, 4, 5).

### Step 5 — Solder three wires onto JP1

These are **plated through-holes**, not surface pads: real holes with copper plating down the barrel, meant to take a connector. The board went over a solder wave at the factory, so the barrels came out full. You have two ways in.

You need positions **1, 4 and 5** only. Leave position 3 (3.3 V) alone.

**Route A — push a wire into each hole (simplest).**

1. Strip 3 mm from the end of each wire and *tin* it: touch the iron and a little solder to the bare copper so it turns silver.
2. Flip the board to find the **square ring** — that is position 1. Count from it: 1, gap, 3, 4, 5.
3. Hold the iron against hole 1 until the solder in it goes shiny and liquid (a second or two). Push the tinned wire in, hold it still, lift the iron away and keep holding for another second. The joint sets hard as it dulls.
4. Same for 4 and 5.
5. **Check for bridges.** 3, 4 and 5 sit 2.54 mm apart; a stray blob joining 3 to 4 would put 3.3 V onto your ground. Zoom in with your phone camera: each one must be its own island.
6. Tape the wires down to the board a couple of centimetres along (electrical or Kapton tape). A tug should pull on the tape, never on the joint — plating on boards this old tears out.

**Route B — clear the holes and fit a header (what our photos show).**

Lay desoldering braid over a hole, press the iron on top, and the braid wicks the solder out; a solder sucker does the same job. Once the five holes are open, push in a 5-pin 2.54 mm header strip — pull pin 2 out of its plastic with pliers first, to keep the key — and solder it from the underside. Ordinary Dupont jumpers then push straight on, and you can unplug the adapter without touching the board again.

More steps, and clearing a wave-filled barrel takes a bit of patience, but the result is mechanically solid and reusable. Worth it if you expect to come back to the console.

✅ **You should see** either three wires standing in three separate joints, or a clean header — and in both cases nothing on position 3 and nothing bridging it to position 4.

### Step 6 — Connect the wires to the adapter

```
JP1 on DNS-345 PCB — 5 positions, 2.54 mm, pin 2 removed
┌───────────────┐
│ ■  ✕  ●  ●  ● │
│ 1  2  3  4  5 │
└───────────────┘

Pos 1: serial data (TX or RX — see below)
Pos 2: (no pin — polarizing key, nothing to connect)
Pos 3: VCC 3.3V — DO NOT CONNECT
Pos 4: GND
Pos 5: serial data (TX or RX — see below)
```

How this was read off the board: positions 1 and 5 each go through a small series resistor — the signature of a data line; position 3 has a wide trace and a decoupling capacitor right beside it — the signature of a power rail. Which of 1 and 5 is TX and which is RX has not been measured, so the wiring below is ordered so that **it does not matter**: you never drive a signal into a pin until you know what it is.

> ⚠️ **Position 3 is a 3.3 V power output. Leave it alone.** It is the *first of the three grouped pins*, the one nearest the empty slot, with the small capacitor beside it. Connecting it to the adapter can damage both devices.

**Wire in this order:**

| # | NAS position | → | Adapter pin | Why this order |
|---|---|---|---|---|
| 1 | 4 (GND) | → | **GND** | Common ground first, always. |
| 2 | 1 | → | **RX** | Listening is harmless whatever the pin is. Do Steps 7–8: if text appears, position 1 is the NAS's TX. If nothing appears, move this wire to position 5 and try again — now 5 is TX. |
| 3 | the other data pin (5 or 1) | → | **TX** | Only now, once you know which pin was TX, connect the adapter's TX to the remaining data pin — that is the NAS's RX. Typing in the terminal now works. |

Yes, the NAS's TX goes to the adapter's RX and vice versa — each side *transmits* into the other's *receive*. Doing it in this order means the only wrong move possible is "no text yet", never a damaged part.

### Step 7 — Open the terminal *before* powering on

The interesting text appears in the first two seconds after power-up, so start listening first:

```bash
picocom -b 115200 /dev/ttyUSB0      # use the device name from Step 2
```

✅ **You should see** `Terminal ready`. (To quit picocom later: press `Ctrl+A`, then `Ctrl+X`.)

### Step 8 — Power on and watch

Plug the NAS power cable back in and press the power button.

✅ **You should see**, within a couple of seconds, text like:

```
U-Boot 1.1.4 (Jun 26 2012 - 18:13:14) Marvell version: 3.5.9
...
Hit any key to stop autoboot:  0
```

That is the NAS talking to you. **You have a working serial console.** Continue with [Phase 2](#phase-2-get-shell-access) — from here on, the guide assumes exactly this setup.

### If it does not work

| Symptom | Cause | Fix |
|---|---|---|
| Nothing at all, ever | TX and RX swapped | Power off, swap the two wires, try again. Harmless. |
| Random symbols / `���` | Wrong speed | Make sure you passed `-b 115200`. |
| `Permission denied` on `/dev/ttyUSB0` | Not in the `dialout` group | Step 2's `usermod`, then log out and back in — or prefix with `sudo` for now. |
| `/dev/ttyUSB0` missing | Adapter not detected | Different USB port/cable; some adapters need a driver on macOS/Windows. |
| Text, but you can't type | Adapter TX not on the NAS's RX yet | Finish wiring step 3: adapter TX to whichever data pin (1 or 5) did *not* give you text. |
| Autoboot counts down from 0 and you can't interrupt | Normal on stock firmware (`enaAutoRecovery`) | Nothing wrong. [Phase 7](#phase-7-flash-kernel-to-nand) explains how to get a prompt anyway. |

---

## Step-by-Step Installation

### Phase 1: Connect Serial Console

The serial console is **required** for U-Boot interaction — everything from here on assumes it is working.

**Never done this? Follow the [mini-tutorial](#mini-tutorial-your-first-serial-connection) first.** It covers the shopping list, opening the case, the photos, the pinout and what you should see — with no electronics background assumed.

For reference: JP1 is a five-position 2.54 mm footprint of plated through-holes, unpopulated and wave-filled on a stock board (square ring = position 1 on the underside; position 2 has no hole). Position 4 is GND, positions 1 and 5 are the data lines, **position 3 is 3.3 V and must stay unconnected**. Soldering in [Step 5](#step-5--solder-three-wires-onto-jp1), safe wiring order in [Step 6](#step-6--connect-the-wires-to-the-adapter).

```bash
picocom -b 115200 /dev/ttyUSB0
# Exit picocom: Ctrl+A then Ctrl+X
```

> **Tip:** No output → swap TX and RX (harmless). Garbage characters → check the baud rate is 115200.

### Phase 2: Get Shell Access

You need shell access to the stock D-Link firmware for NAND backup and rootfs preparation.

**Option A: SSH (if already enabled)**

The stock firmware may have SSH/Telnet available. Try:
```bash
ssh root@<nas-ip>
# or
telnet <nas-ip>
```

**Option B: CVE-2024-3273 (command injection)**

The DNS-345 firmware is vulnerable to [CVE-2024-3273](https://nvd.nist.gov/vuln/detail/CVE-2024-3273), which allows unauthenticated command injection via the web management interface. This can be used to start an SSH server or obtain a reverse shell.

**Option C: Serial console**

If the NAS boots to the stock firmware, you'll see a login prompt on the serial console. The default credentials may be `root` with no password, or the admin password set in the web interface.

### Phase 3: Backup NAND (Critical!)

**Back up every NAND partition before making any changes.** This is your only way to restore the original firmware if something goes wrong.

From the stock firmware shell:
```bash
# Create backup directory on a SATA disk
mkdir -p /mnt/HD/HD_b2/nand_backup

# Dump all NAND partitions
nanddump -f /mnt/HD/HD_b2/nand_backup/mtd0_uboot.bin /dev/mtd0
nanddump -f /mnt/HD/HD_b2/nand_backup/mtd1_kernel.bin /dev/mtd1
nanddump -f /mnt/HD/HD_b2/nand_backup/mtd2_ramdisk.bin /dev/mtd2
nanddump -f /mnt/HD/HD_b2/nand_backup/mtd3_image.bin /dev/mtd3
nanddump -f /mnt/HD/HD_b2/nand_backup/mtd4_mini.bin /dev/mtd4
nanddump -f /mnt/HD/HD_b2/nand_backup/mtd5_config.bin /dev/mtd5

# Verify sizes
ls -la /mnt/HD/HD_b2/nand_backup/
# mtd0 should be ~1MB, mtd1 ~5MB, mtd2 ~5MB, etc.
```

**Copy the mtd0 dump to your host PC** — you'll need it later to build the patched U-Boot:
```bash
scp root@<nas-ip>:/mnt/HD/HD_b2/nand_backup/mtd0_uboot.bin .
```

##### If your dump is not exactly 1048576 bytes

`nanddump` on the stock 2009 firmware interleaves the **OOB** (out-of-band) area into the file: 64 spare bytes after every 2048-byte page. A 1 MiB partition then comes out at **1081344 bytes**, and `patch_uboot.py` refuses it:

```
ERROR: Expected 1048576 bytes (1MB mtd0 dump), got 1081344
```

The dump is fine — it just has metadata mixed in. Re-dump without it if your `nanddump` supports the flag:

```bash
nanddump --omitoob -f mtd0_uboot.bin /dev/mtd0
```

Otherwise strip it on the host PC, keeping the raw dump untouched as your recovery copy:

```bash
python3 - <<'EOF'
PAGE, OOB = 2048, 64
data = open('mtd0_uboot.bin', 'rb').read()
out = b''.join(data[i:i+PAGE] for i in range(0, len(data), PAGE + OOB))
open('mtd0_uboot_data.bin', 'wb').write(out[:1048576])
EOF
ls -l mtd0_uboot_data.bin      # must be exactly 1048576
```

Patch `mtd0_uboot_data.bin`. **Keep the original raw dump** — it is the only thing that can restore the factory bootloader, OOB and all.

> If `nanddump` is not available on the stock firmware, you can install it from the Debian rootfs later, or use `dd if=/dev/mtd0ro of=mtd0.bin` as a fallback (less reliable — doesn't handle bad blocks).

### Phase 4: Build Kernel Image (Host PC)

Download the [Doozan Debian Kirkwood rootfs](https://forum.doozan.com/read.php?2,12096) (~250 MB):

```bash
wget "https://www.dropbox.com/scl/fi/t2zv6g1sydq019urfnsd6/Debian-5.6.7-kirkwood-tld-1-rootfs-bodhi.tar.bz2"
```

Extract to get the kernel and DTB:
```bash
mkdir -p /tmp/debian-rootfs && cd /tmp/debian-rootfs
tar xjf ~/Debian-5.6.7-kirkwood-tld-1-rootfs-bodhi.tar.bz2
```

Build the uImage with the **correct** DTB (TS-419, NOT DNS-325):
```bash
# Concatenate kernel + DTB (required for CONFIG_ARM_APPENDED_DTB)
cat boot/zImage-6.5.7-kirkwood-tld-1 \
    boot/dts/kirkwood-ts419-6282.dtb > /tmp/zImage-dtb

# Wrap as U-Boot uImage
mkimage -A arm -O linux -T kernel -C none \
    -a 0x00008000 -e 0x00008000 \
    -n 'Linux-6.5.7-kirkwood' \
    -d /tmp/zImage-dtb /tmp/uImage-ts419

# Verify size (should be ~6.2 MB, must be < 6 MB for mtd1+mtd2 read)
ls -la /tmp/uImage-ts419
```

> **Why kirkwood-ts419-6282.dtb?** See [Key Discovery #1](#1-wrong-dtb--pci-e-sata-not-detected). The DNS-325 DTB has PCI-E disabled, so no SATA disks are detected. The TS-419 DTB has the same SoC with PCI-E enabled.

### Phase 5: Set Up TFTP Server (Host PC)

U-Boot only supports TFTP for file transfers. A minimal Python TFTP server is included:

```bash
# Create TFTP root and copy kernel
mkdir -p /tmp/tftp
cp /tmp/uImage-ts419 /tmp/tftp/

# Start TFTP server (port 69 requires root)
sudo python3 tftp/tftp_server.py
```

> **Firewall:** Port 69 UDP must be open. On NixOS: `networking.firewall.allowedUDPPorts = [ 69 ];`

### Phase 6: Prepare Debian Rootfs

**Option A: From stock firmware SSH** (recommended)

Partition the first SATA disk:
```bash
fdisk /dev/sda
# o       → new MBR partition table
# n p 1   → +4G (rootfs)
# n p 2   → default (rest of disk, RAID member later)
# w       → write and exit
```

Format and extract:
```bash
mkfs.ext3 -L rootfs /dev/sda1
mkdir -p /mnt/debian
mount /dev/sda1 /mnt/debian
cd /mnt/debian

# Extract Debian rootfs (copy tarball to NAS first via SCP)
tar xjf /path/to/Debian-5.6.7-kirkwood-tld-1-rootfs-bodhi.tar.bz2
```

Configure the system:
```bash
# fstab
cat > etc/fstab << 'EOF'
/dev/sda1    /          ext3   defaults,noatime   0  1
tmpfs        /tmp       tmpfs  defaults           0  0
EOF

# Network (DHCP)
cat > etc/network/interfaces << 'EOF'
auto lo
iface lo inet loopback

auto eth0
iface eth0 inet dhcp
EOF

# Hostname
echo "dns345" > etc/hostname
echo "127.0.0.1 localhost dns345" > etc/hosts

# DNS
echo "nameserver 8.8.8.8" > etc/resolv.conf

# Enable SSH root login
sed -i 's/^#PermitRootLogin.*/PermitRootLogin yes/' etc/ssh/sshd_config

# Set root password
chroot /mnt/debian passwd root

# Unmount
cd / && umount /mnt/debian
```

**Option B: From U-Boot + TFTP** (if no stock firmware access)

You can prepare the rootfs from a running Debian system after first boot. Boot Debian first (Phase 8), then come back to configure.

### Phase 7: Flash Kernel to NAND

You need a U-Boot prompt for this. There are two ways to get one:

**Method 1: Interrupt autoboot** (only works if bootdelay > 0)

Power on the NAS and press any key within 3 seconds when you see:
```
Hit any key to stop autoboot:  3
```

**Method 2: Erase recovery images** (if bootdelay = 0 due to enaAutoRecovery)

From the stock firmware shell, erase the D-Link recovery images so the recovery bootcmd fails and U-Boot drops to a prompt:
```bash
flash_erase /dev/mtd3 0 0    # erase D-Link firmware image
flash_erase /dev/mtd4 0 0    # erase mini firmware
reboot
```
After reboot, U-Boot's recovery bootcmd will try to load images from the erased partitions, fail, and drop to a `Marvell>>` prompt.

**Method 3: kwboot** (if NAS is bricked — see [Brick Recovery](#brick-recovery))

Once you have the `Marvell>>` prompt, flash the kernel:

```
# Configure network
setenv ipaddr <NAS_IP>        # NAS IP (pick any free IP)
setenv serverip <HOST_IP>      # Your host PC IP (running TFTP)

# Download kernel via TFTP
tftpboot 0x800000 uImage-ts419
# You should see: "Bytes transferred = 6235502 ..."

# Erase NAND regions for kernel (mtd1 + mtd2 = 10 MB)
nand erase 0x100000 0x700000

# Write kernel to NAND
# Round size up to NAND page boundary (2048 bytes)
nand write 0x800000 0x100000 0x5f2800
# Adjust 0x5f2800 to your actual kernel size, rounded up
```

> **Important:** The write size must be rounded up to the nearest 2048-byte boundary. If your kernel is 6,235,502 bytes, round up: `python3 -c "print(hex((6235502 + 2047) & ~2047))"` → `0x5F2800`.

### Phase 8: First Boot into Debian

From the U-Boot prompt, boot manually:

```
setenv bootargs 'root=/dev/sda1 rootdelay=10 console=ttyS0,115200'
nand read.e 0x800000 0x100000 0x600000
bootm 0x800000
```

You should see:
```
## Booting image at 00800000 ...
   Image Name:   Linux-6.5.7-kirkwood
   Image Type:   ARM Linux Kernel Image (uncompressed)
   Data Size:    6235438 Bytes =  5.9 MB
   Load Address: 00008000
   Entry Point:  00008000
   Verifying Checksum ... OK
OK

Starting kernel ...
[    0.000000] Booting Linux on physical CPU 0x0
...
Debian GNU/Linux 12 dns345 ttyS0

dns345 login:
```

Log in with the root password you set in Phase 6.

> **Tip:** If you see `Verifying Checksum ... Bad Data CRC`, the kernel wasn't fully read. Make sure you're reading 6 MB (`0x600000`), not 3 MB.

> **Tip:** If the kernel boots but can't find root: check that `rootdelay=10` is set (SATA disks need time to spin up) and that the root device is correct (`/dev/sda1`). Run `lsblk` from the stock firmware to verify disk names.

### Phase 9: Post-Installation

After first boot into Debian:

```bash
# Generate SSH host keys (required for SSH to work)
ssh-keygen -A
update-rc.d ssh defaults
/etc/init.d/ssh start

# Set the date (no RTC battery, clock starts at epoch 0)
ntpdate pool.ntp.org
# Or manually: date -s "2026-03-16 12:00:00"

# Remember the time across reboots. Without this every boot restarts at
# 1970 until NTP answers, which makes `last`, wtmp and log timestamps
# useless for working out when something happened.
apt install -y fake-hwclock

# Update package lists
apt update

# Install essential packages
apt install -y samba mdadm ntpdate i2c-tools hdparm

# Make NTP run at boot
update-rc.d ntp defaults
```

Test SSH from your host PC:
```bash
ssh root@<nas-ip>
```

### Phase 10: Automatic Boot (Patch U-Boot)

At this point, Debian works but you need to type three commands in U-Boot every time the NAS reboots. This phase makes it boot automatically.

#### Understanding the Problem

The `enaAutoRecovery` feature in this U-Boot:
1. Resets the environment on every boot (your `saveenv` is overwritten)
2. Sets `bootdelay=0` (no time to interrupt)
3. Runs a **hardcoded** boot command from the binary at offset `0x4FAAD`

The hardcoded command reads the D-Link firmware from mtd3 and tries to boot it. Since we erased mtd3, it fails and drops to a prompt — but this means manual boot every time.

#### The Solution

Patch the hardcoded recovery bootcmd in the U-Boot binary to boot Debian instead.

**On your host PC:**

```bash
cd /path/to/nas_dns-345

# Create patched U-Boot (requires the mtd0 dump from Phase 3)
python3 scripts/patch_uboot.py mtd0_uboot.bin uboot_debian.bin
```

This replaces the recovery bootcmd:
```
BEFORE: nand read.e 0xa00000 0xb00000 0x600000;nand read.e 0xf00000 0x600000 0x100000;bootm 0xa00000 0xf00000
AFTER:  nand read.e 0x800000 0x100000 0x600000;setenv bootargs root=/dev/sda1 rootdelay=10;bootm 0x800000
```

Custom root device (e.g., USB drive):
```bash
python3 scripts/patch_uboot.py mtd0_uboot.bin uboot_debian.bin \
    --bootcmd "nand read.e 0x800000 0x100000 0x600000;setenv bootargs root=/dev/sdb1 rootdelay=10;bootm 0x800000"
```

#### Flash the Patched U-Boot

Copy the patched binary to the TFTP directory:
```bash
cp uboot_debian.bin /tmp/tftp/
```

First, get the checksum of the image **on the host PC** — you will compare against it twice:

```bash
python3 -c "import zlib,sys; print('%08x' % zlib.crc32(open(sys.argv[1],'rb').read()))" uboot_debian.bin
```

From the U-Boot prompt on the NAS:
```
setenv ipaddr <NAS_IP>
setenv serverip <HOST_IP>
tftpboot 0x2000000 uboot_debian.bin

# Check 1 — did TFTP deliver the file intact?
crc32 0x2000000 0x100000
# Must equal the value from the PC. If not: re-run tftpboot. Nothing has
# been erased yet, so a mismatch here costs you nothing.

# ⚠️  THIS ERASES THE BOOTLOADER — if power is lost here, the NAS is bricked
# Make sure you have the mtd0 backup and kwboot ready (see Brick Recovery)
nand erase 0x0 0x100000
nand write 0x2000000 0x0 0x100000

# Check 2 — read it back out of NAND and checksum what is actually stored
nand read 0x3000000 0x0 0x100000
crc32 0x3000000 0x100000
# Must equal the same value again.

# ONLY if both checks matched:
reset
```

> **Do not skip check 2, and do not `reset` on a mismatch.** While you are still
> at this prompt, U-Boot is running from RAM and a bad write is repairable —
> just `nand erase` and `nand write` again. The moment you reset with a corrupt
> image in NAND, the only way back is [kwboot over serial](#brick-recovery),
> which is a 7-minute transfer and needs the case open again.

#### Verify Automatic Boot

After `reset`, you should see (no keypress needed):

```
U-Boot 1.1.4 (Jun 26 2012 - 18:13:14) Marvell version: 3.5.9
...
*** Warning - bad CRC or NAND, using default environment
...
Hit any key to stop autoboot:  0

NAND read: device 0 offset 0x100000, size 0x600000
 6291456 bytes read: OK
## Booting image at 00800000 ...
   Image Name:   Linux-6.5.7-kirkwood
   Verifying Checksum ... OK
OK

Starting kernel ...
```

Then do the test that actually matters: **pull the power cable, wait five seconds, plug it back in and press the power button.**

`reset` restarts U-Boot but leaves the SoC powered; a genuine cold start is the
only way to exercise the boot ROM path and `enaAutoRecovery` from scratch. A
patch that survives `reset` but not a cold boot would look fine here and fail the
first time the power flickers.

The NAS now boots Debian automatically on every power cycle.

### Phase 11: RAID 5 (Optional)

Create a RAID 5 array across all 4 SATA disks:

```bash
# Partition disks 2-4 (full size, single partition each)
for disk in sdb sdc sde; do
    echo -e "o\nn\np\n1\n\n\nw" | fdisk /dev/$disk
done
# sda2 already exists from Phase 6

# Create RAID 5 (4 members — sync takes ~7 hours on ARM)
mdadm --create /dev/md0 --level=5 --raid-devices=4 \
    /dev/sda2 /dev/sdb1 /dev/sdc1 /dev/sde1

# Format (safe to do while RAID syncs)
mkfs.ext4 -L data /dev/md0

# Mount
mkdir -p /srv/data
mount /dev/md0 /srv/data

# Save RAID config and add to fstab
mdadm --detail --scan >> /etc/mdadm/mdadm.conf
echo '/dev/md0  /srv/data  ext4  defaults,noatime  0  2' >> /etc/fstab

# Check sync progress
cat /proc/mdstat
# [=====>...............]  recovery = 25.0% ...
```

#### Disk Failure Recovery

```bash
# Check RAID status (UUUU = all healthy, _UUU = one failed)
cat /proc/mdstat

# Replace a failed disk:
mdadm --remove /dev/md0 /dev/sdX1      # remove failed member
# Physically replace the disk
fdisk /dev/sdX                           # partition new disk
mdadm --add /dev/md0 /dev/sdX1          # add to array
# RAID rebuilds automatically

# If sda (rootfs disk) dies:
# 1. Prepare a USB backup rootfs (see below)
# 2. Change U-Boot bootargs: root=/dev/sdd1 (USB device)
```

#### Continuous SMART Monitoring

`smartctl` reports health on demand, but nothing watches the disks between your visits. `smartd` does — and on this build it needs one fix before it will even start.

```bash
apt install -y smartmontools
scp scripts/smartd.conf root@<nas-ip>:/etc/smartd.conf
ssh root@<nas-ip> "sed -i 's/^#*start_smartd=.*/start_smartd=yes/' /etc/default/smartmontools \
    && update-rc.d smartmontools defaults && /etc/init.d/smartmontools start"
```

Two traps, both of which cost silent monitoring:

- **The service is `smartmontools`, not `smartd`.** Debian names the init script after the package. `service smartd start` fails with no useful message.
- **The shipped config lists devices by name.** It monitored `/dev/sde`, which stopped existing when the kernel changed enumeration. `smartd` refuses to start when a listed device is missing — so it had never run. `scripts/smartd.conf` uses `DEVICESCAN` instead, which adapts to whatever letters the kernel hands out.

There is no MTA on this machine, so `-m root` would mail into the void; alerts go to syslog. Check it started with `pgrep -l smartd`.

#### USB Backup Rootfs

```bash
# Prepare a USB flash drive as cold standby rootfs
mkfs.ext3 -L rootfs-backup /dev/sdd1
mkdir -p /mnt/usb && mount /dev/sdd1 /mnt/usb
rsync -aAXv --exclude={'/proc','/sys','/dev','/tmp','/run','/mnt','/srv'} / /mnt/usb/
mkdir -p /mnt/usb/{proc,sys,dev,tmp,run,mnt,srv}
umount /mnt/usb
```

### Phase 12: Samba SMB2/3

```bash
apt install -y samba

cat > /etc/samba/smb.conf << 'EOF'
[global]
   workgroup = WORKGROUP
   server string = DNS-345
   server role = standalone server
   log file = /var/log/samba/log.%m
   max log size = 50
   min protocol = SMB2
   map to guest = bad user

[data]
   path = /srv/data
   browseable = yes
   read only = no
   guest ok = yes
   force user = nasdata
   # Rootfs archives (backup-rootfs.sh), root 0700: hidden from SMB, otherwise a
   # guest could rename the directory (/srv/data belongs to nasdata).
   veto files = /.nas-rootfs/
   create mask = 0664
   directory mask = 0775
EOF

/etc/init.d/smbd restart
```

Access from any machine: `smb://<NAS_IP>/data` (or `\\<NAS_IP>\data` on Windows)

### Phase 13: Security Hardening

The default Debian install has several security issues. A hardening script is included:

```bash
scp scripts/harden.sh root@<nas-ip>:/tmp/
ssh root@<nas-ip> "sh /tmp/harden.sh"
```

Or run it directly:
```bash
ssh root@<nas-ip> "sh -s" < scripts/harden.sh
```

#### What It Does

| Measure | Before | After |
|---------|--------|-------|
| **NFS RPC ports** | Dynamic (mountd/statd/lockd) | Pinned (32767/32765/32768) so firewall can allow only what's needed |
| **SSH root login** | Password accepted | Key-only (`prohibit-password`) |
| **SSH password auth** | Enabled (brute-force risk) | Disabled |
| **Samba file access** | Runs as `root` | Runs as dedicated `nasdata` user |
| **Firewall** | None (all ports open) | SSH/SMB/dashboard/NTP/ping always, NFS LAN-only — rest dropped |
| **IPv6** | Enabled on all services | Disabled |

> **Important:** Before running this script, make sure your SSH key is in `/root/.ssh/authorized_keys` on the NAS — password login will be disabled!

#### Firewall Rules

```
ACCEPT  established/related connections
ACCEPT  loopback (lo)
ACCEPT  TCP 22                       (SSH)
ACCEPT  TCP 445                      (SMB)
ACCEPT  TCP 139                      (NetBIOS/SMB)
ACCEPT  TCP 8080                     (dashboard)
ACCEPT  UDP 123                      (NTP)
ACCEPT  TCP/UDP 111,2049,32765,
        32767,32768  src=LAN/24      (NFS — LAN only)
ACCEPT  ICMP                         (ping)
DROP    everything else
```

#### NFS Export

`/etc/exports` (single line):

```
/srv/data 192.168.1.0/24(rw,sync,no_subtree_check,all_squash,anonuid=999,anongid=998)
```

`all_squash` maps every NFS client UID/GID to the `nasdata` user (uid 999, gid 998 — same identity Samba uses via `force user`), so file ownership stays consistent across SMB and NFS regardless of the client's local UID.

Rules are persisted in `/etc/iptables/rules.v4` and restored at boot via `/etc/network/if-pre-up.d/iptables`.

---

### Phase 14: NFS Server

Samba is fine for clients that need SMB, but NFS is faster and gives consistent POSIX semantics for Linux/macOS clients. The same `/srv/data` tree is exported.

```bash
apt install -y nfs-kernel-server
```

The hardening script (Phase 13) already pinned the RPC ports and opened them in the firewall. The export itself:

```bash
echo "/srv/data 192.168.1.0/24(rw,sync,no_subtree_check,all_squash,anonuid=999,anongid=998)" > /etc/exports
exportfs -ra
service nfs-kernel-server restart
```

The boot-time service order (sysvinit, `rcS.d`) chains `rpcbind` → `nfs-common` → `nfs-kernel-server` automatically.

#### Mount from a Client

```bash
sudo mkdir -p /mnt/nas
sudo mount -t nfs <nas-ip>:/srv/data /mnt/nas
```

Persistent via `/etc/fstab` (autofs-style, mounts on first access):

```
<nas-ip>:/srv/data  /mnt/nas  nfs  defaults,noauto,x-systemd.automount  0  0
```

---

### Phase 15: Web Dashboard

A small status page served on port 8080, no dependencies beyond Python 3 stdlib. Shows uptime, board/SoC temperatures, fan RPM, load/RAM, RAID state, per-disk SMART (health, temp, age, reallocated sectors), filesystem usage, and a service rundown. Auto-refreshes every 30 seconds.

```bash
# Install
scp scripts/webui.py root@<nas-ip>:/usr/local/bin/nas-dashboard.py
ssh root@<nas-ip> "chmod +x /usr/local/bin/nas-dashboard.py"

# SysV init wrapper (see repo for the full init script)
scp scripts/dashboard.init root@<nas-ip>:/etc/init.d/nas-dashboard
ssh root@<nas-ip> "chmod +x /etc/init.d/nas-dashboard && update-rc.d nas-dashboard defaults && service nas-dashboard start"
```

Open `http://<nas-ip>:8080` in a browser.

RAID, SMART and the last rootfs backup come from the health collector's state file, not from `smartctl` at each render — see [NAS Health](#nas-health). Without that state (collector not installed yet), the page shows `UNKNOWN` and `?` for them. The Storage card still reads `df` live; only the `disks` key of `/api/status` comes from the state file.

---

### Phase 16: Temperature-Based Fan Control

The DNS-345 fan is driven by a `gpio-fan` with three discrete speeds: 0 / 3000 / 6000 RPM. Out of the box `rc.local` pins it to 6000 RPM (max, loud) because nothing wires the LM75 board sensor to the kernel thermal framework.

The included daemon polls every 15 s. Defaults are `T_LOW=38 T_HIGH=46 HYST=3`:

| Sensor | Threshold | Action |
|--------|-----------|--------|
| LM75 (board) | ≥ `T_HIGH` (46 °C) | HIGH (6000 RPM) |
| LM75 | ≥ `T_LOW` (38 °C) | LOW (3000 RPM) |
| LM75 | < `T_LOW` | OFF |
| kirkwood_thermal (SoC) | ≥ 65 °C | force at least LOW |
| kirkwood_thermal (SoC) | ≥ 75 °C | force HIGH |

The SoC sits at 55–60 °C even at idle on Kirkwood — using it as the primary signal would keep the fan stuck at HIGH forever, so the LM75 (which actually reflects what the disks see) drives normal decisions and the SoC is a loose safety override.

#### Hysteresis: dead bands, not bare thresholds

`HYST` attaches a **dead band to the current state**: once a step has been taken, you don't leave it until the temperature falls `HYST` degrees *below the threshold that triggered it*. From HIGH, the fan stays HIGH down to `T_HIGH - HYST` (43 °C); from LOW, it stays LOW down to `T_LOW - HYST` (35 °C).

This matters more than it looks. An earlier version compared against the wrong bound and produced a **non-monotonic** table — from HIGH it returned max speed at 42 °C but low speed at 44 °C. A board resting near a threshold then oscillated every poll: over 9900 transitions were logged, peaking at 580 in a single day. `test/unit_fan_control.sh` now pins the whole truth table plus two properties — monotonicity, and the impossibility of two states pointing at each other.

Note the consequence of correct hysteresis: if your board genuinely sits at `T_HIGH`, the fan will genuinely stay at HIGH. That is not a bug — it means the threshold is too low for your ambient. Compare against disk temperatures (`smartctl -A`) before deciding; the ST1000DM003 wants to stay under ~45 °C and is usually far cooler than the board sensor.

```bash
# Deploy
scp scripts/fan-control.sh   root@<nas-ip>:/usr/local/bin/
scp scripts/fan-control.init root@<nas-ip>:/etc/init.d/fan-control
ssh root@<nas-ip> "chmod +x /usr/local/bin/fan-control.sh /etc/init.d/fan-control && update-rc.d fan-control defaults && service fan-control start"

# Remove the old "echo 255 > pwm1" lines from /etc/rc.local
```

Thresholds live in `/etc/default/fan-control`, sourced by the init script — no need to edit the daemon:

```bash
scp scripts/fan-control.default root@<nas-ip>:/etc/default/fan-control
ssh root@<nas-ip> "service fan-control restart"
```

Available knobs: `T_LOW T_HIGH HYST SOC_LOW SOC_HIGH INTERVAL`. Delete the file to fall back to the daemon's built-in defaults. Every transition is logged to `/var/log/fan-control.log` with the temps that caused it — that log is the fastest way to tell whether your thresholds suit the machine.

**Raising `T_HIGH` to buy quiet is a trap on this chassis.** Measured over 24 samples across 16 minutes at a continuous 6000 RPM: the board sensor sits at 50.0–51.0 °C and does not come down. Full speed is not enough to pull it below 50 °C at a warm room temperature — the cooling is saturated, there is no headroom to reclaim.

That matters for where you put `T_HIGH`. At 50 it parks the board exactly on the boundary, which is the setup for a fresh oscillation; at 46 the board sits well inside the HIGH band and the decision is stable. Widen `HYST` to stop oscillation; leave `T_HIGH` where the hardware needs it.

It also means the board sensor tracks room temperature closely. A morning reading of 46 °C and a midday reading of 50 °C on the same idle machine is normal — and the 46 °C case, sitting right on the threshold, is exactly when a too-narrow `HYST` makes the fan chatter.

---

## Brick Recovery

If U-Boot is corrupted (no serial output, no LEDs, fan runs), you can recover using **kwboot** — a tool that sends a U-Boot binary over the UART serial port to the Kirkwood boot ROM.

### When Is the NAS Bricked?

- No output on serial console after power on
- No LEDs light up
- Fan runs continuously
- These symptoms mean U-Boot in NAND is corrupted

### What You Need

- The **mtd0 dump** from Phase 3 (or any working DNS-345 U-Boot binary)
- `kwboot` (from u-boot-tools package)
- Serial console already connected (Phase 1)

### Recovery Procedure

#### Step 1: Create a Patched U-Boot

If you want automatic Debian boot:
```bash
python3 scripts/patch_uboot.py mtd0_uboot.bin uboot_debian.bin
```

If you just want to get a U-Boot prompt (to diagnose):
```bash
# Create a "flasher" that tries DHCP+TFTP, fails, drops to prompt
python3 scripts/patch_uboot.py mtd0_uboot.bin uboot_flasher.bin \
    --flasher <HOST_IP>
```

#### Step 2: Send U-Boot via kwboot

```bash
kwboot -b uboot_debian.bin -t /dev/ttyUSB0
```

#### Step 3: Full Power Cycle

**This is critical — kwboot only works with a FULL power cycle:**

1. **Unplug the power cable** from the NAS (not the reset button, not a soft reboot)
2. Wait 5 seconds
3. **Plug the power cable back in**
4. **Press the power button**

The boot ROM has a brief UART detection window (~1 second) at cold boot. kwboot sends a magic pattern that triggers UART boot mode. The boot ROM then receives the U-Boot binary over serial and executes it from RAM.

You should see:
```
Sending boot message. Please reboot the target...
Sending boot image...
  0 % [....................................................................]
  1 % [....................................................................]
...
100% [....................................................................]
```

> **The transfer takes about 7 minutes** (1 MB at 115200 baud). Do not interrupt it.

#### Step 4: Flash to NAND

After kwboot completes, the patched U-Boot runs from RAM. The recovery bootcmd executes — if you used the Debian boot patch:
- If the kernel is in mtd1: Debian boots automatically
- If mtd1 is also corrupted: bootm fails, you get a prompt

If you used the flasher patch:
- `dhcp` may succeed or fail depending on your network
- Eventually you get a `Marvell>>` prompt

From the prompt, flash the patched U-Boot permanently to NAND:
```
setenv ipaddr <NAS_IP>
setenv serverip <HOST_IP>
tftpboot 0x2000000 uboot_debian.bin
nand erase 0x0 0x100000
nand write 0x2000000 0x0 0x100000
reset
```

> **Tip:** If your TFTP server isn't reachable, check that: (1) the TFTP server is running on port 69, (2) your firewall allows UDP 69, (3) both devices are on the same subnet.

### Common kwboot Issues

| Problem | Cause | Solution |
|---------|-------|----------|
| kwboot sends but no response | Used reset button instead of power cycle | **Unplug the power cable** completely |
| kwboot sends but no response | Wrong serial device | Check `ls /dev/ttyUSB*` |
| Transfer starts then hangs | Bad serial connection | Check wiring, try shorter cable |
| U-Boot boots but no prompt | Patched bootcmd succeeded (good!) | Check if Debian is booting |

---

## U-Boot Binary Reference

For those who want to understand or modify the U-Boot patches.

### Binary Layout

```
Offset      Size     Contents
──────      ────     ────────
0x00000     32 B     kwbimage v0 header
0x00020     0x1E0    Padding
0x00200     0x73C60  U-Boot code + data (blocksize)
  ├── 0x4FAAD        Recovery bootcmd string (101 bytes) ★
  ├── 0x4FD46        "enaAutoRecovery" string (in code, not a trigger)
  ├── 0x54D16        Mini firmware fallback bootcmd
  ├── 0x73094        Compiled-in default environment (205 bytes)
  └── 0x73E5C        Data checksum (32-bit LE word sum)
0x73E60     ...      Padding to 1 MB
```

### kwbimage v0 Header (32 bytes)

| Offset | Size | Field | Value |
|--------|------|-------|-------|
| 0x00 | 1 | Magic | Platform-specific |
| 0x04 | 4 | srcaddr | `0x00000200` |
| 0x08 | 4 | blocksize | `0x00073C60` |
| 0x1F | 1 | Header checksum | 8-bit sum of bytes 0x00–0x1E |

### Data Checksum

The checksum at offset `0x73E5C` is the 32-bit sum of all little-endian words from `srcaddr` (0x200) to `srcaddr + blocksize - 4` (0x73E5C), with overflow masked to 32 bits:

```python
checksum = 0
for i in range(0x200, 0x200 + 0x73C60 - 4, 4):
    checksum = (checksum + struct.unpack_from('<I', data, i)[0]) & 0xFFFFFFFF
```

### Recovery Boot Sequence

When `enaAutoRecovery` is active, U-Boot executes this sequence:

1. **Recovery bootcmd** (offset `0x4FAAD`, 101 bytes):
   ```
   nand read.e 0xa00000 0xb00000 0x600000;
   nand read.e 0xf00000 0x600000 0x100000;
   bootm 0xa00000 0xf00000
   ```
   → Reads D-Link firmware image from mtd3, ramdisk from mtd2

2. **If bootm fails** → mini firmware fallback (offset `0x54D16`):
   ```
   nand read.e 0xa00000 0x7100800 0x500000
   ```
   → Reads mini firmware from mtd4

3. **If that also fails** → drops to interactive U-Boot prompt (`Marvell>>`)

### Patching the Binary

The `scripts/patch_uboot.py` script automates this, but here's what it does manually:

```python
import struct

with open('mtd0_uboot.bin', 'rb') as f:
    data = bytearray(f.read())

# New boot command (max 100 characters)
new_cmd = b"nand read.e 0x800000 0x100000 0x600000;setenv bootargs root=/dev/sda1 rootdelay=10;bootm 0x800000\x00"
new_cmd = new_cmd.ljust(101, b'\x00')  # pad to field size

# Patch recovery bootcmd at offset 0x4FAAD
data[0x4FAAD:0x4FAAD + 101] = new_cmd

# Recalculate data checksum
checksum = 0
for i in range(0x200, 0x200 + 0x73C60 - 4, 4):
    checksum = (checksum + struct.unpack_from('<I', data, i)[0]) & 0xFFFFFFFF
struct.pack_into('<I', data, 0x73E5C, checksum)

with open('uboot_debian.bin', 'wb') as f:
    f.write(data)
```

---

## NAS Health

`scripts/nas_health.py` is a health collector. Cron runs it every 5 minutes as root
(`scripts/nas/nas-health.cron`, installed as `/etc/cron.d/nas-health`, the
script itself as `/usr/local/sbin/nas-health`):

```
*/5 * * * * root flock -n /run/nas-health.lock nice -n 19 ionice -c3 /usr/local/sbin/nas-health >> /var/log/nas-health.log 2>&1
```

- `flock -n /run/nas-health.lock`: if the previous run is still going (a slow
  `smartctl` on a dying disk), the new one is skipped instead of piling up.
- Every subprocess has a 60 s timeout. A probe that hangs or fails gives
  `unknown` for that check only; the others are kept and the state is still written.
- `/var/log/nas-health.log` gets a line only when the **global** status changes
  (with the list of checks that are not `ok`), not every 5 minutes.
- Expensive checks (SMART, freshness of `/srv/data`) run at most once per
  `EXPENSIVE_PERIOD_S` (3600 s); in between, the previous result is reused with its
  `checked_at`. A previous result that is `unknown` is never reused: the check is
  retried on the next run.

### Statuses

Each check is `ok`, `warn`, `crit` or `unknown`. **`unknown` means the check could
not run** (file unreadable, probe timed out, mount missing): it is never turned
into `ok`. The global status is the worst check, in this order:

`ok` < `warn` < `unknown` < `crit`

`unknown` ranks above `warn` because a missing measurement can hide a `crit`.

### Checks and default thresholds

| Check | Measures | Status |
|---|---|---|
| `raid` | `md0` in `/proc/mdstat`: `[n/n]`, `[U…U]`, current action, `mismatch_cnt` | missing, inactive or degraded → crit; resync/recovery → warn; `mismatch_cnt` > 0 → warn |
| `scrub` | last completed `check` of `md0` (kernel log line, or a `check` → `idle` transition seen by the collector) | none for more than 40 days → warn; none seen yet, observed for less than 40 days → `unknown` |
| `smart.<dev>` | `smartctl -n standby -H -A` (never wakes a sleeping disk): verdict, temperature, hours, attributes 5, 197, 198, 199 | FAILED → crit; 197 or 198 > 0 → warn; 5 or 199 above the baseline → warn; 5 or 199 below the baseline (disk replaced?) → warn, suggesting `--rebaseline-smart`; asleep with no reading for 24 h → `unknown` |
| `smartd` | `smartd` process | stopped → warn |
| `space./`, `space./srv/data` | % used (as `df`) | ≥ 85 % warn, ≥ 95 % crit; not mounted → `unknown` |
| `replication.pugin` | last success in `/var/log/repliquer-pugin.log` (rotated `.1` and `.1.gz` included), repository size history | last success older than 36 h → crit; `/srv/data` projected full in less than 60 days → warn |
| `replication.snapshots` | newest dated snapshot (`YYYY-MM-DD`) that `figer-depot` left in `/srv/data/pugin/instantanes` | newest older than 48 h, counted from its local midnight → warn; none → warn |
| `freshness.<dir>` | newest file mtime in each top-level directory of `/srv/data` | shown only; optional per-directory threshold `FRESHNESS_MAX_DAYS_<dir>` |
| `rootfs_backup` | last successful rootfs archive in `/var/log/backup-rootfs.log` | older than 8 days → warn; none → warn |
| `filesystems` | `/` and `/srv/data` mounted, not `ro`; `tune2fs -l` error count | missing or `ro` → crit; errors > 0 → warn |
| `ata_errors` | ATA / I/O errors in the kernel log since boot | > 0 → warn |
| `clock` | plausible year, NTP running | year < 2026 → crit; NTP stopped → warn |
| `notify_config` | webhook set in `/etc/restic/notify.conf` | missing → warn |
| `drift` | sha256 of the deployed files against the deployment manifest | mismatch → warn |

Freshness skips `lost+found` and hidden directories (names starting with `.`).
When `/srv/data` is not mounted, or its directory listing fails, a single
`freshness` check (no suffix) is `unknown` instead.

`scrub` stays `unknown` after installation until the first `checkarray` is seen
(Debian runs it on the first Sunday of the month): this is expected.

### Configuration: `/etc/default/nas-health`

`scripts/nas/nas-health.default` is the template: every key with its default
value, commented out. Uncomment a line to change it.

| Key | Default |
|---|---|
| `SPACE_WARN_PCT` / `SPACE_CRIT_PCT` | 85 / 95 |
| `SCRUB_MAX_DAYS` | 40 |
| `REPLICATION_MAX_HOURS` | 36 |
| `PROJECTION_MIN_DAYS` | 60 |
| `SNAPSHOTS_DIR` / `SNAPSHOTS_MAX_HOURS` | `/srv/data/pugin/instantanes` / 48 |
| `ROOTFS_BACKUP_MAX_DAYS` | 8 |
| `MIN_YEAR` | 2026 |
| `EXPENSIVE_PERIOD_S` | 3600 |
| `SMART_STALE_S` | 86400 |
| `SMART_DEVICES` | `sda sdb sdc sdd` |
| `DATA_MOUNT` / `DATA_DEVICE` / `ROOT_DEVICE` | `/srv/data` / `/dev/md0` / `/dev/sda1` |
| `FRESHNESS_MAX_DAYS_<dir>` | none (e.g. `FRESHNESS_MAX_DAYS_pugin=2`) |

### SMART baseline

Attributes 5 (reallocated sectors) and 199 (UDMA CRC errors) are compared with a
**baseline** stored on the first reading of each disk: an old disk with a few
reallocated sectors is not `warn` forever, but any increase is. A value below the
baseline is also `warn` (usually a replaced disk), with a hint to rebaseline. After replacing a
disk, or once an increase has been looked at, reset the baseline:

```bash
nas-health --rebaseline-smart
```

### State file: `/var/lib/nas-health/state.json`

Written atomically (temporary file, `fsync`, `rename`), so a reader never sees a
truncated file. A corrupt or unreadable previous state is ignored and the collector
starts from scratch.

```json
{"version": 1, "generated_at": 1795000000, "status": "warn",
 "checks": {"raid": {"status": "ok", "value": {"state": "clean", "map": "UUUU"},
                     "detail": "", "checked_at": 1795000000}},
 "memo": {"scrub": {"observing_since": 1795000000, "in_check": false, "last_completed": null},
          "smart_baseline": {"sda": {"5": 0, "199": 0}}}}
```

Each check is `{"status", "value", "detail", "checked_at"}`. `value` depends on
the check and some fields can be `null` (a missing SMART attribute,
`days_to_full` when the data is not growing).

### `/api/status`

The dashboard (`scripts/webui.py`) no longer runs `smartctl` or reads
`/proc/mdstat`: it serves the collector's state. The page shows a banner with the
global status and the list of checks that are not `ok`, worst first.

`/api/status` keeps its previous keys (`uptime`, `temps`, `fan`, `load`, `memory`,
`raid`, `smart`, `services`) and adds:

- `health`: `{"status", "age", "checks"}`. `status` is `unknown` when the state file
  is missing, unreadable, older than 15 minutes, or dated more than 60 s in the
  future (clock jump). `age` is in seconds; the checks are still listed.
- `disks`: one entry per `space.*` check (`mount`, `status`, `pct`, `total`,
  `avail`, in bytes).
- `last_backup`: the `rootfs_backup` detail, or `?`.

`raid` is now `OK`, `DEGRADED`, `SYNCING`, `MISSING` or `UNKNOWN`. `smart` always
has one entry per disk, with string values (`pending`, `offline_unc`, `crc` added);
when the state is stale or the check is `unknown`, `health` is `?` and the other
fields are empty. `temp` alone is also empty when the disk's reading is more than
75 minutes old (the 1 h period of expensive checks plus 15 min) or dated in the
future: a disk asleep keeps its last SMART reading for up to 24 h, but that
reading's temperature is not served as current.

---

## Deploying from the repository

`scripts/deploy.sh` installs every file listed in `scripts/nas/deploy.manifest`
(source, destination, mode, and an optional `once` flag) and writes the manifest
that the `drift` check of `nas-health` compares against. Run it from the repository:

```bash
sh scripts/deploy.sh --dry-run          # diff -u of every file against the NAS, nothing written
sh scripts/deploy.sh                    # deploy to root@192.168.1.27
sh scripts/deploy.sh --rebaseline-smart # same, then refix the SMART baseline (after a disk swap)
sh scripts/deploy.sh root@<nas-ip>      # another host
```

- **Prerequisites**, checked before anything is written (exit 1 otherwise):
  `/etc/restic-replication/remote` readable on the NAS, and `nice`, `ionice`,
  `flock`, `python3` installed. `remote` holds the replication target, one line
  `REMOTE=<account>@<host>:`, mode `0600`, owner root. It is not in this public
  repository; without it `repliquer-pugin` fails at its next run. `verif-pugin`
  reads the host to probe from the same line.
- Every destination that differs is copied to `/root/backup-deploy/<YYYYmmdd-HHMMSS>/`
  before being replaced (written as `dest.deploy-tmp`, then `chmod` and `mv`).
- `once` entries (`/etc/default/nas-health`) are installed only when absent, so
  thresholds tuned on the NAS are never overwritten; they are not in the manifest.
- If a `fan-control` file changed, `service fan-control restart` runs; if
  `/etc/smartd.conf` changed, `service smartmontools reload`. A failed restart
  stops the deployment with an error: check that service by hand. Any error after a
  daemon file was installed prints the restarts still to run by hand, since the
  next run sees that file as identical and restarts nothing.
- Then `nas-dashboard` is restarted, `nas-health --force` runs (under the cron's
  lock) and the global `health.status` read from `/api/status` is printed.
- Run twice with no change: no backup directory, no file touched.

### Replication snapshots and reachability probe

`repliquer-pugin` mirrors the remote restic repository with `rsync --delete`, so a
deletion on the server reaches the NAS the next night. After every pull that passes
its sanity checks, it calls `scripts/nas/figer-depot`, which hard-links the mirror
(`cp -al`) into `/srv/data/pugin/instantanes/YYYY-MM-DD` and keeps the 14 most
recent; only changed pack files take space. Its failure is logged and alerted but
never fails the pull. **Never add `--inplace` to that rsync**: it would write through
the hard links and corrupt every snapshot at once (`test/unit_repliquer.sh` fails if
it appears). Snapshots protect against deletion, not against in-place corruption on
the server: check a frozen copy (`restic check --read-data` from a workstation)
within the 14-day window.

`scripts/nas/verif-pugin` (cron hourly, `scripts/nas/verif-pugin.cron`) opens a TCP
connection to the server's SSH port: two consecutive failures send one alert through
`notify.sh` (re-armed every 24 h of outage), and a message when it answers again.
Its state is in `/var/lib/verif-pugin/etat`, its log in `/var/log/verif-pugin.log`.

`/root/transfert.sh` on the NAS is deliberately **not** in the repository: it was a
one-off copy script and contains a remote address and account.

---

## Restoring the rootfs from an archive

`scripts/nas/backup-rootfs.sh` (cron: Wednesday 03:30, `scripts/nas/backup-rootfs.cron`)
archives the rootfs of `/dev/sda1` to `/srv/data/.nas-rootfs/rootfs-YYYYmmdd-HHMMSS.tar.gz`
on the RAID, keeps the 4 most recent, and refuses to run if `/dev/md0` is not the
device mounted on `/srv/data`. Each run logs one line to `/var/log/backup-rootfs.log`,
which the `rootfs_backup` check reads.

To rebuild a dead or corrupted rootfs disk:

1. **Boot another system** that can see the RAID disks: the NAS on the USB backup
   rootfs (above, `root=/dev/sdd1`), or a PC with the disks attached.
2. **Assemble the RAID read-only** and mount it. Disk letters differ from one
   machine to another, and from one boot to the next: identify the members with
   `mdadm --examine`, never from memory.

   ```bash
   lsblk -o NAME,SIZE,FSTYPE,LABEL,UUID,SERIAL
   mdadm --examine /dev/sd?* | grep -E '^/dev|Array UUID'   # members of md0
   mdadm --assemble --readonly /dev/md0 /dev/sdW2 /dev/sdX1 /dev/sdY1 /dev/sdZ1
   mkdir -p /srv/data
   mount -o ro /dev/md0 /srv/data || mount -o ro,noload /dev/md0 /srv/data
   ls -l /srv/data/.nas-rootfs/          # pick an archive, usually the latest
   ```

   `noload` skips the ext4 journal replay, which a plain `ro` mount still attempts
   after an unclean shutdown and which fails on a read-only array.

3. **Identify the target partition** and put it in a variable. Every command that
   writes below uses `$TARGET`, never a hard-coded name.

   ```bash
   lsblk -o NAME,SIZE,FSTYPE,LABEL,UUID,SERIAL
   blkid
   TARGET=/dev/sdX1                      # the ~4 GB rootfs partition, by size and serial
   [ "$(blkid -o value -s TYPE "$TARGET")" != linux_raid_member ] || echo "STOP: RAID member"
   ```

   If `blkid` reports `linux_raid_member`, this is a RAID partition: stop and
   choose again. Formatting it destroys a member of `md0`.

   **New disk** (the old rootfs disk is dead): partition it like the original
   first, with `fdisk`: partition 1 of 4 GB (type Linux, the rootfs), partition 2
   on the rest (type Linux RAID). Back on the NAS, once it boots on the restored
   rootfs, give partition 2 back to the array and let it rebuild:

   ```bash
   mdadm /dev/md0 --add /dev/sdX2        # on the NAS, after the reboot
   cat /proc/mdstat                      # rebuild progress
   ```

4. **Recreate the filesystem and extract**:

   ```bash
   mkfs.ext3 -L rootfs "$TARGET"
   mkdir -p /mnt/cible && mount "$TARGET" /mnt/cible
   tar --numeric-owner --xattrs --xattrs-include='*' --acls -xpzf \
       /srv/data/.nas-rootfs/rootfs-YYYYmmdd-HHMMSS.tar.gz -C /mnt/cible
   ```

   `--xattrs-include='*'`: with `--xattrs` alone, GNU tar extracts only the
   `user.*` namespace (`info tar`, Extended File Attributes) and drops the
   others, file capabilities (`security.capability`) among them.

5. **Recreate what the archive excludes**: the swap file and the emptied directories.

   ```bash
   dd if=/dev/zero of=/mnt/cible/swapfile bs=1M count=512
   chmod 600 /mnt/cible/swapfile && mkswap /mnt/cible/swapfile
   mkdir -p /mnt/cible/tmp /mnt/cible/var/tmp /mnt/cible/mnt
   chmod 1777 /mnt/cible/tmp /mnt/cible/var/tmp
   ```

6. **Check `/mnt/cible/etc/fstab`**: on the NAS, `/` is `/dev/sda1` (the U-Boot
   `bootargs` say `root=/dev/sda1`), so the rootfs disk must end up as the first
   disk. If a line uses `UUID=`, replace it with the new UUID from
   `blkid -o value -s UUID "$TARGET"`: `mkfs` gave it a new one.
7. `umount /mnt/cible /srv/data`, `mdadm --stop /dev/md0`, put the disk back if
   needed, and reboot the NAS on its own disk. Then run
   `sh scripts/deploy.sh --dry-run` from the repository to see whether the restored
   system is behind the repository.

---

## Troubleshooting

### No SATA Disks Detected

**Cause:** Wrong DTB. The DNS-325 DTB has PCI-E disabled.

**Fix:** Use `kirkwood-ts419-6282.dtb` instead.

### Kernel CRC Error (`Bad Data CRC`)

**Cause:** Not enough data was read from NAND. The default bootcmd reads only 3 MB but the kernel is 6.2 MB.

**Fix:** Read 6 MB: `nand read.e 0x800000 0x100000 0x600000`

### Can't Get U-Boot Prompt (bootdelay=0)

**Cause:** `enaAutoRecovery` has set bootdelay to 0.

**Fix:** Either erase mtd3+mtd4 from Linux to break the recovery chain, or use kwboot to boot a temporary U-Boot.

### TFTP Transfer Fails

**Check:**
- Is the TFTP server running? (`sudo python3 tftp/tftp_server.py`)
- Is port 69 UDP open in your firewall?
- Are the NAS and host on the same subnet?
- Did you set `ipaddr` and `serverip` correctly in U-Boot?

### Date Shows 1969/1970

**Cause:** No RTC battery. Clock resets to epoch 0 on every boot.

**Fix:**
```bash
ntpdate pool.ntp.org
# Add to cron for automatic sync:
echo "*/30 * * * * ntpdate -s pool.ntp.org" | crontab -
```

### SSH Connection Refused

**Cause:** SSH host keys not generated on first boot.

**Fix:** `ssh-keygen -A && /etc/init.d/ssh restart`

### Old SSH Client Can't Connect to NAS

If connecting FROM the old NAS firmware TO a modern host:
```bash
ssh -o StrictHostKeyChecking=no \
    -o HostKeyAlgorithms=ssh-rsa \
    -o PubkeyAcceptedKeyTypes=ssh-rsa \
    user@host
```

### apt update Fails (SSL Certificate Error)

**Cause:** System clock is wrong (1970). SSL certificates appear to be from the future.

**Fix:** Set the date first: `date -s "2026-03-16 12:00:00" && apt update`

### RAID Shows Degraded (`[UUU_]`)

**Cause:** A disk is missing or failed.

**Fix:** Check `cat /proc/mdstat` and `mdadm --detail /dev/md0` to identify the failed disk. Replace it and `mdadm --add`.

---

## Future Work

### Custom DTB for Full Hardware Support

The TS-419 DTB works for SATA and Ethernet, but doesn't include:
- **NAND controller** (`orion-nand`) — the DNS-325 DTB has it, the TS-419 doesn't. Adding it would allow NAND access from Linux (no need for U-Boot to flash).
- **GPIO LEDs** — power LED, disk activity LEDs, USB LED
- **GPIO buttons** — power button, USB unmount button

The custom `boot/kirkwood-dns345.dts` already wires up the `gpio-fan` and the LM75 sensor (used by the fan controller in Phase 16).

A custom DTS combining TS-419 PCIe + DNS-325 NAND/GPIO nodes would enable all hardware features.

### Front Panel LCD Display

The DNS-345 has a small LCD/OLED on the front panel that shows IP address and status. Findings so far:
- Not on the I2C bus (only the LM75 temp sensor is at 0x48)
- Likely connected via GPIO, SPI, or through a front panel MCU on UART ttyS1
- Reverse-engineering the D-Link firmware `lcd_daemon` (if present in NAND backup) could reveal the protocol
- The second serial port (`ttyS1`, disabled in current DTB) may connect to a front panel microcontroller

### Kernel Upgrade

The Doozan kernel 6.5.7 works but is not the latest. Building a newer kernel requires:
- Cross-compilation for ARMv5TE (armel)
- `CONFIG_ARM_APPENDED_DTB=y` for DTB concatenation
- PCI-E enabled for SATA controller

---

## Repository Files

```
├── README.md                          # This guide
├── tftp/
│   └── tftp_server.py                 # Minimal TFTP server (Python, port 69)
├── boot/
│   ├── kirkwood-ts419-6282.dtb        # Working DTB (PCI-E enabled) ✓
│   ├── kirkwood-dns325.dtb            # Original DTB (PCI-E disabled) ✗
│   └── kirkwood-dns345.dts            # Custom DTS (ts419 PCI-E + dns325 GPIO/LM75)
├── scripts/
│   ├── apply-audit-fixes.sh           # Pushes the stability fixes to a running NAS
│   ├── patch_uboot.py                 # U-Boot patcher for automatic Debian boot
│   ├── harden.sh                      # Security hardening (firewall, SSH, Samba, NFS port pinning)
│   ├── webui.py                       # Web dashboard (deployed as /usr/local/bin/nas-dashboard.py)
│   ├── nas_health.py                  # Health collector (deployed as /usr/local/sbin/nas-health)
│   ├── deploy.sh                      # Deploys the files of nas/deploy.manifest to the NAS
│   ├── nas/
│   │   ├── deploy.manifest            # Deployment table: source, destination, mode, once
│   │   ├── nas-health.cron            # Cron entry for the collector (/etc/cron.d/nas-health)
│   │   ├── nas-health.default         # Thresholds (deployed to /etc/default/nas-health)
│   │   ├── backup-rootfs.sh           # Weekly rootfs archive to /srv/data/.nas-rootfs
│   │   ├── backup-rootfs.cron         # Its cron entry (/etc/cron.d/backup-rootfs)
│   │   ├── repliquer-pugin            # Pulls the remote restic repository (target in untracked config)
│   │   ├── repliquer-pugin.cron       # Its cron entry (/etc/cron.d/repliquer-pugin)
│   │   ├── figer-depot                # Hard-link snapshot of the mirror after each good pull, 14 kept
│   │   ├── verif-pugin                # Hourly reachability probe of the remote server (target in untracked config)
│   │   ├── verif-pugin.cron           # Its cron entry (/etc/cron.d/verif-pugin)
│   │   └── notify.sh                  # Discord notification (webhook in /etc/restic/notify.conf)
│   ├── dashboard.init                 # SysV init script for the web dashboard
│   ├── fan-control.sh                 # Temperature-based fan daemon
│   ├── fan-control.init               # SysV init script for the fan daemon
│   ├── fan-control.default            # Thresholds (deployed to /etc/default/fan-control)
│   ├── build_env.py                   # U-Boot environment block builder
│   ├── do_config.sh                   # Rootfs configuration script
│   ├── do_extract.sh                  # Rootfs extraction script
│   ├── do_format.sh                   # Disk formatting script
│   ├── smartd.conf                    # SMART monitoring (DEVICESCAN — see below)
│   └── sshd_config                    # SSH config for old firmware
├── images/
│   ├── back.jpg                       # Back panel, six screws circled
│   ├── pcb_in_case.jpg                # Serial connector with cable plugged, board in chassis
│   ├── dns_345_pcb_full.jpg           # Board in its cage, serial connector circled (Le Comptoir du Hardware)
│   ├── d-link_dns-345_hardware_centre_top.jpg     # Board top view, connector circled (Hardware Centre)
│   └── d-link_dns-345_hardware_centre_bottom.jpg  # Board underside: square ring = pin 1 (Hardware Centre)
├── test/
│   ├── run_tests.sh                   # Hardware acceptance suite — runs ON the NAS
│   ├── host_checks.sh                 # Host-side gates (lint, syntax, DTS, doc drift)
│   ├── unit_fan_control.sh            # Truth table + properties of the fan state machine
│   ├── unit_backup_rootfs.sh          # backup-rootfs: md0 check, pruning, log format
│   ├── unit_repliquer.sh              # repliquer-pugin against a fake rsync
│   ├── unit_figer_depot.sh            # figer-depot: hard links, rotation to 14, never fails
│   ├── unit_verif_pugin.sh            # verif-pugin: one alert per outage, recovery message
│   ├── unit_deploy.sh                 # Deployment table and manifest format
│   ├── unit_recette.sh                # run_tests.sh service check (sysvinit) against a fake `service`
│   └── unit_python.sh                 # Python unit tests (every test_*.py, unittest)
└── uboot/                             # NAND dumps (not in git — too large)
```

> `test/run_tests.sh` and `test/host_checks.sh` are not interchangeable: the first
> reads live hardware state (RAID, SMART, Samba) and only means anything on the
> NAS itself; the second is what CI and the git hooks run.
>
> The NAS runs sysvinit, not systemd: the acceptance suite checks services with
> `service NAME status` (Debian init script names: `ssh`, `smbd`) and counts any
> non-zero code as a FAIL. Sourced with `RUN_TESTS_LIB=1`, `run_tests.sh` stops
> after defining its functions, which is how `test/unit_recette.sh` tests it on the host.

> Binary files (uImage, zImage, NAND dumps, Debian rootfs tarball) are in `.gitignore`. Download the [Doozan rootfs](https://forum.doozan.com/read.php?2,12096) and build them yourself (Phase 4).

## Credits

- [Doozan Forum](https://forum.doozan.com/) — Debian Kirkwood rootfs and community knowledge
- [bodhi](https://forum.doozan.com/read.php?2,12096) — Kirkwood kernel builds and rootfs
- [CVE-2024-3273](https://nvd.nist.gov/vuln/detail/CVE-2024-3273) — Initial access vector for firmware replacement
- Le Comptoir du Hardware — board-in-cage photo (`images/dns_345_pcb_full.jpg`)
- Hardware Centre — top and underside board views (`images/d-link_dns-345_hardware_centre_top.jpg`, `images/d-link_dns-345_hardware_centre_bottom.jpg`)
- [@Pilgrim1886](https://github.com/Pilgrim1886) — walked the whole procedure as a first-time solderer and wrote up what was missing: the OOB-padded NAND dump, CRC32 verification around the U-Boot flash, and the bay-to-device mapping

## License

This documentation and scripts are provided as-is for educational purposes. Use at your own risk. Modifying bootloader firmware can brick your device.
