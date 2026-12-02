# SPDX-License-Identifier: GPL-3.0-or-later
"""Security validation helpers: path traversal, volume labels, SHA-256, media rules."""

from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path, PurePosixPath
from typing import Iterable, List, Tuple

from openburnbolt_shared.schemas import EraseMode, MediaProfile

VOLUME_LABEL_RE = re.compile(r"^[A-Za-z0-9 _.-]{1,32}$")
SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")

REWRITABLE_PROFILES = {
    MediaProfile.CD_RW,
    MediaProfile.DVD_RW_SEQ,
    MediaProfile.DVD_RW_RO,
    MediaProfile.DVD_PLUS_RW,
}

WRITE_ONCE_PROFILES = {
    MediaProfile.CD_R,
    MediaProfile.DVD_R,
    MediaProfile.DVD_PLUS_R,
    MediaProfile.DVD_R_DL,
    MediaProfile.DVD_PLUS_R_DL,
}

DEFAULT_PROFILE_CAPACITY: dict[MediaProfile, int] = {
    MediaProfile.CD_R: 700 * 1024 * 1024,
    MediaProfile.CD_RW: 700 * 1024 * 1024,
    MediaProfile.DVD_R: 4_700_000_000,
    MediaProfile.DVD_RW_SEQ: 4_700_000_000,
    MediaProfile.DVD_RW_RO: 4_700_000_000,
    MediaProfile.DVD_PLUS_R: 4_700_000_000,
    MediaProfile.DVD_PLUS_RW: 4_700_000_000,
    MediaProfile.DVD_R_DL: 8_500_000_000,
    MediaProfile.DVD_PLUS_R_DL: 8_500_000_000,
}


class ValidationError(ValueError):
    """Raised when user-supplied path, label, hash, or media parameter is unsafe."""


def validate_relative_path(raw_path: str) -> str:
    """Validate and normalize a relative POSIX path inside a disc/staging root.

    Rejects NUL bytes, absolute paths, drive prefixes, backslashes, and '..' traversal.
    """
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ValidationError("Caminho relativo vazio ou inválido.")
    if "\x00" in raw_path:
        raise ValidationError("Caminho contém byte NUL proibido.")
    if "\\" in raw_path:
        raise ValidationError("Separador invertido não permitido em caminho relativo.")
    if raw_path.startswith("/") or raw_path.startswith("~"):
        raise ValidationError("Caminhos absolutos não são permitidos.")
    first_seg = raw_path.split("/")[0]
    if len(first_seg) >= 2 and first_seg[1] == ":":
        raise ValidationError("Prefixo de unidade não permitido.")

    parts: List[str] = []
    for part in raw_path.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise ValidationError("Travessia de diretório ('..') proibida.")
        parts.append(part)

    if not parts:
        raise ValidationError("Caminho relativo sem nome de arquivo.")

    normalized = str(PurePosixPath(*parts))
    if len(normalized.encode("utf-8")) > 512:
        raise ValidationError("Caminho relativo excede o limite de 512 bytes.")
    return normalized


def safe_resolve_under(base_dir: Path, relative_path: str) -> Path:
    """Resolve relative_path strictly inside base_dir, rejecting symlink escapes."""
    clean_rel = validate_relative_path(relative_path)
    base_resolved = base_dir.resolve()
    target = (base_resolved / clean_rel).resolve()
    try:
        target.relative_to(base_resolved)
    except ValueError as exc:
        raise ValidationError("Caminho resolvido escapa do diretório de staging.") from exc
    return target


def validate_volume_label(label: str) -> str:
    """Validate ISO 9660 volume label strictly against shell/control characters."""
    if not isinstance(label, str):
        raise ValidationError("Rótulo de volume inválido.")
    cleaned = label.strip()
    if not cleaned:
        return "OPENBURNBOLT"
    if not VOLUME_LABEL_RE.match(cleaned):
        raise ValidationError(
            "Rótulo de volume deve conter apenas letras, números, espaço, '_', '-' ou '.' (máx. 32 caracteres)."
        )
    return cleaned


def validate_sha256_hex(digest: str) -> str:
    """Validate a lowercase 64-char SHA-256 hex digest."""
    if not isinstance(digest, str):
        raise ValidationError("Hash SHA-256 inválido.")
    low = digest.strip().lower()
    if not SHA256_HEX_RE.match(low):
        raise ValidationError("Hash SHA-256 malformado (esperados 64 dígitos hexadecimais).")
    return low


def sha256_file(path: Path, max_bytes: int | None = None, chunk_size: int = 1024 * 1024) -> str:
    """Compute SHA-256 hex digest of a file in streaming chunks."""
    h = hashlib.sha256()
    remaining = max_bytes
    with path.open("rb") as fh:
        while True:
            to_read = chunk_size if remaining is None else min(chunk_size, remaining)
            if to_read <= 0:
                break
            chunk = fh.read(to_read)
            if not chunk:
                break
            h.update(chunk)
            if remaining is not None:
                remaining -= len(chunk)
    return h.hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def is_rewritable_profile(profile: MediaProfile) -> bool:
    return profile in REWRITABLE_PROFILES


def supported_erase_modes_for(profile: MediaProfile) -> List[EraseMode]:
    """Return allowed erase/format modes according to physical media profile rules."""
    if profile == MediaProfile.CD_RW:
        return [EraseMode.FAST, EraseMode.FULL]
    if profile == MediaProfile.DVD_RW_SEQ:
        return [EraseMode.FAST, EraseMode.FULL, EraseMode.RESTRICTED_OVERWRITE]
    if profile == MediaProfile.DVD_RW_RO:
        return [EraseMode.FAST, EraseMode.DEFORMAT]
    if profile == MediaProfile.DVD_PLUS_RW:
        return [EraseMode.FAST, EraseMode.FULL]
    return []


def collect_local_files_manifest(paths: Iterable[Path]) -> Tuple[List[Tuple[Path, str, int, str]], int]:
    """Walk selected local files/folders without exposing local absolute paths in manifest."""
    collected: List[Tuple[Path, str, int, str]] = []
    seen_rel: set[str] = set()
    total_bytes = 0

    for item in paths:
        p = Path(item)
        if p.is_symlink() or not p.exists():
            continue
        if p.is_file():
            rel = validate_relative_path(p.name)
            if rel in seen_rel:
                continue
            seen_rel.add(rel)
            size = p.stat().st_size
            digest = sha256_file(p)
            collected.append((p, rel, size, digest))
            total_bytes += size
        elif p.is_dir():
            root_name = p.name
            for dirpath, _dirnames, filenames in os.walk(p, followlinks=False):
                for fname in sorted(filenames):
                    fpath = Path(dirpath) / fname
                    if fpath.is_symlink() or not fpath.is_file():
                        continue
                    rel_inner = fpath.relative_to(p).as_posix()
                    rel = validate_relative_path(f"{root_name}/{rel_inner}")
                    if rel in seen_rel:
                        continue
                    seen_rel.add(rel)
                    size = fpath.stat().st_size
                    digest = sha256_file(fpath)
                    collected.append((fpath, rel, size, digest))
                    total_bytes += size

    return collected, total_bytes


def format_bytes(num_bytes: int) -> str:
    """Human-readable size formatter (pt_BR style)."""
    if num_bytes < 1024:
        return f"{num_bytes} B"
    value = float(num_bytes)
    for unit in ("KiB", "MiB", "GiB", "TiB"):
        value /= 1024.0
        if value < 1024.0 or unit == "TiB":
            return f"{value:.2f} {unit}".replace(".", ",")
    return f"{num_bytes} B"
