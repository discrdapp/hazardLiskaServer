"""Normalize dataset labels without ever assuming the order of the classes."""

import json
from pathlib import Path

CARDS = tuple(
    json.loads(
        (
            Path(__file__).resolve().parents[2] / "packages/shared-types/cards.json"
        ).read_text()
    )["cards"]
)


def normalize_label(value: str) -> str:
    label = value.strip().upper() if isinstance(value, str) else ""
    if label in ("CARD_BACK", "HIDDEN"):
        return "HIDDEN"
    if label not in CARDS:
        raise ValueError(f"Unknown card class: {value!r}")
    return label


def class_map(names):
    if isinstance(names, dict):
        indexed = {int(i): v for i, v in names.items()}
        if set(indexed) != set(range(len(names))):
            raise ValueError("Class indices must be consecutive from 0")
        names = [indexed[i] for i in range(len(names))]
    codes = tuple(map(normalize_label, names))
    if len(set(codes)) != len(codes) or not set(CARDS).issubset(codes):
        raise ValueError("Expected 52 distinct cards and optionally CARD_BACK")
    return codes
