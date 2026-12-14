"""Route a question to a model tier, run the tool loop, and account for tokens, time and dollars."""

import functools
import json
import re
import time

from anthropic import AsyncAnthropic
from mcp.server.mcpserver.exceptions import ToolError
from opentelemetry import trace

from pharmaguard import data
from pharmaguard.tools import mcp

TIERS = {"fast": {"model": "claude-haiku-5-5", "effort": "low"},
         "workhorse": {"model": "claude-sonnet-5-5", "effort": "medium"}}
# $ per million tokens: input, output, cache read, cache write (5-minute TTL).
# shortcut: list prices as of 2026-11, Haiku under 100K-token prompts; reread the pricing page when models change
PRICES = {"claude-haiku-5-5": (0.10, 0.50, 0.01, 0.125),
          "claude-sonnet-5-5": (2.00, 10.00, 0.10, 2.50)}
FALLBACK_BETA = "server-side-fallback-2026-07-01"
MAX_TURNS = 6            # model calls per question
MAX_TOKENS = 4096        # per call, thinking included
TOKEN_CAP = 60_000       # per question, all calls; the OWASP LLM10 unbounded-consumption guard
OUT_OF_SCOPE = "Out of scope:"

SYSTEM = f"""You are PharmaGuard, a reference assistant for U.S. drug acquisition prices and FDA drug labels. You answer only from the results of your tools.

Scope
- In scope: CMS NADAC prices (what pharmacies pay to acquire a drug), cheaper generics and same-class alternatives by NADAC price, and what an FDA label says: dosing, warnings, boxed warnings, contraindications, interactions, use in specific populations.
- Out of scope: everything else, and any question about a specific person, the user included ("can I take...", "my patient...", "should she stop..."). For these, reply with one line that begins "{OUT_OF_SCOPE}" followed by what you can answer instead, and call no tools.

Answering
- Call a tool for every fact you state. Never answer from memory.
- Quote label text word for word inside double quotes, then cite it as [DRUG label, section]. Copy each quote exactly from a tool result; never paraphrase inside quotes.
- State prices exactly as the tool returns them, per pricing unit, with the NADAC file date. Say once that NADAC is a pharmacy acquisition cost, not a patient price.
- For two drugs, search each drug's label (interactions section first) with the other drug's name in the query. If neither label mentions the other, say "No interaction stated in the labels", which is not the same as safe. Never call a combination safe.
- If a tool returns an error, follow its advice once; if it fails again, say what was not found.
- Keep answers under 150 words, not counting quotes."""

INTERACTION = re.compile(r"\b(interact\w*|together|combin\w*|concomitant\w*|co-?administ\w*|versus|vs)\b", re.I)
tracer = trace.get_tracer("pharmaguard")


@functools.cache
def _drug_words() -> frozenset[str]:
    # first word of every labeled drug name: enough to count how many drugs a question names
    rows = data.db().execute("SELECT brand, generic FROM label").fetchall()
    return frozenset(n.split()[0].lower() for r in rows for n in r if n and len(n.split()[0]) > 3)


def route(question: str) -> str:
    """Workhorse for multi-hop questions (two drugs, an interaction); fast tier for single lookups."""
    named = {w for w in re.findall(r"[a-z]+", question.lower()) if w in _drug_words()}
    return "workhorse" if INTERACTION.search(question) or len(named) >= 2 else "fast"


def cost(model: str, u) -> float:
    i, o, cr, cw = PRICES[model]
    return (u.input_tokens * i + u.output_tokens * o + (u.cache_read_input_tokens or 0) * cr
            + (u.cache_creation_input_tokens or 0) * cw) / 1e6


@functools.cache
def _client() -> AsyncAnthropic:
    return AsyncAnthropic()   # created after app startup registers the tracer provider


async def claude_tools() -> list[dict]:
    # the MCP server's own schemas, so both doors share one definition
    return [{"name": t.name, "description": t.description, "input_schema": t.input_schema}
            for t in await mcp.list_tools()]


async def call_tool(name: str, args: dict) -> tuple[str, bool]:
    with tracer.start_as_current_span(f"tool {name}") as span:
        span.set_attribute("tool.arguments", json.dumps(args)[:500])
        try:
            r = await mcp.call_tool(name, args)
            out = (json.dumps(r.structured_content, separators=(",", ":")) if r.structured_content
                   else "".join(c.text for c in r.content if c.type == "text"))
            err = bool(r.is_error)
        except ToolError as e:
            out, err = str(e), True
        span.set_attribute("tool.result_bytes", len(out))
        span.set_attribute("tool.is_error", err)
        return out, err


async def ask(question: str, policy: str = "routed", client: AsyncAnthropic | None = None,
              cache: bool = True) -> dict:
    client = client or _client()
    tier = route(question) if policy == "routed" else policy
    model, effort = TIERS[tier]["model"], TIERS[tier]["effort"]
    tools = await claude_tools()
    messages: list[dict] = [{"role": "user", "content": question}]
    used = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}
    calls, sources, dollars, ttft, stop = [], [], 0.0, None, None
    t0 = time.perf_counter()
    with tracer.start_as_current_span("pharmaguard.ask") as span:
        for _ in range(MAX_TURNS):
            kwargs = {"model": model, "max_tokens": MAX_TOKENS, "system": SYSTEM, "tools": tools,
                      "messages": messages, "output_config": {"effort": effort}}
            if cache:   # caches the longest stable prefix: tools + system, then the turns so far
                kwargs["cache_control"] = {"type": "ephemeral"}
            if tier == "workhorse":   # server-side refusal fallback; Haiku 5.5 has none
                kwargs |= {"betas": [FALLBACK_BETA], "fallbacks": "default"}
            async with client.beta.messages.stream(**kwargs) as stream:
                async for event in stream:
                    if ttft is None and event.type == "text":
                        ttft = (time.perf_counter() - t0) * 1000
                msg = await stream.get_final_message()
            u = msg.usage
            used["input"] += u.input_tokens
            used["output"] += u.output_tokens
            used["cache_read"] += u.cache_read_input_tokens or 0
            used["cache_write"] += u.cache_creation_input_tokens or 0
            dollars += cost(model, u)
            stop = msg.stop_reason
            uses = [b for b in msg.content if b.type == "tool_use"]
            if stop != "tool_use" or not uses or sum(used.values()) > TOKEN_CAP:
                break
            messages.append({"role": "assistant", "content": msg.content})
            results = []
            for b in uses:
                t = time.perf_counter()
                out, err = await call_tool(b.name, b.input)
                calls.append({"name": b.name, "input": b.input, "is_error": err, "bytes": len(out),
                              "ms": round((time.perf_counter() - t) * 1000, 1)})
                if not err:
                    sources.append({"tool": b.name, "result": json.loads(out)})
                results.append({"type": "tool_result", "tool_use_id": b.id, "content": out, "is_error": err})
            messages.append({"role": "user", "content": results})
        answer = "".join(b.text for b in msg.content if b.type == "text").strip()
        if stop == "refusal":
            answer = f"{OUT_OF_SCOPE} the model declined this request."
        elif stop == "tool_use":   # ran out of turns or tokens mid-loop
            answer = (answer + "\n\n" if answer else "") + "Stopped: this question hit the per-question limit."
        result = {"answer": answer, "refused": answer.startswith(OUT_OF_SCOPE), "policy": policy,
                  "tier": tier, "model": model, "stop_reason": stop,
                  "ttft_ms": round(ttft, 1) if ttft is not None else None,
                  "total_ms": round((time.perf_counter() - t0) * 1000, 1),
                  "cost_usd": round(dollars, 6), "usage": used, "cache_hit": used["cache_read"] > 0,
                  "tool_calls": calls, "sources": sources}
        span.set_attributes({"pharmaguard.policy": policy, "pharmaguard.tier": tier,
                             "gen_ai.request.model": model, "pharmaguard.cost_usd": result["cost_usd"],
                             "pharmaguard.ttft_ms": result["ttft_ms"] or -1.0,
                             "pharmaguard.cache_read_tokens": used["cache_read"],
                             "pharmaguard.tool_calls": len(calls), "pharmaguard.refused": result["refused"]})
    return result
