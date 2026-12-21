"""Synthetic menus and prompts only. No agent, profile, or live terminal is used."""
import json
from unittest.mock import Mock

import pytest

import agy_screen
import seat_spec
import seat_switch


def test_only_listed_models_with_a_session_choice_are_offered(tmp_path):
    cache = tmp_path / "models.json"
    model = {
        "slug": "example", "display_name": "Example", "visibility": "list",
        "supported_reasoning_levels": ["high", {"effort": "low"}],
        "default_reasoning_level": "high",
    }
    cache.write_text(json.dumps({"models": [
        model, {**model, "visibility": "hidden"}, {**model, "slug": "--flag"},
        {**model, "supported_reasoning_levels": ["low"]},
    ]}), encoding="utf-8")
    before = cache.read_bytes()
    models = seat_spec.codex_models(cache)
    assert seat_spec.offered(models) == [
        {"id": "example", "label": "Example", "efforts": ["low", "high"], "defaultEffort": "high"}
    ]
    assert seat_spec.codex_footer(["Context 0% used \u00b7 Example low \u00b7 Ready"], models) == {
        "model": "example", "effort": "low",
    }
    assert cache.read_bytes() == before


@pytest.mark.parametrize("session_only", [True, False])
def test_switch_never_saves_a_pc_default(session_only):
    model = ["Select Model and Effort", "\u203a 1. Example", "enter select \u00b7 esc back"]
    keys = "enter default \u00b7 " + ("s session \u00b7 " if session_only else "") + "esc back"
    effort = ["Select Reasoning Level for Example", "\u203a 1. High", keys]
    console = Mock()
    console.lines.side_effect = [[], model, effort, *([[], []] if session_only else [effort, [], []])]
    console.submit.return_value = console.press.return_value = True
    if session_only:
        seat_switch.switch_codex(console, "Example", "high", lambda rows: not rows)
    else:
        with pytest.raises(seat_switch.SwitchError, match="specNotSwitched"):
            seat_switch.switch_codex(console, "Example", "high", lambda rows: not rows)
    console.submit.assert_called_once_with("/model")
    assert [call.args[0] for call in console.press.call_args_list] == ["enter", "s" if session_only else "esc"]


def test_busy_seat_takes_no_input():
    console = Mock()
    console.lines.return_value = ["draft"]
    with pytest.raises(seat_switch.SwitchError, match="termNotReady"):
        seat_switch.switch_codex(console, "Example", "high", lambda rows: not rows)
    console.press.assert_not_called()
    console.submit.assert_not_called()


def test_agy_efforts_share_one_model():
    models = seat_spec.agy_models("demo-high\tDemo (High)\ndemo-medium\tDemo (Medium)\n")
    assert seat_spec.offered(models) == [
        {"id": "demo", "label": "Demo", "efforts": ["medium", "high"], "defaultEffort": "medium"}
    ]


def test_folder_question_is_bound_to_folder_and_process():
    rows = [
        "Accessing workspace:", "example", " project",
        "Do you trust the contents of this project?",
        "Yes, I trust this folder", "> No, exit",
        "\u2191/\u2193 Navigate \u00b7 enter Confirm", "auto \u00b7 Demo",
    ]
    question = agy_screen.trust_question(rows, agent_process=10)
    assert question["cursor"] == 2 and question["startup"]
    assert "exampleproject" in question["ask"]["question"]
    assert agy_screen.trust_question(rows, agent_process=11)["fingerprint"] != question["fingerprint"]
    changed = [rows[0], "another", *rows[2:]]
    assert agy_screen.trust_question(changed, agent_process=10)["fingerprint"] != question["fingerprint"]
    assert agy_screen.trust_question(rows[1:]) is None
    assert agy_screen.trust_question([*rows[:4], "> " + rows[4], *rows[5:]]) is None
