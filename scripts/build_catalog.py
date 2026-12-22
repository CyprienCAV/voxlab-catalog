#!/usr/bin/env python3
"""
VOXLAB Catalog — Deterministic `.voxpack` Generator & Strict Security Validator.

Zero third-party dependencies (Python 3.10+ standard library only).
100% aligned with:
  - `CyprienCAV/voxlab/docs/VOXPACK_SPEC.md` (schema v1)
  - `CyprienCAV/voxlab/src-tauri/src/packs/catalog.rs` (`CatalogDocument` / `CatalogPackEntry`)
  - `CyprienCAV/voxlab/src-tauri/src/packs/mod.rs` (`VoxpackManifest` / `VoicePreset` / `VoxCode`)
  - `CyprienCAV/voxlab/src-tauri/src/audio/dsp/rack.rs` (13 `DspNodeConfig` variants)

Guarantees bit-for-bit reproducible `.voxpack` ZIP archives (fixed ZIP timestamps,
fixed Unix file permissions, fixed Deflate level 9, canonical JSON formatting) so
local builds and GitHub Actions Release assets yield identical `sizeBytes` and `sha256`.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import math
import re
import sys
import zipfile
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

SCHEMA_VERSION = 1
VOXPACK_MAX_BYTES = 10 * 1024 * 1024  # 10 MiB compressed limit
VOXPACK_MAX_UNCOMPRESSED_BYTES = 24 * 1024 * 1024  # 24 MiB zip-bomb guard
MAX_DSP_NODES = 12
MAX_MACROS = 3
VOXCODE_PREFIX = "VOX1:"
VOXCODE_MAX_CHARS = 32 * 1024
VOXCODE_MAX_JSON_BYTES = 128 * 1024

# Fixed deterministic ZIP metadata (2026-01-01 00:00:00 UTC)
DETERMINISTIC_ZIP_DATETIME = (2026, 1, 1, 0, 0, 0)
DETERMINISTIC_FILE_ATTR = 0o644 << 16

ALLOWED_GITHUB_HOSTS = frozenset(
    {
        "raw.githubusercontent.com",
        "github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
        "codeload.github.com",
    }
)
ALLOWED_ASSET_EXTENSIONS = frozenset({"wav", "ogg", "png", "jpg", "webp"})
VALID_PERFORMANCE_TIERS = frozenset({"ultra-light", "light", "medium", "heavy"})
VALID_CATEGORIES = frozenset({"radio", "boss", "human", "scifi", "ambiance"})
VALID_TRANSITION_MODES = frozenset({"crossfade", "glitch_burst"})

# Strict schema definitions for all 13 DSP node types in `src-tauri/src/audio/dsp/rack.rs`
VALID_DSP_TYPES: dict[str, set[str]] = {
    "pitch_formant": {"pitchSemitones", "formantSemitones", "preserveFormants", "mix"},
    "harmonizer": {
        "voice1Semitones",
        "voice1Mix",
        "voice2Semitones",
        "voice2Mix",
        "dryMix",
    },
    "eq_bandpass": {"lowCutHz", "highCutHz", "midFreqHz", "midGainDb", "resonance"},
    "saturation": {"drive", "tone", "outputGainDb"},
    "bitcrusher": {"downsample", "bits", "mix"},
    "ring_mod": {"freqHz", "waveform", "mix"},
    "vocoder": {"carrierHz", "mix"},
    "convolver": {"irPreset", "irFile", "wet"},
    "reverb": {"roomSize", "damping", "wet"},
    "echo": {"delayMs", "feedback", "toneHz", "mix"},
    "modulation": {"mode", "rateHz", "depth", "mix"},
    "pitch_quantizer": {"scale", "rootNote", "strength"},
    "vocal_trigger": {
        "mode",
        "thresholdDb",
        "releaseMs",
        "sfxGainDb",
        "startSfxFile",
        "endSfxFile",
    },
}

VALID_ENUMS: dict[tuple[str, str], set[str]] = {
    ("ring_mod", "waveform"): {"sine", "triangle"},
    ("convolver", "irPreset"): {
        "tiny_speaker",
        "megaphone",
        "helmet",
        "cave",
        "large_hall",
        "custom",
    },
    ("modulation", "mode"): {"chorus", "flanger", "tremolo"},
    ("pitch_quantizer", "scale"): {"chromatic", "major", "minor", "monotone"},
    ("vocal_trigger", "mode"): {"radio_squelch", "den_den_static", "custom"},
}

SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class ValidationError(ValueError):
    """Raised when a pack source, ZIP archive, VoxCode, or catalog.json fails validation."""


def sanitize_preset_id(raw: str) -> str:
    """Matches `sanitize_preset_id` in `src-tauri/src/packs/mod.rs`."""
    out: list[str] = []
    for ch in raw.strip():
        if ch.isascii() and ch.isalnum():
            out.append(ch.lower())
        elif ch in ("-", "_", " "):
            if out and out[-1] != "-":
                out.append("-")
    return "".join(out).strip("-")[:48]


def validate_github_https_url(raw: str) -> str:
    """Matches `validate_github_https_url` in `src-tauri/src/packs/catalog.rs`."""
    trimmed = raw.strip()
    if not trimmed:
        raise ValidationError("Empty URL is not allowed.")
    parsed = urlparse(trimmed)
    if parsed.scheme != "https":
        raise ValidationError(f"Rejected non-HTTPS URL: {trimmed}")
    if parsed.username or parsed.password:
        raise ValidationError(f"Rejected URL with embedded credentials: {trimmed}")
    if parsed.port is not None and parsed.port != 443:
        raise ValidationError(f"Rejected URL with non-standard port: {trimmed}")
    host = (parsed.hostname or "").lower()
    if host not in ALLOWED_GITHUB_HOSTS:
        raise ValidationError(f"Rejected non-GitHub host '{host}' in URL: {trimmed}")
    return trimmed


def check_finite_numbers(obj: Any, path: str = "") -> None:
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise ValidationError(f"Non-finite float at {path}: {obj}")
    elif isinstance(obj, dict):
        for k, v in obj.items():
            check_finite_numbers(v, f"{path}.{k}" if path else str(k))
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            check_finite_numbers(item, f"{path}[{idx}]")


def validate_dsp_node(node: dict[str, Any], voice_id: str, idx: int) -> None:
    if not isinstance(node, dict):
        raise ValidationError(f"[{voice_id}] node[{idx}] must be an object.")
    node_id = node.get("id")
    if not isinstance(node_id, str) or not node_id.strip():
        raise ValidationError(f"[{voice_id}] node[{idx}] missing non-empty 'id'.")
    enabled = node.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ValidationError(f"[{voice_id}] node[{idx}].enabled must be a boolean.")
    node_type = node.get("type")
    if not isinstance(node_type, str) or node_type not in VALID_DSP_TYPES:
        raise ValidationError(f"[{voice_id}] node[{idx}] unknown DSP type '{node_type}'.")

    allowed_fields = VALID_DSP_TYPES[node_type] | {"id", "enabled", "type"}
    unknown = set(node.keys()) - allowed_fields
    if unknown:
        raise ValidationError(
            f"[{voice_id}] node[{idx}] ({node_type}) has unsupported fields: {sorted(unknown)}"
        )

    for (t_name, field_name), valid_vals in VALID_ENUMS.items():
        if node_type == t_name and field_name in node:
            val = node[field_name]
            if val not in valid_vals:
                raise ValidationError(
                    f"[{voice_id}] node[{idx}] ({node_type}).{field_name}='{val}' not in {sorted(valid_vals)}"
                )

    check_finite_numbers(node, f"{voice_id}.nodes[{idx}]")


def validate_voice_source(source: dict[str, Any], require_ultra_light: bool = True) -> dict[str, Any]:
    if not isinstance(source, dict):
        raise ValidationError("Voice source must be a JSON object.")

    raw_id = source.get("id")
    if not isinstance(raw_id, str) or not raw_id.strip():
        raise ValidationError("Voice source missing non-empty 'id'.")
    clean_id = sanitize_preset_id(raw_id)
    if clean_id != raw_id or not clean_id or clean_id == "original":
        raise ValidationError(f"Invalid or non-canonical voice id '{raw_id}' (expected '{clean_id}').")

    for req_field in ("version", "nameFr", "nameEn", "descriptionFr", "descriptionEn", "author"):
        val = source.get(req_field)
        if not isinstance(val, str) or not val.strip():
            raise ValidationError(f"[{clean_id}] missing non-empty string field '{req_field}'.")

    category = source.get("category")
    if category not in VALID_CATEGORIES:
        raise ValidationError(
            f"[{clean_id}] invalid category '{category}' (allowed: {sorted(VALID_CATEGORIES)})."
        )

    tags = source.get("tags")
    if not isinstance(tags, list) or not all(isinstance(t, str) and t.strip() for t in tags):
        raise ValidationError(f"[{clean_id}] 'tags' must be a list of non-empty strings.")

    tier = source.get("performanceTier")
    if tier not in VALID_PERFORMANCE_TIERS:
        raise ValidationError(f"[{clean_id}] invalid performanceTier '{tier}'.")
    if require_ultra_light and tier != "ultra-light":
        raise ValidationError(
            f"[{clean_id}] launch voice must declare performanceTier='ultra-light' (got '{tier}')."
        )

    requires_gpu = source.get("requiresGpu", False)
    if not isinstance(requires_gpu, bool):
        raise ValidationError(f"[{clean_id}] 'requiresGpu' must be a boolean.")

    transition_mode = source.get("transitionMode", "crossfade")
    if transition_mode not in VALID_TRANSITION_MODES:
        raise ValidationError(f"[{clean_id}] invalid transitionMode '{transition_mode}'.")

    nodes = source.get("nodes")
    if not isinstance(nodes, list) or not (1 <= len(nodes) <= MAX_DSP_NODES):
        raise ValidationError(
            f"[{clean_id}] must contain 1..{MAX_DSP_NODES} DSP nodes (got {len(nodes) if isinstance(nodes, list) else 'non-list'})."
        )
    node_ids: set[str] = set()
    for idx, node in enumerate(nodes):
        validate_dsp_node(node, clean_id, idx)
        if node["id"] in node_ids:
            raise ValidationError(f"[{clean_id}] duplicate DSP node id '{node['id']}'.")
        node_ids.add(node["id"])

    macros = source.get("macros")
    if not isinstance(macros, list) or not (1 <= len(macros) <= MAX_MACROS):
        raise ValidationError(
            f"[{clean_id}] must define 1..{MAX_MACROS} macros (got {len(macros) if isinstance(macros, list) else 'non-list'})."
        )
    for m_idx, macro in enumerate(macros):
        if not isinstance(macro, dict):
            raise ValidationError(f"[{clean_id}] macro[{m_idx}] must be an object.")
        if not isinstance(macro.get("id"), str) or not macro["id"].strip():
            raise ValidationError(f"[{clean_id}] macro[{m_idx}] missing 'id'.")
        if not isinstance(macro.get("label"), str) or not macro["label"].strip():
            raise ValidationError(f"[{clean_id}] macro[{m_idx}] missing 'label'.")
        val = macro.get("value")
        if not isinstance(val, (int, float)) or not (0.0 <= float(val) <= 1.0):
            raise ValidationError(f"[{clean_id}] macro[{m_idx}].value must be in 0.0..=1.0.")
        targets = macro.get("targets")
        if not isinstance(targets, list) or not targets:
            raise ValidationError(f"[{clean_id}] macro[{m_idx}] must define at least one target.")
        for t_idx, target in enumerate(targets):
            if not isinstance(target, dict):
                raise ValidationError(f"[{clean_id}] macro[{m_idx}].targets[{t_idx}] must be an object.")
            if target.get("nodeId") not in node_ids:
                raise ValidationError(
                    f"[{clean_id}] macro[{m_idx}] references unknown nodeId '{target.get('nodeId')}'."
                )
            if not isinstance(target.get("param"), str) or not target["param"].strip():
                raise ValidationError(f"[{clean_id}] macro[{m_idx}].targets[{t_idx}] missing 'param'.")
            check_finite_numbers(target, f"{clean_id}.macros[{m_idx}].targets[{t_idx}]")

    return source


def build_voxpack_manifest(source: dict[str, Any]) -> dict[str, Any]:
    """Constructs the exact `VoxpackManifest` JSON object expected by `src-tauri/src/packs/mod.rs`."""
    return {
        "schemaVersion": SCHEMA_VERSION,
        "preset": {
            "id": source["id"],
            "name": source["nameFr"],
            "description": source["descriptionFr"],
            "author": source["author"],
            "category": source["category"],
            "tags": source["tags"],
            "performanceTier": source["performanceTier"],
            "builtIn": False,
            "source": "catalog",
            "catalogVersion": source["version"],
            "transitionMode": source.get("transitionMode", "crossfade"),
            "nodes": source["nodes"],
            "macros": source["macros"],
        },
    }


def encode_voxcode(manifest: dict[str, Any]) -> str:
    """Encodes a `VoxpackManifest` as `VOX1:<base64url>` (RFC 1951 raw Deflate + Base64URL no-pad)."""
    minified = json.dumps(manifest, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(minified) > VOXCODE_MAX_JSON_BYTES:
        raise ValidationError("VoxCode JSON exceeds 128 KiB limit.")
    compressor = zlib.compressobj(level=9, method=zlib.DEFLATED, wbits=-15)
    compressed = compressor.compress(minified) + compressor.flush()
    encoded = base64.urlsafe_b64encode(compressed).rstrip(b"=").decode("ascii")
    code = f"{VOXCODE_PREFIX}{encoded}"
    if len(code) > VOXCODE_MAX_CHARS:
        raise ValidationError("VoxCode exceeds 32 KiB limit.")
    return code


def decode_and_verify_voxcode(code: str) -> dict[str, Any]:
    """Round-trip verifies a `VOX1:...` string against VOXPACK_SPEC.md limits."""
    if not isinstance(code, str) or not code.startswith(VOXCODE_PREFIX):
        raise ValidationError("VoxCode must start with 'VOX1:'.")
    if len(code) > VOXCODE_MAX_CHARS:
        raise ValidationError("VoxCode exceeds 32 KiB limit.")
    payload = code[len(VOXCODE_PREFIX) :]
    padded = payload + ("=" * ((4 - len(payload) % 4) % 4))
    compressed = base64.urlsafe_b64decode(padded.encode("ascii"))
    decompressor = zlib.decompressobj(wbits=-15)
    raw = decompressor.decompress(compressed, VOXCODE_MAX_JSON_BYTES + 1)
    if len(raw) > VOXCODE_MAX_JSON_BYTES or decompressor.unconsumed_tail:
        raise ValidationError("VoxCode decompressed size exceeds 128 KiB limit.")
    manifest = json.loads(raw.decode("utf-8"))
    if manifest.get("schemaVersion") != SCHEMA_VERSION:
        raise ValidationError("VoxCode schemaVersion mismatch.")
    return manifest


def is_safe_zip_entry(name: str) -> bool:
    """Matches `validate_zip_entry_path` in `src-tauri/src/packs/mod.rs`."""
    if (
        "\x00" in name
        or ".." in name
        or name.startswith("/")
        or name.startswith("\\")
        or ":" in name
        or "\\" in name
    ):
        return False
    if name in ("manifest.json", "assets/"):
        return True
    if not name.startswith("assets/"):
        return False
    rest = name[len("assets/") :]
    if not rest or "/" in rest or ".." in rest or rest.startswith("."):
        return False
    ext = Path(rest).suffix.lstrip(".").lower()
    return ext in ALLOWED_ASSET_EXTENSIONS


def build_deterministic_voxpack_bytes(manifest: dict[str, Any], assets_dir: Path | None = None) -> bytes:
    """Produces a bit-for-bit reproducible `.voxpack` ZIP archive."""
    manifest_bytes = (json.dumps(manifest, indent=2, ensure_ascii=False) + "\n").encode("utf-8")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        info = zipfile.ZipInfo(filename="manifest.json", date_time=DETERMINISTIC_ZIP_DATETIME)
        info.compress_type = zipfile.ZIP_DEFLATED
        info.create_system = 3
        info.external_attr = DETERMINISTIC_FILE_ATTR
        zf.writestr(info, manifest_bytes)

        if assets_dir and assets_dir.is_dir():
            for asset_path in sorted(assets_dir.iterdir(), key=lambda p: p.name):
                if not asset_path.is_file():
                    continue
                entry_name = f"assets/{asset_path.name}"
                if not is_safe_zip_entry(entry_name):
                    raise ValidationError(f"Unsafe asset path rejected: {entry_name}")
                asset_info = zipfile.ZipInfo(filename=entry_name, date_time=DETERMINISTIC_ZIP_DATETIME)
                asset_info.compress_type = zipfile.ZIP_DEFLATED
                asset_info.create_system = 3
                asset_info.external_attr = DETERMINISTIC_FILE_ATTR
                zf.writestr(asset_info, asset_path.read_bytes())

    zip_bytes = buf.getvalue()
    if len(zip_bytes) > VOXPACK_MAX_BYTES:
        raise ValidationError(f".voxpack size {len(zip_bytes)} exceeds 10 MiB limit.")
    return zip_bytes


def audit_voxpack_bytes(zip_bytes: bytes, expected_id: str | None = None) -> dict[str, Any]:
    """Audits a `.voxpack` binary against every VOXPACK_SPEC.md security constraint."""
    if len(zip_bytes) > VOXPACK_MAX_BYTES:
        raise ValidationError(f".voxpack exceeds 10 MiB limit ({len(zip_bytes)} bytes).")

    total_uncompressed = 0
    manifest_obj: dict[str, Any] | None = None

    with zipfile.ZipFile(io.BytesIO(zip_bytes), mode="r") as zf:
        bad_file = zf.testzip()
        if bad_file is not None:
            raise ValidationError(f"Corrupt ZIP entry: {bad_file}")

        for info in zf.infolist():
            if not is_safe_zip_entry(info.filename):
                raise ValidationError(f"Unsafe ZIP entry rejected (path traversal/disallowed): {info.filename}")
            total_uncompressed += info.file_size
            if total_uncompressed > VOXPACK_MAX_UNCOMPRESSED_BYTES:
                raise ValidationError("Uncompressed ZIP size exceeds 24 MiB zip-bomb guard.")

            if info.filename == "manifest.json":
                raw = zf.read(info)
                manifest_obj = json.loads(raw.decode("utf-8"))

    if manifest_obj is None:
        raise ValidationError(".voxpack archive missing required root 'manifest.json'.")
    if manifest_obj.get("schemaVersion") != SCHEMA_VERSION:
        raise ValidationError(f"Unsupported manifest schemaVersion: {manifest_obj.get('schemaVersion')}")

    preset = manifest_obj.get("preset")
    if not isinstance(preset, dict):
        raise ValidationError("manifest.json missing 'preset' object.")

    preset_id = sanitize_preset_id(str(preset.get("id", "")))
    if not preset_id or preset_id == "original":
        raise ValidationError(f"Invalid preset id inside manifest.json: {preset.get('id')}")
    if expected_id is not None and preset_id != expected_id:
        raise ValidationError(f"Preset id mismatch: expected '{expected_id}', got '{preset_id}'.")

    nodes = preset.get("nodes", [])
    if not isinstance(nodes, list) or len(nodes) > MAX_DSP_NODES:
        raise ValidationError(f"[{preset_id}] exceeds MAX_DSP_NODES ({MAX_DSP_NODES}).")
    for idx, node in enumerate(nodes):
        validate_dsp_node(node, preset_id, idx)

    macros = preset.get("macros", [])
    if not isinstance(macros, list) or len(macros) > MAX_MACROS:
        raise ValidationError(f"[{preset_id}] exceeds MAX_MACROS ({MAX_MACROS}).")

    return manifest_obj


def load_sources(sources_dir: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    config_path = sources_dir / "catalog-config.json"
    if not config_path.is_file():
        raise ValidationError(f"Missing catalog config: {config_path}")
    config = json.loads(config_path.read_text(encoding="utf-8"))
    if config.get("schemaVersion") != SCHEMA_VERSION:
        raise ValidationError(f"Unsupported catalog-config schemaVersion: {config.get('schemaVersion')}")

    packs_dir = sources_dir / "packs"
    if not packs_dir.is_dir():
        raise ValidationError(f"Missing packs directory: {packs_dir}")

    by_id: dict[str, dict[str, Any]] = {}
    for pack_file in sorted(packs_dir.glob("*.json")):
        source = json.loads(pack_file.read_text(encoding="utf-8"))
        validate_voice_source(source, require_ultra_light=True)
        pid = source["id"]
        if pack_file.stem != pid:
            raise ValidationError(
                f"Filename '{pack_file.name}' must match voice id '{pid}.json'."
            )
        if pid in by_id:
            raise ValidationError(f"Duplicate voice source id '{pid}'.")
        by_id[pid] = source

    ordered_ids: list[str] = list(config.get("packOrder", []))
    voices: list[dict[str, Any]] = []
    seen: set[str] = set()
    for pid in ordered_ids:
        if pid not in by_id:
            raise ValidationError(f"packOrder references missing pack '{pid}'.")
        voices.append(by_id[pid])
        seen.add(pid)
    for pid in sorted(by_id.keys()):
        if pid not in seen:
            voices.append(by_id[pid])

    return config, voices


def build_base_download_url(repo_slug: str, release_tag: str) -> str:
    tag = release_tag.strip()
    if not tag:
        raise ValidationError("Release tag cannot be empty.")
    return validate_github_https_url(f"https://github.com/{repo_slug}/releases/download/{tag}")


def cmd_build(args: argparse.Namespace) -> int:
    sources_dir = Path(args.sources).resolve()
    output_dir = Path(args.output).resolve()
    catalog_out = Path(args.catalog_out).resolve()

    config, voices = load_sources(sources_dir)
    repo_slug = str(config.get("repoSlug", "CyprienCAV/voxlab-catalog"))
    release_tag = args.release_tag or str(config.get("defaultReleaseTag", "v1.0.0"))
    base_download_url = args.base_url or build_base_download_url(repo_slug, release_tag)
    base_download_url = validate_github_https_url(base_download_url).rstrip("/")

    updated_at = args.updated_at or str(
        config.get("updatedAt") or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    )

    packs_out_dir = output_dir / "packs"
    packs_out_dir.mkdir(parents=True, exist_ok=True)

    catalog_packs: list[dict[str, Any]] = []
    checksum_lines: list[str] = []

    print(f"Building {len(voices)} VOXLAB packs for release {release_tag} -> {packs_out_dir}")

    for source in voices:
        voice_id = source["id"]
        manifest = build_voxpack_manifest(source)
        assets_dir = sources_dir / "packs" / voice_id / "assets"
        zip_bytes = build_deterministic_voxpack_bytes(
            manifest, assets_dir if assets_dir.is_dir() else None
        )

        # Immediate self-audit of the generated .voxpack archive
        audit_voxpack_bytes(zip_bytes, expected_id=voice_id)

        sha256 = hashlib.sha256(zip_bytes).hexdigest()
        size_bytes = len(zip_bytes)
        voxcode = encode_voxcode(manifest)
        decoded_manifest = decode_and_verify_voxcode(voxcode)
        if decoded_manifest["preset"]["id"] != voice_id:
            raise ValidationError(f"[{voice_id}] VoxCode round-trip id mismatch.")

        download_url = validate_github_https_url(f"{base_download_url}/{voice_id}.voxpack")

        out_path = packs_out_dir / f"{voice_id}.voxpack"
        out_path.write_bytes(zip_bytes)
        checksum_lines.append(f"{sha256}  {voice_id}.voxpack")

        catalog_packs.append(
            {
                "id": voice_id,
                "name": source["nameFr"],
                "nameEn": source["nameEn"],
                "description": source["descriptionFr"],
                "descriptionEn": source["descriptionEn"],
                "author": source["author"],
                "version": source["version"],
                "category": source["category"],
                "tags": source["tags"],
                "performanceTier": source["performanceTier"],
                "requiresGpu": source.get("requiresGpu", False),
                "sizeBytes": size_bytes,
                "sha256": sha256,
                "downloadUrl": download_url,
                "previewUrl": None,
                "voxcode": voxcode,
            }
        )

        print(
            f"  [OK] {voice_id:<22} | {size_bytes:>5} B | "
            f"{len(source['nodes'])} nodes | {len(source['macros'])} macros | sha256={sha256[:12]}..."
        )

    sums_path = output_dir / "SHA256SUMS.txt"
    sums_path.write_text("\n".join(checksum_lines) + "\n", encoding="utf-8")

    catalog_doc = {
        "schemaVersion": SCHEMA_VERSION,
        "updatedAt": updated_at,
        "packs": catalog_packs,
    }
    catalog_out.parent.mkdir(parents=True, exist_ok=True)
    catalog_out.write_text(
        json.dumps(catalog_doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )

    print(f"\nGenerated {len(catalog_packs)} .voxpack archives, {sums_path.name}, and {catalog_out}")
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    sources_dir = Path(args.sources).resolve()
    output_dir = Path(args.output).resolve()
    catalog_path = Path(args.catalog).resolve()

    if not catalog_path.is_file():
        raise ValidationError(f"Catalog file not found: {catalog_path}")

    config, voices = load_sources(sources_dir)
    repo_slug = str(config.get("repoSlug", "CyprienCAV/voxlab-catalog"))
    expected_tag = args.expected_tag or str(config.get("defaultReleaseTag", "v1.0.0"))
    expected_prefix = build_base_download_url(repo_slug, expected_tag).rstrip("/")

    doc = json.loads(catalog_path.read_text(encoding="utf-8"))
    if doc.get("schemaVersion") != SCHEMA_VERSION:
        raise ValidationError(f"Invalid catalog.json schemaVersion: {doc.get('schemaVersion')}")
    packs = doc.get("packs")
    if not isinstance(packs, list) or len(packs) != len(voices):
        raise ValidationError(
            f"catalog.json pack count ({len(packs) if isinstance(packs, list) else 'invalid'}) "
            f"does not match sources ({len(voices)})."
        )

    packs_out_dir = output_dir / "packs"
    seen_ids: set[str] = set()
    sources_by_id = {v["id"]: v for v in voices}

    for entry in packs:
        pid = entry.get("id")
        if pid not in sources_by_id:
            raise ValidationError(f"catalog.json contains unknown pack id '{pid}'.")
        if pid in seen_ids:
            raise ValidationError(f"Duplicate pack id '{pid}' in catalog.json.")
        seen_ids.add(pid)

        # Validate required bilingual + metadata fields
        for field in ("name", "nameEn", "description", "descriptionEn", "author", "version"):
            val = entry.get(field)
            if not isinstance(val, str) or not val.strip():
                raise ValidationError(f"[{pid}] catalog.json missing non-empty '{field}'.")
        if entry.get("performanceTier") != "ultra-light":
            raise ValidationError(
                f"[{pid}] expected performanceTier='ultra-light', got '{entry.get('performanceTier')}'."
            )

        # Validate HTTPS download URL
        dl_url = validate_github_https_url(str(entry.get("downloadUrl", "")))
        expected_url = f"{expected_prefix}/{pid}.voxpack"
        if dl_url != expected_url:
            raise ValidationError(
                f"[{pid}] downloadUrl mismatch: expected '{expected_url}', got '{dl_url}'."
            )

        sha = str(entry.get("sha256", ""))
        if not SHA256_RE.match(sha):
            raise ValidationError(f"[{pid}] invalid sha256 hex: '{sha}'.")

        size_bytes = entry.get("sizeBytes")
        if not isinstance(size_bytes, int) or size_bytes <= 0 or size_bytes > VOXPACK_MAX_BYTES:
            raise ValidationError(f"[{pid}] invalid sizeBytes: {size_bytes}.")

        # Verify VoxCode round-trip
        voxcode = entry.get("voxcode")
        if not isinstance(voxcode, str):
            raise ValidationError(f"[{pid}] missing voxcode.")
        vc_manifest = decode_and_verify_voxcode(voxcode)
        if vc_manifest["preset"]["id"] != pid:
            raise ValidationError(f"[{pid}] voxcode preset.id mismatch.")

        # Verify generated .voxpack archive on disk matches exact size & SHA-256
        archive_path = packs_out_dir / f"{pid}.voxpack"
        if not archive_path.is_file():
            raise ValidationError(f"[{pid}] missing generated archive: {archive_path}")
        raw_bytes = archive_path.read_bytes()
        audit_voxpack_bytes(raw_bytes, expected_id=pid)

        actual_size = len(raw_bytes)
        actual_sha = hashlib.sha256(raw_bytes).hexdigest()
        if actual_size != size_bytes:
            raise ValidationError(
                f"[{pid}] sizeBytes mismatch: catalog={size_bytes}, disk={actual_size}."
            )
        if actual_sha != sha:
            raise ValidationError(
                f"[{pid}] sha256 mismatch: catalog={sha}, disk={actual_sha}."
            )

    # Optionally check root catalog.json matches generated catalog.json (ignoring updatedAt)
    if args.compare_catalog:
        other_path = Path(args.compare_catalog).resolve()
        if not other_path.is_file():
            raise ValidationError(f"Comparison catalog not found: {other_path}")
        other_doc = json.loads(other_path.read_text(encoding="utf-8"))
        if other_doc.get("schemaVersion") != doc.get("schemaVersion") or other_doc.get("packs") != doc.get("packs"):
            raise ValidationError(
                f"Committed {other_path.name} is out of sync with sources/packs/. "
                f"Re-run: python3 scripts/build_catalog.py build --release-tag {expected_tag}"
            )

    print(
        f"[VERIFIED] All {len(packs)} packs in {catalog_path.name} match deterministic .voxpack "
        f"archives (schema v{SCHEMA_VERSION}, exact sizeBytes, exact SHA-256, zero path traversal, "
        f"valid HTTPS URLs for {expected_tag})."
    )
    return 0


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="VOXLAB deterministic .voxpack catalog builder & strict validator"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_build = sub.add_parser("build", help="Generate deterministic .voxpack archives and catalog.json")
    p_build.add_argument("--sources", default="sources", help="Path to sources/ directory")
    p_build.add_argument("--output", default="dist", help="Directory for generated packs/ and SHA256SUMS.txt")
    p_build.add_argument("--catalog-out", default="catalog.json", help="Path to write catalog.json")
    p_build.add_argument("--release-tag", default=None, help="GitHub Release tag (e.g. v1.0.0)")
    p_build.add_argument("--base-url", default=None, help="Optional override for download base URL")
    p_build.add_argument("--updated-at", default=None, help="Optional ISO-8601 UTC timestamp for updatedAt")

    p_verify = sub.add_parser("verify", help="Strictly validate catalog.json and generated .voxpack files")
    p_verify.add_argument("--sources", default="sources", help="Path to sources/ directory")
    p_verify.add_argument("--output", default="dist", help="Directory containing generated packs/*.voxpack")
    p_verify.add_argument("--catalog", default="catalog.json", help="Path to catalog.json to validate")
    p_verify.add_argument("--expected-tag", default=None, help="Expected GitHub Release tag in downloadUrl")
    p_verify.add_argument(
        "--compare-catalog",
        default=None,
        help="Optional second catalog.json (e.g. committed root catalog.json) to assert pack equality",
    )

    return parser.parse_args(argv)


def main(argv: list[str]) -> int:
    args = parse_args(argv)
    try:
        if args.command == "build":
            return cmd_build(args)
        if args.command == "verify":
            return cmd_verify(args)
        raise ValidationError(f"Unknown command: {args.command}")
    except ValidationError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
