from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel
import base64
from ..core.notebook_engine import execute_notebook_code
from ..core.vercel_sandbox import request_headers

router = APIRouter()

class ExecuteRequest(BaseModel):
    code: str

# A plain function: FastAPI runs it in a worker thread, so a run never blocks other requests.
@router.post("/execute")
def execute(req: ExecuteRequest, request: Request):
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
