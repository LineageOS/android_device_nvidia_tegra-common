#!/usr/bin/env python3
#
# Copyright (C) 2026 The LineageOS Project
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
#
"""Reproducible ELF pattern patcher for Tegra nvgpu blobs."""

import struct
import sys
from pathlib import Path


# ---------------------------------------------------------------------------
# Branch encoding and decoding helpers
# ---------------------------------------------------------------------------

def a64_branch(pc, target, link=False):
    """Encode an AArch64 B or BL instruction from pc to target."""
    diff = target - pc
    assert diff % 4 == 0
    opcode = 0x94000000 if link else 0x14000000
    return opcode | ((diff // 4) & 0x03FFFFFF)


def a64_bl_target(pc, insn):
    """Decode the target address of an AArch64 BL instruction at pc."""
    assert (insn & 0xFC000000) == 0x94000000
    imm = insn & 0x03FFFFFF
    if imm & 0x02000000:
        imm -= 0x04000000
    return pc + imm * 4


def t2_branch(pc, target, kind):
    """Encode a 32-bit Thumb-2 B.W, BL, or BLX instruction from pc to target."""
    base = ((pc + 4) & ~3) if kind == "blx" else (pc + 4)
    diff = target - base
    s = (diff >> 24) & 1
    j1 = (~(((diff >> 23) & 1) ^ s)) & 1
    j2 = (~(((diff >> 22) & 1) ^ s)) & 1
    hw1 = 0xF000 | (s << 10) | ((diff >> 12) & 0x3FF)
    op = {"b": 0x9000, "bl": 0xD000, "blx": 0xC000}[kind]
    mask = 0x7FE if kind == "blx" else 0x7FF
    hw2 = op | (j1 << 13) | (j2 << 11) | ((diff >> 1) & mask)
    return struct.pack("<HH", hw1, hw2)


def t2_bl_target(pc, hw1, hw2, is_blx=False):
    """Decode the target address of a 32-bit Thumb-2 BL or BLX instruction."""
    s = (hw1 >> 10) & 1
    j1 = (hw2 >> 13) & 1
    j2 = (hw2 >> 11) & 1
    i1 = (~(j1 ^ s)) & 1
    i2 = (~(j2 ^ s)) & 1
    lo_mask = 0x7FE if is_blx else 0x7FF
    imm = (s << 24) | (i1 << 23) | (i2 << 22) | ((hw1 & 0x3FF) << 12) | ((hw2 & lo_mask) << 1)
    if s:
        imm -= 1 << 25
    base = ((pc + 4) & ~3) if is_blx else (pc + 4)
    return base + imm


# ---------------------------------------------------------------------------
# ELF inspection and code-cave helpers
# ---------------------------------------------------------------------------

def parse_sections(data, is64):
    """Return {name: (sh_addr, sh_offset, sh_size, sh_entsize)} from ELF headers."""
    if is64:
        shoff = struct.unpack_from("<Q", data, 40)[0]
        shent, shnum, shstr = struct.unpack_from("<HHH", data, 58)
        str_off = struct.unpack_from("<Q", data, shoff + shstr * shent + 24)[0]
        fmt = "<IIQQQQIIQQ"
    else:
        shoff = struct.unpack_from("<I", data, 32)[0]
        shent, shnum, shstr = struct.unpack_from("<HHH", data, 46)
        str_off = struct.unpack_from("<I", data, shoff + shstr * shent + 16)[0]
        fmt = "<IIIIIIIIII"

    secs = {}
    for i in range(shnum):
        fields = struct.unpack_from(fmt, data, shoff + i * shent)
        name_start = str_off + fields[0]
        name_end = data.index(0, name_start)
        name = data[name_start:name_end].decode("ascii", "replace")
        secs[name] = (fields[3], fields[4], fields[5], fields[9])
    return secs


def find_plt_sym(data, sym_name, is64):
    """Resolve the virtual address of an imported symbol's PLT stub."""
    secs = parse_sections(data, is64)
    _, dynsym_off, dynsym_sz, dynsym_ent = secs[".dynsym"]
    _, dynstr_off, _, _ = secs[".dynstr"]
    _, rel_off, rel_sz, rel_ent = secs[".rela.plt" if is64 else ".rel.plt"]
    plt_va, plt_off, plt_sz, _ = secs[".plt"]

    # Locate the symbol index in .dynsym
    sym_idx = None
    for i in range(dynsym_sz // dynsym_ent):
        st_name = struct.unpack_from("<I", data, dynsym_off + i * dynsym_ent)[0]
        end = data.index(0, dynstr_off + st_name)
        if data[dynstr_off + st_name : end].decode("ascii", "replace") == sym_name:
            sym_idx = i
            break
    if sym_idx is None:
        raise RuntimeError(f"Symbol {sym_name} not found")

    if is64:
        # AArch64 .plt: 32-byte header followed by 16-byte entries matching .rela.plt
        for slot in range(rel_sz // rel_ent):
            _, r_info = struct.unpack_from("<QQ", data, rel_off + slot * rel_ent)
            if (r_info >> 32) == sym_idx:
                return plt_va + 32 + slot * 16
    else:
        # ARM32: resolve GOT address from .rel.plt, then match the PLT stub loading it
        got = None
        for slot in range(rel_sz // rel_ent):
            r_off, r_info = struct.unpack_from("<II", data, rel_off + slot * rel_ent)
            if (r_info >> 8) == sym_idx:
                got = r_off
                break
        if got is not None:
            for pos in range(0, plt_sz - 8, 4):
                w0, w1, w2 = struct.unpack_from("<III", data, plt_off + pos)
                is_stub = (
                    (w0 & 0xFFFFF000) == 0xE28FC000  # add r12, pc, #hi
                    and (w1 & 0xFFFFF000) == 0xE28CC000  # add r12, r12, #mid
                    and (w2 & 0xFFFFF000) == 0xE5BCF000  # ldr pc, [r12, #lo]!
                )
                if is_stub:
                    def arm_imm(word):
                        rot, val = ((word >> 8) & 0xF) * 2, word & 0xFF
                        return ((val >> rot) | (val << (32 - rot))) & 0xFFFFFFFF if rot else val

                    va = plt_va + pos
                    target = (va + 8 + arm_imm(w0) + arm_imm(w1) + (w2 & 0xFFF)) & 0xFFFFFFFF
                    if target == got:
                        return va

    raise RuntimeError(f"PLT entry for {sym_name} not found")


def find_exec_phdr(data, is64):
    """Find the executable (R|X) PT_LOAD program header and return its fields."""
    phoff = struct.unpack_from("<Q" if is64 else "<I", data, 32 if is64 else 28)[0]
    phent, phnum = struct.unpack_from("<HH", data, 54 if is64 else 42)
    for i in range(phnum):
        ph = phoff + i * phent
        if is64:
            pt, fl, off, va, _, fsz, msz = struct.unpack_from("<IIQQQQQ", data, ph)
        else:
            pt, off, va, _, fsz, msz, fl = struct.unpack_from("<IIIIIII", data, ph)
        if pt == 1 and (fl & 1):
            return ph, off, va, fsz, msz
    raise RuntimeError("Exec PT_LOAD not found")


def append_exec_load_32(data, payload):
    """Append an R|X PT_LOAD page at EOF by repurposing the optional PT_NOTE header.

    LLD packs 32-bit PT_LOAD segments with zero trailing file gap, so helpers
    cannot extend the existing R|X segment in place. Repurposing PT_NOTE and
    inserting the new PT_LOAD sorted by p_vaddr keeps e_phnum unchanged.
    """
    phoff = struct.unpack_from("<I", data, 28)[0]
    phent, phnum = struct.unpack_from("<HH", data, 42)
    phdrs = [list(struct.unpack_from("<IIIIIIII", data, phoff + i * phent)) for i in range(phnum)]

    note_idx = next((i for i, h in enumerate(phdrs) if h[0] == 4), None)
    assert note_idx is not None, "PT_NOTE not found for 32-bit cave"

    max_va = max(h[2] + h[5] for h in phdrs if h[0] == 1)
    file_off = (len(data) + 0xFFF) & ~0xFFF
    cave_va = (max_va + 0xFFF) & ~0xFFF
    data.extend(b"\x00" * (file_off - len(data)))
    data.extend(payload)

    # Keep PT_LOAD entries contiguous and sorted by p_vaddr
    new_ph = [1, file_off, cave_va, cave_va, len(payload), len(payload), 5, 0x1000]
    phdrs.pop(note_idx)
    last_load = max(i for i, h in enumerate(phdrs) if h[0] == 1)
    phdrs.insert(last_load + 1, new_ph)
    for i, h in enumerate(phdrs):
        struct.pack_into("<IIIIIIII", data, phoff + i * phent, *h)
    return cave_va, file_off


# ---------------------------------------------------------------------------
# Pattern matching helpers
# ---------------------------------------------------------------------------

def find_u32(data, start, end, pat):
    """Find all 4-byte-aligned offsets matching a list of (value, mask) u32 words."""
    hits, n = [], len(pat)
    for off in range(start, end - n * 4 + 1, 4):
        if all((struct.unpack_from("<I", data, off + i * 4)[0] & m) == (v & m) for i, (v, m) in enumerate(pat)):
            hits.append(off)
    return hits


def find_bytes(data, start, end, raw, step=2):
    """Find all step-aligned offsets matching raw bytes within [start, end)."""
    hits, pos = [], start
    while True:
        idx = data.find(raw, pos, end)
        if idx == -1:
            return hits
        if (idx - start) % step == 0:
            hits.append(idx)
        pos = idx + 1


def unique(hits, desc):
    """Require exactly one pattern match so shifted or incompatible blobs fail loudly."""
    if len(hits) != 1:
        raise RuntimeError(f"Expected 1 match for {desc}, found {len(hits)}: {[hex(h) for h in hits]}")
    return hits[0]


# ---------------------------------------------------------------------------
# gralloc.tegra.so patchers (64-bit and 32-bit)
# ---------------------------------------------------------------------------

def patch_gralloc_64(path):
    """Patch 64-bit gralloc.tegra.so (sync_wait timeout + NvGrDecompressPrepare guard)."""
    data = bytearray(path.read_bytes())
    ph, off0, va0, fsz, _ = find_exec_phdr(data, True)
    assert off0 == va0
    end = off0 + fsz

    # Fix 1: Replace infinite sync_wait(fd, -1) with a 2000 ms timeout.
    # Rationale: Prevents gralloc/SurfaceFlinger deadlocks without libgui hacks.
    sw_plt = find_plt_sym(data, "sync_wait", True)
    sw = 0
    for off in range(off0, end, 4):
        w = struct.unpack_from("<I", data, off)[0]
        if (w & 0xFC000000) == 0x94000000 and a64_bl_target(off, w) == sw_plt:
            for back in (4, 8, 12, 16):
                if struct.unpack_from("<I", data, off - back)[0] == 0x12800001:  # mov w1, #-1
                    struct.pack_into("<I", data, off - back, 0x5280FA01)  # mov w1, #2000
                    sw += 1
                    break
    assert sw > 0, "No 64-bit sync_wait sites"

    # Fix 2: Guard NULL handle->priv and priv->metadata in NvGrDecompressPrepare.
    # Rationale: Prevents composer SIGSEGV at +0x114 during density/cursor reloads.
    decomp = unique(
        find_u32(
            data, off0, end,
            [
                (0xF940B028, 0xFFFFFFFF),  # ldr  x8, [x1, #0x160]  (priv)
                (0xF9402909, 0xFFFFFFFF),  # ldr  x9, [x8, #0x50]   (metadata)
                (0x91045129, 0xFFFFFFFF),  # add  x9, x9, #0x114
                (0x88DFFD29, 0xFFFFFFFF),  # ldar w9, [x9]
            ],
        ),
        "NvGrDecompressPrepare (64)",
    )
    epilogue = unique(
        find_u32(
            data, decomp, min(decomp + 0x200, end),
            [
                (0xF94016E8, 0xFFFFFFFF),  # ldr  x8, [x23, #0x28]  (stack canary)
                (0xF85F83A9, 0xFFFFFFFF),  # ldur x9, [x29, #-0x8]
            ],
        ),
        "NvGrDecompressPrepare epilogue (64)",
    )

    # Extend R|X PT_LOAD into trailing zero padding and branch to NULL-guard helper
    cave = (end + 3) & ~3
    helper = [
        0xB40000C8,                         # cbz  x8, .null (+24)
        0xF9402909,                         # ldr  x9, [x8, #0x50]
        0xB4000089,                         # cbz  x9, .null (+16)
        0x91045129,                         # add  x9, x9, #0x114
        0x88DFFD29,                         # ldar w9, [x9]
        a64_branch(cave + 20, decomp + 16), # b    decomp+16
        # .null: *out_fence = -1; return -1
        0x12800008,                         # mov  w8, #-1
        0xB9000268,                         # str  w8, [x19]
        0x12800000,                         # mov  w0, #-1
        a64_branch(cave + 36, epilogue),    # b    epilogue
    ]
    cave_end = cave + len(helper) * 4
    assert all(b == 0 for b in data[cave:cave_end]), "64-bit gralloc cave not empty"
    struct.pack_into("<QQ", data, ph + 32, cave_end - off0, cave_end - off0)
    for i, insn in enumerate(helper):
        struct.pack_into("<I", data, cave + i * 4, insn)
    struct.pack_into("<I", data, decomp + 4, a64_branch(decomp + 4, cave))

    path.write_bytes(data)
    print(f"Patched {path}: {sw} sync_wait + NvGrDecompressPrepare @ 0x{decomp + 4:x}")


def patch_gralloc_32(path):
    """Patch 32-bit gralloc.tegra.so (sync_wait timeout + NvGrDecompressPrepare guard)."""
    data = bytearray(path.read_bytes())
    _, off0, va0, fsz, _ = find_exec_phdr(data, False)
    vd, end = va0 - off0, off0 + fsz

    # Fix 1: Replace Thumb-2 mov.w r1, #-1 before blx sync_wait@plt with 2000 ms.
    # Rationale: Same deadlock prevention as 64-bit gralloc for 32-bit userspace.
    sw_plt = find_plt_sym(data, "sync_wait", False)
    sw = 0
    for off in range(off0, end - 4, 2):
        hw1, hw2 = struct.unpack_from("<HH", data, off)
        if (hw1 & 0xF800) == 0xF000 and (hw2 & 0xD001) == 0xC000 and t2_bl_target(off + vd, hw1, hw2, True) == sw_plt:
            for back in range(2, 32, 2):
                if data[off - back : off - back + 4] == b"\x4f\xf0\xff\x31":  # mov.w r1, #-1
                    data[off - back : off - back + 4] = b"\x40\xf2\xd0\x71"  # movw  r1, #2000
                    sw += 1
                    break
    assert sw > 0, "No 32-bit sync_wait sites"

    # Fix 2: Guard NULL handle->priv and priv->metadata in NvGrDecompressPrepare.
    # Rationale: Same composer SIGSEGV fix as 64-bit gralloc.
    decomp = unique(
        find_bytes(
            data, off0, end,
            bytes.fromhex("d1f86001" "816a" "d1f81411" "bff35b8f"),
            # ldr.w r0,[r1,#0x160]; ldr r1,[r0,#0x28]; ldr.w r1,[r1,#0x114]; dmb ish
        ),
        "NvGrDecompressPrepare (32)",
    )
    epilogue = unique(
        find_bytes(
            data, decomp, min(decomp + 0x140, end),
            bytes.fromhex("0d99" "3a68" "511a" "04bf"),
            # ldr r1,[sp,#0x34]; ldr r2,[r7]; subs r1,r2,r1; itt eq
        ),
        "NvGrDecompressPrepare epilogue (32)",
    )

    cave_va, cave_off = append_exec_load_32(data, b"\x00" * 24)
    helper = (
        bytes.fromhex("28b1")                   # cbz   r0, .null (+10)
        + bytes.fromhex("816a")                 # ldr   r1, [r0, #0x28]
        + bytes.fromhex("19b1")                 # cbz   r1, .null (+6)
        + bytes.fromhex("d1f81411")             # ldr.w r1, [r1, #0x114]
        + t2_branch(cave_va + 10, decomp + vd + 10, "b")
        # .null: *r4 = -1; return -1
        + bytes.fromhex("4ff0ff30" "2060")      # mov.w r0, #-1; str r0, [r4]
        + t2_branch(cave_va + 20, epilogue + vd, "b")
    )
    data[cave_off : cave_off + len(helper)] = helper
    data[decomp + 4 : decomp + 10] = t2_branch(decomp + vd + 4, cave_va, "b") + b"\x00\xbf"

    path.write_bytes(data)
    print(f"Patched {path}: {sw} sync_wait + NvGrDecompressPrepare @ 0x{decomp + vd + 4:x}")


# ---------------------------------------------------------------------------
# libnvhwcomposer.so patchers (64-bit and 32-bit)
# ---------------------------------------------------------------------------

def patch_hwc_64(path):
    """Patch 64-bit libnvhwcomposer.so (nodolby and dolby)."""
    data = bytearray(path.read_bytes())
    ph, off0, va0, fsz, _ = find_exec_phdr(data, True)
    assert off0 == va0
    end = off0 + fsz

    egl_mc = find_plt_sym(data, "eglMakeCurrent", True)
    gl_bind = find_plt_sym(data, "glBindFramebuffer", True)

    # Fix 1 & 2: Native HWC panel_rotation (90/270) in draw_arrays and SF FB paths.
    # Rationale: Stock HWC copies unrotated scratch_bounds into scratch_layer,
    # chopping the display when ro.vendor.tegra.panel.rotation is set.
    draw = unique(
        find_u32(
            data, off0, end,
            [
                (0x52823309, 0xFFFFFFFF),  # mov  w9, #0x1198 (scratch_bounds)
                (0x3CE96A60, 0xFFFFFFFF),  # ldr  q0, [x19, x9]
                (0x52822E89, 0xFFFFFFFF),  # mov  w9, #0x1174 (scratch_layer.src)
                (0x3CA96A60, 0xFFFFFFFF),  # str  q0, [x19, x9]
                (0x3C834320, 0xFFFFFFFF),  # stur q0, [x25, #0x34] (dst)
            ],
        ),
        "draw_arrays (64)",
    ) + 16
    fb = unique(
        find_u32(
            data, off0, end,
            [
                (0x52823309, 0xFFFFFFFF),  # mov  w9, #0x1198
                (0x3CE96A60, 0xFFFFFFFF),  # ldr  q0, [x19, x9]
                (0x52822E89, 0xFFFFFFFF),  # mov  w9, #0x1174
                (0x5282308A, 0xFFFFFFFF),  # mov  w10, #0x1184 (scratch_layer.dst)
                (0x3CA96A60, 0xFFFFFFFF),  # str  q0, [x19, x9]
                (0x3CAA6A60, 0xFFFFFFFF),  # str  q0, [x19, x10]
            ],
        ),
        "SF FB (64)",
    ) + 20
    rotate_rect = unique(
        find_u32(
            data, off0, end,
            [
                (0x3DC00020, 0xFFFFFFFF),  # ldr   q0, [x1]
                (0x3D800040, 0xFFFFFFFF),  # str   q0, [x2]
                (0x370000A0, 0xFFFFFFFF),  # tbnz  w0, #0, +20
                (0x1E220080, 0xFFFFFFFF),  # scvtf s0, w4
                (0x37080180, 0xFFFFFFFF),  # tbnz  w0, #1, +48
                (0x37100240, 0xFFFFFFFF),  # tbnz  w0, #2, +72
                (0xD65F03C0, 0xFFFFFFFF),  # ret
            ],
        ),
        "rotate_rect (64)",
    )

    # Fix 3: Guard NULL dpy->fb_mode dereference in hwc_set.
    # Rationale: Prevents composer SIGSEGV if fb_mode is cleared during hotplug.
    fb_mode = unique(
        find_u32(
            data, off0, end,
            [
                (0x1E270001, 0xFFFFFC1F),  # fmov s1, wN
                (0x2A010000, 0xFFE0FC00),  # orr  wD, wN, w1
                (0xBD402060, 0xFFFFFFFF),  # ldr  s0, [x3, #32]  (fb_mode->refresh)
                (0x721E085F, 0xFFFFFFFF),  # tst  w2, #0x1c
            ],
        ),
        "hwc_set fb_mode (64)",
    ) + 8

    # Fix 4: Bypass connected-display check in nvhwc2_destroy_layer.
    # Rationale: Allows SurfaceFlinger to free stale external layers after
    # hotplug disconnect, preventing BAD_LAYER errors on redock.
    s_off = data.index(b"nvhwc2_destroy_layer\x00")
    s_pg, s_lo = s_off & ~0xFFF, s_off & 0xFFF
    d_refs = []
    for off in range(off0, end, 4):
        w = struct.unpack_from("<I", data, off)[0]
        if (w & 0xFFC00000) == 0x91000000 and (w & 0x003FFC00) == (s_lo << 10):
            rn = (w >> 5) & 0x1F
            for b in range(1, 9):
                pw = struct.unpack_from("<I", data, off - b * 4)[0]
                if (pw & 0x9F00001F) == (0x90000000 | rn):
                    imm = (((pw >> 5) & 0x7FFFF) << 2) | ((pw >> 29) & 3)
                    if imm & (1 << 20):
                        imm -= 1 << 21
                    if (((off - b * 4) & ~0xFFF) + (imm << 12)) == s_pg:
                        d_refs.append(off)
                        break
    d_ref = unique(d_refs, "nvhwc2_destroy_layer ref (64)")
    destroy = unique(
        find_u32(
            data, max(off0, d_ref - 0x100), d_ref,
            [
                (0xB9419508, 0xFFFFFFFF),  # ldr  w8, [x8, #0x194]
                (0x53017D08, 0xFFFFFFFF),  # lsr  w8, w8, #1
                (0x37080088, 0xFFFFFFFF),  # tbnz w8, #1, +16  (replace with b +16)
                (0x2A2803E8, 0xFFFFFFFF),  # mvn  w8, w8
                (0x121F0113, 0xFFFFFFFF),  # and  w19, w8, #2
            ],
        ),
        "nvhwc2_destroy_layer check (64)",
    ) + 8

    # Fix 5: Unbind EGL context at the end of glc_open.
    # Rationale: Display 1 hotplug runs glc_open on a worker thread; keeping the
    # context bound causes EGL_BAD_ACCESS when glc_set runs on the composer thread.
    glc_open = unique(
        [
            o + 24
            for o in find_u32(
                data, off0, end,
                [
                    (0x5291A800, 0xFFFFFFFF),  # mov  w0, #0x8d40 (GL_FRAMEBUFFER)
                    (0x94000000, 0xFC000000),  # bl   glBindFramebuffer@plt
                    (0x14000003, 0xFFFFFFFF),  # b    +12
                    (0x52800028, 0xFFFFFFFF),  # mov  w8, #1
                    (0x39000EA8, 0xFFFFFFFF),  # strb w8, [x21, #3]
                    (0xAA1303E0, 0xFFFFFFFF),  # mov  x0, x19
                    (0x94000000, 0xFC000000),  # bl   glc_init_shaders
                ],
            )
            if a64_bl_target(o + 4, struct.unpack_from("<I", data, o + 4)[0]) == gl_bind
        ],
        "glc_open (64)",
    )
    glc_init = a64_bl_target(glc_open, struct.unpack_from("<I", data, glc_open)[0])

    # Fix 6: Let SOLID_COLOR (dim) layers flow through rotate_rect instead of
    # hardcoding unrotated [0, 0, logical_w, logical_h] (which clips to one side).
    solid_rot = unique(
        find_u32(
            data, off0, end,
            [
                (0xB9400068, 0xFFFFFFFF),  # ldr  w8, [x3]
                (0x7100091F, 0xFFFFFFFF),  # cmp  w8, #2 (SOLID_COLOR)
                (0x54000121, 0xFFFFFFFF),  # b.ne +36 (replace with b +36)
                (0x2905FE7F, 0xFFFFFFFF),  # stp  wzr, wzr, [x19, #0x2c]
                (0xBD409680, 0xFFFFFFFF),  # ldr  s0, [x20, #0x94]
            ],
        ),
        "solid_color rotation skip (64)",
    ) + 8

    # Place helpers in the zeroed cave at the end of the R|X PT_LOAD segment
    c1 = (end + 3) & ~3
    c2, c3, c4 = c1 + 60, c1 + 104, c1 + 124
    c_end = c4 + 40
    assert all(b == 0 for b in data[c1:c_end]), "64-bit HWC cave not empty"
    struct.pack_into("<QQ", data, ph + 32, c_end - off0, c_end - off0)

    # Shared prologue: call rotate_rect(dpy->rot, &bounds, &dst, dpy->w, dpy->h)
    rot_pre = [
        0xA9BF7BFD,  # stp x29, x30, [sp, #-16]!
        0xF9400268,  # ldr x8, [x19]          (dpy)
        0xB940FD00,  # ldr w0, [x8, #252]     (rotation)
        0x91400661,  # add x1, x19, #0x1000
        0x91061022,  # add x2, x1, #0x184     (&scratch_layer.dst)
        0x91066021,  # add x1, x1, #0x198     (&scratch_bounds)
        0x29529103,  # ldp w3, w4, [x8, #148] (width, height)
    ]
    # h1 (draw_arrays): rotate bounds into dst & src, clear xform
    h1 = rot_pre + [
        a64_branch(c1 + 28, rotate_rect, True),
        0x3DC00040,  # ldr  q0, [x2]
        0xD1004042,  # sub  x2, x2, #0x10     (&scratch_layer.src)
        0x3D800040,  # str  q0, [x2]
        0xB81F405F,  # stur wzr, [x2, #-12]   (scratch_layer.xform = 0)
        0xF9400268,  # ldr  x8, [x19]
        0xA8C17BFD,  # ldp  x29, x30, [sp], #16
        0xD65F03C0,  # ret
    ]
    # h2 (SF FB): rotate bounds into dst only
    h2 = rot_pre + [
        a64_branch(c2 + 28, rotate_rect, True),
        0xF9400268,  # ldr x8, [x19]
        0xA8C17BFD,  # ldp x29, x30, [sp], #16
        0xD65F03C0,  # ret
    ]
    # h3 (hwc_set): return 0.0f if x3 (dpy->fb_mode) is NULL
    h3 = [
        0xB4000063,  # cbz  x3, +12
        0xBD402060,  # ldr  s0, [x3, #32]
        0xD65F03C0,  # ret
        0x1E2703E0,  # fmov s0, wzr
        0xD65F03C0,  # ret
    ]
    # h4 (glc_open): run glc_init_shaders, then eglMakeCurrent(glc->dpy, 0, 0, 0)
    h4 = [
        0xA9BF7BFD,                         # stp x29, x30, [sp, #-16]!
        a64_branch(c4 + 4, glc_init, True), # bl  glc_init_shaders
        0xF9400260,                         # ldr x0, [x19]  (glc->dpy)
        0xB40000A0,                         # cbz x0, +20
        0xAA1F03E1,                         # mov x1, xzr
        0xAA1F03E2,                         # mov x2, xzr
        0xAA1F03E3,                         # mov x3, xzr
        a64_branch(c4 + 28, egl_mc, True),  # bl  eglMakeCurrent@plt
        0xA8C17BFD,                         # ldp x29, x30, [sp], #16
        0xD65F03C0,                         # ret
    ]
    for base, code in ((c1, h1), (c2, h2), (c3, h3), (c4, h4)):
        for i, insn in enumerate(code):
            struct.pack_into("<I", data, base + i * 4, insn)

    struct.pack_into("<I", data, draw, a64_branch(draw, c1, True))
    struct.pack_into("<I", data, fb, a64_branch(fb, c2, True))
    struct.pack_into("<I", data, fb_mode, a64_branch(fb_mode, c3, True))
    struct.pack_into("<I", data, destroy, a64_branch(destroy, destroy + 16))
    struct.pack_into("<I", data, glc_open, a64_branch(glc_open, c4, True))
    struct.pack_into("<I", data, solid_rot, a64_branch(solid_rot, solid_rot + 36))

    path.write_bytes(data)
    print(f"Patched {path}: rot=0x{rotate_rect:x} draw=0x{draw:x} fb=0x{fb:x} mode=0x{fb_mode:x} destroy=0x{destroy:x} glc=0x{glc_open:x} solid=0x{solid_rot:x}")


def patch_hwc_32(path):
    """Patch 32-bit dolby/lib/libnvhwcomposer.so with the same 5 HWC fixes."""
    data = bytearray(path.read_bytes())
    _, off0, va0, fsz, _ = find_exec_phdr(data, False)
    vd, end = va0 - off0, off0 + fsz

    egl_mc = find_plt_sym(data, "eglMakeCurrent", False)
    gl_bind = find_plt_sym(data, "glBindFramebuffer", False)

    # Fix 1 & 2: Native HWC panel_rotation in draw_arrays and SF FB paths.
    draw = unique(
        find_bytes(
            data, off0, end,
            bytes.fromhex("04f65461" "61f98f0a" "04f63461" "46f98f0a" "41f98f0a"),
            # addw r1,r4,#0xe54; vld1; addw r1,r4,#0xe34; vst1 [r6]; vst1 [r1]
        ),
        "draw_arrays (32)",
    ) + 16
    fb = unique(
        find_bytes(
            data, off0, end,
            bytes.fromhex("04f65462" "62f98f0a" "04f63462" "42f98f0a" "46f98f0a"),
            # addw r2,r4,#0xe54; vld1; addw r2,r4,#0xe34; vst1 [r2]; vst1 [r6]
        ),
        "SF FB (32)",
    ) + 16
    rot_site = unique(
        find_bytes(
            data, off0, end,
            bytes.fromhex("d5f8cc00" "0092" "04f12402" "41f9ef0a"),
            # ldr.w r0,[r5,#0xcc]; str r2,[sp]; add.w r2,r4,#0x24; vst1 [r1:128]
        ),
        "rotate_rect call (32)",
    ) + 14
    rotate_rect = t2_bl_target(rot_site + vd, *struct.unpack_from("<HH", data, rot_site))

    # Fix 3: Guard NULL dpy->fb_mode dereference in hwc_set (lr is live here, use b.w).
    fb_mode = unique(
        find_bytes(
            data, off0, end,
            bytes.fromhex("0b43" "92ed071a" "b4ee401a"),
            # orrs r3,r1; vldr s2,[r2,#28]; vcmp.f32 s2,s0
        ),
        "hwc_set fb_mode (32)",
    ) + 2

    # Fix 4: Bypass connected-display check in nvhwc2_destroy_layer (anchored via string ref).
    s_va = data.index(b"nvhwc2_destroy_layer\x00")
    d_refs = []
    for off in range(off0, end - 8, 2):
        hw = struct.unpack_from("<H", data, off)[0]
        if (hw & 0xF800) == 0x4800:  # ldr rT, [pc, #imm]
            rt, pc = (hw >> 8) & 7, off + vd
            pool = ((pc + 4) & ~3) + (hw & 0xFF) * 4 - vd
            if off0 <= pool <= end - 4:
                val = struct.unpack_from("<i", data, pool)[0]
                if any(
                    struct.unpack_from("<H", data, off + n)[0] == (0x4478 | rt)
                    and (pc + n + 4) + val == s_va
                    for n in (2, 4, 6)
                ):
                    d_refs.append(off)
    d_ref = unique(d_refs, "nvhwc2_destroy_layer ref (32)")
    destroy = unique(
        find_bytes(
            data, max(off0, d_ref - 0x100), d_ref,
            bytes.fromhex("d0f81c01" "04ea5000" "10b9" "80f00204"),
            # ldr.w r0,[r0,#0x11c]; and.w r0,r4,r0,lsr #1; cbnz r0,+4; eor r4,r0,#2
        ),
        "nvhwc2_destroy_layer check (32)",
    ) + 8

    # Fix 5: Unbind EGL context at the end of glc_open.
    glc_hits = []
    for o in find_bytes(data, off0, end, bytes.fromhex("48f64050")):  # movw r0, #0x8d40
        hw1, hw2 = struct.unpack_from("<HH", data, o + 4)
        if (hw1 & 0xF800) == 0xF000 and (hw2 & 0xD001) == 0xC000 and t2_bl_target(o + 4 + vd, hw1, hw2, True) == gl_bind:
            if data[o + 8 : o + 16] == bytes.fromhex("01e0" "0120" "e871" "2046"):
                glc_hits.append(o + 16)
    glc_open = unique(glc_hits, "glc_open (32)")
    glc_init = t2_bl_target(glc_open + vd, *struct.unpack_from("<HH", data, glc_open))

    # Fix 6: Let SOLID_COLOR (dim) layers flow through rotate_rect.
    solid_rot = unique(
        find_bytes(
            data, off0, end,
            bytes.fromhex("1868" "0228" "0fd1" "0020" "c4e90900"),
            # ldr r0,[r3]; cmp r0,#2; bne +30; movs r0,#0; strd r0,r0,[r4,#36]
        ),
        "solid_color rotation skip (32)",
    ) + 4

    # Build 4 Thumb-2 helpers in appended R|X PT_LOAD (h1=50, h2=32, h3=20, h4=22 -> 124B)
    cave_va, cave_off = append_exec_load_32(data, b"\x00" * 124)
    c1, c2, c3, c4 = cave_va, cave_va + 50, cave_va + 82, cave_va + 102

    # Shared prologue: preserve AAPCS 8-byte stack alignment and live r0/r1, set up rotate_rect args
    rot_pre = (
        bytes.fromhex("2fb5" "82b0")            # push {r0-r3,r5,lr}; sub sp, #8
        + bytes.fromhex("d4f800c0")             # ldr.w r12, [r4]          (dpy)
        + bytes.fromhex("dcf8cc00")             # ldr.w r0, [r12, #0xcc]   (rotation)
        + bytes.fromhex("dce91d32" "0092")      # ldrd r3,r2,[r12,#116]; str r2,[sp]
        + bytes.fromhex("04f65461" "3246")      # addw r1,r4,#0xe54; mov r2,r6
    )
    h1 = (
        rot_pre
        + t2_branch(c1 + 24, rotate_rect, "bl")
        + bytes.fromhex("66f98f0a")             # vld1.32 {d16,d17}, [r6]
        + bytes.fromhex("04f63461" "41f98f0a")  # addw r1,r4,#0xe34; vst1 [r1]
        + bytes.fromhex("0022" "c4f82c2e")      # movs r2,#0; str.w r2,[r4,#0xe2c]
        + bytes.fromhex("02b0" "2fbd")          # add sp,#8; pop {r0-r3,r5,pc}
    )
    h2 = (
        rot_pre
        + t2_branch(c2 + 24, rotate_rect, "bl")
        + bytes.fromhex("02b0" "2fbd")          # add sp,#8; pop {r0-r3,r5,pc}
    )
    h3 = (
        bytes.fromhex("1ab1" "92ed071a")        # cbz r2,+6; vldr s2,[r2,#28]
        + t2_branch(c3 + 6, fb_mode + vd + 4, "b")
        + bytes.fromhex("0022" "01ee102a")      # movs r2,#0; vmov s2,r2
        + t2_branch(c3 + 16, fb_mode + vd + 4, "b")
    )
    h4 = (
        bytes.fromhex("10b5")                   # push {r4, lr}
        + t2_branch(c4 + 2, glc_init, "bl")
        + bytes.fromhex("2068" "20b1")          # ldr r0,[r4]; cbz r0,+8
        + bytes.fromhex("0021" "0022" "0023")   # movs r1,#0; movs r2,#0; movs r3,#0
        + t2_branch(c4 + 16, egl_mc, "blx")
        + bytes.fromhex("10bd")                 # pop {r4, pc}
    )
    blob = h1 + h2 + h3 + h4
    assert len(blob) == 124
    data[cave_off : cave_off + len(blob)] = blob

    data[draw : draw + 4] = t2_branch(draw + vd, c1, "bl")
    data[fb : fb + 4] = t2_branch(fb + vd, c2, "bl")
    data[fb_mode : fb_mode + 4] = t2_branch(fb_mode + vd, c3, "b")
    data[destroy : destroy + 2] = bytes.fromhex("02e0")  # b +4
    data[glc_open : glc_open + 4] = t2_branch(glc_open + vd, c4, "bl")
    data[solid_rot : solid_rot + 2] = bytes.fromhex("0fe0")  # b +30

    path.write_bytes(data)
    print(f"Patched {path}: rot=0x{rotate_rect:x} draw=0x{draw+vd:x} fb=0x{fb+vd:x} mode=0x{fb_mode+vd:x} destroy=0x{destroy+vd:x} glc=0x{glc_open+vd:x} solid=0x{solid_rot+vd:x}")




# ---------------------------------------------------------------------------
# libnvwsi.so patchers (64-bit and 32-bit)
# ---------------------------------------------------------------------------
# NvWsiWindowDestroy drops win->current_buf and closes win->fence_fd without
# calling ANativeWindow_cancelBuffer. Surface::disconnect then calls
# freeAllBuffers while the slot is still dequeued. Replace the close() block
# in place with ANativeWindow_cancelBuffer(win, buf, fence_fd).

def patch_nvwsi_64(path):
    """Cancel any dequeued buffer inside 64-bit NvWsiWindowDestroy."""
    data = bytearray(path.read_bytes())
    text_va, text_off, text_sz, _ = parse_sections(data, True)[".text"]
    vd = text_va - text_off

    rel_plt = find_plt_sym(data, "ANativeWindow_release", True)
    cancel_plt = find_plt_sym(data, "ANativeWindow_cancelBuffer", True)

    rel_calls = [
        o for o in range(text_off, text_off + text_sz - 4, 4)
        if (struct.unpack_from("<I", data, o)[0] & 0xFC000000) == 0x94000000
        and a64_bl_target(o + vd, struct.unpack_from("<I", data, o)[0]) == rel_plt
    ]
    rel_call = unique(rel_calls, "ANativeWindow_release call (64)")

    # Locate: ldr x0,[x0,#0xd8]; cbz x0,<after>; ldr x8,[x0,#0x30]; blr x8
    hits = []
    for o in range(max(text_off, rel_call - 0x100), rel_call, 4):
        w0, w1, w2, w3 = struct.unpack_from("<4I", data, o)
        if (w0 == 0xF9406C00 and (w1 & 0xFF00001F) == 0xB4000000
                and w2 == 0xF9401808 and w3 == 0xD63F0100):
            imm19 = (w1 >> 5) & 0x7FFFF
            if imm19 & (1 << 18):
                imm19 -= 1 << 19
            after = o + 4 + imm19 * 4
            hits.append((o + 16, after))
    site, after = unique(hits, "NvWsiWindowDestroy decRef (64)")

    if struct.unpack_from("<I", data, site)[0] == 0xA94D0660:
        print(f"Already patched: {path}")
        return

    patch = struct.pack(
        "<7I",
        0xA94D0660,                               # ldp x0, x1, [x19, #0xd0]
        0xB940EA62,                               # ldr w2, [x19, #0xe8]
        a64_branch(site + 8 + vd, cancel_plt, link=True),
        0x12800008,                               # mov w8, #-1
        0xB900EA68,                               # str w8, [x19, #0xe8]
        0xF9006E7F,                               # str xzr, [x19, #0xd8]
        a64_branch(site + 24 + vd, after + vd, link=False),
    )
    data[site : site + len(patch)] = patch
    path.write_bytes(data)
    print(f"Patched {path}: destroy=0x{site+vd:x} -> cancel=0x{cancel_plt:x} after=0x{after+vd:x}")


def patch_nvwsi_32(path):
    """Cancel any dequeued buffer inside 32-bit NvWsiWindowDestroy."""
    data = bytearray(path.read_bytes())
    text_va, text_off, text_sz, _ = parse_sections(data, False)[".text"]
    vd = text_va - text_off

    rel_plt = find_plt_sym(data, "ANativeWindow_release", False)
    cancel_plt = find_plt_sym(data, "ANativeWindow_cancelBuffer", False)

    rel_calls = []
    for o in range(text_off, text_off + text_sz - 4, 2):
        hw1, hw2 = struct.unpack_from("<HH", data, o)
        if (hw1 & 0xF800) == 0xF000 and (hw2 & 0xD001) == 0xC000:
            if t2_bl_target(o + vd, hw1, hw2, True) == rel_plt:
                rel_calls.append(o)
    rel_call = unique(rel_calls, "ANativeWindow_release call (32)")

    # Locate: ldr r0,[r4,#0x6c]; cbz r0,<after>; ldr r1,[r0,#0x1c]; blx r1
    hits = []
    for o in range(max(text_off, rel_call - 0x100), rel_call, 2):
        h0, h1, h2, h3 = struct.unpack_from("<4H", data, o)
        if h0 == 0x6EE0 and (h1 & 0xFD07) == 0xB100 and h2 == 0x69C1 and h3 == 0x4788:
            imm = (((h1 >> 9) & 1) << 6) | (((h1 >> 3) & 0x1F) << 1)
            after = o + 2 + 4 + imm
            hits.append((o + 8, after))
    site, after = unique(hits, "NvWsiWindowDestroy decRef (32)")

    if data[site : site + 4] == bytes.fromhex("d4e91a01"):
        print(f"Already patched: {path}")
        return

    patch = (
        bytes.fromhex("d4e91a01")                 # ldrd r0, r1, [r4, #0x68]
        + bytes.fromhex("626f")                   # ldr  r2, [r4, #0x74]
        + t2_branch(site + 6 + vd, cancel_plt, "blx")
        + bytes.fromhex("4ff0ff30")               # mov.w r0, #-1
        + bytes.fromhex("6067")                   # str  r0, [r4, #0x74]
        + bytes.fromhex("0020")                   # movs r0, #0
        + bytes.fromhex("e066")                   # str  r0, [r4, #0x6c]
        + t2_branch(site + 20 + vd, after + vd, "b")
    )
    data[site : site + len(patch)] = patch
    path.write_bytes(data)
    print(f"Patched {path}: destroy=0x{site+vd:x} -> cancel=0x{cancel_plt:x} after=0x{after+vd:x}")


def main():
    handlers = {
        "gralloc64": patch_gralloc_64,
        "gralloc32": patch_gralloc_32,
        "hwc64": patch_hwc_64,
        "hwc32": patch_hwc_32,
        "nvwsi64": patch_nvwsi_64,
        "nvwsi32": patch_nvwsi_32,
    }
    if len(sys.argv) != 3 or sys.argv[1] not in handlers:
        sys.exit(f"Usage: {sys.argv[0]} <{'|'.join(handlers)}> <blob_path>")
    handlers[sys.argv[1]](Path(sys.argv[2]))


if __name__ == "__main__":
    main()
