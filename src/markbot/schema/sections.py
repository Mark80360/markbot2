"""按优先级组装带预算的文本分节（纯规则，无 I/O）。

内核上下文与记忆整理器共用同一套口径：高优先级分节优先保留，放不下的分节
显式留下省略标记，禁止静默消失。放进 ``schema`` 是因为两处都依赖它，而
``memory`` 不能反向依赖 ``kernel``。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class Section:
    name: str
    text: str
    priority: int
    hard: bool = False
    cap: int | None = None
    allow_partial: bool = False


def compose_sections(sections: list[Section], budget: int) -> str:
    fixed = [section for section in sections if section.hard]
    rest = sorted(
        (section for section in sections if not section.hard),
        key=lambda section: section.priority,
        reverse=True,
    )
    kept = [section.text.strip() for section in fixed if section.text.strip()]
    remaining = budget - sum(len(text) for text in kept)
    dropped: list[str] = []
    for section in rest:
        text = section.text.strip()
        if not text:
            continue
        if section.cap is not None:
            text = text[: section.cap]
        if len(text) <= remaining:
            kept.append(text)
            remaining -= len(text)
        elif section.allow_partial and remaining >= 50:
            kept.append(text[:remaining] + f"\n[… 已省略，完整内容见 {section.name}]")
            remaining = 0
        else:
            dropped.append(section.name)
    if dropped:
        kept.append(f"[本轮省略：{'、'.join(dropped)}]")
    return "\n\n".join(kept)


__all__ = ["Section", "compose_sections"]
