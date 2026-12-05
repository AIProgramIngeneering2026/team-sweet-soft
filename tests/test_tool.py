"""Тесты контракта результата Tool."""

from __future__ import annotations

import pytest

from sweetsoft.core import SkippedItem, ToolError, ToolResult


def test_done_result_is_valid():
    result = ToolResult(status="done", data={"total": 10})

    assert result.skipped == []
    assert result.warnings == []


def test_partial_result_requires_skipped_list():
    with pytest.raises(ValueError):
        ToolResult(status="partial", data={})


def test_done_result_cannot_have_skipped():
    with pytest.raises(ValueError):
        ToolResult(status="done", data={}, skipped=[SkippedItem(item="x", reason="corrupted_replay")])


def test_unknown_status_is_rejected():
    with pytest.raises(ValueError):
        ToolResult(status="ok", data={})


def test_partial_result_with_valid_skipped():
    result = ToolResult(
        status="partial",
        data={},
        skipped=[SkippedItem(item="params.replays[3]", reason="corrupted_replay")]
    )
    assert len(result.skipped) == 1
    assert result.skipped[0].item == "params.replays[3]"
    assert result.skipped[0].reason == "corrupted_replay"


def test_skipped_item_with_invalid_reason():
    with pytest.raises(ValueError, match="неизвестная причина пропуска"):
        SkippedItem(item="x", reason="unknown_reason")  # type: ignore


@pytest.mark.parametrize(
    "reason",
    ["corrupted_replay", "not_sc2_replay", "bot_not_in_replay", "not_1v1"],
)
def test_skipped_item_accepts_every_reason_from_contract(reason):
    item = SkippedItem(item="params.replays[0]", reason=reason)

    assert item.item == "params.replays[0]"
    assert item.reason == reason


@pytest.mark.parametrize(
    "status,skipped,expected_error",
    [
        # done без пропущенного — это норма
        ("done", [], None),
        # partial без пропущенного не бывает
        ("partial", [], ValueError),
        # done не может содержать пропущенное, это уже partial
        ("done", [SkippedItem(item="x", reason="not_1v1")], ValueError),
        # статусов вне контракта нет
        ("failed", [], ValueError),
        ("", [], ValueError),
    ],
)
def test_tool_result_status_and_skipped_combinations(status, skipped, expected_error):
    if expected_error is None:
        result = ToolResult(status=status, data={}, skipped=skipped)
        assert result.status == status
        assert result.skipped == skipped
        return

    with pytest.raises(expected_error):
        ToolResult(status=status, data={}, skipped=skipped)


def test_tool_result_skipped_must_be_skipped_items():
    # в skipped допускаются только объекты SkippedItem, а не голые строки
    with pytest.raises(TypeError):
        ToolResult(status="partial", data={}, skipped=["corrupted_replay"])  # type: ignore


def test_tool_error_keeps_code_and_message():
    error = ToolError(code="invalid_params", message="не передан список реплеев")

    # ошибка должна сохранять код и сообщение без искажений
    assert error.code == "invalid_params"
    assert error.message == "не передан список реплеев"

