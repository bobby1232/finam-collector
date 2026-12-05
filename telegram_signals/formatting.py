"""Shared lightweight report formatting."""


def number(value: float | None) -> str:
    if value is None:
        return "—"
    return f"{value:,.4f}".rstrip("0").rstrip(".").replace(",", " ").replace(".", ",")
