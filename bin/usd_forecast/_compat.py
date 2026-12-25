"""Helpers for the router's Python 3.8 baseline."""


def zip_equal(first, *rest):
    """Zip sequences of equal length, as checked by zip(strict=True) in Python 3.10."""
    if any(len(first) != len(sequence) for sequence in rest):
        raise ValueError("expected sequences of equal length")
    return zip(first, *rest)
