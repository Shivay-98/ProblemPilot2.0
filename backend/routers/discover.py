"""
Platform research router — dedicated endpoints for scraping real-world
problems from Reddit, HackerNews, StackOverflow, GitHub, Dev.to,
combined with Data Science analytics (Pandas, Scikit-learn) and AI synthesis.
"""
import json
import logging
from datetime import datetime, timezone
from typing import Optional, List
from fastapi import APIRouter, Depends, HTTPException, BackgroundTasks, Response
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from pydantic import BaseModel, Field

from backend.database import get_db, safe_db_str
from backend.routers.auth import get_user_from_token
from backend.models.user import User
from backend.models.research import ResearchSession, ResearchSource, ProblemCandidate
from backend.models.audit import AuditLog
from backend.services.platform_scrapers import (
    scrape_all_platforms, scrape_reddit, scrape_hackernews,
    scrape_stackoverflow, scrape_github_trending, scrape_devto,
)
from backend.services.research_service import analyze_with_ai, build_scoring_weights, extract_json_from_llm
from backend.services.ds_problem_analyzer import DataScienceProblemAnalyzer
from backend.config import settings

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/discover", tags=["discover"])


# ── Schemas ──────────────────────────────────────────────────────────────────

class DiscoverRequest(BaseModel):
    query: str = Field(..., min_length=2, max_length=300)
    platforms: List[str] = ["reddit", "hackernews", "stackoverflow", "devto"]
    subreddits: List[str] = []
    domain: str = ""
    geography: str = ""


class QuickSearchRequest(BaseModel):
    query: str = Field(..., min_length=2, max_length=300)
    platform: str = "reddit"


# ── Helper for Candidate Population ──────────────────────────────────────────

def _populate_candidates_from_ds(db, session_id: str, ds_opportunities: list, source_ids: list, weights: dict):
    """Populate ProblemCandidate records from quantitative Data Science analytics."""
    for i, opp in enumerate(ds_opportunities):
        p_metric = opp.get("metrics", {})
        p_potential = opp.get("project_potential", {})

        scores = {
            "severity": {"score": min(10.0, float(p_metric.get("pain_intensity", 5.0))), "explanation": "Calculated via lexical frustration density"},
            "scale": {"score": min(10.0, float(p_metric.get("engagement_score", 5.0))), "explanation": f"Grounded in {p_metric.get('raw_upvotes', 0)} upvotes and {p_metric.get('raw_comments', 0)} comments"},
            "evidence_strength": {"score": 8.5, "explanation": f"Directly observed on {opp.get('platform', 'discussion community')}"},
            "urgency": {"score": min(10.0, float(p_metric.get("urgency_score", 5.0))), "explanation": "Urgency keyword frequency in community discussion"},
            "feasibility": {"score": round(float(p_potential.get("feasibility_score", 70.0)) / 10.0, 1), "explanation": f"Assessed as {p_potential.get('difficulty', 'Intermediate')} implementation"},
            "differentiation": {"score": 7.5, "explanation": "Observed gap in current tooling"},
            "effort": {"score": 7.0 if p_potential.get("difficulty") == "Easy" else 5.0, "explanation": "Estimated engineering complexity"},
        }

        total_weight = sum(weights.values()) or 1.0
        overall = sum(scores[dim]["score"] * weights.get(dim, 1.0) for dim in scores if dim in weights) / total_weight

        problem = ProblemCandidate(
            session_id=session_id,
            title=safe_db_str(opp.get("title") or f"Identified Opportunity {i+1}", 500),
            description=safe_db_str(f"{opp.get('problem_statement') or ''}\n\nSuggested Solution: {p_potential.get('suggested_solution') or ''}"),
            affected_users=safe_db_str(p_potential.get("target_audience") or "Developers and technical teams"),
            existing_solutions="Manual workarounds, spreadsheets, or legacy fragmented tools",
            solution_gaps="Lacks automation, modern UX, or specialized workflows",
            evidence_summary=safe_db_str(f"Discovered on {opp.get('platform') or 'web'} ({opp.get('subreddit') or 'general'}). Source URL: {opp.get('source_url') or ''}"),
            claim_type="source_backed",
            scores=scores,
            overall_score=float(round(overall, 2)),
            score_weights=weights,
            evidence_gaps=["User interviews recommended to confirm pricing tolerance"],
            contradictions=[],
            source_ids=source_ids[:20],
            rank=i + 1,
            status="evaluated",
        )
        db.add(problem)


# ── Background Discovery Pipeline ───────────────────────────────────────────

async def run_discovery_pipeline(session_id: str, query: str, platforms: list, subreddits: list):
    """Full pipeline: scrape platforms → Data Science analysis (Pandas/Scikit-learn) → AI synthesis."""
    from backend.database import AsyncSessionLocal

    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(ResearchSession).where(ResearchSession.id == session_id)
        )
        session = result.scalar_one_or_none()
        if not session:
            return

        try:
            # Step 1: Scrape all platforms
            session.status = "searching"
            await db.commit()

            scraped = await scrape_all_platforms(query, platforms, subreddits)

            # Step 2: Save sources into database permanently for data retention
            session.status = "analyzing"
            session.used_live_search = True
            session.search_provider = safe_db_str(",".join(scraped["platforms_queried"]), 50)
            await db.commit()

            all_items = []
            for platform, items in scraped["results"].items():
                for item in items:
                    source = ResearchSource(
                        session_id=session_id,
                        url=safe_db_str(item.get("url")),
                        title=safe_db_str(item.get("title")),
                        publisher=safe_db_str(f"{platform} — {item.get('author') or 'unknown'}", 300),
                        snippet=safe_db_str(item.get("content"), 500),
                        full_text=safe_db_str(item.get("content")),
                        source_type=safe_db_str(platform, 50, default="web"),
                        reliability="high" if (item.get("score") or 0) > 10 else "medium",
                        relevance_score=float(item.get("score") or 0),
                        key_findings=json.dumps({
                            "platform": platform,
                            "score": item.get("score") or 0,
                            "comments": item.get("num_comments", item.get("comments_count", 0)) or 0,
                            "subreddit": item.get("subreddit") or "",
                            "tags": item.get("tags") or [],
                        }, allow_nan=False, default=str),
                    )
                    db.add(source)
                    all_items.append(item)

            await db.commit()

            # Step 3: Data Science Engine (Pandas DataFrame, Scikit-learn TF-IDF Clustering & Pain Scoring)
            ds_analyzer = DataScienceProblemAnalyzer(all_items)
            ds_analyzer.compute_metrics()
            ds_analyzer.cluster_topics(n_clusters=4)
            ds_opportunities = ds_analyzer.get_top_opportunities(top_n=8)

            src_result = await db.execute(
                select(ResearchSource.id).where(ResearchSource.session_id == session_id)
            )
            source_ids = [r[0] for r in src_result.all()]
            weights = build_scoring_weights()

            # Step 4: AI Analysis if configured; otherwise use Data Science metrics directly
            if settings.ai_configured and all_items:
                content_summary = ""
                for i, item in enumerate(all_items[:25], 1):
                    platform = item.get("platform", "unknown")
                    content_summary += f"\n[{i}] [{platform}] {item.get('title', '')}\n"
                    content_summary += f"    Score: {item.get('score', 0)} | Comments: {item.get('num_comments', 0)}\n"
                    if item.get("subreddit"):
                        content_summary += f"    Subreddit: r/{item['subreddit']}\n"
                    content = item.get("content", "")[:300]
                    if content:
                        content_summary += f"    Snippet: {content}\n"

                prompt = f"""You are analyzing real discussions from Reddit, HackerNews, StackOverflow, and developer communities.
Research Query: "{query}"

Here are real user discussions scraped:
{content_summary}

Based on these discussions, identify 3-6 distinct real-world problems.
Return ONLY a valid JSON array of objects with:
- "title": Clear problem statement
- "description": Why it matters and context
- "affected_users": Who suffers from this
- "existing_solutions": Current tools/workarounds
- "solution_gaps": What is missing
- "evidence_summary": Citing actual posts/platforms
- "claim_type": "source_backed"
- "scores": Object with dimensions (severity, scale, evidence_strength, urgency, feasibility, differentiation, effort: 0-10 each with "score" and "explanation")
- "evidence_gaps": Array of unknowns
- "contradictions": Conflicting opinions
- "project_idea": Software concept to solve this
"""
                ai_response = await analyze_with_ai(prompt)
                problems = extract_json_from_llm(ai_response) if ai_response else None
                if isinstance(problems, list) and len(problems) > 0:
                    for i, p in enumerate(problems):
                        scores = p.get("scores", {})
                        overall = 0.0
                        total_weight = 0.0
                        for dim, weight in weights.items():
                            if dim in scores and isinstance(scores[dim], dict):
                                overall += scores[dim].get("score", 0) * weight
                                total_weight += weight
                        if total_weight > 0:
                            overall = overall / total_weight

                        problem = ProblemCandidate(
                            session_id=session_id,
                            title=safe_db_str(p.get("title") or f"Problem {i+1}", 500),
                            description=safe_db_str(p.get("description")),
                            affected_users=safe_db_str(p.get("affected_users")),
                            existing_solutions=safe_db_str(p.get("existing_solutions")),
                            solution_gaps=safe_db_str(p.get("solution_gaps")),
                            evidence_summary=safe_db_str(p.get("evidence_summary")),
                            claim_type=safe_db_str(p.get("claim_type"), 30, default="source_backed"),
                            scores=scores,
                            overall_score=float(round(overall, 2)),
                            score_weights=weights,
                            evidence_gaps=p.get("evidence_gaps") or [],
                            contradictions=p.get("contradictions") or [],
                            source_ids=source_ids[:20],
                            rank=i + 1,
                            status="evaluated",
                        )
                        db.add(problem)
                else:
                    logger.warning("AI response did not yield valid problems list; falling back to Data Science extraction.")
                    _populate_candidates_from_ds(db, session_id, ds_opportunities, source_ids, weights)
            else:
                # Direct Data Science pipeline (deterministic NLP + Pandas)
                _populate_candidates_from_ds(db, session_id, ds_opportunities, source_ids, weights)

            session.status = "completed"
            session.completed_at = datetime.now(timezone.utc)
            if scraped["errors"]:
                session.error_message = safe_db_str("; ".join(scraped["errors"]))
            await db.commit()

        except Exception as e:
            logger.error(f"Discovery pipeline failed: {e}", exc_info=True)
            await db.rollback()
            session.status = "failed"
            session.error_message = safe_db_str(str(e))
            await db.commit()


# ── Routes ───────────────────────────────────────────────────────────────────

@router.post("/search")
async def discover_problems(
    body: DiscoverRequest,
    background_tasks: BackgroundTasks,
    user: User = Depends(get_user_from_token),
    db: AsyncSession = Depends(get_db),
):
    """
    Start a discovery session: scrapes Reddit, HackerNews, StackOverflow, Dev.to
    for real-world problems, runs Data Science analytics (Pandas/Scikit-learn),
    and retains all data for software project creation.
    """
    session = ResearchSession(
        owner_id=user.id,
        query=safe_db_str(body.query),
        domain=safe_db_str(body.domain, 200),
        geography=safe_db_str(body.geography, 200),
        status="pending",
    )
    db.add(session)

    log = AuditLog(
        user_id=user.id, action="start_discovery", category="research",
        description=safe_db_str(f"Discovery started: {body.query} on {', '.join(body.platforms)}"),
    )
    db.add(log)
    await db.commit()
    await db.refresh(session)

    background_tasks.add_task(
        run_discovery_pipeline, session.id, body.query, body.platforms, body.subreddits
    )

    return {
        "session": session.to_dict(),
        "message": "Discovery running — scraping platforms & analyzing data science metrics...",
        "platforms": body.platforms,
        "ai_configured": settings.ai_configured,
    }


@router.get("/analytics/{session_id}")
async def get_session_analytics(
    session_id: str,
    user: User = Depends(get_user_from_token),
    db: AsyncSession = Depends(get_db),
):
    """
    Get Data Science quantitative metrics (Pandas DataFrame summary,
    pain scores, urgency scores, platform breakdown, and cluster categories).
    """
    # IDOR check: verify ownership
    sess_check = await db.execute(
        select(ResearchSession).where(
            ResearchSession.id == session_id,
            ResearchSession.owner_id == user.id,
        )
    )
    if not sess_check.scalar_one_or_none():
        raise HTTPException(status_code=404, detail="Research session not found")

    result = await db.execute(
        select(ResearchSource).where(ResearchSource.session_id == session_id)
    )
    sources = result.scalars().all()
    if not sources:
        return {
            "session_id": session_id,
            "statistics": {"total_sources": 0, "avg_pain_intensity": 0, "platforms": {}},
            "top_data_science_opportunities": [],
        }

    items = []
    for s in sources:
        extra = {}
        if s.key_findings:
            try:
                extra = json.loads(s.key_findings)
            except Exception:
                pass
        items.append({
            "platform": s.source_type,
            "title": s.title,
            "content": s.full_text or s.snippet,
            "url": s.url,
            "author": s.publisher,
            "score": s.relevance_score,
            "num_comments": extra.get("comments", 0),
            "subreddit": extra.get("subreddit", ""),
        })

    analyzer = DataScienceProblemAnalyzer(items)
    stats = analyzer.get_summary_statistics()
    top_opps = analyzer.get_top_opportunities(top_n=5)

    return {
        "session_id": session_id,
        "statistics": stats,
        "top_data_science_opportunities": top_opps,
    }


@router.get("/export/csv/{session_id}")
async def export_session_csv(
    session_id: str,
    user: User = Depends(get_user_from_token),
    db: AsyncSession = Depends(get_db),
):
    """Export retained research items to CSV for data scientists."""
    # IDOR check: verify ownership
    sess_check = await db.execute(
        select(ResearchSession).where(
            ResearchSession.id == session_id,
            ResearchSession.owner_id == user.id,
        )
    )
    if not sess_check.scalar_one_or_none():
        raise HTTPException(status_code=404, detail="Research session not found")

    result = await db.execute(
        select(ResearchSource).where(ResearchSource.session_id == session_id)
    )
    sources = result.scalars().all()
    items = []
    for s in sources:
        items.append({
            "platform": s.source_type,
            "title": s.title,
            "content": s.snippet,
            "url": s.url,
            "author": s.publisher,
            "score": s.relevance_score,
        })
    analyzer = DataScienceProblemAnalyzer(items)
    analyzer.compute_metrics()
    csv_data = analyzer.export_csv()

    return Response(
        content=csv_data,
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename=problems_{session_id}.csv"},
    )


@router.get("/quick/{platform}")
async def quick_platform_search(
    platform: str,
    q: str,
    user: User = Depends(get_user_from_token),
):
    """Quick search on a single platform — returns raw results immediately."""
    scrapers = {
        "reddit": lambda: scrape_reddit(q),
        "hackernews": lambda: scrape_hackernews(q),
        "stackoverflow": lambda: scrape_stackoverflow(q),
        "github_trending": lambda: scrape_github_trending(),
        "devto": lambda: scrape_devto(q),
    }

    if platform not in scrapers:
        raise HTTPException(status_code=400, detail=f"Unknown platform: {platform}. Available: {list(scrapers.keys())}")

    try:
        results = await scrapers[platform]()
        return {
            "platform": platform,
            "query": q,
            "count": len(results),
            "results": results[:10],
        }
    except Exception as e:
        logger.error(f"Quick search failed on {platform}: {e}")
        return {
            "platform": platform,
            "query": q,
            "count": 0,
            "results": [],
            "error": str(e),
        }


@router.get("/platforms")
async def list_available_platforms():
    """List all supported platform scrapers."""
    return {
        "platforms": [
            {
                "id": "reddit",
                "name": "Reddit",
                "description": "Scrapes user complaints & pain points from tech/SaaS subreddits via public JSON",
                "status": "active",
                "requires_api_key": False,
                "rate_limit": "60 req/min",
            },
            {
                "id": "hackernews",
                "name": "HackerNews",
                "description": "Scrapes Ask HN and tech discussion threads via Algolia search API",
                "status": "active",
                "requires_api_key": False,
                "rate_limit": "10,000 req/hour",
            },
            {
                "id": "stackoverflow",
                "name": "StackOverflow",
                "description": "Identifies recurring unanswered questions & developer roadblocks via StackExchange API",
                "status": "active",
                "requires_api_key": False,
                "rate_limit": "300 req/day without key",
            },
            {
                "id": "github_trending",
                "name": "GitHub Trending",
                "description": "Tracks emerging repositories & technology gaps via daily trending scrapers",
                "status": "active",
                "requires_api_key": False,
                "rate_limit": "HTML scrape",
            },
            {
                "id": "devto",
                "name": "Dev.to",
                "description": "Extracts developer tutorials, complaints, and ecosystem discussions via DEV API",
                "status": "active",
                "requires_api_key": False,
                "rate_limit": "Open public API",
            },
        ]
    }
