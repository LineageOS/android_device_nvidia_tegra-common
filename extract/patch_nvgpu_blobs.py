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


def a64_branch(pc, target, link=False):
    diff = target - pc
    assert diff % 4 == 0
    return (0x94000000 if link else 0x14000000) | ((diff // 4) & 0x03FFFFFF)


def a64_bl_target(pc, insn):
    assert (insn & 0xFC000000) == 0x94000000
    imm = insn & 0x03FFFFFF
    return pc + (imm - 0x04000000 if imm & 0x02000000 else imm) * 4


def t2_branch(pc, target, kind):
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
    s, j1, j2 = (hw1 >> 10) & 1, (hw2 >> 13) & 1, (hw2 >> 11) & 1
    i1, i2 = (~(j1 ^ s)) & 1, (~(j2 ^ s)) & 1
    imm = (s << 24) | (i1 << 23) | (i2 << 22) | ((hw1 & 0x3FF) << 12) | ((hw2 & (0x7FE if is_blx else 0x7FF)) << 1)
    if s:
        imm -= 1 << 25
    return (((pc + 4) & ~3) if is_blx else (pc + 4)) + imm


def parse_sections(data, is64):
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
        f = struct.unpack_from(fmt, data, shoff + i * shent)
        end = data.index(0, str_off + f[0])
        secs[data[str_off + f[0] : end].decode("ascii", "replace")] = (f[3], f[4], f[5], f[9])
    return secs


def find_plt_sym(data, sym_name, is64):
    secs = parse_sections(data, is64)
    _, dynsym_off, dynsym_sz, dynsym_ent = secs[".dynsym"]
    _, dynstr_off, _, _ = secs[".dynstr"]
    _, rel_off, rel_sz, rel_ent = secs[".rela.plt" if is64 else ".rel.plt"]
    plt_va, plt_off, plt_sz, _ = secs[".plt"]

    idx = next(
        (
            i
            for i in range(dynsym_sz // dynsym_ent)
            if data[
                dynstr_off + struct.unpack_from("<I", data, dynsym_off + i * dynsym_ent)[0] : data.index(
                    0, dynstr_off + struct.unpack_from("<I", data, dynsym_off + i * dynsym_ent)[0]
                )
            ].decode("ascii", "replace")
            == sym_name
        ),
        None,
    )
    if idx is None:
        raise RuntimeError(f"Symbol {sym_name} not found")

    if is64:
        for slot in range(rel_sz // rel_ent):
            _, r_info = struct.unpack_from("<QQ", data, rel_off + slot * rel_ent)
            if (r_info >> 32) == idx:
                return plt_va + 32 + slot * 16
    else:
        got = next(
            (
                struct.unpack_from("<II", data, rel_off + s * rel_ent)[0]
                for s in range(rel_sz // rel_ent)
                if (struct.unpack_from("<II", data, rel_off + s * rel_ent)[1] >> 8) == idx
            ),
            None,
        )
        if got is not None:
            for pos in range(0, plt_sz - 8, 4):
                w0, w1, w2 = struct.unpack_from("<III", data, plt_off + pos)
                if (w0 & 0xFFFFF000) == 0xE28FC000 and (w1 & 0xFFFFF000) == 0xE28CC000 and (w2 & 0xFFFFF000) == 0xE5BCF000:
                    def rot_imm(w):
                        r, v = ((w >> 8) & 0xF) * 2, w & 0xFF
                        return ((v >> r) | (v << (32 - r))) & 0xFFFFFFFF if r else v
                    va = plt_va + pos
                    if ((va + 8 + rot_imm(w0) + rot_imm(w1) + (w2 & 0xFFF)) & 0xFFFFFFFF) == got:
                        return va
    raise RuntimeError(f"PLT entry for {sym_name} not found")


def find_exec_phdr(data, is64):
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
    """Repurpose PT_NOTE into a sorted R|X PT_LOAD at EOF."""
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


def find_u32(data, start, end, pat):
    hits, n = [], len(pat)
    for off in range(start, end - n * 4 + 1, 4):
        if all((struct.unpack_from("<I", data, off + i * 4)[0] & m) == (v & m) for i, (v, m) in enumerate(pat)):
            hits.append(off)
    return hits


def find_bytes(data, start, end, raw, step=2):
    hits, pos = [], start
    while True:
        idx = data.find(raw, pos, end)
        if idx == -1:
            return hits
        if (idx - start) % step == 0:
            hits.append(idx)
        pos = idx + 1


def unique(hits, desc):
    if len(hits) != 1:
        raise RuntimeError(f"Expected 1 match for {desc}, found {len(hits)}: {[hex(h) for h in hits]}")
    return hits[0]


def patch_gralloc_64(path):
    data = bytearray(path.read_bytes())
    ph, off0, va0, fsz, _ = find_exec_phdr(data, True)
    assert off0 == va0
    end = off0 + fsz

    sw_plt = find_plt_sym(data, "sync_wait", True)
    sw = 0
    for off in range(off0, end, 4):
        w = struct.unpack_from("<I", data, off)[0]
        if (w & 0xFC000000) == 0x94000000 and a64_bl_target(off, w) == sw_plt:
            for back in (4, 8, 12, 16):
                if struct.unpack_from("<I", data, off - back)[0] == 0x12800001:
                    struct.pack_into("<I", data, off - back, 0x5280FA01)  # mov w1, #2000
                    sw += 1
                    break
    assert sw > 0, "No 64-bit sync_wait sites"

    # NvGrDecompressPrepare: ldr x8,[x1,#0x160]; ldr x9,[x8,#0x50]; add x9,x9,#0x114; ldar w9,[x9]
    decomp = unique(
        find_u32(
            data, off0, end,
            [(0xF940B028, 0xFFFFFFFF), (0xF9402909, 0xFFFFFFFF), (0x91045129, 0xFFFFFFFF), (0x88DFFD29, 0xFFFFFFFF)],
        ),
        "NvGrDecompressPrepare (64)",
    )
    epilogue = unique(
        find_u32(data, decomp, min(decomp + 0x200, end), [(0xF94016E8, 0xFFFFFFFF), (0xF85F83A9, 0xFFFFFFFF)]),
        "NvGrDecompressPrepare epilogue (64)",
    )
    cave = (end + 3) & ~3
    helper = [
        0xB40000C8, 0xF9402909, 0xB4000089, 0x91045129, 0x88DFFD29,
        a64_branch(cave + 20, decomp + 16),
        0x12800008, 0xB9000268, 0x12800000,
        a64_branch(cave + 36, epilogue),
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
    data = bytearray(path.read_bytes())
    _, off0, va0, fsz, _ = find_exec_phdr(data, False)
    vd, end = va0 - off0, off0 + fsz

    sw_plt = find_plt_sym(data, "sync_wait", False)
    sw = 0
    for off in range(off0, end - 4, 2):
        hw1, hw2 = struct.unpack_from("<HH", data, off)
        if (hw1 & 0xF800) == 0xF000 and (hw2 & 0xD001) == 0xC000 and t2_bl_target(off + vd, hw1, hw2, True) == sw_plt:
            for back in range(2, 32, 2):
                if data[off - back : off - back + 4] == b"\x4f\xf0\xff\x31":
                    data[off - back : off - back + 4] = b"\x40\xf2\xd0\x71"  # movw r1, #2000
                    sw += 1
                    break
    assert sw > 0, "No 32-bit sync_wait sites"

    # NvGrDecompressPrepare: ldr.w r0,[r1,#0x160]; ldr r1,[r0,#0x28]; ldr.w r1,[r1,#0x114]; dmb ish
    decomp = unique(
        find_bytes(data, off0, end, bytes.fromhex("d1f86001816ad1f81411bff35b8f")),
        "NvGrDecompressPrepare (32)",
    )
    epilogue = unique(
        find_bytes(data, decomp, min(decomp + 0x140, end), bytes.fromhex("0d993a68511a04bf")),
        "NvGrDecompressPrepare epilogue (32)",
    )
    cave_va, cave_off = append_exec_load_32(data, b"\x00" * 24)
    helper = (
        bytes.fromhex("28b1816a19b1d1f81411")
        + t2_branch(cave_va + 10, decomp + vd + 10, "b")
        + bytes.fromhex("4ff0ff302060")
        + t2_branch(cave_va + 20, epilogue + vd, "b")
    )
    data[cave_off : cave_off + len(helper)] = helper
    data[decomp + 4 : decomp + 10] = t2_branch(decomp + vd + 4, cave_va, "b") + b"\x00\xbf"
    path.write_bytes(data)
    print(f"Patched {path}: {sw} sync_wait + NvGrDecompressPrepare @ 0x{decomp + vd + 4:x}")


def patch_hwc_64(path):
    data = bytearray(path.read_bytes())
    ph, off0, va0, fsz, _ = find_exec_phdr(data, True)
    assert off0 == va0
    end = off0 + fsz

    egl_mc = find_plt_sym(data, "eglMakeCurrent", True)
    gl_bind = find_plt_sym(data, "glBindFramebuffer", True)

    draw = unique(
        find_u32(
            data, off0, end,
            [(0x52823309, 0xFFFFFFFF), (0x3CE96A60, 0xFFFFFFFF), (0x52822E89, 0xFFFFFFFF), (0x3CA96A60, 0xFFFFFFFF), (0x3C834320, 0xFFFFFFFF)],
        ),
        "draw_arrays (64)",
    ) + 16
    fb = unique(
        find_u32(
            data, off0, end,
            [(0x52823309, 0xFFFFFFFF), (0x3CE96A60, 0xFFFFFFFF), (0x52822E89, 0xFFFFFFFF), (0x5282308A, 0xFFFFFFFF), (0x3CA96A60, 0xFFFFFFFF), (0x3CAA6A60, 0xFFFFFFFF)],
        ),
        "SF FB (64)",
    ) + 20
    rotate_rect = unique(
        find_u32(
            data, off0, end,
            [(0x3DC00020, 0xFFFFFFFF), (0x3D800040, 0xFFFFFFFF), (0x370000A0, 0xFFFFFFFF), (0x1E220080, 0xFFFFFFFF), (0x37080180, 0xFFFFFFFF), (0x37100240, 0xFFFFFFFF), (0xD65F03C0, 0xFFFFFFFF)],
        ),
        "rotate_rect (64)",
    )

    fb_mode = unique(
        find_u32(
            data, off0, end,
            [(0x1E270001, 0xFFFFFC1F), (0x2A010000, 0xFFE0FC00), (0xBD402060, 0xFFFFFFFF), (0x721E085F, 0xFFFFFFFF)],
        ),
        "hwc_set fb_mode (64)",
    ) + 8

    # Anchor nvhwc2_destroy_layer via string adrp+add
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
            [(0xB9419508, 0xFFFFFFFF), (0x53017D08, 0xFFFFFFFF), (0x37080088, 0xFFFFFFFF), (0x2A2803E8, 0xFFFFFFFF), (0x121F0113, 0xFFFFFFFF)],
        ),
        "nvhwc2_destroy_layer check (64)",
    ) + 8

    glc_open = unique(
        [
            o + 24
            for o in find_u32(
                data, off0, end,
                [(0x5291A800, 0xFFFFFFFF), (0x94000000, 0xFC000000), (0x14000003, 0xFFFFFFFF), (0x52800028, 0xFFFFFFFF), (0x39000EA8, 0xFFFFFFFF), (0xAA1303E0, 0xFFFFFFFF), (0x94000000, 0xFC000000)],
            )
            if a64_bl_target(o + 4, struct.unpack_from("<I", data, o + 4)[0]) == gl_bind
        ],
        "glc_open (64)",
    )
    glc_init = a64_bl_target(glc_open, struct.unpack_from("<I", data, glc_open)[0])

    c1 = (end + 3) & ~3
    c2, c3, c4 = c1 + 60, c1 + 104, c1 + 124
    c_end = c4 + 40
    assert all(b == 0 for b in data[c1:c_end]), "64-bit HWC cave not empty"
    struct.pack_into("<QQ", data, ph + 32, c_end - off0, c_end - off0)

    rot_pre = [0xA9BF7BFD, 0xF9400268, 0xB940FD00, 0x91400661, 0x91061022, 0x91066021, 0x29529103]
    h1 = rot_pre + [a64_branch(c1 + 28, rotate_rect, True), 0x3DC00040, 0xD1004042, 0x3D800040, 0xB81F405F, 0xF9400268, 0xA8C17BFD, 0xD65F03C0]
    h2 = rot_pre + [a64_branch(c2 + 28, rotate_rect, True), 0xF9400268, 0xA8C17BFD, 0xD65F03C0]
    h3 = [0xB4000063, 0xBD402060, 0xD65F03C0, 0x1E2703E0, 0xD65F03C0]
    h4 = [0xA9BF7BFD, a64_branch(c4 + 4, glc_init, True), 0xF9400260, 0xB40000A0, 0xAA1F03E1, 0xAA1F03E2, 0xAA1F03E3, a64_branch(c4 + 28, egl_mc, True), 0xA8C17BFD, 0xD65F03C0]
    for base, code in ((c1, h1), (c2, h2), (c3, h3), (c4, h4)):
        for i, insn in enumerate(code):
            struct.pack_into("<I", data, base + i * 4, insn)

    struct.pack_into("<I", data, draw, a64_branch(draw, c1, True))
    struct.pack_into("<I", data, fb, a64_branch(fb, c2, True))
    struct.pack_into("<I", data, fb_mode, a64_branch(fb_mode, c3, True))
    struct.pack_into("<I", data, destroy, a64_branch(destroy, destroy + 16))
    struct.pack_into("<I", data, glc_open, a64_branch(glc_open, c4, True))
    path.write_bytes(data)
    print(f"Patched {path}: rot=0x{rotate_rect:x} draw=0x{draw:x} fb=0x{fb:x} mode=0x{fb_mode:x} destroy=0x{destroy:x} glc=0x{glc_open:x}")


def patch_hwc_32(path):
    data = bytearray(path.read_bytes())
    _, off0, va0, fsz, _ = find_exec_phdr(data, False)
    vd, end = va0 - off0, off0 + fsz

    egl_mc = find_plt_sym(data, "eglMakeCurrent", False)
    gl_bind = find_plt_sym(data, "glBindFramebuffer", False)

    # draw_arrays & SF FB: addw rN, r4, #0xe54; vld1; addw rN, r4, #0xe34; vst1; vst1
    draw = unique(
        find_bytes(data, off0, end, bytes.fromhex("04f6546161f98f0a04f6346146f98f0a41f98f0a")),
        "draw_arrays (32)",
    ) + 16
    fb = unique(
        find_bytes(data, off0, end, bytes.fromhex("04f6546262f98f0a04f6346242f98f0a46f98f0a")),
        "SF FB (32)",
    ) + 16
    rot_site = unique(
        find_bytes(data, off0, end, bytes.fromhex("d5f8cc00009204f1240241f9ef0a")),
        "rotate_rect call (32)",
    ) + 14
    rotate_rect = t2_bl_target(rot_site + vd, *struct.unpack_from("<HH", data, rot_site))

    fb_mode = unique(
        find_bytes(data, off0, end, bytes.fromhex("0b4392ed071ab4ee401a")),
        "hwc_set fb_mode (32)",
    ) + 2

    # Anchor nvhwc2_destroy_layer via PC-relative literal pool ref
    s_va = data.index(b"nvhwc2_destroy_layer\x00")
    d_refs = []
    for off in range(off0, end - 8, 2):
        hw = struct.unpack_from("<H", data, off)[0]
        if (hw & 0xF800) == 0x4800:
            rt, pc = (hw >> 8) & 7, off + vd
            pool = ((pc + 4) & ~3) + (hw & 0xFF) * 4 - vd
            if off0 <= pool <= end - 4:
                val = struct.unpack_from("<i", data, pool)[0]
                if any(struct.unpack_from("<H", data, off + n)[0] == (0x4478 | rt) and (pc + n + 4) + val == s_va for n in (2, 4, 6)):
                    d_refs.append(off)
    d_ref = unique(d_refs, "nvhwc2_destroy_layer ref (32)")
    destroy = unique(
        find_bytes(data, max(off0, d_ref - 0x100), d_ref, bytes.fromhex("d0f81c0104ea500010b980f00204")),
        "nvhwc2_destroy_layer check (32)",
    ) + 8

    glc_hits = []
    for o in find_bytes(data, off0, end, bytes.fromhex("48f64050")):  # movw r0, #0x8d40
        hw1, hw2 = struct.unpack_from("<HH", data, o + 4)
        if (hw1 & 0xF800) == 0xF000 and (hw2 & 0xD001) == 0xC000 and t2_bl_target(o + 4 + vd, hw1, hw2, True) == gl_bind:
            if data[o + 8 : o + 16] == bytes.fromhex("01e00120e8712046"):
                glc_hits.append(o + 16)
    glc_open = unique(glc_hits, "glc_open (32)")
    glc_init = t2_bl_target(glc_open + vd, *struct.unpack_from("<HH", data, glc_open))

    # Build 4 Thumb-2 helpers in appended R|X PT_LOAD
    # Sizes: h1=50, h2=32, h3=20, h4=22 -> total 124 bytes
    cave_va, cave_off = append_exec_load_32(data, b"\x00" * 124)
    c1, c2, c3, c4 = cave_va, cave_va + 50, cave_va + 82, cave_va + 102
    rot_pre = bytes.fromhex("2fb582b0d4f800c0dcf8cc00dce91d32009204f654613246")  # 24B
    h1 = rot_pre + t2_branch(c1 + 24, rotate_rect, "bl") + bytes.fromhex("66f98f0a04f6346141f98f0a0022c4f82c2e02b02fbd")
    h2 = rot_pre + t2_branch(c2 + 24, rotate_rect, "bl") + bytes.fromhex("02b02fbd")
    h3 = bytes.fromhex("1ab192ed071a") + t2_branch(c3 + 6, fb_mode + vd + 4, "b") + bytes.fromhex("002201ee102a") + t2_branch(c3 + 16, fb_mode + vd + 4, "b")
    h4 = bytes.fromhex("10b5") + t2_branch(c4 + 2, glc_init, "bl") + bytes.fromhex("206820b1002100220023") + t2_branch(c4 + 16, egl_mc, "blx") + bytes.fromhex("10bd")
    blob = h1 + h2 + h3 + h4
    assert len(blob) == 124
    data[cave_off : cave_off + len(blob)] = blob

    data[draw : draw + 4] = t2_branch(draw + vd, c1, "bl")
    data[fb : fb + 4] = t2_branch(fb + vd, c2, "bl")
    data[fb_mode : fb_mode + 4] = t2_branch(fb_mode + vd, c3, "b")
    data[destroy : destroy + 2] = bytes.fromhex("02e0")  # b +4
    data[glc_open : glc_open + 4] = t2_branch(glc_open + vd, c4, "bl")
    path.write_bytes(data)
    print(f"Patched {path}: rot=0x{rotate_rect:x} draw=0x{draw+vd:x} fb=0x{fb+vd:x} mode=0x{fb_mode+vd:x} destroy=0x{destroy+vd:x} glc=0x{glc_open+vd:x}")


def main():
    if len(sys.argv) != 3 or sys.argv[1] not in ("gralloc64", "gralloc32", "hwc64", "hwc32"):
        sys.exit(f"Usage: {sys.argv[0]} <gralloc64|gralloc32|hwc64|hwc32> <blob_path>")
    fn = {"gralloc64": patch_gralloc_64, "gralloc32": patch_gralloc_32, "hwc64": patch_hwc_64, "hwc32": patch_hwc_32}[sys.argv[1]]
    fn(Path(sys.argv[2]))


if __name__ == "__main__":
    main()
