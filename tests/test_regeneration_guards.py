"""Tests for locking AI tools and capping report regenerations."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.services.assessment_task_analysis import AssessmentTaskAnalysisService
from app.services.career_intelligence_report import (
    MAX_REPORT_GENERATIONS,
    CareerIntelligenceReportService,
)


def _row(*, components=None, recommended_tools=None):
    return SimpleNamespace(
        task_id=uuid4(),
        task=SimpleNamespace(title="Campaign Planning"),
        components=components or [],
        recommended_tools=recommended_tools or [],
        category="BLEND",
        rationale="r",
        reason="why",
        next_actions=[],
        auto_potential=50,
        risk_level="Medium",
        future_impact="Medium",
    )


def test_rows_have_ai_tools_edge_cases():
    svc = AssessmentTaskAnalysisService()

    assert svc._rows_have_ai_tools([_row(components=[{"name": "Draft", "tools": []}])]) is False
    assert (
        svc._rows_have_ai_tools(
            [
                _row(components=[{"name": "Draft", "tools": [{"name": "ChatGPT"}]}]),
                _row(components=[{"name": "Review", "tools": []}]),
            ]
        )
        is False
    )
    assert (
        svc._rows_have_ai_tools(
            [_row(components=[{"name": "Draft", "tools": [{"name": "ChatGPT"}]}])]
        )
        is True
    )
    assert svc._rows_have_ai_tools([_row(components=[], recommended_tools=[])]) is False
    assert svc._rows_have_ai_tools([_row(components=[], recommended_tools=["ChatGPT"])]) is True


@pytest.mark.asyncio
async def test_generate_ai_tools_skips_llm_when_locked_and_unchanged():
    user_id = uuid4()
    assessment_id = uuid4()
    assessment = SimpleNamespace(
        id=assessment_id,
        task_analysis_input_hash="same-hash",
        ai_toolkit_json={"tools": [{"name": "ChatGPT"}]},
    )
    rows = [_row(components=[{"name": "Draft", "tools": [{"name": "ChatGPT"}]}])]

    repo = SimpleNamespace(list_for_assessment=AsyncMock(return_value=rows))
    svc = AssessmentTaskAnalysisService(repository=repo)
    db = SimpleNamespace(commit=AsyncMock())
    sentinel_response = SimpleNamespace(analyses=[])

    with (
        patch.object(svc, "_get_owned_assessment", AsyncMock(return_value=assessment)),
        patch(
            "app.services.assessment_task_analysis.competency_mapping_repo.get_by_assessment_id",
            AsyncMock(return_value=SimpleNamespace(final_output_json={})),
        ),
        patch(
            "app.services.assessment_task_analysis.assessment_task_repo.list_for_assessment",
            AsyncMock(return_value=[]),
        ),
        patch(
            "app.services.assessment_task_analysis.compute_task_analysis_input_hash",
            return_value="same-hash",
        ),
        patch(
            "app.services.assessment_task_analysis.recommend_tools_for_tasks",
            AsyncMock(),
        ) as mock_llm,
        patch.object(svc, "get_analysis", AsyncMock(return_value=sentinel_response)) as mock_get,
    ):
        result = await svc.generate_ai_tools(db, user_id, assessment_id)

    assert result is sentinel_response
    mock_llm.assert_not_awaited()
    mock_get.assert_awaited_once_with(db, user_id, assessment_id)


@pytest.mark.asyncio
async def test_generate_ai_tools_rejects_when_tasks_changed_after_3b():
    user_id = uuid4()
    assessment_id = uuid4()
    assessment = SimpleNamespace(
        id=assessment_id,
        task_analysis_input_hash="old-hash",
        ai_toolkit_json={"tools": [{"name": "ChatGPT"}]},
    )
    rows = [_row(components=[{"name": "Draft", "tools": [{"name": "ChatGPT"}]}])]

    repo = SimpleNamespace(list_for_assessment=AsyncMock(return_value=rows))
    svc = AssessmentTaskAnalysisService(repository=repo)
    db = SimpleNamespace(commit=AsyncMock())

    with (
        patch.object(svc, "_get_owned_assessment", AsyncMock(return_value=assessment)),
        patch(
            "app.services.assessment_task_analysis.competency_mapping_repo.get_by_assessment_id",
            AsyncMock(return_value=SimpleNamespace(final_output_json={})),
        ),
        patch(
            "app.services.assessment_task_analysis.assessment_task_repo.list_for_assessment",
            AsyncMock(return_value=[]),
        ),
        patch(
            "app.services.assessment_task_analysis.compute_task_analysis_input_hash",
            return_value="new-hash",
        ),
        patch(
            "app.services.assessment_task_analysis.recommend_tools_for_tasks",
            AsyncMock(),
        ) as mock_llm,
    ):
        with pytest.raises(HTTPException) as exc_info:
            await svc.generate_ai_tools(db, user_id, assessment_id)

    assert exc_info.value.status_code == 409
    mock_llm.assert_not_awaited()


@pytest.mark.asyncio
async def test_generate_report_enforces_max_generations_on_regenerate():
    user_id = uuid4()
    assessment_id = uuid4()
    existing = SimpleNamespace(report_version=str(MAX_REPORT_GENERATIONS))
    repo = SimpleNamespace(get_by_assessment_id=AsyncMock(return_value=existing))
    svc = CareerIntelligenceReportService(repository=repo)

    with pytest.raises(HTTPException) as exc_info:
        await svc.generate_report(SimpleNamespace(), user_id, assessment_id, regenerate=True)

    assert exc_info.value.status_code == 400
    assert str(MAX_REPORT_GENERATIONS) in exc_info.value.detail

