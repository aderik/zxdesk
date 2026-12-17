#!/usr/bin/env python3
"""Assemble the MSX ROM, boot it headlessly in openMSX and assert on memory.

    ./msxtest.py            build, run every subject, assert

Checksums and memory values are the assertion; build/out/<subject>/shot.png
is for people. The model is zxtest.py in the original ZX Desk, with openMSX
standing in for the Python Z80 because the subjects here are VRAM, the
PPI and the PSG, none of which a bare CPU model has.

Runs inside the docker image (pasmo 0.5.5, openMSX, Xvfb, xdotool on
PATH); ./test.sh wraps the docker invocation.
"""
import os
import subprocess
import sys
import time
import zlib

import mkwall

ROOT = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(ROOT, "src", "msxdesk.asm")
BUILD = os.path.join(ROOT, "build")
ROM = os.path.join(BUILD, "msxdesk.rom")
SYM = os.path.join(BUILD, "msxdesk.sym")
TROM = os.path.join(BUILD, "msxtest.rom")   # the TEST=1 build: the subjects run at boot
TSYM = os.path.join(BUILD, "msxtest.sym")
OUT = os.path.join(BUILD, "out")
MACHINE = os.environ.get("MSX_MACHINE", "C-BIOS_MSX1_EU")
EXTS = [e for e in os.environ.get("MSX_EXT", "").split(",") if e]   # extensions, e.g. Roms_Disk, Mapper512
EXT = "Roms_Disk" if "Roms_Disk" in EXTS else ""   # the disk interface in slot 1, when there is one
MAPPER = "Mapper512" if "Mapper512" in EXTS else ""   # a 512K mapper cartridge in slot 1
DISK = os.path.join(BUILD, "disk.dsk")       # the 720K image the disk backend writes

ROMBASE = 0x4000
WORK = 0xC000
RAMTOP = 0xF380         # HIMEM on a bare machine; a disk ROM lowers it
STACK = 0x0380          # STACKRES: the stack, under HIMEM; the heap ends below it
NT, SAT, PGT = 0x1800, 0x1B00, 0x0000
COLS, ROWS = 32, 24
ACCEL = (1, 2, 3, 5, 7)


def load_symbols(path):
    syms = {}
    for line in open(path):
        parts = line.split()
        if len(parts) >= 3 and parts[1].upper() == "EQU":
            try:
                syms[parts[0]] = int(parts[2].rstrip("Hh"), 16)
            except ValueError:
                pass
    return syms


def assemble(rom, sym, equ=()):
    args = ["pasmo", "-I", os.path.join(ROOT, "src")]
    for e in equ:
        args += ["--equ", e]
    r = subprocess.run(args + ["--bin", SRC, rom, sym], capture_output=True, text=True)
    for line in r.stderr.splitlines():
        if not line.startswith("WARNING: Var") and "3 pass" not in line:
            print(line)
    if r.returncode != 0:
        sys.exit("assembly failed")
    if os.path.getsize(rom) != 0x8000:
        sys.exit(f"{rom} is {os.path.getsize(rom)} bytes, expected 32768")
    return load_symbols(sym)


def build():
    """Assemble both builds, and refuse if the budgets are blown: a ROM
    past $C000 or RAM into the stack does not fail loudly at run time."""
    os.makedirs(BUILD, exist_ok=True)
    syms = assemble(ROM, SYM)
    tsyms = assemble(TROM, TSYM, ["TEST=1"])
    for name, sy in (("msxdesk.rom", syms), ("msxtest.rom", tsyms)):
        rom_end, ram_end = sy["RomEnd"], sy["RamEnd"]
        heap_end = RAMTOP - STACK               # on a bare machine; a disk ROM takes more
        print(f"{name}: code ${ROMBASE:04X}-${rom_end:04X}, {rom_end - ROMBASE} bytes, "
              f"{0xC000 - rom_end} free; RAM ${WORK:04X}-${ram_end:04X}, {ram_end - WORK} bytes, "
              f"heap {heap_end - ram_end} to ${heap_end:04X} without a disk ROM, {0xDE77 - STACK - ram_end} with one")
        if ram_end > 0xDE77 - STACK:
            sys.exit(f"BUILD FAILED: RAM ends at ${ram_end:04X}, past a disk machine's heap start")
    return syms, tsyms


ROMS = os.path.join(ROOT, "roms")


def ensure_roms():
    """Real BIOS ROMs, if any, from roms (gitignored: not ours to
    distribute) into the place openMSX looks: it matches them by sha1,
    the file names do not matter. C-BIOS has no cassette, so the tape
    backend needs a real machine: the configs in harness/machines
    (Roms_MSX1, Roms_MSX2) are built on the dumps in that directory."""
    home = os.environ.get("HOME", "/tmp")
    share = os.path.join(home, ".openMSX", "share")
    os.makedirs(share, exist_ok=True)
    for name, src in (("systemroms", ROMS), ("machines", os.path.join(ROOT, "harness", "machines")),
                      ("extensions", os.path.join(ROOT, "harness", "extensions"))):
        link = os.path.join(share, name)
        if os.path.isdir(src) and not os.path.exists(link):
            os.symlink(src, link)


def ensure_display():
    """Xvfb, if nothing answers on DISPLAY. openMSX's SDL init asserts
    under the dummy video driver, so a real X server it is."""
    ensure_roms()
    disp = os.environ.setdefault("DISPLAY", ":99")
    if subprocess.run(["xdpyinfo", "-display", disp], capture_output=True).returncode == 0:
        return
    subprocess.Popen(["Xvfb", disp, "-screen", "0", "800x600x24"],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(50):
        if subprocess.run(["xdpyinfo", "-display", disp], capture_output=True).returncode == 0:
            return
        time.sleep(0.1)
    sys.exit("Xvfb did not come up")


# ---- a 720K MSX-DOS floppy image, built and read here rather than
# through openMSX's diskmanipulator, so the oracle owns the format
SECTOR, ROOT_ENTRIES, FAT_SECTORS = 512, 112, 3
ROOT_SECTOR = 1 + 2 * FAT_SECTORS           # boot, two FATs
DATA_SECTOR = ROOT_SECTOR + ROOT_ENTRIES * 32 // SECTOR


def make_disk_image(path, files=None):
    """Blank, formatted: a BPB for 720K (2 sides, 80 tracks, 9 sectors,
    2 sectors a cluster, media $F9), two FATs, an empty root directory."""
    img = bytearray(1440 * SECTOR)
    boot = bytearray(SECTOR)
    boot[0:3] = b"\xEB\xFE\x90"
    boot[3:11] = b"MSXDESK "
    import struct
    struct.pack_into("<HBHBHHBHHHHI", boot, 11, SECTOR, 2, 1, 2, ROOT_ENTRIES, 1440, 0xF9, FAT_SECTORS, 9, 2, 0, 0)
    # The disk ROM loads sector 0 to $C000 and calls offset $1E; a RET
    # there says there is no DOS to boot and Disk BASIC carries on.
    # Without it the zeros ran as code and the ROM asked "Drive name?".
    boot[0x1E] = 0xC9
    boot[510:512] = b"\x55\xAA"
    img[0:SECTOR] = boot
    for f in range(2):
        img[(1 + f * FAT_SECTORS) * SECTOR:(1 + f * FAT_SECTORS) * SECTOR + 3] = b"\xF9\xFF\xFF"
    # Seed real FAT12 files for UI tests; the emulator still does every operation.
    cluster = 2
    for index, (filename, data) in enumerate((files or {}).items()):
        assert index < ROOT_ENTRIES
        stem, _, ext = filename.partition(".")
        assert 0 < len(stem) <= 8 and len(ext) <= 3
        entry = ROOT_SECTOR * SECTOR + index * 32
        img[entry:entry + 11] = stem.encode().ljust(8) + ext.encode().ljust(3)
        img[entry + 11] = 0x20
        struct.pack_into("<HI", img, entry + 26, cluster if data else 0, len(data))
        chunks = (len(data) + 1023) // 1024
        for part in range(chunks):
            n = cluster + part
            value = n + 1 if part + 1 < chunks else 0xFFF
            for fat_index in range(2):
                pos = (1 + fat_index * FAT_SECTORS) * SECTOR + n * 3 // 2
                old = int.from_bytes(img[pos:pos + 2], "little")
                value16 = (old & 0x000F) | (value << 4) if n & 1 else (old & 0xF000) | value
                img[pos:pos + 2] = value16.to_bytes(2, "little")
            pos = (DATA_SECTOR + (n - 2) * 2) * SECTOR
            payload = data[part * 1024:(part + 1) * 1024]
            img[pos:pos + len(payload)] = payload
        cluster += chunks
    with open(path, "wb") as fh:
        fh.write(img)


def read_disk_image(path):
    """The root directory as {name: bytes}, following FAT12 chains."""
    img = open(path, "rb").read()
    fat = img[SECTOR:SECTOR + FAT_SECTORS * SECTOR]

    def next_cluster(n):
        i = n * 3 // 2
        v = fat[i] | (fat[i + 1] << 8)
        return (v >> 4) if n & 1 else (v & 0xFFF)

    files = {}
    for e in range(ROOT_ENTRIES):
        ent = img[ROOT_SECTOR * SECTOR + e * 32:ROOT_SECTOR * SECTOR + e * 32 + 32]
        if ent[0] in (0x00, 0xE5) or ent[11] & 0x18:
            continue
        name = ent[0:8].rstrip(b" ").decode()
        ext = ent[8:11].rstrip(b" ").decode()
        if ext:
            name += "." + ext
        size = int.from_bytes(ent[28:32], "little")
        cluster, data = int.from_bytes(ent[26:28], "little"), b""
        while 2 <= cluster < 0xFF0 and len(data) < size:
            s = DATA_SECTOR + (cluster - 2) * 2
            data += img[s * SECTOR:(s + 2) * SECTOR]
            cluster = next_cluster(cluster)
        files[name] = data[:size]
    return files


class Run:
    """One boot of the ROM through a step list: (frames, tcl) pairs, the
    frames counted on the ROM's own counter. Holds the dumps."""

    def __init__(self, syms, steps, name, rom=ROM, files=None, setup=(), guard=120, machine=None):
        """`setup`: Tcl run at start up, before the machine boots, for
        breakpoints that must be there before the TEST build's subjects,
        which run before the first frame a step could see. `guard`: the
        driver's real time limit in seconds. `machine`: another config
        than MSX_MACHINE's, with the same extensions."""
        self.syms = syms
        out = os.path.join(OUT, name)
        os.makedirs(out, exist_ok=True)
        for f in ("vram.bin", "ram.bin", "bios.bin", "vdp.bin", "log.txt", "shot.png"):
            try:
                os.remove(os.path.join(out, f))
            except FileNotFoundError:
                pass
        steps_path = os.path.join(out, "steps.tcl")
        with open(steps_path, "w") as f:
            f.write("set steps {\n")
            for frames, cmd in steps:
                f.write(f"  {{{frames} {{{cmd}}}}}\n")
            f.write("}\n")
        env = dict(os.environ, MSXTEST_OUT=out, MSXTEST_STEPS=steps_path,
                   MSXTEST_FRAMES=str(syms["Frames"]), MSXTEST_GUARD=str(guard),
                   SDL_AUDIODRIVER="dummy", HOME=os.environ.get("HOME", "/tmp"))
        # The cartridge goes in slot 2 so a disk interface extension takes
        # slot 1 and the BIOS runs its init first: it must lower HIMEM and
        # plant the BDOS jump before this ROM's Init reads them.
        cmd = ["openmsx", "-machine", machine or MACHINE, "-cartb", rom, "-romtype", "page12",
               "-script", os.path.join(ROOT, "harness", "run.tcl")]
        for ext in EXTS:
            cmd += ["-ext", ext]
        for tcl in setup:
            cmd += ["-command", tcl]
        if EXT:
            make_disk_image(DISK, files)
            cmd += ["-diska", DISK]
        r = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=guard + 60)
        logp = os.path.join(out, "log.txt")
        self.log = open(logp).read() if os.path.exists(logp) else ""
        if r.returncode != 0 or "shot:" not in self.log:
            print(r.stdout, r.stderr, self.log)
            sys.exit(f"openMSX run '{name}' failed (rc {r.returncode})")
        self.vram = open(os.path.join(out, "vram.bin"), "rb").read()
        self.ram = open(os.path.join(out, "ram.bin"), "rb").read()
        self.bios = open(os.path.join(out, "bios.bin"), "rb").read()
        self.vdp = open(os.path.join(out, "vdp.bin"), "rb").read()
        assert len(self.vram) == 16384 and len(self.ram) == 16384

    def peek(self, name, n=1):
        a = self.syms[name] - WORK
        return int.from_bytes(self.ram[a:a + n], "little")

    def peek16_at(self, addr):
        return int.from_bytes(self.ram[addr - WORK:addr - WORK + 2], "little")

    def peeks(self, name):
        v = self.peek(name)
        return v - 256 if v > 127 else v

    def bytes(self, name, n):
        a = self.syms[name] - WORK
        return self.ram[a:a + n]

    def nt(self):
        return self.vram[NT:NT + COLS * ROWS]

    def sat(self, i):
        return tuple(self.vram[SAT + i * 4:SAT + i * 4 + 4])

    def ptr(self):
        return self.peek("PtrX"), self.peek("PtrY")

    def counts(self):
        return tuple(self.bytes("EvCounts", 4))    # ptrmove, btndown, btnup, key


def check(fails, name, ok, detail):
    print(f"  {name:14s} {detail} {'ok' if ok else 'FAIL'}")
    if not ok:
        fails.append(name)


# ---- desktop icons: the oracle's copy of DskConst and DskDefault. An
# icon is two by two tiles from T_ICON (four a shape) with its label
# centred under it, kept on the screen; present, x, y are the three
# bytes an entry the SETTINGS record carries.
DESK_ICONS = [(b"NOTEPAD", 0), (b"CLOCK", 1), (b"CALENDAR", 2), (b"COMMANDER", 3), (b"SETTINGS", 0), (b"ABOUT", 0)]
DESK_DEFAULT = [(1, 1, 2), (1, 1, 6), (1, 1, 10), (1, 1, 14), (1, 1, 18), (1, 10, 18)]
T_ICON = 0x88
SET_VERSION = 6
SET_SIZE = 27           # SETSIZE: the header, the icons, WRAP
SET_H = 11              # the SETTINGS window: nine rows of buttons


def desk_table(**changes):
    """The default table with entries replaced: desk_table(clock=(0, 1, 6))."""
    names = ["notepad", "clock", "calendar", "commander", "settings", "about"]
    return [changes.get(n, e) for n, e in zip(names, DESK_DEFAULT)]


def desk_bytes(table=None):
    return b"".join(bytes(e) for e in (table or DESK_DEFAULT))


def set_record(speed, inv, device, sound=1, keyptr=1, lattice=1, table=None, wrap=1):
    """A version 6 SETTINGS record: the eight header bytes, the icons, WRAP."""
    return bytes((0x4D, SET_VERSION, speed, inv, device, sound, keyptr, lattice)) + desk_bytes(table) + bytes((wrap,))


def paint_icons(nt, table=None):
    """The icons under everything else, as DskPaintRows lays them."""
    nt = bytearray(nt)
    for (label, shape), (present, x, y) in zip(DESK_ICONS, table or DESK_DEFAULT):
        if not present:
            continue
        base = T_ICON + shape * 4
        nt[y * COLS + x:y * COLS + x + 2] = bytes((base, base + 1))
        nt[(y + 1) * COLS + x:(y + 1) * COLS + x + 2] = bytes((base + 2, base + 3))
        lx = min(max(0, x + 1 - len(label) // 2), COLS - len(label))
        nt[(y + 2) * COLS + lx:(y + 2) * COLS + lx + len(label)] = label
    return bytes(nt)


_WALL = []


def wall_pic():
    """The desktop picture as mkwall.py converts art/wall.png: the
    oracle's own copy of what src/wall.inc should hold (lf-1948)."""
    if not _WALL:
        _WALL.append(mkwall.make(os.path.join(ROOT, "art", "wall.png")))
    return _WALL[0]


def paint_wall(nt):
    """SETTINGS DESKTOP IMAGE: the picture's codes over the lattice,
    under the icons, as WallPaint lays them."""
    w = wall_pic()
    nt = bytearray(nt)
    for r in range(w["h"]):
        at = (w["y"] + r) * COLS + w["x"]
        nt[at:at + w["w"]] = w["map"][r * w["w"]:(r + 1) * w["w"]]
    return bytes(nt)


def expected_nt(table=None, wall=False):
    """The screen the ROM paints, built here from the same layout rules:
    the bar, the rule, the lattice with the icons on it, the status band;
    with `wall` the picture between the lattice and the icons."""
    bar = bytearray(b" " * COLS)
    bar[0:32] = b"MSX DESK  FILE  EDIT  VIEW  HELP"
    rows = [bytes(bar), bytes([0x81]) * COLS] + [bytes([0x80]) * COLS] * 21 + [bytes([0xA0]) * COLS]
    nt = b"".join(rows)
    return paint_icons(paint_wall(nt) if wall else nt, table)


def ramp(frames):
    """Pixels the pointer keys move over `frames` frames held, as ReadInput
    computes it: the hold count climbs to 32 and indexes the ramp by eighths."""
    hold, total = 0, 0
    for _ in range(frames):
        hold = min(hold + 1, 32)
        total += ACCEL[hold >> 3]
    return total


def boot_checks(syms, fails):
    print("boot:")
    r = Run(syms, [(60, "")], "boot")
    check(fails, "marker", r.bytes("Marker", 6) == b"ZXMSX\0", repr(r.bytes("Marker", 6)))
    nt = r.nt()
    check(fails, "nametable", nt == expected_nt(),
          f"crc32 {zlib.crc32(nt):08x}, expected {zlib.crc32(expected_nt()):08x}")
    rom = open(ROM, "rb").read()
    tiles = rom[syms["Tiles"] - ROMBASE:syms["TILESEND"] - ROMBASE]
    for third in range(3):
        base = PGT + third * 0x800 + 0x80 * 8
        check(fails, f"tiles-{third}", r.vram[base:base + len(tiles)] == tiles,
              f"{len(tiles)} bytes at ${base:04X}")
    # The font is the BIOS's own, from its CGTABL pointer, so this holds
    # on C-BIOS and on a real BIOS alike.
    cgtabl = int.from_bytes(r.bios[4:6], "little")
    font = r.bios[cgtabl + 32 * 8:cgtabl + 128 * 8]
    for third in range(3):
        base = PGT + third * 0x800 + 32 * 8
        inv = base + 0x80 * 8
        check(fails, f"font-{third}", r.vram[base:base + len(font)] == font and r.vram[inv:inv + len(font)] == font,
              f"glyphs 32-127 from BIOS ${cgtabl:04X}, crc32 {zlib.crc32(font):08x}, and again at $A0")
    check(fails, "colours",
          all(r.vram[0x2000 + t * 0x800 + 32 * 8:0x2000 + t * 0x800 + 128 * 8] == b"\x1f" * 768
              and r.vram[0x2000 + t * 0x800 + 0xA0 * 8:0x2000 + t * 0x800 + 0x100 * 8] == b"\xf1" * 768
              for t in range(3)),
          "font $1F and inverted bank $F1 in all three thirds")
    import re
    sp = int(re.search(r"sp (\d+)", r.log).group(1))
    himem = int.from_bytes(r.ram[0xFC4A - WORK:0xFC4C - WORK], "little")
    heap_end = r.peek("HeapEnd", 2)
    check(fails, "stack", himem - STACK < sp <= himem and heap_end == himem - STACK and heap_end > syms["RamEnd"],
          f"HIMEM ${himem:04X}, SP ${sp:04X} at the dump, heap ends ${heap_end:04X}, "
          f"{heap_end - syms['RamEnd']} bytes of heap")
    check(fails, "backend", r.peek("StBackend") == (5 if EXT else 1),
          f"storage backend {r.peek('StBackend')}: {'disk (5)' if EXT else 'RAM (1)'}, BDOS entry ${r.ram[0xF37D - WORK]:02X}")
    shape = rom[syms["PtrShape"] - ROMBASE:syms["PtrShape"] - ROMBASE + 32]
    check(fails, "sprite-shape", r.vram[0x3800:0x3820] == shape, "32 bytes at $3800")
    # bit 7 of R1 is the TMS9918's 4K/16K select; a V9938 has no such
    # bit and reads it back clear
    check(fails, "vdp-regs", (r.vdp[1] & 0x7F) == 0x62 and r.vdp[7] == 0x0F,
          f"R1 ${r.vdp[1]:02X} (16x16 sprites), R7 ${r.vdp[7]:02X} (white border)")
    check(fails, "sprite-attr", r.sat(0) == (89, 120, 0, 1) and r.sat(1)[0] == 0xD0,
          f"sprite 0 {r.sat(0)}, sprite 1 y {r.sat(1)[0]}")
    frames, irqs, dropped = r.peek("Frames", 2), r.peek("IrqCnt", 2), r.peek("Dropped", 2)
    check(fails, "h.timi", irqs == frames and frames >= 60 and dropped == 0,
          f"frames {frames}, interrupts {irqs}, dropped {dropped}")
    check(fails, "ptr-idle", r.ptr() == (120, 90) and r.counts() == (0, 0, 0, 0),
          f"pointer {r.ptr()}, events {r.counts()}")
    print(f"  whole VRAM crc32 {zlib.crc32(r.vram):08x}")
    return r.vram


def mouse_checks(syms, fails, vram0):
    # Plug the mouse, park the Xvfb pointer inside the window, then move.
    # Measured on openMSX 20.0: a host move of n pixels arrives as -n/2,
    # and the ROM subtracts, so the pointer moves with the host.
    print("mouse:")
    # Parking is itself a move, so the pointer and the counters are put
    # back before the measured moves.
    reset = (f"debug write memory {syms['PtrX']} 120; debug write memory {syms['PtrY']} 90; "
             f"debug write memory {syms['EvLastX']} 120; debug write memory {syms['EvLastY']} 90; "
             f"debug write memory {syms['EvCounts']} 0")
    r = Run(syms, [(10, "plug joyporta mouse"),
                   (10, "exec xdotool mousemove 300 200"), (10, reset),
                   (10, "mouse_move 20 0"), (10, "mouse_move 0 -30"),
                   (5, "key_down 6 0x02"), (5, "key_up 6 0x02"), (10, "")], "mouse")
    check(fails, "ptr-moved", r.ptr() == (130, 75), f"pointer {r.ptr()}, expected (130, 75)")
    # a fast move: 100 host pixels in one frame is 50 for the ROM, and
    # a clamp of 16 (the first version's) threw 34 of them away
    r2 = Run(syms, [(10, "plug joyporta mouse"), (10, "exec xdotool mousemove 300 200"), (10, reset),
                    (5, "mouse_move 100 0"), (5, "mouse_move 0 60"), (10, "")], "mouse-fast")
    check(fails, "ptr-fast", r2.ptr() == (170, 120), f"pointer {r2.ptr()}, expected (170, 120): nothing clamped away")
    check(fails, "hit-desktop", r.peek("LastHit") == 5, f"press at (130,75) hit {r.peek('LastHit')}, CTL_DESKTOP is 5")
    check(fails, "sprite-follows", r.sat(0)[:2] == (74, 130), f"sprite 0 {r.sat(0)}")
    c = r.counts()
    check(fails, "ev-ptrmove", c == (2, 1, 1, 0), f"events {c}, expected (2, 1, 1, 0): CTRL clicks without typing")
    check(fails, "nt-untouched", r.nt() == vram0[NT:NT + COLS * ROWS], "name table unchanged")


def key_checks(syms, fails):
    print("keys:")
    # RIGHT (row 8 bit 7) held 20 frames, then DOWN (bit 6) 10 frames.
    r = Run(syms, [(5, "key_down 8 0x80"), (20, "key_up 8 0x80"),
                   (5, "key_down 8 0x40"), (10, "key_up 8 0x40"), (5, "")], "cursor")
    # Injection lands within a frame either way of the step, so the ROM
    # counts the frames it saw each key held and the ramp is recomputed
    # for that count: the arithmetic is exact, the hold length is read.
    hx, hy = r.peek("HeldX"), r.peek("HeldY")
    want = (120 + ramp(hx), 90 + ramp(hy))
    check(fails, "cursor-ramp", r.ptr() == want and 19 <= hx <= 21 and 9 <= hy <= 11,
          f"pointer {r.ptr()}, expected {want} for {hx} and {hy} frames held")
    c = r.counts()
    check(fails, "cursor-events", c[3] == 0 and c[0] == hx + hy, f"events {c}: {hx + hy} moves, no keys")

    # A (row 2 bit 6) tapped for 3 frames, SHIFT+1 (row 6 bit 0, row 0 bit 1)
    # for 3 frames, SPACE (row 8 bit 0) as text for 5 frames.
    r = Run(syms, [(5, "key_down 2 0x40"), (3, "key_up 2 0x40"),
                   (5, "key_down 6 0x01; key_down 0 0x02"), (3, "key_up 0 0x02; key_up 6 0x01"),
                   (5, "key_down 8 0x01"), (5, "key_up 8 0x01"), (5, "")], "keys")
    c = r.counts()
    check(fails, "key-events", c[3] == 3 and c[1] == 0 and c[2] == 0,
          f"events {c}: 3 keys, no button events")
    status = r.nt()[STATROW * COLS:STATROW * COLS + 4]
    check(fails, "status-echo", status == bytes(c | 0x80 for c in b"A!  "), f"status row {status!r}, inverted bank")
    check(fails, "last-key", r.peek("LastKey") == ord(" "), f"last key {r.peek('LastKey')}")

    # Held for 30 frames: one press, one repeat at 20, then every 3.
    r = Run(syms, [(5, "key_down 3 0x01"), (30, "key_up 3 0x01"), (5, "")], "repeat")
    c = r.counts()
    held = r.peek("KbdHeld")
    want = 1 + (0 if held < 20 else 1 + (held - 20) // 3)
    check(fails, "key-repeat", c[3] == want and 29 <= held <= 31, f"events {c}: expected {want} keys for {held} frames held")
    check(fails, "repeat-echo", r.nt()[STATROW * COLS:STATROW * COLS + 5] == bytes([ord("C") | 0x80] * 5),
          f"status row {r.nt()[STATROW * COLS:STATROW * COLS + 6]!r}")


STATROW = 23


def heap_walk(r, base, end):
    out, p = [], base
    while p < end:
        size = r.peek16_at(p)
        out.append((p, size, r.ram[p + 2 - WORK], r.ram[p + 3 - WORK]))
        p += 4 + size
    return out


def test_build_checks(tsyms, fails):
    """The correctness subjects run at boot in the TEST build and leave
    records in RAM; this reads them back. The model is zxtest.py's
    heap_checks, calendar_checks and BStoreTest."""
    import datetime
    print("test build:")
    page2_size = max(0, tsyms["RomEnd"] - 0x8000)
    dump_page2 = (f'set f [open $::out/page2.bin wb]; puts -nonewline $f '
                  f'[debug read_block memory 32768 {page2_size}]; close $f')
    # The read trap armed before boot for TestTapeHeld (lf-1576)
    r = Run(tsyms, [(60, dump_page2)], "subjects", rom=TROM, setup=[tape_held_tcl(tsyms)])
    page2 = open(os.path.join(OUT, "subjects", "page2.bin"), "rb").read()
    expected_page2 = open(TROM, "rb").read()[0x4000:0x4000 + page2_size]
    check(fails, "rom-page2", page2 == expected_page2,
          f"{page2_size} cartridge bytes at $8000, crc32 {zlib.crc32(page2):08x}, "
          f"expected {zlib.crc32(expected_page2):08x}")
    check(fails, "subjects-ran", r.peek("TestDone") == 1, "TestDone flag")
    tape_counts = b"".join(bytes((carry,)) + count.to_bytes(2, "little")
                           for carry, count in ((0, 256), (0, 0), (1, 0),
                                                (0, 64), (0, 192), (0, 0), (1, 0)))
    check(fails, "tape-buffer", r.bytes("TtResults", 21) == tape_counts
          and r.bytes("NoteBuf", 256) == bytes((-i) % 256 for i in range(256)),
          "full/short writes, partial reads, EOF and invalid/closed handles; 256 pattern bytes")
    # TestTapeHeld (lf-1576): ALPHA from the tape (two blocks), ALPHA
    # again from the buffer (none), BETA from the tape, ALPHA from the
    # tape (BETA was in the buffer), a scribbled buffer byte sends ALPHA
    # to the tape, NwStartFull drops the flag and the open after it finds
    # the tape run out: nine blocks asked for and no more (the trap's
    # breakpoint went with the ninth; TestTapeBuffer's write open takes
    # the buffer later), the tape empty, the last pair carry and
    # STERR_NOTFOUND.
    held = r.bytes("TthResults", 14)
    reads = r.log.count("tape block:")
    import re
    left = [int(m.group(1)) for m in re.finditer(r"tape block: .*, (\d+) left", r.log)]
    check(fails, "tape-held", held == bytes((0, 1) * 5 + (0, 0) + (1, tsyms["STERR_NOTFOUND"]))
          and reads == 9 and left[-1:] == [0] and r.peek("TapeKeep") == 0 and r.peek("TapeMode") == 0,
          f"pairs {held.hex()}, {reads} blocks asked for, {left[-1:]} left, TapeKeep {r.peek('TapeKeep')}")
    backend = 5 if EXT else 1
    saved = bytes((0x4D, SET_VERSION, 2, 0, 1, 1, 1, 1))
    default = bytes((0x4D, SET_VERSION, 1, 0, backend, 1, 1, 1))
    check(fails, "settings-roundtrip", r.bytes("TsetResults", 18) == (b"\0" + saved) * 2,
          "SetSave, clear record, SetLoad: " + r.bytes("TsetResults", 18).hex())
    check(fails, "settings-headers", r.bytes("TsetResults", 36)[18:] == (b"\1" + default) * 2,
          "wrong magic and version both return carry and defaults")
    check(fails, "settings-apply", r.peek("AccelPtr", 2) == tsyms["AccelTabs"] + 10,
          "fast ramp selected")
    # every icon byte 255: present clamps to 1, x to 30, y to the lowest row a slot fits
    applied = bytes((1, 1, 2, 2, 3, 1, 2, 3, 5, 7, 2, 3, 5, 7, 11, 13, 243)) + default + bytes((1, 30, 20)) * 6 + b"\1"
    check(fails, "settings-input", r.bytes("TsetApplied", 44) == applied,
          "three ramps, Y negation on/off, invalid payload, icons and WRAP clamped: " + r.bytes("TsetApplied", 44).hex())
    check(fails, "settings-backend", r.peek("StBackend") == 1,
          "save restores selected RAM backend, including on disk")
    parsed = r.bytes("CmdBuf", 120)
    expected_fcb = (b"NOTE       ", b"NOTE    TXT", b"ABCDEFGHXYZ")
    check(fails, "disk-83-names", all(parsed[i * 12] == 0 and parsed[i * 12 + 1:i * 12 + 12] == expected
          for i, expected in enumerate(expected_fcb)) and all(parsed[i * 12] == 1 for i in range(3, 10)),
          "3 valid 8.3 names uppercased/padded; 7 empty, overlong, wildcard or path names rejected")


    # heap: three blocks split off exactly, a free returns the block
    # untouched, freeing by owner coalesces everything into one piece
    base, end = tsyms["HeapBase"], r.peek("HeapEnd", 2)
    ptrs = [r.peek16_at(tsyms["ThPtr"] + i * 2) for i in range(3)]
    stats = [(r.peek16_at(tsyms["ThStat"] + i * 4), r.peek16_at(tsyms["ThStat"] + i * 4 + 2)) for i in range(3)]
    blocks = heap_walk(r, base, end)
    A, B, C = 48, 32, 24            # 137 bytes of TEST heap behind a disk ROM (lf-1624)
    check(fails, "heap-split", ptrs == [base + 4, base + 4 + A + 4, base + 4 + A + 4 + B + 4],
          f"blocks at {[hex(p) for p in ptrs]}")
    # The first block, owner $10, is never freed; the free by owner takes
    # $12 and coalesces its neighbours into one piece. The walk happens
    # after TestApp, which took three bytes for the calendar's state.
    total = end - base - 4
    check(fails, "heap-stat", stats[0][0] == total - A - B - C - 12 and stats[1][0] == stats[0][0] + B
          and stats[2] == (total - A - 4, total - A - 4),
          f"free/biggest after alloc {stats[0]}, after free {stats[1]}, after free by owner {stats[2]}; heap {total}")
    check(fails, "heap-coalesce", len(blocks) == 3 and blocks[0][1:] == (A, 1, 0x10) and blocks[1][1:] == (3, 1, 0x10)
          and blocks[2] == (base + A + 4 + 7, total - A - 4 - 7, 0, 0),
          f"{len(blocks)} blocks: {blocks[:3]}")

    # calendar: 1,200 months against Python's calendar
    months = r.ram[tsyms["TcMonths"] - WORK:tsyms["TcMonths"] - WORK + 2400]
    wrong = []
    for year in range(1980, 2080):
        for month in range(12):
            i = ((year - 1980) * 12 + month) * 2
            first = datetime.date(year, month + 1, 1)
            nxt = datetime.date(year + 1, 1, 1) if month == 11 else datetime.date(year, month + 2, 1)
            if months[i] != first.weekday() or months[i + 1] != (nxt - first).days:
                wrong.append((year, month + 1, months[i], first.weekday(), months[i + 1], (nxt - first).days))
    check(fails, "cal-months", not wrong, f"1200 months, {len(wrong)} wrong {wrong[:3]}")
    grid = r.ram[tsyms["TcGrid"] - WORK:tsyms["TcGrid"] - WORK + 9 + 6 * 21]
    head = grid[:8]
    weeks = [grid[9 + w * 21:9 + w * 21 + 20] for w in range(6)]
    want = [b"                1  2", b" 3  4  5  6  7  8  9", b"10 11 12 13 14 15 16",
            b"17 18 19 20 21 22 23", b"24 25 26 27 28 29 30", b"31                  "]
    check(fails, "cal-grid", head == b"AUG 2026" and weeks == want, f"{head!r} {weeks[0]!r} .. {weeks[5]!r}")
    sel = r.ram[tsyms["TcSel"] - WORK:tsyms["TcSel"] - WORK + 9]
    check(fails, "cal-walk", tuple(sel) == (46, 6, 31, 46, 7, 1, 46, 8, 1),
          f"back from 1 Aug {tuple(sel[:3])}, ENTER {tuple(sel[3:6])}, midnight on the 31st {tuple(sel[6:])}")
    step = tuple(r.ram[tsyms["TcStep"] - WORK:tsyms["TcStep"] - WORK + 15])
    want = (0, 1, 29, 1, 1, 28, 0, 11, 28, 0, 0, 5, 99, 11, 31)
    check(fails, "cal-step", step == want, f"month/year steps {step}, expected {want}")

    # storage: 64 bytes round trip, four files, a fifth refused, a delete
    st = {k: r.peek(k, n) for k, n in (("TsWrote", 2), ("TsRead", 2), ("TsBad", 1), ("TsErrCode", 1),
                                        ("TsDirN", 1), ("TsFull", 1), ("TsDel", 1), ("TsDirAfter", 1))}
    check(fails, "store-rw", st["TsWrote"] == 64 and st["TsRead"] == 64 and st["TsBad"] == 0 and st["TsErrCode"] == 0,
          f"wrote {st['TsWrote']}, read {st['TsRead']}, {st['TsBad']} wrong, err {st['TsErrCode']}")
    # four files in RAM and the fifth refused; on a disk the fifth is
    # created too, so after the delete a fourth entry is still there
    disk = r.peek("SetDevice") == 5
    want_dir = (4, 0, 0, 0) if disk else (4, 8, 0, 1)
    got_dir = (st["TsDirN"], st["TsFull"], st["TsDel"], st["TsDirAfter"])
    check(fails, "store-dir", got_dir == want_dir,
          f"{'disk' if disk else 'RAM'}: {st['TsDirN']} files, fifth open err {st['TsFull']}, delete {st['TsDel']}, "
          f"fourth entry after delete {'gone' if st['TsDirAfter'] else 'present'}; expected {want_dir}")
    if disk:
        files = read_disk_image(DISK)
        names = sorted(files)
        check(fails, "store-disk", names == ["NOTE1", "NOTE3", "NOTE4", "SETTINGS"] and files["SETTINGS"] == set_record(2, 0, 1),
              f"on the image: {[(n, len(files[n])) for n in names]}")

    # app model: the calendar's state saved and loaded back
    check(fails, "app-desc", r.peek("TaDesc", 2) == tsyms["AppCal"], f"AppAt -> ${r.peek('TaDesc', 2):04X}")
    stt = r.ram[tsyms["TaState"] - WORK:tsyms["TaState"] - WORK + 6]
    check(fails, "app-swap", tuple(stt) == (46, 7, 30, 46, 7, 30), f"after init {tuple(stt[:3])}, after load {tuple(stt[3:])}")

    # hit testing on the cell grid
    hits = tuple(r.ram[tsyms["ThitRes"] - WORK:tsyms["ThitRes"] - WORK + 5])
    check(fails, "hit-table", hits == (4, 5, 0, 0, 6), f"bar, desktop, status, off edge, open drop: {hits}, expected (4, 5, 0, 0, 6)")


def menu_defs(syms):
    """The menu definitions read out of the ROM, so the oracle paints
    from the same data the ROM does."""
    rom = open(ROM, "rb").read()
    defs = []
    p = syms["MenuDefs"] - ROMBASE
    for _ in range(syms["MNCOUNT"]):
        col, width, dropw, count = rom[p:p + 4]
        ip = int.from_bytes(rom[p + 4:p + 6], "little") - ROMBASE
        items = []
        for _ in range(count):
            e = rom.index(b"\0", ip)
            items.append(rom[ip:e])
            ip = e + 1
        defs.append((col, width, dropw, items))
        p += 6
    return defs


def menu_open_nt(defs, nt0, menu):
    """The screen with menu `menu` (one based) open over nt0: its title
    inverted on the bar, one row a item under it, nudged in from the
    right edge when the drop would run off it."""
    col, width, dropw, items = defs[menu - 1]
    nt = bytearray(nt0)
    for c in range(col, col + width):
        nt[c] ^= 0x80
    x = min(col, COLS - dropw)
    for i, item in enumerate(items):
        row = (1 + i) * COLS
        nt[row + x:row + x + dropw] = (b" " + item).ljust(dropw)
    return bytes(nt)


def dim_letters(syms):
    """The ROM's DimLetters: each grey letter's T_DIM code, as LoadDim
    numbers them (lf-1549)."""
    rom = open(ROM, "rb").read()
    p = syms["DimLetters"] - ROMBASE
    return {c: syms["T_DIM"] + i for i, c in enumerate(rom[p:p + syms["DIMCOUNT"]])}


def menu_dim_nt(nt, defs, menu, dim, codes):
    """menu_open_nt's screen with the items whose indexes are in `dim`
    painted grey: their letters replaced by the T_DIM codes."""
    col, width, dropw, items = defs[menu - 1]
    x = min(col, COLS - dropw)
    nt = bytearray(nt)
    for i in dim:
        at = (1 + i) * COLS + x + 1
        nt[at:at + len(items[i])] = bytes(codes.get(c, c) for c in items[i])
    return bytes(nt)


def menu_checks(syms, fails, vram0):
    """A pull down: opened from the bar, painted over the desktop with
    the title inverted, closed by a pick or a press elsewhere with the
    cells underneath put back exactly."""
    print("menus:")
    defs = menu_defs(syms)
    nt0 = vram0[NT:NT + COLS * ROWS]

    def press_at(x, y):
        return [(5, f"debug write memory {syms['PtrX']} {x}; debug write memory {syms['PtrY']} {y}; "
                    f"debug write memory {syms['EvLastX']} {x}; debug write memory {syms['EvLastY']} {y}"),
                (5, "key_down 6 0x02"), (5, "key_up 6 0x02")]

    def expected_open(menu):
        return menu_open_nt(defs, nt0, menu)

    # FILE, title at column 10: a press at x 88 is cell 11
    r = Run(syms, press_at(88, 3) + [(10, "")], "menu-open")
    check(fails, "menu-open", r.peek("MenuOpen") == 2 and r.nt() == expected_open(2),
          f"MenuOpen {r.peek('MenuOpen')}, name table crc32 {zlib.crc32(r.nt()):08x}, "
          f"expected {zlib.crc32(expected_open(2)):08x}")
    # MSX DESK, at the left edge, and HELP, whose drop is nudged in from the right
    r = Run(syms, press_at(8, 3) + [(10, "")], "menu-open-1")
    check(fails, "menu-open-1", r.peek("MenuOpen") == 1 and r.nt() == expected_open(1),
          f"MenuOpen {r.peek('MenuOpen')}, crc32 {zlib.crc32(r.nt()):08x}")
    r = Run(syms, press_at(228, 3) + [(10, "")], "menu-open-5")
    check(fails, "menu-open-5", r.peek("MenuOpen") == 5 and r.nt() == expected_open(5),
          f"MenuOpen {r.peek('MenuOpen')}, crc32 {zlib.crc32(r.nt()):08x}")
    # open FILE, then pick SAVE, the third item, on row 3
    r = Run(syms, press_at(88, 3) + press_at(96, 27) + [(10, "")], "menu-pick")
    check(fails, "menu-pick", (r.peek("MenuPick"), r.peek("MnLastMenu"), r.peek("MenuOpen")) == (2, 2, 0),
          f"pick {r.peek('MenuPick')} from menu {r.peek('MnLastMenu')}, open {r.peek('MenuOpen')}")
    check(fails, "menu-restore", r.nt() == nt0, f"name table crc32 {zlib.crc32(r.nt()):08x} after the pick, "
          f"boot {zlib.crc32(nt0):08x}")
    # open VIEW, press on the desktop away from it: no pick, put back
    r = Run(syms, press_at(180, 3) + press_at(40, 120) + [(10, "")], "menu-away")
    check(fails, "menu-away", (r.peek("MenuPick"), r.peek("MenuOpen"), r.peek("LastHit")) == (0xFF, 0, 4)
          and r.nt() == nt0,
          f"pick {r.peek('MenuPick')}, open {r.peek('MenuOpen')}, last hit {r.peek('LastHit')} (the bar press), "
          f"crc32 {zlib.crc32(r.nt()):08x}")


# ---- windows: a Python compositor as the oracle
T_LEFT, T_RIGHT, T_BOTTOM, T_BL, T_BR, T_CLOSE = 0x82, 0x83, 0x84, 0x85, 0x86, 0x87
CAL_W, CAL_H, ABOUT_W, ABOUT_H = 23, 10, 18, 5
ABOUT_TEXT = [b"MSX DESK", b"AFTER ZX DESK BY", b"DAMIAN COOPER"]


def window_buffer(w, h, title, front, lines):
    """The frame as WinDraw composes it, then the application's rows:
    a list of (row, col, bytes, inverted)."""
    fill = 0xA0 if front else 0x20
    buf = bytearray([T_CLOSE] + [fill] * (w - 1))
    for i, ch in enumerate(title[:w - 1]):
        buf[1 + i] = ch | (0x80 if front else 0)
    for _ in range(h - 2):
        buf += bytes([T_LEFT]) + b" " * (w - 2) + bytes([T_RIGHT])
    buf += bytes([T_BL]) + bytes([T_BOTTOM]) * (w - 2) + bytes([T_BR])
    for row, col, text, inv in lines:
        if not 0 < row < h - 1 or not 0 <= col < w - 1:
            continue
        for i, ch in enumerate(text[:w - 1 - col]):
            buf[row * w + col + i] = ch | (0x80 if inv else 0)
    total = next((col for row, col, _, _ in lines if row == -2), 16)
    if (title == b"NOTEPAD" or any(row == -1 for row, _, _, _ in lines)) and h - 2 < total:
        top = next((col for row, col, _, _ in lines if row == -1), 0)
        thumb = 2 + top * max(0, h - 5) // (total - (h - 2))
        for row in range(1, h - 1):
            buf[row * w + w - 1] = (ord('^') if row == 1 else ord('v') if row == h - 2
                                     else 0xA0 if row == thumb else ord('|'))
    return bytes(buf)


def calendar_lines(year, month, sel):
    import calendar
    lines = [(1, 1, f"{calendar.month_abbr[month].upper()} {year}".encode(), False),
             (2, 1, b"MO TU WE TH FR SA SU", False)]
    first, length = calendar.monthrange(year, month)
    cells = [b"  "] * first + [f"{d:2d}".encode() for d in range(1, length + 1)]
    cells += [b"  "] * (42 - len(cells))
    for w in range(6):
        lines.append((3 + w, 1, b" ".join(cells[w * 7:w * 7 + 7]), False))
    idx = first + sel - 1
    lines.append((3 + idx // 7, 1 + (idx % 7) * 3, f"{sel:2d}".encode(), True))
    return lines


def compose(nt0, windows):
    """windows back to front: (x, y, w, h, title, lines); the last is front."""
    nt = bytearray(nt0)
    for i, (x, y, w, h, title, lines) in enumerate(windows):
        buf = window_buffer(w, h, title, i == len(windows) - 1, lines)
        for r in range(h):
            nt[(y + r) * COLS + x:(y + r) * COLS + x + w] = buf[r * w:(r + 1) * w]
    return bytes(nt)


def cal_win(x, y, sel=1, year=1980, month=1):
    return (x, y, CAL_W, CAL_H, b"CALENDAR", calendar_lines(year, month, sel))


KEYS_TEXT = [b"GRAPH +", b"N NEW NOTE", b"O OPEN", b"S SAVE", b"V SAVE AS", b"R PRINT", b"W CLOSE",
             b"E CUT", b"Y COPY", b"P PASTE", b"U UNDO", b"SELECT MARK"]
KEYS_TEXT2 = [b"X NEXT WINDOW", b"C CASCADE", b"T TILE", b"K CLOCK", b"L CALENDAR", b"F COMMANDER",
              b"G SETTINGS", b"I ABOUT", b"D DESKTOP", b"HOME ROW START", b"CALENDAR:", b", . MONTH", b"< > YEAR"]
KEYS_X, KEYS_Y, KEYS_W, KEYS_H, KEYS_COL2 = 2, 4, 28, 16, 13     # two columns: 20 GRAPH keys no longer fit one; 28 for HOME ROW START


def keys_win(x, y):
    return (x, y, KEYS_W, KEYS_H, b"KEYS", [(1 + i, 1, t, False) for i, t in enumerate(KEYS_TEXT)]
            + [(1 + i, KEYS_COL2, t, False) for i, t in enumerate(KEYS_TEXT2)])


def about_win(x, y):
    return (x, y, ABOUT_W, ABOUT_H, b"ABOUT", [(1 + i, 1, t, False) for i, t in enumerate(ABOUT_TEXT)])


def window_checks(syms, fails, vram0):
    print("windows:")
    nt0 = vram0[NT:NT + COLS * ROWS]

    def press_at(x, y, hold=5):
        return [(5, f"debug write memory {syms['PtrX']} {x}; debug write memory {syms['PtrY']} {y}; "
                    f"debug write memory {syms['EvLastX']} {x}; debug write memory {syms['EvLastY']} {y}"),
                (5, "key_down 6 0x02"), (hold, "key_up 6 0x02")]

    open_cal = press_at(180, 3) + press_at(188, 19)     # VIEW, then CALENDAR on row 2
    open_about = press_at(8, 3) + press_at(16, 11)      # MSX DESK, then ABOUT on row 1

    def rec(r, slot):
        base = syms["WndTab"] + slot * 15
        return tuple(r.ram[base - WORK:base - WORK + 4])

    r = Run(syms, open_cal + [(10, "")], "win-cal")
    want = compose(nt0, [cal_win(4, 4)])
    check(fails, "win-cal", r.peek("WndCount") == 1 and r.nt() == want,
          f"{r.peek('WndCount')} window, crc32 {zlib.crc32(r.nt()):08x}, expected {zlib.crc32(want):08x}")

    r = Run(syms, open_cal + open_about + [(10, "")], "win-two")
    want = compose(nt0, [cal_win(4, 4), about_win(10, 13)])
    z = tuple(r.ram[syms["WndZ"] - WORK:syms["WndZ"] - WORK + 2])
    check(fails, "win-two", r.peek("WndCount") == 2 and z == (1, 0) and r.nt() == want,
          f"{r.peek('WndCount')} windows, z {z}, crc32 {zlib.crc32(r.nt()):08x}, expected {zlib.crc32(want):08x}")

    # a press on the calendar's title raises it; dragged two cells right
    # and one down with the mouse, button held through CTRL
    drag = [(10, "plug joyporta mouse"), (10, "exec xdotool mousemove 300 200"),
            (5, f"debug write memory {syms['PtrX']} 50; debug write memory {syms['PtrY']} 35; "
                f"debug write memory {syms['EvLastX']} 50; debug write memory {syms['EvLastY']} 35"),
            (5, "key_down 6 0x02"), (5, "mouse_move 32 16"), (10, "key_up 6 0x02"), (10, "")]
    r = Run(syms, open_cal + open_about + drag, "win-drag")
    want = compose(nt0, [about_win(10, 13), cal_win(6, 5)])
    z = tuple(r.ram[syms["WndZ"] - WORK:syms["WndZ"] - WORK + 2])
    check(fails, "win-drag", z == (0, 1) and rec(r, 0)[:2] == (6, 5) and r.nt() == want,
          f"z {z}, calendar at {rec(r, 0)[:2]}, expected (6, 5), crc32 {zlib.crc32(r.nt()):08x}, "
          f"expected {zlib.crc32(want):08x}")
    check(fails, "drag-frames", r.peek("Dropped", 2) == 0 and r.peek("Frames", 2) > 60,
          f"{r.peek('Frames', 2)} frames, {r.peek('Dropped', 2)} dropped")

    # the close box of the front window
    r = Run(syms, open_cal + open_about + drag + press_at(50, 42) + [(10, "")], "win-close")
    want = compose(nt0, [about_win(10, 13)])
    used = [b for b in heap_walk(r, syms["HeapBase"], r.peek("HeapEnd", 2)) if b[2]]
    check(fails, "win-close", r.peek("WndCount") == 1 and r.nt() == want,
          f"{r.peek('WndCount')} window, crc32 {zlib.crc32(r.nt()):08x}, expected {zlib.crc32(want):08x}")
    check(fails, "close-heap", [b[3] for b in used] == [0x11] and used[0][1] == ABOUT_W * ABOUT_H,
          f"used blocks {[(b[1], hex(b[3])) for b in used]}: the about window's buffer only")

    # SHIFT+RIGHT moves the selection, ENTER makes it today
    keys = [(5, "key_down 6 0x01; key_down 8 0x80"), (3, "key_up 8 0x80; key_up 6 0x01"),
            (5, "key_down 7 0x80"), (3, "key_up 7 0x80"), (10, "")]
    r = Run(syms, open_cal + keys, "win-keys")
    want = compose(nt0, [cal_win(4, 4, sel=2)])
    today = tuple(r.ram[syms["TodayY"] - WORK:syms["TodayY"] - WORK + 3])
    check(fails, "win-keys", r.peek("CalSel") == 2 and today == (0, 0, 2) and r.nt() == want,
          f"selection {r.peek('CalSel')}, today {today}, crc32 {zlib.crc32(r.nt()):08x}, expected {zlib.crc32(want):08x}")

    # full stop a month on, SHIFT+full stop (>) a year on: February 1981
    keys = [(5, "key_down 2 0x08"), (3, "key_up 2 0x08"),
            (5, "key_down 6 0x01; key_down 2 0x08"), (3, "key_up 2 0x08; key_up 6 0x01"), (10, "")]
    r = Run(syms, open_cal + keys, "win-step")
    want = compose(nt0, [cal_win(4, 4, year=1981, month=2)])
    got = tuple(r.ram[syms["CalYear"] - WORK:syms["CalYear"] - WORK + 3])
    check(fails, "win-step", got == (1, 1, 1) and r.nt() == want,
          f"calendar {got}, crc32 {zlib.crc32(r.nt()):08x}, expected {zlib.crc32(want):08x}")

    # GRAPH shortcuts: L calendar, K clock, X brings the calendar back to
    # the front, W closes it and leaves the clock
    def graph(row, bit, hold=3):
        return [(5, f"key_down 6 0x04; key_down {row} {bit:#04x}"), (hold, f"key_up {row} {bit:#04x}; key_up 6 0x04")]
    r = Run(syms, graph(4, 0x02) + graph(4, 0x01) + graph(5, 0x20) + [(5, "")], "sc-next")
    z = tuple(r.ram[syms["WndZ"] - WORK:syms["WndZ"] - WORK + 2])
    check(fails, "sc-next", r.peek("WndCount") == 2 and z == (0, 1) and r.peek("WinApp", 2) == syms["AppCal"],
          f"{r.peek('WndCount')} windows, z {z}, front ${r.peek('WinApp', 2):04X}; expected calendar (0, 1)")
    r = Run(syms, graph(4, 0x02) + graph(4, 0x01) + graph(5, 0x20) + graph(5, 0x10) + [(5, "")], "sc-close")
    check(fails, "sc-close", r.peek("WndCount") == 1 and r.peek("WinApp", 2) == syms["AppClock"]
          and r.peek("StatCol") == 0,
          f"{r.peek('WndCount')} window, front ${r.peek('WinApp', 2):04X}, status echoes {r.peek('StatCol')}; "
          f"expected the clock and no echo")
    # held well past the repeat delay, GRAPH+N opens one notepad
    r = Run(syms, graph(4, 0x08, hold=60) + [(5, "")], "sc-repeat")
    check(fails, "sc-repeat", r.peek("WndCount") == 1 and r.peek("WinApp", 2) == syms["AppNote"],
          f"{r.peek('WndCount')} windows after holding GRAPH+N 60 frames")

    # HELP, KEYS opens the list
    r = Run(syms, press_at(228, 3) + press_at(204, 11) + [(10, "")], "keys-win")
    want = compose(nt0, [keys_win(KEYS_X, KEYS_Y)])
    check(fails, "keys-win", r.peek("WndCount") == 1 and r.nt() == want,
          f"{r.peek('WndCount')} window, crc32 {zlib.crc32(r.nt()):08x}, expected {zlib.crc32(want):08x}")


# ---- notepad and clock
NOTE_W, NOTE_H, CLK_W, CLK_H = 16, 3 + 6, 8, 3


def note_win(x, y, rows, cx, cy, top=0, title=b"NOTEPAD"):
    lines = [(1 + i, 1, (rows[top + i] if top + i < len(rows) else b"").ljust(14), False) for i in range(7)]
    # Nonpainting row carries the viewport origin for the frame oracle.
    lines.append((-1, top, b"", False))
    lines.append((1 + cy - top, 1 + cx, bytes([rows[cy][cx] if cx < len(rows[cy]) else 0x20]), True))
    return (x, y, NOTE_W, NOTE_H, title, lines)


def clock_win(x, y, h, m, field=0):
    text = f" {h:02d}:{m:02d}".encode()
    lines = [(1, 1, text, False), (1, 2 + field * 3, text[1 + field * 3:3 + field * 3], True)]
    return (x, y, CLK_W, CLK_H, b"CLOCK", lines)


def clock_model(frames, hz50):
    """The ROM's second counting in Python: base frames a second plus a
    hundredths accumulator, from noon."""
    base, add = (50, 16) if hz50 else (59, 92)
    need, frac, count, secs = base, 0, 0, 0
    for _ in range(frames):
        count += 1
        if count == need:
            count = 0
            frac += add
            need = base + 1 if frac >= 100 else base
            frac %= 100
            secs += 1
    return secs


def app_checks(syms, fails, vram0):
    print("notepad and clock:")
    nt0 = vram0[NT:NT + COLS * ROWS]

    def press_at(x, y, hold=5):
        return [(5, f"debug write memory {syms['PtrX']} {x}; debug write memory {syms['PtrY']} {y}; "
                    f"debug write memory {syms['EvLastX']} {x}; debug write memory {syms['EvLastY']} {y}"),
                (5, "key_down 6 0x02"), (hold, "key_up 6 0x02")]

    def tap(row, mask, shift=False):
        down = f"key_down {row} {mask:#x}" + ("; key_down 6 0x01" if shift else "")
        up = f"key_up {row} {mask:#x}" + ("; key_up 6 0x01" if shift else "")
        return [(3, down), (3, up)]

    file_new = press_at(88, 3) + press_at(96, 11)       # FILE, NEW on row 1
    file_open = press_at(88, 3) + press_at(96, 19)      # FILE, OPEN on row 2
    file_save = press_at(88, 3) + press_at(96, 27)      # FILE, SAVE on row 3
    view_clock = press_at(180, 3) + press_at(188, 11)   # VIEW, CLOCK on row 1
    H, I, X, ENTER, BS = (3, 0x20), (3, 0x40), (5, 0x20), (7, 0x80), (7, 0x20)

    # type HI, ENTER, X, then backspace over the X
    r = Run(syms, file_new + tap(*H) + tap(*I) + tap(*ENTER) + tap(*X) + tap(*BS) + [(10, "")], "note-type")
    buf = r.bytes("NoteBuf", 256)
    rows = [buf[i * 16:i * 16 + 14] for i in range(16)]
    want = compose(nt0, [note_win(8, 6, rows, 0, 1)])
    check(fails, "note-type", rows[0] == b"HI".ljust(14) and rows[1] == b" " * 14
          and (r.peek("NoteCX"), r.peek("NoteCY")) == (0, 1) and r.nt() == want,
          f"rows {rows[0]!r} {rows[1]!r}, cursor ({r.peek('NoteCX')}, {r.peek('NoteCY')}), "
          f"crc32 {zlib.crc32(r.nt()):08x}, expected {zlib.crc32(want):08x}")

    # SPACE must type into the focused note even with the pointer over its body.
    park = (f"debug write memory {syms['PtrX']} 100; debug write memory {syms['PtrY']} 70; "
            f"debug write memory {syms['EvLastX']} 100; debug write memory {syms['EvLastY']} 70")
    r = Run(syms, file_new + [(5, park)] + tap(*H) + tap(8, 0x01) + tap(*I) + [(10, "")], "note-space")
    rows = [b"H I"] + [b""] * 15
    want = compose(nt0, [note_win(8, 6, rows, 3, 0)])
    check(fails, "note-space", r.bytes("NoteBuf", 14) == b"H I".ljust(14)
          and (r.peek("NoteCX"), r.peek("NoteCY")) == (3, 0) and r.nt() == want,
          f"row {r.bytes('NoteBuf', 14)!r}, cursor {r.peek('NoteCX')}, "
          f"crc32 {zlib.crc32(r.nt()):08x}, expected {zlib.crc32(want):08x}")

    # Holding SPACE repeats text without grabbing or closing the window.
    r = Run(syms, file_new + [(5, park)] + tap(*H)
            + [(3, "key_down 8 0x01"), (30, "key_up 8 0x01")]
            + tap(*I) + [(10, "")], "note-space-repeat")
    want = compose(nt0, [note_win(8, 6, [b"H     I"] + [b""] * 15, 7, 0)])
    check(fails, "note-space-repeat", r.bytes("NoteBuf", 14) == b"H     I".ljust(14)
          and r.peek("NoteCX") == 7 and r.counts()[1:3] == (2, 2) and r.nt() == want,
          f"row {r.bytes('NoteBuf', 14)!r}, events {r.counts()}, "
          f"crc32 {zlib.crc32(r.nt()):08x}, expected {zlib.crc32(want):08x}")

    # save, type more, open: the file comes back over the document
    r = Run(syms, file_new + tap(*H) + tap(8, 0x01) + tap(*I) + file_save + input_note_name() + tap(*X) + tap(*X) + file_open + tap(7, 128) + [(10, "")], "note-file")
    buf = r.bytes("NoteBuf", 256)
    rows = [buf[i * 16:i * 16 + 14] for i in range(16)]
    ramdir = r.bytes("RamDir", 16)
    want = compose(nt0, [note_win(8, 6, rows, 0, 0, title=b"NOTE")])
    if EXT:
        files = read_disk_image(DISK)
        stored = "NOTE" in files and len(files["NOTE"]) == 256 and files["NOTE"][:16] == buf[:16]
        where = f"disk file NOTE {len(files.get('NOTE', b''))} bytes, {list(files)}"
    else:
        stored = ramdir[:5] == b"NOTE\0" and int.from_bytes(ramdir[13:15], "little") == 256 and ramdir[15] == 1
        where = f"RAM file {ramdir[:5]!r} {int.from_bytes(ramdir[13:15], 'little')} bytes"
    check(fails, "note-file", rows[0] == b"H I".ljust(14) and r.peek("NoteResult") == 0 and stored and r.nt() == want,
          f"row 0 {rows[0]!r} after save/type/open, result {r.peek('NoteResult')}, {where}")

    # the clock: opened, hours bumped, then run for 3100 frames
    r = Run(syms, view_clock + tap(8, 0x20, shift=True) + [(3100, "")], "clock")
    hz50 = bool(r.bios[0x2B] & 0x80)
    hms = (r.peek("ClkH"), r.peek("ClkM"), r.peek("ClkS"))
    want = compose(nt0, [clock_win(18, 3, hms[0], hms[1])])
    check(fails, "clock-face", hms[0] == 13 and r.nt() == want,
          f"{hms[0]:02d}:{hms[1]:02d}:{hms[2]:02d} on a {'50' if hz50 else '60'} Hz machine, "
          f"crc32 {zlib.crc32(r.nt()):08x}, expected {zlib.crc32(want):08x}")
    # drift of the arithmetic against the true rate, an hour of it
    true_hz = 3579545 / (313 * 228) if hz50 else 3579545 / (262 * 228)
    frames_hour = round(true_hz * 3600)
    model_secs = clock_model(frames_hour, hz50)
    check(fails, "clock-rate", abs(model_secs - 3600) <= 1,
          f"an hour of {'PAL' if hz50 else 'NTSC'} interrupts ({frames_hour}) counts {model_secs} s")
    # and the ROM agrees with the model over the run: seconds since the set
    since_set = r.peek("IrqCnt", 2) - r.peek("ClkSetAt", 2)
    check(fails, "clock-count", hms[1] * 60 + hms[2] == clock_model(since_set, hz50),
          f"{since_set} interrupts since the set, {hms[1] * 60 + hms[2]} s counted, model {clock_model(since_set, hz50)}")


def delete_checks(syms, fails):
    """FILE > DELETE via UI, with complete directory/document comparisons."""
    def tap(row, mask):
        return [(5, f"key_down {row} {mask}"), (5, f"key_up {row} {mask}")]
    def press(x, y):
        return [(5, f"debug write memory {syms['PtrX']} {x}; debug write memory {syms['PtrY']} {y}; "
                    f"debug write memory {syms['EvLastX']} {x}; debug write memory {syms['EvLastY']} {y}")] + tap(6, 2)
    def menu(y):
        return press(88, 3) + press(96, y)
    enter, tab = tap(7, 128), tap(7, 8)
    document = b"H".ljust(14) + b"\0\0" + (b" "*14 + b"\0\0")*15
    other = b"unchanged"
    directory = bytearray(64)
    directory[:5] = b"OTHER"
    directory[13:16] = bytes([len(other), 0, 1])
    seed = [] if EXT else [(5, f"debug write_block memory {syms['RamDir']} [binary format H* {directory.hex()}]; "
                              f"debug write_block memory {syms['RamHeap']} [binary format H* {other.hex()}]")]
    def run(steps, name):
        return Run(syms, seed + steps + [(15, "")], name, files={"OTHER": other})
    base = menu(11) + tap(3, 32) + menu(27) + input_note_name()
    before = run(base, "del-before")
    original = open(DISK, "rb").read() if EXT else before.bytes("RamDir", 64)
    r = run(base + menu(51), "del-confirm")
    want = bytearray(before.nt())
    for y in range(8, 15):
        want[y*32+6:y*32+26] = bytes([160 if y == 11 else 32])*20
    for y, text in [(9, b"DELETE NOTE?"), (11, b"CANCEL"), (12, b"DELETE")]:
        want[y*32+7:y*32+7+len(text)] = bytes(c | (128 if y == 11 else 0) for c in text)
    check(fails, "del-confirm", r.nt() == want and r.peek("DgFocus") == 0
          and r.peek("DgOpenFlag") == 1, f"nametable crc32 {zlib.crc32(r.nt()):08x}")
    for name, answer in [("del-cancel", enter), ("del-note" if not EXT else "del-disk", tab+enter)]:
        r = run(base + menu(51) + answer, name)
        cancelled = name == "del-cancel"
        actual = open(DISK, "rb").read() if EXT else r.bytes("RamDir", 64)
        expected = bytearray(before.bytes("RamDir", 64))
        expected[31] = 0
        files_ok = (actual == original if cancelled else
                    read_disk_image(DISK) == {"OTHER": other} if EXT else
                    actual == expected and r.bytes("RamHeap", 1024) == before.bytes("RamHeap", 1024))
        check(fails, name, files_ok and r.bytes("NoteBuf", 256) == document
              and r.peek("WndCount") == 1 and r.peek("WinApp", 2) == syms["AppNote"]
              and r.peek("NoteModified") == (not cancelled) and r.peek("NoteEdited") == 1
              and r.peek("NoteSaved") == cancelled and r.peek("DgOpenFlag") == 0,
              f"directory crc32 {zlib.crc32(actual):08x}; document {zlib.crc32(r.bytes('NoteBuf', 256)):08x}; "
              f"modified {r.peek('NoteModified')}, saved {r.peek('NoteSaved')}")
    for prefix, suffix in [([], ""), (menu(11), "-new"), (menu(11)+menu(27)+input_note_name()+press(180, 3)+press(188, 11), "-clock")]:
        browse = run(prefix + menu(19), "del-browse"+suffix)
        r = run(prefix + menu(51), "del-picker"+suffix)
        check(fails, "del-picker"+suffix, r.nt() == browse.nt() and r.peek("CmdBrowse") == 1,
              f"nametable crc32 {zlib.crc32(r.nt()):08x}")
    # Failed deletion preserves the saved document and the full directory.
    fault = [(5, f"debug set_bp {syms['StDelete']} {{}} {{reg PC {syms['StNoDelete']}}}")]
    r = run(base + fault + menu(51) + tab + enter, "del-error")
    check(fails, "del-error", r.peek("DgOpenFlag") == 1 and r.peek("NoteSaved") == 1
          and r.peek("NoteModified") == 0 and r.bytes("NoteBuf",256) == document
          and (open(DISK,"rb").read() == original if EXT else r.bytes("RamDir",64) == original),
          f"document crc32 {zlib.crc32(r.bytes('NoteBuf',256)):08x}; saved flag retained")
    # Long 8.3 names use both existing message lines, within the save-under.
    longbase = menu(11) + tap(3,32) + menu(27) + input_note_name("LONGNAME.TXT")
    before = run(longbase, "del-long-before")
    r = run(longbase + menu(51) + enter, "del-long-cancel")
    check(fails, "del-long-cancel", r.nt() == before.nt() and r.peek("NoteSaved") == 1,
          f"restored nametable crc32 {zlib.crc32(r.nt()):08x}")
    r = run(longbase + menu(51) + tab + enter, "del-long")
    check(fails, "del-long", r.peek("NoteModified") == 1 and r.peek("NoteSaved") == 0
          and (read_disk_image(DISK) == {"OTHER":other} if EXT else r.bytes("RamDir",64)[15::16] == bytes([1,0,0,0])),
          "full 8.3 name deleted; other file retained")
    # Tape's registry uses StNoDelete even in builds without cassette I/O.
    tape = [(5, f"debug write memory {syms['StVecDelete']} {syms['StNoDelete'] & 255}; "
                f"debug write memory {syms['StVecDelete']+1} {syms['StNoDelete'] >> 8}; "
                f"debug write memory {syms['StBackend']} 2")]
    for prefix, suffix in [([], ""), (base, "-note")]:
        before = run(prefix + tape, "del-tape-before"+suffix)
        r = run(prefix + tape + menu(51), "del-tape"+suffix)
        check(fails, "del-tape"+suffix, r.peek("DgOpenFlag") == 1 and r.peek("DgCount") == 1
              and r.nt()[9*32+7:9*32+20] == b"NOT SUPPORTED"
              and r.bytes("RamDir",64) == before.bytes("RamDir",64)
              and r.bytes("NoteBuf",256) == before.bytes("NoteBuf",256)
              and r.peek("NoteModified") == before.peek("NoteModified"),
              f"nametable crc32 {zlib.crc32(r.nt()):08x}; directory unchanged")


def input_note_name(value="NOTE"):
    keys = [(2, 8) if c == "." else ((ord(c)-65+22)//8, 1 << ((ord(c)-65+22)%8)) for c in value]
    return sum(([(3, f"key_down {row} {mask}"), (3, f"key_up {row} {mask}")]
                for row, mask in keys + [(7, 128)]), [])


def open_ui_checks(syms, fails):
    """Own NOTE, typed/saved through UI; no directory or document fixtures."""
    def click(x, y):
        # Only position is deterministic; buttons go through the MSX mouse.
        return [(5, f"debug write memory {syms['PtrX']} {x}; debug write memory {syms['PtrY']} {y}; "
                    f"debug write memory {syms['EvLastX']} {x}; debug write memory {syms['EvLastY']} {y}"),
                (5, "exec xdotool mousedown 1"), (5, "exec xdotool mouseup 1")]
    def tap(row, mask):
        return [(5, f"key_down {row} {mask}"), (5, f"key_up {row} {mask}")]
    def menu(y):
        return click(88, 3) + click(96, y)
    document = b"H I".ljust(14) + b"\0\0" + b"X".ljust(14) + b"\0\0" + (b" "*14 + b"\0\0")*14
    typed = tap(3, 32) + tap(8, 1) + tap(3, 64) + tap(7, 128) + tap(5, 32)
    base = [(5, "plug joyporta mouse")] + menu(11) + typed + menu(27) + input_note_name()
    for closed in (False, True):
        edited = base + tap(5, 32)
        if closed:
            edited += click(66, 50) + click(60, 98)  # close, DISCARD
        opened = edited + menu(19)
        # With a notepad present the picker is clamped to x=2, y=4.
        x, y = (1, 3) if closed else (2, 4)
        for action in ("enter", "mouse"):
            name = f"open-ui-{'closed' if closed else 'existing'}-{action}"
            selection = click((x+1)*8+2, (y+2)*8+2)
            activate = tap(7, 128) if action == "enter" else click((x+2)*8+2, (y+10)*8+2)
            r = Run(syms, opened + selection + activate + [(10, "")], name, files={})
            stored = read_disk_image(DISK).get("NOTE") if EXT else r.bytes("RamHeap", 256)
            check(fails, name, r.peek("WndCount") == 1 and r.bytes("NoteBuf", 256) == document
                  and stored == document and r.peek("NoteModified") == 0 and r.peek("NoteSaved") == 1
                  and r.bytes("NoteName", 5) == b"NOTE\0" and r.peek("DgOpenFlag") == 0,
                  f"NOTE 256 bytes crc32 {zlib.crc32(r.bytes('NoteBuf', 256)):08x}, "
                  f"expected {zlib.crc32(document):08x}; windows {r.peek('WndCount')}")


CMD_HELP1, CMD_HELP2 = b"TAB PANE P PRN B BANK R LIST", b"ENTER OPEN C COPY D DELETE"
# a tape pane (lf-1575): its one row says which keys read from it, and
# with it active the second help row is the import's
CMD_HELP_TAPE, CMD_TAPE_HINT = b"I IMPORT NEXT A IMPORT ALL", b"I NEXT A ALL"


def cmd_layout(h, browse=False):
    """The Commander's rows in a window `h` high (lf-1949, CmdLayout):
    (file rows, status row, first help row, second help row), 0 for a
    help row that does not fit. The second is the picker's [OPEN] row
    and always there; the help rows go first as the window gets lower."""
    last = h - 2
    help1 = last - 1 if last >= 10 else 0
    help2 = last if browse or last >= 9 else 0
    status = min(max((help1 or help2 or last + 1) - 1, 3), 18)
    return status - 2, status, help1, help2


def cmd_top(selection, rows):
    """Upstream's CmdTop: the first file until the selection is past the
    rows, then the selection on the last row."""
    return max(0, selection - rows + 1)


def cmdwin(left, right, active=0, selection=0, status=b"READY", top=None, devs=None, x=1, y=3, w=30, h=12,
           other_top=0):
    """The two pane Commander as composed: device names over the panes
    (the boot backend and RAM unless said otherwise), the listings, the
    status and the help rows that fit `h` (cmd_layout)."""
    devs = devs or (b"DISK" if EXT else b"RAM", b"RAM")
    help2 = CMD_HELP_TAPE if devs[active] == b"TAPE" else CMD_HELP2
    rows, status_row, help1_row, help2_row = cmd_layout(h)
    lines = [(1, 1, devs[0], active == 0), (1, 16, devs[1], active == 1), (status_row, 1, status, False)]
    if help1_row:
        lines.append((help1_row, 1, CMD_HELP1, False))
    if help2_row:
        lines.append((help2_row, 1, help2, False))
    if top is None:
        top = cmd_top(selection, rows)
    for pane, names in enumerate((left, right)):
        start = top if pane == active else other_top
        names = names[start:start + rows]
        empty = CMD_TAPE_HINT.decode() if devs[pane] == b"TAPE" else "(EMPTY)"
        for i, name in enumerate(names or [empty]):
            lines.append((2 + i, 1 if pane == 0 else 16, name.encode(),
                          pane == active and i + start == selection))
    return (x, y, w, h, b"COMMANDER", lines)


def doc(name):
    """A 256 byte document whose first line is the name."""
    return name.encode().ljust(14) + b"\0\0" + (b" " * 14 + b"\0\0") * 15


def seed_ram_steps(syms, files):
    """The RAM backend's directory and chunks seeded with up to four files."""
    directory, data = bytearray(64), bytearray(1024)
    for i, (name, content) in enumerate(files.items()):
        assert i < 4 and len(content) <= 256
        directory[i * 16:i * 16 + len(name)] = name.encode()
        directory[i * 16 + 13:i * 16 + 15] = len(content).to_bytes(2, "little")
        directory[i * 16 + 15] = 1
        data[i * 256:i * 256 + len(content)] = content
    return [(5, f"debug write_block memory {syms['RamDir']} [binary format H* {directory.hex()}]; "
                f"debug write_block memory {syms['RamHeap']} [binary format H* {data.hex()}]")]


# ---- the bank backend: a RAM disk in the memory the desktop cannot see
def bank_kb(r):
    """As SETTINGS shows it, rounded up: the hidden pages are a block short of 48."""
    return (r.peek("BkBlocks", 2) + 3) // 4


def ring_step(device, back=False, tape=False):
    """SETTINGS > BACKEND and Commander's B go round RAM, BANK and DISK,
    those that are there, and TAPE in a TAPE=1 build (lf-1575). Every
    machine in the matrix hides at least 48K behind the BIOS and the
    cartridge, so BANK always is."""
    ring = [1, 4] + ([5] if EXT else []) + ([2] if tape else [])
    return ring[(ring.index(device) + (-1 if back else 1)) % len(ring)]


BANK_DEVICE = "Mapper512" if MAPPER else "Main RAM"   # the openMSX debuggable the bank lives in


def bank_dump_step(frames=5, device=None):
    """The whole of that device (or `device`) into bank.bin, so the
    directory and the files are asserted from the memory itself, not
    through the ROM."""
    device = device or BANK_DEVICE
    return [(frames, f'set f [open $::out/bank.bin wb]; puts -nonewline $f '
                     f'[debug read_block {{{device}}} 0 [debug size {{{device}}}]]; close $f')]


def bank_geometry(r):
    """Blocks, summary blocks, directory blocks and files, as BkInit
    works them out: a summary block per 256 blocks, a directory block
    per seventeen of the rest, a file per block left."""
    blocks = r.peek("BkBlocks", 2)
    sumblocks = (blocks + 255) // 256
    dirblocks = (blocks - sumblocks + 16) // 17
    return blocks, sumblocks, dirblocks, blocks - sumblocks - dirblocks


def bank_hash(name):
    """BkHash: a rotate left and an exclusive or per byte of the thirteen
    byte zero padded name; 1 where that gives 0."""
    h = 0
    for c in name.encode().ljust(13, b"\0"):
        h = (((h << 1) | (h >> 7)) & 255) ^ c
    return h or 1


def bank_offset(r, block):
    """Where a block is in the device: the ROM's mapping done again here,
    a hidden page or a mapper segment past the ones the system keeps."""
    if r.peek("BkSource") == 1:
        block += 1          # the first 256 bytes of page 0 are the disk ROM's vectors
        page = r.bytes("BkPageTab", 3)[block >> 6]
        return page * 0x4000 + (block & 63) * 256
    seg = block >> 6
    for kept in bank_kept(r):
        if seg >= kept:
            seg += 1
    return seg * 0x4000 + (block & 63) * 256


def bank_kept(r):
    """BkSkip: the mapper segments the system keeps, BkSkipN of them."""
    return list(r.bytes("BkSkip", r.peek("BkSkipN")))


def bank_files(r, name):
    """The dumped bank's directory as {name: (entry, bytes)}: entry n is
    sixteen bytes at n*16 of the directory blocks, its data block n past
    them. Asserts the summary along the way: byte n of the summary blocks
    is the name's hash for a used entry and 0 for a free one."""
    bank = open(os.path.join(OUT, name, "bank.bin"), "rb").read()
    blocks, sumblocks, dirblocks, files = bank_geometry(r)
    out = {}
    for i in range(files):
        p = bank_offset(r, sumblocks + (i >> 4)) + (i & 15) * 16
        ent = bank[p:p + 16]
        summary = bank[bank_offset(r, i >> 8) + (i & 255)]
        if ent[15]:
            size = int.from_bytes(ent[13:15], "little")
            q = bank_offset(r, sumblocks + dirblocks + i)
            fname = ent[:13].split(b"\0")[0].decode()
            assert summary == bank_hash(fname), f"{name}: entry {i} {fname} summary {summary:#x}"
            out[fname] = (i, bank[q:q + size])
        else:
            assert summary == 0, f"{name}: free entry {i} has summary {summary:#x}"
    return out


def bank_checks(syms, fails):
    """Detection, interrupts during a copy, Commander RAM/DISK <-> BANK,
    and the full save/close/reopen route on the bank."""
    import re
    print("bank:")
    def press(x, y):
        return [(5, f"debug write memory {syms['PtrX']} {x}; debug write memory {syms['PtrY']} {y}; "
                    f"debug write memory {syms['EvLastX']} {x}; debug write memory {syms['EvLastY']} {y}"),
                (5, "key_down 6 0x02"), (5, "key_up 6 0x02")]
    def tap(row, mask, shift=False):
        return [(5, f"key_down {row} {mask}" + ("; key_down 6 1" if shift else "")),
                (3, f"key_up {row} {mask}" + ("; key_up 6 1" if shift else ""))]
    regs_note = 'catch {binary scan [debug read_block {MapperIO} 0 4] H* x; note "mapperio $x"}'
    r = Run(syms, [(10, regs_note)] + bank_dump_step(), "bank-detect")
    source, blocks = r.peek("BkSource"), r.peek("BkBlocks", 2)
    regs = re.search(r"mapperio (\w+)", r.log)
    regs = bytes.fromhex(regs.group(1)) if regs else None
    if MAPPER or MACHINE == "Roms_MSX2":
        # source B: the mapper's segments less the ones under the four
        # pages. The MSX2 BIOS lays them out 3, 2, 1, 0 and openMSX's
        # MapperIO debuggable shows what was written; a mapper cartridge
        # on an MSX1 starts with segment 0 under every page (openMSX's
        # MSXMemoryMapperBase::reset, and the MSX1 BIOS never writes the
        # registers; the debuggable shows random bits for those), so one
        # segment is kept out of 32. Where page 3 really is comes from the
        # dumped device: the segment that holds the work RAM's marker.
        size = 512 if MAPPER else 128
        bank = open(os.path.join(OUT, "bank-detect", "bank.bin"), "rb").read()
        page3 = [s for s in range(size // 16) if bank[s * 0x4000:s * 0x4000 + 8] == r.ram[:8]]
        kept = [0, 1, 2, 3] if MACHINE == "Roms_MSX2" else [0]
        want = (size // 16 - len(kept)) * 64
        ok = (source == 2 and blocks == want and bank_kept(r) == kept
              and page3 == [kept[0] if MAPPER else 0] and r.peek("BkMapSlot") == (1 if MAPPER else 0x8B)
              and r.peek("BkSegHome") == (0 if MAPPER else 1)
              and (regs == bytes((3, 2, 1, 0)) if MACHINE == "Roms_MSX2" else True)
              and blocks // 4 == (496 if MAPPER else 64))
        detail = (f"source {source}, {blocks // 4} KB of a {size}K mapper in slot {r.peek('BkMapSlot'):#04x}, "
                  f"page 3 in segment {page3}, kept out {bank_kept(r)}, home segment {r.peek('BkSegHome')}, "
                  f"MapperIO {regs.hex()}")
    else:
        # source A: pages 0-2 of slot 3's 64K, behind the BIOS and this cartridge
        ok = (source == 1 and blocks == 191 and r.bytes("BkPageTab", 3) == bytes((0, 1, 2))
              and r.bytes("BkSlotTab", 3) == bytes((3, 3, 3)) and bank_kb(r) == 48)
        detail = (f"source {source}, {blocks} blocks, {bank_kb(r)} KB: pages {tuple(r.bytes('BkPageTab', 3))} "
                  f"of slots {tuple(r.bytes('BkSlotTab', 3))}")
    check(fails, "bank-detect", ok, detail)
    _, sumblocks, dirblocks, files = bank_geometry(r)
    check(fails, "bank-format", bank_files(r, "bank-detect") == {} and r.peek("BkTop", 2) == 0
          and r.peek("BkSumBlocks", 2) == sumblocks and r.peek("BkDirBlocks", 2) == dirblocks
          and r.peek("BkDataBlock", 2) == sumblocks + dirblocks
          and r.peek("BkFiles", 2) == files and r.peek("StBackend") == (5 if EXT else 1),
          f"{sumblocks} summary and {dirblocks} directory blocks, {files} files, no entry used, "
          f"boot backend {r.peek('StBackend')}")

    # A document saved to the bank a second time, GRAPH+S with no dialogue
    # in the way, while the clock runs and RIGHT is held: the transfers'
    # DI windows are measured at the routine's DI and EI, the clock's
    # seconds follow the interrupt count, the pointer the frames held, and
    # not one frame is dropped from the held key on. The first save goes
    # through the name dialogue, whose closing frame measures 19.5 ms on
    # RAM at 50 Hz and 22.4 ms with the bank's 3.7 ms of transfers in it,
    # and opening the clock is an 18.6 ms frame: at 60 Hz both drop on RAM
    # as well, so the drop count starts after them. (The Commander's copy,
    # below, is the same story: its 30 by 12 repaint is a 20 ms frame with
    # no bank in it.)
    enter, tab, delete, yes = tap(7, 128), tap(7, 8), tap(3, 2), tap(5, 64)
    to_bank = press(20, 4) + press(30, 20) + tab * 2
    device = 5 if EXT else 1
    while device != 4:
        to_bank += enter
        device = ring_step(device)
    to_bank += tap(7, 4)
    file_new = press(88, 3) + press(96, 11)
    file_save = press(88, 3) + press(96, 27)
    file_open = press(88, 3) + press(96, 19)
    view_clock = press(180, 3) + press(188, 11)
    typed = file_new + tap(3, 0x20) + tap(3, 0x40)
    timing = [(1, f"debug set_bp {syms['BkCode']} {{}} {{set ::bkstart [machine_info time]}}; "
                  f"debug set_bp {syms['BkCode'] + syms['BkOEi']} {{}} "
                  f"{{note \"bank_us [expr {{round(([machine_info time] - $::bkstart) * 1000000)}}]\"}}")]
    graph_x = [(5, "key_down 6 4; key_down 5 0x20"), (3, "key_up 5 0x20; key_up 6 4")]
    reset_drops = [(5, f"debug write memory {syms['Dropped']} 0; debug write memory {syms['Dropped'] + 1} 0; "
                       f"debug write memory {syms['DropN']} 0")]
    steps = (timing + to_bank + typed + file_save + input_note_name() + tap(5, 0x20)
             + view_clock + tap(8, 0x20, shift=True) + graph_x + reset_drops
             + [(5, "key_down 8 0x80"), (5, "key_down 6 4; key_down 5 1"), (3, "key_up 5 1; key_up 6 4"),
                (10, "key_up 8 0x80"), (20, "")] + bank_dump_step())
    r = Run(syms, steps, "bank-irq", files={})
    hz50 = bool(r.bios[0x2B] & 0x80)
    since_set = r.peek("IrqCnt", 2) - r.peek("ClkSetAt", 2)
    windows = [int(m) for m in re.findall(r"bank_us (\d+)", r.log)]
    hx = r.peek("HeldX")
    document = b"HIX".ljust(14) + b"\0\0" + (b" " * 14 + b"\0\0") * 15
    stored = bank_files(r, "bank-irq")
    check(fails, "bank-irq", r.peek("Dropped", 2) == 0 and r.peek("NoteSaved") == 1 and r.peek("NoteModified") == 0
          and stored == {"NOTE": (0, document)} and r.peek("WndCount") == 2
          and r.peek("ClkH") == 13 and r.peek("ClkM") * 60 + r.peek("ClkS") == clock_model(since_set, hz50)
          and 15 <= hx <= 25 and r.ptr()[0] == min(255, 188 + ramp(hx))   # the pointer rests on VIEW > CLOCK
          and len(windows) >= 3 and max(windows) < 2500,
          f"Dropped {r.peek('Dropped', 2)}{' at frames ' + str(list(r.bytes('DropLog', 2 * r.peek('DropN'))[::2])) if r.peek('DropN') else ''}, "
          f"saved {r.peek('NoteSaved')}, clock {r.peek('ClkH')}:{r.peek('ClkM'):02d}:{r.peek('ClkS'):02d} "
          f"over {since_set} interrupts, pointer {r.ptr()} for {hx} frames of RIGHT, "
          f"{len(windows)} DI windows, longest {max(windows) if windows else 0} us")

    # Commander: B takes the other pane round RAM, BANK and DISK; C copies
    # there and back, so the bytes come back through the bank.
    fixtures = {name: doc(name) for name in ("ALPHA", "BETA", "GAMMA", "DELTA")}
    left = list(fixtures)
    open_cmd = press(180, 3) + press(188, 51)
    B, C = tap(2, 0x80), tap(3, 1)
    def run(steps, name):
        return Run(syms, seed_ram_steps(syms, {} if EXT else fixtures) + open_cmd + steps + [(15, "")]
                   + bank_dump_step(), name, files=fixtures)
    def screen(r, name, windows):
        want = compose(expected_nt(), windows)
        check(fails, name, r.nt() == want, f"crc32 {zlib.crc32(r.nt()):08x}, expected {zlib.crc32(want):08x}")
    devs = {1: b"RAM", 4: b"BANK", 5: b"DISK", 8: b"PRN"}
    device = 1
    for n in range(3):
        device = ring_step(device)
        r = run(B * (n + 1), f"bank-cmd-ring-{n}")
        right = left if device == (5 if EXT else 1) else []   # the same device lists the same files
        screen(r, f"bank-cmd-ring-{n}", [cmdwin(left, right, devs=(devs[5 if EXT else 1], devs[device]))])
        check(fails, f"bank-cmd-ring-{n}-pane", r.peek("CmdBk1") == device and r.peek("CmdBk0") == (5 if EXT else 1),
              f"B {n + 1} times: panes {r.peek('CmdBk0')}, {r.peek('CmdBk1')}")
    r = run(tap(4, 0x20) + B, "bank-cmd-from-prn")
    check(fails, "bank-cmd-from-prn", r.peek("CmdBk1") == 1, f"PRN then B: pane {r.peek('CmdBk1')}")
    r = run(B + C, "bank-cmd-copy")
    screen(r, "bank-cmd-copy", [cmdwin(left, ["ALPHA"], status=b"COPIED", devs=(devs[5 if EXT else 1], b"BANK"))])
    check(fails, "bank-cmd-copy-bytes", bank_files(r, "bank-cmd-copy") == {"ALPHA": (0, fixtures["ALPHA"])}
          and r.peek("StBackend") == (5 if EXT else 1)
          and (read_disk_image(DISK) == fixtures if EXT else r.bytes("RamHeap", 1024) == b"".join(fixtures.values())),
          "ALPHA's 256 bytes in the bank's first block, source and global backend unchanged")
    r = run(B + C + C, "bank-cmd-exists")
    screen(r, "bank-cmd-exists", [cmdwin(left, ["ALPHA"], status=b"TARGET EXISTS", devs=(devs[5 if EXT else 1], b"BANK"))])
    r = run(B + C + delete + yes + tab + C, "bank-cmd-back")
    screen(r, "bank-cmd-back", [cmdwin(left, ["ALPHA"], active=1, status=b"COPIED", devs=(devs[5 if EXT else 1], b"BANK"))])
    back = read_disk_image(DISK) if EXT else {left[i]: r.bytes("RamHeap", 1024)[i * 256:(i + 1) * 256] for i in range(4)
                                               if r.bytes("RamDir", 64)[i * 16 + 15]}
    check(fails, "bank-cmd-back-bytes", back == fixtures and bank_files(r, "bank-cmd-back") == {"ALPHA": (0, fixtures["ALPHA"])},
          f"ALPHA deleted from {'disk' if EXT else 'RAM'} and copied back from the bank: {sorted(back)}")

    # The whole route on the bank: SETTINGS > BACKEND to BANK, type, save,
    # edit, close and discard, FILE > OPEN, the document is the saved one.
    document = b"HI".ljust(14) + b"\0\0" + (b" " * 14 + b"\0\0") * 15
    steps = (to_bank + typed + file_save + input_note_name() + tap(5, 0x20) + press(66, 50) + press(60, 98)
             + file_open + enter + [(15, "")] + bank_dump_step())
    r = Run(syms, steps, "bank-note", files={})
    want = compose(expected_nt(), [note_win(8, 6, [b"HI"] + [b""] * 15, 0, 0, title=b"NOTE")])
    check(fails, "bank-note", r.peek("StBackend") == 4 and r.peek("NoteBackend") == 4
          and r.bytes("NoteBuf", 256) == document and r.peek("NoteModified") == 0 and r.peek("NoteSaved") == 1
          and r.peek("WndCount") == 1 and r.nt() == want
          and bank_files(r, "bank-note") == {"NOTE": (0, document)},
          f"document crc32 {zlib.crc32(r.bytes('NoteBuf', 256)):08x}, backend {r.peek('NoteBackend')}, "
          f"screen crc32 {zlib.crc32(r.nt()):08x}, expected {zlib.crc32(want):08x}")
    # A 32K MSX1 whose RAM shows again in pages 0 and 1 of its slot, as
    # hardware that does not decode A15 does (harness/machines/
    # C-BIOS_MSX1_Mirror32): page 1 is page 3, the work RAM, and page 2
    # is page 0, so the bank is page 0 alone, 63 blocks. The same route
    # with the free hint on the last entry puts the document in the
    # bank's last block and the work RAM keeps the document it reopens.
    if MACHINE == "C-BIOS_MSX1_EU" and not EXTS:
        mirror = "C-BIOS_MSX1_Mirror32"
        size = 'note "ramsize [debug size {Main RAM}]"'
        r = Run(syms, [(10, size)] + bank_dump_step(), "bank-mirror", machine=mirror)
        ramsize = re.search(r"ramsize (\d+)", r.log)
        ok = (ramsize and int(ramsize.group(1)) == 0x8000 and r.peek("BkSource") == 1 and r.peek("BkBlocks", 2) == 63
              and r.bytes("BkPageTab", 1) == bytes((0,)) and r.bytes("BkSlotTab", 1) == bytes((3,))
              and bank_files(r, "bank-mirror") == {})
        check(fails, "bank-mirror", ok,
              f"Main RAM {ramsize.group(1) if ramsize else '?'} bytes: source {r.peek('BkSource')}, "
              f"{r.peek('BkBlocks', 2)} blocks, pages {tuple(r.bytes('BkPageTab', 3))} of slots {tuple(r.bytes('BkSlotTab', 3))}")
        last = bank_geometry(r)[3] - 1
        hint = [(5, f"debug write memory {syms['BkTop']} {last}; debug write memory {syms['BkFreeHint']} {last}")]
        steps = (to_bank + hint + typed + file_save + input_note_name() + tap(5, 0x20) + press(66, 50) + press(60, 98)
                 + file_open + enter + [(15, "")] + bank_dump_step())
        r = Run(syms, steps, "bank-mirror-note", files={}, machine=mirror)
        want = compose(expected_nt(), [note_win(8, 6, [b"HI"] + [b""] * 15, 0, 0, title=b"NOTE")])
        check(fails, "bank-mirror-note", r.peek("NoteBackend") == 4 and r.bytes("NoteBuf", 256) == document
              and r.peek("NoteSaved") == 1 and r.peek("WndCount") == 1 and r.nt() == want
              and bank_files(r, "bank-mirror-note") == {"NOTE": (last, document)},
              f"entry {last}, document crc32 {zlib.crc32(r.bytes('NoteBuf', 256)):08x}, "
              f"screen crc32 {zlib.crc32(r.nt()):08x}, expected {zlib.crc32(want):08x}")
    # A 4 MB mapper (harness/machines/C-BIOS_MSX1_Mapper4M): 256 segments,
    # every number a real one. Page 3 is plain RAM in slot 3-0, the
    # mapper in 3-1, so BkSkip keeps none out and the bank's last 16K is
    # segment 255, the value of the $FF that ends BkSkip and that BkSeg
    # used for "no segment" (lf-1545: that 16K wrapped to segment 0, and
    # with the wrap fixed it went to whatever segment page 2 showed). The
    # same route with the free hint on the last entry: its block is the
    # bank's last, and the dump must hold the document there.
    if MACHINE == "C-BIOS_MSX1_EU" and not EXTS:
        big = "C-BIOS_MSX1_Mapper4M"
        r = Run(syms, [(10, "")], "bank-4m", machine=big)
        kept = bank_kept(r)
        blocks, _, _, files = bank_geometry(r)
        check(fails, "bank-4m", r.peek("BkSource") == 2 and r.peek("BkMapSlot") == 0x87 and kept == []
              and blocks == (256 - len(kept)) * 64 and bank_offset(r, blocks - 1) == 255 * 0x4000 + 63 * 256,
              f"source {r.peek('BkSource')}, {blocks} blocks in slot {r.peek('BkMapSlot'):#04x}, kept out {kept}, "
              f"last block at {bank_offset(r, blocks - 1):#x}")
        last = files - 1
        hint = [(5, f"debug write memory {syms['BkTop']} {last & 255}; debug write memory {syms['BkTop'] + 1} {last >> 8}; "
                    f"debug write memory {syms['BkFreeHint']} {last & 255}; "
                    f"debug write memory {syms['BkFreeHint'] + 1} {last >> 8}")]
        steps = (to_bank + hint + typed + file_save + input_note_name() + tap(5, 0x20) + press(66, 50) + press(60, 98)
                 + file_open + enter + [(15, "")] + bank_dump_step(device="Mapper4M"))
        r = Run(syms, steps, "bank-4m-note", files={}, machine=big)
        want = compose(expected_nt(), [note_win(8, 6, [b"HI"] + [b""] * 15, 0, 0, title=b"NOTE")])
        bank = open(os.path.join(OUT, "bank-4m-note", "bank.bin"), "rb").read()
        check(fails, "bank-4m-note", r.peek("NoteBackend") == 4 and r.bytes("NoteBuf", 256) == document
              and r.peek("NoteSaved") == 1 and r.peek("WndCount") == 1 and r.nt() == want
              and bank[255 * 0x4000 + 63 * 256:] == document
              and bank_files(r, "bank-4m-note") == {"NOTE": (last, document)},
              f"entry {last}, segment 255's last block crc32 {zlib.crc32(bank[-256:]):08x}, "
              f"document crc32 {zlib.crc32(r.bytes('NoteBuf', 256)):08x}, "
              f"screen crc32 {zlib.crc32(r.nt()):08x}, expected {zlib.crc32(want):08x}")
        # The 4 MB mapper as the only RAM (C-BIOS_MSX1_Mapper4MRAM), a
        # register moved to segment 255 when BkInit starts (lf-1554): 255
        # was both what BkProbe starts as, read as "page 3 is not on the
        # mapper", and the $FF that ended BkSkip, so a page on segment 255
        # was never kept out. The work RAM is copied along when page 3
        # moves; MapperIO shows the registers at the end.
        ram = "C-BIOS_MSX1_Mapper4MRAM"
        def move(port):
            copy = ("debug write_block Mapper4M [expr {255 * 0x4000}] "
                    "[debug read_block Mapper4M [expr {[debug read MapperIO 3] * 0x4000}] 0x4000]; " if port == 3 else "")
            return [f"set ::mv [debug set_bp {syms['BkInit']} {{}} {{{copy}debug write ioports {0xFC + port} 255; "
                    f"debug remove_bp $::mv}}]"]
        for port, kept, name in ((3, [0, 1, 2, 255], "bank-4m-p3"), (2, [0, 2, 255], "bank-4m-p2")):
            r = Run(syms, [(10, regs_note)] + bank_dump_step(device="Mapper4M"), name, setup=move(port), machine=ram)
            regs = re.search(r"mapperio (\w+)", r.log)
            regs = bytes.fromhex(regs.group(1)) if regs else b""
            bank = open(os.path.join(OUT, name, "bank.bin"), "rb").read()
            blocks = r.peek("BkBlocks", 2)
            last = bank_offset(r, blocks - 1)
            files = bank_geometry(r)[3] if port == 3 else files
            check(fails, name, r.peek("BkSource") == 2 and r.peek("BkMapSlot") == 3 and bank_kept(r) == kept
                  and len(regs) == 4 and regs[port] == 255 and blocks == (256 - len(kept)) * 64
                  and last == 254 * 0x4000 + 63 * 256
                  and (bank[255 * 0x4000:255 * 0x4000 + 8] == r.ram[:8] if port == 3 else True),
                  f"MapperIO {regs.hex()}, kept out {bank_kept(r)}, {blocks} blocks, last block at {last:#x}")
        # With page 3 on segment 255 the bank's last entry is written and
        # read back through the UI: its block is segment 254's last, not
        # the work RAM's $FF00 (where a missed segment 255 would put it).
        last = files - 1
        hint = [(5, f"debug write memory {syms['BkTop']} {last & 255}; debug write memory {syms['BkTop'] + 1} {last >> 8}; "
                    f"debug write memory {syms['BkFreeHint']} {last & 255}; "
                    f"debug write memory {syms['BkFreeHint'] + 1} {last >> 8}")]
        steps = (to_bank + hint + typed + file_save + input_note_name() + tap(5, 0x20) + press(66, 50) + press(60, 98)
                 + file_open + enter + [(15, "")] + bank_dump_step(device="Mapper4M"))
        r = Run(syms, steps, "bank-4m-p3-note", files={}, setup=move(3), machine=ram)
        want = compose(expected_nt(), [note_win(8, 6, [b"HI"] + [b""] * 15, 0, 0, title=b"NOTE")])
        bank = open(os.path.join(OUT, "bank-4m-p3-note", "bank.bin"), "rb").read()
        check(fails, "bank-4m-p3-note", r.peek("NoteBackend") == 4 and r.bytes("NoteBuf", 256) == document
              and r.peek("NoteSaved") == 1 and r.peek("WndCount") == 1 and r.nt() == want
              and bank_kept(r) == [0, 1, 2, 255] and bank[254 * 0x4000 + 63 * 256:255 * 0x4000] == document
              and bank_files(r, "bank-4m-p3-note") == {"NOTE": (last, document)},
              f"entry {last}, segment 254's last block crc32 {zlib.crc32(bank[254 * 0x4000 + 63 * 256:255 * 0x4000]):08x}, "
              f"document crc32 {zlib.crc32(r.bytes('NoteBuf', 256)):08x}, "
              f"screen crc32 {zlib.crc32(r.nt()):08x}, expected {zlib.crc32(want):08x}")

    r = Run(syms, to_bank + typed + file_save + input_note_name() + file_open + [(15, "")], "bank-picker")
    want = compose(expected_nt(), [note_win(8, 6, [b"HI"] + [b""] * 15, 2, 0, title=b"NOTE"),
                                   (2, 4, 30, 12, b"COMMANDER", [(1, 1, b"BANK", True), (2, 1, b"NOTE", True), (2, 22, b"00256", True),
                                                                 (8, 1, b"READY", False), (9, 1, b"SHIFT+ARROWS ENTER OPEN", False),
                                                                 (10, 1, b"[OPEN] DELETE REMOVE R LIST", False)])])
    check(fails, "bank-picker", r.nt() == want and r.peek("CmdBrowse") == 1 and r.peek("CmdBk0") == 4,
          f"crc32 {zlib.crc32(r.nt()):08x}, expected {zlib.crc32(want):08x}")


def bank_test_checks(tsyms, fails, machine=None):
    """The TEST build's bank subjects: a hundred files (half the bank's
    when that is fewer) written under DI with the BIOS work area and the
    ROM snapshotted either side, then the bank filled until STERR_FULL,
    the directory counted, a delete, the entry reused; the dumped bank
    is parsed here as the oracle. `machine`: another config, the subject
    names get its suffix."""
    tag = "-mirror" if machine else ""
    print(f"bank, test build{' on ' + machine if machine else ''}:")
    snap = ('set f [open $::out/sys{n}.bin wb]; puts -nonewline $f [debug read_block memory 0xF380 0xC80]; '
            'puts -nonewline $f [debug read_block memory 0x4000 0x8000]; close $f')
    # The breakpoints go once the second snapshot is taken: openMSX runs
    # many times slower with one armed, and filling a 512K bank is 1,800
    # files, each open a walk of the whole directory through the window.
    # TestTapeHeld reads first and its trap's breakpoint goes with its
    # last read (lf-1576): without the trap a real BIOS waits on TAPION.
    bps = [tape_held_tcl(tsyms),
           f"set ::sysbp0 [debug set_bp {tsyms['TbsStart']} {{}} {{{snap.format(n=0)}}}]",
           f"set ::sysbp1 [debug set_bp {tsyms['TbsEnd']} {{}} {{{snap.format(n=1)}; "
           f"debug remove_bp $::sysbp0; debug remove_bp $::sysbp1}}]"]
    name = "bank-subjects" + tag
    r = Run(tsyms, [(60, "")] + bank_dump_step(), name, rom=TROM, setup=bps,
            guard=600 if MAPPER else 120, machine=machine)
    out = os.path.join(OUT, name)
    sys0 = open(os.path.join(out, "sys0.bin"), "rb").read()
    sys1 = open(os.path.join(out, "sys1.bin"), "rb").read()
    trom = open(TROM, "rb").read()
    rec = r.bytes("TbResults", 27)
    blocks, sumblocks, dirblocks, files = bank_geometry(r)
    nsys = min(100, files // 2)
    check(fails, "bank-sys" + tag, rec[26] == nsys and len(sys0) == 0xC80 + 0x8000 and sys0 == sys1
          and sys0[0xC80:] == trom and r.peek("TestDone") == 1,
          f"{rec[26]} of {nsys} files written under DI; $F380-$FFFF and the ROM {'identical' if sys0 == sys1 else 'DIFFER'} "
          f"before and after, work area crc32 {zlib.crc32(sys0[:0xC80]):08x}")
    got = dict(wrote=int.from_bytes(rec[0:2], "little"), read=int.from_bytes(rec[2:4], "little"), bad=rec[4], err=rec[5],
               filled=int.from_bytes(rec[6:8], "little"), full=rec[8], dirn=rec[9], deleted=rec[10], reused=rec[11],
               name=rec[12:25].split(b"\0")[0], bad2=rec[25])
    want = dict(wrote=64, read=64, bad=0, err=0, filled=files - nsys - 1, full=tsyms["STERR_FULL"], dirn=min(files, 255),
                deleted=0, reused=nsys + 3, name=b"NEW", bad2=0)
    check(fails, "bank-rw" + tag, got == want, f"{blocks} blocks, {files} files: {got}")
    # the directory and every file, from the memory itself
    stored = bank_files(r, name)
    def pattern(name):
        return bytes(j ^ ord(name[-1]) for j in range(256))
    expected = {f"S{i:04d}": (i, pattern(f"S{i:04d}")) for i in range(nsys)}
    expected["BANKTEST"] = (nsys, bytes((1 + 7 * k) & 255 for k in range(64)))
    expected.update({f"F{i:04d}": (nsys + 1 + i, pattern(f"F{i:04d}")) for i in range(files - nsys - 1)})
    del expected["F0002"]
    expected["NEW"] = (nsys + 3, b"")
    check(fails, "bank-dir" + tag, stored == expected and r.peek("BkTop", 2) == files,
          f"{len(stored)} files in the dumped bank, {len(expected)} expected; high water {r.peek('BkTop', 2)}")
    # The same on a 16 KB bank: the 32K MSX1 whose page 0 is the bank
    # (see bank_checks), 58 files.
    if MACHINE == "C-BIOS_MSX1_EU" and not EXTS and not machine:
        bank_test_checks(tsyms, fails, "C-BIOS_MSX1_Mirror32")


def commander_checks(syms, fails, vram0, browse_only=False):
    print("commander:")
    nt0 = vram0[NT:NT + COLS * ROWS]
    def press(x, y):
        return [(5, f"debug write memory {syms['PtrX']} {x}; debug write memory {syms['PtrY']} {y}; "
                    f"debug write memory {syms['EvLastX']} {x}; debug write memory {syms['EvLastY']} {y}"),
                (5, "key_down 6 0x02"), (5, "key_up 6 0x02")]
    def tap(row, mask, shift=False):
        return [(5, f"key_down {row} {mask}" + ("; key_down 6 1" if shift else "")),
                (3, f"key_up {row} {mask}" + ("; key_up 6 1" if shift else ""))]
    open_cmd = press(180, 3) + press(188, 51)
    enter, down, tab = tap(7, 128), tap(8, 64, True), tap(7, 8)
    copy, delete, yes, no = tap(3, 1), tap(3, 2), tap(5, 64), tap(4, 8)
    fixtures = {name: doc(name) for name in ("ALPHA", "BETA", "GAMMA", "DELTA")}
    def seed_ram(files):
        return seed_ram_steps(syms, files)
    def run(steps, name, files=fixtures, ram=None):
        if ram is None:
            ram = {} if EXT else files
        return Run(syms, seed_ram(ram) + open_cmd + steps + [(15, "")], name,
                   files=files if EXT else None)
    def screen(r, name, windows):
        want = compose(nt0, windows)
        check(fails, name, r.nt() == want,
              f"crc32 {zlib.crc32(r.nt()):08x}, expected {zlib.crc32(want):08x}")
    def backend(r):
        return r.peek("StBackend") == (5 if EXT else 1)
    left = list(fixtures)
    right = [] if EXT else left
    # FILE > OPEN is a single active-backend picker; VIEW stays two-pane.
    browse = press(88, 3) + press(96, 19)
    new = press(88, 3) + press(96, 11)
    erase = tap(8, 8)
    def browser(names, selection=0, status=b"READY", sizes=None, h=12):
        rows, status_row, help1_row, open_row = cmd_layout(h, browse=True)
        lines = [(1, 1, b"DISK" if EXT else b"RAM", True), (status_row, 1, status, False),
                 (open_row, 1, b"[OPEN] DELETE REMOVE R LIST", False)]
        if help1_row:
            lines.append((help1_row, 1, b"SHIFT+ARROWS ENTER OPEN", False))
        top = cmd_top(selection, rows)
        for i, name in enumerate(names[top:top + rows] or ["(EMPTY)"]):
            lines.append((2+i, 1, name.encode(), i + top == selection))
            if names:
                size = 256 if sizes is None else sizes[i + top]
                lines.append((2+i, 22, f"{size:05d}".encode(), i + top == selection))
        return (1, 3, 30, h, b"COMMANDER", lines)
    def pick(steps, name, prefix=None, files=fixtures):
        return Run(syms, seed_ram({} if EXT else files) + (prefix or [])
                   + browse + steps + [(15, "")], name, files=files if EXT else None)
    r = pick([], "browse-list")
    screen(r, "browse-list", [browser(left)])
    check(fails, "browse-backend", backend(r) and r.peek("CmdBrowse") == 1,
          f"backend {r.peek('StBackend')}, single pane {r.peek('CmdBrowse')}")
    r = pick([], "browse-empty", files={})
    screen(r, "browse-empty", [browser([])])
    sizes = {"ZERO": b"", "SHORT": b"x" * 37, "NOTE.TXT": doc("NOTE.TXT")}
    r = pick([], "browse-lengths", files=sizes)
    screen(r, "browse-lengths", [browser(list(sizes), sizes=[0, 37, 256])])
    if EXT:
        sizes = {"BIG": b"x" * 12345, "MAX": b"x" * 65535}
        r = pick([], "browse-large-lengths", files=sizes)
        screen(r, "browse-large-lengths", [browser(list(sizes), sizes=[12345, 65535])])
    def mouse_click(x, y):
        return press(x, y)[:1] + [(5, "exec xdotool mousedown 1"),
                                  (5, "exec xdotool mouseup 1")]
    mouse = [(5, "plug joyporta mouse")]
    selected = mouse + mouse_click(20, 50)  # BETA: relative row 3
    r = pick(selected, "browse-mouse-select")
    screen(r, "browse-mouse-select", [browser(left, 1)])
    check(fails, "browse-mouse-index", r.peek("CmdSel0") == 1, "single click selects BETA")
    r = pick(selected + mouse_click(20, 82), "browse-mouse-blank")
    screen(r, "browse-mouse-blank", [browser(left, 1)])
    for action, activate in [("enter", enter), ("button", mouse_click(28, 106))]:
        r = pick(selected + activate, "browse-mouse-" + action)
        check(fails, "browse-mouse-" + action, r.peek("WndCount") == 1
              and r.bytes("NoteBuf", 256) == fixtures["BETA"],
              f"selected BETA crc32 {zlib.crc32(r.bytes('NoteBuf', 256)):08x}")
    # The grip with the selection on the fourth file (lf-1949, replacing
    # lf-1947's fixed 30 by 12): the picker 7 rows high has two file
    # rows, the status and [OPEN]. The page starts where DELTA is on its
    # last row (upstream's CmdTop): GAMMA and DELTA, DELTA inverted, and
    # ENTER or [OPEN], now on screen row 8, loads it. Grown to the
    # bottom (20 rows) it has 14 file rows, all four files from ALPHA,
    # DELTA still the inverted one, and the first help row back.
    def grip_to(x, y, at=(30, 14)):
        return (press(at[0] * 8 + 2, at[1] * 8 + 2)[:1] + [(5, "key_down 6 0x02")] + press(x, y)[:1]
                + [(5, "key_up 6 0x02"), (5, "")])
    shrink = down * 3 + grip_to(30 * 8 + 2, 9 * 8 + 2)
    grow = shrink + grip_to(30 * 8 + 2, 22 * 8 + 2, at=(30, 9))
    def sized(r):
        return (f"size {r.peek('WinW')}x{r.peek('WinH')}, rows {r.peek('CmdRowsN')}, "
                f"selection {r.peek('CmdSel0')}, top {r.peek('CmdTop0')}")
    def loaded(r, name, windows=1):
        check(fails, name, r.peek("WndCount") == windows
              and r.bytes("NoteBuf", 256) == fixtures["DELTA"] and r.bytes("NoteName", 6) == b"DELTA\0",
              f"windows {r.peek('WndCount')}, name {r.bytes('NoteName', 6)!r}")
    r = pick(shrink, "browse-shrink")
    screen(r, "browse-shrink", [browser(left, 3, h=7)])
    check(fails, "browse-shrink-size", (r.peek("WinW"), r.peek("WinH"), r.peek("CmdRowsN"), r.peek("CmdSel0"),
                                        r.peek("CmdTop0")) == (30, 7, 2, 3, 2), sized(r))
    for action, activate in [("enter", enter), ("button", mouse + mouse_click(28, 8 * 8 + 2))]:
        loaded(pick(shrink + activate, "browse-shrink-" + action), "browse-shrink-" + action)
    # SHIFT+UP and a click on GAMMA there: the page follows, GAMMA on the
    # last row under BETA; ENTER loads what is shown inverted.
    for action, steps in [("up", tap(8, 32, True)), ("click", mouse + mouse_click(20, 5 * 8 + 2))]:
        r = pick(shrink + steps, "browse-shrink-" + action)
        screen(r, "browse-shrink-" + action, [browser(left, 2, h=7)])
    r = pick(grow, "browse-grow")
    screen(r, "browse-grow", [browser(left, 3, h=20)])
    check(fails, "browse-grow-size", (r.peek("WinW"), r.peek("WinH"), r.peek("CmdRowsN"), r.peek("CmdSel0"),
                                      r.peek("CmdTop0")) == (30, 20, 14, 3, 0), sized(r))
    for action, activate in [("enter", enter), ("button", mouse + mouse_click(28, 21 * 8 + 2))]:
        loaded(pick(grow + activate, "browse-grow-" + action), "browse-grow-" + action)
    # The 6x4 the grip allows other windows: the picker stops at 30x6,
    # one file row (DELTA, inverted), the status and [OPEN].
    r = pick(down * 3 + grip_to(8 * 8 + 2, 4 * 8 + 2), "browse-least")
    screen(r, "browse-least", [browser(left, 3, h=6)])
    check(fails, "browse-least-size", (r.peek("WinW"), r.peek("WinH"), r.peek("CmdRowsN"), r.peek("CmdTop0"))
          == (30, 6, 1, 3), sized(r))
    # repaint pass, its range the rows the selection left and took,
    # no slot dirty, no compose; the directory is not read again
    # (no CmdReadPane) when it confirms the rows (lf-1593), and the
    # two rows' checks are its only lookups (two StDir, lf-1592: the
    # lookup SHIFT+DOWN makes for the next file is the row's check,
    # where it was a third one, a BDOS search on the disk).
    rc = syms["Recomposes"]
    def moves(steps):
        """`steps` between breakpoints on MarkRows (a repaint's range and
        dirty slots), WinDraw (a compose), CmdReadPane (a page read) and
        StDir (a lookup), Recomposes noted before and after."""
        def counted(label):
            return [(10, f"note \"{label} [expr {{[debug read memory {rc}] + 256*[debug read memory {rc + 1}]}}]\"")]
        return ([(1, f"debug set_bp {syms['MarkRows']} {{}} {{note \"rows [debug read memory {syms['RowLo']}] "
                     f"[debug read memory {syms['RowHi']}] dirty [debug read memory {syms['WndDirty']}]\"}}; "
                     f"debug set_bp {syms['WinDraw']} {{}} {{note \"compose [debug read memory {syms['WndCur']}]\"}}; "
                     f"debug set_bp {syms['CmdReadPane']} {{}} {{note \"paneread [debug read memory {syms['CmdPane']}]\"}}; "
                     f"debug set_bp {syms['StDir']} {{}} {{note \"lookup [reg A]\"}}")]
                + counted("moving") + steps + counted("moved"))
    def moved(r):
        """(Recomposes added, [(RowLo, RowHi, WndDirty)], composes, page reads, lookups) between the notes."""
        import re
        seg = r.log[r.log.index("moving "):r.log.index("moved ")]
        before, after = int(seg.split()[1]), int(r.log.split("moved ")[1].split()[0])
        return (after - before, [tuple(map(int, m)) for m in re.findall(r"rows (\d+) (\d+) dirty (\d+)", seg)],
                seg.count("compose"), seg.count("paneread"), seg.count("\nlookup "))
    r = pick(moves(down), "browse-select")
    screen(r, "browse-select", [browser(left, 1)])
    added, ranges, composes, reads, lookups = moved(r)
    check(fails, "browse-move-rows", added == 1 and ranges == [(5, 7, 0)] and composes == 0 and reads == 0 and lookups == 2,
          f"Recomposes +{added}, rows {ranges}, composes {composes}, page reads {reads}, lookups {lookups}: "
          f"ALPHA's and BETA's rows alone, checked once each")
    # A click on a row the directory confirms reads nothing either
    # (lf-1604), and paints the two rows as a move does (lf-1592)
    r = pick(moves(selected), "browse-mouse-reads")
    screen(r, "browse-mouse-reads", [browser(left, 1)])
    added, ranges, composes, reads, lookups = moved(r)
    check(fails, "browse-mouse-reads", added == 1 and ranges == [(5, 7, 0)] and composes == 0 and reads == 0 and lookups == 1,
          f"Recomposes +{added}, rows {ranges}, composes {composes}, page reads {reads}, lookups {lookups}: "
          f"BETA's row confirmed, ALPHA's and BETA's rows alone")
    r = pick(down + tap(8, 32, True), "browse-up")
    screen(r, "browse-up", [browser(left)])
    # A file saved from another window while the picker is open
    # (lf-1593): a notepad with HI, FILE > OPEN over ALPHA and BETA,
    # GRAPH+X to the notepad, GRAPH+S with the name G, GRAPH+X back,
    # two SHIFT+DOWN. The second move finds G where the cache has a
    # blank row and reads the page again: G on the picker's third row,
    # inverted, and ENTER loads it.
    def shortcut(row, mask):
        return [(5, "key_down 6 4")] + tap(row, mask) + [(5, "key_up 6 4")]
    up = tap(8, 32, True)
    hi = note_width_document([b"HI"])
    two = {name: fixtures[name] for name in ("ALPHA", "BETA")}
    save_g = (new + tap(3, 32) + tap(3, 64) + browse + shortcut(5, 0x20) + shortcut(5, 1) + tap(3, 16) + enter
              + [(10, "")] + shortcut(5, 0x20))
    saved = save_g + down * 2
    def at(r, slot, window):
        """`window` where the ROM put the window in `slot`."""
        rec = syms["WndTab"] + slot * syms["WNDRECSZ"] - WORK
        return (r.ram[rec], r.ram[rec + 1]) + window[2:]
    def stored_g(r):
        if EXT:
            return read_disk_image(DISK).get("G")
        return next((r.bytes("RamHeap", 1024)[i * 256:(i + 1) * 256] for i in range(4)
                     if r.bytes("RamDir", 64)[i * 16:i * 16 + 2] == b"G\0"), None)
    r = Run(syms, seed_ram({} if EXT else two) + saved + [(15, "")], "browse-saved-behind", files=two if EXT else None)
    want = compose(nt0, [note_win(8, 6, [b"HI"] + [b""] * 15, 2, 0, title=b"G"),
                         at(r, 1, browser(["ALPHA", "BETA", "G"], 2))])
    check(fails, "browse-saved-behind", r.nt() == want and r.peek("CmdSel0") == 2 and stored_g(r) == hi
          and r.peek("WndCount") == 2,
          f"crc32 {zlib.crc32(r.nt()):08x}, expected {zlib.crc32(want):08x}; selection {r.peek('CmdSel0')}, "
          f"G stored {stored_g(r) == hi}")
    r = Run(syms, seed_ram({} if EXT else two) + saved + enter + [(15, "")], "browse-saved-behind-open",
            files=two if EXT else None)
    check(fails, "browse-saved-behind-open", r.peek("WndCount") == 1 and r.bytes("NoteName", 2) == b"G\0"
          and r.bytes("NoteBuf", 256) == hi and r.peek("NoteModified") == 0,
          f"windows {r.peek('WndCount')}, name {r.bytes('NoteName', 2)!r}, "
          f"document crc32 {zlib.crc32(r.bytes('NoteBuf', 256)):08x}/{zlib.crc32(hi):08x}")
    # The mirror (lf-1604): G deleted from the notepad again, FILE >
    # DELETE, while the picker's page names it on its third row. Back
    # in the picker, SHIFT+DOWN from BETA finds no third file where the
    # cache has G and reads the page again: ALPHA and BETA, BETA
    # selected. ENTER on the selected G reads the page again before NO
    # FILE SELECTED, the selection on its blank row. A click on the
    # ghost row reads the page again and selects nothing, BETA staying
    # selected. And a click on the blank row where a freshly saved G
    # stands reads the page again and selects G; ENTER then loads it.
    deleted = press(88, 3) + press(96, 51) + tab + enter
    g_gone = shortcut(5, 0x20) + deleted + shortcut(5, 0x20)
    note_g = note_win(8, 6, [b"HI"] + [b""] * 15, 2, 0, title=b"G")
    def has_g(r):
        """G in the directory, as a file that is there: on RAM a used entry."""
        if EXT:
            return "G" in read_disk_image(DISK)
        d = r.bytes("RamDir", 64)
        return any(d[i * 16:i * 16 + 2] == b"G\0" and d[i * 16 + 15] for i in range(4))
    third = mouse + mouse_click(40, 66)      # the picker's third row, the picker at (2, 4) behind the notepad
    for name, steps, window, sel in [
            ("browse-gone-end", saved + up + g_gone + down, browser(["ALPHA", "BETA"], 1), 1),
            ("browse-gone-enter", saved + g_gone + enter, browser(["ALPHA", "BETA"], 2, status=b"NO FILE SELECTED"), 2),
            ("browse-gone-click", saved + up + g_gone + third, browser(["ALPHA", "BETA"], 1), 1),
            ("browse-saved-click", save_g + third, browser(["ALPHA", "BETA", "G"], 2), 2)]:
        r = Run(syms, seed_ram({} if EXT else two) + steps + [(15, "")], name, files=two if EXT else None)
        want = compose(nt0, [note_g, at(r, 1, window)])
        stored = stored_g(r) == hi if name == "browse-saved-click" else not has_g(r)
        check(fails, name, r.nt() == want and r.peek("CmdSel0") == sel and stored and r.peek("WndCount") == 2,
              f"crc32 {zlib.crc32(r.nt()):08x}, expected {zlib.crc32(want):08x}; selection {r.peek('CmdSel0')}, "
              f"windows {r.peek('WndCount')}, G stored as expected {stored}")
    r = Run(syms, seed_ram({} if EXT else two) + save_g + third + enter + [(15, "")],
            "browse-saved-click-open", files=two if EXT else None)
    check(fails, "browse-saved-click-open", r.peek("WndCount") == 1 and r.bytes("NoteName", 2) == b"G\0"
          and r.bytes("NoteBuf", 256) == hi and r.peek("NoteModified") == 0,
          f"windows {r.peek('WndCount')}, name {r.bytes('NoteName', 2)!r}, "
          f"document crc32 {zlib.crc32(r.bytes('NoteBuf', 256)):08x}/{zlib.crc32(hi):08x}")
    # A fresh notepad whose load is skipped (lf-1624): ENTER in the
    # Commander opens it, its load waits a frame, and keys that came in
    # the same frame (posted into the event ring when CopNew runs) send
    # it behind (GRAPH+X) or close it and open another (GRAPH+W, N).
    # The notepad left is NOTE, blank, never saved: GRAPH+X to it,
    # GRAPH+S, ENTER and ESC write nothing, and ALPHA keeps its bytes.
    def same_frame(*codes):
        post = " ".join(f"set h [debug read memory {syms['EvHead']}]; "
                        f"set a [expr {{{syms['EvQueue']} + 4 * $h}}]; "
                        f"debug write memory $a 4; debug write memory [expr {{$a + 1}}] {c}; "
                        f"debug write memory [expr {{$a + 2}}] 0; "
                        f"debug write memory {syms['EvHead']} [expr {{($h + 1) & 15}}];" for c in codes)
        return [(1, f"set ::posted 0; debug set_bp {syms['CopNew']} {{!$::posted}} {{set ::posted 1; {post}}}")]
    def alpha(r):
        if EXT:
            return read_disk_image(DISK).get("ALPHA")
        return next((r.bytes("RamHeap", 1024)[i * 256:(i + 1) * 256] for i in range(4)
                     if r.bytes("RamDir", 64)[i * 16:i * 16 + 6] == b"ALPHA\0"), None)
    blank = note_width_document([b""])
    gsave = shortcut(5, 1) + enter + tap(7, 4)
    for name, codes, back, windows in [("load-skipped-behind", (0x81,), shortcut(5, 0x20), 2),
                                       ("load-skipped-closed", (0x84, 0x85), [], 2)]:
        r = run(same_frame(*codes) + enter + [(10, "")] + back + gsave, name)
        check(fails, name, r.peek("WndCount") == windows and r.bytes("NoteName", 5) == b"NOTE\0"
              and r.peek("NoteSaved") == 0 and r.bytes("NoteBuf", 256) == blank
              and r.peek("CmdLoadDue") == 0 and alpha(r) == fixtures["ALPHA"],
              f"windows {r.peek('WndCount')}, name {r.bytes('NoteName', 6)!r}, saved {r.peek('NoteSaved')}, "
              f"document crc32 {zlib.crc32(r.bytes('NoteBuf', 256)):08x}/{zlib.crc32(blank):08x}, "
              f"load due {r.peek('CmdLoadDue')}, ALPHA kept {alpha(r) == fixtures['ALPHA']}")
    if not EXT:
        # R reads the directory again: a file removed behind the picker's back
        r = pick([(5, f"debug write memory {syms['RamDir'] + 15} 0")] + tap(4, 128), "browse-reload")
        screen(r, "browse-reload", [browser(left[1:])])
        # The directory changed behind the picker's back (lf-1593), the
        # RAM table written directly. An entry added past the cached
        # page's files: the move onto its row reads the page again. BETA
        # removed with the selection on ALPHA: the move lands on GAMMA,
        # BETA's row no longer saying what the directory does. DELTA
        # removed with the selection on it: SHIFT+DOWN reads the page
        # again, the selection on its blank row, and SHIFT+UP from there
        # takes GAMMA. A move whose two rows the directory confirms
        # reads nothing (browse-move-rows above).
        gone = lambda i: [(5, f"debug write memory {syms['RamDir'] + 16 * i + 15} 0")]
        extra = seed_ram_steps(syms, {**two, "GAMMA": fixtures["GAMMA"]})
        r = pick(extra + down * 2, "browse-added-behind", files=two)
        screen(r, "browse-added-behind", [browser(["ALPHA", "BETA", "GAMMA"], 2)])
        r = pick(gone(1) + down, "browse-gone-behind")
        screen(r, "browse-gone-behind", [browser(["ALPHA", "GAMMA", "DELTA"], 1)])
        check(fails, "browse-gone-behind-sel", r.peek("CmdSel0") == 1, f"selection {r.peek('CmdSel0')}")
        r = pick(down * 3 + gone(3) + down, "browse-gone-under")
        screen(r, "browse-gone-under", [browser(["ALPHA", "BETA", "GAMMA"], 3)])
        check(fails, "browse-gone-under-sel", r.peek("CmdSel0") == 3, f"selection {r.peek('CmdSel0')}")
        r = pick(down * 3 + gone(3) + up, "browse-gone-under-up")
        screen(r, "browse-gone-under-up", [browser(["ALPHA", "BETA", "GAMMA"], 2)])
    if EXT:
        # the page turns: the pane is read again from its new top, the
        # first file of the page on the first row, the selection on the last
        many = {f"FILE{i}": doc(f"FILE{i}") for i in range(8)}
        up = tap(8, 32, True)
        r = pick(down * 6, "browse-scroll", files=many)
        screen(r, "browse-scroll", [browser(list(many)[1:7], 5)])
        r = pick(down * 6 + up * 6, "browse-scroll-back", files=many)
        screen(r, "browse-scroll-back", [browser(list(many)[:6])])
    # Existing frontmost notepad is reused; the earlier document is retained.
    prefix = new + tap(3, 32) + new + tap(3, 64)
    r = pick(down + enter, "browse-load", prefix)
    screen(r, "browse-load", [note_win(8, 6, [b"H"] + [b""]*15, 1, 0),
                              note_win(10, 7, [b"BETA"] + [b""]*15, 0, 0, title=b"BETA")])
    check(fails, "browse-load-bytes", r.peek("WndCount") == 2
          and r.bytes("NoteBuf", 256) == fixtures["BETA"] and backend(r)
          and r.bytes("NoteName", 5) == b"BETA\0"
          and r.peek("NoteBackend") == (5 if EXT else 1),
          f"document crc32 {zlib.crc32(r.bytes('NoteBuf', 256)):08x}, windows {r.peek('WndCount')}")
    # Fail the storage open after directory resolution. The target stays open.
    scratch = syms["RamHeap"] + 768
    fault = [(5, f"debug write_block memory {scratch} [binary format H* 37c9]; "
                 f"debug set_bp {syms['StOpen']} {{}} {{reg PC {scratch}}}")]
    for prefix, name in [(new, "browse-load-error"), ([], "browse-new-error")]:
        r = pick(fault + enter, name, prefix=prefix)
        check(fails, name, r.peek("WndCount") == 1 and r.peek("DgOpenFlag") == 1
              and backend(r), "storage failure retains target notepad and opens alert")
    r = pick(enter, "browse-new-note")
    check(fails, "browse-new-note", r.peek("WndCount") == 1
          and r.bytes("NoteBuf", 256) == fixtures["ALPHA"], "no notepad: create one and load ALPHA")
    for focus in (0, 1):
        r = pick(down + erase + (tab if focus else []), f"browse-confirm-{focus}")
        want = bytearray(compose(nt0, [browser(left, 1)]))
        for y in range(8, 15):
            want[y*32+6:y*32+26] = bytes([160 if y == 11+focus else 32])*20
        for y, label in [(9, b"BETA"), (10, b"DELETE THIS FILE?"), (11, b"CANCEL"), (12, b"DELETE")]:
            want[y*32+7:y*32+7+len(label)] = bytes(c | (128 if y == 11+focus else 0) for c in label)
        check(fails, f"browse-confirm-{focus}", r.nt() == want and r.peek("DgOpenFlag") == 1,
              f"crc32 {zlib.crc32(r.nt()):08x}, expected {zlib.crc32(want):08x}")
    r = pick(down + erase + enter, "browse-cancel")
    screen(r, "browse-cancel", [browser(left, 1)])
    check(fails, "browse-cancel-files", read_disk_image(DISK) == fixtures if EXT else
          r.bytes("RamDir", 64)[15::16] == bytes([1]*4), "cancel retains all files")
    r = pick(down + erase + tab + enter, "browse-delete")
    remaining = [name for name in left if name != "BETA"]
    screen(r, "browse-delete", [browser(remaining, status=b"DELETED")])
    check(fails, "browse-delete-file", read_disk_image(DISK) == {k:v for k,v in fixtures.items() if k != "BETA"}
          if EXT else r.bytes("RamDir", 64)[15::16] == bytes([1, 0, 1, 1]),
          "selected BETA removed from storage")
    r = pick(press(12, 27), "browse-close")
    check(fails, "browse-close-heap", r.peek("WndCount") == 0 and not
          [b for b in heap_walk(r, syms["HeapBase"], r.peek("HeapEnd", 2)) if b[2]],
          "picker allocations fully recovered")
    if browse_only:
        return
    r = run([], "cmd-list")
    check(fails, "cmd-open", r.peek("WndCount") == 1 and backend(r),
          f"windows {r.peek('WndCount')}, backend {r.peek('StBackend')}")
    screen(r, "cmd-list", [cmdwin(left, right)])
    r = run([], "cmd-empty", files={})
    screen(r, "cmd-empty", [cmdwin([], [])])
    r = run(moves(down), "cmd-select")
    screen(r, "cmd-select", [cmdwin(left, right, selection=1)])
    added, ranges, composes, reads, lookups = moved(r)
    check(fails, "cmd-move-rows", added == 1 and ranges == [(5, 7, 0)] and composes == 0 and reads == 0 and lookups == 2,
          f"Recomposes +{added}, rows {ranges}, composes {composes}, page reads {reads}, lookups {lookups}: "
          f"the left pane's two rows alone, checked once each")
    # G saved from a notepad behind the Commander (lf-1593), the route
    # of browse-saved-behind: the left pane shows G once the selection
    # moves onto its row, the right pane, on RAM, once its own does
    # after TAB (each pane's page is checked on its own moves, as it
    # is read on its own page turns); on the disk the right pane is
    # RAM and stays empty.
    three = ["ALPHA", "BETA", "G"]
    behind = (new + tap(3, 32) + tap(3, 64) + open_cmd + shortcut(5, 0x20) + shortcut(5, 1) + tap(3, 16) + enter
              + [(10, "")] + shortcut(5, 0x20) + down * 2)
    for name, steps, window in [
            ("cmd-saved-behind", behind, cmdwin(three, [] if EXT else three[:2], selection=2)),
            ("cmd-saved-behind-right", behind + tab + down * 2,
             cmdwin(three, [] if EXT else three, active=1, selection=0 if EXT else 2))]:
        r = Run(syms, seed_ram({} if EXT else two) + steps + [(15, "")], name, files=two if EXT else None)
        want = compose(nt0, [note_win(8, 6, [b"HI"] + [b""] * 15, 2, 0, title=b"G"), at(r, 1, window)])
        check(fails, name, r.nt() == want and r.peek("WndCount") == 2 and stored_g(r) == hi,
              f"crc32 {zlib.crc32(r.nt()):08x}, expected {zlib.crc32(want):08x}; "
              f"selections {r.peek('CmdSel0')}, {r.peek('CmdSel1')}, G stored {stored_g(r) == hi}")
    r = run(tab, "cmd-pane")
    screen(r, "cmd-pane", [cmdwin(left, right, active=1)])
    r = run(delete, "cmd-confirm")
    screen(r, "cmd-confirm", [cmdwin(left, right, status=b"DELETE SELECTED FILE? Y/N")])
    r = run(delete + no, "cmd-cancel")
    screen(r, "cmd-cancel", [cmdwin(left, right)])
    r = run(delete + yes, "cmd-delete")
    remaining = left[1:]
    screen(r, "cmd-delete", [cmdwin(remaining, [] if EXT else remaining, status=b"DELETED")])
    if EXT:
        check(fails, "cmd-delete-file", read_disk_image(DISK) == {k: v for k, v in fixtures.items() if k != "ALPHA"},
              "ALPHA removed; all other disk payloads unchanged")
    r = run(down + enter, "cmd-open-note")
    check(fails, "cmd-open-note", r.peek("WndCount") == 2 and r.bytes("NoteBuf", 256) == fixtures["BETA"]
          and r.bytes("NoteName", 5) == b"BETA\0" and backend(r),
          f"windows {r.peek('WndCount')}, name {r.bytes('NoteName', 5)!r}, backend {r.peek('StBackend')}")
    rows = [b"BETA"] + [b""] * 15
    screen(r, "cmd-note-screen", [cmdwin(left, right, selection=1), note_win(10, 7, rows, 0, 0, title=b"BETA")])
    # The same in the two pane Commander (lf-1949): 6 rows high it has
    # two file rows and the status, no help, DELTA inverted on the last;
    # TAB still swaps the panes there; ENTER loads DELTA; grown to 20
    # rows both help rows are back over 14 file rows.
    cmd_shrink = down * 3 + grip_to(30 * 8 + 2, 8 * 8 + 2)
    cmd_grow = cmd_shrink + grip_to(30 * 8 + 2, 22 * 8 + 2, at=(30, 8))
    r = run(cmd_shrink, "cmd-shrink")
    screen(r, "cmd-shrink", [cmdwin(left, right, selection=3, h=6)])
    check(fails, "cmd-shrink-size", (r.peek("WinW"), r.peek("WinH"), r.peek("CmdRowsN"), r.peek("CmdSel0"),
                                     r.peek("CmdTop0")) == (30, 6, 2, 3, 2), sized(r))
    loaded(run(cmd_shrink + enter, "cmd-shrink-enter"), "cmd-shrink-enter", windows=2)
    r = run(cmd_shrink + tab, "cmd-shrink-tab")
    screen(r, "cmd-shrink-tab", [cmdwin(left, right, active=1, h=6, other_top=2)])
    r = run(cmd_grow, "cmd-grow")
    screen(r, "cmd-grow", [cmdwin(left, right, selection=3, h=20)])
    check(fails, "cmd-grow-size", (r.peek("WinW"), r.peek("WinH"), r.peek("CmdRowsN"), r.peek("CmdSel0"),
                                   r.peek("CmdTop0")) == (30, 20, 14, 3, 0), sized(r))
    loaded(run(cmd_grow + enter, "cmd-grow-enter"), "cmd-grow-enter", windows=2)
    # Narrower than 30 the grip stops at 30: both panes and the names whole.
    r = run(grip_to(10 * 8 + 2, 14 * 8 + 2), "cmd-narrow")
    screen(r, "cmd-narrow", [cmdwin(left, right)])
    # WINDOW > TILE with a calendar opened after it (lf-1964): the
    # Commander takes the top half full width, 32x11 at row 1, the
    # calendar the bottom half, so both panes are in view. Its title
    # clicked, TAB makes the right pane active, SHIFT+DOWN three times
    # moves its selection to DELTA and ENTER loads DELTA from that pane
    # (on the disk the right pane is RAM, so RAM has the files too).
    # A Commander active on its right pane keeps it at the TILE. Four
    # windows (a calendar, ABOUT and a second calendar after it): the
    # Commander keeps the top half, the others share the bottom one;
    # the second calendar, in front, closed to make room for the
    # notepad ENTER opens. lf-1949's guard (a pane out of view cannot
    # be made active) stays for a Commander narrowed by other means.
    tile = press(180, 3) + press(188, 35)
    calendar = press(180, 3) + press(188, 19)
    about = press(8, 3) + press(16, 11)
    front = press(20 * 8 + 2, 1 * 8 + 2)
    tile_cmd = calendar + tile + front
    tile_four = calendar + about + calendar + tile + press(2, 12 * 8 + 2) + front
    def tiled_state(r):
        return (r.peek("WinX"), r.peek("WinY"), r.peek("WinW"), r.peek("WinH"), r.peek("CmdActive"),
                r.peek("CmdSel0"), r.peek("CmdSel1"), r.peek("CmdPaneW1") > 0)
    for name, before, steps, others in [
            ("cmd-tile-tab", [], tile_cmd + tab, [(0, 12, 32, 11)]),
            ("cmd-tile-active", tab, tile_cmd, [(0, 12, 32, 11)]),
            ("cmd-tile-four", [], tile_four + tab, [(16, 17, 16, 6), (16, 12, 16, 5)])]:
        r = run(before + steps + down * 3, name, ram=fixtures)
        check(fails, name, tiled_state(r) == (0, 1, 32, 11, 1, 0, 3, True),
              f"x, y, width, height, active pane, selections, second pane in view {tiled_state(r)}")
        backs = [g + w[4:] for g, w in zip(others, [cal_win(0, 0), about_win(0, 0)])]
        screen(r, name + "-screen", backs + [cmdwin(left, left, active=1, selection=3, x=0, y=1, w=32, h=11)])
        r = run(before + steps + down * 3 + enter, name + "-enter", ram=fixtures)
        loaded(r, name + "-enter", windows=len(others) + 2)
    # The guard itself: a breakpoint makes the tile 16 wide when
    # CmdResized lays it out (the buffer stays 32x11, so nothing is
    # written past it); TAB then leaves the left pane active and
    # SHIFT+DOWN moves its selection.
    narrow = [(5, f"debug set_bp {syms['CmdResized']} {{}} {{debug write memory {syms['WinW']} 16}}")]
    r = run(narrow + calendar + tile + press(8 * 8 + 2, 1 * 8 + 2) + tab + down * 3, "cmd-tile-guard", ram=fixtures)
    check(fails, "cmd-tile-guard", tiled_state(r) == (0, 1, 16, 11, 0, 3, 0, False),
          f"x, y, width, height, active pane, selections, second pane in view {tiled_state(r)}")
    r = run(down + open_cmd + press(20, 35), "cmd-instance")
    # The second window closes; the first keeps its own selection/cache.
    check(fails, "cmd-instance", r.peek("WndCount") == 1 and r.peek("CmdSel0") == 1,
          f"windows {r.peek('WndCount')}, restored selection {r.peek('CmdSel0')}")
    r = run(open_cmd + delete + yes + press(20, 35) + delete + yes, "cmd-stale-list")
    if EXT:
        intact = read_disk_image(DISK) == {k: v for k, v in fixtures.items() if k != "ALPHA"}
    else:
        intact = r.bytes("RamDir", 64)[15::16] == bytes([0, 1, 1, 1])
    check(fails, "cmd-stale-list", r.peek("CmdStatus") == 6 and intact,
          f"status {r.peek('CmdStatus')}; stale ALPHA must not delete BETA")
    r = run(open_cmd * 3 + enter, "cmd-window-full")
    check(fails, "cmd-window-full", r.peek("WndCount") == 4 and r.peek("CmdStatus") == 7 and backend(r),
          f"windows {r.peek('WndCount')}, status {r.peek('CmdStatus')}, no existing window replaced")
    r = run(press(12, 27), "cmd-close")
    used = [b for b in heap_walk(r, syms["HeapBase"], r.peek("HeapEnd", 2)) if b[2]]
    check(fails, "cmd-close-heap", r.peek("WndCount") == 0 and not used,
          f"windows {r.peek('WndCount')}, allocated blocks {len(used)}")
    if not EXT:
        r = run(copy, "cmd-same-device")
        screen(r, "cmd-same-device", [cmdwin(left, right, status=b"SAME DEVICE")])
        return
    r = run(copy, "cmd-copy")
    screen(r, "cmd-copy", [cmdwin(left, ["ALPHA"], status=b"COPIED")])
    check(fails, "cmd-copy-bytes", r.bytes("RamHeap", 256) == fixtures["ALPHA"] and backend(r)
          and read_disk_image(DISK) == fixtures, "256 bytes copied to RAM, source disk intact, backend restored")
    other = doc("KEEP ME")
    r = run(copy, "cmd-no-overwrite", ram={"ALPHA": other})
    check(fails, "cmd-no-overwrite", r.peek("CmdStatus") == 3 and r.bytes("RamHeap", 256) == other,
          f"status {r.peek('CmdStatus')}, existing RAM file preserved")
    r = run(copy, "cmd-full", ram={f"RAM{i}": other for i in range(4)})
    check(fails, "cmd-full", r.peek("CmdStatus") == 5 and r.bytes("RamHeap", 1024) == other * 4,
          f"status {r.peek('CmdStatus')}, full RAM store unchanged")
    # A document opened from RAM retains that backend when saved from its new window.
    save = press(88, 3) + press(96, 27)
    r = run(copy + tab + enter + tap(5, 32) + save, "cmd-note-backend")
    check(fails, "cmd-note-backend", r.peek("NoteBackend") == 1 and backend(r)
          and r.bytes("RamHeap", 6) == b"XALPHA" and read_disk_image(DISK) == fixtures,
          "RAM note edited and saved to RAM; disk source and global backend unchanged")
    r = run(tab + copy, "cmd-copy-to-disk", files={}, ram={"ALPHA": fixtures["ALPHA"]})
    check(fails, "cmd-copy-to-disk", read_disk_image(DISK) == {"ALPHA": fixtures["ALPHA"]} and backend(r),
          "256 bytes copied from RAM to FAT12 disk")
    # Free directory entries, no free clusters: creation succeeds, writing fails.
    full_disk = {"FILLER": b"F" * (((1440 - DATA_SECTOR) // 2) * 1024)}
    r = run(tab + copy + copy, "cmd-disk-full", files=full_disk, ram={"ALPHA": fixtures["ALPHA"]})
    check(fails, "cmd-disk-full", r.peek("CmdStatus") == 5 and read_disk_image(DISK) == full_disk
          and r.bytes("RamHeap", 256) == fixtures["ALPHA"],
          "failed copy cleaned up; retry reports storage error, not target exists; RAM source intact")
    # Fault injection at BDOS CLOSE for the newly created target only. Return
    # the real BDOS error convention (A=FF, carry clear), not StClose's API.
    scratch = syms["RamHeap"] + 768
    fault = (f"debug write_block memory {scratch} [binary format H* 3effb7c9]; "
             f"debug set_bp 0xF37D {{[reg C] == 16 && [debug read memory {syms['DskMode']}] == 14}} "
             f"{{reg PC {scratch}}}")
    r = run([(5, fault)] + tab + copy, "cmd-close-error", files={}, ram={"ALPHA": fixtures["ALPHA"]})
    check(fails, "cmd-close-error", r.peek("CmdStatus") == 5 and read_disk_image(DISK) == {}
          and r.bytes("RamHeap", 256) == fixtures["ALPHA"],
          "BDOS close failure reported; failed target removed and RAM source intact")
    many = {f"FILE{i}": doc(f"FILE{i}") for i in range(8)}
    r = run(down * 6, "cmd-scroll", files=many)
    screen(r, "cmd-scroll", [cmdwin(list(many), [], selection=6, top=1)])
    for size in (257, 65536):
        content = b"Z" * size
        r = run(copy, f"cmd-large-{size}", files={"BIG": content})
        check(fails, f"cmd-large-{size}", r.peek("CmdStatus") == 4 and r.bytes("RamDir", 64) == bytes(64)
              and read_disk_image(DISK) == {"BIG": content}, "oversize copy refused without modifying either device")
    r = run([], "cmd-extensions", files={"ALPHA.TXT": other, "ALPHA": fixtures["ALPHA"]})
    screen(r, "cmd-extensions", [cmdwin(["ALPHA.TXT", "ALPHA"], [])])
    r = run(down + delete + yes, "cmd-delete-extension-safe", files={"ALPHA.TXT": other, "ALPHA": fixtures["ALPHA"]})
    check(fails, "cmd-extension-safe", read_disk_image(DISK) == {"ALPHA.TXT": other},
          "deleting ALPHA preserves ALPHA.TXT byte for byte")
    names83 = {"NOTES.TXT": doc("TEXT"), "NOTES.BAK": doc("BACKUP"), "ABCDEFGH.XYZ": doc("MAX NAME")}
    r = run(copy + tab + enter + tap(5, 32) + save, "cmd-83-roundtrip", files=names83)
    check(fails, "cmd-83-roundtrip", r.bytes("NoteName", 10) == b"NOTES.TXT\0"
          and r.bytes("RamHeap", 5) == b"XTEXT" and read_disk_image(DISK) == names83,
          "NOTES.TXT copied, opened and saved to RAM; NOTES.BAK and source unchanged")
    r = run(down * 2 + copy, "cmd-83-max", files=names83)
    check(fails, "cmd-83-max", r.bytes("RamDir", 13) == b"ABCDEFGH.XYZ\0"
          and r.bytes("RamHeap", 256) == names83["ABCDEFGH.XYZ"], "full 8.3 name and bytes preserved")
    r = run(enter, "cmd-invalid-note", files={"SHORT": b"short"})
    check(fails, "cmd-invalid-note", r.peek("WndCount") == 1 and r.peek("CmdStatus") == 10,
          "non-document refused without opening a notepad")



def sound_checks(syms, fails):
    """Execute PSG IN instructions on the Z80, snapshot immediately to RAM."""
    scratch = syms["CmdBuf"]
    records = scratch + 160
    def call(name):
        return bytes((0xcd, syms[name] & 255, syms[name] >> 8))
    # Snapshot helper lives in unused menu save-under, outside the script.
    reader = syms["MnSave"]
    # Use a small loop (R0..15 -> HL) to fit scratch.
    readcode = bytes((0x06, 16, 0x0e, 0, 0x79, 0xd3, 0xa0,
                      0xdb, 0xa2, 0x77, 0x23, 0x0c, 0x10, 0xf6,
                      0x3e, 14, 0xd3, 0xa0, 0xc9))
    def snap(dest):
        return bytes((0x21, dest & 255, dest >> 8, 0xcd, reader & 255, reader >> 8))
    for name, sound, enabled, busy in (("click", 0, 1, 0), ("beep", 1, 1, 0),
                                       ("off", 1, 0, 0), ("tape", 1, 1, 1)):
        code = snap(records) + bytes((0x3e, sound)) + call("SndPlay") + snap(records + 16) + bytes((0xaf, 0xc9))
        setup = (f"debug write_block memory {scratch} [binary format H* {code.hex()}]; "
                 f"debug write_block memory {reader} [binary format H* {readcode.hex()}]; "
                 f"debug write memory {syms['SetSound']} {enabled}; "
                 f"debug write memory {syms['TapeBusy']} {busy}; "
                 f"debug set_bp {syms['SetKey']} {{[pc_in_slot 2]}} {{reg PC {scratch}}}; "
                 f"debug set_bp {syms['SndPlay']} {{}} {{set ::sndstart [machine_info time]}}; "
                 f"debug set_bp {scratch + 11} {{}} {{note \"sound cycles [expr {{round(([machine_info time] - $::sndstart) * 3579545)}}]\"}}")
        opened = [(5, f"debug write memory {syms['PtrX']} 20; debug write memory {syms['PtrY']} 4"),
                  (5, "key_down 6 2"), (5, "key_up 6 2"),
                  (5, f"debug write memory {syms['PtrY']} 20"),
                  (5, "key_down 6 2"), (5, "key_up 6 2")]
        steps = opened + [(5, "plug joyporta mouse"), (5, setup),
                          (3, "key_down 7 128"), (3, "key_up 7 128")]
        r = Run(syms, steps, "sound-" + name)
        before = r.ram[records-WORK:records-WORK+16]
        after = r.ram[records-WORK+16:records-WORK+32]
        expected = bytearray(before)
        if enabled and not busy:
            for reg, val in {0: (60, 111)[sound], 1: 0, 7: (before[7] & 192) | 62,
                             8: 16, 11: (3, 24)[sound], 12: 0, 13: 0}.items():
                expected[reg] = val
        cycles = [int(line.split()[-1]) for line in r.log.splitlines() if line.startswith("sound cycles")]
        check(fails, "sound-" + name, after == expected and r.peek("Dropped", 2) == 0
              and len(cycles) == 1 and 0 < cycles[0] < 1000,
              f"PSG {after.hex()}, expected {expected.hex()}, Dropped {r.peek('Dropped', 2)}; " +
              "; ".join(line for line in r.log.splitlines() if line.startswith("sound cycles")))
        if name == "beep":
            reset = f"debug write memory {syms['PtrX']} 120; debug write memory {syms['PtrY']} 90"
            dest = records + 32
            probe = bytes((0x3e, 15, 0xd3, 0xa0, 0xdb, 0xa2,
                           0x32, dest & 255, dest >> 8, 0x3e, 14, 0xd3, 0xa0,
                           0xc3, syms["MainLoop"] & 255, syms["MainLoop"] >> 8))
            read15 = (f"debug write_block memory {scratch+80} [binary format H* {probe.hex()}]; "
                      f"set ::r15bp [debug set_bp {syms['MainLoop']} {{}} "
                      f"{{debug remove_bp $::r15bp; reg PC {scratch+80}}}]")
            moved = Run(syms, steps + [(5, reset), (5, "mouse_move 20 -30"), (10, read15), (5, "")], "sound-mouse")
            check(fails, "sound-mouse", moved.ptr() == (130, 75) and moved.ram[records-WORK+32] == after[15] == before[15]
                  and moved.peek("Dropped", 2) == 0, f"pointer {moved.ptr()}, R15 {after[15]:02x}")

    # Exercise real transfer entry/exit paths with a deterministic BIOS stub.
    # During each BIOS call the stub requests a beep and records ownership.
    for target, failure in (("TapeSave", False), ("TapeSave", True), ("TapeOpen", True)):
        stub = reader + 40
        busyrec = records + 40
        bioscode = bytes((0x3a, syms["TapeBusy"] & 255, syms["TapeBusy"] >> 8,
                          0x32, busyrec & 255, busyrec >> 8, 0x3e, 1))
        bioscode += call("SndPlay") + bytes((0x37 if failure else 0xaf, 0xc9))
        prelude = b""
        if target == "TapeOpen":
            prelude = bytes((0x21, syms["SetName"] & 255, syms["SetName"] >> 8, 0x06, 1))
        code = snap(records) + prelude + call(target) + snap(records + 16) + bytes((0xaf, 0xc9))
        setup = (f"debug write_block memory {scratch} [binary format H* {code.hex()}]; "
                 f"debug write_block memory {reader} [binary format H* {readcode.hex()}]; "
                 f"debug write_block memory {stub} [binary format H* {bioscode.hex()}]; "
                 f"debug write memory {syms['TapeLen']} 0; debug write memory {syms['TapeLen']+1} 0; "
                 f"debug set_bp {syms['TapeBiosJump']} {{}} {{reg PC {stub}}}; "
                 f"debug set_bp {syms['SetKey']} {{[pc_in_slot 2]}} {{reg PC {scratch}}}")
        r = Run(syms, opened + [(5, setup), (3, "key_down 7 128"), (3, "key_up 7 128")],
                f"sound-transfer-{target}-{failure}")
        check(fails, f"sound-transfer-{target}-{failure}",
              r.ram[busyrec-WORK] == 1 and r.peek("TapeBusy") == 0
              and r.ram[records-WORK:records-WORK+16] == r.ram[records-WORK+16:records-WORK+32],
              "BIOS owns PSG, nested beep changes no registers, ownership clears on return")

    # Observe the real UI call sites while a SETTINGS window remains open.
    # The register tests above verify what each observed SndPlay call does.
    observe = (f"debug write memory {records} 0; debug write memory {records+1} 0; "
               f"debug set_bp {syms['SndPlay']} {{}} {{"
               f"set a [expr {{{records} + [reg A]}}]; "
               "debug write memory $a [expr {[debug read memory $a] + 1}]}")
    timing = (f"debug set_bp {syms['FrameWatch']} {{}} {{set ::framestart [machine_info time]}}; "
              f"debug set_bp {syms['MainLoop']} {{}} {{if {{[info exists ::framestart]}} {{note \"frame us [expr {{round(([machine_info time] - $::framestart) * 1000000)}}]\"}}}}")
    menu = Run(syms, opened + [(5, observe + "; " + timing)] + opened, "sound-menu-settings")
    lines = [(i + 1, 1, label, False) for i, label in enumerate(
        (b"POINTER RAMP", b"MOUSE Y INVERT", b"BACKEND", b"SOUND", b"KEY PTR", b"DESKTOP", b"WRAP"))]
    lines += [(i + 1, 16, label, i == 0) for i, label in enumerate(
        (b"[MED ]", b"[OFF ]", b"[DISK]" if EXT else b"[RAM ]",
         b"[ON  ]", b"[ON  ]", b"[DOTS]", b"[ON  ]", b"[SAVE]", b"[DONE]"))]
    expected = compose(expected_nt(), [(6, 6, 24, SET_H, b"SETTINGS", lines),
                                       (8, 7, 24, SET_H, b"SETTINGS", lines)])
    frame_us = [int(line.split()[-1]) for line in menu.log.splitlines() if line.startswith("frame us")]
    check(fails, "sound-menu-settings", menu.peek("WndCount") == 2 and menu.peek("TapeBusy") == 0
          and menu.ram[records-WORK] == 1 and menu.peek("Dropped", 2) == 0 and menu.nt() == expected,
          f"windows {menu.peek('WndCount')}, clicks {menu.ram[records-WORK]}, "
          f"TapeBusy {menu.peek('TapeBusy')}, Dropped {menu.peek('Dropped', 2)}, "
          f"crc32 {zlib.crc32(menu.nt()):08x}/{zlib.crc32(expected):08x}, max frame {max(frame_us)} us")
    message = syms["SetSaveError"]
    alertcode = bytes((0x21, message & 255, message >> 8, 0x11, 0, 0)) + call("DlgAlert") + bytes((0xaf, 0xc9))
    alertsetup = (observe + f"; debug write_block memory {reader} [binary format H* {alertcode.hex()}]; "
                  f"debug set_bp {syms['SetKey']} {{[pc_in_slot 2]}} {{reg PC {reader}}}")
    alertsteps = opened + [(5, alertsetup), (3, "key_down 7 128"), (3, "key_up 7 128")]
    alert = Run(syms, alertsteps, "sound-alert-settings")
    check(fails, "sound-alert-settings", alert.peek("DgOpenFlag") == 1
          and alert.ram[records-WORK+1] == 1 and alert.peek("Dropped", 2) == 0,
          "alert calls BEEP with SETTINGS open")
    answer = Run(syms, alertsteps + [(3, "key_down 7 128"), (3, "key_up 7 128"), (5, "")],
                 "sound-dialog-click")
    check(fails, "sound-dialog-click", answer.peek("DgOpenFlag") == 0
          and answer.ram[records-WORK] == 1 and answer.peek("Dropped", 2) == 0,
          "dialogue answer calls CLICK")



def keyptr_checks(syms, fails):
    for enabled in (0, 1):
        for shift in (0, 1):
            steps = [(5, f"debug write memory {syms['SetKeyPtr']} {enabled}")]
            if shift:
                steps += [(5, "key_down 6 1")]
            steps += [(5, "key_down 8 128"), (20, "key_up 8 128"),
                      (5, "key_down 8 64"), (10, "key_up 8 64"), (5, "")]
            name = f"keyptr-{enabled}-shift-{shift}"
            r = Run(syms, steps, name)
            hx, hy = r.peek("HeldX"), r.peek("HeldY")
            moving = enabled and not shift
            want = (120 + ramp(hx), 90 + ramp(hy)) if moving else (120, 90)
            check(fails, name, r.ptr() == want and
                  ((19 <= hx <= 21 and 9 <= hy <= 11) if moving else (hx, hy) == (0, 0)),
                  f"pointer {r.ptr()}, expected {want}; HeldX/Y {hx}/{hy}")
    # Switch OFF during a held direction: clear the previous ramp and counters.
    disable = (f"debug write memory {syms['SetKeyPtr']} 0; "
               f"debug write memory {syms['PtrX']} 120; debug write memory {syms['PtrY']} 90")
    r = Run(syms, [(5, "key_down 8 192"), (12, disable), (10, "")], "keyptr-disable-held")
    check(fails, "keyptr-disable-held", r.ptr() == (120, 90) and
          all(r.peek(n) == 0 for n in ("HeldX", "HeldY", "HoldCnt", "Dirs")),
          f"pointer {r.ptr()}; disabled ramp/counters zero")
    r = Run(syms, [(5, "plug joyporta mouse"), (5, "exec xdotool mousemove 300 200"),
                   (5, disable), (5, "mouse_move 20 -30"), (10, "key_down 6 2"),
                   (5, "key_up 6 2"), (5, "")], "keyptr-off-mouse-ctrl")
    check(fails, "keyptr-off-mouse-ctrl", r.ptr() == (130, 75) and r.counts()[1] == 1,
          f"mouse pointer {r.ptr()}, CTRL presses {r.counts()[1]}")


def lattice_checks(syms, fails):
    """Isolate the background effect: no window redraw or name-table writes."""
    def press(x, y):
        return [(5, f"debug write memory {syms['PtrX']} {x}; debug write memory {syms['PtrY']} {y}"),
                (5, "key_down 6 2"), (5, "key_up 6 2")]
    opened = press(20, 4) + press(30, 20)
    patterns = (bytes(8), bytes((0xaa, 0x55) * 4), bytes((0xff, 0x55) * 4), bytes((0xaa, 0x55) * 4))
    w = wall_pic()
    for windows in range(3):
        base = opened * windows + [(10, "")]
        before = Run(syms, base, f"lattice-before-{windows}")
        # IMAGE (3) changes cells: the picture's, where the desktop shows
        want_wall = bytearray(before.nt())
        for r in range(w["h"]):
            for c in range(w["w"]):
                at = (w["y"] + r) * COLS + w["x"] + c
                if want_wall[at] == 0x80:
                    want_wall[at] = w["map"][r * w["w"] + c]
        for value in (0, 1, 2, 3, 255):
            # A one-shot breakpoint calls the actual ROM routine, then resumes.
            scratch = syms['CmdBuf']
            target = syms['SetApplyLattice']
            resume = syms['MainLoop']
            code = bytes((0xcd, target & 255, target >> 8, 0xc3, resume & 255, resume >> 8))
            inject = (f"debug write memory {syms['SetLattice']} {value}; "
                      f"debug write_block memory {scratch} [binary format H* {code.hex()}]; "
                      f"set ::latticebp [debug set_bp {resume} {{}} {{debug remove_bp $::latticebp; reg PC {scratch}}}]")
            r = Run(syms, base + [(5, inject), (10, "")], f"lattice-pattern-{windows}-{value}")
            pattern = patterns[value if value < 4 else 1]
            expected = bytearray(before.vram)
            for bank in (0, 0x800, 0x1000):
                start = bank + 0x80 * 8
                expected[start:start+16] = pattern + b"\xff" + pattern[1:]
            check(fails, f"lattice-pattern-{windows}-{value}",
                  all(r.vram[bank+0x400:bank+0x800] == expected[bank+0x400:bank+0x800]
                      for bank in (0, 0x800, 0x1000))
                  and r.peek("SetLattice") == (value if value < 4 else 1),
                  "eight lattice and eight rule bytes in all banks; adjacent tiles unchanged")
            if value == 3:
                check(fails, f"lattice-nt-{windows}-{value}",
                      r.nt() == bytes(want_wall) and r.bytes("ShadowNT", 768) == bytes(want_wall),
                      f"{windows} windows: the picture where the desktop shows, crc32 {zlib.crc32(r.nt()):08x}"
                      f"/{zlib.crc32(bytes(want_wall)):08x}")
                continue
            check(fails, f"lattice-nt-{windows}-{value}",
                  r.nt() == before.nt() and r.bytes("ShadowNT", 768) == before.bytes("ShadowNT", 768),
                  f"{windows} windows: unchanged name-table crc32 {zlib.crc32(r.nt()):08x}")


def settings_checks(syms, fails):
    lattice_checks(syms, fails)
    keyptr_checks(syms, fails)
    backend = 5 if EXT else 1
    defaults = bytes((0x4D, SET_VERSION, 1, 0, backend, 1, 1, 1))
    def press(x, y):
        return [(5, f"debug write memory {syms['PtrX']} {x}; debug write memory {syms['PtrY']} {y}"),
                (5, "key_down 6 0x02"), (5, "key_up 6 0x02")]
    r = Run(syms, press(20, 4) + press(30, 20) + [(10, "")], "settings-menu")
    check(fails, "settings-menu", r.peek("WndCount") == 1 and r.peek("WinApp", 2) == syms["AppSettings"],
          "MSX DESK > SETTINGS opens the settings window")
    def tap(row, mask, shift=False):
        extra = "; key_down 6 1" if shift else ""
        release = "; key_up 6 1" if shift else ""
        return [(3, f"key_down {row} {mask}{extra}"), (3, f"key_up {row} {mask}{release}")]

    opened = press(20, 4) + press(30, 20)
    def lines_for(speed, inv, device, focus, sound=1, keyptr=1, lattice=1, wrap=1, kb=0):
        labels = [b"[SLOW]", b"[MED ]", b"[FAST]"]
        buttons = [labels[speed], b"[ON  ]" if inv else b"[OFF ]",
                   {5: b"[DISK]", 4: b"[BANK]"}.get(device, b"[RAM ]"),
                   b"[ON  ]" if sound else b"[OFF ]", b"[ON  ]" if keyptr else b"[OFF ]",
                   (b"[NONE]", b"[DOTS]", b"[GRID]", b"[IMG ]")[lattice], b"[ON  ]" if wrap else b"[OFF ]",
                   b"[SAVE]", b"[DONE]"]
        lines = [(i + 1, 1, label, False) for i, label in enumerate(
            (b"POINTER RAMP", b"MOUSE Y INVERT", b"BACKEND", b"SOUND", b"KEY PTR", b"DESKTOP", b"WRAP"))]
        lines += [(i + 1, 16, label, i == focus) for i, label in enumerate(buttons)]
        if device == 4:                 # the bank's size follows the label
            lines.append((3, 9, f"{kb} KB".encode(), False))
        return lines

    def verify(steps, name, speed, inv, device, focus, closed=False, sound=1, keyptr=1, lattice=1, wrap=1):
        r = Run(syms, steps + [(10, "")], name)
        lines = lines_for(speed, inv, device, focus, sound, keyptr, lattice, wrap, kb=bank_kb(r))
        want = compose(expected_nt(wall=lattice == 3), [] if closed else [(6, 6, 24, SET_H, b"SETTINGS", lines)])
        pattern = (bytes(8), bytes((0xaa, 0x55) * 4), bytes((0xff, 0x55) * 4), bytes((0xaa, 0x55) * 4))[lattice]
        tiles = pattern + b"\xff" + pattern[1:]
        check(fails, name, zlib.crc32(r.nt()) == zlib.crc32(want)
              and all(r.vram[bank+0x400:bank+0x410] == tiles for bank in (0, 0x800, 0x1000))
              and r.bytes("SetRec", 8) == bytes((0x4d, SET_VERSION, speed, inv, device, sound, keyptr, lattice))
              and r.peek("SetWrap") == wrap
              and r.peek("StBackend") == device
              and r.peek("AccelPtr", 2) == syms["AccelTabs"] + speed * 5,
              f"crc32 {zlib.crc32(r.nt()):08x}, expected {zlib.crc32(want):08x}; record {r.bytes('SetRec', 8).hex()}")
        return r

    verify(opened, "settings-values", 1, 0, backend, 0)
    for control in ("mouse", "key"):
        keys = tap(7, 8) * 3 + tap(7, 128)
        if control == "mouse":
            keys = [(5, "plug joyporta mouse"),
                    (5, f"debug write memory {syms['PtrX']} 180; debug write memory {syms['PtrY']} 82"),
                    (5, "exec xdotool mousedown 1"), (5, "exec xdotool mouseup 1")]
        verify(opened + keys, "settings-sound-" + control, 1, 0, backend, 3, sound=0)
    # Real mouse button events; pointer placement avoids host acceleration.
    def click(row, x=6, y=6):
        return [(5, f"debug write memory {syms['PtrX']} {(x + 16) * 8 + 4}; debug write memory {syms['PtrY']} {(y + 1 + row) * 8 + 2}"),
                (5, "exec xdotool mousedown 1"), (5, "exec xdotool mouseup 1")]
    steps = [(5, "plug joyporta mouse")] + opened
    speed, inv, device = 1, 0, backend
    for n, row in enumerate((0, 0, 0, 1, 1, 2, 2, 7, 8)):
        steps += click(row)
        if row == 0:
            speed = (speed + 1) % 3
        elif row == 1:
            inv ^= 1
        elif row == 2:
            device = ring_step(device)
        r = verify(steps, f"settings-click-{n}", speed, inv, device, row, row == 8)
    # Keyboard increment, wrap, decrement, focus in both directions, SAVE and DONE.
    # The backend goes round RAM, BANK and DISK (where present) both ways
    # and is left on RAM.
    steps = list(opened)
    cases = [(tap(7, 128), 2, 0, backend, 0),
             (tap(8, 128, True), 0, 0, backend, 0),
             (tap(8, 16, True), 2, 0, backend, 0),
             (tap(8, 64, True), 2, 0, backend, 1),
             (tap(7, 128), 2, 1, backend, 1),
             (tap(8, 16, True), 2, 0, backend, 1),
             (tap(7, 8), 2, 0, backend, 2),
             (tap(7, 128), 2, 0, ring_step(backend), 2),
             (tap(8, 16, True), 2, 0, backend, 2),
             (tap(7, 128), 2, 0, ring_step(backend), 2)]
    device = ring_step(backend)
    while device != 1:
        device = ring_step(device)
        cases.append((tap(7, 128), 2, 0, device, 2))
    cases += [(tap(8, 32, True), 2, 0, 1, 1),
             (tap(7, 128), 2, 1, 1, 1),
             (tap(7, 8) * 6, 2, 1, 1, 7),
             (tap(7, 128), 2, 1, 1, 7)]
    for n, (keys, speed, inv, device, focus) in enumerate(cases):
        steps += keys
        r = verify(steps, f"settings-key-{n}", speed, inv, device, focus)
    saved = set_record(2, 1, 1)
    def file_bytes(r):
        return read_disk_image(DISK).get("SETTINGS") if EXT else r.bytes("RamHeap", len(saved))
    check(fails, "settings-ui-save", file_bytes(r) == saved, "SAVE writes changed record, icons included")

    # Two instances share values, including the hidden window's cached buffer,
    # but retain separate button focus. Exercise both keyboard and mouse paths.
    for control in ("key", "click"):
        for row, values in enumerate(((2, 0, backend), (1, 1, backend), (1, 0, ring_step(backend)))):
            rear_focus = (row + 1) % 3
            two = [(5, "plug joyporta mouse")] + opened + tap(7, 8) * rear_focus + opened
            two += tap(7, 8) * row + tap(7, 128) if control == "key" else click(row, 8, 7)
            name = f"settings-two-{control}-{row}"
            r = Run(syms, two + [(10, "")], name)
            expected = set_record(*values)
            check(fails, name + "-record", r.peek("WndCount") == 2
                  and r.bytes("WndZ", 2) == bytes((1, 0)) and r.bytes("SetRec", len(expected)) == expected,
                  f"two windows, record {r.bytes('SetRec', 8).hex()}")
            for slot, focus in ((0, rear_focus), (1, row)):
                record = syms["WndTab"] + slot * syms["WNDRECSZ"]
                buf = r.peek16_at(record + syms["WR_BUFP"]) - WORK
                state = r.peek16_at(record + syms["WR_STATEP"]) - WORK
                want = window_buffer(24, SET_H, b"SETTINGS", slot == 1, lines_for(*values, focus, kb=bank_kb(r)))
                actual = r.ram[buf:buf + len(want)]
                check(fails, name + f"-buffer-{slot}", actual == want and r.ram[state] == focus,
                      f"crc32 {zlib.crc32(actual):08x}, expected {zlib.crc32(want):08x}; focus {r.ram[state]}")
            remaining = two + tap(7, 4)  # ESC must expose the updated rear buffer.
            verify(remaining, name + "-close", *values, rear_focus)
            remaining += tap(7, 8) * (7 - rear_focus) + tap(7, 128)
            r = verify(remaining, name + "-save", *values, 7)
            check(fails, name + "-file", file_bytes(r) == expected,
                  f"SAVE from the remaining window writes {expected.hex()}")

    # Change after saving, then DONE: the stored bytes must stay identical.
    steps += tap(8, 32, True) * 6 + tap(7, 128)
    verify(steps, "settings-unsaved", 2, 0, 1, 1)
    steps += tap(7, 8) * 7 + tap(7, 128)
    r = verify(steps, "settings-done", 2, 0, 1, 8, True)
    check(fails, "settings-done-file", file_bytes(r) == saved, "DONE preserves saved file")
    # Invoke real SetLoad/SetApply at the next SetKey call after clearing RAM.
    # The SetKey breakpoints fire only in the cartridge's slot ([pc_in_slot 2]):
    # the BDOS pages the disk ROM into page 1, and since lf-1965 it runs an
    # instruction at SetKey's address inside StOpen, which the redirect hijacked.
    clear = "; ".join(f"debug write memory {syms['SetRec'] + i} 0" for i in range(8))
    scratch = syms['CmdBuf']
    code = bytes([0xcd, syms['SetLoad'] & 255, syms['SetLoad'] >> 8,
                  0xf5, 0xd1, 0x7b, 0x32, (scratch + 30) & 255, (scratch + 30) >> 8,
                  0xcd, syms['SetApply'] & 255, syms['SetApply'] >> 8, 0x3e, 1, 0xc9])
    steps += opened + [(5, clear + f"; debug write_block memory {scratch} [binary format H* {code.hex()}]; "
                                f"debug set_bp {syms['SetKey']} {{[pc_in_slot 2]}} {{reg PC {scratch}}}")] + tap(7, 128)
    verify(steps, "settings-ui-reload", 2, 1, 1, 0)
    # SAVE with sound OFF, clear all eight bytes, then load through real storage.
    off = opened + tap(7, 8) * 3 + tap(7, 128) + tap(7, 8) * 4 + tap(7, 128)
    r = verify(off, "settings-sound-save", 1, 0, backend, 7, sound=0)
    check(fails, "settings-sound-file", file_bytes(r) == set_record(1, 0, backend, sound=0),
          "SAVE persists SOUND OFF")
    off += [(5, clear + f"; debug write_block memory {scratch} [binary format H* {code.hex()}]; "
                       f"debug set_bp {syms['SetKey']} {{[pc_in_slot 2]}} {{reg PC {scratch}}}")] + tap(7, 128)
    verify(off, "settings-sound-reload", 1, 0, backend, 7, sound=0)
    for control in ("mouse", "key"):
        toggle = click(4) if control == "mouse" else tap(7, 8) * 4 + tap(7, 128)
        base = [(5, "plug joyporta mouse")] + opened + toggle
        verify(base, "settings-keyptr-" + control, 1, 0, backend, 4, keyptr=0)
        again = click(4) if control == "mouse" else tap(8, 16, True)
        verify(base + again, "settings-keyptr-wrap-" + control, 1, 0, backend, 4)
    off = opened + tap(7, 8) * 4 + tap(7, 128) + tap(7, 8) * 3 + tap(7, 128)
    r = verify(off, "settings-keyptr-save", 1, 0, backend, 7, keyptr=0)
    check(fails, "settings-keyptr-file", file_bytes(r) == set_record(1, 0, backend, keyptr=0),
          "SAVE persists KEY PTR OFF")
    reload = (clear + f"; debug write_block memory {scratch} [binary format H* {code.hex()}]; "
              f"debug set_bp {syms['SetKey']} {{[pc_in_slot 2]}} {{reg PC {scratch}}}")
    # DESKTOP (LATTICE before lf-1948) cycles through all four values in
    # both directions, by real mouse/key input: GRID, IMAGE, NONE, DOTS.
    for control in ("mouse", "key"):
        base = [(5, "plug joyporta mouse")] + opened
        if control == "key":
            base += tap(7, 8) * 5
        for n, value in enumerate((2, 3, 0, 1)):
            base += click(5) if control == "mouse" else tap(8, 128, True)
            verify(base, f"lattice-{control}-{n}", 1, 0, backend, 5, lattice=value)
        if control == "key":
            verify(base + tap(8, 16, True) * 2, "lattice-key-left-wrap",
                   1, 0, backend, 5, lattice=3)
    lattice_save = opened + tap(7, 8) * 5 + tap(7, 128) + tap(7, 8) * 2 + tap(7, 128)
    r = verify(lattice_save, "lattice-save", 1, 0, backend, 7, lattice=2)
    check(fails, "lattice-file", file_bytes(r) == set_record(1, 0, backend, lattice=2),
          "SAVE persists GRID")
    verify(lattice_save + [(5, reload)] + tap(7, 128), "lattice-reload",
           1, 0, backend, 7, lattice=2)
    if not EXT:
        legacy = bytes((0x4d, 3, 2, 1, 1, 0, 0))
        migrate = (f"debug write_block memory {syms['RamHeap']} [binary format H* {legacy.hex()}]; "
                   f"debug write memory {syms['RamDir'] + syms['RAMOFFSIZE']} 7; " + reload)
        r = verify(lattice_save + [(5, migrate)] + tap(7, 128), "lattice-v3-migrate",
                   2, 1, 1, 7, sound=0, keyptr=0)
        check(fails, "lattice-v3-carry", r.ram[scratch + 30 - WORK] & 1 == 0,
              "v3 retains fields, defaults lattice to DOTS, carry clear")
    for control in ("key", "mouse"):
        two = [(5, "plug joyporta mouse")] + opened + opened
        two += tap(7, 8) * 5 + tap(7, 128) if control == "key" else click(5, 8, 7)
        r = Run(syms, two + [(10, "")], "lattice-two-" + control)
        windows = [(6, 6, 24, SET_H, b"SETTINGS", lines_for(1, 0, backend, 0, lattice=2)),
                   (8, 7, 24, SET_H, b"SETTINGS", lines_for(1, 0, backend, 5, lattice=2))]
        check(fails, "lattice-two-" + control, r.nt() == compose(expected_nt(), windows),
              f"both windows composed, crc32 {zlib.crc32(r.nt()):08x}")
        for slot, focus in ((0, 0), (1, 5)):
            record = syms["WndTab"] + slot * syms["WNDRECSZ"]
            buf = r.peek16_at(record + syms["WR_BUFP"]) - WORK
            want = window_buffer(24, SET_H, b"SETTINGS", slot == 1,
                                 lines_for(1, 0, backend, focus, lattice=2))
            check(fails, f"lattice-two-{control}-buffer-{slot}", r.ram[buf:buf+len(want)] == want,
                  "cached window and its independent focus preserved")
        verify(two + tap(7, 4), "lattice-two-close-" + control, 1, 0, backend, 0, lattice=2)

    verify(off + [(5, reload)] + tap(7, 128), "settings-keyptr-reload", 1, 0, backend, 7, keyptr=0)
    if not EXT:
        legacy = bytes((0x4d, 2, 2, 1, 1, 0))
        migrate = (f"debug write_block memory {syms['RamHeap']} [binary format H* {legacy.hex()}]; "
                   f"debug write memory {syms['RamDir'] + syms['RAMOFFSIZE']} 6; " + reload)
        r = verify(off + [(5, migrate)] + tap(7, 128), "settings-v2-migrate", 2, 1, 1, 7, sound=0)
        check(fails, "settings-v2-carry", r.ram[scratch + 30 - WORK] & 1 == 0,
              "previous version loads without carry")
    if not EXT:
        # RAM backend directory length is changed to a genuine five-byte v1 file.
        # Locate the saved file's directory entry through RamDir's fixed layout.
        legacy = bytes((0x4d, 1, 2, 1, 1))
        migrate = (f"debug write_block memory {syms['RamHeap']} [binary format H* {legacy.hex()}]; "
                   f"debug write memory {syms['RamDir'] + syms['RAMOFFSIZE']} 5; " +
                   clear + f"; debug write_block memory {scratch} [binary format H* {code.hex()}]; "
                   f"debug set_bp {syms['SetKey']} {{[pc_in_slot 2]}} {{reg PC {scratch}}}")
        verify(opened + tap(7, 8) * 7 + tap(7, 128) + [(5, migrate)] + tap(7, 128),
               "settings-v1-migrate", 2, 1, 1, 7)
    if not EXT:
        code = bytes([0xcd, syms['SetApply'] & 255, syms['SetApply'] >> 8, 0x3e, 1, 0xc9])
        inject = (f"debug write memory {syms['SetDevice']} 5; debug write memory {syms['SetBackend']} 5; "
                  f"debug write_block memory {scratch} [binary format H* {code.hex()}]; "
                  f"debug set_bp {syms['SetKey']} {{[pc_in_slot 2]}} {{reg PC {scratch}}}")
        verify(opened + [(5, inject)] + tap(7, 128), "settings-no-drive-fallback", 1, 0, 1, 0)
    # 0: the pointer follows the hand, host up is screen up; 1: upside down
    for inv, want in ((0, (120, 75)), (1, (120, 105))):
        reset = (f"debug write memory {syms['PtrX']} 120; debug write memory {syms['PtrY']} 90; "
                 f"debug write memory {syms['SetInvertY']} {inv}")
        r = Run(syms, [(10, "plug joyporta mouse"), (10, "exec xdotool mousemove 300 200"),
                       (10, reset), (10, "mouse_move 0 -30"), (10, "")], f"settings-mouse-{inv}")
        check(fails, f"settings-mouse-{inv}", r.ptr() == want,
              f"Y invert {inv}, host up 30: pointer {r.ptr()}, expected {want}")
    if EXT:
        # Every record up to version 4 loads with the default icons; a
        # version 5 record brings its own, clamped where they are damaged,
        # and WRAP on; a version 6 record carries WRAP.
        moved = desk_table(clock=(0, 1, 6), about=(1, 20, 12))
        v5 = bytes((0x4D, 5, 0, 0, 1, 0, 0, 2)) + desk_bytes(moved)
        v6 = set_record(0, 0, 1, 0, 0, 2, table=moved, wrap=0)
        for name, data, expected in (
                ("v2-off", bytes((0x4D, 2, 0, 0, 1, 0)), bytes((0x4D, 6, 0, 0, 1, 0, 1, 1))),
                ("v3-off", bytes((0x4D, 3, 0, 0, 1, 0, 0)), bytes((0x4D, 6, 0, 0, 1, 0, 0, 1))),
                ("v4-grid", bytes((0x4D, 4, 0, 0, 1, 0, 0, 2)), bytes((0x4D, 6, 0, 0, 1, 0, 0, 2))),
                ("v4-fields", bytes((0x4D, 4, 255, 255, 255, 255, 255, 255)), defaults),
                ("v4-short", bytes((0x4D, 4, 1, 0, backend, 1, 1)), defaults),
                ("v5-icons", v5, v6[:26] + b"\1"),
                ("v5-fields", v5[:8] + bytes(18), bytes((0x4D, 6, 0, 0, 1, 0, 0, 2)) + bytes((0, 0, 1)) * 6 + b"\1"),
                ("v5-clamp", v5[:8] + b"\xff" * 18, bytes((0x4D, 6, 0, 0, 1, 0, 0, 2)) + bytes((1, 30, 20)) * 6 + b"\1"),
                ("v5-short", v5[:-1], defaults + desk_bytes() + b"\1"),
                ("v5-long", v5 + b"x", defaults + desk_bytes() + b"\1"),
                ("v6-wrap-off", v6, v6),
                ("v6-wrap-clamp", v6[:-1] + b"\xff", v6[:-1] + b"\1"),
                ("v6-short", set_record(1, 0, backend)[:-1], defaults + desk_bytes() + b"\1"),
                ("v6-long", set_record(1, 0, backend) + b"x", defaults + desk_bytes() + b"\1"),
                ("v3-short", bytes((0x4D, 3, 0, 0, 1, 0)), defaults),
                ("v3-long", bytes((0x4D, 3, 0, 0, 1, 0, 0, 1)), defaults),
                ("v2-long", bytes((0x4D, 2, 0, 0, 1, 0, 0)), defaults),
                ("v1-long", bytes((0x4D, 1, 0, 0, 1, 0)), defaults),
                ("v2-short", bytes((0x4D, 2, 0, 0, 1)), defaults),
                ("valid", bytes((0x4D, 1, 0, 0, 1)), bytes((0x4D, 6, 0, 0, 1, 1, 1, 1))),
                ("magic", bytes((0, 1, 0, 0, 1)), defaults),
                ("version", bytes((0x4D, 99, 0, 0, 1)), defaults),
                ("short", b"M\1", defaults),
                ("fields", bytes((0x4D, 1, 255, 255, 255)), defaults)):
            r = Run(syms, [(10, "")], "settings-boot-" + name, files={"SETTINGS": data})
            expected = expected if len(expected) > 8 else expected + desk_bytes() + b"\1"
            pattern = (bytes(8), bytes((0xaa, 0x55) * 4), bytes((0xff, 0x55) * 4))[expected[7]]
            table = [tuple(expected[8 + i * 3:11 + i * 3]) for i in range(6)]
            check(fails, "settings-boot-" + name, r.bytes("SetRec", SET_SIZE) == expected
                  and all(r.vram[bank+0x400:bank+0x410] == pattern + b"\xff" + pattern[1:]
                          for bank in (0, 0x800, 0x1000))
                  and r.peek("StBackend") == expected[4]
                  and r.peek("AccelPtr", 2) == syms["AccelTabs"] + 5 * expected[2]
                  and r.nt() == expected_nt(table),
                  f"record {r.bytes('SetRec', SET_SIZE).hex()}, desktop crc32 {zlib.crc32(r.nt()):08x}")


def arrange_checks(syms, fails):
    """Menu-driven arrangements against arithmetic and compositor oracles."""
    print("arrange:")

    def press(x, y):
        return [(5, f"debug write memory {syms['PtrX']} {x}; debug write memory {syms['PtrY']} {y}; "
                    f"debug write memory {syms['EvLastX']} {x}; debug write memory {syms['EvLastY']} {y}"),
                (5, "key_down 6 0x02"), (5, "key_up 6 0x02")]

    cascade = press(180, 3) + press(188, 27)
    tile = press(180, 3) + press(188, 35)
    opens = [press(180, 3) + press(188, 19),
             press(92, 3) + press(100, 11) +
             [(5, "key_down 2 0x40"), (5, "key_up 2 0x40")],  # A in the notepad
             press(8, 3) + press(16, 11),
             press(180, 3) + press(188, 19) +
             [(5, "key_down 6 0x01; key_down 8 0x80"),
              (5, "key_up 8 0x80; key_up 6 0x01")]]  # second calendar selects 2
    windows = [cal_win(4, 4), note_win(10, 7, [b"A"] + [b""] * 15, 1, 0),
               about_win(12, 14), cal_win(9, 7, sel=2)]

    def tiled(n):
        # Front-to-back cells, computed independently of the ROM table.
        height, half = 22, 11
        if n == 0:
            return []
        if n == 1:
            return [(0, 1, 32, height)]
        if n == 2:
            return [(x, 1, 16, height) for x in (0, 16)]
        if n == 3:
            return [(0, 1, 16, height), (16, 1, 16, half), (16, 1 + half, 16, height - half)]
        return [(x, y, 16, half) for x in (0, 16) for y in (1, 1 + half)]

    def verify(steps, name, geometry, n):
        r = Run(syms, steps + [(15, "")], name)
        actual = [tuple(r.ram[syms['WndTab'] - WORK + i * 15:syms['WndTab'] - WORK + i * 15 + 4])
                  for i in range(n)]
        want = compose(expected_nt(), [tuple(g) + windows[i][4:] for i, g in enumerate(geometry)])
        check(fails, name, actual == geometry and r.peek('WndCount') == n
              and r.bytes('WndZ', n) == bytes(reversed(range(n))) and r.nt() == want,
              f"geometry {actual}, crc32 {zlib.crc32(r.nt()):08x}, expected {zlib.crc32(want):08x}")
        for i in range(n):
            base = syms['WndTab'] + i * 15
            old = tuple(r.ram[base + 12 - WORK:base + 15 - WORK])
            check(fails, name + f"-record-{i}", old == (*geometry[i][:2], 0), f"old x/y/moved {old}")
        return r

    for n in range(5):
        steps = sum(opens[:n], [])
        geometry = [(min(1 + i * 2, 32 - w[2]), min(2 + i, 23 - w[3]), w[2], w[3])
                    for i, w in enumerate(windows[:n])]
        before = verify(steps + cascade, f"arrange-cascade-{n}", geometry, n)
        if n == 3:
            # Force the allocator's real failure return after the windows
            # exist. TILE must keep their buffers, state and geometry.
            refuse = [(5, f"debug set_bp {syms['HeapAlloc']} {{}} {{reg PC {syms['HpaNone']}}}")]
            r = verify(steps + cascade + refuse + tile, "arrange-no-room", geometry, n)
            check(fails, "arrange-no-room-heap",
                  r.bytes('WndTab', n * 15) == before.bytes('WndTab', n * 15)
                  and heap_walk(r, syms['HeapBase'], r.peek('HeapEnd', 2))
                  == heap_walk(before, syms['HeapBase'], before.peek('HeapEnd', 2)),
                  "records, buffer pointers and heap blocks unchanged")
        geometry = list(reversed(tiled(n)))
        steps += cascade + tile
        verify(steps, f"arrange-tile-{n}", geometry, n)
        if n:
            # Reallocation and edge clamping also work on already tiled sizes.
            clamped = [(min(1 + i * 2, 32 - g[2]), min(2 + i, 23 - g[3]), g[2], g[3])
                       for i, g in enumerate(geometry)]
            verify(steps + cascade, f"arrange-clamp-{n}", clamped, n)
            verify(steps + cascade + tile, f"arrange-repeat-{n}", geometry, n)
        for i, (x, y, _, _) in reversed(list(enumerate(geometry))):
            steps += press(x * 8 + 2, y * 8 + 2)
            if i == 1:  # the modified notepad now asks before closing
                steps += press(60, 98)  # DISCARD
        r = Run(syms, steps + [(15, "")], f"arrange-close-{n}")
        blocks = heap_walk(r, syms['HeapBase'], r.peek('HeapEnd', 2))
        want_heap = [(syms['HeapBase'], r.peek('HeapEnd', 2) - syms['HeapBase'] - 4, 0, 0)]
        check(fails, f"arrange-close-{n}", r.peek('WndCount') == 0 and blocks == want_heap
              and r.nt() == expected_nt(), f"heap {blocks}, crc32 {zlib.crc32(r.nt()):08x}")

    # A press or a key while a TILE is under way (lf-1965) finishes it
    # first (ArrFinish), then is handled: a second TILE (GRAPH+T) three
    # frames after the pick, of the four windows; a B typed into the
    # notepad in front of a calendar; a press on the calendar's title,
    # which raises it. The compositor's screen, the geometry, the z
    # order, and the note at ArrFinish that the job was still under way.
    def picked(x, y):
        return press(180, 3) + [(5, f"debug write memory {syms['PtrX']} {x}; debug write memory {syms['PtrY']} {y}; "
                                    f"debug write memory {syms['EvLastX']} {x}; debug write memory {syms['EvLastY']} {y}"),
                                (5, "key_down 6 0x02"), (2, "key_up 6 0x02")]
    busy = [(1, f"debug set_bp {syms['ArrFinish']} {{[debug read memory {syms['ArrJob']}] != 0}} {{note \"finish job\"}}")]
    graph_t = [(1, "key_down 6 4"), (1, "key_down 5 0x02"), (3, "key_up 5 0x02"), (2, "key_up 6 4")]
    b_key = [(1, "key_down 2 0x80"), (3, "key_up 2 0x80")]
    title = [(1, f"debug write memory {syms['PtrX']} 170; debug write memory {syms['PtrY']} 10; "
                 f"debug write memory {syms['EvLastX']} 170; debug write memory {syms['EvLastY']} 10"),
             (1, "key_down 6 0x02"), (3, "key_up 6 0x02")]
    halves = list(reversed(tiled(2)))
    note_ab = note_win(0, 0, [b"AB"] + [b""] * 15, 2, 0)
    for name, n, steps, z, wins in [
            ("arrange-busy-tile", 4, sum(opens, []) + cascade + busy + picked(188, 35) + graph_t, [3, 2, 1, 0],
             [g + w[4:] for g, w in zip(list(reversed(tiled(4))), windows)]),
            ("arrange-busy-key", 2, opens[0] + opens[1] + busy + picked(188, 35) + b_key, [1, 0],
             [halves[0] + windows[0][4:], halves[1] + note_ab[4:]]),
            ("arrange-busy-click", 2, opens[0] + opens[1] + busy + picked(188, 35) + title, [0, 1],
             [halves[1] + windows[1][4:], halves[0] + windows[0][4:]])]:
        r = Run(syms, steps + [(30, "")], name)
        actual = [tuple(r.ram[syms['WndTab'] - WORK + i * 15:syms['WndTab'] - WORK + i * 15 + 4]) for i in range(n)]
        want = compose(expected_nt(), wins)
        blocks = heap_walk(r, syms['HeapBase'], r.peek('HeapEnd', 2))
        check(fails, name, r.nt() == want and r.bytes('WndZ', n) == bytes(z)
              and sorted(actual) == sorted(w[:4] for w in wins) and "\nfinish job" in r.log
              and r.peek("ArrJob") == 0 and blocks[-1][0] + 4 + blocks[-1][1] == r.peek('HeapEnd', 2),
              f"geometry {actual}, z {list(r.bytes('WndZ', n))}, finished early {chr(10) + 'finish job' in r.log}, "
              f"crc32 {zlib.crc32(r.nt()):08x}, expected {zlib.crc32(want):08x}")

    # TILE resets the viewport when the whole document fits and blanks
    # the extra space without treating following state bytes as text.
    last_row = [(5, f"debug write memory {syms['NoteCY']} 15; "
                    f"debug write memory {syms['NoteTop']} 15; "
                    f"debug write memory {syms['NoteBuf'] + 15 * 16} 90")]
    r = Run(syms, opens[1] + last_row + tile + [(15, "")], "arrange-note-bottom")
    want = compose(expected_nt(), [(0, 1, 32, 22, b"NOTEPAD",
                                   [(1, 1, b"A", False), (16, 1, b"Z", False),
                                    (16, 2, b" ", True)])])
    check(fails, "arrange-note-bottom", r.nt() == want and r.peek('NoteTop') == 0,
          f"top {r.peek('NoteTop')}, crc32 {zlib.crc32(r.nt()):08x}, expected {zlib.crc32(want):08x}")

    # A Commander or a picker needs 30x6 for its two panes (lf-1964):
    # with one on the desktop TILE takes the README's cells, the
    # full-width ones for the Commanders front to back, the others for
    # the other windows front to back. Here the Commander gets the top
    # half, 32x11, both panes in view: six file rows, the status and
    # the second help row on the last row inside the frame; in the
    # bottom half the second calendar in front, then ABOUT, then the
    # first calendar.
    def wide_tiled(kinds):
        """Front-to-back cells for `kinds` (front to back, True for a
        Commander), computed independently of the ROM table."""
        n, c = len(kinds), sum(kinds)
        if not c:
            return tiled(n)
        cells = {1: [(0, 1, 32, 22)],
                 2: [(0, 1, 32, 11), (0, 12, 32, 11)],
                 3: [(0, 1, 32, 11), (0, 12, 16, 11), (16, 12, 16, 11)] if c == 1 else
                    [(0, 1, 32, 7), (0, 8, 32, 7), (0, 15, 32, 8)],
                 4: {1: [(0, 1, 32, 11), (0, 12, 16, 11), (16, 12, 16, 5), (16, 17, 16, 6)],
                     2: [(0, 1, 32, 7), (0, 8, 32, 7), (0, 15, 16, 8), (16, 15, 16, 8)],
                     3: [(0, 1, 32, 6), (0, 7, 32, 6), (0, 13, 32, 6), (0, 19, 32, 4)],
                     4: [(0, 16, 32, 7), (0, 11, 32, 6), (0, 6, 32, 6), (0, 1, 32, 6)]}.get(c)}[n]
        wide, rest = iter(cells[:c]), iter(cells[c:])
        return [next(wide) if k else next(rest) for k in kinds]
    cmd = press(180, 3) + press(188, 51)
    steps = opens[0] + cmd + opens[2] + opens[3] + tile
    lines = [(1, 1, b"DISK" if EXT else b"RAM", True), (1, 16, b"RAM", False),
             (2, 1, b"(EMPTY)", True), (2, 16, b"(EMPTY)", False),
             (8, 1, b"READY", False), (9, 1, CMD_HELP2, False)]
    arranged = [windows[0], (0, 0, 30, 12, b"COMMANDER", lines), windows[2], windows[3]]
    cells = list(reversed(wide_tiled([False, False, True, False])))
    want = compose(expected_nt(), [g + w[4:] for g, w in zip(cells, arranged)])
    r = Run(syms, steps + [(15, "")], "arrange-commander", files={})
    actual = [tuple(r.ram[syms['WndTab'] - WORK + i * 15:syms['WndTab'] - WORK + i * 15 + 4]) for i in range(4)]
    check(fails, "arrange-commander", r.nt() == want and actual == cells and r.peek("CmdPaneW1") > 0,
          f"geometry {actual}, crc32 {zlib.crc32(r.nt()):08x}, expected {zlib.crc32(want):08x}")
    for x, y, _, _ in reversed(cells):
        steps += press(x * 8 + 2, y * 8 + 2)
    r = Run(syms, steps + [(15, "")], "arrange-commander-close", files={})
    blocks = heap_walk(r, syms['HeapBase'], r.peek('HeapEnd', 2))
    check(fails, "arrange-commander-close", r.peek('WndCount') == 0 and r.nt() == expected_nt()
          and blocks == [(syms['HeapBase'], r.peek('HeapEnd', 2) - syms['HeapBase'] - 4, 0, 0)],
          f"heap {blocks}")
    # The other sets by geometry (slots back to front, `kinds` in the
    # order of opening): every Commander at least 30x6 and on the
    # desktop. Four Commanders cannot have 6 rows each: they overlap a
    # row, the front one lowest, each title in view. The picker
    # (FILE > OPEN) counts as a Commander. Closing them all frees the
    # heap.
    picker = press(88, 3) + press(96, 19)
    for name, kinds, opened in [
            ("arrange-cmd-cal", [True, False], cmd + opens[0]),
            ("arrange-cal-cmd", [False, True], opens[0] + cmd),
            ("arrange-cmd-two", [True, True], cmd + cmd),
            ("arrange-cmd-three-one", [True, False, False], cmd + opens[0] + opens[2]),
            ("arrange-cmd-three-two", [True, False, True], cmd + opens[0] + cmd),
            ("arrange-cmd-three-three", [True, True, True], cmd * 3),
            ("arrange-cmd-four-two", [False, True, False, True], opens[0] + cmd + opens[2] + cmd),
            ("arrange-cmd-four-three", [True, True, False, True], cmd + cmd + opens[0] + cmd),
            ("arrange-cmd-four-four", [True] * 4, cmd * 4),
            ("arrange-picker", [True, False], picker + opens[0])]:
        r = Run(syms, opened + tile + [(15, "")], name, files={})
        n = len(kinds)
        cells = list(reversed(wide_tiled(list(reversed(kinds)))))
        actual = [tuple(r.ram[syms['WndTab'] - WORK + i * 15:syms['WndTab'] - WORK + i * 15 + 4]) for i in range(n)]
        fits = all(w >= 30 and h >= 6 and x + w <= 32 and y + h <= 23
                   for (x, y, w, h), k in zip(actual, kinds) if k)
        closes = []
        for x, y, _, _ in reversed(actual):
            closes += press(x * 8 + 2, y * 8 + 2)
        r2 = Run(syms, opened + tile + closes + [(15, "")], name + "-close", files={})
        blocks = heap_walk(r2, syms['HeapBase'], r2.peek('HeapEnd', 2))
        check(fails, name, actual == cells and fits and r.peek('WndCount') == n and r2.peek('WndCount') == 0
              and blocks == [(syms['HeapBase'], r2.peek('HeapEnd', 2) - syms['HeapBase'] - 4, 0, 0)],
              f"geometry {actual}, expected {cells}, windows {r.peek('WndCount')}/{r2.peek('WndCount')}, heap {blocks}")

def note_load_checks(syms, fails):
    print("notepad load failures:")
    def press(x, y):
        return [(5, f"debug write memory {syms['PtrX']} {x}; debug write memory {syms['PtrY']} {y}; "
                    f"debug write memory {syms['EvLastX']} {x}; debug write memory {syms['EvLastY']} {y}"),
                (5, "key_down 6 2"), (5, "key_up 6 2")]
    def tap(row, mask):
        return [(3, f"key_down {row} {mask}"), (3, f"key_up {row} {mask}")]
    new = press(88, 3) + press(96, 11)
    file_open = press(88, 3) + press(96, 19)
    enter, esc = tap(7, 128), tap(7, 4)
    document = b"H".ljust(14) + b"\0\0" + (b" " * 14 + b"\0\0") * 15
    loaded = b"LOADED".ljust(14) + b"\0\0" + (b" " * 14 + b"\0\0") * 15
    directory = b"OTHER" + bytes(8) + bytes([0, 1, 1]) + bytes(48)
    # RAM fixtures keep the fault injection identical on every BIOS.
    seed = [(5, f"debug write memory {syms['NoteBackend']} 1; "
                f"debug write memory {syms['StBackend']} 1; "
                f"debug write memory {syms['NoteCY']} 9; "
                f"debug write memory {syms['NoteTop']} 3; "
                f"debug write_block memory {syms['RamDir']} [binary format H* {directory.hex()}]; "
                f"debug write_block memory {syms['RamHeap']} [binary format H* {loaded.hex()}]")]
    scratch = syms['RamHeap'] + 768
    records = scratch + 16
    for route in ('menu', 'picker', 'mouse', 'commander'):
        for fault in ('open', 'length', 'read', 'close'):
            # Observe carry before backend restoration and count actual closes.
            hooks = [
                f"debug write_block memory {scratch} [binary format H* 37c9]",
                f"set closes 0; debug write memory {records+1} 0",
                f"set closebp [debug set_bp {syms['StClose']} {{}} {{incr closes; debug write memory {records+1} $closes}}]",
                f"set resultbp [debug set_bp {syms['NoteRestoreBackend']} {{}} {{debug write memory {records} [expr {{[reg F] & 1}}]}}]",
            ]
            if fault == 'open':
                hooks += [f"set faultbp [debug set_bp {syms['StOpen']} {{}} {{reg PC {scratch}}}]"]
            elif fault == 'length':
                hooks += [f"set faultbp [debug set_bp {syms['StRead']} {{}} {{reg BC 37}}]"]
            elif fault == 'read':
                hooks += [f"set faultbp [debug set_bp {syms['StRead']} {{}} {{reg PC {scratch}}}]"]
            else:
                hooks += [f"set faultbp [debug set_bp {syms['RamClose']} {{}} {{reg PC {scratch}}}]"]
            # Exercise the sequential FILE > OPEN branch even on C-BIOS,
            # with actual I/O selected from the note's RAM backend.
            if route == 'menu':
                hooks += [f"set menubp [debug set_bp {syms['NoteMenuOpen']} {{}} {{debug write memory {syms['StBackend']} 2}}]",
                          f"debug write_block memory {syms['RamDir']} [binary format H* {(b'NOTE\0' + directory[5:]).hex()}]"]
            action = file_open if route == 'menu' else (
                file_open + enter if route == 'picker' else press(180, 3) + press(188, 51) + enter)
            if route == 'mouse':
                action = file_open + press(34, 114)[:1] + [
                    (5, "exec xdotool mousedown 1"), (5, "exec xdotool mouseup 1")]
            steps = [(5, "plug joyporta mouse")] + new + tap(3, 32) + seed + [(5, '; '.join(hooks))] + action
            for dismissed in (False, True):
                name = f"note-load-{route}-{fault}" + ("-cancel" if dismissed else "")
                r = Run(syms, steps + (esc if dismissed else []) + [(15, "")], name, files={})
                existing = route != 'commander'  # two-pane opens a fresh notepad
                want_doc = document if existing else (b" " * 14 + b"\0\0") * 16
                check(fails, name, r.bytes('NoteBuf', 256) == want_doc
                      and r.peek('NoteModified') == int(existing)
                      and (r.peek('NoteCX'), r.peek('NoteCY'), r.peek('NoteTop')) ==
                          ((1, 9, 3) if existing else (0, 0, 0))
                      and r.bytes('NoteName', 5) == b'NOTE\0'
                      and r.peek('NoteBackend') == 1
                      and r.peek('DgOpenFlag') == int(not dismissed)
                      and (dismissed or (r.peek('DgCount') == 1
                           and r.nt()[9*32+7:9*32+21] == b'COULD NOT LOAD'))
                      and r.ram[records-WORK] == 1
                      and r.ram[records+1-WORK] == (0 if fault == 'open' else 1),
                      f"document crc32 {zlib.crc32(r.bytes('NoteBuf', 256)):08x}; "
                      f"carry {r.ram[records-WORK]}, closes {r.ram[records+1-WORK]}")
            if route == 'commander':
                continue
            clean = [(5, "debug remove_bp $faultbp; debug remove_bp $closebp; debug remove_bp $resultbp")]
            r = Run(syms, steps + esc + clean + action + [(15, "")],
                    f"note-load-{route}-{fault}-retry", files={})
            want = compose(expected_nt(), [note_win(8, 6, [b"LOADED"] + [b""] * 15, 0, 0,
                                                       title=b"NOTE" if route == "menu" else b"OTHER")])
            check(fails, f"note-load-{route}-{fault}-retry",
                  r.bytes('NoteBuf', 256) == loaded and r.peek('NoteModified') == 0
                  and r.bytes('NoteName', 5 if route == 'menu' else 6) ==
                      (b'NOTE\0' if route == 'menu' else b'OTHER\0')
                  and r.nt() == want and r.peek('DgOpenFlag') == 0,
                  f"name table crc32 {zlib.crc32(r.nt()):08x}, expected {zlib.crc32(want):08x}")


def dialog_checks(syms, fails):
    print("dialogues:")
    def press(x, y):
        return [(5, f"debug write memory {syms['PtrX']} {x}; debug write memory {syms['PtrY']} {y}; "
                    f"debug write memory {syms['EvLastX']} {x}; debug write memory {syms['EvLastY']} {y}"),
                (5, "key_down 6 0x02"), (5, "key_up 6 0x02")]
    def tap(row, mask, shift=False):
        return [(3, f"key_down {row} {mask}" + ("; key_down 6 1" if shift else "")),
                (3, f"key_up {row} {mask}" + ("; key_up 6 1" if shift else ""))]
    new = press(88, 3) + press(96, 11)
    typed = new + tap(3, 32)
    close = press(66, 50)
    enter, tab, esc = tap(7, 128), tap(7, 8), tap(7, 4)
    base = compose(expected_nt(), [note_win(8, 6, [b"H"] + [b""] * 15, 1, 0)])
    def panel(focus=0, alert=False):
        nt = bytearray(base)
        for y in range(8, 15):
            nt[y*32+6:y*32+26] = bytes([160 if y == 11+focus else 32])*20
        lines = [(9, b"COULD NOT SAVE" if alert else b"NOTE"), (10, b"" if alert else b"UNSAVED WORK")]
        lines += [(11+i, t) for i, t in enumerate([b"OK"] if alert else [b"CANCEL", b"DISCARD", b"SAVE"])]
        for y, text in lines:
            nt[y*32+7:y*32+7+len(text)] = bytes(c | (128 if y == 11+focus else 0) for c in text)
        return bytes(nt)
    def run(steps, name, want, count=1, opened=0, **kwargs):
        r = Run(syms, steps + [(15, "")], name, **kwargs)
        check(fails, name, r.nt() == want and r.peek('WndCount') == count
              and r.peek('DgOpenFlag') == opened,
              f"windows {r.peek('WndCount')}, dialog {r.peek('DgOpenFlag')}, "
              f"crc32 {zlib.crc32(r.nt()):08x}, expected {zlib.crc32(want):08x}")
        return r
    run(new + close, 'dialog-clean-close', expected_nt(), 0)
    r = run(typed + close, 'dialog-open', panel(), opened=1)
    document = r.bytes('NoteBuf', 256)
    r = run(typed + close + press(88, 3) + press(30, 160) + tap(5, 32),
            'dialog-modal', panel(), opened=1)
    check(fails, 'dialog-modal-state', r.bytes('NoteBuf', 256) == document and r.peek('MenuOpen') == 0,
          'outside presses and typing leave document and menus unchanged')
    for suffix, answer in [('cancel', press(60, 90)), ('enter', enter), ('escape', esc)]:
        r = run(typed + close + answer, 'dialog-' + suffix, base)
        check(fails, 'dialog-' + suffix + '-state', r.bytes('NoteBuf', 256) == document
              and r.peek('NoteModified') == 1, '256 document bytes and modified flag retained')
    run(typed + close + tab, 'dialog-focus', panel(1), opened=1)
    run(typed + close + tap(8, 32, True), 'dialog-focus-wrap', panel(2), opened=1)
    for suffix, answer in [('mouse', press(60, 98)), ('key', tab + enter)]:
        r = run(typed + close + answer, 'dialog-discard-' + suffix, expected_nt(), 0, files={})
        check(fails, 'dialog-discard-' + suffix + '-heap',
              heap_walk(r, syms['HeapBase'], r.peek('HeapEnd', 2)) ==
              [(syms['HeapBase'], r.peek('HeapEnd', 2)-syms['HeapBase']-4, 0, 0)]
              and (read_disk_image(DISK) == {} if EXT else r.bytes('RamDir', 64)[15::16] == bytes(4)),
              'all window allocations recovered; no file written')
    for suffix, answer in [('mouse', press(60, 106)), ('key', tab + tab + enter)]:
        r = run(typed + close + answer + input_note_name(), 'dialog-save-' + suffix, expected_nt(), 0, files={})
        stored = (read_disk_image(DISK).get('NOTE') == document if EXT else
                  r.bytes('RamDir', 16) == b'NOTE' + bytes(9) + bytes([0, 1, 1])
                  and r.bytes('RamHeap', 256) == document)
        check(fails, 'dialog-save-' + suffix + '-file', stored, 'NOTE contains all 256 document bytes')
    # Inject each storage API failure with its carry convention. WRITE
    # retains BC=256 deliberately: carry must not be hidden by a full count.
    for vector in ('StOpen', 'StWrite', 'StClose'):
        scratch = syms['RamHeap'] + 768
        fault = [(5, f"debug write_block memory {scratch} [binary format H* 37c9]; "
                     f"debug set_bp {syms[vector]} {{}} {{reg PC {scratch}}}")]
        steps = typed + fault + close + tab + tab + enter + input_note_name()
        r = run(steps, 'dialog-error-' + vector, panel(alert=True), opened=1)
        check(fails, 'dialog-error-' + vector + '-state', r.bytes('NoteBuf', 256) == document
              and r.peek('NoteModified') == 1, 'failed save preserves modified document')
        run(steps + enter, 'dialog-alert-ok-' + vector, base)
    file_save = press(88, 3) + press(96, 27)
    run(typed + fault + file_save + input_note_name(), 'dialog-menu-error', panel(alert=True), opened=1)


def read_tape_wav(path):
    """Decode BIOS 1200-baud FSK independently of the emulator: a zero
    is two long half-waves, a one four short ones; 8N2, LSB first.
    Silence separates blocks and the leader is a run of ones.
    """
    import wave
    with wave.open(path) as w:
        assert (w.getnchannels(), w.getsampwidth()) == (1, 1)
        rate = w.getframerate()
        samples = w.readframes(w.getnframes())
    edges = [i for i in range(1, len(samples))
             if (samples[i] >= 128) != (samples[i - 1] >= 128)]
    runs = [b - a for a, b in zip(edges, edges[1:])]
    split, silence = rate / 3200, rate / 1500
    blocks, block, i = [], bytearray(), 0
    while i < len(runs):
        if runs[i] > silence:
            if block:
                blocks.append(bytes(block))
                block.clear()
            i += 1
            continue
        if runs[i] < split:              # leader or trailing stop bits
            i += 1
            continue
        bits = []
        for _ in range(11):
            assert i < len(runs), "truncated cassette byte"
            bit = int(runs[i] < split)
            n = 4 if bit else 2
            assert len(runs[i:i+n]) == n and all(
                (v < split) == bool(bit) and v < silence for v in runs[i:i+n]), "bad FSK pulse"
            bits.append(bit)
            i += n
        assert bits[0] == 0 and bits[9:] == [1, 1], "bad cassette framing"
        block.append(sum(bits[b + 1] << b for b in range(8)))
    if block:
        blocks.append(bytes(block))
    return blocks


def tape_checks(syms, fails):
    # C-BIOS has no cassette. Still verify the opt-in boot selection there;
    # boot must not try to read SETTINGS from tape.
    normal = Run(syms, [(10, "")], "tape-default")
    check(fails, "tape-default", normal.peek("StBackend") == (5 if EXT else 1),
          "without opt-in: disk when BDOS is present, otherwise RAM")
    rom = os.path.join(BUILD, "msxtape.rom")
    ts = assemble(rom, os.path.join(BUILD, "msxtape.sym"), ["TAPE=1"])
    r = Run(ts, [(10, "")], "tape-select", rom=rom)
    expected = ts["ST_DISK"] if EXT else ts["ST_TAPE"]
    check(fails, "tape-select", r.peek("StBackend") == expected,
          f"backend {r.peek('StBackend')}, expected {expected}")
    tape_import_checks(ts, rom, fails)
    tape_copy_checks(ts, rom, fails)
    tape_note_checks(ts, rom, fails)
    if MACHINE.startswith("C-BIOS") or EXT:
        return

    def press(x, y):
        return [(5, f"debug write memory {ts['PtrX']} {x}; debug write memory {ts['PtrY']} {y}; "
                    f"debug write memory {ts['EvLastX']} {x}; debug write memory {ts['EvLastY']} {y}"),
                (5, "key_down 6 0x02"), (3, "key_up 6 0x02")]

    def tap(row, mask):
        return [(3, f"key_down {row} {mask}"), (3, f"key_up {row} {mask}")]

    new = press(88, 3) + press(96, 11)
    save = press(88, 3) + press(96, 27)
    reopen = press(88, 3) + press(96, 19)
    r = Run(ts, press(88, 3) + press(96, 51) + [(10, "")], "del-tape-backend", rom=rom)
    check(fails, "del-tape-backend", r.peek("StBackend") == ts["ST_TAPE"]
          and r.peek("DgOpenFlag") == 1 and r.peek("DgCount") == 1
          and r.nt()[9*32+7:9*32+20] == b"NOT SUPPORTED" and r.peek("WndCount") == 0,
          f"actual tape registry; nametable crc32 {zlib.crc32(r.nt()):08x}")
    record = [(5, 'cassetteplayer new $::out/note.wav')]
    snapshot = [(5, f'set f [open $::out/document.bin wb]; puts -nonewline $f '
                 f'[debug read_block memory {ts["NoteBuf"]} 256]; close $f')]
    rewind = [(5, 'cassetteplayer rewind; cassetteplayer play')]
    edited = [(5, f'set f [open $::out/edited.bin wb]; puts -nonewline $f '
               f'[debug read_block memory {ts["NoteBuf"]} 256]; close $f')]
    # FILE > OPEN takes the next file and its name off the tape, so a
    # SAVE AS name survives closing the window (lf-1537). After the
    # close, FILE > NEW is the load target and is named NOTE.
    for variant, after in (("", []),
                           ("-closed", press(66, 50) + press(60, 98) + new + rewind + reopen),
                           ("-saved", edited + press(66, 50) + press(60, 106) + new
                            + rewind + reopen + reopen)):
        name = "note-tape" + variant
        wide_base, wide_grow, _, _, _, wide_tap, _ = note_width_steps(ts)
        filename = "LETTER"
        save_as = press(88, 3) + press(96, 35)
        r = Run(ts, record + wide_base + wide_grow + wide_tap(3, 64)*6
                + snapshot + save_as + input_note_name(filename) + tap(5, 32) + tap(5, 32)
                + (after or rewind + reopen) + [(10, 'cassetteplayer eject')], name, rom=rom)
        document = open(os.path.join(OUT, name, "document.bin"), "rb").read()
        header = b"MSXT" + filename.encode().ljust(13, b"\0") + b"\0\1"
        expected, wav = document, [header, document]
        if variant == "-saved":
            expected = open(os.path.join(OUT, name, "edited.bin"), "rb").read()
            wav += [header, expected]
        check(fails, name, r.bytes("NoteBuf", 256) == expected
              and document == note_width_document([b'H'*14 + b'I'*6]) and (variant != "-saved" or expected != document)
              and r.peek("NoteResult") == 0 and r.peek("NoteModified") == 0 and r.peek("NoteSaved") == 1
              and r.bytes("NoteName", 7) == b"LETTER\0"
              and r.peek("WndCount") == 1 and r.peek("WinApp", 2) == ts["AppNote"],
              f"256 bytes crc32 {zlib.crc32(r.bytes('NoteBuf', 256)):08x}, "
              f"expected {zlib.crc32(expected):08x}; name {r.bytes('NoteName', 7)}; "
              f"Dropped {r.peek('Dropped', 2)}")
        blocks = read_tape_wav(os.path.join(OUT, name, "note.wav"))
        check(fails, name + "-wav", blocks == wav,
              f"Python decoded blocks {[len(b) for b in blocks]}, document crc32 {zlib.crc32(document):08x}")

    r = Run(ts, new + press(88,3) + press(96,35)
            + input_note_name("ABCDEFGHIJKLM")[:-2] + [(10, "")], "saveas-tape-limit", rom=rom)
    check(fails, "saveas-tape-limit", r.bytes("DgTextBuf",13) == b"ABCDEFGHIJKL\0",
          "cassette header accepts twelve characters plus terminator")

    # Carry from byte output and final close must reach the existing
    # save-error dialog; edits must remain marked as unsaved.
    for entry in ("TAPOUT", "TAPOOF"):
        scratch = ts["CmdBuf"] + 250
        fault = [(5, f"debug write memory {scratch} 55; debug write memory {scratch+1} 201; "
                     f"debug set_bp {ts[entry]} {{}} {{reg PC {scratch}}}")]
        rr = Run(ts, record + new + tap(3, 32) + fault + save + input_note_name() + [(10, "cassetteplayer eject")],
                 "tape-error-" + entry.lower(), rom=rom)
        check(fails, "tape-error-" + entry.lower(), rr.peek("NoteModified") == 1
              and rr.peek("NoteResult") != 0 and rr.peek("TapeMode") == 0,
              "BIOS carry propagated, document remains unsaved")

    # Real BIOS reads synthetic CAS headers: reject foreign format and
    # oversized payload before accepting a payload.
    marker = bytes.fromhex("1fa6debacc137d74")
    header = blocks[0]
    for name, bad in (("magic", b"BAD!" + header[4:]),
                      ("length", header[:17] + b"\1\1")):
        path = os.path.join(BUILD, "tape-" + name + ".cas")
        with open(path, "wb") as f:
            f.write(marker + bad)
        rr = Run(ts, new + [(5, f"cassetteplayer insert {path}")]
                 + reopen + [(10, "")], "tape-bad-" + name, rom=rom)
        check(fails, "tape-bad-" + name, rr.peek("NoteResult") != 0
              and rr.peek("TapeLen", 2) == 0 and rr.peek("TapeMode") == 0,
              "bad header rejected, no payload accepted")

    # Any file name on tape opens and becomes the document's name; CAS
    # blocks start on eight byte boundaries.
    other = header[:4] + b"OTHER".ljust(13, b"\0") + header[17:]
    payload = bytes(range(32, 128)) * 2 + bytes(range(32, 96))
    path = os.path.join(BUILD, "tape-other.cas")
    with open(path, "wb") as f:
        f.write(marker + other + bytes(5) + marker + payload)
    rr = Run(ts, new + [(5, f"cassetteplayer insert {path}")]
             + reopen + [(10, "")], "tape-other", rom=rom)
    loaded = rr.bytes("NoteBuf", 256)
    check(fails, "tape-other", rr.peek("NoteResult") == 0 and rr.bytes("NoteName", 6) == b"OTHER\0"
          and loaded[:14] == payload[:14] and rr.peek("TapeMode") == 0,
          f"name {rr.bytes('NoteName', 6)}, 256 bytes crc32 {zlib.crc32(loaded):08x}")

    # That payload has no chunk structure: it opens as sixteen full hard
    # lines. Nothing precedes the caret at 0,0 and no line has room, so
    # A and BS there change nothing; one step right (SHIFT+RIGHT: plain
    # arrows move the pointer), BS deletes and the line it freed takes a
    # character (lf-1560).
    full = b"".join(payload[i:i + 14] + b"\0\0" for i in range(0, 256, 16))
    refused = [(5, f'set f [open $::out/refused.bin wb]; puts -nonewline $f '
                f'[debug read_block memory {ts["NoteBuf"]} 256]; close $f')]
    rr = Run(ts, new + [(5, f"cassetteplayer insert {path}")] + reopen + [(10, "")]
             + tap(2, 0x40) + tap(7, 0x20) + refused
             + [(3, "key_down 6 1")] + tap(8, 0x80) + [(3, "key_up 6 1")]
             + tap(7, 0x20) + tap(2, 0x40) + [(10, "")], "tape-full", rom=rom)
    before = open(os.path.join(OUT, "tape-full", "refused.bin"), "rb").read()
    after = rr.bytes("NoteBuf", 256)
    check(fails, "tape-full", rr.peek("NoteResult") == 0 and before == full
          and after == b"A" + full[1:14] + full[14:] and rr.peek("NoteModified") == 1
          and rr.peek("NoteCX") == 1 and rr.peek("NoteCY") == 0,
          f"opened crc32 {zlib.crc32(before):08x}, expected {zlib.crc32(full):08x}; "
          f"edited crc32 {zlib.crc32(after):08x}, row 0 {after[:14]}")
    # DEL at 0,0 deletes forward (lf-1572): the first character goes, the
    # caret stays, and A goes in where it was.
    rr = Run(ts, new + [(5, f"cassetteplayer insert {path}")] + reopen + [(10, "")]
             + tap(8, 0x08) + refused + tap(2, 0x40) + [(10, "")], "tape-full-del", rom=rom)
    deleted = open(os.path.join(OUT, "tape-full-del", "refused.bin"), "rb").read()
    after = rr.bytes("NoteBuf", 256)
    check(fails, "tape-full-del", rr.peek("NoteResult") == 0
          and deleted == full[1:14] + b" " + full[14:] and after == b"A" + full[1:14] + full[14:]
          and rr.peek("NoteModified") == 1 and rr.peek("NoteCX") == 1 and rr.peek("NoteCY") == 0,
          f"after DEL crc32 {zlib.crc32(deleted):08x}, row 0 {deleted[:14]}; "
          f"edited crc32 {zlib.crc32(after):08x}, row 0 {after[:14]}")

    # A header name SAVE AS would refuse opens as NOTE, so the FILE > SAVE
    # that follows writes, without a dialog, under a name SAVE AS accepts
    # (lf-1551). No byte of the refused name stays behind the NOTE (lf-1560).
    for name, bad in (("empty", b""), ("star", b"A*B"), ("space", b"MY FILE"),
                      ("lower", b"lower"), ("dot", b"END.")):
        path = os.path.join(BUILD, "tape-name-" + name + ".cas")
        with open(path, "wb") as f:
            f.write(marker + header[:4] + bad.ljust(13, b"\0") + header[17:]
                    + bytes(5) + marker + payload)
        rr = Run(ts, new + [(5, f"cassetteplayer insert {path}")] + reopen
                 + record + save + [(10, "cassetteplayer eject")], "tape-name-" + name, rom=rom)
        blocks = read_tape_wav(os.path.join(OUT, "tape-name-" + name, "note.wav"))
        check(fails, "tape-name-" + name, rr.peek("NoteResult") == 0
              and rr.bytes("NoteName", 13) == b"NOTE".ljust(13, b"\0") and rr.peek("DgOpenFlag") == 0
              and rr.bytes("NoteBuf", 14) == payload[:14]
              and len(blocks) == 2 and blocks[0][4:17] == b"NOTE".ljust(13, b"\0")
              and blocks[1] == rr.bytes("NoteBuf", 256),
              f"name {rr.bytes('NoteName', 13)}, saved header {blocks[:1]}, "
              f"256 bytes crc32 {zlib.crc32(rr.bytes('NoteBuf', 256)):08x}")

    # Commander's C towards the tape pane with the real BIOS recording
    # (lf-1603): ALPHA on RAM in the right pane, the tape the left; TAB
    # and C. No cassette is playing, so a read before the write would
    # wait for a leader and the run would time out. The WAV decoded in
    # Python is the header and the 256 bytes; COPIED.
    alpha = doc("ALPHA")
    rr = Run(ts, seed_ram_steps(ts, {"ALPHA": alpha}) + record + press(180, 3) + press(188, 51)
             + tap(7, 8) + tap(3, 1) + [(10, "cassetteplayer eject")], "cp-tape-wav", rom=rom)
    blocks = read_tape_wav(os.path.join(OUT, "cp-tape-wav", "note.wav"))
    check(fails, "cp-tape-wav", blocks == [b"MSXT" + b"ALPHA".ljust(13, b"\0") + b"\0\1", alpha]
          and rr.peek("CmdStatus") == 1 and rr.peek("DgOpenFlag") == 0,
          f"Python decoded blocks {[len(b) for b in blocks]}, status {rr.peek('CmdStatus')}, "
          f"256 bytes crc32 {zlib.crc32(blocks[1]) if len(blocks) > 1 else 0:08x}, expected {zlib.crc32(alpha):08x}")


def tape_blocks(files):
    """Blocks for the tape trap: a 19 byte MSXT header and the payload for
    every (name, bytes) pair, and a bare bytes item as a block of its own
    (another format's header, a payload left behind)."""
    out = []
    for item in files:
        if isinstance(item, bytes):
            out.append(item)
            continue
        name, data = item
        out += [b"MSXT" + name.encode().ljust(13, b"\0") + len(data).to_bytes(2, "little"), data]
    return out


def tape_trap_tcl(syms, blocks, once=False):
    """The Tcl that arms the trap of harness/run.tcl with `blocks`, in
    place of the BIOS cassette routines (lf-1575): a step, or a Run's
    `setup` for the TEST build, whose subjects read before any step.
    With `once` the breakpoint removes itself at the read that finds
    the tape run out: a breakpoint slows openMSX many times over, and
    the TEST build's bank fill comes after TestTapeHeld's reads."""
    # TapeGetBlock sits in page 1, the page a disk ROM in slot 1 runs its
    # own code in: at boot, before this ROM's init, and for every BDOS
    # call. The breakpoint is on the address alone, so it fires only
    # when this ROM is the one there: its first instruction, `ld
    # ix,TAPION` (dd 21 e1 00), must be at the address. On Roms_MSX1 +
    # Roms_Disk the disk ROM's boot took one block off TestTapeHeld's
    # tape and the subject read a shifted tape.
    tape = "set ::tape [list " + " ".join("{" + b.hex() + "}" for b in blocks) + "]; "
    ours = f"{{[string equal [debug read_block memory {syms['TapeGetBlock']} 4] [binary format H* dd21e100]]}}"
    if not once:
        return tape + f"debug set_bp {syms['TapeGetBlock']} {ours} {{tape_trap}}"
    return (tape + f"set ::tape_bp [debug set_bp {syms['TapeGetBlock']} {ours} "
            "{set ::tape_done [expr {![llength $::tape]}]; tape_trap; "
            "if {$::tape_done} {debug remove_bp $::tape_bp}}]")


def tape_held_tcl(syms):
    """TestTapeHeld's tape (lf-1576), armed before boot in every TEST
    build run: ALPHA, BETA, ALPHA, ALPHA; the breakpoint goes with the
    ninth read. Without it a real BIOS waits on TAPION for a leader."""
    alpha, beta = doc("ALPHA"), doc("BETA")
    return tape_trap_tcl(syms, tape_blocks([("ALPHA", alpha), ("BETA", beta), ("ALPHA", alpha), ("ALPHA", alpha)]),
                         once=True)


def tape_trap_steps(syms, blocks):
    return [(2, tape_trap_tcl(syms, blocks))]


def tape_reads(r):
    """The name table at every block the read trap served, in order: the
    screen while the tape runs (lf-1576)."""
    import re
    return [bytes.fromhex(m.group(1)) for m in re.finditer(r"tape block: .*, nt ([0-9a-f]+)", r.log)]


def band(nt, text):
    """`nt` with the status band saying `text` from the left, inverted as
    the band is, the rest of the row blank: what TapeNotice paints."""
    row = bytes(c | 0x80 for c in text.ljust(COLS))
    return nt[:STATROW * COLS] + row + nt[(STATROW + 1) * COLS:]


def tape_import_checks(ts, rom, fails):
    """Commander's I and A on a tape pane import its files into the other
    pane's device (lf-1575), through the tape trap: every machine, C-BIOS
    too, and on the disk machine the disk as the target as well."""
    print("tape import:")
    nt0 = expected_nt()

    def press(x, y):
        return [(5, f"debug write memory {ts['PtrX']} {x}; debug write memory {ts['PtrY']} {y}; "
                    f"debug write memory {ts['EvLastX']} {x}; debug write memory {ts['EvLastY']} {y}"),
                (5, "key_down 6 0x02"), (5, "key_up 6 0x02")]

    def tap(row, mask):
        return [(3, f"key_down {row} {mask}"), (3, f"key_up {row} {mask}")]

    def held(row, mask, steps):
        return [(3, f"key_down {row} {mask}")] + steps + [(3, f"key_up {row} {mask}")]
    open_cmd = press(180, 3) + press(188, 51)
    i_key, a_key, b_key, p_key = tap(3, 0x40), tap(2, 0x40), tap(2, 0x80), tap(4, 0x20)
    tab, enter = tap(7, 8), tap(7, 128)
    esc, space = (7, 4), (8, 1)
    alpha, beta, gamma = doc("ALPHA"), doc("BETA"), doc("GAMMA")
    other = doc("KEEP ME")

    # The tape pane: on a bare machine the boot device, in the left pane
    # with RAM on the right. On the disk machine the boot device is the
    # disk, and B takes the other pane round the ring to TAPE: for a RAM
    # target the left pane (DISK is one step from TAPE), for the disk the
    # right one, from RAM through BANK and DISK.
    def panes(target):
        """Steps that leave a tape pane active with `target` in the other,
        and (devs, active) for the oracle."""
        if not EXT:
            return [], ((b"TAPE", b"RAM"), 0)
        if target == b"RAM":
            return tab + b_key + tab, ((b"TAPE", b"RAM"), 0)
        presses, device = 0, ts["ST_RAM"]
        while device != ts["ST_TAPE"]:
            device, presses = ring_step(device, tape=True), presses + 1
        return b_key * presses + tab, ((b"DISK", b"TAPE"), 1)

    def run(steps, name, blocks, target=b"RAM", ram=None, files=None, tail=()):
        route, _ = panes(target)
        return Run(ts, (seed_ram_steps(ts, ram) if ram else []) + tape_trap_steps(ts, blocks)
                   + open_cmd + route + steps + list(tail)
                   + [(10, 'note "tape left [llength $::tape]"'), (5, "")], name, rom=rom, files=files)

    def left(r):
        return int(r.log.rsplit("\ntape left ", 1)[1].split()[0])   # the step's echo has no newline before it

    def ram_files(r):
        directory = r.bytes("RamDir", 64)
        return [directory[i * 16:i * 16 + 13].split(b"\0")[0] for i in range(4) if directory[i * 16 + 15]]

    def screen(r, name, listing, status, target=b"RAM"):
        _, (devs, active) = panes(target)
        panes_ = ([], listing) if active == 0 else (listing, [])
        want = compose(nt0, [cmdwin(*panes_, active=active, status=status, devs=devs)])
        check(fails, name, r.nt() == want,
              f"crc32 {zlib.crc32(r.nt()):08x}, expected {zlib.crc32(want):08x}")

    def alert(r, name):
        return (r.peek("DgOpenFlag") == 1 and r.peek("DgCount") == 1
                and r.nt()[9 * 32 + 7:9 * 32 + 19] == b"DOES NOT FIT"
                and r.nt()[10 * 32 + 7:10 * 32 + 7 + len(name)] == name)

    # I: the next file, named after its header, into RAM; the tape is
    # left at the file after it. The listing, the status and the tape
    # pane's hint as composed.
    r = run(i_key, "imp-next", tape_blocks([("ALPHA", alpha), ("BETA", beta)]))
    check(fails, "imp-next", ram_files(r) == [b"ALPHA"] and r.bytes("RamHeap", 256) == alpha
          and r.peek("CmdStatus") == 11 and left(r) == 2,
          f"RAM {ram_files(r)}, status {r.peek('CmdStatus')}, {left(r)} blocks left, "
          f"256 bytes crc32 {zlib.crc32(r.bytes('RamHeap', 256)):08x}")
    screen(r, "imp-next-screen", ["ALPHA"], b"IMPORTED")
    # the screen while the tape runs (lf-1576): at every block the band
    # says READING TAPE, CTRL+STOP ENDS over the Commander as it was,
    # READY still on its status row; imp-next-screen has the band blank
    # again after
    reading = b"READING TAPE, CTRL+STOP ENDS"
    _, (devs, active) = panes(b"RAM")
    want = band(compose(nt0, [cmdwin([], [], active=active, status=b"READY", devs=devs)]), reading)
    nts = tape_reads(r)
    check(fails, "imp-reading", len(nts) == 2 and all(nt == want for nt in nts),
          f"{len(nts)} blocks, crc32 {[f'{zlib.crc32(nt):08x}' for nt in nts]}, expected {zlib.crc32(want):08x}")
    # the UI round trip: the imported file opened from the RAM pane is
    # the document the tape held, owned by RAM
    r = run(i_key + tab + enter, "imp-open-ram", tape_blocks([("ALPHA", alpha)]))
    check(fails, "imp-open-ram", r.peek("WndCount") == 2 and r.bytes("NoteBuf", 256) == alpha
          and r.bytes("NoteName", 6) == b"ALPHA\0" and r.peek("NoteBackend") == ts["ST_RAM"],
          f"windows {r.peek('WndCount')}, name {r.bytes('NoteName', 6)}, backend {r.peek('NoteBackend')}, "
          f"document crc32 {zlib.crc32(r.bytes('NoteBuf', 256)):08x}")
    # A: every file, stopping when the first name comes round (its
    # payload read, so the tape stands at the next header) or the tape ends
    r = run(a_key, "imp-all", tape_blocks([("ALPHA", alpha), ("BETA", beta), ("ALPHA", alpha), ("BETA", beta)]))
    check(fails, "imp-all", ram_files(r) == [b"ALPHA", b"BETA"] and r.bytes("RamHeap", 512) == alpha + beta
          and r.peek("CmdStatus") == 11 and left(r) == 2,
          f"RAM {ram_files(r)}, status {r.peek('CmdStatus')}, {left(r)} blocks left")
    screen(r, "imp-all-screen", ["ALPHA", "BETA"], b"IMPORTED")
    r = run(a_key, "imp-all-end", tape_blocks([("ALPHA", alpha), ("BETA", beta)]))
    check(fails, "imp-all-end", ram_files(r) == [b"ALPHA", b"BETA"] and r.peek("CmdStatus") == 11
          and left(r) == 0, f"RAM {ram_files(r)}, status {r.peek('CmdStatus')}, {left(r)} blocks left")
    for key, name in ((i_key, "imp-none"), (a_key, "imp-none-all")):
        r = run(key, name, [])
        check(fails, name, ram_files(r) == [] and r.peek("CmdStatus") == 12 and r.peek("DgOpenFlag") == 0,
              f"RAM {ram_files(r)}, status {r.peek('CmdStatus')}: NO FILE ON TAPE, no alert")
    # the seek passes over a block that is not an MSXT header and one
    # shorter than a header
    r = run(i_key, "imp-skip", tape_blocks([b"\xff" * 19, b"short", ("ALPHA", alpha)]))
    check(fails, "imp-skip", ram_files(r) == [b"ALPHA"] and r.bytes("RamHeap", 256) == alpha
          and r.peek("CmdStatus") == 11 and left(r) == 0,
          f"RAM {ram_files(r)}, status {r.peek('CmdStatus')}, {left(r)} blocks left")
    # too big for any file here: refused whole with the alert, the
    # payload unread, nothing written
    r = run(i_key, "imp-big", tape_blocks([("BIG", b"Z" * 300)]))
    check(fails, "imp-big", alert(r, b"BIG") and ram_files(r) == [] and r.peek("CmdStatus") == 0 and left(r) == 1,
          f"alert {r.peek('DgOpenFlag')} {r.nt()[9 * 32 + 7:9 * 32 + 19]}, RAM {ram_files(r)}, "
          f"status {r.peek('CmdStatus')}, {left(r)} blocks left")
    # a full RAM store: the open fails with STERR_FULL, the alert, the
    # store as it was; after two files went in, their status stays
    full = {f"RAM{i}": other for i in range(4)}
    r = run(i_key, "imp-full", tape_blocks([("ALPHA", alpha)]), ram=full)
    check(fails, "imp-full", alert(r, b"ALPHA") and r.bytes("RamHeap", 1024) == other * 4
          and ram_files(r) == [n.encode() for n in full] and r.peek("CmdStatus") == 0 and left(r) == 0,
          f"alert {r.peek('DgOpenFlag')}, RAM {ram_files(r)}, status {r.peek('CmdStatus')}")
    # A on the full store: its first file refused, nothing went in, so the
    # status under the alert is READY as with I, not IMPORTED (lf-1598)
    r = run(a_key, "imp-full-all", tape_blocks([("ALPHA", alpha), ("BETA", beta)]), ram=full)
    check(fails, "imp-full-all", alert(r, b"ALPHA") and r.bytes("RamHeap", 1024) == other * 4
          and ram_files(r) == [n.encode() for n in full] and r.peek("CmdStatus") == 0 and left(r) == 2,
          f"alert {r.peek('DgOpenFlag')}, RAM {ram_files(r)}, status {r.peek('CmdStatus')}, {left(r)} blocks left")
    r = run(a_key, "imp-full-after", tape_blocks([("ALPHA", alpha), ("BETA", beta), ("GAMMA", gamma)]),
            ram={"ONE": other, "TWO": other})
    check(fails, "imp-full-after", alert(r, b"GAMMA") and ram_files(r) == [b"ONE", b"TWO", b"ALPHA", b"BETA"]
          and r.bytes("RamHeap", 1024) == other * 2 + alpha + beta and r.peek("CmdStatus") == 11 and left(r) == 0,
          f"alert {r.peek('DgOpenFlag')}, RAM {ram_files(r)}, status {r.peek('CmdStatus')}")
    # a file of the name is replaced: importing a tape again brings its versions
    r = run(i_key, "imp-replace", tape_blocks([("ALPHA", alpha)]), ram={"ALPHA": other})
    check(fails, "imp-replace", ram_files(r) == [b"ALPHA"] and r.bytes("RamHeap", 256) == alpha
          and r.peek("CmdStatus") == 11, f"RAM {ram_files(r)}, crc32 {zlib.crc32(r.bytes('RamHeap', 256)):08x}")
    # ESC or SPACE held while A runs: the file under way is finished,
    # the next is not read
    for name, key in (("imp-abort-esc", esc), ("imp-abort-space", space)):
        r = run(held(*key, a_key), name, tape_blocks([("ALPHA", alpha), ("BETA", beta), ("GAMMA", gamma)]))
        check(fails, name, ram_files(r) == [b"ALPHA"] and r.peek("CmdStatus") == 14 and left(r) == 4
              and r.peek("DgOpenFlag") == 0,
              f"RAM {ram_files(r)}, status {r.peek('CmdStatus')}, {left(r)} blocks left")
    # PRN in the other pane is no target: nothing read
    r = run(p_key + i_key, "imp-prn", tape_blocks([("ALPHA", alpha)]))
    _, (devs, active) = panes(b"RAM")
    header = r.nt()[4 * 32 + 1 + (16 if active == 0 else 1):][:3]   # the other pane's header, the window at (1, 3)
    check(fails, "imp-prn", ram_files(r) == [] and r.peek("CmdStatus") == 13 and left(r) == 2
          and header == b"PRN",
          f"RAM {ram_files(r)}, status {r.peek('CmdStatus')}, {left(r)} blocks left, other pane {header}")
    # a header name SAVE AS would refuse becomes NOTE (lf-1551); twelve
    # characters are a name on RAM
    r = run(i_key, "imp-name-space", tape_blocks([("MY FILE", alpha)]))
    check(fails, "imp-name-space", ram_files(r) == [b"NOTE"] and r.bytes("RamHeap", 256) == alpha,
          f"RAM {ram_files(r)}")
    r = run(i_key, "imp-name-long", tape_blocks([("ABCDEFGHIJKL", alpha)]))
    check(fails, "imp-name-long", ram_files(r) == [b"ABCDEFGHIJKL"] and r.bytes("RamHeap", 256) == alpha,
          f"RAM {ram_files(r)}")
    # A over two refused names and a third file: both become NOTE, but
    # the tape-came-round stop compares the header's name, so C*D
    # replaces A*B's NOTE and GAMMA follows (lf-1602); on 0850c2d the
    # second NOTE passed for the first name and GAMMA was never read
    r = run(a_key, "imp-note-twice", tape_blocks([("A*B", alpha), ("C*D", beta), ("GAMMA", gamma)]))
    check(fails, "imp-note-twice", ram_files(r) == [b"NOTE", b"GAMMA"] and r.bytes("RamHeap", 512) == beta + gamma
          and r.peek("CmdStatus") == 11 and left(r) == 0 and r.peek("DgOpenFlag") == 0,
          f"RAM {ram_files(r)}, status {r.peek('CmdStatus')}, {left(r)} blocks left, "
          f"512 bytes crc32 {zlib.crc32(r.bytes('RamHeap', 512)):08x}")
    # the same name with other bytes behind its terminator is the first
    # name again: the compare ends at the terminator, so A stops there
    # and ALPHA keeps the first payload
    tail = b"MSXT" + b"ALPHA\0JUNKJUN" + len(other).to_bytes(2, "little")
    r = run(a_key, "imp-same-tail", tape_blocks([("ALPHA", alpha), ("BETA", beta), tail, other]))
    check(fails, "imp-same-tail", ram_files(r) == [b"ALPHA", b"BETA"] and r.bytes("RamHeap", 512) == alpha + beta
          and r.peek("CmdStatus") == 11 and left(r) == 0,
          f"RAM {ram_files(r)}, status {r.peek('CmdStatus')}, {left(r)} blocks left, "
          f"512 bytes crc32 {zlib.crc32(r.bytes('RamHeap', 512)):08x}")
    # I and A on a pane that is not the tape mean nothing
    r = run(tab + i_key + a_key, "imp-not-tape", tape_blocks([("ALPHA", alpha)]))
    check(fails, "imp-not-tape", ram_files(r) == [] and r.peek("CmdStatus") == 0 and left(r) == 2,
          f"RAM {ram_files(r)}, status {r.peek('CmdStatus')}, {left(r)} blocks left")
    if not EXT:
        return
    # the disk as the target: the file on the FAT12 image, opened from
    # its pane it is the tape's document, owned by the disk
    r = run(i_key + tab + enter, "imp-open-disk", tape_blocks([("ALPHA", alpha)]), target=b"DISK", files={})
    check(fails, "imp-open-disk", read_disk_image(DISK) == {"ALPHA": alpha} and r.peek("WndCount") == 2
          and r.bytes("NoteBuf", 256) == alpha and r.bytes("NoteName", 6) == b"ALPHA\0"
          and r.peek("NoteBackend") == ts["ST_DISK"] and ram_files(r) == [],
          f"disk {list(read_disk_image(DISK))}, windows {r.peek('WndCount')}, backend {r.peek('NoteBackend')}, "
          f"document crc32 {zlib.crc32(r.bytes('NoteBuf', 256)):08x}")
    r = run(i_key, "imp-disk-screen", tape_blocks([("ALPHA", alpha), ("BETA", beta)]), target=b"DISK", files={})
    screen(r, "imp-disk-screen", ["ALPHA"], b"IMPORTED", target=b"DISK")
    # twelve characters without a dot are no 8.3 name: NOTE on the disk
    r = run(i_key, "imp-name-long-disk", tape_blocks([("ABCDEFGHIJKL", alpha)]), target=b"DISK", files={})
    check(fails, "imp-name-long-disk", read_disk_image(DISK) == {"NOTE": alpha},
          f"disk {list(read_disk_image(DISK))}")
    # free directory entries, no free clusters: the entry is made, the
    # write is short, the half file goes and the alert says so
    full_disk = {"FILLER": b"F" * (((1440 - DATA_SECTOR) // 2) * 1024)}
    r = run(i_key, "imp-disk-full", tape_blocks([("ALPHA", alpha)]), target=b"DISK", files=full_disk)
    check(fails, "imp-disk-full", alert(r, b"ALPHA") and read_disk_image(DISK) == full_disk
          and r.peek("CmdStatus") == 0 and left(r) == 0,
          f"alert {r.peek('DgOpenFlag')}, disk {list(read_disk_image(DISK))}, status {r.peek('CmdStatus')}")


def tape_put_steps(syms, fail=False):
    """The write trap of harness/run.tcl armed (lf-1603): every block
    TapePutBlock would record is kept instead, or refused with carry
    when `fail` is set, the BIOS's CTRL+STOP during the block."""
    return [(2, f"set ::taped {{}}; set ::tape_put_fail {int(fail)}; "
                f"debug set_bp {syms['TapePutBlock']} {{}} {{tape_put_trap}}")]


def tape_puts(r):
    """What the write trap saw, in order: (leader, block, name table at
    the time), the block empty for a refused one."""
    import re
    return [(int(m.group(1)), bytes.fromhex(m.group(3)), bytes.fromhex(m.group(2)))
            for m in re.finditer(r"tape put: leader (\d+), asked \d+, carry \d, nt ([0-9a-f]+), block ([0-9a-f]*)", r.log)]


def tape_copy_checks(ts, rom, fails):
    """A tape as the target of Commander's C (lf-1603), through the read
    trap and the write trap: the copy reads nothing from the tape,
    records the header and the file, says RECORDING on the status row
    while the tape runs and COPIED after; CTRL+STOP during the block is
    STORAGE ERROR and no COPIED. I and A with a tape in both panes are
    refused as PRN is, before a block is read, TapeHdr as it was."""
    print("tape target:")
    nt0 = expected_nt()

    def press(x, y):
        return [(5, f"debug write memory {ts['PtrX']} {x}; debug write memory {ts['PtrY']} {y}; "
                    f"debug write memory {ts['EvLastX']} {x}; debug write memory {ts['EvLastY']} {y}"),
                (5, "key_down 6 0x02"), (5, "key_up 6 0x02")]

    def tap(row, mask):
        return [(3, f"key_down {row} {mask}"), (3, f"key_up {row} {mask}")]
    open_cmd = press(180, 3) + press(188, 51)
    i_key, a_key, b_key, c_key, tab = tap(3, 0x40), tap(2, 0x40), tap(2, 0x80), tap(3, 1), tap(7, 8)
    alpha, beta = doc("ALPHA"), doc("BETA")
    header = b"MSXT" + b"ALPHA".ljust(13, b"\0") + (256).to_bytes(2, "little")
    recording, no_target = b"RECORDING, CTRL+STOP ENDS", b"TAPE IS NO TARGET"

    def presses(device, target):
        """B presses that take a pane from `device` round the ring to `target`."""
        n = 0
        while device != target:
            device, n = ring_step(device, tape=True), n + 1
        return n
    to_tape = presses(ts["ST_RAM"], ts["ST_TAPE"])
    # The source pane with ALPHA active and TAPE in the other: on a bare
    # machine the tape is the boot device in the left pane and RAM the
    # right, so TAB; on the disk machine the left pane is the disk and B
    # takes the right one round the ring to TAPE, dev3's route (lf-1598).
    if EXT:
        route, devs, active, source = b_key * to_tape, (b"DISK", b"TAPE"), 0, dict(files={"ALPHA": alpha})
        both = b_key * to_tape + tab + b_key * presses(ts["ST_DISK"], ts["ST_TAPE"]) + tab
    else:
        route, devs, active, source = tab, (b"TAPE", b"RAM"), 1, dict(ram={"ALPHA": alpha})
        both = b_key * to_tape

    def run(steps, name, blocks, fail=False, ram=None, files=None):
        return Run(ts, (seed_ram_steps(ts, ram) if ram else []) + tape_trap_steps(ts, blocks)
                   + tape_put_steps(ts, fail) + open_cmd + steps
                   + [(10, 'note "tape left [llength $::tape]"'), (5, "")], name, rom=rom, files=files)

    def left(r):
        return int(r.log.rsplit("\ntape left ", 1)[1].split()[0])

    def reads(r):
        return r.log.count("tape block:")

    def ram_files(r):
        directory = r.bytes("RamDir", 64)
        return [directory[i * 16:i * 16 + 13].split(b"\0")[0] for i in range(4) if directory[i * 16 + 15]]

    def source_kept(r):
        return read_disk_image(DISK) == {"ALPHA": alpha} if EXT else (ram_files(r) == [b"ALPHA"]
                                                                    and r.bytes("RamHeap", 256) == alpha)

    def screen(nt, name, listing, status, devs=devs, active=active, band_text=None):
        panes = (listing, []) if active == 0 else ([], listing)
        want = compose(nt0, [cmdwin(*panes, active=active, status=status, devs=devs)])
        if band_text is not None:
            want = band(want, band_text)
        check(fails, name, nt == want, f"crc32 {zlib.crc32(nt):08x}, expected {zlib.crc32(want):08x}")

    # C with ALPHA selected: no block read (BETA still on the tape, no
    # read in the log), the header on the long leader and the 256 bytes
    # on the short one, COPIED; the screen while the header went out
    # says RECORDING, CTRL+STOP ENDS on the status row and, since
    # lf-1576, on the status band too (TapeSave's notice, which every
    # writer gets); the band is blank again on the screen after. On
    # ea13d77 the existence check reads a block first.
    r = run(route + c_key, "cp-tape", tape_blocks([("BETA", beta)]), **source)
    puts = tape_puts(r)
    check(fails, "cp-tape", [(leader, block) for leader, block, _ in puts] == [(1, header), (0, alpha)]
          and r.peek("CmdStatus") == 1 and reads(r) == 0 and left(r) == 2 and r.peek("DgOpenFlag") == 0
          and source_kept(r),
          f"blocks {[(leader, len(block)) for leader, block, _ in puts]}, status {r.peek('CmdStatus')}, "
          f"{reads(r)} reads, {left(r)} blocks left, 256 bytes crc32 "
          f"{zlib.crc32(puts[1][1]) if len(puts) > 1 else 0:08x}, expected {zlib.crc32(alpha):08x}")
    screen(puts[0][2] if puts else b"", "cp-tape-recording", ["ALPHA"], recording, band_text=recording)
    screen(r.nt(), "cp-tape-screen", ["ALPHA"], b"COPIED")
    # CTRL+STOP during the header, carry from the BIOS: nothing
    # recorded, the payload not attempted, STORAGE ERROR and no COPIED,
    # the source as it was
    r = run(route + c_key, "cp-tape-stop", tape_blocks([("BETA", beta)]), fail=True, **source)
    puts = tape_puts(r)
    check(fails, "cp-tape-stop", [(leader, block) for leader, block, _ in puts] == [(1, b"")]
          and r.peek("CmdStatus") == 5 and reads(r) == 0 and left(r) == 2 and r.peek("DgOpenFlag") == 0
          and source_kept(r),
          f"blocks {[(leader, len(block)) for leader, block, _ in puts]}, status {r.peek('CmdStatus')}, "
          f"{reads(r)} reads, source kept {source_kept(r)}")
    screen(r.nt(), "cp-tape-stop-screen", ["ALPHA"], b"STORAGE ERROR")
    # I and A with the tape in both panes: TAPE IS NO TARGET before a
    # block is read, nothing recorded, TapeHdr (which the open for
    # writing takes) as it was, nothing written to RAM
    pattern = bytes(range(0x41, 0x41 + 19))
    seeded = [(5, f"debug write_block memory {ts['TapeHdr']} [binary format H* {pattern.hex()}]")]
    for key, name in ((i_key, "imp-both-tape"), (a_key, "imp-both-tape-all")):
        r = run(both + seeded + key, name, tape_blocks([("ALPHA", alpha)]))
        check(fails, name, r.peek("CmdStatus") == 16 and reads(r) == 0 and left(r) == 2
              and tape_puts(r) == [] and r.bytes("TapeHdr", 19) == pattern and ram_files(r) == []
              and r.peek("DgOpenFlag") == 0,
              f"status {r.peek('CmdStatus')}, {reads(r)} reads, {left(r)} blocks left, {len(tape_puts(r))} puts, "
              f"TapeHdr kept {r.bytes('TapeHdr', 19) == pattern}, RAM {ram_files(r)}")
        screen(r.nt(), name + "-screen", [], no_target, devs=(b"TAPE", b"TAPE"), active=0)


def tape_note_checks(ts, rom, fails):
    """The notepad's SAVE AS and SAVE to tape and its FILE > OPEN from
    tape through the write and read traps (lf-1576): before the header
    goes out the status band says RECORDING, CTRL+STOP ENDS on a screen
    with the FILE menu and the SAVE AS dialogue gone; CTRL+STOP during
    the header is COULD NOT SAVE and the document stays modified and
    unsaved; before a read the band says READING TAPE, CTRL+STOP ENDS;
    the band is blank again on the screen after. On the TAPE=1 ROM a new
    note is the boot device's: the tape on a bare machine, so the disk
    machine, whose boot device is the disk, skips these (the Commander's
    copy covers its recording there, cp-tape-recording)."""
    print("tape notices, notepad:")
    if EXT:
        print("  skipped: the boot device is the disk, a new note is the disk's")
        return

    def press(x, y):
        return [(5, f"debug write memory {ts['PtrX']} {x}; debug write memory {ts['PtrY']} {y}; "
                    f"debug write memory {ts['EvLastX']} {x}; debug write memory {ts['EvLastY']} {y}"),
                (5, "key_down 6 0x02"), (5, "key_up 6 0x02")]

    def tap(row, mask):
        return [(3, f"key_down {row} {mask}"), (3, f"key_up {row} {mask}")]
    new, save, reopen = press(88, 3) + press(96, 11), press(88, 3) + press(96, 27), press(88, 3) + press(96, 19)
    a_key = tap(2, 0x40)
    recording, reading = b"RECORDING, CTRL+STOP ENDS", b"READING TAPE, CTRL+STOP ENDS"
    header = b"MSXT" + b"LETTER".ljust(13, b"\0") + (256).to_bytes(2, "little")
    blank_band = bytes([0xA0]) * COLS

    def band_of(nt):
        return nt[STATROW * COLS:(STATROW + 1) * COLS]

    def no_chrome(nt, final):
        """The FILE menu's rows and the dialogue's as on the screen after:
        neither is on the screen at the block. Row 7 holds the first
        document row, which the second save changes."""
        return nt[COLS:6 * COLS] == final[COLS:6 * COLS] and nt[8 * COLS:15 * COLS] == final[8 * COLS:15 * COLS]

    # FILE > NEW, A, FILE > SAVE (SAVE AS for a new note: LETTER, ENTER),
    # A again, FILE > SAVE (by name now, no dialogue): two recordings of
    # the header and the document, the band saying RECORDING at both
    # headers over a screen without the menu or the dialogue, saved and
    # unmodified after, the band blank
    r = Run(ts, tape_put_steps(ts) + new + a_key + save + input_note_name("LETTER") + a_key + save + [(10, "")],
            "note-tape-save", rom=rom)
    puts = tape_puts(r)
    blocks = [(leader, block) for leader, block, _ in puts]
    check(fails, "note-tape-save", blocks == [(1, header), (0, doc("A")), (1, header), (0, doc("AA"))]
          and r.peek("NoteSaved") == 1 and r.peek("NoteModified") == 0 and r.bytes("NoteName", 7) == b"LETTER\0"
          and r.bytes("NoteBuf", 256) == doc("AA") and r.peek("DgOpenFlag") == 0 and band_of(r.nt()) == blank_band,
          f"blocks {[(leader, len(block)) for leader, block in blocks]}, saved {r.peek('NoteSaved')}, "
          f"modified {r.peek('NoteModified')}, name {r.bytes('NoteName', 7)}, band after {band_of(r.nt())[:4].hex()}")
    for name, i in (("note-tape-saveas-recording", 0), ("note-tape-save-recording", 2)):
        nt = puts[i][2] if len(puts) > i else b""
        check(fails, name, len(nt) == COLS * ROWS and band_of(nt) == bytes(c | 0x80 for c in recording.ljust(COLS))
              and no_chrome(nt, r.nt()),
              f"band {bytes(c & 0x7F for c in band_of(nt)).rstrip()!r}, menu and dialogue gone "
              f"{no_chrome(nt, r.nt()) if nt else None}")
    # CTRL+STOP during the header: nothing recorded, the payload not
    # attempted, COULD NOT SAVE, the document modified and not saved
    r = Run(ts, tape_put_steps(ts, fail=True) + new + a_key + save + input_note_name("LETTER") + [(10, "")],
            "note-tape-stop", rom=rom)
    puts = tape_puts(r)
    check(fails, "note-tape-stop", [(leader, block) for leader, block, _ in puts] == [(1, b"")]
          and r.peek("NoteModified") == 1 and r.peek("NoteSaved") == 0 and r.peek("DgOpenFlag") == 1
          and r.nt()[9 * COLS + 7:9 * COLS + 21] == b"COULD NOT SAVE" and r.bytes("NoteBuf", 256) == doc("A"),
          f"blocks {[(leader, len(block)) for leader, block, _ in puts]}, modified {r.peek('NoteModified')}, "
          f"saved {r.peek('NoteSaved')}, alert {r.peek('DgOpenFlag')} {r.nt()[9 * COLS + 7:9 * COLS + 21]}")
    # FILE > OPEN on a new note of the tape's: the next file, LETTER,
    # the band saying READING TAPE at both blocks with the menu gone, the
    # document and its name in after, the band blank
    letter = doc("HELLO")
    r = Run(ts, tape_trap_steps(ts, tape_blocks([("LETTER", letter)])) + new + reopen + [(10, "")],
            "note-tape-read", rom=rom)
    nts = tape_reads(r)
    check(fails, "note-tape-read", r.bytes("NoteBuf", 256) == letter and r.bytes("NoteName", 7) == b"LETTER\0"
          and r.peek("NoteResult") == 0 and r.peek("DgOpenFlag") == 0 and band_of(r.nt()) == blank_band
          and len(nts) == 2,
          f"name {r.bytes('NoteName', 7)}, crc32 {zlib.crc32(r.bytes('NoteBuf', 256)):08x} for {zlib.crc32(letter):08x}, "
          f"{len(nts)} blocks, band after {band_of(r.nt())[:4].hex()}")
    check(fails, "note-tape-reading", len(nts) == 2
          and all(band_of(nt) == bytes(c | 0x80 for c in reading.ljust(COLS)) and nt[COLS:6 * COLS] == r.nt()[COLS:6 * COLS]
                  for nt in nts),
          f"bands {[bytes(c & 0x7F for c in band_of(nt)).rstrip() for nt in nts]!r}")


def note_width_document(lines):
    """Independent on-disk oracle: legacy chunks plus continuation byte 1."""
    chunks = []
    for line in lines:
        parts = [line[i:i+14] for i in range(0, len(line), 14)] or [b""]
        chunks += [part.ljust(14) + bytes((0, int(i < len(parts)-1)))
                   for i, part in enumerate(parts)]
    assert len(chunks) <= 16
    return b"".join(chunks) + (b" "*14 + b"\0\0")*(16-len(chunks))


def note_width_steps(syms):
    def point(x, y):
        return [(5, f"debug write memory {syms['PtrX']} {x}; debug write memory {syms['PtrY']} {y}; "
                    f"debug write memory {syms['EvLastX']} {x}; debug write memory {syms['EvLastY']} {y}")]
    def click(x, y):
        return point(x, y) + [(5, "exec xdotool mousedown 1"), (5, "exec xdotool mouseup 1")]
    def tap(row, mask):
        return [(5, f"key_down {row} {mask}"), (5, f"key_up {row} {mask}")]
    def menu(y):
        return click(88, 3) + click(96, y)
    def drag(x, y, dx, dy):
        # Host mouse events must arrive before release even on a fast,
        # unthrottled host. Keep each delta within the ROM's 64px clamp.
        moves = ([(5, f"mouse_move {dx} {dy}")] if abs(dx) <= 128 else
                 [(5, f"mouse_move {dx//2} {dy//2}")]*2)
        return point(x, y) + [(5, "set ::throttle on"),
                             (5, "exec xdotool mousedown 1")] + moves + [
            (5, "exec xdotool mouseup 1"), (10, "set ::throttle off")]
    # These subjects are the unwrapped display (lf-1219): WRAP off, as
    # the SETTINGS button would leave it, before anything is typed.
    init = [(10, "plug joyporta mouse"), (10, "exec xdotool mousemove 300 200"),
            (5, f"debug write memory {syms['SetWrap']} 0")]
    # Reach the old limit through the keyboard, then drag the real grip.
    base = init + menu(11) + tap(3, 32)*14
    grow = drag(186, 114, 32, 16)       # 16x9 -> 18x10
    shrink = drag(202, 122, -192, -96)  # -> 6x4
    regrow = drag(106, 74, 192, 96)     # -> 18x10
    return base, grow, shrink, regrow, click, tap, menu


def note_width_checks(syms, fails):
    base, grow, shrink, regrow, click, tap, menu = note_width_steps(syms)
    text = b"H"*14 + b"I"*6
    document = note_width_document([text])
    typed = base + grow + tap(3, 64)*6
    def check_view(name, steps, width, height, x, expected=document, lines=None, y=0):
        r = Run(syms, steps + [(10, "")], name, files={})
        logical = lines or [text] + [b""]*14
        left = max(0, x-(width-3))
        painted = [(i+1, 1, line[left:], False) for i, line in enumerate(logical)]
        painted += [(y+1, x-left+1, logical[y][x:x+1] or b" ", True),
                    (-2, len(logical), b"", False)]
        want = compose(expected_nt(), [(8, 6, width, height, b"NOTEPAD", painted)])
        check(fails, name, r.bytes('NoteBuf', 256) == expected and r.nt() == want
              and r.peek('NoteCursorX') == x and r.peek('NoteCursorY') == y
              and r.peek('NoteLeftCol') == left and r.peek('WinW') == width
              and r.peek('WinH') == height and r.peek('NoteRows') == len(logical),
              f"document {zlib.crc32(r.bytes('NoteBuf', 256)):08x}/{zlib.crc32(expected):08x}, "
              f"screen {zlib.crc32(r.nt()):08x}/{zlib.crc32(want):08x}, "
              f"caret {r.peek('NoteCursorX')},{r.peek('NoteCursorY')}, left {r.peek('NoteLeftCol')}, "
              f"size {r.peek('WinW')}x{r.peek('WinH')}")
        return r
    check_view('note-width-grow', typed, 18, 10, 20)
    check_view('note-width-shrink', typed + shrink, 6, 4, 20)
    left = [(5, 'key_down 6 1')] + tap(8, 16)*20 + [(5, 'key_up 6 1')]
    check_view('note-width-left', typed + shrink + left, 6, 4, 0)
    check_view('note-width-regrow', typed + shrink + regrow, 18, 10, 20)
    # Insert across a chunk boundary, split, and join using real keys.
    at_start = typed + left
    check_view('note-width-insert', at_start + tap(5, 32), 18, 10, 1,
               note_width_document([b'X'+text]), [b'X'+text]+[b'']*14)
    right = [(5, 'key_down 6 1')] + tap(8, 128)*10 + [(5, 'key_up 6 1')]
    split = at_start + right + tap(7, 128)
    check_view('note-width-split', split, 18, 10, 0,
               note_width_document([text[:10], text[10:]]),
               [text[:10], text[10:]]+[b'']*14, y=1)
    check_view('note-width-join', split + tap(7, 32), 18, 10, 10)
    # Backspace across the chunk boundary must retain the entire tail.
    back = typed + tap(7, 32)*7
    check_view('note-width-back', back, 18, 10, 13,
               note_width_document([b'H'*13]), [b'H'*13]+[b'']*15)
    # Each direction is checked separately: a wide line is one logical
    # row, even when the cursor is in its second physical chunk.
    up = typed + tap(7, 128) + [(5, 'key_down 6 1')] + tap(8, 32) + [(5, 'key_up 6 1')]
    check_view('note-width-up', up, 18, 10, 0)
    down = at_start + [(5, 'key_down 6 1')] + tap(8, 64) + [(5, 'key_up 6 1')]
    check_view('note-width-down', down, 18, 10, 0, y=1)
    # Three chunks exceed even the maximum 30-cell screen interior.
    long_text = b'H'*14 + b'I'*28
    check_view('note-width-long', typed + tap(3, 64)*22, 18, 10, 42,
               note_width_document([long_text]), [long_text]+[b'']*13)
    # All 224 text slots remain usable; overflow and ENTER refuse without
    # replacing the last character or dropping a later logical line.
    full = b'H'*14 + b'I'*210
    check_view('note-width-full', base + grow + tap(3, 64)*210 + tap(5, 32) + tap(7, 128),
               18, 10, 224, note_width_document([full]), [full])
    # Extending the first line must shift later lines, not overwrite them.
    later = base + tap(7, 128) + tap(5, 32)
    back_up = [(5, 'key_down 6 1')] + tap(8, 32) + tap(8, 128)*13 + [(5, 'key_up 6 1')]
    check_view('note-width-preserve-next', later + back_up + grow + tap(3, 64)*6,
               18, 10, 20, note_width_document([text, b'X']), [text, b'X']+[b'']*13)
    bottom = [(5, 'key_down 6 1')] + tap(8, 64)*15 + [(5, 'key_up 6 1')]
    r = Run(syms, base + bottom + tap(7, 128) + [(10, '')], 'note-width-last-blank')
    check(fails, 'note-width-last-blank', r.bytes('NoteBuf', 256) == note_width_document([b'H'*14])
          and (r.peek('NoteCX'), r.peek('NoteCY')) == (14, 15)
          and r.bytes('NoteName', 5) == b'NOTE\0',
          f"last blank row ENTER preserves document {zlib.crc32(r.bytes('NoteBuf', 256)):08x}")
    for closed in (False, True):
        steps = typed + menu(27) + input_note_name() + tap(5, 32)
        if closed:
            steps += click(66, 50) + click(60, 98)
        steps += menu(19) + tap(7, 128)
        name = 'note-width-file-' + ('closed' if closed else 'existing')
        r = Run(syms, steps + [(10, '')], name, files={})
        stored = read_disk_image(DISK).get('NOTE') if EXT else r.bytes('RamHeap', 256)
        check(fails, name, r.bytes('NoteBuf', 256) == document == stored
              and r.bytes('NoteName', 5) == b'NOTE\0'
              and r.peek('NoteModified') == 0 and r.peek('WndCount') == 1
              and r.peek('DgOpenFlag') == 0,
              f"complete UI roundtrip crc32 {zlib.crc32(r.bytes('NoteBuf', 256)):08x}, "
              f"expected {zlib.crc32(document):08x}")


def wrap_layout(doc, cx, cy, width):
    """The screen rows NoteWalk lays out (lf-1529), stated independently:
    a logical line is its chunks joined by continuation bytes, trailing
    spaces trimmed but laid out at least as far as the caret; it breaks
    at the last space in (pos, pos+width], which is not shown, or hard
    at pos+width. The caret belongs to the last row starting at or
    before it, and to the next row's first cell when its column would
    be the width, with a row added for it at the end of its line.
    Returns the rows' texts, the caret's (row, column) and, a row at
    a time, the packed cell (chunk*16+column) of each character."""
    rows, caret, first, packed = [], None, 0, []
    while first < 16:
        last = first
        while last < 15 and doc[last * 16 + 15] == 1:
            last += 1
        text = b"".join(doc[k * 16:k * 16 + 14] for k in range(first, last + 1))
        n = len(text.rstrip(b" "))
        cur = first <= cy <= last
        x = cx + 14 * (cy - first) if cur else None
        if cur:
            n = max(n, x)
        pos, segs = 0, []
        while n - pos > width:
            s = next((i for i in range(pos + width, pos, -1) if text[i] == 32), None)
            if s is None:
                segs.append((pos, pos + width))
                pos += width
            else:
                segs.append((pos, s))
                pos = s + 1
        segs.append((pos, n))
        for s, e in segs:
            if cur and x >= s:
                caret = (len(rows), x - s)
            rows.append(text[s:e])
            packed.append([(first + k // 14) * 16 + k % 14 for k in range(s, e)])
        if cur and caret[1] == width:
            caret = (caret[0] + 1, 0)
            if caret[0] == len(rows):
                rows.append(b"")
                packed.append([])
        first = last + 1
    return rows, caret, packed


def wrap_win(doc, cx, cy, top, x=8, y=6, w=NOTE_W, h=NOTE_H, title=b"NOTEPAD", sel=None):
    """A wrapped notepad window for compose(), with its rows and caret;
    `sel` = (lower, upper) packed cells: those are shown inverted and the
    caret is not, as the ROM has it in the front window."""
    width, vis = w - 2, h - 2
    rows, caret, packed = wrap_layout(doc, cx, cy, width)
    lines = [(1 + i, 1, (rows[top + i] if top + i < len(rows) else b"").ljust(width), False) for i in range(vis)]
    lines += [(-1, top, b"", False), (-2, len(rows), b"", False)]
    if sel is not None:
        for i in range(vis):
            if top + i < len(rows):
                for col, (ch, cell) in enumerate(zip(rows[top + i], packed[top + i])):
                    if sel[0] <= cell < sel[1]:
                        lines.append((1 + i, 1 + col, bytes((ch,)), True))
    elif top <= caret[0] < top + vis:
        lines.append((1 + caret[0] - top, 1 + caret[1], rows[caret[0]][caret[1]:caret[1] + 1] or b" ", True))
    return (x, y, w, h, title, lines), rows, caret


def wrap_steps(syms):
    """The input of the wrap subjects: pointer, clicks, keys, text and
    the grip, as note_width_steps has them, in one namespace so a timing
    probe can type the same documents."""
    import types
    s = types.SimpleNamespace()

    def point(x, y):
        return [(5, f"debug write memory {syms['PtrX']} {x}; debug write memory {syms['PtrY']} {y}; "
                    f"debug write memory {syms['EvLastX']} {x}; debug write memory {syms['EvLastY']} {y}")]

    def click(x, y):
        return point(x, y) + [(5, "exec xdotool mousedown 1"), (5, "exec xdotool mouseup 1")]

    def tap(row, mask):
        return [(5, f"key_down {row} {mask}"), (5, f"key_up {row} {mask}")]

    def shifted(row, mask):
        return [(5, "key_down 6 1")] + tap(row, mask) + [(5, "key_up 6 1")]

    def text(value):
        return sum((tap(8, 1) if c == " " else tap((ord(c) - 65 + 22) // 8, 1 << ((ord(c) - 65 + 22) % 8))
                    for c in value), [])

    def drag(x, y, dx, dy):
        moves = ([(5, f"mouse_move {dx} {dy}")] if abs(dx) <= 128 and abs(dy) <= 128 else
                 [(5, f"mouse_move {dx // 2} {dy // 2}")] * 2)
        return point(x, y) + [(5, "set ::throttle on"), (5, "exec xdotool mousedown 1")] + moves + [
            (5, "exec xdotool mouseup 1"), (10, "set ::throttle off")]

    s.point, s.click, s.tap, s.shifted, s.text, s.drag = point, click, tap, shifted, text, drag
    s.init = [(10, "plug joyporta mouse"), (10, "exec xdotool mousemove 300 200")]
    s.new = s.init + click(88, 3) + click(96, 11)                   # FILE > NEW
    s.settings = click(20, 4) + click(30, 20)                      # MSX DESK > SETTINGS
    s.up, s.down, s.home, s.esc, s.enter = shifted(8, 32), shifted(8, 64), tap(8, 2), tap(7, 4), tap(7, 128)
    s.words = b"THE QUICK BROWN FOX JUMPS OVER"
    s.wall = b"H" * 20
    s.timing = [(1, f"debug set_bp {syms['FrameWatch']} {{}} {{set ::framestart [machine_info time]}}; "
                    f"debug set_bp {syms['MainLoop']} {{}} {{if {{[info exists ::framestart]}} {{note \"frame us [expr {{round(([machine_info time] - $::framestart) * 1000000)}}]\"}}}}; "
                    f"debug set_bp {syms['NoteDraw']} {{}} {{set ::drawstart [machine_info time]}}; "
                    f"debug set_bp {syms['WndScrollBar']} {{}} {{if {{[info exists ::drawstart]}} {{note \"draw us [expr {{round(([machine_info time] - $::drawstart) * 1000000)}}]\"; unset ::drawstart}}}}")]
    s.to_minimum = drag(186, 114, -160, -80)
    return s


def wrap_checks(syms, fails):
    """WRAP (lf-1529): the layout against wrap_layout, the resize round
    trip, up/down/HOME by screen row, the SETTINGS button, WRAP off as
    lf-1219 left it, and the full document at four columns within the
    frame budget on both machines."""
    print("wrap:")
    import re
    s = wrap_steps(syms)
    click, tap, shifted, text, drag = s.click, s.tap, s.shifted, s.text, s.drag
    init, new, settings = s.init, s.new, s.settings
    up, down, home, esc, enter = s.up, s.down, s.home, s.esc, s.enter
    words, wall, timing = s.words, s.wall, s.timing

    def view(name, steps, typed, cx, cy, top, w=NOTE_W, h=NOTE_H, wrap=1, rows_want=None, caret_want=None, sel=None):
        """One boot: the document is the typed lines, the screen the
        compositor's wrapped window, the caret and the counts the oracle's."""
        r = Run(syms, timing + steps + [(10, "")], name, files={})
        doc = note_width_document(typed)
        win, rows, caret = wrap_win(doc, cx, cy, top, w=w, h=h, sel=sel)
        if rows_want is not None:                            # the oracle agrees with the ticket
            assert rows == rows_want + [b""] * (len(rows) - len(rows_want)), (rows, rows_want)
        if caret_want is not None:
            assert caret == caret_want, (caret, caret_want)
        want = compose(expected_nt(), [win])
        frames = list(map(int, re.findall(r"frame us (\d+)", r.log)))
        draws = list(map(int, re.findall(r"draw us (\d+)", r.log)))
        ok = (r.bytes("NoteBuf", 256) == doc and r.nt() == want
              and (r.peek("NoteCX"), r.peek("NoteCY")) == (cx, cy)
              and r.peek("NoteRows") == len(rows) and r.peek("NoteCursorY") == caret[0]
              and r.peek("NwCaretCol") == caret[1] and r.peek("NoteTop") == top
              and r.peek("NoteLeftCol") == 0 and (r.peek("WinW"), r.peek("WinH")) == (w, h)
              and r.peek("SetWrap") == wrap and r.peek("Dropped", 2) == 0)
        check(fails, name, ok,
              f"document {zlib.crc32(r.bytes('NoteBuf', 256)):08x}/{zlib.crc32(doc):08x}, "
              f"screen {zlib.crc32(r.nt()):08x}/{zlib.crc32(want):08x}, caret ({r.peek('NoteCX')}, {r.peek('NoteCY')}) "
              f"expected ({cx}, {cy}), row {r.peek('NoteCursorY')}/{caret[0]} col {r.peek('NwCaretCol')}/{caret[1]}, "
              f"rows {r.peek('NoteRows')}/{len(rows)}, top {r.peek('NoteTop')}/{top}, size {r.peek('WinW')}x{r.peek('WinH')}, "
              f"Dropped={r.peek('Dropped', 2)}, max frame {max(frames)} us, max draw {max(draws) if draws else 0} us")
        return r

    # thirty characters with spaces in fourteen columns: three rows at the spaces
    basic = view("wrap-basic", new + text(words.decode()), [words], 2, 2, 0,
                 rows_want=[b"THE QUICK", b"BROWN FOX", b"JUMPS OVER"], caret_want=(2, 10))
    # a word of twenty: hard at fourteen
    view("wrap-long", new + text(wall.decode()), [wall], 6, 1, 0,
         rows_want=[b"H" * 14, b"H" * 6], caret_want=(1, 6))
    # the grip from 16x9 to 10x9 lays the words out in eight columns and
    # back again; the document's 256 bytes do not change
    shrink = drag(186, 114, -96, 0)
    regrow = drag(138, 114, 96, 0)
    view("wrap-resize", new + text(words.decode()) + shrink, [words], 2, 2, 0, w=10,
         rows_want=[b"THE", b"QUICK", b"BROWN", b"FOX", b"JUMPS", b"OVER"], caret_want=(5, 4))
    # the grip to 6x4 without a key after it (lf-1555): the view follows the
    # caret down to its own empty row after OVER, which the scroll bar
    # counts at once (23 rows); LEFT takes that row away, RIGHT brings it
    # back, and typed at 6x4 the line has it too
    left, right = shifted(8, 16), shifted(8, 128)
    shrunk = new + text(words.decode()) + s.to_minimum
    view("wrap-shrink-follow", shrunk, [words], 2, 2, 8, w=6, h=4,
         rows_want=[b"THE", b"QUIC", b"K", b"BROW", b"N", b"FOX", b"JUMP", b"S", b"OVER", b""], caret_want=(9, 0))
    view("wrap-shrink-left", shrunk + left, [words], 1, 2, 8, w=6, h=4, caret_want=(8, 3))
    view("wrap-shrink-left-right", shrunk + left + right, [words], 2, 2, 8, w=6, h=4, caret_want=(9, 0))
    # and back to 16x9 (lf-1565): the three rows and the caret in view
    # again (top 0), as wrap-basic, not the top of 6x4 over empty rows
    view("wrap-shrink-regrow", shrunk + drag(106, 74, 160, 80), [words], 2, 2, 0,
         rows_want=[b"THE QUICK", b"BROWN FOX", b"JUMPS OVER"], caret_want=(2, 10))
    view("wrap-narrow-typed", new + s.to_minimum + text(words.decode()), [words], 2, 2, 8, w=6, h=4, caret_want=(9, 0))
    # ENTER after a line that fills its row (lf-1564): the caret's empty
    # row goes with the caret, no blank row stays between the lines, and
    # UP lands on the full line, not on that row. ENTER after a line of
    # 13 or more dropped a frame at 60 Hz (17.2 ms); Dropped counts the
    # whole route since lf-1583, and a line of 13 is asserted as well.
    full = b"ABCDEFGHIJKLMN"
    enter_counted = enter
    full_enter = new + text(full.decode()) + enter_counted + text("X")
    view("wrap-full-enter", full_enter, [full, b"X"], 1, 1, 0,
         rows_want=[full, b"X"], caret_want=(1, 1))
    view("wrap-full-enter-again", full_enter + enter_counted + text("Y"), [full, b"X", b"Y"], 1, 2, 0,
         rows_want=[full, b"X", b"Y"], caret_want=(2, 1))
    view("wrap-full-enter-up", full_enter + up, [full, b"X"], 1, 0, 0, caret_want=(0, 1))
    view("wrap-13-enter", new + text(full[:13].decode()) + enter + text("X"), [full[:13], b"X"], 1, 1, 0,
         rows_want=[full[:13], b"X"], caret_want=(1, 1))
    view("wrap-narrow-full-enter", new + s.to_minimum + text("ABCD") + enter_counted + text("X"), [b"ABCD", b"X"],
         1, 1, 0, w=6, h=4, rows_want=[b"ABCD", b"X"], caret_want=(1, 1))
    # WRAP off: eight lines, the grip to 6x4, and the caret on line 8 is in
    # view (NoteTop 7, the line before it above)
    off_lines = [(5, f"debug write memory {syms['SetWrap']} 0")] + new + (text("A") + enter) * 8
    r = Run(syms, off_lines + s.to_minimum + [(10, "")], "wrap-off-shrink-follow", files={})
    nt = r.nt()
    check(fails, "wrap-off-shrink-follow", r.peek("NoteTop") == 7 and r.peek("NoteCursorY") == 8
          and (r.peek("WinW"), r.peek("WinH")) == (6, 4) and nt[7 * 32 + 9] == ord("A")
          and nt[8 * 32 + 9] == ord(" ") | 128 and r.peek("SetWrap") == 0,
          f"top {r.peek('NoteTop')}/7, caret line {r.peek('NoteCursorY')}/8, size {r.peek('WinW')}x{r.peek('WinH')}, "
          f"cells {nt[7 * 32 + 9]:02x} {nt[8 * 32 + 9]:02x}, expected 41 a0")
    # and back to 16x9 (lf-1571): the top comes down until the last line
    # with text or the caret's line is the last row, not the top of 6x4
    # over empty lines. With the caret on the empty line 8 that is top 2
    # (lines 2-8); without the last ENTER the caret is on line 7 and the
    # top 1 = 8 lines - 7 rows. The typing dropped 11 frames at 60 Hz
    # (ENTER 16.7 to 19.2 ms, a key 15.3 to 15.9); Dropped counts the
    # whole route since lf-1583.
    regrow_off = s.to_minimum + drag(106, 74, 160, 80)
    for name, steps, cx, cy, top in [
            ("wrap-off-shrink-regrow", off_lines, 0, 8, 2),
            ("wrap-off-shrink-regrow-text", off_lines[:-len(text("A") + enter)] + text("A"), 1, 7, 1)]:
        r = Run(syms, steps + regrow_off + [(10, "")], name, files={})
        lines = [b"A"] * 8 + [b""] * 8
        want = compose(expected_nt(), [note_win(8, 6, lines, cx, cy, top)])
        check(fails, name, r.nt() == want and r.peek("NoteTop") == top
              and (r.peek("NoteCX"), r.peek("NoteCY")) == (cx, cy)
              and r.bytes("NoteBuf", 256) == note_width_document(lines[:8])
              and (r.peek("WinW"), r.peek("WinH")) == (NOTE_W, NOTE_H) and r.peek("SetWrap") == 0
              and r.peek("Dropped", 2) == 0,
              f"top {r.peek('NoteTop')}/{top}, caret ({r.peek('NoteCX')}, {r.peek('NoteCY')}) expected ({cx}, {cy}), "
              f"size {r.peek('WinW')}x{r.peek('WinH')}, screen {zlib.crc32(r.nt()):08x}/{zlib.crc32(want):08x}, "
              f"Dropped={r.peek('Dropped', 2)}")
    # The grip from 6x4 to the screen's edge with WRAP off (lf-1581): 22x17,
    # the eight lines and the caret's in view from the top; the compose
    # of that frame was 15.1 to 15.3 ms at 60 Hz and dropped one.
    r = Run(syms, off_lines + s.to_minimum + drag(106, 74, 288, 208) + [(10, "")], "wrap-off-regrow-max", files={})
    lines = [(i + 1, 1, b"A", False) for i in range(8)] + [(-1, 0, b"", False), (9, 1, b" ", True)]
    want = compose(expected_nt(), [(8, 6, 22, 17, b"NOTEPAD", lines)])
    check(fails, "wrap-off-regrow-max", r.nt() == want and r.peek("NoteTop") == 0
          and (r.peek("WinW"), r.peek("WinH")) == (22, 17) and r.peek("SetWrap") == 0
          and r.bytes("NoteBuf", 256) == note_width_document([b"A"] * 8 + [b""])
          and r.peek("Dropped", 2) == 0,
          f"top {r.peek('NoteTop')}, size {r.peek('WinW')}x{r.peek('WinH')}, "
          f"screen {zlib.crc32(r.nt()):08x}/{zlib.crc32(want):08x}, Dropped={r.peek('Dropped', 2)}")
    r = view("wrap-resize-back", new + text(words.decode()) + shrink + regrow, [words], 2, 2, 0)
    check(fails, "wrap-resize-same", r.nt() == basic.nt() and r.bytes("NoteBuf", 256) == basic.bytes("NoteBuf", 256),
          f"after 16x9 -> 10x9 -> 16x9 the screen is {zlib.crc32(r.nt()):08x}, before {zlib.crc32(basic.nt()):08x}")
    # up and down move a screen row and keep the column where the row is
    # long enough; HOME goes to the start of the screen row
    typed = new + text(words.decode())
    view("wrap-up", typed + up, [words], 5, 1, 0, caret_want=(1, 9))              # X 19, the end of BROWN FOX
    view("wrap-up-up", typed + up + up, [words], 9, 0, 0, caret_want=(0, 9))      # X 9
    view("wrap-down", typed + up + up + down + down, [words], 1, 2, 0, caret_want=(2, 9))   # X 29
    view("wrap-home", typed + up + up + down + down + home, [words], 6, 1, 0, caret_want=(2, 0))  # X 20
    # a selection across two break points (lf-1526): SELECT at the end,
    # then two rows up marks X 9 to 29, and both parts show inverted
    select = tap(7, 64)
    r = view("wrap-select", typed + select + up + up, [words], 9, 0, 0, caret_want=(0, 9),
             sel=(0x09, 0x22))
    check(fails, "wrap-select-marks", r.bytes("NoteAnchor", 4) == bytes((0x82, 2, 9, 0)),
          f"anchor/end {r.bytes('NoteAnchor', 4).hex()}, expected 82020900")
    view("wrap-long-up", new + text(wall.decode()) + up, [wall], 6, 0, 0, caret_want=(0, 6))
    view("wrap-long-down", new + text(wall.decode()) + up + down, [wall], 6, 1, 0, caret_want=(1, 6))
    # WRAP off, as the SETTINGS button leaves it: the lf-1219 display, the
    # line scrolled so the caret is in the last column, and HOME at the
    # start of the logical line
    off = [(5, f"debug write memory {syms['SetWrap']} 0")]
    for name, steps, x in (("wrap-off", off + typed, 30), ("wrap-off-home", off + typed + home, 0)):
        r = Run(syms, steps + [(10, "")], name, files={})
        left = max(0, x - 13)
        painted = [(1, 1, words[left:], False), (1, x - left + 1, words[x:x + 1] or b" ", True), (-2, 14, b"", False)]
        want = compose(expected_nt(), [(8, 6, NOTE_W, NOTE_H, b"NOTEPAD", painted)])
        check(fails, name, r.nt() == want and r.bytes("NoteBuf", 256) == note_width_document([words])
              and r.peek("NoteCursorX") == x and r.peek("NoteLeftCol") == left and r.peek("SetWrap") == 0,
              f"screen {zlib.crc32(r.nt()):08x}/{zlib.crc32(want):08x}, caret {r.peek('NoteCursorX')}, left {r.peek('NoteLeftCol')}")
    # the WRAP button: TAB to the seventh row and ENTER turns it off, and
    # the open notepad is laid out again at once; ESC closes SETTINGS
    toggle = typed + settings + tap(7, 8) * 6
    r = Run(syms, toggle + enter + esc + [(10, "")], "wrap-toggle-off", files={})
    painted = [(1, 1, words[17:], False), (1, 14, b" ", True), (-2, 14, b"", False)]
    want = compose(expected_nt(), [(8, 6, NOTE_W, NOTE_H, b"NOTEPAD", painted)])
    check(fails, "wrap-toggle-off", r.nt() == want and r.peek("SetWrap") == 0 and r.peek("WndCount") == 1
          and r.peek("NoteLeftCol") == 17,
          f"screen {zlib.crc32(r.nt()):08x}/{zlib.crc32(want):08x}, WRAP {r.peek('SetWrap')}, left {r.peek('NoteLeftCol')}")
    view("wrap-toggle-on", toggle + enter + enter + esc, [words], 2, 2, 0)
    # the record: SAVE after the toggle, and WRAP comes back off from the file
    backend = 5 if EXT else 1
    r = Run(syms, init + settings + tap(7, 8) * 6 + enter + tap(7, 8) + enter + [(10, "")], "wrap-save", files={})
    stored = read_disk_image(DISK).get("SETTINGS") if EXT else r.bytes("RamHeap", SET_SIZE)
    check(fails, "wrap-save", stored == set_record(1, 0, backend, wrap=0) and r.peek("SetWrap") == 0,
          f"SETTINGS {stored.hex() if stored else None}")
    # a full document, 224 characters, typed in fourteen columns and then
    # shown in four: 57 rows, laid out and painted within the frame on
    # both machines, no frame dropped
    for name, line in (("wrap-full", b"I" * 224), ("wrap-full-spaces", b"I " * 112)):
        typing = new + text(line.decode())
        rows, caret, _ = wrap_layout(note_width_document([line]), 14, 15, 14)
        view(name + "-typed", typing, [line], 14, 15, caret[0] - 6)
        rows, caret, _ = wrap_layout(note_width_document([line]), 14, 15, 4)
        r = view(name, typing + s.to_minimum + shifted(8, 128), [line], 14, 15, caret[0] - 1, w=6, h=4)
        check(fails, name + "-rows", len(rows) == 57 and caret == (56, 0) and r.peek("NoteRows") == 57,
              f"{len(rows)} rows, caret {caret}")


def resize_scroll_checks(syms, fails):
    def point(x, y):
        return [(5, f"debug write memory {syms['PtrX']} {x}; debug write memory {syms['PtrY']} {y}; "
                    f"debug write memory {syms['EvLastX']} {x}; debug write memory {syms['EvLastY']} {y}")]

    def press(x, y):
        return point(x, y) + [(5, "key_down 6 0x02"), (5, "key_up 6 0x02")]

    new = press(92, 3) + press(100, 11)
    # Call the real HeapStat at an idle loop boundary, using test scratch.
    scratch = syms['CmdBuf']
    probe = bytes([0xCD]) + syms['HeapStat'].to_bytes(2, 'little')
    probe += bytes([0xC3]) + syms['MainLoop'].to_bytes(2, 'little')
    heapstat = [(5, "; ".join(f"debug write memory {scratch+i} {v}" for i, v in enumerate(probe))
                 + f"; set ::heapbp [debug set_bp {syms['MainLoop']} {{}} "
                   f"{{debug remove_bp $::heapbp; reg PC {scratch}}}]"), (10, "")]
    # Real mouse motion while CTRL supplies the held left button.
    drag = [(10, "plug joyporta mouse"), (10, "exec xdotool mousemove 300 200")]
    drag += point(23 * 8 + 2, 14 * 8 + 2)
    drag += [(5, "key_down 6 0x02"), (5, "mouse_move 32 16"),
             (10, "key_up 6 0x02"), (10, "")]
    cases = [("resize-grow", drag, 18, 10)]
    minimum = point(25 * 8 + 2, 15 * 8 + 2) + [(5, "key_down 6 0x02")]
    minimum += point(0, 8) + [(5, "key_up 6 0x02"), (10, "")]
    cases.append(("resize-minimum", drag + minimum, 6, 4))
    maximum = point(25 * 8 + 2, 15 * 8 + 2) + [(5, "key_down 6 0x02")]
    maximum += point(255, 191) + [(5, "key_up 6 0x02"), (10, "")]
    cases.append(("resize-screen-edge", drag + maximum, 24, 17))
    edge_minimum = point(255, 183) + [(5, "key_down 6 0x02")]
    edge_minimum += point(0, 8) + [(5, "key_up 6 0x02"), (10, "")]
    cases.append(("resize-from-edge", drag + maximum + edge_minimum, 6, 4))
    refuse = [(5, f"set ::failbp [debug set_bp {syms['HeapAlloc']} {{}} "
                   f"{{debug remove_bp $::failbp; reg PC {syms['HpaNone']}}}]")]
    cases.append(("resize-no-room", refuse + drag, 16, 9))
    for name, steps, w, h in cases:
        timing = [(1, f"debug set_bp {syms['FrameWatch']} {{}} {{set ::framestart [machine_info time]}}; "
                   f"debug set_bp {syms['MainLoop']} {{}} {{if {{[info exists ::framestart]}} {{note \"frame us [expr {{round(([machine_info time] - $::framestart) * 1000000)}}]\"}}}}")]
        r = Run(syms, timing + new + steps + heapstat, name)
        import re
        maximum_us = max(map(int, re.findall(r"frame us (\d+)", r.log)))
        win = note_win(8, 6, [b""] * 16, 0, 0)
        lines = [(i + 1, 1, b" " * 14, False) for i in range(h - 2)] + [(1, 1, b" ", True)]
        want = compose(expected_nt(), [(8, 6, w, h, win[4], lines)])
        blocks = heap_walk(r, syms['HeapBase'], r.peek('HeapEnd', 2))
        used = [b for b in blocks if b[2]]
        free = [b[1] for b in blocks if not b[2]]
        check(fails, name, r.peek('WinW') == w and r.peek('WinH') == h
              and r.peek('LastHit') == 8 and r.nt() == want
              and sorted(b[1] for b in used) == sorted([w * h, syms['NOTESTSZ'], syms['UNDOSZ']])
              and all(b[3] == 0x10 for b in used) and r.peek('Dropped', 2) == 0
              and r.peek('HpTotal', 2) == sum(free) and r.peek('HpBiggest', 2) == max(free),
              f"size {r.peek('WinW')}x{r.peek('WinH')}, heap {[b[1] for b in used]}, "
              f"HeapStat={r.peek('HpTotal', 2)}/{r.peek('HpBiggest', 2)}, "
              f"crc32 {zlib.crc32(r.nt()):08x}/{zlib.crc32(want):08x}, Dropped={r.peek('Dropped', 2)}, max frame {maximum_us} us")

    r = Run(syms, new + drag + minimum + press(8 * 8 + 2, 6 * 8 + 2) + heapstat,
            "resize-close")
    blocks = heap_walk(r, syms['HeapBase'], r.peek('HeapEnd', 2))
    check(fails, "resize-close", r.peek('WndCount') == 0 and r.nt() == expected_nt()
          and blocks == [(syms['HeapBase'], r.peek('HeapEnd', 2) - syms['HeapBase'] - 4, 0, 0)]
          and r.peek('HpTotal', 2) == blocks[0][1] and r.peek('HpBiggest', 2) == blocks[0][1],
          f"heap {blocks}, crc32 {zlib.crc32(r.nt()):08x}")

    # The caret at the right edge is the unwrapped display's horizontal
    # scroll (lf-1219): WRAP off for it, as the note-width subjects have it.
    # Below: the caret on the last line, in view at 16x9 (top 9) and at
    # 18x10 (clamped to 8), is followed into the two rows of 6x4 (lf-1555).
    for name, cx, cy, top, shown in [("resize-caret-right", 13, 0, 0, 0),
                                      ("resize-caret-below", 0, 15, 9, 14)]:
        caret = [(5, f"debug write memory {syms['NoteCX']} {cx}; "
                     f"debug write memory {syms['NoteCY']} {cy}; "
                     f"debug write memory {syms['NoteTop']} {top}"
                     + (f"; debug write memory {syms['SetWrap']} 0" if cx else ""))]
        r = Run(syms, new + caret + drag + minimum + heapstat, name)
        lines = [(-1, shown, b"", False)]
        lines.append((1, 4, b" ", True) if cy == 0 else (cy - shown + 1, 1, b" ", True))
        want = compose(expected_nt(), [(8, 6, 6, 4, b"NOTEPAD", lines)])
        check(fails, name, r.nt() == want and r.peek('NoteCX') == cx and r.peek('NoteCY') == cy
              and r.peek('NoteTop') == shown
              and r.bytes('NoteBuf', 256) == (b" " * 14 + b"\0\0") * 16
              and r.peek('HpTotal', 2) == r.peek('HeapEnd', 2) - syms['HeapBase'] - 24 - syms['NOTESTSZ'] - 16
                 - syms['UNDOSZ'] - 4,
              f"caret ({r.peek('NoteCX')}, {r.peek('NoteCY')}), top {r.peek('NoteTop')}/{shown}, "
              f"crc32 {zlib.crc32(r.nt()):08x}/{zlib.crc32(want):08x}")

    clock = press(180, 3) + press(188, 11)
    move = point(19 * 8 + 2, 3 * 8 + 2) + [(5, "key_down 6 0x02")]
    move += [(5, f"debug write memory {syms['PtrY']} {20 * 8 + 2}"),
             (5, "key_up 6 0x02")]
    shrink = point(25 * 8 + 2, 22 * 8 + 2) + [(5, "key_down 6 0x02")]
    shrink += point(0, 8) + [(5, "key_up 6 0x02")]
    for name, resize, y, w, h in [("resize-bottom-start", [], 20, 8, 3),
                                 ("resize-bottom-minimum", shrink, 19, 6, 4),
                                 ("resize-bottom-no-room", refuse + shrink, 20, 8, 3)]:
        r = Run(syms, clock + move + resize + heapstat, name)
        win = clock_win(18, y, r.peek('ClkH'), r.peek('ClkM'))
        want = compose(expected_nt(), [(18, y, w, h, win[4], win[5])])
        check(fails, name, (r.peek('WinX'), r.peek('WinY'), r.peek('WinW'), r.peek('WinH'))
              == (18, y, w, h) and r.nt() == want,
              f"position {r.peek('WinX')},{r.peek('WinY')}, size {r.peek('WinW')}x{r.peek('WinH')}, "
              f"crc32 {zlib.crc32(r.nt()):08x}/{zlib.crc32(want):08x}")

    rows = [f"{i:02d}".encode() for i in range(16)]
    # The document is poked, not typed: the wrap table laid out for the
    # empty one is told (NoteLayOK), as an edit through NoteKey would.
    seed = [(5, "; ".join(f"debug write memory {syms['NoteBuf'] + i * 16 + j} {v}"
                         for i, row in enumerate(rows) for j, v in enumerate(row))
                + f"; debug write memory {syms['NoteLayOK']} 0")]
    down = press(23 * 8 + 2, 13 * 8 + 2)
    page = press(23 * 8 + 2, 10 * 8 + 2)
    up = press(23 * 8 + 2, 7 * 8 + 2)
    tile = press(180, 3) + press(188, 35)
    grow = point(23 * 8 + 2, 14 * 8 + 2) + [(5, "key_down 6 0x02")]
    grow += point(255, 183) + [(5, "key_up 6 0x02"), (10, "")]
    for name, steps, x, y, w, h, top in [
            ("scroll-grow", grow, 8, 6, 24, 17, 1),
            ("scroll-tile", tile, 0, 1, 32, 22, 0),
            ("scroll-grow-tile", grow + tile, 0, 1, 32, 22, 0)]:
        r = Run(syms, new + seed + down * 9 + steps + [(10, "")], name)
        lines = [(i + 1, 1, row.ljust(14), False) for i, row in enumerate(rows[top:])]
        lines += [(-1, top, b"", False)]
        if top == 0:
            lines += [(1, 1, b"0", True)]
        want = compose(expected_nt(), [(x, y, w, h, b"NOTEPAD", lines)])
        check(fails, name, r.peek('NoteTop') == top and r.peek('NoteCY') == 0
              and (r.peek('WinW'), r.peek('WinH')) == (w, h) and r.nt() == want,
              f"top {r.peek('NoteTop')}, caret {r.peek('NoteCY')}, "
              f"crc32 {zlib.crc32(r.nt()):08x}/{zlib.crc32(want):08x}")

    # GRAPH+X or GRAPH+W read in the frame of the grip's release (lf-1535):
    # WinRedraw composed whichever window was live by then, so the clock
    # was recomposed and the grown notepad's fresh buffer blitted as it
    # came from the heap. The notepad is composed at 24x17 behind the
    # clock now, or, closed, leaves the clock alone and the heap with its
    # buffer only, and the closed slot is never composed. The clock opens
    # clear of the notepad's grip.
    clock = press(180, 3) + press(188, 11)
    grip = point(23 * 8 + 2, 14 * 8 + 2) + [(5, "key_down 6 0x02")] + point(255, 183)
    zero = [(1, f"debug set_bp {syms['WinDraw']} {{}} {{note \"compose [debug read memory {syms['WndCur']}]\"}}")]
    lines = [(i + 1, 1, b" " * 22, False) for i in range(15)] + [(-1, 0, b"", False), (1, 1, b" ", True)]
    grown = (8, 6, 24, 17, b"NOTEPAD", lines)
    for name, bit, want_z in [("resize-key-next", 0x20, (1, 0)), ("resize-key-close", 0x10, (1,))]:
        release = [(5, f"note released; key_up 6 0x02; key_down 6 0x04; key_down 5 {bit:#04x}"),
                   (3, f"key_up 5 {bit:#04x}; key_up 6 0x04"), (10, "")]
        r = Run(syms, new + clock + zero + grip + release + heapstat, name)
        z = tuple(r.ram[syms["WndZ"] - WORK:syms["WndZ"] - WORK + r.peek('WndCount')])
        rec = syms["WndTab"] + 15 - WORK
        clk = clock_win(r.ram[rec], r.ram[rec + 1], r.peek('ClkH'), r.peek('ClkM'))
        want = compose(expected_nt(), [grown, clk] if len(want_z) > 1 else [clk])
        blocks = heap_walk(r, syms['HeapBase'], r.peek('HeapEnd', 2))
        sizes = sorted(b[1] for b in blocks if b[2])
        import re
        composed = sorted(set(map(int, re.findall(r"compose (\d+)", r.log.split("released")[-1]))))
        want_composed = [0] if len(want_z) > 1 else []
        want_sizes = sorted([CLK_W * CLK_H] + ([24 * 17, syms['NOTESTSZ'], syms['UNDOSZ']] if len(want_z) > 1 else []))
        check(fails, name, z == want_z and r.peek('WndCur') in want_z and r.peek('Resizing') == 0
              and r.nt() == want and sizes == want_sizes and composed == want_composed and r.peek('Dropped', 2) == 0,
              f"z {z}/{want_z}, composed {composed}/{want_composed}, live {r.peek('WndCur')}, Resizing {r.peek('Resizing')}, heap {sizes}/{want_sizes}, "
              f"crc32 {zlib.crc32(r.nt()):08x}/{zlib.crc32(want):08x}, Dropped={r.peek('Dropped', 2)}")

    # The same grow to 24x17 with WRAP off (lf-1574): NoteFitEnd runs in
    # that frame, the heaviest of the grow, and dropped one at 50 and 60 Hz
    # (18.9 ms against 14.8 ms before it). Two lines from top 9 scan the
    # blank chunks below the rows in view: one at 24x17, three at 22x15,
    # where 60 Hz dropped one as well. Dropped counts the whole route.
    timing = [(1, f"debug set_bp {syms['FrameWatch']} {{}} {{set ::framestart [machine_info time]}}; "
               f"debug set_bp {syms['MainLoop']} {{}} {{if {{[info exists ::framestart]}} {{note \"frame us [expr {{round(([machine_info time] - $::framestart) * 1000000)}}]\"}}}}")]
    off = [(5, f"debug write memory {syms['SetWrap']} 0")]
    zero = [(1, "note \"grip starts\"")]
    two = rows[:2]
    seed_two = [(5, "; ".join(f"debug write memory {syms['NoteBuf'] + i * 16 + j} {v}"
                             for i, row in enumerate(two) for j, v in enumerate(row)))]
    grow_22 = point(23 * 8 + 2, 14 * 8 + 2) + [(5, "key_down 6 0x02")]
    grow_22 += point(29 * 8 + 2, 20 * 8 + 2) + [(5, "key_up 6 0x02"), (10, "")]
    for name, steps, to, w, h, doc, top in [
            ("grow-off-empty", [], grow, 24, 17, [], 0),
            ("grow-off-two", seed_two, grow, 24, 17, two, 0),
            ("grow-off-two-scrolled", seed_two + down * 9, grow, 24, 17, two, 0),
            ("grow-off-22-scrolled", seed_two + down * 9, grow_22, 22, 15, two, 0),
            ("grow-off-scrolled", seed + down * 9, grow, 24, 17, rows, 1)]:
        r = Run(syms, timing + off + new + steps + zero + to + [(10, "")], name)
        import re
        grip_us = max(map(int, re.findall(r"frame us (\d+)", r.log.split("grip starts")[-1])))
        lines = [(i + 1, 1, row.ljust(14), False) for i, row in enumerate(doc[top:])]
        lines += [(-1, top, b"", False)]
        if top == 0:
            lines += [(1, 1, (doc[0] if doc else b" ")[:1], True)]
        want = compose(expected_nt(), [(8, 6, w, h, b"NOTEPAD", lines)])
        check(fails, name, r.peek('NoteTop') == top and r.peek('NoteCY') == 0 and r.peek('SetWrap') == 0
              and (r.peek('WinW'), r.peek('WinH')) == (w, h) and r.nt() == want
              and r.peek('Dropped', 2) == 0,
              f"top {r.peek('NoteTop')}/{top}, caret {r.peek('NoteCY')}, size {r.peek('WinW')}x{r.peek('WinH')}, "
              f"crc32 {zlib.crc32(r.nt()):08x}/{zlib.crc32(want):08x}, Dropped={r.peek('Dropped', 2)}, "
              f"max frame {grip_us} us")

    key = [(3, "key_down 6 0x01; key_down 8 0x40"),
           (3, "key_up 8 0x40; key_up 6 0x01")]
    for name, steps, top, cy in [("scroll-down", down, 1, 0),
                                  ("scroll-up", down + up, 0, 0),
                                  ("scroll-clamp", down * 12, 9, 0),
                                  ("scroll-page", page, 7, 0),
                                  ("scroll-page-up", page * 2, 0, 0),
                                  ("scroll-key", key * 7, 1, 7)]:
        r = Run(syms, new + seed + steps + [(10, "")], name)
        want = compose(expected_nt(), [note_win(8, 6, rows, 0, cy, top)])
        check(fails, name, r.peek('NoteTop') == top and r.peek('NoteCY') == cy and r.nt() == want,
              f"top {r.peek('NoteTop')}, caret {r.peek('NoteCY')}, "
              f"crc32 {zlib.crc32(r.nt()):08x}/{zlib.crc32(want):08x}")


def saveas_checks(syms, fails):
    def tap(row, mask, mod=0):
        return [(3, f"key_down 6 {mod}; key_down {row} {mask}"),
                (3, f"key_up {row} {mask}; key_up 6 {mod}")]
    # Keyboard table starts A at matrix index 22.
    def text(value):
        return sum((tap((ord(c)-65+22)//8, 1 << ((ord(c)-65+22)%8)) for c in value), [])
    enter, esc = tap(7, 128), tap(7, 4)
    new = tap(4, 8, 4)
    saveas = tap(5, 8, 4)
    save = tap(5, 1, 4)
    opened = tap(4, 16, 4)
    base = new + text("HI")
    named = saveas + text("LETTER") + enter
    def press(x,y):
        return [(5, f"debug write memory {syms['PtrX']} {x}; debug write memory {syms['PtrY']} {y}; "
                    f"debug write memory {syms['EvLastX']} {x}; debug write memory {syms['EvLastY']} {y}")] + tap(6,2)
    menu_as = press(88,3) + press(96,35)
    document = b"HI".ljust(14) + b"\0\0" + (b" "*14+b"\0\0")*15
    def stored(r):
        if EXT:
            return read_disk_image(DISK).get("LETTER")
        directory = r.bytes("RamDir", 64)
        for slot in range(4):
            entry = directory[slot*16:(slot+1)*16]
            if entry[:13].split(b"\0")[0] == b"LETTER" and entry[15]:
                assert int.from_bytes(entry[13:15], "little") == 256
                return r.bytes("RamHeap", 1024)[slot*256:(slot+1)*256]
    for name, steps, expected in [
        ("saveas-disk" if EXT else "saveas-ram", named, document),
        ("saveas-first-save", save + text("LETTER") + enter, document),
        ("saveas-menu", menu_as + text("LETTER") + enter, document),
        ("saveas-save-again", named + text("X") + save, b"HIX".ljust(14)+document[14:]),
        ("saveas-esc", saveas + text("LETTER") + esc, None),
        ("saveas-name", saveas + text("LE") + tap(1, 1, 1) + text("TTER") + enter, document),
        ("saveas-edit", saveas + text("LETER") + tap(8,16)*2 + text("T") + tap(8,128)*2 + text("X") + tap(7,32) + enter, document),
        ("saveas-exists-cancel", named + text("X") + named + enter, document),
        ("saveas-exists-overwrite", named + text("X") + named + tap(8,64,1) + enter,
         b"HIX".ljust(14)+document[14:]),
        ("saveas-reopen", named + text("X") + opened + (tap(8,64,1)*2 if EXT else []) + enter, document),
    ]:
        r = Run(syms, base + steps + [(10, "")], name, files={"OTHER": b"unchanged", "ZKEEP": bytes(range(256))})
        got = stored(r)
        check(fails, name, got == expected and r.bytes("NoteName",13).split(b"\0")[0]
              == (b"NOTE" if expected is None else b"LETTER")
              and (not EXT or {k:v for k,v in read_disk_image(DISK).items() if k != "LETTER"}
                   == {"OTHER": b"unchanged", "ZKEEP": bytes(range(256))})
              and (name != "saveas-reopen" or r.bytes("NoteBuf",256) == document)
              and (expected is None or r.nt()[6*32+9:6*32+15] == bytes(c|128 for c in b"LETTER")),
              f"file crc32 {zlib.crc32(got or b''):08x}, name {r.bytes('NoteName',13)!r}, screen crc32 {zlib.crc32(r.nt()):08x}")

    for name, steps, expected in [
        ("saveas-limit", text("ABCDEFGHIJKLM"), b"ABCDEFGH" if EXT else b"ABCDEFGHIJKL"),
        ("saveas-dot", text("ABCDEFGH") + tap(2,8) + text("TXTQ"), b"ABCDEFGH.TXT"),
        ("saveas-invalid-field", text("LE") + tap(1,1,1), b"LE"),
    ]:
        r = Run(syms, base + saveas + steps + [(10, "")], name)
        check(fails, name, r.bytes("DgTextBuf",13).split(b"\0")[0] == expected
              and r.peek("DgOpenFlag") == 1 and r.peek("NoteSaved") == 0,
              f"field {r.bytes('DgTextBuf',13)!r}")
    r = Run(syms, base + named + text("X") + named + [(10, "")], "saveas-exists")
    check(fails, "saveas-exists", r.peek("DgMode") == 5 and r.peek("DgFocus") == 0
          and stored(r) == document, "CANCEL initially selected; original 256 bytes intact")
    r = Run(syms, base + named + saveas + text("OTHER") + esc + [(10, "")], "saveas-esc-named")
    check(fails, "saveas-esc-named", r.bytes("NoteName",7) == b"LETTER\0"
          and stored(r) == document, "prior filename and content unchanged")

    r = Run(syms, base + saveas + enter + [(10, "")], "saveas-empty")
    check(fails, "saveas-empty", r.peek("DgOpenFlag") == 1 and r.peek("DgLength") == 0
          and r.peek("NoteSaved") == 0, "empty field remains open without writing")
    # The text field has no button row: DGY+3 is blank, not an inverted bar.
    row = r.nt()[11*32+6:11*32+26]
    check(fails, "saveas-field-row", row == b" "*20,
          f"row 11 crc32 {zlib.crc32(row):08x}, expected {zlib.crc32(b' '*20):08x}")
    # Plain arrows move the caret in the field; the key pointer rests.
    r = Run(syms, base + saveas + text("AB") + tap(8,16) + [(10, "")], "saveas-field-pointer")
    check(fails, "saveas-field-pointer", r.peek("DgCursor") == 1 and r.ptr() == (120, 90)
          and r.peek("HeldX") == 0, f"caret {r.peek('DgCursor')}, pointer {r.ptr()}")
    # Button dialogues keep the convention: plain arrows drive the key
    # pointer, only SHIFT+arrows (saveas-exists-overwrite) move the focus.
    r = Run(syms, base + named + text("X") + named + tap(8,64) + [(10, "")], "saveas-button-arrows")
    check(fails, "saveas-button-arrows", r.peek("DgMode") == 5 and r.peek("DgFocus") == 0
          and r.peek("DgOpenFlag") == 1 and r.ptr()[0] == 120 and r.ptr()[1] > 90,
          f"focus {r.peek('DgFocus')}, pointer {r.ptr()}")
    # SAVE AS failure must not commit the new name or clear dirty state.
    scratch = syms["RamHeap"] + 768
    fault = [(5, f"debug write_block memory {scratch} [binary format H* 37c9]; "
                 f"debug set_bp {syms['StWrite']} {{}} {{reg PC {scratch}}}")]
    r = Run(syms, base + named + text("X") + fault + saveas + text("OTHER") + enter
            + [(10, "")], "saveas-failure", files={})
    check(fails, "saveas-failure", r.bytes("NoteName",7) == b"LETTER\0"
          and r.peek("NoteModified") == 1 and stored(r) == document
          and r.peek("DgCount") == 1, "failed write preserves prior name, dirty state and prior file")
    r = Run(syms, press(228, 3) + press(204,11) + [(10, "")], "saveas-keys")
    want = compose(expected_nt(), [keys_win(KEYS_X, KEYS_Y)])
    check(fails, "saveas-keys", r.nt() == want,
          f"HELP KEYS crc32 {zlib.crc32(r.nt()):08x}, expected {zlib.crc32(want):08x}")

    steps = base + named + new + text("B") + saveas + text("SECOND") + enter + tap(5,32,4)
    r = Run(syms, steps + [(10, "")], "saveas-front", files={})
    check(fails, "saveas-front", r.peek("WndCount") == 2
          and r.bytes("NoteName",7) == b"LETTER\0" and r.bytes("NoteBuf",256) == document
          and stored(r) == document, "each window retains its own name and all document bytes")

    r = Run(syms, base + named + text("X") + saveas + text("COPY") + enter + [(10, "")],
            "saveas-new-name", files={})
    copy = read_disk_image(DISK).get("COPY") if EXT else r.bytes("RamHeap",512)[256:]
    check(fails, "saveas-new-name", stored(r) == document
          and copy == b"HIX".ljust(14)+document[14:] and r.bytes("NoteName",5) == b"COPY\0"
          and r.nt()[6*32+9:6*32+13] == bytes(c|128 for c in b"COPY"),
          f"original crc32 {zlib.crc32(stored(r) or b''):08x}, copy crc32 {zlib.crc32(copy or b''):08x}")

    r = Run(syms, new + tap(5,16,4) + saveas + save + [(10, "")], "saveas-no-document", files={})
    check(fails, "saveas-no-document", r.peek("WndCount") == 0 and r.peek("DgOpenFlag") == 0
          and r.nt() == expected_nt(), "SAVE and SAVE AS ignore a closed document")


def print_checks(syms, fails):
    def tap(row, mask, mod=0):
        return [(3, f"key_down 6 {mod}; key_down {row} {mask}"),
                (3, f"key_up {row} {mask}; key_up 6 {mod}")]
    def text(value):
        return sum((tap((ord(c)-65+22)//8, 1 << ((ord(c)-65+22)%8)) for c in value), [])
    def press(x, y):
        return [(5, f"debug write memory {syms['PtrX']} {x}; debug write memory {syms['PtrY']} {y}; "
                    f"debug write memory {syms['EvLastX']} {x}; debug write memory {syms['EvLastY']} {y}")] + tap(6, 2)
    enter = tap(7, 128)
    new = tap(4, 8, 4)
    shortcut = tap(4, 128, 4)  # GRAPH+R
    base = new + text("HI") + enter + text("THERE")
    document = note_width_document([b"HI", b"THERE"])
    for name, steps, expected in [
        ("print-note", base + shortcut, b"HI\r\nTHERE\r\n\f"),
        ("print-menu", base + press(88, 3) + press(96, 43), b"HI\r\nTHERE\r\n\f"),
        ("print-long", new + text("ABCDEFGHIJKLMNOPQRST") + enter + enter + text("Z") + shortcut,
         b"ABCDEFGHIJKLMNOPQRST\r\n\r\nZ\r\n\f"),
        ("print-empty", new + shortcut, b"\f"),
        ("print-front", base + new + text("SECOND") + shortcut, b"SECOND\r\n\f"),
        ("print-cmd", base + tap(5, 8, 4) + text("LETTER") + enter
         + tap(3, 8, 4) + text("P") + text("C"), b"HI\r\nTHERE\r\n\f"),
    ]:
        log = os.path.join(OUT, name, "printer.log")
        setup = [(1, f"set printerlogfilename {log}; plug printerport logger")]
        r = Run(syms, setup + steps + [(10, "unplug printerport")], name, files={})
        data = open(log, "rb").read()
        check(fails, name, data == expected and r.peek("DgOpenFlag") == 0,
              f"printer bytes {data!r}, crc32 {zlib.crc32(data):08x}")
        if name in ("print-note", "print-menu"):
            check(fails, name+"-intact", r.bytes("NoteBuf", 256) == document
                  and r.peek("NoteModified") == 1 and r.peek("NoteSaved") == 0,
                  f"document crc32 {zlib.crc32(r.bytes('NoteBuf', 256)):08x}")
        if name == "print-cmd":
            stored = read_disk_image(DISK).get("LETTER") if EXT else r.bytes("RamHeap", 256)
            check(fails, name+"-source", stored == document and r.peek("CmdStatus") == 1
                  and r.peek("CmdBk1") == syms["ST_PRINT"], "source unchanged, target PRN, COPIED")

    for busy in (False, True):
        name = "print-cmd-busy" if busy else "print-cmd-raw"
        log = os.path.join(OUT, name, "printer.log")
        setup = [] if busy else [(1, f"set printerlogfilename {log}; plug printerport logger")]
        # Save via UI first; replace its contents with a short raw stream only
        # for this byte-stream backend test (normal document copy above is UI).
        steps = base + tap(5, 8, 4) + text("LETTER") + enter
        if not busy:
            if EXT:
                # The disk case's document transfer is already covered above.
                continue
            steps += [(1, f"debug write memory {syms['RamDir']+13} 3; "
                          f"debug write memory {syms['RamDir']+14} 0; "
                          f"debug write_block memory {syms['RamHeap']} [binary format H* 414243]")]
        steps += tap(3, 8, 4) + text("P") + text("C")
        r = Run(syms, setup + steps + [(10, "" if busy else "unplug printerport")], name, files={})
        check(fails, name, (r.peek("DgOpenFlag") == 1 and
                           (read_disk_image(DISK).get("LETTER") if EXT else r.bytes("RamHeap",256)) == document)
              if busy else open(log,"rb").read() == b"ABC\f" and r.peek("CmdStatus") == 1,
              "busy preserves source" if busy else "raw stream ABC + FF")

    # Nothing plugged in reads busy for ever: the alert comes after PRINTWAIT
    # interrupts, counted on the ROM's own IrqCnt, not at the first busy poll.
    irq = syms["IrqCnt"]
    wait = syms["PRINTWAIT"]
    timing = [(1, f"debug set_bp {syms['NoteMenuPrint']} {{}} {{set ::printstart [machine_info time]; "
                  f"binary scan [debug read_block memory {irq} 2] su ::printirq}}; "
                  f"debug set_bp {syms['PrintAlert']} {{}} {{binary scan [debug read_block memory {irq} 2] su irq; "
                  f"note \"print_us [expr {{round(([machine_info time]-$::printstart)*1000000)}}] "
                  f"print_irqs [expr {{($irq-$::printirq) & 0xFFFF}}]\"}}")]
    r = Run(syms, base + timing + shortcut + [(10, "")], "print-busy")
    import re
    elapsed = list(map(int, re.findall(r"print_us (\d+)", r.log)))
    irqs = list(map(int, re.findall(r"print_irqs (\d+)", r.log)))
    check(fails, "print-busy", len(irqs) == 1 and wait <= irqs[0] <= wait + 2
          and max(elapsed) < 3500000
          and r.peek("DgOpenFlag") == 1 and r.bytes("NoteBuf",256) == document
          and r.peek("NoteModified") == 1,
          f"alert after {irqs} interrupts ({elapsed} us), PRINTWAIT {wait}, document preserved")
    # A printer that is busy when the job starts and ready within the wait
    # gets the whole job: the logger is plugged one emulated second after
    # PRINT, inside PRINTWAIT. Dropped counts the frames the wait stalled.
    log = os.path.join(OUT, "print-wait", "printer.log")
    plug = [(1, f"set printerlogfilename {log}; "
                f"debug set_bp {syms['NoteMenuPrint']} {{}} {{after time 1 {{plug printerport logger}}}}")]
    r = Run(syms, base + plug + shortcut + [(10, "unplug printerport")], "print-wait", files={})
    data = open(log, "rb").read()
    check(fails, "print-wait", data == b"HI\r\nTHERE\r\n\f" and r.peek("DgOpenFlag") == 0
          and 40 <= r.peek("Dropped", 2) <= wait and r.bytes("NoteBuf",256) == document,
          f"printer bytes {data!r} after a {r.peek('Dropped', 2)} frame wait, no alert")
    # P gives the opposite pane PRN and then its own device back: the
    # selected backend on the left, RAM on the right, never RAM for DISK.
    commander = tap(3, 8, 4)
    tab = tap(7, 8)
    home = syms["ST_DISK"] if EXT else syms["ST_RAM"]
    for name, steps, left, right in [
        ("print-cmd-prn-left", commander + tab + text("P"), 8, 1),
        ("print-cmd-back-left", commander + tab + text("PP"), home, 1),
        ("print-cmd-prn-right", commander + text("P"), home, 8),
        ("print-cmd-back-right", commander + text("PP"), home, 1),
    ]:
        r = Run(syms, steps + [(10, "")], name)
        # The help row says "P PRN" once; a PRN pane header is the second.
        check(fails, name, (r.peek("CmdBk0"), r.peek("CmdBk1")) == (left, right)
              and r.peek("StBackend") == home and r.nt().count(b"PRN") == 1 + (8 in (left, right)),
              f"panes {(r.peek('CmdBk0'), r.peek('CmdBk1'))}, expected {(left, right)}, "
              f"PRN headers {r.nt().count(b'PRN') - 1}")
    # P gives back what the pane showed before, also a device B chose; and
    # P from a PRN pane leaves the other pane alone: one PRN pane at most,
    # its header the active, inverted one beside the help row's plain PRN.
    # One B puts the right pane on BANK, there on every machine, so the
    # device given back is never the RAM a wrong restore would also give.
    chosen = ring_step(syms["ST_RAM"])
    for name, steps in [("print-cmd-b-back", text("BPP")), ("print-cmd-b-prn-b", text("BPB"))]:
        r = Run(syms, commander + steps + [(10, "")], name)
        check(fails, name, chosen != syms["ST_RAM"]
              and (r.peek("CmdBk0"), r.peek("CmdBk1")) == (home, chosen)
              and r.peek("StBackend") == home and r.nt().count(b"PRN") == 1,
              f"panes {(r.peek('CmdBk0'), r.peek('CmdBk1'))}, expected {(home, chosen)}")
    r = Run(syms, commander + tab + text("P") + tab + text("P") + [(10, "")], "print-cmd-one-prn")
    check(fails, "print-cmd-one-prn", (r.peek("CmdBk0"), r.peek("CmdBk1")) == (8, 1)
          and r.peek("CmdActive") == 0 and r.nt().count(b"PRN") == 1
          and r.nt().count(bytes(c | 128 for c in b"PRN")) == 1,
          f"panes {(r.peek('CmdBk0'), r.peek('CmdBk1'))}, inverted PRN headers "
          f"{r.nt().count(bytes(c | 128 for c in b'PRN'))}")
    # ESC ends the wait for a printer that stays busy: held 0.5 s into the
    # job and released at 0.7 s, the alert opens on the release, long
    # before PRINTWAIT, and stays up because the dialog never sees that ESC.
    esc = [(1, f"debug set_bp {syms['NoteMenuPrint']} {{}} {{set ::printstart [machine_info time]; "
               f"binary scan [debug read_block memory {irq} 2] su ::printirq; "
               f"after time 0.5 {{key_down 7 4}}; after time 0.7 {{key_up 7 4}}}}; "
               f"debug set_bp {syms['PrintAlert']} {{}} {{binary scan [debug read_block memory {irq} 2] su irq; "
               f"note \"print_us [expr {{round(([machine_info time]-$::printstart)*1000000)}}] "
               f"print_irqs [expr {{($irq-$::printirq) & 0xFFFF}}]\"}}")]
    r = Run(syms, base + esc + shortcut + [(10, "")], "print-esc")
    elapsed = list(map(int, re.findall(r"print_us (\d+)", r.log)))
    irqs = list(map(int, re.findall(r"print_irqs (\d+)", r.log)))
    check(fails, "print-esc", len(irqs) == 1 and 700000 <= elapsed[0] < 800000 and irqs[0] < wait // 2
          and r.peek("DgOpenFlag") == 1 and r.bytes("NoteBuf",256) == document
          and r.peek("NoteModified") == 1,
          f"alert after {irqs} interrupts ({elapsed} us), PRINTWAIT {wait}, document preserved")
    # Inject a BIOS output failure after readiness, not a storage success stub.
    scratch = syms["CmdBuf"]
    fault = [(1, f"debug write_block memory {scratch} [binary format H* 37c9]; "
                 f"set ::printed 0; debug set_bp 165 {{}} {{incr ::printed; if {{$::printed == 4}} {{reg PC {scratch}}}}}")]
    log = os.path.join(OUT, "print-error", "printer.log")
    r = Run(syms, [(1, f"set printerlogfilename {log}; plug printerport logger")]
            + base + fault + shortcut + [(10, "unplug printerport")], "print-error")
    check(fails, "print-error", r.peek("DgOpenFlag") == 1 and r.bytes("NoteBuf",256) == document
          and r.peek("NoteModified") == 1
          and open(log, "rb").read() == b"HI\r",
          "LPTOUT carry after three bytes opens alert; document preserved")
    # Registry metadata plus actual OPEN and SETTINGS routes remain on storage.
    rom = open(ROM, "rb").read()
    pos = syms["StRegistry"] - ROMBASE
    entries = {}
    while rom[pos] != 255:
        entries[rom[pos]] = rom[pos+1]
        pos += syms["STREGSZ"]
    r = Run(syms, tap(4, 16, 4) + [(10, "")], "print-caps-open")
    check(fails, "print-caps", entries[8] == 1 and r.peek("CmdBrowse") == 1
          and r.peek("CmdBk0") != 8, f"registry {entries}, OPEN backend {r.peek('CmdBk0')}")
    for n in range(3):
        r = Run(syms, tap(3, 16, 4) + tap(7, 8)*2 + enter*n + [(10, "")],
                f"print-caps-settings-{n}")
        check(fails, f"print-caps-settings-{n}", r.peek("StBackend") in (1, 4, 5)
              and r.peek("SetBackend") in (1, 4, 5), f"SETTINGS backend {r.peek('StBackend')}")
    r = Run(syms, press(228, 3) + press(204,11) + [(10, "")], "print-keys")
    want = compose(expected_nt(), [keys_win(KEYS_X, KEYS_Y)])
    check(fails, "print-keys", r.nt() == want,
          f"KEYS crc32 {zlib.crc32(r.nt()):08x}, expected {zlib.crc32(want):08x}")


def desk_win(focus=0, table=None):
    """The DESKTOP window as DskSetDraw composes it: a label and an
    [ON  ]/[OFF ] a row, then [SAVE] and [DONE], the focused one inverted."""
    table = table or DESK_DEFAULT
    lines = [(1 + i, 1, label, False) for i, (label, _) in enumerate(DESK_ICONS)]
    buttons = [b"[ON  ]" if e[0] else b"[OFF ]" for e in table] + [b"[SAVE]", b"[DONE]"]
    lines += [(1 + i, 12, b, i == focus) for i, b in enumerate(buttons)]
    return (10, 5, 19, 10, b"DESKTOP", lines)


def desktop_checks(syms, fails):
    """Desktop shortcuts: six icons under the windows, opened by a press
    and release, moved by a drag in whole cells, chosen in VIEW > DESKTOP
    or GRAPH+D, and kept in the SETTINGS record."""
    print("desktop:")
    backend = 5 if EXT else 1

    def point(x, y):
        return [(5, f"debug write memory {syms['PtrX']} {x}; debug write memory {syms['PtrY']} {y}; "
                    f"debug write memory {syms['EvLastX']} {x}; debug write memory {syms['EvLastY']} {y}")]

    def press(x, y):
        return point(x, y) + [(5, "key_down 6 0x02"), (5, "key_up 6 0x02")]

    def tap(row, mask):
        return [(3, f"key_down {row} {mask}"), (3, f"key_up {row} {mask}")]

    def graph(row, bit):
        return [(5, f"key_down 6 0x04; key_down {row} {bit:#04x}"), (3, f"key_up {row} {bit:#04x}; key_up 6 0x04")]

    def drag(x, y, moves):
        """CTRL held at (x, y), the host pointer moved (openMSX halves it,
        so 16 host pixels are a cell), CTRL released."""
        steps = point(x, y) + [(5, "key_down 6 0x02")]
        steps += [(5, f"mouse_move {dx} {dy}") for dx, dy in moves]
        return steps + [(10, "key_up 6 0x02")]

    def table_of(r):
        return [tuple(r.bytes("DskTab", 18)[i * 3:i * 3 + 3]) for i in range(6)]

    def rec(r, slot):
        base = syms["WndTab"] + slot * syms["WNDRECSZ"]
        return tuple(r.ram[base - WORK:base - WORK + 2])

    mouse = [(10, "plug joyporta mouse"), (10, "exec xdotool mousemove 300 200")]

    # a fresh boot: the six icons on the lattice, their tiles in all three thirds
    r = Run(syms, [(60, "")], "dsk-init")
    rom = open(ROM, "rb").read()
    shapes = rom[syms["DskShapes"] - ROMBASE:syms["DSKSHAPESEND"] - ROMBASE]
    check(fails, "dsk-init", r.nt() == expected_nt() and table_of(r) == DESK_DEFAULT
          and all(r.vram[PGT + t * 0x800 + T_ICON * 8:PGT + t * 0x800 + T_ICON * 8 + len(shapes)] == shapes for t in range(3))
          and r.peek("Dropped", 2) == 0,
          f"crc32 {zlib.crc32(r.nt()):08x}, expected {zlib.crc32(expected_nt()):08x}; table {table_of(r)}; "
          f"{len(shapes)} tile bytes at ${T_ICON * 8:04X} in three thirds; {r.peek('Dropped', 2)} dropped")

    # a press and release on CLOCK's top left tile, cell (1, 6): the clock opens in front
    clock = press(12, 52)
    r = Run(syms, clock + [(10, "")], "dsk-open")
    want = compose(expected_nt(), [clock_win(18, 3, 12, 0)])
    check(fails, "dsk-open", r.peek("WndCount") == 1 and r.peek("WinApp", 2) == syms["AppClock"] and r.nt() == want,
          f"{r.peek('WndCount')} window, front ${r.peek('WinApp', 2):04X}, crc32 {zlib.crc32(r.nt()):08x}, "
          f"expected the clock {zlib.crc32(want):08x}")
    # the same press on its label, cell (2, 8), opens it too
    r = Run(syms, press(20, 68) + [(10, "")], "dsk-open-label")
    check(fails, "dsk-open-label", r.peek("WndCount") == 1 and r.peek("WinApp", 2) == syms["AppClock"] and r.nt() == want,
          f"{r.peek('WndCount')} window, front ${r.peek('WinApp', 2):04X}")
    # pressed and dragged one cell: no clock, the icon moved
    r = Run(syms, mouse + drag(12, 52, [(16, 0)]) + [(10, "")], "dsk-open-drag")
    table = desk_table(clock=(1, 2, 6))
    check(fails, "dsk-open-drag", r.peek("WndCount") == 0 and table_of(r) == table and r.nt() == expected_nt(table),
          f"{r.peek('WndCount')} windows, clock at {table_of(r)[1]}, crc32 {zlib.crc32(r.nt()):08x}, "
          f"expected {zlib.crc32(expected_nt(table)):08x}")

    # dragged five cells right: the new position in RAM and on the screen,
    # the old slot lattice again, and no frame dropped
    r = Run(syms, mouse + drag(12, 52, [(80, 0)]) + [(10, "")], "dsk-drag")
    table = desk_table(clock=(1, 6, 6))
    check(fails, "dsk-drag", table_of(r) == table and r.nt() == expected_nt(table) and r.peek("WndCount") == 0,
          f"clock at {table_of(r)[1]}, expected (1, 6, 6); crc32 {zlib.crc32(r.nt()):08x}, "
          f"expected {zlib.crc32(expected_nt(table)):08x}")
    check(fails, "dsk-drag-frames", r.peek("Dropped", 2) == 0 and r.peek("Frames", 2) > 40,
          f"{r.peek('Frames', 2)} frames, {r.peek('Dropped', 2)} dropped")
    # dragged off the bottom left: clamped so the whole slot stays on the desktop
    r = Run(syms, mouse + drag(12, 52, [(-64, 128), (-64, 128)]) + [(10, "")], "dsk-drag-clamp")
    table = desk_table(clock=(1, 0, 20))
    check(fails, "dsk-drag-clamp", table_of(r) == table and r.nt() == expected_nt(table),
          f"clock at {table_of(r)[1]}, expected (1, 0, 20); crc32 {zlib.crc32(r.nt()):08x}")

    # the ABOUT window dragged over CALENDAR and COMMANDER and back: the
    # icons go back under it strip by strip, and the screen ends as it began
    open_about = press(8, 3) + press(16, 11)
    before = Run(syms, open_about + [(10, "")], "dsk-under-before")
    over = drag(100, 100, [(-64, -16), (-64, -16)])         # its title, cell (12, 12), to (0, 10)
    r = Run(syms, open_about + mouse + over + [(10, "")], "dsk-over")
    want = compose(expected_nt(), [about_win(0, 10)])
    check(fails, "dsk-over", rec(r, 0) == (0, 10) and r.nt() == want,
          f"about at {rec(r, 0)}, crc32 {zlib.crc32(r.nt()):08x}, expected {zlib.crc32(want):08x}")
    back = drag(36, 84, [(64, 16), (64, 16)])
    r = Run(syms, open_about + mouse + over + back + [(10, "")], "dsk-under")
    want = compose(expected_nt(), [about_win(8, 12)])
    check(fails, "dsk-under", rec(r, 0) == (8, 12) and r.nt() == before.nt() and r.nt() == want,
          f"about back at {rec(r, 0)}, crc32 {zlib.crc32(r.nt()):08x}, before the drag {zlib.crc32(before.nt()):08x}")
    check(fails, "dsk-under-frames", r.peek("Dropped", 2) == 0 and before.peek("Dropped", 2) == 0,
          f"{r.peek('Frames', 2)} frames, {r.peek('Dropped', 2)} dropped")

    # VIEW > DESKTOP and GRAPH+D open the same window
    view_desktop = press(180, 3) + press(188, 43)
    for name, steps in (("dsk-panel", view_desktop), ("dsk-panel-key", graph(3, 0x02))):
        r = Run(syms, steps + [(10, "")], name)
        want = compose(expected_nt(), [desk_win()])
        check(fails, name, r.peek("WndCount") == 1 and r.peek("WinApp", 2) == syms["AppDesk"] and r.nt() == want,
              f"{r.peek('WndCount')} window, front ${r.peek('WinApp', 2):04X}, crc32 {zlib.crc32(r.nt()):08x}, "
              f"expected {zlib.crc32(want):08x}")
    # CLOCK off: by a press on its button, cell (22, 7), and by TAB, ENTER
    table = desk_table(clock=(0, 1, 6))
    off_mouse = view_desktop + press(180, 58)
    off_key = graph(3, 0x02) + tap(7, 8) + tap(7, 128)
    for name, steps in (("dsk-toggle-mouse", off_mouse), ("dsk-toggle-key", off_key)):
        r = Run(syms, steps + [(10, "")], name)
        want = compose(expected_nt(table), [desk_win(1, table)])
        check(fails, name, table_of(r) == table and r.nt() == want,
              f"table {table_of(r)}, crc32 {zlib.crc32(r.nt()):08x}, expected {zlib.crc32(want):08x}")
    # SAVE, on row 7: the SETTINGS record on the device carries the table
    saved = off_mouse + press(180, 98)
    record = set_record(1, 0, backend, table=table)
    r = Run(syms, saved + [(10, "")], "dsk-setup")
    stored = read_disk_image(DISK).get("SETTINGS") if EXT else r.bytes("RamHeap", len(record))
    want = compose(expected_nt(table), [desk_win(6, table)])
    check(fails, "dsk-setup", stored == record and r.nt() == want,
          f"SETTINGS {stored.hex() if stored else None}, expected {record.hex()}")
    # A restart in place: the table back to the defaults and the record
    # header cleared, then the real SetLoad, SetApply and a repaint run
    # in place of the next key. The clock stays off, from the file.
    scratch = syms["CmdBuf"]
    code = b"".join(bytes((0xCD, syms[f] & 255, syms[f] >> 8)) for f in ("SetLoad", "SetApply", "WndRepaintAll"))
    code += bytes((0x3E, 1, 0xC9))
    clear = "; ".join(f"debug write memory {syms['SetRec'] + i} 0" for i in range(8))
    reload = (f"debug write_block memory {syms['DskTab']} [binary format H* {desk_bytes().hex()}]; " + clear
              + f"; debug write_block memory {scratch} [binary format H* {code.hex()}]; "
              f"debug set_bp {syms['DskSetKey']} {{}} {{reg PC {scratch}}}")
    r = Run(syms, saved + [(5, reload)] + tap(7, 128) + [(10, "")], "dsk-reload")
    check(fails, "dsk-reload", table_of(r) == table and r.nt() == want and r.bytes("SetRec", SET_SIZE) == record,
          f"table {table_of(r)}, crc32 {zlib.crc32(r.nt()):08x}, expected {zlib.crc32(want):08x}")
    if EXT:
        # a real restart on the disk machine: the saved record, then a version 4 one
        r = Run(syms, [(10, "")], "dsk-boot-saved", files={"SETTINGS": record})
        check(fails, "dsk-boot-saved", table_of(r) == table and r.nt() == expected_nt(table),
              f"table {table_of(r)}, crc32 {zlib.crc32(r.nt()):08x}")
        r = Run(syms, [(10, "")], "dsk-boot-v4", files={"SETTINGS": bytes((0x4D, 4, 1, 0, 5, 1, 1, 1))})
        check(fails, "dsk-boot-v4", table_of(r) == DESK_DEFAULT and r.nt() == expected_nt()
              and r.bytes("SetRec", SET_SIZE) == set_record(1, 0, 5),
              f"table {table_of(r)}, crc32 {zlib.crc32(r.nt()):08x}")
    else:
        # an older SETTINGS file in RAM, eight bytes: the default icons come back
        legacy = bytes((0x4D, 4, 1, 0, 1, 1, 1, 1))
        old = (f"debug write_block memory {syms['RamHeap']} [binary format H* {legacy.hex()}]; "
               f"debug write memory {syms['RamDir'] + syms['RAMOFFSIZE']} 8; " + reload)
        r = Run(syms, saved + [(5, old)] + tap(7, 128) + [(10, "")], "dsk-reload-v4")
        want = compose(expected_nt(), [desk_win(6)])
        check(fails, "dsk-reload-v4", table_of(r) == DESK_DEFAULT and r.nt() == want
              and r.bytes("SetRec", SET_SIZE) == set_record(1, 0, 1),
              f"table {table_of(r)}, crc32 {zlib.crc32(r.nt()):08x}, expected {zlib.crc32(want):08x}")


def clipboard_checks(syms, fails):
    """EDIT: CUT, COPY and PASTE (GRAPH+E, Y, P) through the one clipboard,
    asserted on ClipBuf/ClipLen, all 256 document bytes of the notepad
    pasted into and the composed screen; the new bar and the open EDIT
    menu against the compositor."""
    print("clipboard:")
    _, _, _, _, click, tap, menu = note_width_steps(syms)
    defs = menu_defs(syms)
    nt0 = expected_nt()
    base = [(10, "plug joyporta mouse"), (10, "exec xdotool mousemove 300 200")] + menu(11)
    def typed(text):
        matrix = {c: (r, 1 << i) for r, row in enumerate([
            "01234567", "89-=\\[];", "'`,./?AB", "CDEFGHIJ", "KLMNOPQR", "STUVWXYZ"])
                  for i, c in enumerate(row)}
        matrix[' '] = (8, 1)
        return sum((tap(*matrix[c]) for c in text), [])
    def arrows(mask, n):
        return [(5, 'key_down 6 1')] + tap(8, mask) * n + [(5, 'key_up 6 1')]
    def shortcut(row, mask):
        return [(5, 'key_down 6 4')] + tap(row, mask) + [(5, 'key_up 6 4')]
    cut, copy, paste, new = shortcut(3, 4), shortcut(5, 64), shortcut(4, 32), shortcut(4, 8)
    def edit(y):                        # EDIT's title is cell 16; CUT, COPY, PASTE, UNDO on rows 1-4
        return click(132, 3) + click(140, y)
    enter, select, escape = tap(7, 128), tap(7, 64), tap(7, 4)
    def clip(r):
        return r.bytes("ClipBuf", r.peek("ClipLen"))
    def doc(r):
        return r.bytes("NoteBuf", 256)
    def note_nt(lines, cx, cy, selected=None):
        painted = [(1 + i, 1, line, False) for i, line in enumerate(lines)]
        if selected:
            painted.append(selected)
        painted += [(1 + cy, 1 + cx, (lines[cy][cx:cx + 1] or b" ") if cy < len(lines) else b" ", True),
                    (-2, 16, b"", False)]
        return compose(nt0, [(8, 6, 16, 9, b"NOTEPAD", painted)])

    # The bar with five titles, and EDIT open: the compositor from MenuDefs.
    r = Run(syms, [(10, "")], "clip-bar")
    check(fails, "clip-bar", r.nt() == nt0 and len(defs) == 5
          and [d[0] for d in defs] == [0, 10, 16, 22, 28],
          f"name table crc32 {zlib.crc32(r.nt()):08x}, titles at {[d[0] for d in defs]}")
    r = Run(syms, base[:2] + click(132, 3) + [(10, "")], "clip-menu")
    want = menu_dim_nt(menu_open_nt(defs, nt0, 3), defs, 3, range(4), dim_letters(syms))   # no notepad: all grey (lf-1549)
    check(fails, "clip-menu", r.peek("MenuOpen") == 3 and r.nt() == want
          and defs[2][3] == [b"CUT", b"COPY", b"PASTE", b"UNDO"],
          f"MenuOpen {r.peek('MenuOpen')}, crc32 {zlib.crc32(r.nt()):08x}/{zlib.crc32(want):08x}")

    hello = base + typed("HELLO WORLD") + arrows(16, 11)
    selected = hello + select + arrows(128, 5)
    document = note_width_document([b"HELLO WORLD"])
    r = Run(syms, selected + copy + [(10, "")], "clip-copy", files={})
    check(fails, "clip-copy", clip(r) == b"HELLO" and r.peek("ClipLen") == 5 and doc(r) == document
          and r.bytes("NoteAnchor", 4) == bytes((128, 0, 5, 0)),
          f"clipboard {clip(r)!r}, length {r.peek('ClipLen')}, document crc32 {zlib.crc32(doc(r)):08x}, "
          f"anchor/end {r.bytes('NoteAnchor', 4).hex()}")
    r = Run(syms, selected + cut + [(10, "")], "clip-cut", files={})
    want_doc = note_width_document([b" WORLD"])
    want = note_nt([b" WORLD"], 0, 0)
    check(fails, "clip-cut", clip(r) == b"HELLO" and doc(r) == want_doc and r.nt() == want
          and (r.peek("NoteCX"), r.peek("NoteCY"), r.peek("NoteAnchor", 2) >> 8) == (0, 0, 255),
          f"clipboard {clip(r)!r}, document crc32 {zlib.crc32(doc(r)):08x}/{zlib.crc32(want_doc):08x}, "
          f"screen {zlib.crc32(r.nt()):08x}/{zlib.crc32(want):08x}")
    # Through the menu with the mouse: the same bytes.
    r = Run(syms, selected + edit(11) + [(10, "")], "clip-cut-menu", files={})
    check(fails, "clip-cut-menu", clip(r) == b"HELLO" and doc(r) == want_doc and r.nt() == want
          and r.peek("MenuOpen") == 0, f"clipboard {clip(r)!r}, document crc32 {zlib.crc32(doc(r)):08x}")

    # Copied in one notepad, pasted into a second: its 256 bytes, the
    # first document untouched in its slot, HELLO and the caret on the screen.
    want_doc = note_width_document([b"HELLO"])
    def pasted(name, steps):
        r = Run(syms, steps + [(10, "")], name, files={})
        x, y = r.ram[syms["WndTab"] + 15 - WORK], r.ram[syms["WndTab"] + 16 - WORK]
        row = r.nt()[(y + 1) * COLS + x + 1:(y + 1) * COLS + x + 7]
        first = r.peek16_at(syms["WndTab"] + 10)
        check(fails, name, doc(r) == want_doc and (r.peek("NoteCX"), r.peek("NoteCY")) == (5, 0)
              and r.peek("WndCount") == 2 and r.peek("WndZ") == 1 and row == b"HELLO\xa0"
              and r.ram[first - WORK:first - WORK + 256] == document and clip(r) == b"HELLO"
              and r.peek("DgOpenFlag") == 0,
              f"document crc32 {zlib.crc32(doc(r)):08x}/{zlib.crc32(want_doc):08x}, caret "
              f"{r.peek('NoteCX')},{r.peek('NoteCY')}, row {row!r}, Dropped {r.peek('Dropped', 2)}")
    pasted("clip-paste2", selected + copy + new + paste)
    pasted("clip-paste2-menu", selected + edit(19) + new + edit(27))

    # Across a hard line break: B, the break, C; pasted it comes back as
    # two lines, and cut then pasted the document is as it was.
    lines = base + typed("AB") + enter + typed("CD") + arrows(16, 1) + select + arrows(32, 1)
    r = Run(syms, lines + copy + new + paste + [(10, "")], "clip-lines", files={})
    want_doc = note_width_document([b"B", b"C"])
    check(fails, "clip-lines", clip(r) == b"B\rC" and doc(r) == want_doc
          and (r.peek("NoteCX"), r.peek("NoteCY")) == (1, 1),
          f"clipboard {clip(r)!r}, document crc32 {zlib.crc32(doc(r)):08x}/{zlib.crc32(want_doc):08x}")
    r = Run(syms, lines + cut + [(10, "")], "clip-lines-cut", files={})
    want_doc = note_width_document([b"AD"])
    check(fails, "clip-lines-cut", clip(r) == b"B\rC" and doc(r) == want_doc
          and (r.peek("NoteCX"), r.peek("NoteCY")) == (1, 0),
          f"document crc32 {zlib.crc32(doc(r)):08x}/{zlib.crc32(want_doc):08x}")
    r = Run(syms, lines + cut + paste + [(10, "")], "clip-lines-back", files={})
    want_doc = note_width_document([b"AB", b"CD"])
    check(fails, "clip-lines-back", doc(r) == want_doc and (r.peek("NoteCX"), r.peek("NoteCY")) == (1, 1)
          and r.nt() == note_nt([b"AB", b"CD"], 1, 1),
          f"document crc32 {zlib.crc32(doc(r)):08x}/{zlib.crc32(want_doc):08x}, screen {zlib.crc32(r.nt()):08x}")

    # Pasted over a selection it replaces it, as typing does.
    replace = selected + copy + escape + arrows(128, 6) + select + arrows(16, 5) + paste
    r = Run(syms, replace + [(10, "")], "clip-replace", files={})
    want_doc = note_width_document([b"HELLO HELLO"])
    check(fails, "clip-replace", doc(r) == want_doc and (r.peek("NoteCX"), r.peek("NoteCY")) == (11, 0)
          and r.peek("NoteAnchor", 2) >> 8 == 255 and r.nt() == note_nt([b"HELLO HELLO"], 11, 0),
          f"document crc32 {zlib.crc32(doc(r)):08x}/{zlib.crc32(want_doc):08x}")

    # Nothing to act on: an empty clipboard, no selection. (UNDO acts
    # since lf-1530: the undo subjects.)
    r = Run(syms, hello + paste + cut + [(10, "")], "clip-empty", files={})
    check(fails, "clip-empty", doc(r) == document and r.peek("ClipLen") == 0 and r.peek("DgOpenFlag") == 0
          and r.nt() == note_nt([b"HELLO WORLD"], 0, 0),
          f"document crc32 {zlib.crc32(doc(r)):08x}, ClipLen {r.peek('ClipLen')}")
    r = Run(syms, selected + copy + escape + copy + cut + [(10, "")], "clip-nosel", files={})
    check(fails, "clip-nosel", clip(r) == b"HELLO" and doc(r) == document and r.peek("MenuOpen") == 0
          and r.nt() == note_nt([b"HELLO WORLD"], 5, 0),
          f"clipboard {clip(r)!r}, document crc32 {zlib.crc32(doc(r)):08x}, pick {r.peek('MenuPick')}")

    # Four of HELLO's five fit a 220-cell document: none goes in, the
    # alert opens, and the document and caret are as before, byte for byte.
    full_text = b"H" * 14 + b"I" * 206
    full = selected + copy + new + tap(3, 32) * 14 + tap(3, 64) * 206
    full_doc = note_width_document([full_text])
    r = Run(syms, full + paste + [(10, "")], "clip-full", files={})
    check(fails, "clip-full", r.peek("DgOpenFlag") == 1
          and r.nt()[9 * COLS + 7:9 * COLS + 20] == b"DOCUMENT FULL" and doc(r) == full_doc
          and (r.peek("NoteCX"), r.peek("NoteCY")) == (10, 15) and r.peek("NoteAnchor", 2) >> 8 == 255,
          f"alert {r.peek('DgOpenFlag')}, document crc32 {zlib.crc32(doc(r)):08x}/{zlib.crc32(full_doc):08x}, "
          f"caret {r.peek('NoteCX')},{r.peek('NoteCY')}")
    r = Run(syms, full + paste + enter + typed("J") + [(10, "")], "clip-full-after", files={})
    want_doc = note_width_document([full_text + b"J"])
    check(fails, "clip-full-after", r.peek("DgOpenFlag") == 0 and doc(r) == want_doc
          and r.peek("NoteModified") == 1 and clip(r) == b"HELLO",
          f"document crc32 {zlib.crc32(doc(r)):08x}/{zlib.crc32(want_doc):08x} after OK and a key")

    # A selection bigger than the 224-byte clipboard (lf-1550): 16 hard
    # lines of 14, opened from a file. 15 lines and 14 breaks are 224
    # bytes and go in; one more break is 225 and, like all 239, gets the
    # alert, after whose OK the clipboard, document, selection, modified
    # flag and snapshot are as they were, for COPY and CUT, key and menu.
    rows = [bytes((65 + i,)) * 14 for i in range(16)]
    big_doc = note_width_document(rows)
    files = {"BIG": big_doc}
    seed = [] if EXT else seed_ram_steps(syms, files)
    opened = seed + base + menu(19) + [(15, "")] + enter
    small = select + arrows(128, 5) + copy + escape + arrows(16, 5)
    def big(name, down, right, action, cx, cy):
        r = Run(syms, opened + small + select + arrows(64, down) + arrows(128, right) + action + [(10, "")],
                name, files=files if EXT else None)
        alert = r.peek("DgOpenFlag"), r.nt()[9 * COLS + 7:9 * COLS + 24]
        r2 = Run(syms, opened + small + select + arrows(64, down) + arrows(128, right) + action + enter
                 + [(10, "")], name + "-ok", files=files if EXT else None)
        same = (clip(r2) == b"AAAAA" and doc(r2) == big_doc and r2.peek("DgOpenFlag") == 0
                and r2.bytes("NoteAnchor", 4) == bytes((128, 0, cx, cy)) and r2.peek("NoteModified") == 0
                and r2.peek("NoteUndoSt") == 9)  # the load's snapshot (UNDO_OTHER), not a CUT's
        check(fails, name, alert == (1, b"SELECTION TOO BIG") and same,
              f"alert {alert[0]} {alert[1]!r}; after OK clipboard {clip(r2)[:8]!r} ({r2.peek('ClipLen')}), "
              f"document crc32 {zlib.crc32(doc(r2)):08x}/{zlib.crc32(big_doc):08x}, anchor/end "
              f"{r2.bytes('NoteAnchor', 4).hex()}, modified {r2.peek('NoteModified')}, "
              f"undo {r2.peek('NoteUndoSt')}")
    big("clip-big-copy", 15, 14, copy, 14, 15)
    big("clip-big-cut", 15, 14, cut, 14, 15)
    big("clip-big-copy-menu", 15, 14, edit(19), 14, 15)
    big("clip-big-cut-menu", 15, 14, edit(11), 14, 15)
    big("clip-225", 15, 0, cut, 0, 15)
    r = Run(syms, opened + small + select + arrows(64, 14) + arrows(128, 14) + cut + [(10, "")],
            "clip-224", files=files if EXT else None)
    want_clip = b"\r".join(rows[:15])
    want_doc = note_width_document([b"", rows[15]])
    check(fails, "clip-224", r.peek("ClipLen") == 224 and clip(r) == want_clip and doc(r) == want_doc
          and r.peek("DgOpenFlag") == 0 and r.peek("NoteModified") == 1,
          f"ClipLen {r.peek('ClipLen')}, clipboard crc32 {zlib.crc32(clip(r)):08x}/{zlib.crc32(want_clip):08x}, "
          f"document crc32 {zlib.crc32(doc(r)):08x}/{zlib.crc32(want_doc):08x}, alert {r.peek('DgOpenFlag')}")

    r = Run(syms, base[:2] + click(228, 3) + click(204, 11) + [(10, "")], "clip-keys")
    want = compose(nt0, [keys_win(KEYS_X, KEYS_Y)])
    check(fails, "clip-keys", r.nt() == want,
          f"HELP > KEYS crc32 {zlib.crc32(r.nt()):08x}/{zlib.crc32(want):08x}")


def undo_checks(syms, fails):
    """EDIT > UNDO and GRAPH+U (lf-1530): one level a notepad, the
    snapshot swapped with the live document so a second UNDO is the
    redo. Asserted on all 256 document bytes, the caret, NoteModified,
    the name and the heap blocks; the screen against the compositor."""
    print("undo:")
    _, _, _, _, click, tap, menu = note_width_steps(syms)
    nt0 = expected_nt()
    base = [(10, "plug joyporta mouse"), (10, "exec xdotool mousemove 300 200")] + menu(11)
    def typed(text):
        matrix = {c: (r, 1 << i) for r, row in enumerate([
            "01234567", "89-=\\[];", "'`,./?AB", "CDEFGHIJ", "KLMNOPQR", "STUVWXYZ"])
                  for i, c in enumerate(row)}
        matrix[' '] = (8, 1)
        return sum((tap(*matrix[c]) for c in text), [])
    def arrows(mask, n):
        return [(5, 'key_down 6 1')] + tap(8, mask) * n + [(5, 'key_up 6 1')]
    def shortcut(row, mask):
        return [(5, 'key_down 6 4')] + tap(row, mask) + [(5, 'key_up 6 4')]
    cut, copy, paste, undo = shortcut(3, 4), shortcut(5, 64), shortcut(4, 32), shortcut(5, 4)
    save, close, new = shortcut(5, 1), shortcut(5, 16), shortcut(4, 8)
    undo_menu = click(132, 3) + click(140, 35)          # EDIT, its fourth row
    enter, select, escape = tap(7, 128), tap(7, 64), tap(7, 4)
    def doc(r):
        return r.bytes("NoteBuf", 256)
    def caret(r):
        return r.peek("NoteCX"), r.peek("NoteCY")
    def note_nt(lines, cx, cy, title=b"NOTEPAD"):
        painted = [(1 + i, 1, line, False) for i, line in enumerate(lines)]
        painted += [(1 + cy, 1 + cx, (lines[cy][cx:cx + 1] or b" ") if cy < len(lines) else b" ", True),
                    (-2, 16, b"", False), (-1, 0, b"", False)]      # the bar under any title
        return compose(nt0, [(8, 6, 16, 9, title, painted)])
    def expect(name, r, lines, cx, cy, modified=None, extra=True, detail="", title=b"NOTEPAD"):
        want_doc = note_width_document(lines)
        want = note_nt(lines, cx, cy, title)
        check(fails, name, doc(r) == want_doc and caret(r) == (cx, cy) and r.nt() == want
              and r.peek("NoteAnchor", 2) >> 8 == 255 and r.peek("DgOpenFlag") == 0
              and (modified is None or r.peek("NoteModified") == modified) and extra,
              f"document crc32 {zlib.crc32(doc(r)):08x}/{zlib.crc32(want_doc):08x}, caret {caret(r)}, "
              f"modified {r.peek('NoteModified')}, screen {zlib.crc32(r.nt()):08x}/{zlib.crc32(want):08x}, "
              f"Dropped {r.peek('Dropped', 2)}" + detail)

    # HELLO, a cursor key that does not move (SHIFT+UP on row 0), then
    # WORLD: two groups. UNDO is HELLO with the caret where WORLD began,
    # UNDO again HELLO WORLD.
    typing = base + typed("HELLO") + arrows(32, 1) + typed(" WORLD")
    r = Run(syms, typing + undo + [(10, "")], "undo-type", files={})
    expect("undo-type", r, [b"HELLO"], 5, 0, 1)
    r = Run(syms, typing + undo + undo + [(10, "")], "undo-type-redo", files={})
    expect("undo-type-redo", r, [b"HELLO WORLD"], 11, 0, 1)
    r = Run(syms, typing + undo_menu + [(10, "")], "undo-type-menu", files={})
    expect("undo-type-menu", r, [b"HELLO"], 5, 0, 1, r.peek("MenuOpen") == 0)
    # UNDO of the first group: the empty document, unmodified again.
    r = Run(syms, base + typed("HELLO") + undo + [(10, "")], "undo-first", files={})
    expect("undo-first", r, [], 0, 0, 0)
    # A click ends the group too: X typed after it is undone alone.
    r = Run(syms, base + typed("HELLO") + click(88, 56) + typed("X") + undo + [(10, "")],
            "undo-click", files={})
    expect("undo-click", r, [b"HELLO"], 2, 0, 1)
    # ENTER ends the group it is in: what follows is a group of its own.
    r = Run(syms, base + typed("AB") + enter + typed("CD") + undo + [(10, "")], "undo-enter", files={})
    expect("undo-enter", r, [b"AB", b""], 0, 1, 1)
    # A key that changes nothing starts no group (lf-1557): BS at 0,0
    # keeps the snapshot of HELLO's group, so UNDO is the empty document
    # and the redo HELLO. (DEL deletes forward since lf-1572.)
    noop = base + typed("HELLO") + arrows(16, 5) + tap(7, 32)
    r = Run(syms, noop + undo + [(10, "")], "undo-noop", files={})
    expect("undo-noop", r, [], 0, 0, 0)
    r = Run(syms, noop + undo + undo + [(10, "")], "undo-noop-redo", files={})
    expect("undo-noop-redo", r, [b"HELLO"], 0, 0, 1)
    # ENTER in a full document: sixteen lines of A, the last its own
    # group; LEFT, then an ENTER with no room. UNDO is the last A gone.
    full_doc = base + (typed("A") + enter) * 15 + typed("A") + arrows(16, 1) + enter
    r = Run(syms, full_doc + undo + [(10, "")], "undo-noop-full", files={})
    want_doc = note_width_document([b"A"] * 15 + [b""])
    check(fails, "undo-noop-full", doc(r) == want_doc and caret(r) == (0, 15)
          and r.peek("DgOpenFlag") == 0,
          f"document crc32 {zlib.crc32(doc(r)):08x}/{zlib.crc32(want_doc):08x}, caret {caret(r)}")

    # CUT of a selection, UNDO: the 256 bytes from before the cut.
    selected = base + typed("HELLO WORLD") + arrows(16, 11) + select + arrows(128, 5)
    r = Run(syms, selected + cut + undo + [(10, "")], "undo-cut", files={})
    expect("undo-cut", r, [b"HELLO WORLD"], 5, 0, 1, r.bytes("ClipBuf", 5) == b"HELLO")
    r = Run(syms, selected + cut + undo + undo + [(10, "")], "undo-cut-redo", files={})
    expect("undo-cut-redo", r, [b" WORLD"], 0, 0, 1)
    # DELETE on a selection is a group of its own as well.
    r = Run(syms, selected + tap(8, 8) + typed("J") + undo + [(10, "")], "undo-erase", files={})
    expect("undo-erase", r, [b" WORLD"], 0, 0, 1)

    # PASTE of two lines, B / C, at the B of AB / CD: UNDO is byte for
    # byte the document before it, the caret where it was.
    lines = base + typed("AB") + enter + typed("CD") + arrows(16, 1) + select + arrows(32, 1)
    pasted = lines + copy + escape + paste
    r = Run(syms, pasted + [(10, "")], "undo-paste-before", files={})
    expect("undo-paste-before", r, [b"AB", b"CB", b"CD"], 1, 1, 1)
    r = Run(syms, pasted + undo + [(10, "")], "undo-paste", files={})
    expect("undo-paste", r, [b"AB", b"CD"], 1, 0, 1, r.bytes("ClipBuf", 3) == b"B\rC")

    # SAVE, typing, UNDO: the saved text again, so closing asks nothing.
    saved = base + typed("HI") + save + typed("NOTE") + enter + typed("X")
    r = Run(syms, saved + undo + [(10, "")], "undo-saved-text", files={})
    expect("undo-saved-text", r, [b"HI"], 2, 0, 0,
           r.bytes("NoteName", 5) == b"NOTE\0" and r.peek("NoteSaved") == 1, title=b"NOTE")
    r = Run(syms, saved + undo + close + [(10, "")], "undo-saved", files={})
    check(fails, "undo-saved", r.peek("WndCount") == 0 and r.peek("DgOpenFlag") == 0 and r.nt() == nt0,
          f"windows {r.peek('WndCount')}, dialogue {r.peek('DgOpenFlag')}")
    # The redo is the edit again: modified, and closing asks.
    r = Run(syms, saved + undo + undo + close + [(10, "")], "undo-saved-redo", files={})
    check(fails, "undo-saved-redo", r.peek("WndCount") == 1 and r.peek("DgOpenFlag") == 1
          and r.peek("NoteModified") == 1 and doc(r) == note_width_document([b"HIX"]),
          f"windows {r.peek('WndCount')}, dialogue {r.peek('DgOpenFlag')}, modified {r.peek('NoteModified')}")
    # Typed, then saved: UNDO goes back past the save, to a text that is
    # not the file's, so it is modified.
    r = Run(syms, base + typed("HI") + save + typed("NOTE") + enter + undo + [(10, "")],
            "undo-past-save", files={})
    expect("undo-past-save", r, [], 0, 0, 1, title=b"NOTE")
    # SAVE AS under a new name: the snapshot, compared under the old
    # name, takes the new one after the write (lf-1563). UNDO is HI as
    # an earlier version of TWO, modified, both files as written.
    def stored(r, name):
        if EXT:
            return read_disk_image(DISK).get(name.decode())
        ramdir = r.bytes("RamDir", 64)
        for i in range(4):
            if ramdir[16 * i + 15] and ramdir[16 * i:16 * i + len(name) + 1] == name + b"\0":
                return r.bytes("RamHeap", 1024)[256 * i:256 * i + 256]
    two = base + typed("HI") + save + typed("ONE") + enter + typed("X") + menu(35) + typed("TWO") + enter
    r = Run(syms, two + undo + [(10, "")], "undo-saveas", files={})
    one_file, two_file = stored(r, b"ONE"), stored(r, b"TWO")
    expect("undo-saveas", r, [b"HI"], 2, 0, 1,
           r.bytes("NoteName", 4) == b"TWO\0" and r.peek("NoteSaved") == 1
           and one_file == note_width_document([b"HI"]) and two_file == note_width_document([b"HIX"]),
           f", name {r.bytes('NoteName', 4)!r}, saved {r.peek('NoteSaved')}, "
           f"file ONE crc32 {zlib.crc32(one_file or b''):08x}, file TWO crc32 {zlib.crc32(two_file or b''):08x}",
           title=b"TWO")

    # FILE > OPEN over HI: UNDO is HI again, its name, title and edited
    # flag included; the redo is BETA as it was loaded.
    beta = note_width_document([b"BETA"])
    files = {"ALPHA": note_width_document([b"ALPHA"]), "BETA": beta}
    seed = [] if EXT else seed_ram_steps(syms, files)
    opened = seed + base + typed("HI") + menu(19) + [(15, "")] + arrows(64, 1) + enter
    r = Run(syms, opened + [(10, "")], "undo-open-before", files=files if EXT else None)
    check(fails, "undo-open-before", doc(r) == beta and r.bytes("NoteName", 5) == b"BETA\0"
          and r.peek("NoteModified") == 0, f"document crc32 {zlib.crc32(doc(r)):08x}, name {r.bytes('NoteName', 5)!r}")
    r = Run(syms, opened + undo + [(10, "")], "undo-open", files=files if EXT else None)
    expect("undo-open", r, [b"HI"], 2, 0, 1,
           r.bytes("NoteName", 5) == b"NOTE\0" and r.peek("NoteSaved") == 0,
           f", name {r.bytes('NoteName', 5)!r}")
    r = Run(syms, opened + undo + undo + [(10, "")], "undo-open-redo", files=files if EXT else None)
    want = compose(nt0, [note_win(8, 6, [b"BETA"] + [b""] * 15, 0, 0, title=b"BETA")])
    check(fails, "undo-open-redo", doc(r) == beta and r.bytes("NoteName", 5) == b"BETA\0"
          and r.peek("NoteModified") == 0 and r.peek("NoteSaved") == 1 and caret(r) == (0, 0)
          and r.nt() == want,
          f"document crc32 {zlib.crc32(doc(r)):08x}, name {r.bytes('NoteName', 5)!r}, "
          f"screen {zlib.crc32(r.nt()):08x}/{zlib.crc32(want):08x}")
    # SAVE after the OPEN writes BETA; the snapshot is HI, not that file
    # (lf-1558): UNDO is HI unsaved under its own name, and SAVE again
    # asks for a name instead of writing HI over BETA.
    r = Run(syms, opened + save + undo + [(10, "")], "undo-open-save", files=files if EXT else None)
    expect("undo-open-save", r, [b"HI"], 2, 0, 1,
           r.bytes("NoteName", 5) == b"NOTE\0" and r.peek("NoteSaved") == 0,
           f", name {r.bytes('NoteName', 5)!r}, saved {r.peek('NoteSaved')}")
    r = Run(syms, opened + save + undo + save + [(10, "")], "undo-open-save-ask",
            files=files if EXT else None)
    check(fails, "undo-open-save-ask", r.peek("DgOpenFlag") == 1 and r.peek("NoteSaved") == 0
          and doc(r) == note_width_document([b"HI"]),
          f"dialogue {r.peek('DgOpenFlag')}, saved {r.peek('NoteSaved')}, document crc32 {zlib.crc32(doc(r)):08x}")
    # The same with a file named NOTE, the name HI has untitled: the
    # name alone does not make HI that file (lf-1561), and the second
    # SAVE leaves the file as it was.
    old = note_width_document([b"OLDNOTE"])
    notes = {"NOTE": old}
    seed = [] if EXT else seed_ram_steps(syms, notes)
    on_note = seed + base + typed("HI") + menu(19) + [(15, "")] + enter + save
    r = Run(syms, on_note + undo + [(10, "")], "undo-open-note", files=notes if EXT else None)
    expect("undo-open-note", r, [b"HI"], 2, 0, 1,
           r.bytes("NoteName", 5) == b"NOTE\0" and r.peek("NoteSaved") == 0,
           f", name {r.bytes('NoteName', 5)!r}, saved {r.peek('NoteSaved')}")
    r = Run(syms, on_note + undo + save + [(10, "")], "undo-open-note-ask", files=notes if EXT else None)
    kept = read_disk_image(DISK).get("NOTE") if EXT else r.bytes("RamHeap", 256)
    check(fails, "undo-open-note-ask", r.peek("DgOpenFlag") == 1 and r.peek("NoteSaved") == 0
          and doc(r) == note_width_document([b"HI"]) and kept == old,
          f"dialogue {r.peek('DgOpenFlag')}, saved {r.peek('NoteSaved')}, "
          f"file NOTE crc32 {zlib.crc32(kept or b''):08x}/{zlib.crc32(old):08x}")
    # FILE > DELETE of that NOTE leaves OLDNOTE without a file, so the
    # SAVE AS FOO after it is its first write: HI, the snapshot the
    # OPEN took, is still not FOO (lf-1566). UNDO is HI unsaved, and
    # SAVE asks for a name instead of writing HI over FOO.
    def file_foo(r):
        if EXT:
            return read_disk_image(DISK).get("FOO")
        ramdir = r.bytes("RamDir", 64)
        for i in range(4):
            if ramdir[16 * i + 15] and ramdir[16 * i:16 * i + 4] == b"FOO\0":
                return r.bytes("RamHeap", 1024)[256 * i:256 * i + 256]
    deleted = seed + base + typed("HI") + menu(19) + [(15, "")] + enter + menu(51) + tap(7, 8) + enter
    foo = deleted + save + typed("FOO") + enter
    r = Run(syms, foo + [(10, "")], "undo-delete-before", files=notes if EXT else None)
    check(fails, "undo-delete-before", doc(r) == old and r.bytes("NoteName", 4) == b"FOO\0"
          and r.peek("NoteSaved") == 1 and file_foo(r) == old,
          f"name {r.bytes('NoteName', 4)!r}, saved {r.peek('NoteSaved')}, "
          f"file FOO crc32 {zlib.crc32(file_foo(r) or b''):08x}/{zlib.crc32(old):08x}")
    r = Run(syms, foo + undo + [(10, "")], "undo-delete-note", files=notes if EXT else None)
    expect("undo-delete-note", r, [b"HI"], 2, 0, 1,
           r.bytes("NoteName", 5) == b"NOTE\0" and r.peek("NoteSaved") == 0,
           f", name {r.bytes('NoteName', 5)!r}, saved {r.peek('NoteSaved')}")
    r = Run(syms, foo + undo + save + [(10, "")], "undo-delete-note-ask", files=notes if EXT else None)
    kept = file_foo(r)
    check(fails, "undo-delete-note-ask", r.peek("DgOpenFlag") == 1 and r.peek("NoteSaved") == 0
          and doc(r) == note_width_document([b"HI"]) and kept == old,
          f"dialogue {r.peek('DgOpenFlag')}, saved {r.peek('NoteSaved')}, "
          f"file FOO crc32 {zlib.crc32(kept or b''):08x}/{zlib.crc32(old):08x}")
    # UNDO of the OPEN of NOTE, SAVE AS FOO: the snapshot is now the
    # saved file NOTE, still the other document (lf-1569). UNDO is
    # OLDNOTE as the file NOTE, and SAVE writes it there, not over FOO.
    swapped = seed + base + typed("HI") + menu(19) + [(15, "")] + enter + undo + save + typed("FOO") + enter + undo
    r = Run(syms, swapped + [(10, "")], "undo-open-swap", files=notes if EXT else None)
    check(fails, "undo-open-swap", doc(r) == old and r.bytes("NoteName", 5) == b"NOTE\0"
          and r.peek("NoteSaved") == 1 and r.peek("NoteModified") == 0
          and file_foo(r) == note_width_document([b"HI"]),
          f"name {r.bytes('NoteName', 5)!r}, saved {r.peek('NoteSaved')}, modified {r.peek('NoteModified')}, "
          f"file FOO crc32 {zlib.crc32(file_foo(r) or b''):08x}")
    r = Run(syms, swapped + save + [(10, "")], "undo-open-swap-save", files=notes if EXT else None)
    kept = file_foo(r)
    check(fails, "undo-open-swap-save", r.peek("DgOpenFlag") == 0 and r.bytes("NoteName", 5) == b"NOTE\0"
          and kept == note_width_document([b"HI"]),
          f"dialogue {r.peek('DgOpenFlag')}, name {r.bytes('NoteName', 5)!r}, "
          f"file FOO crc32 {zlib.crc32(kept or b''):08x}/{zlib.crc32(note_width_document([b'HI'])):08x}")
    # X typed over that OLDNOTE and saved: NOTE is XOLDNOTE. UNDO is
    # OLDNOTE under the name NOTE, not the file's text: modified, and
    # closing asks (lf-1570). No file changes without a SAVE; the
    # dialogue's SAVE writes OLDNOTE to NOTE.
    xold = note_width_document([b"XOLDNOTE"])
    def file_note(r):
        return stored(r, b"NOTE")
    differs = swapped + typed("X") + save + undo
    r = Run(syms, differs + [(10, "")], "undo-differs", files=notes if EXT else None)
    check(fails, "undo-differs", doc(r) == old and r.bytes("NoteName", 5) == b"NOTE\0"
          and r.peek("NoteSaved") == 1 and r.peek("NoteModified") == 1
          and file_note(r) == xold and file_foo(r) == note_width_document([b"HI"]),
          f"name {r.bytes('NoteName', 5)!r}, saved {r.peek('NoteSaved')}, modified {r.peek('NoteModified')}, "
          f"file NOTE crc32 {zlib.crc32(file_note(r) or b''):08x}/{zlib.crc32(xold):08x}, "
          f"file FOO crc32 {zlib.crc32(file_foo(r) or b''):08x}")
    r = Run(syms, differs + close + [(10, "")], "undo-differs-close", files=notes if EXT else None)
    check(fails, "undo-differs-close", r.peek("WndCount") == 1 and r.peek("DgOpenFlag") == 1
          and doc(r) == old and file_note(r) == xold and file_foo(r) == note_width_document([b"HI"]),
          f"windows {r.peek('WndCount')}, dialogue {r.peek('DgOpenFlag')}, "
          f"file NOTE crc32 {zlib.crc32(file_note(r) or b''):08x}/{zlib.crc32(xold):08x}, "
          f"file FOO crc32 {zlib.crc32(file_foo(r) or b''):08x}")
    r = Run(syms, differs + close + click(60, 106) + [(10, "")], "undo-differs-save",
            files=notes if EXT else None)
    check(fails, "undo-differs-save", r.peek("WndCount") == 0 and r.peek("DgOpenFlag") == 0
          and file_note(r) == old and file_foo(r) == note_width_document([b"HI"]),
          f"windows {r.peek('WndCount')}, dialogue {r.peek('DgOpenFlag')}, "
          f"file NOTE crc32 {zlib.crc32(file_note(r) or b''):08x}/{zlib.crc32(old):08x}")
    r = Run(syms, differs + save + [(10, "")], "undo-differs-saved", files=notes if EXT else None)
    check(fails, "undo-differs-saved", r.peek("DgOpenFlag") == 0 and r.peek("NoteModified") == 0
          and r.peek("NoteSaved") == 1 and file_note(r) == old,
          f"dialogue {r.peek('DgOpenFlag')}, modified {r.peek('NoteModified')}, "
          f"file NOTE crc32 {zlib.crc32(file_note(r) or b''):08x}/{zlib.crc32(old):08x}")
    # OPEN of NOTE over HI, UNDO, SAVE AS NOTE with OVERWRITE: NOTE is
    # HI. The snapshot the load took is OLDNOTE as the file NOTE, which
    # is no longer its text: UNDO is OLDNOTE modified, closing asks, and
    # its SAVE writes OLDNOTE back (lf-1570).
    hi = note_width_document([b"HI"])
    overwrite = arrows(64, 1) + enter
    over = seed + base + typed("HI") + menu(19) + [(15, "")] + enter + undo + save + typed("NOTE") + enter \
        + [(20, "")] + overwrite + undo
    r = Run(syms, over + [(10, "")], "undo-overwrite", files=notes if EXT else None)
    check(fails, "undo-overwrite", doc(r) == old and r.bytes("NoteName", 5) == b"NOTE\0"
          and r.peek("NoteSaved") == 1 and r.peek("NoteModified") == 1 and file_note(r) == hi,
          f"name {r.bytes('NoteName', 5)!r}, saved {r.peek('NoteSaved')}, modified {r.peek('NoteModified')}, "
          f"file NOTE crc32 {zlib.crc32(file_note(r) or b''):08x}/{zlib.crc32(hi):08x}")
    r = Run(syms, over + close + [(10, "")], "undo-overwrite-close", files=notes if EXT else None)
    check(fails, "undo-overwrite-close", r.peek("WndCount") == 1 and r.peek("DgOpenFlag") == 1
          and doc(r) == old and file_note(r) == hi,
          f"windows {r.peek('WndCount')}, dialogue {r.peek('DgOpenFlag')}, "
          f"file NOTE crc32 {zlib.crc32(file_note(r) or b''):08x}/{zlib.crc32(hi):08x}")
    r = Run(syms, over + close + click(60, 106) + [(10, "")], "undo-overwrite-save",
            files=notes if EXT else None)
    check(fails, "undo-overwrite-save", r.peek("WndCount") == 0 and r.peek("DgOpenFlag") == 0
          and file_note(r) == old,
          f"windows {r.peek('WndCount')}, dialogue {r.peek('DgOpenFlag')}, "
          f"file NOTE crc32 {zlib.crc32(file_note(r) or b''):08x}/{zlib.crc32(old):08x}")
    # The same over FOO after the swap: FOO is OLDNOTE, the snapshot HI
    # as FOO is modified. HI written there again is the file: unmodified.
    foo_over = swapped + menu(35) + typed("FOO") + enter + [(20, "")] + overwrite + undo
    r = Run(syms, foo_over + [(10, "")], "undo-overwrite-foo", files=notes if EXT else None)
    check(fails, "undo-overwrite-foo", doc(r) == hi and r.bytes("NoteName", 4) == b"FOO\0"
          and r.peek("NoteSaved") == 1 and r.peek("NoteModified") == 1 and file_foo(r) == old and file_note(r) == old,
          f"name {r.bytes('NoteName', 4)!r}, saved {r.peek('NoteSaved')}, modified {r.peek('NoteModified')}, "
          f"file FOO crc32 {zlib.crc32(file_foo(r) or b''):08x}/{zlib.crc32(old):08x}")
    r = Run(syms, foo_over + save + [(10, "")], "undo-overwrite-foo-saved", files=notes if EXT else None)
    check(fails, "undo-overwrite-foo-saved", r.peek("DgOpenFlag") == 0 and r.peek("NoteModified") == 0
          and file_foo(r) == hi and file_note(r) == old,
          f"dialogue {r.peek('DgOpenFlag')}, modified {r.peek('NoteModified')}, "
          f"file FOO crc32 {zlib.crc32(file_foo(r) or b''):08x}/{zlib.crc32(hi):08x}")

    # Two notepads, a snapshot each: UNDO in the second leaves the first.
    r = Run(syms, base + typed("AB") + new + typed("CD") + undo + [(10, "")], "undo-two", files={})
    first = r.peek16_at(syms["WndTab"] + 10)
    check(fails, "undo-two", doc(r) == note_width_document([]) and r.peek("WndCount") == 2
          and r.ram[first - WORK:first - WORK + 256] == note_width_document([b"AB"]),
          f"document crc32 {zlib.crc32(doc(r)):08x}, windows {r.peek('WndCount')}")

    # The snapshot is a block of the window's own, freed on close.
    r = Run(syms, base + typed("HI") + click(132, 3) + [(10, "")], "undo-heap-block", files={})
    used = [b for b in heap_walk(r, syms["HeapBase"], r.peek("HeapEnd", 2)) if b[2]]
    pointer = r.peek16_at(syms["NoteUndoP"])
    check(fails, "undo-heap-block", sorted(b[1] for b in used) == sorted([16 * 9, syms["NOTESTSZ"], syms["UNDOSZ"]])
          and all(b[3] == 0x10 for b in used) and pointer in [b[0] + 4 for b in used]
          and r.nt()[4 * COLS + 17:4 * COLS + 21] == b"UNDO",
          f"blocks {[(b[1], hex(b[3])) for b in used]}, NoteUndoP {pointer:04x}")

    # A heap with less than UNDOSZ left once the notepad has its buffer
    # and state: the notepad works, UNDO does nothing and is grey.
    heap, free = syms["HeapBase"], 16 * 9 + 4 + syms["NOTESTSZ"] + 4 + 261
    def wr(addr, value):
        return f"debug write memory [expr {{{addr}}}] [expr {{({value}) & 255}}]"
    fill = [(5, f"set ::he [expr {{[debug read memory {syms['HeapEnd']}] + 256 * [debug read memory {syms['HeapEnd'] + 1}]}}]; "
                f"set ::s1 [expr {{$::he - {heap} - 8 - {free}}}]; "
                + "; ".join([wr(heap, "$::s1"), wr(heap + 1, "$::s1 >> 8"), wr(heap + 2, "1"), wr(heap + 3, "1"),
                             wr(f"{heap} + 4 + $::s1", free), wr(f"{heap} + 5 + $::s1", free >> 8),
                             wr(f"{heap} + 6 + $::s1", "0"), wr(f"{heap} + 7 + $::s1", "0")]))]
    full = fill + base + typed("HI")
    r = Run(syms, full + undo + undo_menu + undo + click(132, 3) + [(10, "")], "undo-heap", files={})
    blocks = heap_walk(r, heap, r.peek("HeapEnd", 2))
    dim = r.nt()[4 * COLS + 17:4 * COLS + 21]
    glyphs = all(r.vram[t * 0x800 + 8:t * 0x800 + 40] == b"".join(
        r.vram[t * 0x800 + ord(c) * 8:t * 0x800 + ord(c) * 8 + 8] for c in "UNDO")
        and r.vram[0x2000 + t * 0x800 + 8:0x2000 + t * 0x800 + 40] == b"\xef" * 32 for t in range(3))
    check(fails, "undo-heap", r.peek("WndCount") == 1 and r.peek16_at(syms["NoteUndoP"]) == 0
          and doc(r) == note_width_document([b"HI"]) and caret(r) == (2, 0) and r.peek("MenuOpen") == 3
          and [b[1:] for b in blocks[1:]] == [(16 * 9, 1, 0x10), (syms["NOTESTSZ"], 1, 0x10), (261, 0, 0)]
          and dim == bytes((1, 2, 3, 4)) and glyphs,
          f"windows {r.peek('WndCount')}, NoteUndoP {r.peek16_at(syms['NoteUndoP']):04x}, "
          f"blocks {[b[1:] for b in blocks]}, UNDO cells {dim.hex()}, grey glyphs {glyphs}")
    r = Run(syms, full + undo + typed("J") + [(10, "")], "undo-heap-after", files={})
    expect("undo-heap-after", r, [b"HIJ"], 3, 0, 1)


def edit_dim_checks(syms, fails):
    """EDIT's items grey when they would do nothing (lf-1549): CUT and
    COPY without a selection, PASTE with an empty clipboard, UNDO with
    nothing to swap in, all four over anything but a notepad. Asserted
    on the name table against the compositor with the T_DIM codes from
    the ROM's DimLetters, on the glyphs and colours in VRAM, and, for a
    grey item picked, on the document, clipboard, caret and modified
    flag."""
    print("edit-dim:")
    _, _, _, _, click, tap, menu = note_width_steps(syms)
    defs, codes, nt0 = menu_defs(syms), dim_letters(syms), expected_nt()
    items = defs[2][3]
    base = [(10, "plug joyporta mouse"), (10, "exec xdotool mousemove 300 200")] + menu(11)
    def typed(text):
        matrix = {c: (r, 1 << i) for r, row in enumerate([
            "01234567", "89-=\\[];", "'`,./?AB", "CDEFGHIJ", "KLMNOPQR", "STUVWXYZ"])
                  for i, c in enumerate(row)}
        matrix[' '] = (8, 1)
        return sum((tap(*matrix[c]) for c in text), [])
    def arrows(mask, n):
        return [(5, 'key_down 6 1')] + tap(8, mask) * n + [(5, 'key_up 6 1')]
    def shortcut(row, mask):
        return [(5, 'key_down 6 4')] + tap(row, mask) + [(5, 'key_up 6 4')]
    def point(x, y):
        return [(5, f"debug write memory {syms['PtrX']} {x}; debug write memory {syms['PtrY']} {y}; "
                    f"debug write memory {syms['EvLastX']} {x}; debug write memory {syms['EvLastY']} {y}")]
    copy, clock, saveas = shortcut(5, 64), shortcut(4, 1), shortcut(5, 1)
    edit = click(132, 3)                                # EDIT's title is cell 16
    def pick(y):                                        # CUT, COPY, PASTE, UNDO on rows 1-4
        return edit + click(140, y)
    enter, select, escape = tap(7, 128), tap(7, 64), tap(7, 4)
    def doc(r):
        return r.bytes("NoteBuf", 256)
    def clip(r):
        return r.bytes("ClipBuf", r.peek("ClipLen"))
    def caret(r):
        return r.peek("NoteCX"), r.peek("NoteCY")
    def note_nt(lines, cx, cy, selected=None, title=b"NOTEPAD"):
        painted = [(1 + i, 1, line, False) for i, line in enumerate(lines)]
        if selected:
            painted.append(selected)                    # no caret while a selection shows
        else:
            painted.append((1 + cy, 1 + cx, (lines[cy][cx:cx + 1] or b" ") if cy < len(lines) else b" ", True))
        painted += [(-2, 16, b"", False), (-1, 0, b"", False)]
        return compose(nt0, [(8, 6, 16, 9, title, painted)])
    def dimmed(nt, dim):
        return menu_dim_nt(menu_open_nt(defs, nt, 3), defs, 3, dim, codes)
    def grey(i):
        return bytes(codes.get(c, c) for c in items[i])
    def drop(r):                                        # the four items as painted
        return [r.nt()[(1 + i) * COLS + 17:(1 + i) * COLS + 17 + len(items[i])] for i in range(4)]
    def screen(name, steps, want, dim, detail=""):
        r = Run(syms, steps + edit + [(10, "")], name, files={})
        want = dimmed(want, dim)
        check(fails, name, r.peek("MenuOpen") == 3 and r.nt() == want,
              f"MenuOpen {r.peek('MenuOpen')}, items {[d.hex() for d in drop(r)]}, "
              f"screen {zlib.crc32(r.nt()):08x}/{zlib.crc32(want):08x}{detail}")
        return r

    # The grey glyphs: eleven letters, U N D O first at $01-$04 as they
    # were, the seven the other items add after them; each the BIOS
    # glyph of its letter in the lattice's grey, in all three thirds.
    letters = bytes(codes)
    r = Run(syms, [(10, "")], "dim-glyphs")
    glyphs = all(r.vram[t * 0x800 + code * 8:t * 0x800 + code * 8 + 8]
                 == r.vram[t * 0x800 + c * 8:t * 0x800 + c * 8 + 8]
                 and r.vram[0x2000 + t * 0x800 + code * 8:0x2000 + t * 0x800 + code * 8 + 8] == b"\xef" * 8
                 for c, code in codes.items() for t in range(3))
    check(fails, "dim-glyphs", letters == b"UNDOCTPYASE" and set(letters) == set(b"".join(items))
          and codes[ord("U")] == 1 and syms["T_DIM"] == 1 and glyphs,
          f"DimLetters {letters!r} at ${syms['T_DIM']:02X}-${syms['T_DIM'] + len(letters) - 1:02X}, glyphs {glyphs}")

    # A new notepad: nothing selected, nothing on the clipboard, no
    # snapshot taken: all four grey, though the snapshot block is there.
    r = screen("dim-new", base, note_nt([], 0, 0), range(4))
    check(fails, "dim-new-block", r.peek16_at(syms["NoteUndoP"]) != 0 and r.peek("NoteUndoSt") == 0,
          f"NoteUndoP {r.peek16_at(syms['NoteUndoP']):04x}, NoteUndoSt {r.peek('NoteUndoSt')}")
    # Typed: UNDO in the font, the rest grey.
    screen("dim-typed", base + typed("HI"), note_nt([b"HI"], 2, 0), range(3))
    # A selection by SHIFT+arrow: CUT and COPY in the font, PASTE grey;
    # after COPY nothing grey; after ESC CUT and COPY grey, PASTE not.
    hello = base + typed("HELLO WORLD") + arrows(16, 11)
    selected = hello + select + arrows(128, 5)
    document = note_width_document([b"HELLO WORLD"])
    with_sel = note_nt([b"HELLO WORLD"], 5, 0, selected=(1, 1, b"HELLO", True))
    screen("dim-select", selected, with_sel, [2])
    screen("dim-copied", selected + copy, with_sel, [])
    screen("dim-escape", selected + copy + escape, note_nt([b"HELLO WORLD"], 5, 0), [0, 1])
    # A selection by the mouse: the drop's rows, and a selection there.
    drag = (point(72, 56) + [(5, "set ::throttle on"), (5, "exec xdotool mousedown 1"), (5, "mouse_move 80 0"),
                             (5, "exec xdotool mouseup 1"), (10, "set ::throttle off")])
    r = Run(syms, hello + drag + edit + [(10, "")], "dim-drag", files={})
    check(fails, "dim-drag", r.peek("MenuOpen") == 3 and drop(r) == [items[0], items[1], grey(2), items[3]]
          and r.peek("NoteAnchor", 2) >> 8 != 255,
          f"items {[d.hex() for d in drop(r)]}, anchor/end {r.bytes('NoteAnchor', 4).hex()}")

    # Over the clock, the commander or no window at all (clip-menu):
    # all four grey, as none has a notepad to act on.
    r = Run(syms, base[:2] + clock + edit + [(10, "")], "dim-clock", files={})
    rec = syms["WndTab"] - WORK
    clk = clock_win(r.ram[rec], r.ram[rec + 1], r.peek("ClkH"), r.peek("ClkM"))
    want = dimmed(compose(nt0, [clk]), range(4))
    check(fails, "dim-clock", r.peek("MenuOpen") == 3 and r.peek("WinApp", 2) == syms["AppClock"] and r.nt() == want,
          f"MenuOpen {r.peek('MenuOpen')}, items {[d.hex() for d in drop(r)]}, "
          f"screen {zlib.crc32(r.nt()):08x}/{zlib.crc32(want):08x}")
    r = Run(syms, base[:2] + click(180, 3) + click(188, 51) + edit + [(10, "")], "dim-commander", files={})
    check(fails, "dim-commander", r.peek("MenuOpen") == 3 and r.peek("WinApp", 2) == syms["AppCommander"]
          and drop(r) == [grey(i) for i in range(4)],
          f"MenuOpen {r.peek('MenuOpen')}, front ${r.peek('WinApp', 2):04X}, items {[d.hex() for d in drop(r)]}")

    # A grey item picked changes nothing. CUT and COPY on a document
    # saved as LETTER with HELLO on the clipboard and no selection: the
    # 256 bytes, the clipboard, the caret and the modified flag (0) as
    # they were, the menu gone and the screen as composed. PASTE and
    # UNDO on a new notepad: blank, unmodified, an empty clipboard.
    saved = selected + copy + escape + saveas + typed("LETTER") + enter + [(10, "")]
    screen("dim-saved", saved, note_nt([b"HELLO WORLD"], 5, 0, title=b"LETTER"), [0, 1])
    for name, y in (("dim-pick-cut", 11), ("dim-pick-copy", 19)):
        r = Run(syms, saved + pick(y) + [(10, "")], name, files={})
        want = note_nt([b"HELLO WORLD"], 5, 0, title=b"LETTER")
        check(fails, name, doc(r) == document and clip(r) == b"HELLO" and caret(r) == (5, 0)
              and r.peek("NoteModified") == 0 and r.peek("NoteSaved") == 1 and r.peek("MenuOpen") == 0
              and r.peek("MenuPick") == y // 8 - 1 and r.nt() == want,
              f"document crc32 {zlib.crc32(doc(r)):08x}/{zlib.crc32(document):08x}, clipboard {clip(r)!r}, "
              f"caret {caret(r)}, modified {r.peek('NoteModified')}, pick {r.peek('MenuPick')}, "
              f"screen {zlib.crc32(r.nt()):08x}/{zlib.crc32(want):08x}")
    blank = note_width_document([])
    for name, y in (("dim-pick-paste", 27), ("dim-pick-undo", 35)):
        r = Run(syms, base + pick(y) + [(10, "")], name, files={})
        want = note_nt([], 0, 0)
        check(fails, name, doc(r) == blank and r.peek("ClipLen") == 0 and caret(r) == (0, 0)
              and r.peek("NoteModified") == 0 and r.peek("MenuOpen") == 0 and r.peek("MenuPick") == y // 8 - 1
              and r.peek("DgOpenFlag") == 0 and r.nt() == want,
              f"document crc32 {zlib.crc32(doc(r)):08x}/{zlib.crc32(blank):08x}, ClipLen {r.peek('ClipLen')}, "
              f"modified {r.peek('NoteModified')}, pick {r.peek('MenuPick')}, "
              f"screen {zlib.crc32(r.nt()):08x}/{zlib.crc32(want):08x}")


def note_del_checks(syms, fails):
    """DEL deletes forward (lf-1572): the character under the caret goes
    and the caret stays; at a line's end the next line joins it, at the
    document's end nothing changes. A selection goes as with BS, the key
    is one undo group as BS is, and dialogs keep DEL as BS. Each with
    WRAP on (the screen against wrap_win) and off; all 256 bytes, the
    caret and NoteModified asserted."""
    print("note del:")
    _, _, _, _, click, tap, menu = note_width_steps(syms)
    base = [(10, "plug joyporta mouse"), (10, "exec xdotool mousemove 300 200")] + menu(11)
    def typed(text):
        matrix = {c: (r, 1 << i) for r, row in enumerate([
            "01234567", "89-=\\[];", "'`,./?AB", "CDEFGHIJ", "KLMNOPQR", "STUVWXYZ"])
                  for i, c in enumerate(row)}
        matrix[' '] = (8, 1)
        return sum((tap(*matrix[c]) for c in text), [])
    def arrows(mask, n):
        return [(5, 'key_down 6 1')] + tap(8, mask) * n + [(5, 'key_up 6 1')]
    def shortcut(row, mask):
        return [(5, 'key_down 6 4')] + tap(row, mask) + [(5, 'key_up 6 4')]
    left, up = 16, 32
    dele, bs, enter, select = tap(8, 8), tap(7, 32), tap(7, 128), tap(7, 64)
    undo, save = shortcut(5, 4), shortcut(5, 1)
    def expect(name, steps, lines, cx, cy, modified=1, wrap=1):
        off = [] if wrap else [(5, f"debug write memory {syms['SetWrap']} 0")]
        r = Run(syms, off + base + steps + [(10, "")], name, files={})
        want_doc = note_width_document(lines)
        doc = r.bytes("NoteBuf", 256)
        screen = True
        if wrap:
            want = compose(expected_nt(), [wrap_win(want_doc, cx, cy, 0)[0]])
            screen = r.nt() == want
        check(fails, name, doc == want_doc and (r.peek("NoteCX"), r.peek("NoteCY")) == (cx, cy)
              and r.peek("NoteModified") == modified and r.peek("SetWrap") == wrap
              and r.peek("NoteAnchor", 2) >> 8 == 255 and screen,
              f"document crc32 {zlib.crc32(doc):08x}/{zlib.crc32(want_doc):08x}, row 0 {doc[:14]!r}, "
              f"caret ({r.peek('NoteCX')}, {r.peek('NoteCY')}) expected ({cx}, {cy}), "
              f"modified {r.peek('NoteModified')}, screen {'ok' if screen else f'{zlib.crc32(r.nt()):08x}'}")
        return r

    long = "ABCDEFGHIJKLMNOPQR"                       # 18: two chunks, linked
    for wrap, mode in ((1, "on"), (0, "off")):
        # at the line's start, in its middle, across the chunk boundary
        expect(f"del-first-{mode}", typed("HELLO") + arrows(left, 5) + dele, [b"ELLO"], 0, 0, wrap=wrap)
        expect(f"del-mid-{mode}", typed("HELLO") + arrows(left, 3) + dele, [b"HELO"], 2, 0, wrap=wrap)
        expect(f"del-twice-{mode}", typed("HELLO") + arrows(left, 3) + dele + dele, [b"HEO"], 2, 0, wrap=wrap)
        expect(f"del-chunk-{mode}", typed(long) + arrows(left, 5) + dele,
               [long.replace("N", "").encode()], 13, 0, wrap=wrap)
        expect(f"del-chunk-next-{mode}", typed(long) + arrows(left, 4) + dele,
               [long.replace("O", "").encode()], 0, 1, wrap=wrap)
        # the line's end: the next line joins, past an empty line too
        expect(f"del-join-{mode}", typed("AB") + enter + typed("CD") + arrows(up, 1) + dele,
               [b"ABCD"], 2, 0, wrap=wrap)
        expect(f"del-join-empty-{mode}", typed("AB") + enter + enter + typed("CD") + arrows(up, 2)
               + arrows(128, 2) + dele, [b"AB", b"CD"], 2, 0, wrap=wrap)
        # BS on that empty line joins it the same way: the screen too
        expect(f"bs-join-empty-{mode}", typed("AB") + enter + enter + typed("CD") + arrows(up, 1)
               + tap(8, 2) + bs, [b"AB", b"CD"], 2, 0, wrap=wrap)
        # the document's end, after the text or on a blank line after it
        expect(f"del-end-{mode}", typed("HELLO") + dele, [b"HELLO"], 5, 0, wrap=wrap)
        expect(f"del-end-blank-{mode}", typed("AB") + enter + dele, [b"AB", b""], 0, 1, wrap=wrap)
        # a selection goes, as with BS
        expect(f"del-selection-{mode}", typed("HELLO WORLD") + arrows(left, 11) + select
               + arrows(128, 5) + dele, [b" WORLD"], 0, 0, wrap=wrap)
        # BS still deletes backwards
        expect(f"del-bs-{mode}", typed("HELLO") + arrows(left, 3) + bs, [b"HLLO"], 1, 0, wrap=wrap)

    # Undo: DEL after a cursor key is one group, as BS is, two of them
    # too; the redo is the DEL again. DEL at the end changes nothing and
    # starts no group: UNDO is the empty document.
    dels = typed("HELLO") + arrows(left, 5) + dele + dele
    expect("del-undo", dels + undo, [b"HELLO"], 0, 0)
    expect("del-undo-redo", dels + undo + undo, [b"LLO"], 0, 0)
    expect("del-undo-join", typed("AB") + enter + typed("CD") + arrows(up, 1) + dele + undo,
           [b"AB", b"CD"], 2, 0)
    expect("del-undo-noop", typed("HELLO") + dele + undo, [], 0, 0, modified=0)

    # The SAVE dialog's name field keeps DEL as BS.
    r = Run(syms, base + typed("HI") + save + typed("AB") + dele + [(10, "")], "del-dialog", files={})
    check(fails, "del-dialog", r.peek("DgOpenFlag") == 1 and r.bytes("DgTextBuf", 2) == b"A\0",
          f"dialogue {r.peek('DgOpenFlag')}, field {r.bytes('DgTextBuf', 3)!r}")



def frame_checks(syms, fails):
    """The frame budget at 60 Hz (lf-1583): the everyday routes the
    sources of the ticket named, each from boot, assert Dropped = 0 next
    to their result. The suite runs them at 50 and at 60 Hz. Typing and
    ENTER (WRAP on and off), the join, the WRAP-off grip and the
    preamble of sel-scroll are asserted in the wrap, resize and
    selection groups, which no longer zero Dropped. Disk I/O is the known
    exception (README, "Frame budget at 60 Hz"): on the disk fb-open
    asserts that its drops stay within the load and the save; on RAM the
    whole route, the picker included, drops nothing (lf-1590)."""
    print("frames:")
    import re
    s = wrap_steps(syms)
    tap, text, point, drag = s.tap, s.text, s.point, s.drag
    def shortcut(row, mask):
        return [(5, "key_down 6 4")] + tap(row, mask) + [(5, "key_up 6 4")]
    def mark(label):
        d = syms["Dropped"]
        return [(1, f"note \"mark {label} [expr {{[debug read memory {d}] + 256*[debug read memory {d + 1}]}}]\"")]
    def marks(r):
        return {k: int(v) for k, v in re.findall(r"mark (\S+) (\d+)", r.log)}
    def frames(r):
        return max(map(int, re.findall(r"frame us (\d+)", r.log)))
    timing = [(1, f"debug set_bp {syms['FrameWatch']} {{}} {{set ::framestart [machine_info time]}}; "
                  f"debug set_bp {syms['MainLoop']} {{}} {{if {{[info exists ::framestart]}} {{note \"frame us [expr {{round(([machine_info time] - $::framestart) * 1000000)}}]\"}}}}")]
    nxt, clock, new = shortcut(5, 0x20), shortcut(4, 1), shortcut(4, 8)
    grip = lambda x, y: (point(x, y) + [(5, "key_down 6 0x02")] + point(255, 183)
                         + [(5, "key_up 6 0x02"), (10, "")])
    # two notepads grown: the first to 24x17 at (8, 6), the second,
    # cascaded to (10, 7), to 22x16 at the screen's corner
    big = s.init + new + grip(23 * 8 + 2, 14 * 8 + 2)
    two = big + new + [(10, "")] + grip(25 * 8 + 2, 15 * 8 + 2)
    def blank(w, h):
        return [(i + 1, 1, b" " * (w - 2), False) for i in range(h - 3)] + [(-1, 0, b"", False), (1, 1, b" ", True)]
    first, second = (8, 6, 24, 17, b"NOTEPAD", blank(24, 17)), (10, 7, 22, 16, b"NOTEPAD", blank(22, 16))
    for name, steps, z, windows in [
            ("fb-focus-24", two + nxt, (0, 1), [second, first]),
            ("fb-focus-24-back", two + nxt + [(10, "")] + nxt, (1, 0), [first, second])]:
        r = Run(syms, timing + steps + [(10, "")], name, files={})
        want = compose(expected_nt(), windows)
        got_z = tuple(r.ram[syms["WndZ"] - WORK:syms["WndZ"] - WORK + r.peek("WndCount")])
        check(fails, name, got_z == z and r.peek("WndCur") == z[0] and r.nt() == want
              and r.peek("Dropped", 2) == 0,
              f"z {got_z}/{z}, live {r.peek('WndCur')}, screen {zlib.crc32(r.nt()):08x}/{zlib.crc32(want):08x}, "
              f"Dropped={r.peek('Dropped', 2)}, max frame {frames(r)} us")
    # the 24x17 notepad behind the clock and in front of it again: the
    # focus change repaints rows 4 to 22 (lf-1535, point 2)
    r = Run(syms, timing + big + clock + [(10, "")] + nxt + [(10, "")], "fb-focus-clock", files={})
    rec = syms["WndTab"] + syms["WNDRECSZ"] - WORK
    clk = clock_win(r.ram[rec], r.ram[rec + 1], r.peek("ClkH"), r.peek("ClkM"))
    want = compose(expected_nt(), [clk, first])
    check(fails, "fb-focus-clock", r.peek("WndZ") == 0 and r.peek("WndCur") == 0 and r.nt() == want
          and r.peek("Dropped", 2) == 0,
          f"front {r.peek('WndZ')}, live {r.peek('WndCur')}, screen {zlib.crc32(r.nt()):08x}/{zlib.crc32(want):08x}, "
          f"Dropped={r.peek('Dropped', 2)}, max frame {frames(r)} us")
    # the clock opened from the VIEW menu over the 24x17 notepad (lf-1590):
    # the menu's close, the open and the compose in the frame of the press,
    # the flush of the menu's rows and the blits of the clock and of the
    # notepad's title row in the next; 17.4 ms and one frame dropped at 60
    # Hz when the notepad's 17 rows were blitted over a fresh desktop
    r = Run(syms, timing + big + s.click(180, 3) + s.click(188, 11) + [(10, "")], "fb-view-clock", files={})
    clk = clock_win(r.ram[rec], r.ram[rec + 1], r.peek("ClkH"), r.peek("ClkM"))
    want = compose(expected_nt(), [first, clk])
    check(fails, "fb-view-clock", r.peek("WndZ") == 1 and r.peek("WndCur") == 1 and r.peek("MenuOpen") == 0
          and r.nt() == want and r.peek("Dropped", 2) == 0,
          f"front {r.peek('WndZ')}, live {r.peek('WndCur')}, screen {zlib.crc32(r.nt()):08x}/{zlib.crc32(want):08x}, "
          f"Dropped={r.peek('Dropped', 2)}, max frame {frames(r)} us")
    # EDIT opened over the 24x17 notepad (lf-1549): the drop with all
    # four items grey (nothing typed, no selection, an empty clipboard)
    # in the frame of the press, no frame dropped
    defs = menu_defs(syms)
    r = Run(syms, timing + big + s.click(132, 3) + [(10, "")], "fb-edit-menu", files={})
    want = menu_dim_nt(menu_open_nt(defs, compose(expected_nt(), [first]), 3), defs, 3, range(4), dim_letters(syms))
    check(fails, "fb-edit-menu", r.peek("MenuOpen") == 3 and r.nt() == want and r.peek("Dropped", 2) == 0,
          f"MenuOpen {r.peek('MenuOpen')}, screen {zlib.crc32(r.nt()):08x}/{zlib.crc32(want):08x}, "
          f"Dropped={r.peek('Dropped', 2)}, max frame {frames(r)} us")
    # SAVE AS on RAM: GRAPH+S, the name, ENTER (lf-1556). The disk's
    # write is the exception: there Dropped is 0 up to the ENTER and
    # from the frame after the write.
    hi = note_width_document([b"HI"])
    steps = (s.init + new + text("HI") + shortcut(5, 1) + text("LETTER") + mark("enter") + s.enter
             + mark("written") + [(10, "")] + mark("end"))
    r = Run(syms, timing + steps, "fb-save", files={})
    m = marks(r)
    stored = read_disk_image(DISK).get("LETTER") if EXT else next(
        (r.bytes("RamHeap", 1024)[i * 256:(i + 1) * 256] for i in range(4)
         if r.bytes("RamDir", 64)[i * 16:i * 16 + 7] == b"LETTER\0"), None)
    budget = m["end"] == 0 if not EXT else m["enter"] == 0 and m["end"] == m["written"]
    check(fails, "fb-save", stored == hi and r.bytes("NoteName", 7) == b"LETTER\0" and r.peek("NoteModified") == 0
          and budget,
          f"file crc32 {zlib.crc32(stored or b''):08x}/{zlib.crc32(hi):08x}, name {r.bytes('NoteName', 7)!r}, "
          f"Dropped {m}, max frame {frames(r)} us")
    # A join with WRAP on, BS at the start of a line and DEL at the end
    # of the one above (lf-1582): two lines of two chunks become one of
    # three, the caret at (5, 1)
    words = s.words[:19].decode()
    joined = note_width_document([(words * 2).encode()])
    left = [(5, "key_down 6 1")] + tap(8, 16) * 19 + [(5, "key_up 6 1")]
    for name, keys in [("fb-join-bs", left + tap(7, 32)), ("fb-join-del", s.up + s.up + tap(8, 8))]:
        r = Run(syms, timing + s.new + text(words) + s.enter + text(words) + keys + [(10, "")], name, files={})
        want = compose(expected_nt(), [wrap_win(joined, 5, 1, 0)[0]])
        check(fails, name, r.bytes("NoteBuf", 256) == joined and (r.peek("NoteCX"), r.peek("NoteCY")) == (5, 1)
              and r.nt() == want and r.peek("Dropped", 2) == 0,
              f"document crc32 {zlib.crc32(r.bytes('NoteBuf', 256)):08x}/{zlib.crc32(joined):08x}, "
              f"caret ({r.peek('NoteCX')}, {r.peek('NoteCY')}), screen {zlib.crc32(r.nt()):08x}/{zlib.crc32(want):08x}, "
              f"Dropped={r.peek('Dropped', 2)}, max frame {frames(r)} us")
    # FILE > OPEN, SAVE and UNDO (lf-1562). On RAM the whole route drops
    # nothing: the picker's open, the SHIFT+DOWN and the load with ENTER
    # each fit a frame since lf-1590. On the disk the load and the save
    # are the known exception: nothing is dropped before the OPEN, from
    # the frame after the load on, and from the frame after the save on.
    beta = note_width_document([b"BETA"])
    files = {"ALPHA": note_width_document([b"ALPHA"]), "BETA": beta}
    seed = [] if EXT else seed_ram_steps(syms, files)
    picker = s.click(88, 3) + s.click(96, 19) + [(15, "")] + mark("picker") + s.down + [(10, "")] + mark("down")
    steps = (seed + s.init + new + text("HI") + mark("open") + picker + s.enter + mark("loaded") + [(10, "")]
             + mark("save") + shortcut(5, 1) + mark("saved") + [(10, "")] + mark("undo") + shortcut(5, 4)
             + [(10, "")] + mark("end"))
    r = Run(syms, timing + steps, "fb-open", files=files if EXT else None)
    m = marks(r)
    budget = m["end"] == 0 if not EXT else m["open"] == 0 and m["end"] - m["undo"] == 0
    check(fails, "fb-open", budget and r.bytes("NoteBuf", 256) == note_width_document([b"HI"])
          and r.bytes("NoteName", 5) == b"NOTE\0",
          f"Dropped at {m}, document crc32 {zlib.crc32(r.bytes('NoteBuf', 256)):08x}, name {r.bytes('NoteName', 5)!r}, "
          f"max frame {frames(r)} us")
    # SELECT and SHIFT+arrows in the 24x17 notepad (lf-1591): HELLO
    # WORLD, SELECT, five SHIFT+LEFT, two SHIFT+DOWN and two SHIFT+UP.
    # With WRAP on the rows below are the empty lines, so DOWN and UP
    # take the end to (0, 0) and back, over the whole line; with it off
    # DOWN keeps column 6 on the blank rows and UP comes back to WORLD.
    # Only the rows the end moves over are painted: the screen is the
    # compositor's with the selection inverted and no caret, Dropped 0
    # from boot, and the longest frame from SELECT on is reported. With
    # WRAP off the text is typed at the home size, as a typed key in
    # the grown window drops one there as it is (README).
    off = [(5, f"debug write memory {syms['SetWrap']} 0")]
    shifted = lambda mask: [(5, "key_down 6 1")] + tap(8, mask) + [(5, "key_up 6 1")]
    moves = mark("select") + tap(7, 64) + shifted(16) * 5 + shifted(64) * 2 + shifted(32) * 2
    hello = note_width_document([b"HELLO WORLD"])
    wrapped = wrap_win(hello, 0, 0, 0, w=24, h=17, sel=(0, 11))[0]
    plain = (8, 6, 24, 17, b"NOTEPAD", [(1, 1, b"HELLO WORLD", False), (1, 7, b"WORLD", True), (-1, 0, b"", False)])
    for name, steps, window, end in [
            ("fb-select", big + text("HELLO WORLD") + moves, wrapped, (0, 0)),
            ("fb-select-wrap-off", s.init + new + off + text("HELLO WORLD") + grip(23 * 8 + 2, 14 * 8 + 2) + moves,
             plain, (6, 0))]:
        r = Run(syms, timing + steps + [(10, "")], name, files={})
        want = compose(expected_nt(), [window])
        got_end = (r.peek("NoteEnd"), r.peek("NoteEnd", 2) >> 8)
        longest = max(map(int, re.findall(r"frame us (\d+)", r.log.split("mark select")[-1])))
        check(fails, name, r.nt() == want and r.bytes("NoteBuf", 256) == hello and r.bytes("NoteAnchor", 2) == bytes((0x8B, 0))
              and got_end == end and r.peek("Dropped", 2) == 0,
              f"screen {zlib.crc32(r.nt()):08x}/{zlib.crc32(want):08x}, anchor/end {r.bytes('NoteAnchor', 4).hex()}, "
              f"Dropped={r.peek('Dropped', 2)}, longest frame from SELECT {longest} us")
    # Typing in the 24x17 notepad with WRAP on (lf-1596): eight lines of
    # A and ENTER, then A, Dropped 0 from boot. Every compose of the grown
    # window is NwPaint's, which has no headroom at 60 Hz: a typed key's
    # frame grows with the lines (13.0 ms at the first, 15.0 at the
    # thirteenth, where the drops begin on 79843be). lf-1591's first
    # version tested the row range once a row there, 0.4 ms a compose,
    # and the drops began at line 6. The eighth line's frames are 14.3
    # and 14.6 ms here.
    lines = [b"A"] * 9
    typed = note_width_document(lines)
    r = Run(syms, timing + big + (text("A") + s.enter) * 8 + text("A") + [(10, "")], "fb-type-24", files={})
    want = compose(expected_nt(), [wrap_win(typed, 1, 8, 0, w=24, h=17)[0]])
    check(fails, "fb-type-24", r.nt() == want and r.bytes("NoteBuf", 256) == typed and r.peek("Dropped", 2) == 0,
          f"screen {zlib.crc32(r.nt()):08x}/{zlib.crc32(want):08x}, document crc32 {zlib.crc32(r.bytes('NoteBuf', 256)):08x}/"
          f"{zlib.crc32(typed):08x}, Dropped={r.peek('Dropped', 2)}, max frame {frames(r)} us")
    # SHIFT+RIGHT past a line's end and then SHIFT+DOWN or SHIFT+UP while
    # marking, WRAP on (lf-1596, dev3's finding 2 on lf-1591). The caret
    # among the spaces after HELLO WORLD has the line laid out as far as
    # it (NwEditLine), and leaving the line laid it out again; both went
    # through a compose of the whole window, the second after a full
    # relayout with the compose and the blit in its last frame: 16.3 ms,
    # a frame dropped at 60 Hz. Now the line's job runs in the key's
    # frame and the rows the end moved over are painted alone. The text
    # is typed and the caret put at (0, 0) at the home size (typing and
    # a cursor key without marking compose and blit the 24x17 window in
    # their frame and drop at 60 Hz, see fb-type-24 for the limit), then
    # the grip, SELECT and the keys; the screen against the compositor
    # with the selection inverted, the document, anchor and end, Dropped
    # 0 from boot.
    two, three = [b"HELLO WORLD", b"FOO BAR"], [b"HELLO WORLD", b"FOO BAR", b"BAZ"]
    grown = grip(23 * 8 + 2, 14 * 8 + 2)
    down = (s.new + text("HELLO WORLD") + s.enter + text("FOO BAR") + s.up + shifted(16) * 11 + grown
            + mark("select") + tap(7, 64) + shifted(128) * 12 + shifted(64))
    up = (s.new + text("HELLO WORLD") + s.enter + text("FOO BAR") + s.enter + text("BAZ") + grown
          + mark("select") + tap(7, 64) + shifted(128) + shifted(32))
    for name, steps, lines, caret, anchor, sel in [
            ("fb-select-past-end", down, two, (7, 1), bytes((0x80, 0, 7, 1)), (0x00, 0x17)),
            ("fb-select-past-end-up", up, three, (4, 1), bytes((0x83, 2, 4, 1)), (0x14, 0x23))]:
        r = Run(syms, timing + steps + [(10, "")], name, files={})
        doc = note_width_document(lines)
        want = compose(expected_nt(), [wrap_win(doc, caret[0], caret[1], 0, w=24, h=17, sel=sel)[0]])
        longest = max(map(int, re.findall(r"frame us (\d+)", r.log.split("mark select")[-1])))
        check(fails, name, r.nt() == want and r.bytes("NoteBuf", 256) == doc and r.bytes("NoteAnchor", 4) == anchor
              and r.peek("Dropped", 2) == 0,
              f"screen {zlib.crc32(r.nt()):08x}/{zlib.crc32(want):08x}, document crc32 {zlib.crc32(r.bytes('NoteBuf', 256)):08x}/"
              f"{zlib.crc32(doc):08x}, anchor/end {r.bytes('NoteAnchor', 4).hex()}, Dropped={r.peek('Dropped', 2)}, "
              f"longest frame from SELECT {longest} us")
    # The same past the end of the last of eight lines that fill the
    # document, two rows each, the view scrolled by one (lf-1599, the
    # reviewer on lf-1596): SHIFT+RIGHT into the spaces after the
    # line, SHIFT+UP off it, SHIFT+DOWN and SHIFT+UP again. The caret
    # is on the last chunks and at the bottom of the view, so the
    # chunk walks are the longest and the row route's painter steps
    # over thirteen rows: 15.1 ms and a frame dropped at 60 Hz on
    # 12e61ad. The screen against the compositor with the selection
    # inverted, the document, anchor and end, Dropped 0 from boot, the
    # longest frame from SELECT on (13.7 ms at 60 Hz now).
    full = b"ABCDEFGHIJKLMNOPQRSTU VWXYZ"
    steps = (s.new + (text(full.decode()) + s.enter) * 7 + text(full.decode()) + grown + mark("select") + tap(7, 64)
             + shifted(128) + shifted(32) + shifted(64) + shifted(32) + [(10, "")])
    r = Run(syms, timing + steps, "fb-select-past-end-full", files={})
    doc = note_width_document([full] * 8)
    want = compose(expected_nt(), [wrap_win(doc, 5, 14, 1, w=24, h=17, sel=(0xE5, 0xFD))[0]])
    longest = max(map(int, re.findall(r"frame us (\d+)", r.log.split("\nmark select")[-1])))
    check(fails, "fb-select-past-end-full", r.nt() == want and r.bytes("NoteBuf", 256) == doc
          and r.bytes("NoteAnchor", 4) == bytes((0x8D, 15, 5, 14)) and r.peek("NoteTop") == 1 and r.peek("Dropped", 2) == 0,
          f"screen {zlib.crc32(r.nt()):08x}/{zlib.crc32(want):08x}, document crc32 {zlib.crc32(r.bytes('NoteBuf', 256)):08x}/"
          f"{zlib.crc32(doc):08x}, anchor/end {r.bytes('NoteAnchor', 4).hex()}, top {r.peek('NoteTop')}, "
          f"Dropped={r.peek('Dropped', 2)}, longest frame from SELECT {longest} us")
    # A minute's roll with a window open (lf-1601, dev3 on lf-1599):
    # ClkService read WndCount, called WndFlush, which returns A =
    # WndCur, and took that as the slot count, so with the live window
    # in slot 0 it walked 256 slots past WndZ and WndTab: 357 ms with a
    # notepad, 488 with a clock alone, 18 frames dropped at 50 Hz and
    # 22 to 24 at 60. The wait is bridged by setting ClkS to 59 so the
    # next second rolls the minute within 60 frames. The 24x17 notepad
    # alone, a clock alone (GRAPH+K, slot 0) and the clock from the
    # VIEW menu over the notepad with the notepad made the front again
    # (the clock in slot 1, behind, not the live window): Dropped
    # before and after the roll equal and 0 from boot, 12:01 counted,
    # every clock window recomposed with the new minute and the
    # notepad as it was; the longest frame from the roll on in the
    # detail (the loop's frame, where the stall was).
    roll = mark("before") + [(5, f"debug write memory {syms['ClkS']} 59"), (90, "")] + mark("after")
    def clock_at(r, slot):
        at = syms["WndTab"] + slot * syms["WNDRECSZ"] - WORK
        return clock_win(r.ram[at], r.ram[at + 1], r.peek("ClkH"), r.peek("ClkM"))
    for name, steps, windows in [
            ("fb-minute-note", big, lambda r: [first]),
            ("fb-minute-clock", s.init + clock, lambda r: [clock_at(r, 0)]),
            ("fb-minute-both", big + s.click(180, 3) + s.click(188, 11) + [(10, "")] + nxt,
             lambda r: [clock_at(r, 1), first])]:
        r = Run(syms, timing + steps + roll + [(10, "")], name, files={})
        m = marks(r)
        want = compose(expected_nt(), windows(r))
        longest = max(map(int, re.findall(r"frame us (\d+)", r.log.split("\nmark before")[-1])))
        check(fails, name, (r.peek("ClkH"), r.peek("ClkM")) == (12, 1) and m["before"] == 0 and m["after"] == 0
              and r.peek("Dropped", 2) == 0 and r.nt() == want and r.peek("WndCount") == len(windows(r)),
              f"{r.peek('ClkH'):02d}:{r.peek('ClkM'):02d}, Dropped {m}, screen {zlib.crc32(r.nt()):08x}/"
              f"{zlib.crc32(want):08x}, {r.peek('WndCount')} windows, longest frame from the roll {longest} us")
    # The keys at 24x17 with WRAP on that composed and blitted the whole
    # window in their frame (lf-1597, dev3 on lf-1591 and lf-1599), each
    # with Dropped read before the keys and at the end, both 0, the
    # screen against wrap_win, the document, the caret, the top and no
    # selection; the longest frame from the first mark on in the detail.
    # Where the typing is not what is measured the document is typed at
    # the home size and the window grown before the mark, as the
    # fb-select-past-end subjects have it. On 0850c2d at 60 Hz:
    # - fb-caret-24: two SHIFT+UP and eleven SHIFT+LEFT without marking
    #   in the full document of eight lines of 27 (the caret on the last
    #   chunks, the view scrolled by one), 18.6 to 21.5 ms a key, Dropped
    #   13; after three short lines 15.2 to 16.0 ms, Dropped 9;
    # - fb-type-24-16: sixteen lines of A and ENTER, the typed key's
    #   frame 13.1 ms at the first line and 15.6 at the sixteenth,
    #   Dropped 3 to 7 (fb-type-24 stops at eight lines);
    # - fb-type-24-full: the eight lines of 27 typed in the grown
    #   window, two chunks each, the fifteenth character of each line
    #   going on into a new chunk with the whole table laid out again
    #   from the first line over three frames, the last with the compose
    #   and the blit, Dropped 38 to 39;
    # - fb-esc-24: SELECT and three SHIFT+UP in the full document, then
    #   ESC, HOME and X: 19 ms each, three dropped;
    # - fb-sel-letter-24: seven lines of 27 and HELLO WORLD, WORLD
    #   selected, X and Y: 16 to 17 ms, Dropped 1 to 2.
    # Now the caret's rows, the edited line's rows (laid out again by a
    # job over that line alone, the rows after it parked) and the rows
    # the selection covered are painted and blitted alone: 6 to 10 ms a
    # cursor key, 9.4 to 11.6 a typed key, 12.0 to 13.8 an ENTER whose
    # rows below are empty, 7.4 for ESC. At 50 Hz 0850c2d drops nothing
    # in these: the frames are under its 20 ms (fb-type-24-full's
    # longest is 17.5 ms there).
    # A letter, BS or DEL over a selection that crosses a line end
    # (lf-1608, dev3 on lf-1597): HELLO WORLD, FOO BAR and BAZ typed at
    # the home size, the grip, SELECT and two SHIFT+UP (HEL|LO WORLD
    # through BAZ), then X, BS or DEL; and X after SELECT and three
    # SHIFT+UP in the full document (fb-esc-24 without the ESC). On
    # efd6b0b the erase went backwards a NoteBack a character over a
    # line end, 0.5 ms each and NoteTrimTail 2 ms at each join: 21.1 ms
    # at 60 Hz and 22.9 at 50 for the three lines, 37.0 for the full
    # document, Dropped 1 (JP 2 in the full one) at both machines. Now
    # the cells between the bounds go in one NoteDeleteN with the hard
    # ends linked first.
    eight = s.new + (text(full.decode()) + s.enter) * 7 + text(full.decode()) + grown + mark("before")
    seven = s.new + (text(full.decode()) + s.enter) * 7 + text("HELLO WORLD") + grown + mark("before")
    three = s.new + text("HELLO WORLD") + s.enter + text("FOO BAR") + s.enter + text("BAZ") + grown + mark("before")
    for name, steps, lines, caret, top in [
            ("fb-caret-24", eight + shifted(32) * 2 + shifted(16) * 11, [full] * 8, (2, 13), 1),
            ("fb-type-24-16", big + mark("before") + (text("A") + s.enter) * 15 + text("A"), [b"A"] * 16, (1, 15), 1),
            ("fb-type-24-full", big + mark("before") + (text(full.decode()) + s.enter) * 7 + text(full.decode()),
             [full] * 8, (13, 15), 1),
            ("fb-esc-24", eight + tap(7, 64) + shifted(32) * 3 + s.esc + s.home + text("X"),
             [full] * 6 + [b"X" + full, full], (1, 12), 1),
            ("fb-sel-letter-24", seven + tap(7, 64) + shifted(16) * 5 + text("XY"), [full] * 7 + [b"HELLO XY"], (8, 14), 0),
            ("fb-sel-lines-24", three + tap(7, 64) + shifted(32) * 2 + text("X"), [b"HELX"], (4, 0), 0),
            ("fb-sel-lines-24-bs", three + tap(7, 64) + shifted(32) * 2 + tap(7, 32), [b"HEL"], (3, 0), 0),
            ("fb-sel-lines-24-del", three + tap(7, 64) + shifted(32) * 2 + tap(8, 8), [b"HEL"], (3, 0), 0),
            ("fb-sel-lines-24-full", eight + tap(7, 64) + shifted(32) * 3 + text("X"), [full] * 6 + [b"ABCDEX"], (6, 12), 1)]:
        r = Run(syms, timing + steps + [(10, "")] + mark("end"), name, files={})
        m = marks(r)
        doc = note_width_document(lines)
        want = compose(expected_nt(), [wrap_win(doc, caret[0], caret[1], top, w=24, h=17)[0]])
        longest = max(map(int, re.findall(r"frame us (\d+)", r.log.split("\nmark before")[-1])))
        check(fails, name, r.nt() == want and r.bytes("NoteBuf", 256) == doc and (r.peek("NoteCX"), r.peek("NoteCY")) == caret
              and r.peek("NoteTop") == top and r.peek("NoteAnchor", 2) >> 8 == 0xFF and m["before"] == 0 and m["end"] == 0,
              f"screen {zlib.crc32(r.nt()):08x}/{zlib.crc32(want):08x}, document crc32 {zlib.crc32(r.bytes('NoteBuf', 256)):08x}/"
              f"{zlib.crc32(doc):08x}, caret ({r.peek('NoteCX')}, {r.peek('NoteCY')})/{caret}, top {r.peek('NoteTop')}/{top}, "
              f"anchor {r.bytes('NoteAnchor', 4).hex()}, Dropped {m}, longest frame from the mark {longest} us")
    # CUT and PASTE over a selection that crosses line ends (lf-1611, the
    # PO on lf-1608): the three lines and the full document of the
    # subjects above, SELECT and two (three) SHIFT+UP, then GRAPH+E, and
    # GRAPH+P on the caret after it, over the selection after GRAPH+Y,
    # by the EDIT menu, and UNDO after the paste. On fa73d9d's route
    # (NoteRefresh: the whole table laid out again in the frame) at 60
    # Hz the cut was 17.1 ms and the paste 24 to 32 ms, a byte at a time,
    # one or two frames dropped, the paste at 50 Hz as well. Now the cut
    # is the erase of lf-1608 and the span job, the paste one pass
    # (NotePasteBuild, NotePastePut) and the span job over the lines it
    # makes, both composed the split way. Each with Dropped before the
    # keys and at the end both 0, the screen against wrap_win, the
    # document, the caret, the top, no selection and the clipboard.
    cut, copy, paste, undo = shortcut(3, 4), shortcut(5, 0x40), shortcut(4, 0x20), shortcut(5, 4)
    edit = lambda y: s.click(132, 3) + s.click(140, y)
    sel3 = three + tap(7, 64) + shifted(32) * 2
    sel8 = eight + tap(7, 64) + shifted(32) * 3
    lines3 = [b"HELLO WORLD", b"FOO BAR", b"BAZ"]
    clip3, clip8 = b"LO WORLD\rFOO BAR\rBAZ", b"FGHIJKLMNOPQRSTU VWXYZ\rABCDEFGHIJKLMNOPQRSTU VWXYZ"
    wait = [(10, "")]
    for name, steps, lines, caret, top, clip in [
            ("fb-cut-lines-24", sel3 + cut, [b"HEL"], (3, 0), 0, clip3),
            ("fb-paste-lines-24", sel3 + cut + wait + paste, lines3, (3, 2), 0, clip3),
            ("fb-paste-sel-24", sel3 + copy + wait + paste, lines3, (3, 2), 0, clip3),
            ("fb-paste-lines-24-menu", sel3 + edit(11) + wait + edit(27), lines3, (3, 2), 0, clip3),
            ("fb-paste-lines-24-undo", sel3 + cut + wait + paste + wait + undo, [b"HEL"], (3, 0), 0, clip3),
            ("fb-cut-lines-24-full", sel8 + cut, [full] * 6 + [b"ABCDE"], (5, 12), 1, clip8),
            ("fb-paste-lines-24-full", sel8 + cut + wait + paste, [full] * 8, (13, 15), 1, clip8)]:
        r = Run(syms, timing + steps + [(10, "")] + mark("end"), name, files={})
        m = marks(r)
        doc = note_width_document(lines)
        want = compose(expected_nt(), [wrap_win(doc, caret[0], caret[1], top, w=24, h=17)[0]])
        longest = max(map(int, re.findall(r"frame us (\d+)", r.log.split("\nmark before")[-1])))
        got_clip = r.bytes("ClipBuf", r.peek("ClipLen"))
        check(fails, name, r.nt() == want and r.bytes("NoteBuf", 256) == doc and (r.peek("NoteCX"), r.peek("NoteCY")) == caret
              and r.peek("NoteTop") == top and r.peek("NoteAnchor", 2) >> 8 == 0xFF and got_clip == clip
              and m["before"] == 0 and m["end"] == 0,
              f"screen {zlib.crc32(r.nt()):08x}/{zlib.crc32(want):08x}, document crc32 {zlib.crc32(r.bytes('NoteBuf', 256)):08x}/"
              f"{zlib.crc32(doc):08x}, caret ({r.peek('NoteCX')}, {r.peek('NoteCY')})/{caret}, top {r.peek('NoteTop')}/{top}, "
              f"clipboard {got_clip!r}, Dropped {m}, longest frame from the mark {longest} us")
    # The Commander and the picker (lf-1592, dev3 on lf-1590): the
    # routes that recomposed the whole 30x12 window in their frame,
    # each from boot with a 16x9 notepad with HI open first and the
    # picker (FILE > OPEN) or the Commander (VIEW) over it, four files
    # on RAM (on the disk: there, the lookups and the delete are the
    # BDOS's, the known exception, so Dropped is read, not asserted).
    # Dropped before the keys and at the end, the screen against the
    # compositor, the composes (a breakpoint on WinDraw) from the mark
    # on and the longest frame from it. On ab93a19 at 60 Hz:
    # - fb-click-row: a click on BETA's row, then on GAMMA's, 20.3 ms
    #   each (18.2 with the picker alone), one dropped each, and 22.0
    #   at 50 Hz, one dropped: the window recomposed over a fresh
    #   desktop. Now the two rows are painted, as a key's move paints
    #   them, 8.9 ms, no compose.
    # - fb-click-stale: a click on the blank third row where G stands,
    #   saved from the notepad since the page was read (lf-1604's
    #   browse-saved-click): 21.2 ms, one dropped, 22.8 at 50 Hz, one
    #   dropped. Now the page's six rows are painted after the read:
    #   15.0 ms, Dropped 0 at both, at the 60 Hz limit (14.8 never
    #   dropped, 15.2 sometimes): at 50 Hz Dropped 0 is asserted, at 60
    #   one dropped is allowed and the frame reported, the PO's
    #   question.
    # - fb-click-gone: a click on the ghost row, G saved as above, the
    #   page read with G on it (SHIFT+DOWN twice), BETA selected again,
    #   then G deleted from the notepad (FILE > DELETE) and the picker
    #   brought back (lf-1604's browse-gone-click, lf-1613): 20.3 ms,
    #   one dropped, 21.9 at 50 Hz, one dropped. Now the page is read
    #   again and its rows painted, BETA still selected; Dropped 0 is
    #   asserted at both.
    # - fb-move-end: SHIFT+DOWN on the last file and SHIFT+UP on the
    #   first, which move nothing: 17.4 and 16.4 ms, one dropped each
    #   (CmdDone's recompose). Now nothing is painted: 3.6 ms.
    # - fb-tab: TAB in the Commander, 16.4 ms, one dropped. Now the
    #   two headers, the two selections and the help row are painted:
    #   11.9 ms.
    # - fb-cmd-enter: ENTER in the Commander, a notepad already open:
    #   the open of the fresh notepad and the load of ALPHA in one
    #   frame, 16.8 ms, one dropped. Now the load is the next frame's
    #   (CmdLoadService): 10.5 ms, the compose frame.
    # - fb-delete-picker, fb-reload-picker, fb-delete-cmd,
    #   fb-reload-cmd: DELETE (the dialogue, TAB, ENTER) and R in the
    #   picker, D then Y and R in the Commander: 21.1 (22.9 at 50 Hz,
    #   one dropped there too), 16.1, 18.1 and 18.5 ms, one dropped at
    #   60 Hz (R in the picker 0, at the limit). The directories are
    #   read again in the key's frame; the compose is now the next
    #   frame's and the blit the one after (CmdDone, RepaintDue 4):
    #   11.7, 8.9, 9.3 and 9.1 ms.
    files = {name: note_width_document([name.encode()]) for name in ("ALPHA", "BETA", "GAMMA", "DELTA")}
    two = {name: files[name] for name in ("ALPHA", "BETA")}
    names, right = list(files), [] if EXT else list(files)
    hi_note = note_win(8, 6, [b"HI"] + [b""] * 15, 2, 0)
    note = s.new + text("HI")
    picker = s.click(88, 3) + s.click(96, 19) + [(15, "")]
    commander = s.click(180, 3) + s.click(188, 51) + [(15, "")]
    composes = [(1, f"debug set_bp {syms['WinDraw']} {{}} {{note \"compose\"}}")]
    tab, delete, dkey, ykey, rkey = tap(7, 8), tap(8, 8), tap(3, 2), tap(5, 64), tap(4, 128)
    def slot_at(r, slot, window):
        """`window` where the ROM put the window in `slot`."""
        rec = syms["WndTab"] + slot * syms["WNDRECSZ"] - WORK
        return (r.ram[rec], r.ram[rec + 1]) + window[2:]
    def picker_win(names, selection=0, status=b"READY", h=12):
        rows, status_row, help1_row, open_row = cmd_layout(h, browse=True)
        lines = [(1, 1, b"DISK" if EXT else b"RAM", True), (status_row, 1, status, False),
                 (open_row, 1, b"[OPEN] DELETE REMOVE R LIST", False)]
        if help1_row:
            lines.append((help1_row, 1, b"SHIFT+ARROWS ENTER OPEN", False))
        top = cmd_top(selection, rows)
        for i, name in enumerate(names[top:top + rows]):
            lines += [(2 + i, 1, name.encode(), i + top == selection), (2 + i, 22, b"00256", i + top == selection)]
        return (1, 3, 30, h, b"COMMANDER", lines)
    def row_click(row):
        """A click on the picker's row `row`, the picker at (2, 4) behind the notepad."""
        return s.click(40, (4 + 2 + row) * 8 + 2)
    def deleted(r, name):
        """`name` gone from the directory, the other files kept."""
        if EXT:
            return read_disk_image(DISK) == {k: v for k, v in files.items() if k != name}
        return r.bytes("RamDir", 64)[15::16] == bytes(int(k != name) for k in files)
    saved_g = (note + picker + nxt + shortcut(5, 1) + text("G") + s.enter + [(10, "")] + nxt)
    g_gone = nxt + s.click(88, 3) + s.click(96, 51) + tab + s.enter + [(10, "")] + nxt + [(15, "")]
    for name, seeded, steps, windows, state, want_composes in [
            ("fb-click-row", files, note + picker + mark("before") + row_click(1) + [(10, "")] + row_click(2) + [(10, "")],
             lambda r: [hi_note, slot_at(r, 1, picker_win(names, 2))], lambda r: r.peek("CmdSel0") == 2, 0),
            ("fb-click-stale", two, saved_g + mark("before") + row_click(2) + [(10, "")],
             lambda r: [note_win(8, 6, [b"HI"] + [b""] * 15, 2, 0, title=b"G"), slot_at(r, 1, picker_win(["ALPHA", "BETA", "G"], 2))],
             lambda r: r.peek("CmdSel0") == 2, 0),
            ("fb-click-gone", two, saved_g + s.down * 2 + [(10, "")] + s.up + [(10, "")] + g_gone + mark("before")
             + row_click(2) + [(10, "")],
             lambda r: [note_win(8, 6, [b"HI"] + [b""] * 15, 2, 0, title=b"G"), slot_at(r, 1, picker_win(["ALPHA", "BETA"], 1))],
             lambda r: r.peek("CmdSel0") == 1 and not any(r.bytes("RamDir", 64)[i * 16:i * 16 + 2] == b"G\0"
                                                          and r.bytes("RamDir", 64)[i * 16 + 15] for i in range(4))
             if not EXT else "G" not in read_disk_image(DISK), 0),
            ("fb-move-end", files, note + picker + s.down * 3 + [(10, "")] + mark("before") + s.down + [(10, "")]
             + s.up * 3 + [(10, "")] + s.up + [(10, "")],
             lambda r: [hi_note, slot_at(r, 1, picker_win(names, 0))], lambda r: r.peek("CmdSel0") == 0, 0),
            ("fb-tab", files, note + commander + mark("before") + tab + [(10, "")],
             lambda r: [hi_note, slot_at(r, 1, cmdwin(names, right, active=1))], lambda r: r.peek("CmdActive") == 1, 0),
            ("fb-cmd-enter", files, note + commander + mark("before") + s.enter + [(15, "")],
             lambda r: [hi_note, slot_at(r, 1, cmdwin(names, right)),
                        slot_at(r, 2, note_win(0, 0, [b"ALPHA"] + [b""] * 15, 0, 0, title=b"ALPHA"))],
             lambda r: r.peek("WndCount") == 3 and r.bytes("NoteBuf", 256) == files["ALPHA"]
             and r.bytes("NoteName", 6) == b"ALPHA\0" and r.peek("NoteModified") == 0, 1),
            ("fb-delete-picker", files, note + picker + s.down + mark("before") + delete + [(10, "")] + tab + [(10, "")]
             + s.enter + [(15, "")],
             lambda r: [hi_note, slot_at(r, 1, picker_win([n for n in names if n != "BETA"], status=b"DELETED"))],
             lambda r: deleted(r, "BETA") and r.peek("DgOpenFlag") == 0, 1),
            ("fb-reload-picker", files, note + picker + s.down + mark("before") + rkey + [(15, "")],
             lambda r: [hi_note, slot_at(r, 1, picker_win(names))], lambda r: r.peek("CmdSel0") == 0, 1),
            ("fb-delete-cmd", files, note + commander + mark("before") + dkey + [(10, "")] + ykey + [(15, "")],
             lambda r: [hi_note, slot_at(r, 1, cmdwin(names[1:], [] if EXT else names[1:], status=b"DELETED"))],
             lambda r: deleted(r, "ALPHA"), 2),
            ("fb-reload-cmd", files, note + commander + s.down + mark("before") + rkey + [(15, "")],
             lambda r: [hi_note, slot_at(r, 1, cmdwin(names, right))], lambda r: r.peek("CmdSel0") == 0, 1)]:
        seed = [] if EXT else seed_ram_steps(syms, seeded)
        r = Run(syms, timing + composes + seed + steps + mark("end"), name, files=seeded if EXT else None)
        m = marks(r)
        want = compose(expected_nt(), windows(r))
        after = r.log.split("\nmark before")[-1]
        longest = max(map(int, re.findall(r"frame us (\d+)", after)))
        drops = m["end"] - m["before"]
        hz50 = bool(r.bios[0x2B] & 0x80)
        budget = True if EXT else (m["before"] == 0 and (drops == 0 if hz50 or name != "fb-click-stale" else drops <= 1))
        check(fails, name, r.nt() == want and state(r) and after.count("\ncompose") == want_composes and budget,
              f"screen {zlib.crc32(r.nt()):08x}/{zlib.crc32(want):08x}, composes {after.count(chr(10) + 'compose')}/{want_composes}, "
              f"Dropped {m}, longest frame from the mark {longest} us")
    # The Commander and the picker resized (lf-1949), behind them the
    # notepad, the selection on DELTA. The largest window: the title
    # dragged to row 1 and the grip to the screen's corner, 30x22, a
    # page of 16 rows; its resize commit (the pages read again in the
    # release's frame), the compose of all 22 rows the frame after, a
    # SHIFT+UP and a TAB or an [OPEN] click on its last row there. The
    # smallest: the grip from 30x12 to 30x6 (the picker 30x7), two file
    # rows, the page from GAMMA. Dropped 0 asserted at 50 and 60 Hz
    # from the mark, the longest frame reported.
    def grabbed(x, y, tx, ty):
        return (s.point(x, y) + [(5, "key_down 6 0x02")] + s.point(tx, ty)
                + [(5, "key_up 6 0x02"), (15, "")])
    top_row = drag(100, 4 * 8 + 2, 0, -48) + [(15, "")]            # the title from row 4 to row 1
    largest = top_row + grabbed(31 * 8 + 2, 12 * 8 + 2, 255, 183)  # the grip at (31, 12) to the corner
    for name, opened, steps, rows, window, state in [
            ("fb-cmd-largest", commander, s.down * 3 + [(10, "")] + mark("before") + largest + s.up + [(10, "")]
             + tab + [(15, "")], 16,
             lambda r: cmdwin(names, right, active=1, other_top=0, h=22),
             lambda r: (r.peek("CmdSel0"), r.peek("CmdActive")) == (2, 1)),
            ("fb-picker-largest", picker, s.down * 3 + [(10, "")] + mark("before") + largest + s.up + [(10, "")], 16,
             lambda r: picker_win(names, 2, h=22), lambda r: r.peek("CmdSel0") == 2),
            ("fb-cmd-shrink", commander, s.down * 3 + [(10, "")] + mark("before")
             + grabbed(31 * 8 + 2, 15 * 8 + 2, 31 * 8 + 2, 9 * 8 + 2), 2,
             lambda r: cmdwin(names, right, selection=3, h=6), lambda r: r.peek("CmdTop0") == 2),
            ("fb-picker-shrink", picker, s.down * 3 + [(10, "")] + mark("before")
             + grabbed(31 * 8 + 2, 15 * 8 + 2, 31 * 8 + 2, 10 * 8 + 2), 2,
             lambda r: picker_win(names, 3, h=7), lambda r: r.peek("CmdTop0") == 2)]:
        seed = [] if EXT else seed_ram_steps(syms, files)
        r = Run(syms, timing + seed + note + opened + steps + mark("end"), name, files=files if EXT else None)
        m = marks(r)
        want = compose(expected_nt(), [hi_note, slot_at(r, 1, window(r))])
        after = r.log.split("\nmark before")[-1]
        longest = max(map(int, re.findall(r"frame us (\d+)", after)))
        drops = m["end"] - m["before"]
        budget = True if EXT else m["before"] == 0 and drops == 0
        check(fails, name, r.nt() == want and state(r) and r.peek("CmdRowsN") == rows
              and r.peek("WinH") == window(r)[3] and budget,
              f"screen {zlib.crc32(r.nt()):08x}/{zlib.crc32(want):08x}, size {r.peek('WinW')}x{r.peek('WinH')} "
              f"at ({r.peek('WinX')}, {r.peek('WinY')}), rows {r.peek('CmdRowsN')}, Dropped {m}, "
              f"longest frame from the mark {longest} us")
    r = Run(syms, timing + ([] if EXT else seed_ram_steps(syms, files)) + note + picker + s.down * 3 + [(10, "")]
            + largest + mark("before") + s.click(28, 21 * 8 + 2) + [(15, "")] + mark("end"), "fb-picker-largest-open",
            files=files if EXT else None)
    # [OPEN] on the last row of that picker: the load into the notepad,
    # the route of fb-open (picked, closed, loaded in the click's frame).
    # With DELTA, the fourth file, it was 15.1 ms at 30x12 on 18edc69
    # already, at the 60 Hz limit; CmdPicked now tries the selection's
    # own index first (14.8 there, 15.0 at 30x22). As fb-click-stale:
    # Dropped 0 asserted at 50 Hz, at 60 one allowed and the frame told.
    m = marks(r)
    after = r.log.split("\nmark before")[-1]
    longest = max(map(int, re.findall(r"frame us (\d+)", after)))
    hz50 = bool(r.bios[0x2B] & 0x80)
    check(fails, "fb-picker-largest-open", r.peek("WndCount") == 1 and r.bytes("NoteBuf", 256) == files["DELTA"]
          and (EXT or m["before"] == 0 and m["end"] - m["before"] <= (0 if hz50 else 1)),
          f"windows {r.peek('WndCount')}, name {r.bytes('NoteName', 6)!r}, Dropped {m}, longest frame from the mark {longest} us")
    # WINDOW > TILE with the Commander (lf-1964): the notepad with HI,
    # the Commander and a calendar (fb-tile-cmd), then ABOUT as well
    # (fb-tile-four); without the Commander, the notepad, a calendar and
    # ABOUT (fb-tile-plain); VIEW > CASCADE of the four (fb-cascade-four).
    # In one frame that was 63.7 ms with three windows and 66.2-66.4
    # with four on 89b8975, three dropped (four at 60 Hz with four), and
    # CASCADE 50.8 ms, three dropped. Since lf-1965 the pick's frame
    # paints the desktop and the windows follow back to front, a window
    # every four frames (place, compose, blit, the blit's flush): Dropped
    # 0 asserted at 50 and 60 Hz from the mark, the longest frame told.
    # Every frame's screen from the pick on is read at MainLoop: until
    # the desktop it is the screen before, then the desktop with the
    # back k windows' buffers at their new places, k counting 0 up to
    # all of them one at a time, so no window stands at its old place
    # over a moved one; the last is all of them.
    calendar = s.click(180, 3) + s.click(188, 19) + [(15, "")]
    about = s.click(8, 3) + s.click(16, 11) + [(15, "")]
    view = s.click(180, 3)
    tile, cascade = s.click(188, 35), s.click(188, 27)
    capture = [(1, f"debug set_bp {syms['MainLoop']} {{[info exists ::cap]}} "
                   f"{{binary scan [debug read_block VRAM {NT} {COLS * ROWS}] H* h; note \"vram $h\"}}")]
    for name, opened, act, n, cell in [("fb-tile-cmd", note + commander + calendar, tile, 3, (0, 1, 32, 11)),
                                       ("fb-tile-four", note + commander + calendar + about, tile, 4, (0, 1, 32, 11)),
                                       ("fb-tile-plain", note + calendar + about, tile, 3, (16, 1, 16, 11)),
                                       ("fb-cascade-four", note + commander + calendar + about, cascade, 4, (2, 3, 30, 12))]:
        seed = [] if EXT else seed_ram_steps(syms, files)
        r = Run(syms, timing + capture + seed + opened + mark("before") + view + [(1, "set ::cap 1")] + act
                + [(40, "")] + mark("end"), name, files=files if EXT else None)
        m = marks(r)
        after = r.log.split("\nmark before")[-1]
        longest = max(map(int, re.findall(r"frame us (\d+)", after)))
        shown = [bytes.fromhex(h) for h in re.findall(r"\nvram ([0-9a-f]+)", r.log)]
        ks, before = arranged_frames(r, shown, n)
        rec = syms["WndTab"] + syms["WNDRECSZ"] - WORK
        slot1 = tuple(r.ram[rec:rec + 4])
        budget = True if EXT else m["before"] == 0 and m["end"] - m["before"] == 0
        check(fails, name, r.peek("WndCount") == n and slot1 == cell and ks == list(range(n + 1))
              and r.nt() == shown[-1] and r.peek("ArrJob") == 0 and budget,
              f"windows {r.peek('WndCount')}, slot 1 at {slot1}, frames {before} as before then windows {ks}, "
              f"Dropped {m}, longest frame from the mark {longest} us")

def arranged_frames(r, shown, n):
    """The screens `shown` frame by frame after a TILE or CASCADE of `n`
    windows: how many frames show the screen of the first one, then for
    each distinct screen after them k, the number of windows on it, when
    it is the desktop (expected_nt) with the back k windows' buffers
    from the heap at their new places, back to front; None when it is
    no such screen or k goes down."""
    syms = r.syms
    def window(slot):
        rec = syms["WndTab"] + slot * syms["WNDRECSZ"] - WORK
        x, y, w, h = r.ram[rec:rec + 4]
        bufp = int.from_bytes(r.ram[rec + 6:rec + 8], "little") - WORK
        return x, y, w, h, r.ram[bufp:bufp + w * h]
    back = [window(slot) for slot in reversed(r.bytes("WndZ", n))]
    screens, nt = [], bytearray(expected_nt())
    screens.append(bytes(nt))
    for x, y, w, h, buf in back:
        for row in range(h):
            nt[(y + row) * COLS + x:(y + row) * COLS + x + w] = buf[row * w:(row + 1) * w]
        screens.append(bytes(nt))
    before = 0
    while before < len(shown) and shown[before] == shown[0] and shown[before] not in screens:
        before += 1
    ks = []
    for frame in shown[before:]:
        k = screens.index(frame) if frame in screens else None
        if k is None or ks and (ks[-1] is None or k < ks[-1]):
            ks.append(None)
            break
        if not ks or k != ks[-1]:
            ks.append(k)
    return ks, before

def note_selection_checks(syms, fails):
    _, _, _, _, click, tap, menu = note_width_steps(syms)
    base = [(10, "plug joyporta mouse"), (10, "exec xdotool mousemove 300 200")] + menu(11)
    def typed(text):
        matrix = {c: (r, 1 << i) for r, row in enumerate([
            "01234567", "89-=\\[];", "'`,./?AB", "CDEFGHIJ", "KLMNOPQR", "STUVWXYZ"])
                  for i, c in enumerate(row)}
        matrix[' '] = (8, 1)
        return sum((tap(*matrix[c]) for c in text), [])
    def arrows(mask, n, shift=True):
        return ([(5, 'key_down 6 1')] if shift else []) + tap(8, mask)*n + (
            [(5, 'key_up 6 1')] if shift else [])
    r = Run(syms, [(10, "plug joyporta mouse"), (10, "exec xdotool mousemove 300 200")]
            + click(228, 3) + click(204, 11) + [(10, '')], 'sel-help')
    expected = compose(expected_nt(), [keys_win(KEYS_X, KEYS_Y)])
    check(fails, 'sel-help', r.nt() == expected,
          f"HELP KEYS crc32 {zlib.crc32(r.nt()):08x}/{zlib.crc32(expected):08x}")
    hello = base + typed('HELLO WORLD') + arrows(16, 11)
    selected = hello + tap(7, 64) + arrows(128, 5)
    document = note_width_document([b'HELLO WORLD'])
    want = compose(expected_nt(), [(8, 6, 16, 9, b'NOTEPAD', [
        (1, 1, b'HELLO WORLD', False), (1, 1, b'HELLO', True), (-2, 16, b'', False)])])
    def selection(name, steps):
        r = Run(syms, steps + [(10, '')], name, files={})
        check(fails, name, r.bytes('NoteBuf', 256) == document and r.nt() == want
              and (r.peek('NoteAnchor') & 127, r.peek('NoteAnchor', 2) >> 8,
                   r.peek('NoteEnd'), r.peek('NoteEnd', 2) >> 8) == (0, 0, 5, 0),
              f"screen crc32 {zlib.crc32(r.nt()):08x}/{zlib.crc32(want):08x}, "
              f"anchor/end {r.bytes('NoteAnchor', 4).hex()}")
        return r
    selection('sel-keys', selected)
    off = [(5, f"debug write memory {syms['SetKeyPtr']} 0")]
    off_wrap = [(5, f"debug write memory {syms['SetWrap']} 0")]
    selection('sel-keys-pointer-off', hello + off + tap(7, 64) + arrows(128, 5, False))
    # Whole-cell mouse selection at text origin (9,7), through five cells.
    point = [(5, f"debug write memory {syms['PtrX']} 72; debug write memory {syms['PtrY']} 56")]
    drag = point + [(5, 'set ::throttle on'), (5, 'exec xdotool mousedown 1'),
                    (5, 'mouse_move 80 0'), (5, 'exec xdotool mouseup 1'),
                    (10, 'set ::throttle off')]
    selection('sel-mouse', hello + drag)
    for name, ending, expected in [
            ('sel-type', tap(5, 32), b'X WORLD'),
            ('sel-bs', tap(7, 32), b' WORLD'),
            ('sel-del', tap(8, 8), b' WORLD')]:
        r = Run(syms, selected + ending + [(10, '')], name, files={})
        want_doc = note_width_document([expected])
        check(fails, name, r.bytes('NoteBuf', 256) == want_doc
              and r.peek('NoteAnchor', 2) >> 8 == 255,
              f"document crc32 {zlib.crc32(r.bytes('NoteBuf', 256)):08x}/{zlib.crc32(want_doc):08x}")
    for name, ending in [('sel-escape', tap(7, 4)), ('sel-click', click(72, 56))]:
        r = Run(syms, selected + ending + [(10, '')], name, files={})
        check(fails, name, r.bytes('NoteBuf', 256) == document
              and (r.peek('NoteAnchor', 2) >> 8 == 255 or
                   r.bytes('NoteAnchor', 2) == r.bytes('NoteEnd', 2)),
              'selection cleared, document retained')
    selection('sel-toggle', selected + tap(7, 64))
    def shortcut(row, mask):
        return [(5, 'key_down 6 4')] + tap(row, mask) + [(5, 'key_up 6 4')]
    for name, extra, front in [('sel-instance-back', shortcut(4, 8), False),
                                ('sel-instance-front', shortcut(4, 8) + shortcut(5, 32), True)]:
        r = Run(syms, selected + extra + [(10, '')], name, files={})
        buf = r.peek16_at(syms['WndTab'] + 6)
        state = r.peek16_at(syms['WndTab'] + 10)
        offset = syms['NoteAnchor'] - syms['NoteState']
        text = r.ram[buf-0xc000+17:buf-0xc000+28]
        expected = bytes(c | (128 if front and i < 5 else 0)
                         for i, c in enumerate(b'HELLO WORLD'))
        saved = r.ram[state-0xc000+offset:state-0xc000+offset+4]
        check(fails, name, text == expected and saved == bytes((128, 0, 5, 0)),
              f"buffer crc32 {zlib.crc32(text):08x}/{zlib.crc32(expected):08x}, state {saved.hex()}")
    selection('sel-select-held', hello + [(30, 'key_down 7 64'), (5, 'key_up 7 64')]
              + arrows(128, 5))
    # A reverse selection spanning chunks, with the prefix scrolled out.
    # A long line scrolled sideways is the lf-1219 display: WRAP off.
    long_text = b'ABCDEFGHIJKLMNOPQRSTUVWX'
    reverse = base + off_wrap + typed(long_text.decode()) + tap(7, 64) + arrows(16, 9)
    r = Run(syms, reverse + [(10, '')], 'sel-chunks', files={})
    painted = [(1, 1, long_text[2:], False), (1, 14, long_text[15:], True),
               (-2, 15, b'', False)]
    expected = compose(expected_nt(), [(8, 6, 16, 9, b'NOTEPAD', painted)])
    check(fails, 'sel-chunks', r.nt() == expected and r.peek('NoteLeftCol') == 2
          and r.bytes('NoteBuf', 256) == note_width_document([long_text]),
          f"screen crc32 {zlib.crc32(r.nt()):08x}/{zlib.crc32(expected):08x}")
    r = Run(syms, reverse + tap(5, 32) + [(10, '')], 'sel-chunks-type', files={})
    expected = note_width_document([long_text[:15] + b'X'])
    check(fails, 'sel-chunks-type', r.bytes('NoteBuf', 256) == expected,
          f"document crc32 {zlib.crc32(r.bytes('NoteBuf', 256)):08x}/{zlib.crc32(expected):08x}")
    # A selection whose lower bound is the end-of-chunk caret (0, 14)
    # of a line that goes on (lf-1608): fifteen characters, two
    # SHIFT+LEFT, Z typed at column 13 leaves the caret at 14 with the
    # link set; SELECT, SHIFT+RIGHT selects the N at (1, 0); X replaces
    # it. The one pass of efd6b0b began at the chunk's terminator there
    # and wrote over it and the link; now the cells begin at (1, 0).
    chunk_end = base + typed(long_text[:15].decode()) + arrows(16, 2) + typed('Z') + tap(7, 64) + arrows(128, 1)
    r = Run(syms, chunk_end + typed('X') + [(10, '')], 'sel-chunk-end-type', files={})
    expected = note_width_document([long_text[:13] + b'ZXO'])
    check(fails, 'sel-chunk-end-type', r.bytes('NoteBuf', 256) == expected and r.peek('NoteAnchor', 2) >> 8 == 255,
          f"document crc32 {zlib.crc32(r.bytes('NoteBuf', 256)):08x}/{zlib.crc32(expected):08x}")
    # Select backwards across two hard breaks and a continuation chunk.
    # UP is a logical line here, not a screen row: WRAP off.
    lines = base + off_wrap + typed('AB') + tap(7, 128) + typed('C'*20) + tap(7, 128) + typed('DE')
    across = lines + tap(7, 64) + arrows(32, 2) + arrows(16, 1)
    r = Run(syms, across + tap(7, 32) + [(10, '')], 'sel-lines', files={})
    expected = note_width_document([b'A'])
    check(fails, 'sel-lines', r.bytes('NoteBuf', 256) == expected,
          f"document crc32 {zlib.crc32(r.bytes('NoteBuf', 256)):08x}/{zlib.crc32(expected):08x}")
    scroll = point + [(5, 'set ::throttle on'), (5, 'exec xdotool mousedown 1'),
                       (25, 'mouse_move 0 128'), (5, 'exec xdotool mouseup 1'),
                       (10, 'set ::throttle off')]
    # Dropped counts the whole route, the typed preamble too (lf-1583).
    r = Run(syms, hello + scroll, 'sel-scroll', files={})
    check(fails, 'sel-scroll', r.peek('NoteTop') > 0 and r.peek('NoteEnd', 2) >> 8 > 6
          and r.peek('Dropped', 2) == 0,
          f"top {r.peek('NoteTop')}, end {r.bytes('NoteEnd', 2).hex()}, Dropped {r.peek('Dropped', 2)}")
    # Above and left of the window the drag scrolls back (lf-1547): it
    # once took the pointer for a large cell and ran to the bottom/right.
    def dragged(dx, dy, hold):
        return point + [(5, 'set ::throttle on'), (5, 'exec xdotool mousedown 1'),
                        (5, f'mouse_move {dx} {dy}'), (hold, 'exec xdotool mouseup 1'),
                        (10, 'set ::throttle off')]
    rows = base + sum((typed(str(i)) + (tap(7, 128) if i < 9 else []) for i in range(10)), [])
    r = Run(syms, rows + dragged(0, -48, 30), 'sel-scroll-up', files={})
    check(fails, 'sel-scroll-up', r.peek('NoteTop') == 0
          and r.bytes('NoteAnchor', 4) == bytes((0, 3, 0, 0)),
          f"top {r.peek('NoteTop')}, anchor/end {r.bytes('NoteAnchor', 4).hex()}, pointer y {r.peek('PtrY')}")
    wide = base + off_wrap + typed(long_text.decode())      # the sideways scroll: WRAP off
    point = [(5, f"debug write memory {syms['PtrX']} 80; debug write memory {syms['PtrY']} 56")]
    r = Run(syms, wide + dragged(-48, 0, 10), 'sel-scroll-left', files={})
    check(fails, 'sel-scroll-left', r.peek('NoteLeftCol') == 0
          and r.bytes('NoteAnchor', 4) == bytes((12, 0, 0, 0)),
          f"left {r.peek('NoteLeftCol')}, anchor/end {r.bytes('NoteAnchor', 4).hex()}")


def clock_checks(syms, fails):
    """The clock's two data loss findings of upstream c01d4b1 (lf-1946):
    a tick that came between ClkTick's two reads of IrqCnt, and the
    minute's roll painted over an open menu."""
    print("clock:")
    import re
    s = wrap_steps(syms)
    irq = syms["IrqCnt"]
    def word(name):
        a = syms[name]
        return f"[expr {{[debug read memory {a}] + 256*[debug read memory {a + 1}]}}]"
    # clock_race: a one-shot bp three bytes into ClkTick, after the
    # first read of IrqCnt (on 4070637 the second came three
    # instructions later), raises IrqCnt by one with the machine
    # stopped, as an interrupt between the two reads would. ClkLast
    # then counts it as seen; the clock has to have counted it too, so
    # seconds and frames must be the model's for ClkLast - ClkSetAt.
    bump = (f"set v [expr {{{word('IrqCnt')} + 1}}]; debug write memory {irq} [expr {{$v & 255}}]; "
            f"debug write memory {irq + 1} [expr {{$v >> 8}}]; note \"bumped $v\"; debug remove_bp $::racebp")
    for name, wait in (("clock-race", 40), ("clock-race-second", 300)):
        steps = s.init + [(wait, f"set ::racebp [debug set_bp {syms['ClkTick'] + 3} {{}} {{{bump}}}]"), (120, "")]
        r = Run(syms, steps, name, files={})
        hz50 = bool(r.bios[0x2B] & 0x80)
        seen = r.peek("ClkLast", 2) - r.peek("ClkSetAt", 2)
        base, add = (50, 16) if hz50 else (59, 92)
        secs = clock_model(seen, hz50)
        # the frames left over after the model's last whole second
        n, need, frac, count = 0, base, 0, 0
        for _ in range(seen):
            count += 1
            if count == need:
                count, frac = 0, frac + add
                need = base + 1 if frac >= 100 else base
                frac %= 100
        got = (r.peek("ClkM") * 60 + r.peek("ClkS"), r.peek("ClkFrames"))
        check(fails, name, "bumped" in r.log and got == (secs, count),
              f"{seen} interrupts seen since the set, counted {got[0]} s + {got[1]} frames, model {secs} s + {count}, "
              f"{'bumped' if 'bumped' in r.log else 'bp never hit'}")
    # clock_modal: the clock from the VIEW menu at (18, 3), the VIEW
    # menu opened over it (its drop covers the minutes), the minute
    # rolled under the open menu (ClkS 59, as the fb-minute subjects
    # have it), the name table read before and after the roll, then the
    # menu shut with a press on the desktop. The rows under the menu
    # must not change while it is open and the clock must show 12:01
    # once it is shut; Dropped 0 from boot.
    nt = (lambda label: [(1, f"binary scan [debug read_block VRAM {NT} {COLS * ROWS}] H* h; note \"nt {label} $h\"")])
    steps = (s.init + s.click(180, 3) + s.click(188, 11) + [(10, "")] + s.click(180, 3) + [(10, "")] + nt("before")
             + [(5, f"debug write memory {syms['ClkS']} 59"), (90, "")] + nt("open") + s.click(40, 150) + [(10, "")])
    r = Run(syms, steps, "clock-menu-roll", files={})
    shots = dict(re.findall(r"\nnt (\w+) ([0-9a-f]+)", r.log))
    before, during = (bytes.fromhex(shots.get(k, "")) for k in ("before", "open"))
    rec = syms["WndTab"] - WORK
    want = compose(expected_nt(), [clock_win(r.ram[rec], r.ram[rec + 1], 12, 1)])
    menu = before != compose(expected_nt(), [clock_win(r.ram[rec], r.ram[rec + 1], 12, 0)])
    check(fails, "clock-menu-roll", menu and before == during and (r.peek("ClkH"), r.peek("ClkM")) == (12, 1)
          and r.peek("MenuOpen") == 0 and r.nt() == want and r.peek("Dropped", 2) == 0,
          f"menu drawn {menu}, rows under the menu {'kept' if before == during else 'CHANGED'} "
          f"({zlib.crc32(before):08x}/{zlib.crc32(during):08x}), {r.peek('ClkH'):02d}:{r.peek('ClkM'):02d}, "
          f"menu {r.peek('MenuOpen')}, screen after the shut {zlib.crc32(r.nt()):08x}/{zlib.crc32(want):08x}, "
          f"Dropped {r.peek('Dropped', 2)}")


def wall_checks(syms, fails):
    """SETTINGS DESKTOP IMAGE (lf-1948): the picture behind the windows.
    mkwall.py's output against the ROM and VRAM, the free pattern numbers
    against every other user, IMAGE by the SETTINGS window, a window
    moved over the picture and closed, SAVE and SetLoad, back to DOTS,
    and the frame budget of drags and closes over the picture."""
    print("wall:")
    import re
    w = wall_pic()
    rom = open(ROM, "rb").read()
    backend = 5 if EXT else 1
    # the tool: src/wall.inc is what mkwall.py makes of art/wall.png, the
    # ROM holds those bytes, and every code is a free one
    inc = os.path.join(BUILD, "wall-check.inc")
    prev = os.path.join(BUILD, "wall-preview.png")
    mkwall.make(os.path.join(ROOT, "art", "wall.png"), inc, prev)
    same = open(inc).read() == open(os.path.join(ROOT, "src", "wall.inc")).read()
    runs = mkwall.run_bytes(w)
    in_rom = (rom[syms["WallMap"] - ROMBASE:syms["WallMap"] - ROMBASE + len(w["map"])] == w["map"]
              and rom[syms["WallRuns"] - ROMBASE:syms["WALLRUNSEND"] - ROMBASE] == runs)
    pw, ph, _ = mkwall.read_png(prev)
    check(fails, "wall-tool", same and in_rom and (syms["WALLX"], syms["WALLY"], syms["WALLW"], syms["WALLH"])
          == (w["x"], w["y"], w["w"], w["h"]) and (pw, ph) == (256, 192),
          f"src/wall.inc {'is' if same else 'is NOT'} mkwall.py's output; {w['w']}x{w['h']} cells at "
          f"({w['x']}, {w['y']}), map + runs {len(w['map']) + len(runs)} ROM bytes; preview {pw}x{ph}")
    used = {code for entries in w["thirds"].values() for code, _, _ in entries}
    others = (set(range(syms["T_DIM"], syms["T_DIM"] + syms["DIMCOUNT"]))        # the grey EDIT letters
              | set(range(0x20, 0x80)) | set(range(0xA0, 0x100))                 # the font, twice
              | set(range(syms["T_LATTICE"], syms["T_ICON"] + 4 * 4))           # lattice, rule, frame, icons
              | {0})
    mapped = {c for c in w["map"] if c != 0x80}
    check(fails, "wall-codes", used <= set(mkwall.WALLCODES) and mapped == used and not used & others
          and syms["T_ICON"] + 16 == 0x98 and syms["T_DIM"] + syms["DIMCOUNT"] == 0x0C,
          f"{len(used)} codes {min(used):#04x}-{max(used):#04x} of {len(mkwall.WALLCODES)} free a third "
          f"($0C-$1F, $98-$9F); none of T_DIM $01-$0B, font, tiles $80-$87, icons $88-$97")
    # too many unique cells: refused with a message, no output
    import random
    rnd = random.Random(1948)
    noisy = [[(rnd.choice((0, 255)),) * 3 + (255,) for _ in range(128)] for _ in range(64)]
    busy = os.path.join(BUILD, "wall-busy.png")
    mkwall.write_png(busy, 128, 64, noisy)
    out = subprocess.run([sys.executable, os.path.join(ROOT, "mkwall.py"), busy,
                          os.path.join(BUILD, "wall-busy.inc"), os.path.join(BUILD, "wall-busy-preview.png")],
                         capture_output=True, text=True)
    check(fails, "wall-refuse", out.returncode == 1 and "too many unique cells" in out.stderr
          and not os.path.exists(os.path.join(BUILD, "wall-busy.inc")),
          f"rc {out.returncode}: {out.stderr.strip()}")

    s = wrap_steps(syms)
    click, tap, esc, enter = s.click, s.tap, s.esc, s.enter
    tab = tap(7, 8)
    image = s.init + s.settings + tab * 5 + enter * 2           # DOTS, GRID, IMAGE
    image_closed = image + esc
    def vram_parts(r):
        return r.vram[PGT:PGT + 0x1800], r.vram[0x2000:0x3800]
    def slots_ok(r):
        return all(r.vram[PGT + t * 0x800 + c * 8:PGT + t * 0x800 + c * 8 + 8] == pat
                   and r.vram[0x2000 + t * 0x800 + c * 8:0x2000 + t * 0x800 + c * 8 + 8] == col
                   for t, entries in w["thirds"].items() for c, pat, col in entries)
    timing = s.timing
    def frames(r):
        return max(map(int, re.findall(r"frame us (\d+)", r.log)))

    # boot: the picture's patterns and colours are in VRAM, nothing shows them
    boot = Run(syms, s.init + [(10, "")], "wall-boot")
    pgt0, ct0 = vram_parts(boot)
    check(fails, "wall-boot", slots_ok(boot) and boot.nt() == expected_nt() and boot.peek("SetLattice") == 1
          and boot.peek("DeskJump", 3) == 0xC3 + (syms["DskPaintRows"] << 8),
          f"LoadWall: {len(used)} patterns and colours in third(s) {sorted(w['thirds'])}; desktop DOTS, "
          f"crc32 {zlib.crc32(boot.nt()):08x}; DeskJump -> DskPaintRows")
    # IMAGE by the SETTINGS window, then closed: NT, PGT and CT
    r = Run(syms, image_closed + [(10, "")], "wall-on")
    want = expected_nt(wall=True)
    pgt, ct = vram_parts(r)
    check(fails, "wall-on", r.peek("SetLattice") == 3 and r.peek("WndCount") == 0 and r.nt() == want
          and pgt == pgt0 and ct == ct0 and slots_ok(r)
          and r.peek("DeskJump", 3) == 0xC3 + (syms["WallPaint"] << 8),
          f"NT crc32 {zlib.crc32(r.nt()):08x}/{zlib.crc32(want):08x}, PGT {zlib.crc32(pgt):08x}/{zlib.crc32(pgt0):08x}, "
          f"CT {zlib.crc32(ct):08x}/{zlib.crc32(ct0):08x} (the lattice DOTS, the picture's patterns from boot)")
    r = Run(syms, image + [(10, "")], "wall-on-open")
    lines = [(i + 1, 1, label, False) for i, label in enumerate(
        (b"POINTER RAMP", b"MOUSE Y INVERT", b"BACKEND", b"SOUND", b"KEY PTR", b"DESKTOP", b"WRAP"))]
    lines += [(i + 1, 16, label, i == 5) for i, label in enumerate(
        (b"[MED ]", b"[OFF ]", b"[DISK]" if EXT else b"[RAM ]", b"[ON  ]", b"[ON  ]", b"[IMG ]",
         b"[ON  ]", b"[SAVE]", b"[DONE]"))]
    want_open = compose(expected_nt(wall=True), [(6, 6, 24, SET_H, b"SETTINGS", lines)])
    check(fails, "wall-on-open", r.nt() == want_open,
          f"SETTINGS over the picture with DESKTOP [IMG ], crc32 {zlib.crc32(r.nt()):08x}/{zlib.crc32(want_open):08x}")

    # a calendar opened over the picture, dragged across it and closed:
    # each time the picture's cells come back through DrawDesktopRows
    cal = click(180, 3) + click(188, 19)                         # VIEW > CALENDAR at (4, 4)
    moved = image_closed + cal + s.drag(50, 35, 16, 80)          # one cell right, five down: (5, 9)
    r = Run(syms, moved + [(10, "")], "wall-move")
    want = compose(expected_nt(wall=True), [cal_win(5, 9)])
    check(fails, "wall-move", r.nt() == want and r.bytes("WndTab", 2) == bytes((5, 9)),
          f"calendar at {tuple(r.bytes('WndTab', 2))}, crc32 {zlib.crc32(r.nt()):08x}/{zlib.crc32(want):08x}")
    r = Run(syms, moved + click(42, 74) + [(10, "")], "wall-close")
    want = expected_nt(wall=True)
    check(fails, "wall-close", r.peek("WndCount") == 0 and r.nt() == want,
          f"closed: crc32 {zlib.crc32(r.nt()):08x}/{zlib.crc32(want):08x}, the same as wall-on")
    # the icons go over the picture: NOTEPAD dragged into it
    table = desk_table(notepad=(1, 9, 9))
    r = Run(syms, image_closed + s.drag(12, 20, 128, 112) + [(10, "")], "wall-icon")
    got = [tuple(r.bytes("DskTab", 18)[i * 3:i * 3 + 3]) for i in range(6)]
    want = expected_nt(table, wall=True)
    check(fails, "wall-icon", got == table and r.nt() == want,
          f"notepad icon at {got[0]}, crc32 {zlib.crc32(r.nt()):08x}/{zlib.crc32(want):08x}")

    # SAVE writes DESKTOP 3 in the version 6 record; SetLoad and SetApply
    # bring it back after the desktop was put on DOTS
    saved = image + tab * 2 + enter + esc                       # focus SAVE, ENTER, ESC
    record = set_record(1, 0, backend, lattice=3)
    def file_bytes(r):
        return read_disk_image(DISK).get("SETTINGS") if EXT else r.bytes("RamHeap", len(record))
    r = Run(syms, saved + [(10, "")], "wall-save")
    check(fails, "wall-save", file_bytes(r) == record and r.nt() == expected_nt(wall=True),
          f"SETTINGS file {(file_bytes(r) or b'').hex()}")
    scratch, resume = syms["CmdBuf"], syms["MainLoop"]
    lo, hi = syms["SetLattice"] & 255, syms["SetLattice"] >> 8
    def call(name):
        return bytes((0xcd, syms[name] & 255, syms[name] >> 8))
    code = (bytes((0x3e, 1, 0x32, lo, hi)) + call("SetApplyLattice")       # DOTS: the picture goes
            + bytes((0xaf, 0x32, lo, hi)) + call("SetLoad")               # cleared, then loaded
            + bytes((0xf5, 0xe1, 0x22, (scratch + 60) & 255, (scratch + 60) >> 8))   # its flags
            + call("SetApply") + bytes((0xc3, resume & 255, resume >> 8)))
    inject = (f"debug write_block memory {scratch} [binary format H* {code.hex()}]; "
              f"set ::wallbp [debug set_bp {resume} {{}} {{debug remove_bp $::wallbp; reg PC {scratch}}}]")
    r = Run(syms, saved + [(5, inject), (10, "")], "wall-reload")
    check(fails, "wall-reload", r.peek("SetLattice") == 3 and r.ram[scratch + 60 - WORK] & 1 == 0
          and r.nt() == expected_nt(wall=True) and r.peek("DeskJump", 3) == 0xC3 + (syms["WallPaint"] << 8),
          f"SetLoad carry {r.ram[scratch + 60 - WORK] & 1}, DESKTOP {r.peek('SetLattice')}, "
          f"crc32 {zlib.crc32(r.nt()):08x}")
    if EXT:
        r = Run(syms, [(10, "")], "wall-boot-saved", files={"SETTINGS": record})
        check(fails, "wall-boot-saved", r.peek("SetLattice") == 3 and r.nt() == expected_nt(wall=True),
              f"booted with the saved record: crc32 {zlib.crc32(r.nt()):08x}")

    # back to DOTS (IMAGE, NONE, DOTS): the old desktop, byte for byte
    r = Run(syms, image + enter * 2 + esc + [(10, "")], "wall-dots")
    pgt, ct = vram_parts(r)
    check(fails, "wall-dots", r.peek("SetLattice") == 1 and r.nt() == expected_nt() and r.nt() == boot.nt()
          and pgt == pgt0 and ct == ct0 and r.peek("DeskJump", 3) == 0xC3 + (syms["DskPaintRows"] << 8),
          f"crc32 {zlib.crc32(r.nt()):08x}, boot {zlib.crc32(boot.nt()):08x}; PGT/CT as at boot")

    # The frame budget: a notepad dragged over the picture a cell a step
    # and closed, then the calendar dragged and closed, Dropped 0 from
    # boot at 50 and 60 Hz. The same routes with DOTS give the price of
    # the picture's rows.
    def walk(x, y, n):
        return (s.point(x, y) + [(5, "set ::throttle on"), (5, "exec xdotool mousedown 1")]
                + [(5, "mouse_move 16 16")] * n + [(5, "exec xdotool mouseup 1"), (10, "set ::throttle off")])
    route = ([(10, 'note "route starts"')] + click(88, 3) + click(96, 11) + [(10, "")]          # FILE > NEW at (8, 6)
             + walk(100, 50, 6) + click(14 * 8 + 2, 12 * 8 + 2) + [(10, "")]   # to (14, 12), closed
             + cal + walk(50, 35, 5) + click(9 * 8 + 2, 9 * 8 + 2) + [(10, "")])   # to (9, 9), closed
    # WallPaint's own time, entry to its jump into DskPaintRows, with the
    # rows of the range it covered
    lo, hi = syms["RowLo"], syms["RowHi"]
    paint = [(1, f"debug set_bp {syms['WallPaint']} {{}} {{set ::wp [machine_info time]; "
                 f"set ::wlo [debug read memory {lo}]; set ::whi [debug read memory {hi}]}}; "
                 f"debug set_bp {syms['DskPaintRows']} {{}} {{if {{[info exists ::wp]}} {{note \"wall us "
                 f"[expr {{round(([machine_info time] - $::wp) * 1000000)}}] $::wlo $::whi\"; unset ::wp}}}}; "
                 f"debug set_bp {syms['DrawDesktopRows']} {{}} {{note \"desk\"}}")]
    def desk_frames(r):
        """the frames with a desktop repaint in them"""
        out, seen = [], False
        for line in r.log.split("\nroute starts\n", 1)[-1].splitlines():
            if line == "desk":
                seen = True
            elif line.startswith("frame us"):
                if seen:
                    out.append(int(line.split()[-1]))
                seen = False
        return out
    results = {}
    for name, pre, wall in (("fb-wall-drag", image_closed, True), ("fb-wall-drag-dots", s.init + s.settings + esc, False)):
        r = Run(syms, timing + paint + pre + route, name)
        want = expected_nt(wall=wall)
        calls = [(int(us), max(0, min(int(b), w["y"] + w["h"]) - max(int(a), w["y"])))
                 for us, a, b in re.findall(r"wall us (\d+) (\d+) (\d+)", r.log)]
        results[name] = (max(desk_frames(r)), calls)
        check(fails, name, r.nt() == want and r.peek("WndCount") == 0 and r.peek("Dropped", 2) == 0
              and bool(calls) == wall,
              f"screen {zlib.crc32(r.nt()):08x}/{zlib.crc32(want):08x}, Dropped={r.peek('Dropped', 2)}, "
              f"max frame {frames(r)} us, with a desktop repaint {max(desk_frames(r))} us, "
              f"{len(calls)} WallPaint calls")
    calls = results["fb-wall-drag"][1]
    by_rows = {}
    for us, n in calls:
        by_rows[n] = max(by_rows.get(n, 0), us)
    print(f"  wall cost      {len(calls)} repaints, WallPaint us by picture rows painted: "
          + ", ".join(f"{n}: {us}" for n, us in sorted(by_rows.items()))
          + f"; max repaint frame {results['fb-wall-drag'][0]} us with IMAGE, {results['fb-wall-drag-dots'][0]} us with DOTS")


def main():
    syms, tsyms = build()
    ensure_display()
    fails = []
    if sys.argv[1:] == ["--bank"]:
        bank_checks(syms, fails)
        bank_test_checks(tsyms, fails)
        return bool(fails)
    if sys.argv[1:] == ["--desktop"]:
        desktop_checks(syms, fails)
        return bool(fails)
    if sys.argv[1:] == ["--wall"]:
        wall_checks(syms, fails)
        return bool(fails)
    if sys.argv[1:] == ["--print"]:
        print_checks(syms, fails)
        return bool(fails)
    if sys.argv[1:] == ["--note-selection"]:
        note_selection_checks(syms, fails)
        return bool(fails)
    if sys.argv[1:] == ["--clipboard"]:
        clipboard_checks(syms, fails)
        return bool(fails)
    if sys.argv[1:] == ["--frames"]:
        frame_checks(syms, fails)
        return bool(fails)
    if sys.argv[1:] == ["--clock"]:
        clock_checks(syms, fails)
        return bool(fails)
    if sys.argv[1:] == ["--del"]:
        note_del_checks(syms, fails)
        return bool(fails)
    if sys.argv[1:] == ["--undo"]:
        undo_checks(syms, fails)
        return bool(fails)
    if sys.argv[1:] == ["--edit-dim"]:
        edit_dim_checks(syms, fails)
        return bool(fails)
    if sys.argv[1:] == ["--saveas"]:
        saveas_checks(syms, fails)
        return bool(fails)
    if sys.argv[1:] == ["--delete"]:
        delete_checks(syms, fails)
        return bool(fails)
    if sys.argv[1:] == ["--note-width"]:
        note_width_checks(syms, fails)
        return bool(fails)
    if sys.argv[1:] == ["--wrap"]:
        wrap_checks(syms, fails)
        return bool(fails)
    if sys.argv[1:] == ["--open-ui"]:
        open_ui_checks(syms, fails)
        return bool(fails)
    if sys.argv[1:] in (["--browse"], ["--commander"]):
        commander_checks(syms, fails, bytes(NT) + expected_nt(),
                         browse_only=sys.argv[1:] == ["--browse"])
        return bool(fails)
    if sys.argv[1:] == ["--apps"]:
        app_checks(syms, fails, bytes(NT) + expected_nt())
        return bool(fails)
    if sys.argv[1:] == ["--resize-scroll"]:
        resize_scroll_checks(syms, fails)
        return bool(fails)
    if sys.argv[1:] == ["--tape"]:
        tape_checks(syms, fails)
        return bool(fails)
    if sys.argv[1:] in (["--tape-import"], ["--tape-copy"], ["--tape-note"]):
        rom = os.path.join(BUILD, "msxtape.rom")
        ts = assemble(rom, os.path.join(BUILD, "msxtape.sym"), ["TAPE=1"])
        if sys.argv[1:] == ["--tape-import"]:
            tape_import_checks(ts, rom, fails)
        if sys.argv[1:] != ["--tape-note"]:
            tape_copy_checks(ts, rom, fails)
        tape_note_checks(ts, rom, fails)
        return bool(fails)
    if sys.argv[1:] == ["--arrange-only"]:
        arrange_checks(syms, fails)
        return bool(fails)
    if sys.argv[1:] == ["--note-load"]:
        note_load_checks(syms, fails)
        return bool(fails)
    if sys.argv[1:] == ["--dialogs"]:
        dialog_checks(syms, fails)
        return bool(fails)
    if sys.argv[1:] == ["--sound-only"]:
        sound_checks(syms, fails)
        return bool(fails)
    if sys.argv[1:] == ["--sound"]:
        test_build_checks(tsyms, fails)
        sound_checks(syms, fails)
        settings_checks(syms, fails)
        return bool(fails)
    if sys.argv[1:] == ["--settings"]:
        test_build_checks(tsyms, fails)
        settings_checks(syms, fails)
        return bool(fails)
    if sys.argv[1:] == ["--arrange"]:
        arrange_checks(syms, fails)
        vram0 = boot_checks(syms, fails)
        window_checks(syms, fails, vram0)
        app_checks(syms, fails, vram0)
        return bool(fails)
    bank_checks(syms, fails)
    bank_test_checks(tsyms, fails)
    print_checks(syms, fails)
    saveas_checks(syms, fails)
    delete_checks(syms, fails)
    sound_checks(syms, fails)
    note_width_checks(syms, fails)
    wrap_checks(syms, fails)
    note_selection_checks(syms, fails)
    clipboard_checks(syms, fails)
    undo_checks(syms, fails)
    edit_dim_checks(syms, fails)
    note_del_checks(syms, fails)
    frame_checks(syms, fails)
    clock_checks(syms, fails)
    note_load_checks(syms, fails)
    resize_scroll_checks(syms, fails)
    tape_checks(syms, fails)
    dialog_checks(syms, fails)
    arrange_checks(syms, fails)
    settings_checks(syms, fails)
    vram0 = boot_checks(syms, fails)
    open_ui_checks(syms, fails)
    mouse_checks(syms, fails, vram0)
    key_checks(syms, fails)
    menu_checks(syms, fails, vram0)
    window_checks(syms, fails, vram0)
    desktop_checks(syms, fails)
    wall_checks(syms, fails)
    app_checks(syms, fails, vram0)
    commander_checks(syms, fails, vram0)
    test_build_checks(tsyms, fails)
    if fails:
        print("FAILED:", ", ".join(fails))
        return 1
    print("all subjects pass")
    return 0


if __name__ == "__main__":
    sys.exit(main())
