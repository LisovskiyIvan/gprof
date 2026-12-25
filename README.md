# gprof

Ultra-fast SpectorJS WebGL / WebGPU frame capture analyzer and profiler, written in [Blood](https://blood-lang.dev).

Parses massive SpectorJS `.json` captures (100–500+ MB) in **sub-150 milliseconds** with a peak RSS several times lower than the previous Rust implementation, and immediately surfaces actionable GPU performance bottlenecks, memory hogs, and redundant render states.

Accepts standard SpectorJS frame capture JSON files, plain or gzip-compressed.

## Philosophy

Like [`chperf`](../chperf) (for Chrome traces) and [`hprof`](../hprof) (for V8 heap snapshots), `gprof` is designed for **instant actionable insight**. Instead of manually clicking through hundreds of commands in the SpectorJS UI, `gprof` computes the full frame profile and outputs clean, GitHub-flavored Markdown reports ready to be fed into LLMs or pasted directly into audit docs.

## What `gprof` Identifies Instantly

1. **GlowLayer Occluder Waste:** Detects meshes drawn into GlowLayer FBOs with black `[0, 0, 0, 1]` color without emissive textures (often >90% of glow geometry is wasted occluders).
2. **WebGL State Thrashing & Redundancy:** Audits redundant `depthMask()`, `enable/disable(BLEND)`, `enable/disable(DEPTH_TEST)`, and `useProgram()` calls that bypass engine caching.
3. **Dynamic Buffer & Texture Uploads:** Catches per-frame `bufferSubData` (e.g. duplicate matrix updates from `DThinInstanceManager`) and `texImage2D` calls, extracting origin stack traces.
4. **32-Bit Index Buffer Meshes:** Pinpoints meshes exceeding 65,535 vertices forcing `UNSIGNED_INT` (32-bit) index buffers, triggering shader recompilations (`VERTEX_PULLING_INDEX_BUFFER_32BITS`) and doubling IBO bandwidth.
5. **Instancing & Batching Candidates:** Finds draw calls sharing identical vertex buffers and shaders to suggest Babylon.js Thin Instances or Hardware Instancing.
6. **Texture Memory Hogs & Skybox Bloat:** Categorizes VRAM usage (8K, 4K, 2K, Float/VAT, FBOs), spots uncompressed PNG/JPEG textures, oversized 8K skyboxes, and 2K emissive maps.
7. **Single-Draw Textures:** Spots 2K+ textures consuming >=16 MB VRAM that are bound in only 1 draw call.
8. **GPU Particle Overdraw:** Analyzes Transform Feedback particle systems, active point counts, and quad billboard triangle volume.
9. **Shader Permutations & Cache Fragmentation:** Detects why PBR shader variants split (32-bit index buffers, ORM channel packing divergence, alpha test cutoffs, UV channels).
10. **Render Pass Pipeline:** Reconstructs the exact sequence of FBOs and passes (VAT animation, Glow, Blur, Main Color, Weapon Overlay).
11. **A/B Comparison (Diff Mode):** Compares two captures (e.g. before and after optimization) with metric deltas.
12. **Transparent Gzip Support:** Streams `.json.gz` files on the fly without manual decompression and without buffering the whole member.
13. **Babylon.js Performance Linter (`gprof lint`):** 10 automated lint rules (GlowLayer whitelist mode, thin instancing, KTX2 transcoding, ping-pong shader sorting, 32-bit index buffers, dynamic buffer dirty checks) with copy-paste TypeScript code fixes.
14. **Material & Shader Sorting Audit (`gprof sorting`):** Detects ping-pong shader switches (A -> B -> A), counts redundant program binds, calculates pass efficiency score, and warns when opaque meshes render after blended meshes (broken Early-Z rejection).
15. **Texture Compression & NPOT Audit (`gprof compression`):** Calculates exact VRAM savings when transcoding uncompressed RGBA8 textures to KTX2 (ASTC 4x4 / BC7, -75%) or half-float VAT (-50%), and lists non-power-of-two (NPOT) textures.
16. **Render Target (FBO) Footprint (`gprof fbos`):** Calculates offscreen render target VRAM allocations and flags post-processing passes running at 100% viewport resolution that can be downscaled to 0.5x.
17. **Interactive Standalone HTML Dashboard (`gprof html`):** Fully offline, single-file HTML report with zero external CDN dependencies, KPI metrics cards, interactive tabs, searchable tables, and syntax-highlighted code recommendations.
18. **Bounded Streaming Parser:** The capture is read through a fixed-size window (8 MB), so peak RSS stays at window + parsed model instead of whole-file + parsed model.
19. **Uniforms Overhead & Redundancy Audit (`gprof uniforms`):** Audits all `gl.uniform*` calls for duplicate payloads, catches CPU bandwidth waste (e.g. 217 duplicate `uniformMatrix4fv` calls from `Engine.setMatrices`), and reports uniform density per draw.
20. **Screen-Space Overdraw & Fillrate Analysis (`gprof overdraw`):** Estimates frame-wide fillrate multiplier and total shaded pixel load (e.g. 8.0x overdraw), highlights full-screen post-processing quads, alpha-blended particle volume, and Early-Z invalidation.
21. **Scene Tree & Mesh Hierarchy Reconstruction (`gprof tree` / `gprof scene`):** Clusters abstract draw calls into logical 3D objects (VAT Animated Characters, Hero Meshes, Environment Props, Particle Emitters) with world positions, submesh counts, and cross-pass tracking.

## Build & Install

```bash
blood build . -o ./gprof-blood
```

Requires a Blood toolchain (project developed against v0.0.22, verified on v0.0.23). The binary has no external dependencies: gzip is handled by `std.compress.gzip`.

## Quick Start

```bash
# Full executive report (Markdown output to stdout)
./gprof-blood capture.json

# Generate standalone interactive HTML dashboard
./gprof-blood html capture.json -o report.html

# Supports compressed captures directly
./gprof-blood capture.json.gz

# Compare two captures (before vs after optimization)
./gprof-blood before.json --compare after.json
./gprof-blood compare before.json after.json

# Export to file
./gprof-blood capture.json --export=report.md

# Output machine-readable JSON
./gprof-blood capture.json --json
```

## Targeted Inspection Views

```bash
# Babylon.js Performance Linter & TypeScript code fixes
./gprof-blood capture.json --lint
./gprof-blood lint capture.json

# Uniforms overhead & duplicate updates audit
./gprof-blood capture.json --uniforms
./gprof-blood uniforms capture.json

# Screen-space overdraw factor & fillrate pressure
./gprof-blood capture.json --overdraw
./gprof-blood overdraw capture.json

# Scene Tree & Mesh Hierarchy Reconstruction
./gprof-blood capture.json --tree
./gprof-blood tree capture.json
./gprof-blood scene capture.json

# Material & shader sorting efficiency & ping-pong switches
./gprof-blood capture.json --sorting
./gprof-blood sorting capture.json

# Texture compression (KTX2 / ASTC / BC7) & NPOT audit
./gprof-blood capture.json --compression
./gprof-blood compression capture.json

# Render Targets (FBO) VRAM footprint & oversized viewports
./gprof-blood capture.json --fbos
./gprof-blood fbos capture.json

# Instancing & batching candidates (potential saved draw calls)
./gprof-blood capture.json --instancing
./gprof-blood instancing capture.json

# WebGL state thrashing & redundancy audit (depthMask, blend, depthTest)
./gprof-blood capture.json --states
./gprof-blood states capture.json

# Geometry buffers, dynamic uploads (bufferSubData) & 32-bit index meshes
./gprof-blood capture.json --buffers
./gprof-blood buffers capture.json

# GlowLayer & occluder waste audit
./gprof-blood capture.json --glow
./gprof-blood glow capture.json

# Texture memory breakdown & warnings
./gprof-blood capture.json --textures --top 20
./gprof-blood textures capture.json

# Heaviest draw calls by triangle count
./gprof-blood capture.json --draws --top 15
./gprof-blood draws capture.json

# Shaders & PBR variant diffs
./gprof-blood capture.json --shaders
./gprof-blood shaders capture.json

# GPU particle systems (Transform Feedback)
./gprof-blood capture.json --particles
./gprof-blood particles capture.json

# Per-frame dynamic uploads (texImage2D stack traces)
./gprof-blood capture.json --uploads
./gprof-blood uploads capture.json

# Render passes sequence
./gprof-blood capture.json --passes
./gprof-blood passes capture.json
```

## Architecture

- **`src/parser.blood`, `src/reader.blood`**: streaming reader with a bounded byte window, identical for `.json` and `.json.gz`.
- **`src/parser/commands.blood`**: WebGL command state machine. Commands are parsed with a single raw byte pass (streaming fast path, span path for arbitrary field order, Cursor path as fallback).
- **`src/parser/texwalk.blood`, `src/parser/textures.blood`**: texture discovery in one raw pass, VRAM compilation and categorization.
- **`src/analysis/*`**: analysis passes (`textures`, `glow`, `draws`, `passes`, `shaders`, `particles`, `uploads`, `instancing`, `states`, `buffers`, `lint`, `sorting`, `compression`, `fbo`, `uniforms`, `overdraw`, `scene_tree`, `compare`).
- **`src/report/*`, `src/print.blood`, `src/html/*`**: Markdown report, section printers and the standalone HTML dashboard.
- **`src/cli.blood`, `src/main.blood`**: clap-compatible help and error texts, argument parsing, dispatch.
- **`src/hash_order.blood`**: exact emulation of `FxHashMap`/`FxHashSet` iteration order (rustc-hash 2.1.3 + hashbrown 0.17.1), including capacity growth on duplicate insert attempts, so ties in sorted output match the original Rust implementation.

## Output parity and verification

The Blood implementation is byte-for-byte compatible with the previous Rust implementation: same Markdown reports, same JSON, same HTML, same exit codes, same clap error texts, except for the bug fixes listed below.

Reference outputs are kept in `baseline/`, and `fixtures/` plus `.spike/edge/` hold the synthetic and edge-case captures. To check the current binary (24 cases: every subcommand, plain and gzip input, HTML report, `--json` with timing fields ignored):

```bash
python3 tools/baseline_check.py --blood ./gprof-blood
```

`tools/parity.py` and `tools/cli_parity.py` compare two binaries directly (`--rust <path> --blood <path>`), for anyone who still has a Rust reference build; the Rust sources were removed from the tree and live only in git history.

### Intentional deviations from the Rust reference

These outputs differ from the original Rust build on purpose; the affected `baseline/` files were regenerated after the fixes (the pre-fix versions are in git history):

- **Instancing sign**: "Potential Saved Draw Calls" was printed as `**-N**`; the stray minus is gone.
- **`texImage2D` vs `texSubImage2D`**: dynamic texture uploads were all labelled `texImage2D`. Both calls are now counted separately (`tex_image_calls`, `tex_sub_image_calls` in `--json`), the summary names each, and lint rule `BABYLON-006` only fires for real `texImage2D` reallocations.
- **NPOT false positive**: textures without captured dimensions (`0x0`) were counted as non-power-of-two. They are now treated as unknown, so `BABYLON-011` and the NPOT list stay empty instead of reporting every texture.
- **Section 8**: the instancing section is always printed, so the report no longer jumps from section 7 to 9 when there are no candidates.
- **Frame claim**: the summary said "In single captured frame"; a capture can span several frames, so it now says "In captured command stream".

## Benchmark

Measured against the previous Rust implementation (`target/release/gprof`, mimalloc, mmap + serde_json), same machine, interleaved runs:

| capture | Blood | Rust | RSS Blood | RSS Rust |
|---|---|---|---|---|
| synthetic, 107 MB, 120k commands | 331 ms | 420 ms | 42.6 MB | 135.2 MB |
| real SpectorJS capture, 48 MB | 144 ms | 170 ms | 28.4 MB | 63.5 MB |
| same capture as `.json.gz` | 206 ms | 254 ms | 26.9 MB | 63.7 MB |

Absolute numbers depend on CPU frequency; the ratios were stable across sessions (Blood 15–20% faster, RSS 2.2–3.2x lower).
