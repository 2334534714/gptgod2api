"""Virtual device identity generator for per-account isolation in GPTGodPool."""

from __future__ import annotations

import hashlib
import secrets
import uuid

_DEVICE_PREFIXES = ("DESKTOP", "WIN11", "WORKSTATION", "LAPTOP", "DEVBOX")


def normalize_device_id(value: str) -> str:
    return value.strip().lower()


def is_valid_device_id(value: str | None) -> bool:
    if not isinstance(value, str):
        return False
    raw = normalize_device_id(value)
    if not raw:
        return False
    try:
        return str(uuid.UUID(raw)) == raw
    except ValueError:
        return False


def compute_device_hash(device_id: str) -> str:
    return hashlib.sha256(normalize_device_id(device_id).encode("utf-8")).hexdigest()


def generate_device_name(device_id: str) -> str:
    digest = compute_device_hash(device_id)
    prefix = _DEVICE_PREFIXES[int(digest[:2], 16) % len(_DEVICE_PREFIXES)]
    return f"{prefix}-{digest[2:9].upper()}"


def generate_device_id() -> str:
    return str(uuid.uuid4())


def generate_unique_device(existing_ids: set[str] | None = None) -> dict[str, str]:
    used = {normalize_device_id(x) for x in (existing_ids or set()) if isinstance(x, str) and x.strip()}
    for _ in range(128):
        candidate = generate_device_id()
        if candidate not in used:
            return {
                "device_id": candidate,
                "device_hash": compute_device_hash(candidate),
                "device_name": generate_device_name(candidate),
            }
    fallback = str(uuid.UUID(bytes=secrets.token_bytes(16), version=4))
    return {
        "device_id": fallback,
        "device_hash": compute_device_hash(fallback),
        "device_name": generate_device_name(fallback),
    }
