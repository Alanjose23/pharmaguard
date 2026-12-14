"""One process, one URL: the web UI, /api/ask, and the MCP server at /mcp."""

import os
import re
import time
from collections import OrderedDict, defaultdict, deque
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import anthropic
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from opentelemetry import trace
from pydantic import BaseModel, Field

from pharmaguard import agent, data
from pharmaguard.tools import mcp

DAILY_BUDGET_USD = float(os.environ.get("DAILY_BUDGET_USD", "2.00"))
TRUST_PROXY = os.environ.get("TRUST_PROXY") == "1"   # set behind the AWS load balancer only
WEB = Path(os.environ.get("PHARMAGUARD_WEB", "web/dist"))
LIMITS = {"ask": [(6, 60), (40, 86_400)], "mcp": [(60, 60)]}   # (requests, seconds) per IP
EXAMPLES = [
    "What is the NADAC price of atorvastatin 40 mg tablets?",
    "Is there a cheaper generic for Eliquis 5 mg?",
    "What is the maximum daily dose of lisdexamfetamine for ADHD?",
    "Does levothyroxine have a boxed warning?",
    "What do the FDA labels say about taking aripiprazole together with fluoxetine?",
    "Which statins cost pharmacies less than atorvastatin?",
]
# Ingress screen for personal data. Patient names can't be caught by a pattern; the model
# also refuses questions about a specific person.
PII = re.compile(r"\b\d{3}-\d{2}-\d{4}\b|[\w.+-]+@[\w-]+\.[\w.]+|\(?\b\d{3}\)?[\s.-]\d{3}[\s.-]\d{4}\b"
                 r"|\b(dob|date of birth|born on|mrn|medical record|ssn|social security)\b", re.I)


class Limiter:
    # shortcut: in memory, so limits hold per task; move to DynamoDB if the service runs >1 task
    def __init__(self):
        self.hits: dict[tuple, deque] = defaultdict(deque)

    def allow(self, key: tuple, limit: int, window: float) -> bool:
        now, q = time.monotonic(), self.hits[key]
        while q and q[0] <= now - window:
            q.popleft()
        if len(q) >= limit:
            return False
        q.append(now)
        return True


class Spend:
    def __init__(self):
        self.day, self.usd = "", 0.0

    def today(self) -> float:
        d = datetime.now(UTC).date().isoformat()
        if d != self.day:
            self.day, self.usd = d, 0.0
        return self.usd


limiter, spend = Limiter(), Spend()
answers: OrderedDict[tuple, dict] = OrderedDict()   # repeat questions, the examples above included, cost nothing


def client_ip(request: Request) -> str:
    # the AWS load balancer appends the address it saw as the last X-Forwarded-For entry
    xff = request.headers.get("x-forwarded-for")
    return xff.split(",")[-1].strip() if TRUST_PROXY and xff else request.client.host


def setup_tracing() -> None:
    # Langfuse (or any OTLP backend) via OTEL_EXPORTER_OTLP_ENDPOINT / _HEADERS; off when unset
    if os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
        provider = TracerProvider()
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
        trace.set_tracer_provider(provider)


@asynccontextmanager
async def lifespan(_: FastAPI):
    setup_tracing()
    async with mcp.session_manager.run():
        yield


app = FastAPI(title="PharmaGuard", lifespan=lifespan, docs_url="/api/docs", redoc_url=None)
# public, read-only and unauthenticated, so no localhost DNS-rebinding check
app.router.routes.extend(mcp.streamable_http_app(stateless_http=True, json_response=True,
                                                 host="0.0.0.0").routes)


@app.middleware("http")
async def limit_mcp(request: Request, call_next):
    if request.url.path.startswith("/mcp") and not all(
            limiter.allow(("mcp", client_ip(request), w), n, w) for n, w in LIMITS["mcp"]):
        return JSONResponse({"detail": "Rate limit: 60 MCP requests a minute."}, status_code=429)
    return await call_next(request)


class AskIn(BaseModel):
    question: str = Field(min_length=3, max_length=500)
    policy: Literal["routed", "fast", "workhorse"] = "routed"


@app.get("/health")
def health():
    return {"ok": True, "nadac_as_of": data.week(),
            "labels": data.db().execute("SELECT COUNT(*) FROM label").fetchone()[0]}


@app.get("/api/examples")
def examples():
    return {"examples": EXAMPLES, "policies": ["routed", "fast", "workhorse"]}


@app.post("/api/ask")
async def ask(body: AskIn, request: Request):
    if PII.search(body.question):
        raise HTTPException(422, "Remove personal or health information (names, dates of birth,"
                                 " record numbers, contact details) and ask about the drug only.")
    key = (" ".join(body.question.lower().split()), body.policy)
    if key in answers:
        answers.move_to_end(key)
        return {**answers[key], "cached": True, "cost_usd": 0.0}
    ip = client_ip(request)
    if not all(limiter.allow(("ask", ip, w), n, w) for n, w in LIMITS["ask"]):
        raise HTTPException(429, "Rate limit: 6 questions a minute, 40 a day. Example questions are"
                                 " cached and always work.")
    if spend.today() >= DAILY_BUDGET_USD:
        raise HTTPException(503, "Today's live budget is spent. Example questions are cached and"
                                 " still work; new questions reopen at 00:00 UTC.")
    try:
        result = await agent.ask(body.question, body.policy)
    except anthropic.RateLimitError:
        raise HTTPException(503, "The model provider is rate-limiting; try again in a minute.") from None
    except anthropic.AnthropicError as e:   # API errors, and a missing key at client creation
        raise HTTPException(502, f"Model provider error: {type(e).__name__}.") from None
    spend.usd += result["cost_usd"]
    answers[key] = result
    if len(answers) > 500:
        answers.popitem(last=False)
    return {**result, "cached": False}


if WEB.is_dir():   # the built React app; mounted last so the routes above win
    app.mount("/", StaticFiles(directory=WEB, html=True), name="web")
