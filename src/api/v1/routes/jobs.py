"""Group job route adapters — thin HTTP layer over JobService.

Covers the download → build → scan group pipeline. The frontend polls
/group-status/{job_id}; that route checks JobService first, then
FundamentalsService (for fundamentals downloads).

Background jobs are scheduled via FastAPI BackgroundTasks instead of
raw threading.Thread.
"""

from __future__ import annotations

from fastapi import APIRouter, BackgroundTasks, Path

from src.api.v1.deps import fundamentals_service, json_response, job_service
from src.api.v1.models import GroupJobRunRequest

router = APIRouter()


# ---------------------------------------------------------------------------
# Group job run / status
# ---------------------------------------------------------------------------
@router.post("/run-group/{country}")
def jobs_run_group(
    country: str = Path(..., description="Country key from Universe Config"),
    background_tasks: BackgroundTasks = None,
):
    result = job_service.run_group(country)
    if not result.get("accepted"):
        return json_response(result)
    job_id = result["job_id"]
    background_tasks.add_task(job_service._run_group_steps, job_id, country)
    return json_response(
        {
            "ok": True,
            "job_id": job_id,
            "country": country,
            "status": "running",
        }
    )


@router.get("/group-status/{job_id}")
def jobs_group_status(job_id: str = Path(..., description="Background job id")):
    result = job_service.get_group_status(job_id)
    if not result.get("ok"):
        result = fundamentals_service.get_group_status(job_id)
    return json_response(result)
