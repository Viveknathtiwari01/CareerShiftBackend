import logging
import re
from datetime import datetime, timezone
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.core.constants import PIPELINE_STATUS_COMPLETED
from app.models.assessment_task_analysis import AssessmentTaskAnalysis
from app.repositories.assessment import assessment_repo
from app.repositories.assessment_task import assessment_task_repo
from app.repositories.assessment_task_analysis import (
    AssessmentTaskAnalysisRepository,
    assessment_task_analysis_repo,
)
from app.repositories.competency_mapping import competency_mapping_repo
from app.repositories.profile import profile_repo
from app.schemas.assessment_task_analysis import (
    CostOfStayingAsIs,
    HoursBucket,
    HoursByCategory,
    HoursSummary,
    MarketReality,
    PivotRole,
    TaskAnalysisItem,
    TaskAnalysisRunResponse,
)
from app.services.report_generator import analysis_dicts_from_rows, build_toolkit_from_analyses
from app.services.task_3b_classification import classify_tasks_3b_from_ai
from app.services.task_ai_tools import apply_tool_recommendations, canonical_product_id, recommend_tools_for_tasks
from app.services.task_3b_derivations import (
    derive_importance,
    enrich_cost_of_staying_as_is,
    merge_market_reality,
    recommended_build_task_id,
    resolve_feasibility_note,
)
from app.services.task_3b_grounding import build_3b_grounding_payload
from app.services.task_analysis_input_hash import compute_task_analysis_input_hash
from app.services.task_hours import annual_hours_from_weekly, compute_hours_summary, effective_task_hours

logger = logging.getLogger(__name__)


class AssessmentTaskAnalysisService:
    def __init__(
        self,
        repository: AssessmentTaskAnalysisRepository | None = None,
    ) -> None:
        self._repo = repository or assessment_task_analysis_repo

    async def _get_owned_assessment(
        self,
        db: AsyncSession,
        user_id: UUID,
        assessment_id: UUID,
    ):
        assessment = await assessment_repo.get_by_id_for_user(
            db, assessment_id=assessment_id, user_id=user_id
        )
        if not assessment:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Assessment not found.")
        return assessment

    def _hours_response_parts(
        self,
        rows: list[AssessmentTaskAnalysis],
    ) -> tuple[HoursByCategory, HoursSummary, float]:
        pairs = [(row.task, row.category) for row in rows if row.task]
        summary_dict = compute_hours_summary(pairs)
        hours_summary = HoursSummary(
            BUILD=HoursBucket(**summary_dict["BUILD"]),
            BLEND=HoursBucket(**summary_dict["BLEND"]),
            BOT=HoursBucket(**summary_dict["BOT"]),
            total=HoursBucket(**summary_dict["total"]),
        )
        hours_by_category = HoursByCategory(
            BUILD=hours_summary.BUILD.weekly_hours,
            BLEND=hours_summary.BLEND.weekly_hours,
            BOT=hours_summary.BOT.weekly_hours,
        )
        return hours_by_category, hours_summary, hours_summary.total.weekly_hours

    def _cost_from_row(self, row: AssessmentTaskAnalysis, weekly: float) -> CostOfStayingAsIs | None:
        raw = row.cost_of_staying_as_is_json
        if not raw or not isinstance(raw, dict):
            return None
        enriched = enrich_cost_of_staying_as_is(raw, weekly_hours=weekly)
        if not enriched:
            return None
        return CostOfStayingAsIs(**enriched)

    def _to_item(self, row: AssessmentTaskAnalysis) -> TaskAnalysisItem:
        task = row.task
        weekly = effective_task_hours(task) if task else 0.0
        return TaskAnalysisItem(
            task_id=row.task_id,
            task_title=task.title if task else "",
            task_description=task.description if task else None,
            task_category=task.category if task else None,
            category=row.category,
            rationale=row.rationale,
            reason=row.reason,
            next_actions=list(row.next_actions or [])[:3],
            auto_potential=row.auto_potential,
            risk_level=row.risk_level,
            future_impact=row.future_impact,
            recommended_tools=list(row.recommended_tools or []),
            components=list(row.components or []),
            weekly_hours=round(weekly, 1),
            annual_hours=annual_hours_from_weekly(weekly),
            importance=row.importance,
            feasibility_tier=row.feasibility_tier,
            feasibility_note=row.feasibility_note,
            human_capability=row.human_capability,
            velocity=row.velocity,
            velocity_note=row.velocity_note,
            next_action=row.next_action,
            learn_future=row.learn_future,
            learn_current=row.learn_current,
            learn_gap=row.learn_gap,
            learn_do=row.learn_do,
            learn_dont=row.learn_dont,
            where_to_learn=row.where_to_learn,
            status=row.status,
            cost_of_staying_as_is=self._cost_from_row(row, weekly),
            action_updated_at=row.action_updated_at,
        )

    def _market_reality_from_assessment(self, assessment) -> MarketReality | None:
        raw = assessment.market_reality_json or {}
        if not isinstance(raw, dict):
            return None
        trend = str(raw.get("trend_text") or "").strip()
        roles_raw = raw.get("pivot_roles") or []
        roles = [PivotRole(**r) for r in roles_raw if isinstance(r, dict) and r.get("name")]
        if not trend and not roles:
            return None
        return MarketReality(trend_text=trend, pivot_roles=roles)

    def _build_response(
        self,
        rows: list[AssessmentTaskAnalysis],
        *,
        summary_confidence: int | None,
        regenerated: bool,
        market_reality: dict | MarketReality | None = None,
        generated_at: datetime | None = None,
        assessment=None,
    ) -> TaskAnalysisRunResponse:
        hours_cat, hours_summary, total = self._hours_response_parts(rows)
        market: MarketReality | None
        if isinstance(market_reality, MarketReality):
            market = market_reality
        elif isinstance(market_reality, dict) and market_reality:
            market = MarketReality(
                trend_text=str(market_reality.get("trend_text") or ""),
                pivot_roles=[
                    PivotRole(**r)
                    for r in (market_reality.get("pivot_roles") or [])
                    if isinstance(r, dict) and r.get("name")
                ],
            )
        elif assessment is not None:
            market = self._market_reality_from_assessment(assessment)
        else:
            market = None

        rec_build = recommended_build_task_id(rows, task_for_row=lambda r: r.task)
        rec_uuid = UUID(rec_build) if rec_build else None

        return TaskAnalysisRunResponse(
            analyses=[self._to_item(r) for r in rows],
            summary_confidence=summary_confidence,
            regenerated=regenerated,
            hours_by_category=hours_cat,
            hours_summary=hours_summary,
            total_hours=total,
            generated_at=generated_at,
            market_reality=market,
            recommended_build_task_id=rec_uuid,
        )

    @staticmethod
    def _task_title_for_row(row: AssessmentTaskAnalysis) -> str:
        return row.task.title if row.task else ""

    async def _persist_toolkit_snapshot(
        self,
        db: AsyncSession,
        assessment,
        analyses: list[dict],
    ) -> None:
        assessment.ai_toolkit_json = {"tools": build_toolkit_from_analyses(analyses)}
        db.add(assessment)
        await db.flush()

    async def get_analysis(
        self,
        db: AsyncSession,
        user_id: UUID,
        assessment_id: UUID,
    ) -> TaskAnalysisRunResponse:
        assessment = await self._get_owned_assessment(db, user_id, assessment_id)
        rows = await self._repo.list_for_assessment(db, assessment_id=assessment_id)
        summary = self._average_confidence(rows)
        generated_at = assessment.task_analysis_generated_at
        if not generated_at and rows:
            generated_at = max((r.created_at for r in rows), default=None)
        return self._build_response(
            rows,
            summary_confidence=summary,
            regenerated=False,
            generated_at=generated_at,
            assessment=assessment,
        )

    async def analyze_tasks(
        self,
        db: AsyncSession,
        user_id: UUID,
        assessment_id: UUID,
        *,
        regenerate: bool = False,
    ) -> TaskAnalysisRunResponse:
        assessment = await self._get_owned_assessment(db, user_id, assessment_id)

        if assessment.status != PIPELINE_STATUS_COMPLETED:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Competency mapping must complete before 3B analysis.",
            )

        all_tasks = await assessment_task_repo.list_for_assessment(db, assessment_id=assessment_id)
        selected_tasks = [t for t in all_tasks if t.selected]
        if len(selected_tasks) < 1:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="At least one selected task is required for 3B analysis.",
            )

        existing = await self._repo.list_for_assessment(db, assessment_id=assessment_id)
        profile = await profile_repo.get_by_user_id(db, user_id)
        if not profile:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Profile not found.")

        mapping = await competency_mapping_repo.get_by_assessment_id(db, assessment_id=assessment_id)
        final_output = mapping.final_output_json if mapping else None
        current_input_hash = compute_task_analysis_input_hash(final_output, selected_tasks)
        stored_hash = assessment.task_analysis_input_hash

        if (
            existing
            and stored_hash
            and stored_hash == current_input_hash
            and not regenerate
        ):
            if not (assessment.ai_toolkit_json or {}).get("tools"):
                analyses_payload = analysis_dicts_from_rows(
                    existing,
                    task_title_for=self._task_title_for_row,
                )
                await self._persist_toolkit_snapshot(db, assessment, analyses_payload)
                await db.commit()
            summary = self._average_confidence(existing)
            logger.info(
                "Returning locked 3B analysis for assessment %s (regenerate=%s ignored)",
                assessment_id,
                regenerate,
            )
            return self._build_response(
                existing,
                summary_confidence=summary,
                regenerated=False,
                generated_at=assessment.task_analysis_generated_at
                or max((r.created_at for r in existing), default=None),
                assessment=assessment,
            )

        if regenerate and existing:
            logger.info("Forced 3B regeneration for assessment %s", assessment_id)
            await self._repo.delete_for_assessment(db, assessment_id=assessment_id)
            existing = []

        if existing and stored_hash and stored_hash != current_input_hash:
            logger.info("3B inputs changed for assessment %s — regenerating", assessment_id)
            await self._repo.delete_for_assessment(db, assessment_id=assessment_id)
            existing = []

        if existing and not stored_hash:
            if not (assessment.ai_toolkit_json or {}).get("tools"):
                analyses_payload = analysis_dicts_from_rows(
                    existing,
                    task_title_for=self._task_title_for_row,
                )
                await self._persist_toolkit_snapshot(db, assessment, analyses_payload)
                await db.commit()
            summary = self._average_confidence(existing)
            assessment.task_analysis_input_hash = current_input_hash
            assessment.task_analysis_generated_at = max(
                (r.created_at for r in existing), default=datetime.now(timezone.utc)
            )
            db.add(assessment)
            await db.commit()
            return self._build_response(
                existing,
                summary_confidence=summary,
                regenerated=False,
                generated_at=assessment.task_analysis_generated_at,
                assessment=assessment,
            )

        grounding_payload = build_3b_grounding_payload(
            profile,
            final_output,
            selected_tasks,
        )

        ai_result = await classify_tasks_3b_from_ai(grounding_payload=grounding_payload)
        analyses_by_index = {item["task_index"]: item for item in ai_result.get("analyses", [])}

        await self._repo.delete_for_assessment(db, assessment_id=assessment_id)

        new_rows: list[AssessmentTaskAnalysis] = []
        for idx, task in enumerate(selected_tasks):
            item = analyses_by_index.get(idx)
            if not item:
                logger.error("Missing 3B analysis for task index %d (task_id=%s)", idx, task.id)
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail=(
                        "AI analysis did not return results for all tasks. "
                        "Please retry the analysis."
                    ),
                )

            components = item.get("components") or []
            tier, tier_note = resolve_feasibility_note(
                item["category"],
                components,
                item.get("feasibility_note"),
            )
            weekly = effective_task_hours(task)
            cost_raw = item.get("cost_of_staying_as_is_json")
            cost_json = enrich_cost_of_staying_as_is(cost_raw, weekly_hours=weekly)

            new_rows.append(
                AssessmentTaskAnalysis(
                    task_id=task.id,
                    category=item["category"],
                    rationale=item.get("rationale"),
                    reason=item.get("reason"),
                    next_actions=item.get("next_actions") or [],
                    auto_potential=item.get("auto_potential"),
                    risk_level=item.get("risk_level"),
                    future_impact=item.get("future_impact"),
                    recommended_tools=item.get("recommended_tools") or [],
                    components=components,
                    importance=derive_importance(task),
                    feasibility_tier=tier,
                    feasibility_note=tier_note,
                    human_capability=item.get("human_capability"),
                    velocity=item.get("velocity"),
                    velocity_note=item.get("velocity_note"),
                    next_action=item.get("next_action"),
                    learn_future=item.get("learn_future"),
                    learn_current=item.get("learn_current"),
                    learn_gap=item.get("learn_gap"),
                    learn_do=item.get("learn_do"),
                    learn_dont=item.get("learn_dont"),
                    where_to_learn=item.get("where_to_learn"),
                    cost_of_staying_as_is_json=cost_json,
                )
            )

        created = await self._repo.bulk_create(db, rows=new_rows)
        for row, task in zip(created, selected_tasks):
            row.task = task

        analyses_payload = [
            {
                "task_id": str(row.task_id),
                "task_title": task.title,
                "category": row.category,
                "rationale": row.rationale,
                "reason": row.reason,
                "future_impact": row.future_impact,
                "auto_potential": row.auto_potential,
                "risk_level": row.risk_level,
                "recommended_tools": list(row.recommended_tools or []),
                "components": list(row.components or []),
            }
            for row, task in zip(created, selected_tasks)
        ]
        await self._persist_toolkit_snapshot(db, assessment, analyses_payload)
        generated_at = datetime.now(timezone.utc)
        assessment.task_analysis_input_hash = current_input_hash
        assessment.task_analysis_generated_at = generated_at
        assessment.market_reality_json = merge_market_reality(ai_result)
        db.add(assessment)
        await db.commit()

        logger.info("3B analysis saved for assessment %s (%d tasks)", assessment_id, len(created))

        return self._build_response(
            created,
            summary_confidence=ai_result.get("summary_confidence"),
            regenerated=bool(existing),
            generated_at=generated_at,
            assessment=assessment,
        )

    @staticmethod
    def _rows_have_ai_tools(rows: list[AssessmentTaskAnalysis]) -> bool:
        """Return True when every work component already has AI tool recommendations."""
        has_any_component = False
        for row in rows:
            comps = [c for c in (row.components or []) if isinstance(c, dict)]
            if not comps:
                continue
            has_any_component = True
            if any(not (c.get("tools") or []) for c in comps):
                return False
        if has_any_component:
            return True
        return any(bool(row.recommended_tools) for row in rows)

    async def generate_ai_tools(
        self,
        db: AsyncSession,
        user_id: UUID,
        assessment_id: UUID,
    ) -> TaskAnalysisRunResponse:
        """Attach industry tool recommendations to existing 3B work components.

        Locked once generated unless assessment inputs change and 3B analysis is re-run,
        preventing redundant LLM calls and overwriting existing recommendations.
        """
        assessment = await self._get_owned_assessment(db, user_id, assessment_id)
        rows = await self._repo.list_for_assessment(db, assessment_id=assessment_id)
        if not rows:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Complete 3B analysis before generating AI tools.",
            )

        mapping = await competency_mapping_repo.get_by_assessment_id(db, assessment_id=assessment_id)
        final_output = mapping.final_output_json if mapping else None

        if self._rows_have_ai_tools(rows):
            all_tasks = await assessment_task_repo.list_for_assessment(db, assessment_id=assessment_id)
            selected_tasks = [t for t in all_tasks if t.selected]
            current_input_hash = compute_task_analysis_input_hash(final_output, selected_tasks)
            stored_hash = assessment.task_analysis_input_hash
            if stored_hash and stored_hash != current_input_hash:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Your tasks have changed. Re-run 3B analysis before generating new AI tools.",
                )
            if not (assessment.ai_toolkit_json or {}).get("tools"):
                analyses_payload = analysis_dicts_from_rows(
                    rows,
                    task_title_for=self._task_title_for_row,
                )
                await self._persist_toolkit_snapshot(db, assessment, analyses_payload)
                await db.commit()
            logger.info(
                "Returning already-generated AI tools for assessment %s (inputs unchanged)",
                assessment_id,
            )
            return await self.get_analysis(db, user_id, assessment_id)

        profile = await profile_repo.get_by_user_id(db, user_id)

        mentioned: list[str] = []
        for value in list(getattr(profile, "ai_tools", None) or []) + list(
            getattr(profile, "digital_skills", None) or []
        ):
            name = str(value).strip()
            if name and name not in mentioned:
                mentioned.append(name)

        # Build compact competency list to give the AI contextual understanding
        # of the user's actual skills — so it can tie tools to real capability gaps.
        top_competencies: list[dict] = []
        if final_output and isinstance(final_output.get("competencies"), list):
            for comp in final_output["competencies"][:10]:
                if not isinstance(comp, dict) or not comp.get("name"):
                    continue
                top_competencies.append({
                    "name": comp.get("name"),
                    "category": comp.get("category"),
                    "importance": comp.get("importance"),
                    "expected_level": comp.get("expected_level"),
                })

        profile_context = {
            "job_title": getattr(profile, "job_title", None),
            "industry": getattr(profile, "industry", None),
            "business_function": getattr(profile, "business_function", None),
            "domain": getattr(profile, "domain", None),
            "specialization": getattr(profile, "specialization", None),
            "experience_years": getattr(profile, "experience_years", None),
            "ai_comfort_level": getattr(profile, "ai_comfort_level", None),
            "profession_summary": (
                final_output.get("profession_summary") if final_output else None
            ),
            "top_competencies": top_competencies,
            "systems_already_mentioned": mentioned[:12],
        }

        task_payload: list[dict] = []
        for row in rows:
            components = []
            for component in row.components or []:
                if not isinstance(component, dict) or not component.get("name"):
                    continue
                components.append(
                    {
                        "name": component.get("name"),
                        "description": component.get("description") or "",
                        "capability": component.get("capability") or "",
                        "solution_pattern": component.get("solution_pattern") or "",
                        "is_automatable": bool(component.get("is_automatable")),
                    }
                )
            task = row.task
            task_title = (task.title if task else "").strip()
            task_payload.append(
                {
                    "task_id": str(row.task_id),
                    "title": task_title,
                    "description": (task.description if task else "") or "",
                    "category": row.category,
                    # Classification context — what the user actually does and how
                    "classification_rationale": (row.rationale or "")[:300],
                    "classification_reason": (row.reason or "")[:500],
                    "human_capability_retained": row.human_capability or "",
                    # Task signals — essential for specialist tool selection
                    "hours_per_week": getattr(task, "hours_per_week", None) if task else None,
                    "frequency": getattr(task, "frequency", None) if task else None,
                    "complexity": getattr(task, "complexity", None) if task else None,
                    "human_touch": getattr(task, "human_touch", None) if task else None,
                    "business_criticality": getattr(task, "business_criticality", None) if task else None,
                    "ai_assistance_current": getattr(task, "ai_assistance", None) if task else None,
                    "manual_notes": (
                        str(getattr(task, "manual_notes", None) or "").strip() or None
                    ) if task else None,
                    "components": components,
                }
            )

        recommendations = await recommend_tools_for_tasks(
            profile=profile_context,
            tasks=task_payload,
        )
        tools_by_task = {str(item["task_id"]): item for item in recommendations}
        tools_by_title = {
            re.sub(r"[^a-z0-9]", "", str(item.get("title") or "").lower()): item
            for item in recommendations
            if str(item.get("title") or "").strip()
        }
        if not tools_by_task and not tools_by_title:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="AI did not return tool recommendations. Please try again.",
            )

        for idx, row in enumerate(rows):
            task = row.task
            title_key = (task.title if task else "").strip()
            title_norm = re.sub(r"[^a-z0-9]", "", title_key.lower())
            match = tools_by_task.get(str(row.task_id)) or tools_by_title.get(title_norm)
            if not match and idx < len(recommendations) and len(recommendations) == len(rows):
                match = recommendations[idx]

            components = [dict(component) for component in (row.components or []) if isinstance(component, dict)]
            components, recommended = apply_tool_recommendations(
                components,
                (match or {}).get("components"),
            )
            row.components = components
            row.recommended_tools = recommended
            flag_modified(row, "components")
            flag_modified(row, "recommended_tools")
            db.add(row)

        for row in rows:
            comps = [dict(c) for c in (row.components or []) if isinstance(c, dict)]
            # If the task has no components, do NOT create fake components or tools
            if not comps:
                row.components = []
                row.recommended_tools = []
                flag_modified(row, "components")
                flag_modified(row, "recommended_tools")
                db.add(row)
                continue

            rec_tools = list(row.recommended_tools or [])
            task_title = row.task.title if row.task and row.task.title else "Task"
            modified = False

            for comp in comps:
                comp_tools = comp.setdefault("tools", [])
                # If at least 1 tool exists for this component, DO NOT add any complementary tools!
                # Show only what AI suggested.
                if len(comp_tools) >= 1:
                    continue

                # Only if a component has 0 tools, add 1 complementary tool:
                c_name = comp.get("name") or "Core Work"
                logger.info(
                    "Component '%s' in task '%s' had 0 tools; adding 1 complementary enterprise tool.",
                    c_name,
                    task_title,
                )
                supp = {
                    "name": "Microsoft 365 Copilot",
                    "access_class": "enterprise",
                    "task_fit_rank": 1,
                    "task_fit_reason": f"Enterprise AI assistant supporting {c_name} in {task_title}.",
                    "why_this_tool": f"Microsoft 365 Copilot accelerates {c_name} inside {task_title} through document generation and email synthesis.",
                    "how_to_use": f"Open Microsoft 365, prompt Copilot with the goals for {c_name}, and verify the outputs.",
                    "task_connection": f"{c_name} for {task_title}",
                    "expected_benefit": "Accelerates stakeholder communication and document drafting.",
                    "starting_point": f"Prompt Copilot in Word or Teams for {c_name}.",
                    "limitations": "Requires enterprise Microsoft 365 licensing and verification.",
                    "cost_band": "enterprise",
                    "pricing_note": "Available on Microsoft 365 enterprise tenants.",
                    "feasibility": "org_must_enable",
                    "fit_description": f"Enterprise AI assistant for {c_name}.",
                    "market_note": "Widely standard enterprise tool across organizations.",
                    "pros": [f"Directly integrated with daily work for {c_name}", "Enterprise-grade data security"],
                    "cons": ["Requires enterprise license", "Human review required for company context"],
                }
                comp_tools.append(supp)
                rec_tools.append("Microsoft 365 Copilot")
                modified = True

            if modified:
                row.components = comps
                row.recommended_tools = list(dict.fromkeys(rec_tools))
                flag_modified(row, "components")
                flag_modified(row, "recommended_tools")
                db.add(row)

        analyses_payload = analysis_dicts_from_rows(
            rows,
            task_title_for=self._task_title_for_row,
        )
        await self._persist_toolkit_snapshot(db, assessment, analyses_payload)
        await db.commit()

        logger.info("AI tools saved for assessment %s (%d tasks)", assessment_id, len(rows))
        return await self.get_analysis(db, user_id, assessment_id)

    async def update_task_status(
        self,
        db: AsyncSession,
        user_id: UUID,
        assessment_id: UUID,
        task_id: UUID,
        status_val: str | None,
    ) -> TaskAnalysisItem:
        await self._get_owned_assessment(db, user_id, assessment_id)
        row = await self._repo.get_by_task_id(db, task_id=task_id)
        if not row:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Analysis not found for task.")
        row.status = status_val
        if status_val:
            row.action_updated_at = datetime.now(timezone.utc)
        db.add(row)
        await db.commit()
        await db.refresh(row)
        return self._to_item(row)

    @staticmethod
    def _average_confidence(rows: list[AssessmentTaskAnalysis]) -> int | None:
        potentials = [r.auto_potential for r in rows if r.auto_potential is not None]
        if not potentials:
            return None
        return round(sum(potentials) / len(potentials))


assessment_task_analysis_service = AssessmentTaskAnalysisService()
