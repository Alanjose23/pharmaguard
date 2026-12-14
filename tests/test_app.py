import socket
import threading
import time

import pytest
import uvicorn
from fastapi.testclient import TestClient
from mcp import Client

from pharmaguard import app as appmod

ANSWER = {"answer": "ok", "refused": False, "policy": "routed", "tier": "fast", "model": "m",
          "stop_reason": "end_turn", "ttft_ms": 1.0, "total_ms": 2.0, "cost_usd": 0.01,
          "usage": {}, "cache_hit": False, "tool_calls": [], "sources": []}


@pytest.fixture
def client(monkeypatch):
    calls = []

    async def fake_ask(question, policy):
        calls.append(question)
        return dict(ANSWER)

    monkeypatch.setattr(appmod.agent, "ask", fake_ask)
    monkeypatch.setattr(appmod, "limiter", appmod.Limiter())
    monkeypatch.setattr(appmod, "spend", appmod.Spend())
    monkeypatch.setattr(appmod, "answers", appmod.OrderedDict())
    # no `with`: skips the lifespan, whose MCP session manager may start once per process
    # (test_mcp_over_http starts it, in a real server)
    c = TestClient(appmod.app)
    c.calls = calls
    return c


def ask(c, q="What is the NADAC price of lisinopril 10 mg?", policy="routed"):
    return c.post("/api/ask", json={"question": q, "policy": policy})


def test_health(client):
    assert client.get("/health").json()["nadac_as_of"] == "2026-09-23"


@pytest.mark.parametrize("q", ["my SSN is 123-45-6789, price of lisinopril?",
                               "patient DOB 01/02/1980 on lisinopril", "call me at (555) 123-4567",
                               "email jane@example.com about lisinopril"])
def test_personal_data_is_rejected_before_the_model(client, q):
    r = ask(client, q)
    assert r.status_code == 422 and not client.calls


def test_ndc_numbers_are_not_mistaken_for_phone_numbers(client):
    assert ask(client, "price of NDC 0378-4619-16 and 72205002390").status_code == 200


def test_repeat_questions_are_free(client):
    assert ask(client).json()["cached"] is False
    again = ask(client, "what is the NADAC   price of LISINOPRIL 10 mg?").json()
    assert again["cached"] and again["cost_usd"] == 0 and len(client.calls) == 1


def test_rate_limit_per_minute(client):
    codes = [ask(client, f"price of lisinopril {i} mg").status_code for i in range(7)]
    assert codes[:6] == [200] * 6 and codes[6] == 429


def test_daily_budget_stops_live_questions(client, monkeypatch):
    monkeypatch.setattr(appmod, "DAILY_BUDGET_USD", 0.015)
    assert [ask(client, f"price of drug {i}").status_code for i in range(3)] == [200, 200, 503]


def test_policy_is_validated(client):
    assert ask(client, policy="cheapest").status_code == 422


def test_mcp_rate_limit(client, monkeypatch):
    monkeypatch.setitem(appmod.LIMITS, "mcp", [(0, 60)])
    assert client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).status_code == 429


async def test_mcp_over_http():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(appmod.app, port=port, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    while not server.started:
        time.sleep(0.05)
    try:
        async with Client(f"http://127.0.0.1:{port}/mcp") as c:
            assert c.protocol_version == "2026-07-28"
            r = await c.call_tool("lookup_cms_drug_price", {"drug": "lisinopril 10 mg"})
        assert r.structured_content["matches"][0]["description"] == "LISINOPRIL 10 MG TABLET"
    finally:
        server.should_exit = True
