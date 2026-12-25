#!/usr/bin/env python3
"""Deterministic synthetic SpectorJS frame-capture generator.

The output is intentionally shaped like a SpectorJS JSON capture:
top-level canvas/context/initState/memory plus a large ``commands`` array.
It is designed to exercise every command branch used by gprof's analyzer:
glow occluders, GPU particles, blur/procedural passes, PBR variants, texture
compression/float formats, dynamic uploads, state redundancy, and 16/32-bit
index buffers.

Usage:
    python3 tools/gen_capture.py --out fixtures/synthetic.json --commands 120000 --seed 7 --gz
"""

from __future__ import annotations

import argparse
import base64
import gzip
import json
import random
import shutil
import struct
import sys
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence

CANVAS_W = 1920
CANVAS_H = 1080
DEFAULT_COMMANDS = 120_000
DEFAULT_SEED = 7

# 20x20 RGBA PNG previews are roughly 2.4 KB base64 each. The preview is
# repeated for uniform.texture and VisualState, which is the main payload
# driver and keeps the default 120k-command capture in the 100-150 MB range.
VISUAL_DIM = 20

# GL constants used by the capture and by gprof's parser.
GL_TRIANGLES = 4
GL_POINTS = 0
GL_UNSIGNED_SHORT = 0x1403  # 5123
GL_UNSIGNED_INT = 0x1405  # 5125
GL_TEXTURE_2D = 3553
GL_ARRAY_BUFFER = 34962
GL_ELEMENT_ARRAY_BUFFER = 34963
GL_TRANSFORM_FEEDBACK_BUFFER = 35882
GL_FRAMEBUFFER = 36160
GL_BLEND = 3042
GL_CULL_FACE = 2884
GL_DEPTH_TEST = 2929
GL_SCISSOR_TEST = 3089
GL_TEXTURE0 = 33984

ST_SCENE = ["Scene._renderForCamera (babylon.js:11)", "Engine._renderFrame (babylon.js:12)"]
ST_MESH = ["Mesh._draw (babylon.js:1)", "Scene._renderForCamera (babylon.js:11)"]
ST_MESH_SCENE = ["Mesh._draw (babylon.js:1)", "Scene._renderForCamera (babylon.js:11)", "Engine._renderFrame (babylon.js:12)"]
ST_GLOW = ["Mesh._draw (babylon.js:1)", "ThinGlowLayer._render (babylon.js:2)"]
ST_GLOW_LAYER = ["ThinGlowLayer._render (babylon.js:2)", "Mesh._draw (babylon.js:1)"]
ST_PARTICLE = ["ParticleSystem._update (babylon.js:30)", "Scene._renderForCamera (babylon.js:11)"]
ST_PARTICLE_RENDER = ["ParticleSystem.render (babylon.js:31)", "Scene._renderForCamera (babylon.js:11)"]
ST_PROC = ["ProceduralTexture.render (babylon.js:10)", "Scene._renderForCamera (babylon.js:11)"]
ST_PROC_UPLOAD = ["ProceduralTexture._update (babylon.js:10)", "Scene._renderForCamera (babylon.js:11)"]
ST_UI = ["Layer._render (babylon.js:50)", "Scene._renderForCamera (babylon.js:11)"]
ST_BUFFER = ["DThinInstanceManager.update (babylon.js:60)", "Mesh._draw (babylon.js:1)"]
ST_ENGINE_LOAD = ["Engine._loadTexture (babylon.js:40)"]
ST_ENGINE_MATRIX = ["Engine.setMatrices (babylon.js:3)", "Scene._renderForCamera (babylon.js:11)"]

FBO_INFO: dict[str, tuple[int, str] | None] = {
    "Default Backbuffer": None,
    "VATFBO": (201, "VATFBO"),
    "GlowFBO": (202, "GlowFBO"),
    "BlurFBO_A": (203, "BlurFBO_A"),
    "BlurFBO_B": (204, "BlurFBO_B"),
    "ParticleFBO": (205, "ParticleFBO"),
}

ROLE_SAMPLER = {
    "albedo": "albedoSampler",
    "diffuse": "diffuseSampler",
    "normal": "normalSampler",
    "emissive": "emissiveSampler",
    "vat": "vatSampler",
    "bone": "boneSampler",
    "data": "dataSampler",
    "blur": "blurSampler",
    "depth": "depthSampler",
    "sky": "skySampler",
    "single": "diffuseSampler",
}


@dataclass(frozen=True)
class TextureSpec:
    id: int
    width: int
    height: int
    format: int
    internal_format: int
    type: int
    length: int
    is_compressed: bool
    target: str
    role: str
    visual: str


@dataclass(frozen=True)
class ProgramSpec:
    id: int
    name: str
    defines: tuple[str, ...]
    shaders: tuple[dict[str, str], ...]
    locations: dict[str, int]


def png_visual(seed: int, tex_id: int, dim: int = VISUAL_DIM) -> str:
    """Return a deterministic, valid PNG data URL for a texture preview."""
    rng = random.Random((seed * 1_000_003) ^ (tex_id * 2654435761) ^ 0x5EED1234)
    rows = bytearray()
    for y in range(dim):
        rows.append(0)  # PNG filter: None
        for x in range(dim):
            # Smooth-ish gradient plus deterministic noise: valid RGBA pixels
            # with enough entropy to look like a real preview thumbnail.
            rows.extend(
                (
                    (x * 13 + y * 7 + rng.randrange(48)) & 0xFF,
                    (y * 17 + x * 3 + rng.randrange(48)) & 0xFF,
                    ((x ^ y) * 11 + rng.randrange(48)) & 0xFF,
                    255,
                )
            )
    raw = bytes(rows)

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    png = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", dim, dim, 8, 6, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw, 6))
        + chunk(b"IEND", b"")
    )
    return "data:image/png;base64," + base64.b64encode(png).decode("ascii")


def calc_base_bytes(width: int, height: int, internal_format: int, gl_type: int, target: str) -> int:
    """Base level byte size matching gprof's texture memory model."""
    faces = 6 if target == "TEXTURE_CUBE_MAP" else 1
    if internal_format == 37492:  # COMPRESSED_RGB8_ETC2, 8 bytes / 4x4 block
        return ((width + 3) // 4) * ((height + 3) // 4) * 8 * faces
    if internal_format == 37808:  # COMPRESSED_RGBA_ASTC_4x4_KHR, 16 bytes / block
        return ((width + 3) // 4) * ((height + 3) // 4) * 16 * faces
    bpp = {
        34836: 16,  # RGBA32F
        34842: 8,  # RGBA16F
        33326: 4,  # R32F
        35056: 4,  # DEPTH24_STENCIL8
        6408: 4,  # RGBA8
        6403: 1,  # RED / R32F base format
    }.get(internal_format)
    if bpp is not None:
        return width * height * bpp * faces
    # Fallback matching format/type: RGBA + float/byte.
    components = {6408: 4, 6407: 3, 6403: 1, 34041: 2}.get(internal_format, 4)
    size = {5126: 4, 5131: 2, 5121: 1, 5123: 2}.get(gl_type, 1)
    return width * height * components * size * faces


def build_textures(seed: int) -> tuple[list[TextureSpec], dict[int, TextureSpec]]:
    specs: list[TextureSpec] = []

    def add(
        role: str,
        width: int,
        height: int,
        internal: int,
        fmt: int | None = None,
        typ: int | None = None,
        *,
        compressed: bool = False,
        target: str = "TEXTURE_2D",
        length: int | None = None,
    ) -> TextureSpec:
        tid = len(specs) + 1
        if fmt is None:
            fmt = internal
        if typ is None:
            typ = 0 if compressed else 5121
        base = calc_base_bytes(width, height, internal, typ, target)
        spec = TextureSpec(
            id=tid,
            width=width,
            height=height,
            format=fmt,
            internal_format=internal,
            type=typ,
            length=base if length is None else length,
            is_compressed=compressed,
            target=target,
            role=role,
            visual=png_visual(seed, tid),
        )
        specs.append(spec)
        return spec

    # Uncompressed RGBA8 color/material textures across the 256..8192 range.
    add("albedo", 8192, 8192, 6408, 6408, 5121)
    add("albedo", 4096, 4096, 6408, 6408, 5121)
    add("diffuse", 4096, 4096, 6408, 6408, 5121)
    add("diffuse", 2048, 2048, 6408, 6408, 5121)
    add("albedo", 2048, 2048, 6408, 6408, 5121)
    add("emissive", 2048, 2048, 6408, 6408, 5121)
    add("albedo", 1024, 1024, 6408, 6408, 5121)
    add("normal", 1024, 1024, 6408, 6408, 5121)
    add("albedo", 512, 512, 6408, 6408, 5121)
    add("diffuse", 256, 256, 6408, 6408, 5121)
    add("normal", 256, 256, 6408, 6408, 5121)
    add("albedo", 1536, 1024, 6408, 6408, 5121)  # NPOT
    add("diffuse", 1000, 700, 6408, 6408, 5121)  # NPOT
    add("normal", 300, 180, 6408, 6408, 5121)  # NPOT
    add("albedo", 600, 600, 6408, 6408, 5121)  # NPOT
    add("single", 2048, 2048, 6408, 6408, 5121)  # bound by exactly one draw
    add("emissive", 4096, 4096, 6408, 6408, 5121)

    # Block-compressed textures: 37492 ETC2 RGB8 and 37808 ASTC 4x4.
    add("albedo", 2048, 2048, 37492, 37492, 0, compressed=True)
    add("albedo", 1024, 1024, 37492, 37492, 0, compressed=True)
    add("diffuse", 4096, 4096, 37808, 37808, 0, compressed=True)
    add("normal", 1024, 1024, 37808, 37808, 0, compressed=True)
    add("albedo", 512, 512, 37492, 37492, 0, compressed=True)
    add("emissive", 2048, 2048, 37808, 37808, 0, compressed=True)

    # Float / half-float data and animation textures, including 1xN / Nx1.
    add("vat", 2048, 2048, 34836, 6408, 5126)  # RGBA32F, 64 MB (+ mip pyramid if not exact)
    add("vat", 1024, 1024, 34836, 6408, 5126)
    add("vat", 1024, 1024, 34842, 6408, 5131)  # RGBA16F
    add("bone", 512, 512, 34842, 6408, 5131)
    add("data", 1, 16384, 33326, 6403, 5126)  # 1xN R32F data/LUT texture
    add("vat", 16384, 1, 34836, 6408, 5126)  # Nx1 RGBA32F data texture
    add("data", 1, 4096, 34842, 6408, 5131)  # 1xN RGBA16F data texture
    add("data", 1, 256, 6408, 6408, 5121)  # 1xN RGBA8 LUT
    add("bone", 256, 256, 34836, 6408, 5126)

    # Render-target textures, including a depth attachment and an NPOT size.
    add("blur", 1920, 1080, 6408, 6408, 5121)
    add("blur", 1920, 1080, 6408, 6408, 5121)
    add("blur", 960, 540, 6408, 6408, 5121)
    add("depth", 1920, 1080, 35056, 34041, 34042)  # DEPTH24_STENCIL8
    add("blur", 512, 512, 6408, 6408, 5121)

    # Cubemaps and additional NPOT / oversized color targets.
    add("sky", 1024, 1024, 6408, 6408, 5121, target="TEXTURE_CUBE_MAP")
    add("sky", 256, 256, 6408, 6408, 5121, target="TEXTURE_CUBE_MAP")
    add("diffuse", 2048, 1000, 6408, 6408, 5121)  # NPOT
    add("albedo", 3840, 2160, 6408, 6408, 5121)  # NPOT
    add("albedo", 8192, 4096, 6408, 6408, 5121)

    return specs, {s.id: s for s in specs}


def build_programs() -> tuple[list[ProgramSpec], dict[int, ProgramSpec]]:
    def source(name: str, defines: Sequence[str], stage: str) -> str:
        lines = [f"#define SHADER_NAME {name}"]
        if stage == "vertex":
            lines.extend(defines)
            lines.extend(
                [
                    "precision highp float;",
                    "attribute vec3 position;",
                    "attribute vec3 normal;",
                    "attribute vec2 uv;",
                    "uniform mat4 world;",
                    "uniform mat4 viewProjection;",
                    "varying vec3 vWorldPos;",
                    "void main() {",
                    "  vec4 wp = world * vec4(position, 1.0);",
                    "  vWorldPos = wp.xyz;",
                    "  gl_Position = viewProjection * wp;",
                    "}",
                ]
            )
        else:
            lines.extend(
                [
                    "precision highp float;",
                    "varying vec3 vWorldPos;",
                    "out vec4 outColor;",
                    "void main() {",
                    "  outColor = vec4(normalize(vWorldPos + vec3(0.5, 0.75, 1.0)), 1.0);",
                    "}",
                ]
            )
        return "\n".join(lines)

    def mk(pid: int, name: str, defines: Sequence[str]) -> ProgramSpec:
        return ProgramSpec(
            id=pid,
            name=name,
            defines=tuple(defines),
            shaders=(
                {"type": "vertex", "source": source(name, defines, "vertex")},
                {"type": "fragment", "source": source(name + "Fragment", (), "fragment")},
            ),
            locations={},
        )

    pbr_common_base = ("#define PBR", "#define ALBEDODIRECTUV")
    programs = [
        mk(1, "glowMapGeneration", ("#define GLOW_LAYER", "#define EMISSIVE")),
        mk(2, "gpuUpdateParticles", ("#define GPU_PARTICLES", "#define TRANSFORM_FEEDBACK")),
        mk(3, "gpuRenderParticles", ("#define GPU_PARTICLES", "#define BILLBOARD")),
        mk(4, "kernelBlur", ("#define KERNEL_BLUR", "#define POST_PROCESS")),
        mk(5, "proceduralVat", ("#define PROCEDURAL_TEXTURE", "#define GPU_VAT_PALETTE")),
        mk(6, "pbrStandard", pbr_common_base + ("#define ROUGHNESSSTOREINMETALMAPGREEN",)),
        mk(7, "pbrStandard", pbr_common_base + ("#define VERTEX_PULLING_INDEX_BUFFER_32BITS",)),
        mk(8, "pbrStandard", pbr_common_base + ("#define ROUGHNESSSTOREINMETALMAPALPHA",)),
        mk(9, "pbrStandard", pbr_common_base + ("#define ALPHATESTVALUE 0.4",)),
        mk(10, "pbrVat", pbr_common_base + ("#define GPU_VAT_PALETTE",)),
        mk(11, "pbrOverlay", pbr_common_base + ("#define UV2",)),
        mk(12, "layerUI", ("#define UI_LAYER",)),
        mk(13, "pbrAlpha", pbr_common_base + ("#define ALPHATESTVALUE 0.05",)),
    ]
    out: list[ProgramSpec] = []
    for prog in programs:
        loc = 1000 * prog.id + 1
        locs: dict[str, int] = {}
        for name in (
            "world",
            "viewProjection",
            "glowColor",
            "tintColor",
            "lightDirection",
            "time",
            "albedoSampler",
            "diffuseSampler",
            "normalSampler",
            "emissiveSampler",
            "vatSampler",
            "boneSampler",
            "dataSampler",
            "blurSampler",
            "kernelSampler",
            "depthSampler",
            "skySampler",
            "velocitySampler",
            "particleSampler",
        ):
            locs[name] = loc
            loc += 1
        out.append(ProgramSpec(prog.id, prog.name, prog.defines, prog.shaders, locs))
    return out, {p.id: p for p in out}


def compact_num(value: float) -> int | float:
    """Keep integral channels as JSON integers (e.g. glowColor [0,0,0,1])."""
    f = float(value)
    if f.is_integer():
        return int(f)
    return round(f, 5)


def world_matrix(pos: Sequence[float]) -> list[float]:
    x, y, z = (round(float(v), 4) for v in pos)
    return [1.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0, x, y, z, 1.0]


def view_projection_matrix(seed: int) -> list[float]:
    rng = random.Random(seed ^ 0x51A7E)
    return [round(rng.uniform(-0.1, 0.1), 4) for _ in range(16)]


GEOMETRIES: dict[str, dict[str, Any]] = {
    # PBR geometry profiles. Repeated draws with the same profile/program/pass
    # become instancing candidates; both 16-bit and 32-bit index buffers appear.
    "pbr_a": {"vertex_bytes": 131072, "vbuf": 11, "ebuf": 12, "vao": 21, "mode": GL_TRIANGLES, "count": 24000, "index_type": GL_UNSIGNED_SHORT, "offset": 0},
    "pbr_b": {"vertex_bytes": 196608, "vbuf": 13, "ebuf": 14, "vao": 22, "mode": GL_TRIANGLES, "count": 30000, "index_type": GL_UNSIGNED_SHORT, "offset": 0},
    "pbr_c": {"vertex_bytes": 2097152, "vbuf": 15, "ebuf": 16, "vao": 23, "mode": GL_TRIANGLES, "count": 90000, "index_type": GL_UNSIGNED_INT, "offset": 0},
    "pbr_d": {"vertex_bytes": 262144, "vbuf": 17, "ebuf": 18, "vao": 24, "mode": GL_TRIANGLES, "count": 45000, "index_type": GL_UNSIGNED_SHORT, "offset": 0},
    "pbr_e": {"vertex_bytes": 1048576, "vbuf": 19, "ebuf": 20, "vao": 25, "mode": GL_TRIANGLES, "count": 120000, "index_type": GL_UNSIGNED_INT, "offset": 0},
    "instanced": {"vertex_bytes": 65536, "vbuf": 31, "ebuf": 32, "vao": 33, "mode": GL_TRIANGLES, "count": 1800, "index_type": GL_UNSIGNED_SHORT, "offset": 0, "instances": 16},
    "quad": {"vertex_bytes": 72, "vbuf": 35, "ebuf": 36, "vao": 37, "mode": GL_TRIANGLES, "count": 6, "first": 0, "index_type": None, "offset": 0},
    "points": {"vertex_bytes": 786432, "vbuf": 41, "ebuf": 42, "vao": 43, "mode": GL_POINTS, "count": 65536, "first": 0, "index_type": None, "offset": 0},
    "particle_render": {"vertex_bytes": 144, "vbuf": 45, "ebuf": 46, "vao": 47, "mode": GL_TRIANGLES, "count": 6, "first": 0, "instances": 20000, "index_type": None, "offset": 0},
    "ui_quad": {"vertex_bytes": 72, "vbuf": 51, "ebuf": 52, "vao": 53, "mode": GL_TRIANGLES, "count": 6, "first": 0, "index_type": None, "offset": 0},
}


class Builder:
    def __init__(self, seed: int, textures: list[TextureSpec], programs: list[ProgramSpec]):
        self.seed = seed
        self.rng = random.Random(seed)
        self.specs = textures
        self.tex: dict[int, TextureSpec] = {s.id: s for s in textures}
        self.programs = programs
        self.by_id: dict[int, ProgramSpec] = {p.id: p for p in programs}
        self.cmds: list[dict[str, Any]] = []
        self.fbo = "Default Backbuffer"
        self.viewport = (0, 0, CANVAS_W, CANVAS_H)
        self.depth_mask = True
        self.depth_test = True
        self.blend = False
        self.cull = False
        self.scissor_enabled = False
        self.scissor_rect = (0, 0, CANVAS_W, CANVAS_H)
        self.vao: int | None = None
        self.program: ProgramSpec | None = None
        self.unit = 0
        self.bound: dict[int, TextureSpec] = {}
        self.tex_full_cache: dict[int, dict[str, Any]] = {}
        self.tex_tag_cache: dict[int, dict[str, Any]] = {}
        self.tex_image_emitted: set[int] = set()

    # ---- low-level helpers -------------------------------------------------
    def take(self) -> list[dict[str, Any]]:
        out = self.cmds
        self.cmds = []
        return out

    def tex_full(self, spec: TextureSpec) -> dict[str, Any]:
        cached = self.tex_full_cache.get(spec.id)
        if cached is None:
            cached = {
                "__SPECTOR_Object_TAG": {
                    "typeName": "WebGLTexture",
                    "id": spec.id,
                    "displayText": f"Texture_{spec.id}",
                },
                "__SPECTOR_Object_CustomData": {
                    "width": spec.width,
                    "height": spec.height,
                    "format": spec.format,
                    "internalFormat": spec.internal_format,
                    "type": spec.type,
                    "length": spec.length,
                    "isCompressed": spec.is_compressed,
                    "target": spec.target,
                },
                "visual": spec.visual,
            }
            self.tex_full_cache[spec.id] = cached
        return cached

    def tex_tag(self, spec: TextureSpec) -> dict[str, Any]:
        cached = self.tex_tag_cache.get(spec.id)
        if cached is None:
            cached = {
                "__SPECTOR_Object_TAG": {
                    "typeName": "WebGLTexture",
                    "id": spec.id,
                    "displayText": f"Texture_{spec.id}",
                }
            }
            self.tex_tag_cache[spec.id] = cached
        return cached

    @staticmethod
    def tag(type_name: str, obj_id: int, display: str | None = None) -> dict[str, Any]:
        tag: dict[str, Any] = {"typeName": type_name, "id": obj_id}
        if display is not None:
            tag["displayText"] = display
        return {"__SPECTOR_Object_TAG": tag}

    @staticmethod
    def fbo_tag(name: str) -> dict[str, Any] | None:
        info = FBO_INFO.get(name)
        if info is None:
            return None
        return Builder.tag("WebGLFramebuffer", info[0], info[1])

    def loc(self, prog: ProgramSpec, name: str) -> dict[str, Any]:
        return self.tag("WebGLUniformLocation", prog.locations[name])

    def emit(self, name: str, args: list[Any], stack: Sequence[str], text: str | None = None) -> None:
        cmd: dict[str, Any] = {
            "name": name,
            "commandArguments": list(args),
            "stackTrace": list(stack),
        }
        if text is not None:
            cmd["text"] = text
        self.cmds.append(cmd)

    # ---- state commands ----------------------------------------------------
    def bind_framebuffer(self, name: str, stack: Sequence[str] = ST_SCENE) -> None:
        info = FBO_INFO.get(name)
        if info is None:
            arg: Any = None
        else:
            arg = self.tag("WebGLFramebuffer", info[0], info[1])
        self.emit("bindFramebuffer", [GL_FRAMEBUFFER, arg], stack)
        self.fbo = name

    def viewport_cmd(self, width: int = CANVAS_W, height: int = CANVAS_H, x: int = 0, y: int = 0, stack: Sequence[str] = ST_SCENE) -> None:
        self.emit("viewport", [x, y, width, height], stack)
        self.viewport = (x, y, width, height)

    def enable(self, cap: int, stack: Sequence[str] = ST_SCENE) -> None:
        self.emit("enable", [cap], stack)
        if cap == GL_BLEND:
            self.blend = True
        elif cap == GL_CULL_FACE:
            self.cull = True
        elif cap == GL_DEPTH_TEST:
            self.depth_test = True
        elif cap == GL_SCISSOR_TEST:
            self.scissor_enabled = True

    def disable(self, cap: int, stack: Sequence[str] = ST_SCENE) -> None:
        self.emit("disable", [cap], stack)
        if cap == GL_BLEND:
            self.blend = False
        elif cap == GL_CULL_FACE:
            self.cull = False
        elif cap == GL_DEPTH_TEST:
            self.depth_test = False
        elif cap == GL_SCISSOR_TEST:
            self.scissor_enabled = False

    def depth_mask_cmd(self, val: bool, stack: Sequence[str] = ST_MESH) -> None:
        self.emit("depthMask", [bool(val)], stack)
        self.depth_mask = bool(val)

    def color_mask_cmd(self, r: bool, g: bool, b: bool, a: bool, stack: Sequence[str] = ST_MESH) -> None:
        self.emit("colorMask", [bool(r), bool(g), bool(b), bool(a)], stack)

    def scissor_cmd(self, x: int, y: int, w: int, h: int, stack: Sequence[str] = ST_SCENE) -> None:
        self.emit("scissor", [x, y, w, h], stack)
        self.scissor_rect = (x, y, w, h)

    def active_texture(self, unit: int, stack: Sequence[str] = ST_MESH) -> None:
        self.emit("activeTexture", [GL_TEXTURE0 + unit], stack)
        self.unit = unit

    def bind_texture(self, spec: TextureSpec, stack: Sequence[str] = ST_MESH) -> None:
        self.emit("bindTexture", [GL_TEXTURE_2D, self.tex_tag(spec)], stack)
        self.bound[self.unit] = spec

    def bind_texture_unit(self, unit: int, spec: TextureSpec, stack: Sequence[str] = ST_MESH) -> None:
        self.active_texture(unit, stack)
        self.bind_texture(spec, stack)

    def bind_vertex_array(self, vao: int, stack: Sequence[str] = ST_MESH) -> None:
        self.emit("bindVertexArray", [self.tag("WebGLVertexArrayObject", vao)], stack)
        self.vao = vao

    def bind_buffer(self, target: int, buf: int, stack: Sequence[str] = ST_MESH) -> None:
        self.emit("bindBuffer", [target, self.tag("WebGLBuffer", buf)], stack)

    def use_program(self, prog: ProgramSpec, stack: Sequence[str] = ST_MESH) -> None:
        self.emit("useProgram", [self.tag("WebGLProgram", prog.id)], stack)
        self.program = prog

    def buffer_data(self, target: int, size_bytes: int, usage: int = 35044, stack: Sequence[str] = ST_BUFFER) -> None:
        # Spector-style summary text is what gprof's parser reads for large buffers.
        tname = {GL_ARRAY_BUFFER: "ARRAY_BUFFER", GL_ELEMENT_ARRAY_BUFFER: "ELEMENT_ARRAY_BUFFER", GL_TRANSFORM_FEEDBACK_BUFFER: "TRANSFORM_FEEDBACK_BUFFER"}.get(target, f"0x{target:X}")
        self.emit(
            "bufferData",
            [target, [0.0, 0.0, 0.0, 0.0], usage],
            stack,
            text=f"bufferData({tname}, [..({max(1, size_bytes // 4)})..], STATIC_DRAW)",
        )

    def buffer_sub_data(self, target: int, offset: int, values: Sequence[float], stack: Sequence[str] = ST_BUFFER) -> None:
        vals = [round(float(v), 5) for v in values]
        self.emit("bufferSubData", [target, int(offset), vals], stack)

    def tex_image_2d(self, spec: TextureSpec, stack: Sequence[str] = ST_ENGINE_LOAD) -> None:
        self.emit(
            "texImage2D",
            [GL_TEXTURE_2D, 0, spec.internal_format, spec.width, spec.height, 0, spec.format, spec.type, self.tex_full(spec)],
            stack,
            text=f"texImage2D(TEXTURE_2D, {spec.width}x{spec.height}, internalFormat={spec.internal_format})",
        )
        self.tex_image_emitted.add(spec.id)

    def tex_sub_image_2d(self, spec: TextureSpec, x: int = 0, y: int = 0, width: int | None = None, height: int | None = None, stack: Sequence[str] = ST_PROC_UPLOAD) -> None:
        w = spec.width if width is None else width
        h = spec.height if height is None else height
        # Real WebGL2 argument order: target, level, xoffset, yoffset, width, height, format, type, data.
        self.emit(
            "texSubImage2D",
            [GL_TEXTURE_2D, 0, x, y, w, h, spec.format, spec.type, self.tex_tag(spec)],
            stack,
            text=f"texSubImage2D(TEXTURE_2D, {x},{y}, {w}x{h})",
        )

    def uniform_matrix4fv(self, prog: ProgramSpec, name: str, matrix: Sequence[float], stack: Sequence[str] = ST_MESH_SCENE) -> None:
        self.emit("uniformMatrix4fv", [self.loc(prog, name), [round(float(v), 5) for v in matrix]], stack)

    def uniform4f(self, prog: ProgramSpec, name: str, values: Sequence[float], stack: Sequence[str] = ST_MESH) -> None:
        self.emit("uniform4f", [self.loc(prog, name)] + [compact_num(v) for v in values], stack)

    def uniform1i(self, prog: ProgramSpec, name: str, value: int, stack: Sequence[str] = ST_MESH) -> None:
        self.emit("uniform1i", [self.loc(prog, name), int(value)], stack)

    def uniform3fv(self, prog: ProgramSpec, name: str, values: Sequence[float], stack: Sequence[str] = ST_MESH) -> None:
        self.emit("uniform3fv", [self.loc(prog, name), [round(float(v), 5) for v in values]], stack)

    # ---- draw emission -----------------------------------------------------
    def draw(
        self,
        *,
        draw_name: str,
        program: ProgramSpec,
        geometry: dict[str, Any],
        samplers: Sequence[TextureSpec],
        sampler_names: Sequence[str] | None = None,
        stack: Sequence[str] = ST_MESH,
        world_pos: Sequence[float] = (0.0, 0.0, 0.0),
        glow_color: Sequence[float] | None = None,
        tint: Sequence[float] = (0.1, 0.2, 0.3, 1.0),
        state_level: int = 1,
        duplicate_matrix: bool = False,
        force_blend: bool | None = None,
        tf_id: int | None = None,
        count_override: int | None = None,
        instances_override: int | None = None,
        light_dir: Sequence[float] = (0.3, 0.8, 0.5),
    ) -> None:
        geom = dict(geometry)
        count = int(geom["count"] if count_override is None else count_override)
        mode = int(geom["mode"])
        index_type = geom.get("index_type")
        offset = int(geom.get("offset", 0))
        first = int(geom.get("first", 0))
        instances = int(geom.get("instances", 1) if instances_override is None else instances_override)
        if draw_name == "drawElements":
            args = [mode, count, int(index_type), offset]
        elif draw_name == "drawElementsInstanced":
            args = [mode, count, int(index_type), offset, instances]
        elif draw_name == "drawArrays":
            args = [mode, first, count]
        elif draw_name == "drawArraysInstanced":
            args = [mode, first, count, instances]
        else:
            raise ValueError(f"unsupported draw command {draw_name}")

        # Bind every sampler texture to units 0..N-1. Doing this per draw also
        # produces realistic redundant bindTexture calls in the audit output.
        names = list(sampler_names) if sampler_names is not None else [ROLE_SAMPLER[s.role] for s in samplers]
        if len(names) != len(samplers):
            raise ValueError("sampler_names length mismatch")
        for unit, spec in enumerate(samplers):
            self.bind_texture_unit(unit, spec, stack)

        # State traffic. gprof reconstructs blend/depth/VAO/buffer state from it.
        if state_level >= 2:
            self.bind_vertex_array(int(geom["vao"]), stack)
            self.bind_buffer(GL_ARRAY_BUFFER, int(geom["vbuf"]), stack)
            if draw_name.startswith("drawElements"):
                self.bind_buffer(GL_ELEMENT_ARRAY_BUFFER, int(geom["ebuf"]), stack)
            self.depth_mask_cmd(self.depth_mask, stack)
            self.color_mask_cmd(True, True, True, True, stack)
            if self.rng.random() < 0.20:
                self.scissor_cmd(0, 0, CANVAS_W, CANVAS_H, stack)
        elif state_level == 1:
            self.bind_vertex_array(int(geom["vao"]), stack)
            self.bind_buffer(GL_ARRAY_BUFFER, int(geom["vbuf"]), stack)
            self.depth_mask_cmd(self.depth_mask, stack)

        if force_blend is not None:
            if force_blend:
                self.enable(GL_BLEND, stack)
            else:
                self.disable(GL_BLEND, stack)

        self.use_program(program, stack)

        world = world_matrix(world_pos)
        stack_is_engine = self.rng.random() < 0.14
        ustack = ST_ENGINE_MATRIX if stack_is_engine else stack
        self.uniform_matrix4fv(program, "world", world, ustack)
        if duplicate_matrix:
            self.uniform_matrix4fv(program, "world", world, ustack)

        api_glow = glow_color is not None
        if api_glow:
            self.uniform4f(program, "glowColor", glow_color, stack)
        else:
            self.uniform4f(program, "tintColor", tint, stack)

        for unit, name in enumerate(names):
            self.uniform1i(program, name, unit, stack)
        self.uniform3fv(program, "lightDirection", light_dir, stack)

        # ---- DrawCall payload ---------------------------------------------
        uniforms: list[dict[str, Any]] = []
        if glow_color is not None:
            uniforms.append({"name": "glowColor", "type": "vec4", "value": [compact_num(v) for v in glow_color]})
        uniforms.append({"name": "world", "type": "mat4", "value": world})
        uniforms.append({"name": "viewProjection", "type": "mat4", "value": view_projection_matrix(self.seed)})
        uniforms.append({"name": "tintColor", "type": "vec4", "value": [round(float(v), 5) for v in tint]})
        uniforms.append({"name": "lightDirection", "type": "vec3", "value": [round(float(v), 5) for v in light_dir]})
        uniforms.append({"name": "time", "type": "float", "value": round(self.rng.random() * 1000.0, 3)})
        for unit, (spec, name) in enumerate(zip(samplers, names)):
            uniforms.append(
                {
                    "name": name,
                    "type": "SAMPLER_2D",
                    "value": unit,
                    "texture": self.tex_full(spec),
                }
            )

        buffer_tag = lambda buf_id: self.tag("WebGLBuffer", buf_id)
        attributes = [
            {"name": "position", "bufferLength": int(geom["vertex_bytes"]), "bufferBinding": buffer_tag(int(geom["vbuf"]))},
            {"name": "normal", "bufferLength": int(geom["vertex_bytes"]), "bufferBinding": buffer_tag(int(geom["vbuf"]))},
            {"name": "uv", "bufferLength": int(geom["vertex_bytes"]) // 2, "bufferBinding": buffer_tag(int(geom["vbuf"]))},
        ]
        is_indexed = draw_name.startswith("drawElements")
        element_array: dict[str, Any] | None = None
        if is_indexed and index_type is not None:
            element_array = {
                "__SPECTOR_Object_TAG": {
                    "typeName": "WebGLBuffer",
                    "id": int(geom["ebuf"]),
                    "displayText": f"ElementBuffer_{int(geom['ebuf'])}",
                },
                "type": int(index_type),
                "length": count * (4 if int(index_type) == GL_UNSIGNED_INT else 2),
            }
        tf_list: list[dict[str, Any]] = []
        if tf_id is not None:
            tf_list.append(self.tag("WebGLTransformFeedback", tf_id, f"ParticleTransformFeedback_{tf_id}"))
        uniform_blocks: list[dict[str, Any]] = []
        if "pbr" in program.name.lower():
            uniform_blocks.append({"name": "SceneUniforms", "binding": 0, "dataSize": 1024})

        draw_call = {
            "shaders": list(program.shaders),
            "uniforms": uniforms,
            "attributes": attributes,
            "elementArray": element_array,
            "frameBuffer": self.fbo_tag(self.fbo),
            "programStatus": {"linkStatus": True, "validateStatus": True, "isValid": True},
            "transformFeedbacks": tf_list,
            "uniformBlocks": uniform_blocks,
        }
        visual_state = {
            "fbo": self.fbo,
            "viewport": list(self.viewport),
            "blend": self.blend,
            "depthMask": self.depth_mask,
            "scissor": {"enabled": self.scissor_enabled, "box": list(self.scissor_rect)},
            "textures": [self.tex_full(s) for s in samplers],
        }

        if is_indexed:
            itype = "UNSIGNED_INT" if int(index_type) == GL_UNSIGNED_INT else "UNSIGNED_SHORT"
            dtext = f"{draw_name}(TRIANGLES, {count}, {itype}, {offset})"
            if draw_name.endswith("Instanced"):
                dtext = f"{draw_name}(TRIANGLES, {count}, {itype}, {offset}, instances={instances})"
        else:
            prim = "POINTS" if mode == GL_POINTS else "TRIANGLES"
            dtext = f"{draw_name}({prim}, first={first}, count={count})"
            if draw_name.endswith("Instanced"):
                dtext += f", instances={instances}"

        self.cmds.append(
            {
                "name": draw_name,
                "commandArguments": args,
                "stackTrace": list(stack),
                "text": dtext,
                "DrawCall": draw_call,
                "VisualState": visual_state,
            }
        )


def pick(rng: random.Random, items: Sequence[Any]) -> Any:
    return items[rng.randrange(len(items))]


def ids(specs: Iterable[TextureSpec]) -> list[int]:
    return [s.id for s in specs]


def build_prefix(b: Builder) -> list[dict[str, Any]]:
    """Explicit feature-showcase prefix covering every command/branch."""
    tex = b.tex
    P = b.by_id

    # ---- initial state + buffer commands -------------------------------
    b.bind_framebuffer("Default Backbuffer")  # redundant: already default
    b.enable(GL_BLEND)
    b.disable(GL_BLEND)
    b.enable(GL_CULL_FACE)
    b.disable(GL_CULL_FACE)
    b.enable(GL_CULL_FACE)  # cull enabled for main geometry
    b.enable(GL_DEPTH_TEST)  # redundant: initialized true
    b.disable(GL_DEPTH_TEST)
    b.enable(GL_DEPTH_TEST)
    b.enable(GL_SCISSOR_TEST)
    b.scissor_cmd(0, 0, CANVAS_W, CANVAS_H)
    b.disable(GL_SCISSOR_TEST)
    b.depth_mask_cmd(True)  # redundant: initialized true
    b.color_mask_cmd(True, True, True, True)  # redundant: initialized true
    b.bind_vertex_array(31)
    b.bind_buffer(GL_ARRAY_BUFFER, 100)
    b.bind_buffer(GL_ELEMENT_ARRAY_BUFFER, 101)
    b.buffer_data(GL_ARRAY_BUFFER, 4096, 35044, ST_BUFFER)
    b.buffer_data(GL_ELEMENT_ARRAY_BUFFER, 2048, 35044, ST_BUFFER)
    b.buffer_data(GL_TRANSFORM_FEEDBACK_BUFFER, 8192, 35048, ST_BUFFER)
    dyn = [round(0.1 * i, 3) for i in range(16)]
    b.buffer_sub_data(GL_ARRAY_BUFFER, 0, dyn, ST_BUFFER)
    b.buffer_sub_data(GL_ARRAY_BUFFER, 0, dyn, ST_BUFFER)  # exact duplicate
    b.buffer_sub_data(GL_ARRAY_BUFFER, 64, [round(v + 0.01, 3) for v in dyn], ST_BUFFER)

    # Upload every catalog texture once so all formats are discoverable even
    # for textures referenced only by metadata. The first uploads blame the
    # procedural texture path, matching the dynamic-upload warning path.
    for spec in b.specs:
        if spec.id <= 4:
            b.tex_image_2d(spec, ST_PROC_UPLOAD)
        else:
            b.tex_image_2d(spec, ST_ENGINE_LOAD)
    b.tex_sub_image_2d(tex[28], 0, 0, 1, 16384, ST_PROC_UPLOAD)
    b.tex_sub_image_2d(tex[30], 0, 0, 1, 4096, ST_PROC_UPLOAD)

    # ---- Procedural / VAT pass ----------------------------------------
    b.bind_framebuffer("VATFBO")
    b.viewport_cmd(CANVAS_W, CANVAS_H)
    b.disable(GL_BLEND)
    b.depth_mask_cmd(True)
    b.draw(
        draw_name="drawArrays",
        program=P[5],
        geometry=GEOMETRIES["quad"],
        samplers=[tex[29], tex[30]],
        sampler_names=["vatSampler", "dataSampler"],
        stack=ST_PROC,
        world_pos=(0.0, 0.0, 0.0),
        tint=(0.2, 0.8, 0.4, 1.0),
        state_level=2,
        duplicate_matrix=True,
    )

    # ---- GlowLayer pass: 4 black occluders + 2 active emissive ---------
    b.bind_framebuffer("GlowFBO")
    b.viewport_cmd(CANVAS_W, CANVAS_H)
    b.enable(GL_BLEND)
    glow_geoms = ["pbr_c", "pbr_d", "pbr_c", "pbr_d", "pbr_c", "pbr_b"]
    glow_colors = (
        [0.0, 0.0, 0.0, 1.0],
        [0.0, 0.0, 0.0, 1.0],
        [0.0, 0.0, 0.0, 1.0],
        [0.0, 0.0, 0.0, 1.0],
        [0.2, 0.6, 1.0, 1.0],
        [1.0, 0.45, 0.1, 1.0],
    )
    glow_positions = [(0.0, 2.0, 0.0), (8.0, 1.0, -4.0), (-5.5, 0.0, 6.0), (14.0, 3.0, 2.0), (4.0, 5.0, -8.0), (-2.0, 0.5, 3.0)]
    for i in range(6):
        b.draw(
            draw_name="drawElements",
            program=P[1],
            geometry=GEOMETRIES[glow_geoms[i]],
            samplers=[tex[1], tex[9]] if i % 2 == 0 else [tex[3], tex[11]],
            sampler_names=["albedoSampler", "normalSampler"],
            stack=ST_GLOW if i % 2 == 0 else ST_GLOW_LAYER,
            world_pos=glow_positions[i],
            glow_color=glow_colors[i],
            state_level=1,
            duplicate_matrix=(i == 0),
        )

    # ---- Blur ping-pong passes -----------------------------------------
    for fbo_name, pair in (("BlurFBO_A", (33, 34)), ("BlurFBO_B", (34, 33))):
        b.bind_framebuffer(fbo_name)
        b.viewport_cmd(CANVAS_W, CANVAS_H)
        b.disable(GL_BLEND)
        b.draw(
            draw_name="drawArrays",
            program=P[4],
            geometry=GEOMETRIES["quad"],
            samplers=[tex[pair[0]], tex[pair[1]]],
            sampler_names=["blurSampler", "kernelSampler"],
            stack=ST_SCENE,
            world_pos=(0.0, 0.0, 0.0),
            tint=(1.0, 1.0, 1.0, 1.0),
            state_level=2,
        )

    # ---- GPU particle systems (transform feedback) ---------------------
    b.bind_framebuffer("ParticleFBO")
    b.viewport_cmd(CANVAS_W, CANVAS_H)
    b.disable(GL_BLEND)
    for sys_idx, (particle_count, tf_id) in enumerate(((65536, 1), (12000, 2))):
        b.draw(
            draw_name="drawArrays",
            program=P[2],
            geometry=GEOMETRIES["points"],
            samplers=[tex[30]],
            sampler_names=["velocitySampler"],
            stack=ST_PARTICLE,
            count_override=particle_count,
            tint=(0.0, 0.0, 0.0, 0.0),
            state_level=1,
            tf_id=tf_id,
        )
        b.enable(GL_BLEND)
        b.draw(
            draw_name="drawArraysInstanced",
            program=P[3],
            geometry=GEOMETRIES["particle_render"],
            samplers=[tex[9], tex[30]],
            sampler_names=["albedoSampler", "velocitySampler"],
            stack=ST_PARTICLE_RENDER,
            instances_override=particle_count,
            tint=(1.0, 0.7, 0.3, 1.0),
            state_level=1,
            tf_id=tf_id,
        )
        if sys_idx == 0:
            b.disable(GL_BLEND)

    # ---- Main scene pass on the default backbuffer ---------------------
    b.bind_framebuffer("Default Backbuffer")
    b.viewport_cmd(CANVAS_W, CANVAS_H)
    b.disable(GL_BLEND)
    b.enable(GL_CULL_FACE)
    b.enable(GL_DEPTH_TEST)
    b.depth_mask_cmd(True)
    b.color_mask_cmd(True, True, True, True)

    # 3 identical PBR draws -> instancing candidate group, redundant binds.
    for pos in ((0.0, 0.0, 0.0), (10.0, 0.0, 2.0), (-6.0, 0.0, 4.0)):
        b.draw(
            draw_name="drawElements",
            program=P[6],
            geometry=GEOMETRIES["pbr_a"],
            samplers=[tex[4], tex[11]],
            sampler_names=["diffuseSampler", "normalSampler"],
            stack=ST_MESH,
            world_pos=pos,
            state_level=2 if pos == (0.0, 0.0, 0.0) else 1,
            duplicate_matrix=(pos == (0.0, 0.0, 0.0)),
        )

    b.draw(
        draw_name="drawElements",
        program=P[6],
        geometry=GEOMETRIES["pbr_c"],
        samplers=[tex[5], tex[6], tex[8]],
        sampler_names=["albedoSampler", "emissiveSampler", "normalSampler"],
        stack=ST_MESH,
        world_pos=(18.0, 1.0, -3.0),
        state_level=2,
    )
    b.draw(
        draw_name="drawElements",
        program=P[7],  # 32-bit index PBR variant
        geometry=GEOMETRIES["pbr_c"],
        samplers=[tex[1], tex[8]],
        sampler_names=["albedoSampler", "normalSampler"],
        stack=ST_MESH,
        world_pos=(22.0, 0.0, 5.0),
        state_level=1,
    )
    b.draw(
        draw_name="drawElements",
        program=P[8],  # ORM alpha variant
        geometry=GEOMETRIES["pbr_b"],
        samplers=[tex[7], tex[10]],
        sampler_names=["albedoSampler", "normalSampler"],
        stack=ST_MESH,
        world_pos=(-12.0, 2.0, 8.0),
        state_level=1,
    )
    b.draw(
        draw_name="drawElements",
        program=P[9],  # alpha-test 0.4 variant
        geometry=GEOMETRIES["pbr_d"],
        samplers=[tex[12], tex[13]],
        sampler_names=["albedoSampler", "normalSampler"],
        stack=ST_MESH,
        world_pos=(-18.0, 0.0, -2.0),
        state_level=1,
    )
    b.draw(
        draw_name="drawElements",
        program=P[10],  # pbrVat
        geometry=GEOMETRIES["pbr_b"],
        samplers=[tex[24], tex[26]],
        sampler_names=["vatSampler", "boneSampler"],
        stack=ST_SCENE,
        world_pos=(3.0, 0.0, 12.0),
        state_level=2,
    )
    b.draw(
        draw_name="drawElements",
        program=P[13],  # alpha-test 0.05 + 32-bit indices
        geometry=GEOMETRIES["pbr_e"],
        samplers=[tex[2], tex[20]],
        sampler_names=["albedoSampler", "normalSampler"],
        stack=ST_MESH,
        world_pos=(26.0, 0.0, -9.0),
        state_level=1,
    )
    b.draw(
        draw_name="drawElementsInstanced",
        program=P[6],
        geometry=GEOMETRIES["instanced"],
        samplers=[tex[9], tex[14]],
        sampler_names=["albedoSampler", "normalSampler"],
        stack=ST_SCENE,
        world_pos=(30.0, 1.5, 1.0),
        state_level=2,
    )
    # Single-draw 2K texture (bound here once, excluded from fill pools).
    b.draw(
        draw_name="drawElements",
        program=P[6],
        geometry=GEOMETRIES["pbr_d"],
        samplers=[tex[16]],
        sampler_names=["diffuseSampler"],
        stack=ST_MESH,
        world_pos=(0.0, 8.0, 0.0),
        state_level=1,
    )
    b.draw(
        draw_name="drawElements",
        program=P[6],
        geometry=GEOMETRIES["pbr_d"],
        samplers=[tex[15], tex[14]],
        sampler_names=["albedoSampler", "normalSampler"],
        stack=ST_MESH,
        world_pos=(0.0, 8.0, 0.0),
        state_level=1,
    )
    b.draw(
        draw_name="drawElements",
        program=P[8],
        geometry=GEOMETRIES["pbr_b"],
        samplers=[tex[40], tex[41]],
        sampler_names=["albedoSampler", "normalSampler"],
        stack=ST_MESH,
        world_pos=(-25.0, 1.0, -9.0),
        force_blend=True,
        tint=(0.8, 0.8, 0.9, 0.6),
        state_level=1,
    )
    b.draw(
        draw_name="drawElements",
        program=P[6],
        geometry=GEOMETRIES["pbr_b"],
        samplers=[tex[42], tex[17]],
        sampler_names=["albedoSampler", "emissiveSampler"],
        stack=ST_MESH,
        world_pos=(32.0, 0.0, 4.0),
        force_blend=False,
        state_level=1,
    )
    b.draw(
        draw_name="drawElements",
        program=P[6],
        geometry=GEOMETRIES["pbr_a"],
        samplers=[tex[18], tex[20]],
        sampler_names=["diffuseSampler", "normalSampler"],
        stack=ST_MESH,
        world_pos=(36.0, 0.0, 4.0),
        state_level=1,
    )
    b.draw(
        draw_name="drawElements",
        program=P[6],
        geometry=GEOMETRIES["pbr_a"],
        samplers=[tex[38]],
        sampler_names=["skySampler"],
        stack=ST_SCENE,
        world_pos=(40.0, 0.0, 4.0),
        state_level=1,
    )
    b.draw(
        draw_name="drawElements",
        program=P[11],  # pbrOverlay in main pass -> 4th distinct PBR shader
        geometry=GEOMETRIES["pbr_a"],
        samplers=[tex[41], tex[40]],
        sampler_names=["albedoSampler", "normalSampler"],
        stack=ST_SCENE,
        world_pos=(44.0, 0.0, 4.0),
        state_level=1,
    )
    # Explicit duplicate dynamic buffer update in the scene path.
    b.buffer_sub_data(GL_ARRAY_BUFFER, 128, dyn, ST_BUFFER)
    b.buffer_sub_data(GL_ARRAY_BUFFER, 128, dyn, ST_BUFFER)

    # ---- Overlay / weapon camera pass (separate Default pass) -----------
    b.bind_framebuffer("BlurFBO_A")  # pushes main pass; no draws on this pass
    b.bind_framebuffer("Default Backbuffer")
    b.viewport_cmd(CANVAS_W, CANVAS_H)
    b.disable(GL_BLEND)
    b.disable(GL_CULL_FACE)
    b.depth_mask_cmd(False)
    for pos in ((0.5, 1.0, -2.0), (0.7, 1.1, -2.2)):
        b.draw(
            draw_name="drawElements",
            program=P[11],
            geometry=GEOMETRIES["pbr_d"],
            samplers=[tex[40], tex[41]],
            sampler_names=["albedoSampler", "normalSampler"],
            stack=ST_SCENE,
            world_pos=pos,
            state_level=2,
        )

    # ---- UI / 2D layer pass (another separate Default pass) -------------
    b.bind_framebuffer("ParticleFBO")  # pushes overlay pass; no draws
    b.bind_framebuffer("Default Backbuffer")
    b.viewport_cmd(CANVAS_W, CANVAS_H)
    b.depth_mask_cmd(False)
    b.enable(GL_BLEND)
    b.draw(
        draw_name="drawArrays",
        program=P[12],
        geometry=GEOMETRIES["ui_quad"],
        samplers=[tex[9]],
        sampler_names=["diffuseSampler"],
        stack=ST_UI,
        tint=(1.0, 1.0, 1.0, 1.0),
        state_level=1,
    )
    b.draw(
        draw_name="drawArrays",
        program=P[12],
        geometry=GEOMETRIES["ui_quad"],
        samplers=[tex[10]],
        sampler_names=["diffuseSampler"],
        stack=ST_UI,
        tint=(0.9, 0.9, 0.9, 0.8),
        state_level=0,
    )
    b.disable(GL_BLEND)
    b.depth_mask_cmd(True)
    b.enable(GL_CULL_FACE)
    return b.take()


def fill_cycle(b: Builder) -> list[dict[str, Any]]:
    """Emit one deterministic mixed pass cycle for the fill phase."""
    tex = b.tex
    P = b.by_id
    rng = b.rng

    color_ids = [s.id for s in b.specs if s.role in ("albedo", "diffuse") and s.id not in (16,)]
    normal_ids = [s.id for s in b.specs if s.role == "normal"]
    emissive_ids = [s.id for s in b.specs if s.role == "emissive"]
    vat_ids = [s.id for s in b.specs if s.role == "vat"]
    bone_ids = [s.id for s in b.specs if s.role == "bone"]
    data_ids = [s.id for s in b.specs if s.role == "data"]
    blur_ids = [s.id for s in b.specs if s.role == "blur"]
    sky_ids = [s.id for s in b.specs if s.role == "sky"]
    single_safe = [s for s in b.specs if s.id != 16]

    positions = [
        (0.0, 0.0, 0.0),
        (10.0, 0.0, 2.0),
        (-6.0, 0.0, 4.0),
        (18.0, 1.0, -3.0),
        (22.0, 0.0, 5.0),
        (-12.0, 2.0, 8.0),
        (-18.0, 0.0, -2.0),
        (3.0, 0.0, 12.0),
        (26.0, 0.0, -9.0),
        (30.0, 1.5, 1.0),
        (0.0, 8.0, 0.0),
        (-25.0, 1.0, -9.0),
        (32.0, 0.0, 4.0),
        (36.0, 0.0, 4.0),
        (40.0, 0.0, 4.0),
        (44.0, 0.0, 4.0),
    ]

    # ---- Glow pass -----------------------------------------------------
    b.bind_framebuffer("GlowFBO")
    b.viewport_cmd(CANVAS_W, CANVAS_H)
    b.enable(GL_BLEND)
    b.depth_mask_cmd(True)
    for i in range(rng.randint(4, 8)):
        geom = pick(rng, ("pbr_b", "pbr_c", "pbr_d", "pbr_c"))
        black = rng.random() < 0.62
        if black:
            gcolor = (0.0, 0.0, 0.0, 1.0)
        else:
            gcolor = (round(rng.uniform(0.15, 1.0), 3), round(rng.uniform(0.15, 1.0), 3), round(rng.uniform(0.15, 1.0), 3), 1.0)
        s1 = pick(rng, color_ids)
        s2 = pick(rng, normal_ids)
        b.draw(
            draw_name="drawElements",
            program=P[1],
            geometry=GEOMETRIES[geom],
            samplers=[tex[s1], tex[s2]],
            sampler_names=["albedoSampler", "normalSampler"],
            stack=pick(rng, (ST_GLOW, ST_GLOW_LAYER)),
            world_pos=pick(rng, positions),
            glow_color=gcolor,
            state_level=1 if i % 2 == 0 else 0,
            duplicate_matrix=rng.random() < 0.25,
        )

    # ---- Blur ping-pong ------------------------------------------------
    b.bind_framebuffer("BlurFBO_A")
    b.viewport_cmd(CANVAS_W, CANVAS_H)
    b.disable(GL_BLEND)
    for i in range(rng.randint(2, 3)):
        b.draw(
            draw_name="drawArrays",
            program=P[4],
            geometry=GEOMETRIES["quad"],
            samplers=[tex[pick(rng, blur_ids)], tex[pick(rng, blur_ids)]],
            sampler_names=["blurSampler", "kernelSampler"],
            stack=ST_SCENE,
            tint=(1.0, 1.0, 1.0, 1.0),
            state_level=1 if i == 0 else 0,
        )
    b.bind_framebuffer("BlurFBO_B")
    b.viewport_cmd(CANVAS_W, CANVAS_H)
    for i in range(rng.randint(1, 3)):
        b.draw(
            draw_name="drawArrays",
            program=P[4],
            geometry=GEOMETRIES["quad"],
            samplers=[tex[pick(rng, blur_ids)], tex[pick(rng, blur_ids)]],
            sampler_names=["blurSampler", "kernelSampler"],
            stack=ST_SCENE,
            tint=(1.0, 1.0, 1.0, 1.0),
            state_level=0,
        )

    # ---- Procedural / VAT pass ----------------------------------------
    b.bind_framebuffer("VATFBO")
    b.viewport_cmd(CANVAS_W, CANVAS_H)
    for i in range(rng.randint(1, 2)):
        b.draw(
            draw_name="drawArrays",
            program=P[5],
            geometry=GEOMETRIES["quad"],
            samplers=[tex[pick(rng, vat_ids)], tex[pick(rng, data_ids)]],
            sampler_names=["vatSampler", "dataSampler"],
            stack=ST_PROC,
            tint=(0.2, 0.8, 0.4, 1.0),
            state_level=1 if i == 0 else 0,
            duplicate_matrix=rng.random() < 0.3,
        )

    # ---- Particle system pair -----------------------------------------
    b.bind_framebuffer("ParticleFBO")
    b.viewport_cmd(CANVAS_W, CANVAS_H)
    b.disable(GL_BLEND)
    pcount = rng.choice((8192, 16384, 24576, 32768))
    b.draw(
        draw_name="drawArrays",
        program=P[2],
        geometry=GEOMETRIES["points"],
        samplers=[tex[pick(rng, data_ids)]],
        sampler_names=["velocitySampler"],
        stack=ST_PARTICLE,
        count_override=pcount,
        tint=(0.0, 0.0, 0.0, 0.0),
        state_level=1,
        tf_id=3,
    )
    b.enable(GL_BLEND)
    b.draw(
        draw_name="drawArraysInstanced",
        program=P[3],
        geometry=GEOMETRIES["particle_render"],
        samplers=[tex[pick(rng, color_ids)], tex[pick(rng, data_ids)]],
        sampler_names=["albedoSampler", "velocitySampler"],
        stack=ST_PARTICLE_RENDER,
        instances_override=pcount,
        tint=(1.0, 0.7, 0.3, 1.0),
        state_level=1,
        tf_id=3,
    )

    # ---- Main PBR pass on default backbuffer --------------------------
    b.bind_framebuffer("Default Backbuffer")
    b.viewport_cmd(CANVAS_W, CANVAS_H)
    b.disable(GL_BLEND)
    b.enable(GL_CULL_FACE)
    b.enable(GL_DEPTH_TEST)
    b.depth_mask_cmd(True)
    b.color_mask_cmd(True, True, True, True)

    # Force four distinct pbr shader names so classify_pass chooses Main Scene.
    forced = [6, 10, 13, 11]
    n_main = rng.randint(44, 68)
    for i in range(n_main):
        if i < len(forced):
            pid = forced[i]
        else:
            pid = rng.choices([6, 7, 8, 9, 10, 11, 13], weights=[38, 15, 12, 11, 9, 7, 8], k=1)[0]
        prog = P[pid]

        if rng.random() < 0.08 and pid == 6:
            geom_name = "instanced"
            draw_name = "drawElementsInstanced"
        else:
            if pid in (7, 13) or rng.random() < 0.18:
                geom_name = pick(rng, ("pbr_c", "pbr_e"))
            else:
                geom_name = pick(rng, ("pbr_a", "pbr_b", "pbr_d"))
            draw_name = "drawElements"

        if pid == 10:
            sampler_ids = [pick(rng, vat_ids), pick(rng, bone_ids)]
            sampler_names = ["vatSampler", "boneSampler"]
        elif pid == 11:
            sampler_ids = [pick(rng, color_ids), pick(rng, normal_ids)]
            sampler_names = ["albedoSampler", "normalSampler"]
        elif pid == 4:
            sampler_ids = [pick(rng, blur_ids), pick(rng, blur_ids)]
            sampler_names = ["blurSampler", "kernelSampler"]
        else:
            s1 = pick(rng, color_ids)
            if rng.random() < 0.22:
                s2 = pick(rng, emissive_ids)
                sampler_ids = [s1, s2]
                sampler_names = ["albedoSampler", "emissiveSampler"]
            else:
                s2 = pick(rng, normal_ids)
                sampler_ids = [s1, s2]
                sampler_names = ["albedoSampler", "normalSampler"]
            if rng.random() < 0.10:
                s3 = pick(rng, color_ids)
                sampler_ids.append(s3)
                sampler_names.append("diffuseSampler")

        b.draw(
            draw_name=draw_name,
            program=prog,
            geometry=GEOMETRIES[geom_name],
            samplers=[tex[sid] for sid in sampler_ids],
            sampler_names=sampler_names,
            stack=pick(rng, (ST_MESH, ST_MESH, ST_SCENE, ST_MESH_SCENE)),
            world_pos=pick(rng, positions),
            state_level=2 if i % 4 == 0 else 1,
            duplicate_matrix=rng.random() < 0.32,
            force_blend=(rng.random() < 0.12) if pid != 10 else None,
            tint=(round(rng.uniform(0.2, 1.0), 3), round(rng.uniform(0.2, 1.0), 3), round(rng.uniform(0.2, 1.0), 3), 1.0),
        )
        if i % 24 == 23:
            b.buffer_sub_data(GL_ARRAY_BUFFER, 256 + (i % 4) * 256, dyn_values(b))

    # ---- Overlay pass --------------------------------------------------
    b.bind_framebuffer("BlurFBO_A")  # pushes main pass without drawing
    b.bind_framebuffer("Default Backbuffer")
    b.viewport_cmd(CANVAS_W, CANVAS_H)
    b.disable(GL_BLEND)
    b.disable(GL_CULL_FACE)
    b.depth_mask_cmd(False)
    for i in range(rng.randint(3, 5)):
        b.draw(
            draw_name="drawElements",
            program=P[11],
            geometry=GEOMETRIES[pick(rng, ("pbr_d", "pbr_b"))],
            samplers=[tex[pick(rng, color_ids)], tex[pick(rng, normal_ids)]],
            sampler_names=["albedoSampler", "normalSampler"],
            stack=ST_SCENE,
            world_pos=pick(rng, positions),
            state_level=1 if i == 0 else 0,
        )

    # ---- UI / layer pass ----------------------------------------------
    b.bind_framebuffer("ParticleFBO")  # pushes overlay pass without drawing
    b.bind_framebuffer("Default Backbuffer")
    b.viewport_cmd(CANVAS_W, CANVAS_H)
    b.enable(GL_BLEND)
    for i in range(rng.randint(1, 2)):
        b.draw(
            draw_name="drawArrays",
            program=P[12],
            geometry=GEOMETRIES["ui_quad"],
            samplers=[tex[pick(rng, color_ids)]],
            sampler_names=["diffuseSampler"],
            stack=ST_UI,
            tint=(1.0, 1.0, 1.0, 1.0),
            state_level=0,
        )
    b.disable(GL_BLEND)
    b.depth_mask_cmd(True)
    b.enable(GL_CULL_FACE)
    return b.take()


_dyn_cache: dict[int, list[float]] = {}


def dyn_values(b: Builder) -> list[float]:
    """Small deterministic buffer payload with seed-dependent variation."""
    key = b.seed
    vals = _dyn_cache.get(key)
    if vals is None:
        rng = random.Random(b.seed ^ 0xD1A5)
        vals = [round(rng.uniform(0.0, 1.0), 5) for _ in range(16)]
        _dyn_cache[key] = vals
    return vals


def header_fields() -> dict[str, Any]:
    return {
        "canvas": {
            "width": CANVAS_W,
            "height": CANVAS_H,
            "clientWidth": CANVAS_W,
            "clientHeight": CANVAS_H,
            "browserAgent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        },
        "context": {
            "version": 2,
            "capabilities": {
                "RENDERER": "ANGLE (NVIDIA, NVIDIA GeForce RTX 4070 Direct3D11 vs_5_0 ps_5_0, D3D11)",
                "VENDOR": "Google Inc. (NVIDIA)",
                "SHADING_LANGUAGE_VERSION": "WebGL GLSL ES 3.00 (OpenGL ES GLSL ES 3.0 Chromium)",
                "MAX_TEXTURE_SIZE": 16384,
                "MAX_DRAW_BUFFERS": 8,
            },
            "compressedTextures": {
                "COMPRESSED_TEXTURE_FORMATS": [
                    "COMPRESSED_RGB8_ETC2",
                    "COMPRESSED_RGBA8_ETC2_EAC",
                    "COMPRESSED_RGBA_ASTC_4x4_KHR",
                    "COMPRESSED_RGBA_ASTC_6x6_KHR",
                ]
            },
        },
        "initState": {
            "DrawState": {"VIEWPORT": [0, 0, CANVAS_W, CANVAS_H]},
            "ScissorState": {"SCISSOR_TEST": False, "SCISSOR_BOX": [0, 0, CANVAS_W, CANVAS_H]},
            "DepthState": {"DEPTH_WRITEMASK": True, "DEPTH_TEST": True},
            "BlendState": {"BLEND": False},
            "CullState": {"CULL_FACE": False},
        },
        "memory": {
            "Buffer": {"1": 2_097_152, "2": 262_144, "3": 131_072, "4": 4_194_304},
            "Texture2d": {"1": 268_435_456, "2": 67_108_864, "3": 67_108_864},
            "Program": {"1": 131_072, "2": 65_536},
            "Renderbuffer": {"1": 16_588_800},
        },
    }


def iter_blocks(b: Builder) -> Iterator[list[dict[str, Any]]]:
    prefix = build_prefix(b)
    yield prefix
    while True:
        yield fill_cycle(b)


def write_capture(out_path: Path, commands: int, seed: int, make_gz: bool) -> tuple[int, int]:
    if commands < 1:
        raise ValueError("--commands must be >= 1")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    textures, _ = build_textures(seed)
    programs, _ = build_programs()
    b = Builder(seed, textures, programs)
    header = header_fields()

    written = 0
    with open(out_path, "w", encoding="utf-8", newline="\n") as f:
        f.write("{")
        for key, value in header.items():
            f.write(json.dumps(key) + ":" + json.dumps(value, separators=(",", ":"), ensure_ascii=True) + ",")
        f.write('"commands":[')
        first = True
        for block in iter_blocks(b):
            for cmd in block:
                if written >= commands:
                    break
                if not first:
                    f.write(",")
                first = False
                f.write(json.dumps(cmd, separators=(",", ":"), ensure_ascii=True))
                written += 1
            if written >= commands:
                break
        f.write("]}")

    plain_size = out_path.stat().st_size
    gz_size = 0
    if make_gz:
        gz_path = out_path.with_name(out_path.name + ".gz")
        with open(out_path, "rb") as src, open(gz_path, "wb") as dst:
            with gzip.GzipFile(filename="", mode="wb", fileobj=dst, compresslevel=6, mtime=0) as gz:
                shutil.copyfileobj(src, gz, length=1024 * 1024)
        gz_size = gz_path.stat().st_size
    return plain_size, gz_size


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Generate a deterministic synthetic SpectorJS frame capture.")
    p.add_argument("--out", required=True, help="Output capture JSON path")
    p.add_argument("--commands", type=int, default=DEFAULT_COMMANDS, help=f"Number of commands to emit (default: {DEFAULT_COMMANDS})")
    p.add_argument("--seed", type=int, default=DEFAULT_SEED, help=f"Deterministic seed (default: {DEFAULT_SEED})")
    p.add_argument("--gz", action="store_true", help="Also write PATH.gz")
    return p.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    plain, gz = write_capture(Path(args.out), args.commands, args.seed, args.gz)
    msg = f"wrote {args.out}: {args.commands} commands, {plain / (1024 * 1024):.2f} MiB"
    if args.gz:
        msg += f" (+ .gz {gz / (1024 * 1024):.2f} MiB)"
    print(msg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
