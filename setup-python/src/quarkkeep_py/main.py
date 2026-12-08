"""FastAPI entrypoint stub implementing the shared QuarkKeep HTTP contract."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

from fastapi import FastAPI
from pydantic import BaseModel

POLICY_PATH = Path(os.environ.get("QUARKKEEP_POLICY_PATH", "../contracts/default-policy.yaml"))

app = FastAPI(
    title="QuarkKeep Python Gateway",
    version="0.1.0",
)


class HealthResponse(BaseModel):
    status: str
    stack: str
    policy_sha256: str


def compute_policy_sha256(path: Path) -> str:
    if not path.is_file():
        return "unloaded"
    return hashlib.sha256(path.read_bytes()).hexdigest()


@app.get("/health", response_model=HealthResponse)
async def health() -> HealthResponse:
    return HealthResponse(
        status="ok",
        stack="python-cpython",
        policy_sha256=compute_policy_sha256(POLICY_PATH),
    )
