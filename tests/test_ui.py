"""Tests for UI selection helpers."""

from unittest.mock import patch

import questionary
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from dion.ui import questionary_select


def test_questionary_select_renders_ansi_choices_as_formatted_text():
    """ANSI-styled choice labels must be converted to formatted-text lists for questionary."""
    captured_questions = []
    real_select = questionary.select

    with create_pipe_input() as pipe_input:
        pipe_input.send_text("\r")

        def wrapped_select(*args, **kwargs):
            q = real_select(*args, input=pipe_input, output=DummyOutput(), **kwargs)
            captured_questions.append(q)
            return q

        choices = [
            ("\033[2m[  0/26]\033[0m Season 1 (26 episodes)", 1),
            ("\033[32m[✓ 48/48]\033[0m Season 2 (48 episodes)", 2),
        ]

        with patch("dion.ui.questionary.select", side_effect=wrapped_select):
            selected = questionary_select("Select season", choices)

    assert selected == 1
    assert len(captured_questions) == 1

    ic = next(
        c
        for c in captured_questions[0].application.layout.find_all_controls()
        if hasattr(c, "get_pointed_at")
    )
    for choice in ic.choices:
        assert isinstance(choice.title, list)

    rendered = "".join(text for _, text in ic._get_choice_tokens())
    assert "ANSI(" not in rendered
    assert "\x1b" not in rendered
    assert "[  0/26] Season 1 (26 episodes)" in rendered
    assert "[✓ 48/48] Season 2 (48 episodes)" in rendered
