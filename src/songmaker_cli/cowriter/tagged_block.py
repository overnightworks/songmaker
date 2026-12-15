"""A named block of text the co-writer sees, wrapped in its own tag."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class TaggedBlock:
    name: str
    body: str
    preface: str | None = None

    def render(self) -> str:
        tagged = f"<{self.name}>\n{self.body}\n</{self.name}>"
        if self.preface is None:
            return tagged
        return f"{self.preface}\n{tagged}"
