from __future__ import annotations

from markbot.api import style


def test_width_ignores_ansi_and_counts_cjk_as_two():
    assert style.width("ab") == 2
    assert style.width("中文") == 4
    assert style.width(style.paint("中文", "red")) == 4


def test_paint_is_noop_when_disabled():
    style.set_enabled(False)
    try:
        assert style.paint("error:", "red", "bold") == "error:"
    finally:
        style.set_enabled(None)


def test_paint_emits_ansi_when_forced():
    style.set_enabled(True)
    try:
        rendered = style.paint("ok", "green")
        assert rendered.startswith("\x1b[32m")
        assert rendered.endswith("\x1b[0m")
        assert style.width(rendered) == 2
    finally:
        style.set_enabled(None)


def test_orange_uses_256_color_code():
    style.set_enabled(True)
    try:
        rendered = style.paint("MarkBot :", "orange", "bold")
        assert rendered.startswith("\x1b[38;5;208;1m")
        assert style.width(rendered) == len("MarkBot :")
    finally:
        style.set_enabled(None)


def test_box_lines_share_one_display_width():
    style.set_enabled(True)
    try:
        lines = style.box(
            ["provider   EchoProvider", "权限       standard"],
            title="markbot 0.1.0",
        )
    finally:
        style.set_enabled(None)
    assert len(lines) == 4
    assert len({style.width(line) for line in lines}) == 1
    assert style.width(lines[0]) == style.width(lines[-1])
