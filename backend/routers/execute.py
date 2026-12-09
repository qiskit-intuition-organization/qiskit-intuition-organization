from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel
import base64
from ..core import vercel_sandbox
from ..core.notebook_engine import execute_notebook_code
from ..core.vercel_sandbox import request_headers
from .auth import throttle
from .feedback import learner_key

router = APIRouter()

# While runs use Vercel Sandboxes (a monthly quota), limit them per learner every
# 15 minutes. Callers that skip the web proxy share one small cap between them.
RUNS_PER_LEARNER = 60
DIRECT_RUNS = 100


def limit_runs(request: Request) -> None:
    if not vercel_sandbox.configured():
        return
    key, proxied = learner_key(request)
    if not proxied:
        throttle("run-direct", "everyone", maximum=DIRECT_RUNS)
    throttle("run", key, maximum=RUNS_PER_LEARNER)


class ExecuteRequest(BaseModel):
    code: str

# A plain function: FastAPI runs it in a worker thread, so a run never blocks other requests.
@router.post("/execute")
def execute(req: ExecuteRequest, request: Request):
    limit_runs(request)
    try:
        with request_headers(request.headers):  # the sandbox SDK signs in with this request
            result = execute_notebook_code(req.code)

        figures_b64 = [base64.b64encode(png).decode("ascii") for png in result.get("figures", [])]

        return {
            "success": result.get("success", False),
            "stdout": result.get("stdout", ""),
            "stderr": result.get("stderr", ""),
            "error": result.get("error", None),
            "figures": figures_b64
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
