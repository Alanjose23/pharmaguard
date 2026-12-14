from types import SimpleNamespace as NS

import pytest

from pharmaguard import agent


def usage(i=100, o=20, read=0, write=0):
    return NS(input_tokens=i, output_tokens=o, cache_read_input_tokens=read, cache_creation_input_tokens=write)


def msg(*blocks, stop="end_turn", u=None):
    return NS(content=list(blocks), stop_reason=stop, usage=u or usage())


def tool_use(name="lookup_cms_drug_price", **args):
    return NS(type="tool_use", id=f"t{len(args)}", name=name, input=args or {"drug": "atorvastatin 40 mg"})


def text(t):
    return NS(type="text", text=t)


class FakeStream:
    def __init__(self, m):
        self.m = m

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False

    async def __aiter__(self):
        for b in self.m.content:
            if b.type == "text":
                yield NS(type="text", text=b.text)

    async def get_final_message(self):
        return self.m


class FakeClient:
    """Stands in for AsyncAnthropic: replays canned messages and records each request."""

    def __init__(self, *messages):
        self.queue, self.requests = list(messages), []
        self.beta = NS(messages=NS(stream=self.stream))

    def stream(self, **kwargs):
        self.requests.append(kwargs)
        return FakeStream(self.queue.pop(0))


@pytest.mark.parametrize("q, tier", [
    ("What is the NADAC price of atorvastatin 40 mg?", "fast"),
    ("Does levothyroxine have a boxed warning?", "fast"),
    ("What do the labels say about taking aripiprazole together with fluoxetine?", "workhorse"),
    ("aripiprazole and fluoxetine dosing", "workhorse"),   # two drugs named, no keyword
])
def test_route(q, tier):
    assert agent.route(q) == tier


async def test_tool_loop_records_calls_sources_and_cost():
    fake = FakeClient(msg(tool_use(), stop="tool_use", u=usage(write=1000)),
                      msg(text('"ATORVASTATIN 40 MG TABLET" costs $0.03743 per EA'), u=usage(read=1000)))
    r = await agent.ask("price of atorvastatin 40 mg", client=fake)
    assert r["tier"] == "fast" and r["model"] == "claude-haiku-5-5"
    assert r["tool_calls"][0]["name"] == "lookup_cms_drug_price" and not r["tool_calls"][0]["is_error"]
    assert r["sources"][0]["result"]["matches"][0]["unit_price"] == "0.03743"
    assert r["cache_hit"] and r["ttft_ms"] is not None
    # 200 in + 40 out + 1000 cache write + 1000 cache read, at Haiku 5.5 prices
    assert r["cost_usd"] == pytest.approx((200 * 0.10 + 40 * 0.50 + 1000 * 0.125 + 1000 * 0.01) / 1e6)
    assert all(req["cache_control"] == {"type": "ephemeral"} for req in fake.requests)
    assert "fallbacks" not in fake.requests[0]       # Haiku 5.5 has no server-side fallback


async def test_workhorse_sends_fallbacks_and_no_cache_when_off():
    fake = FakeClient(msg(text("No interaction stated in the labels.")))
    r = await agent.ask("aripiprazole together with fluoxetine", client=fake, cache=False)
    req = fake.requests[0]
    assert r["model"] == "claude-sonnet-5-5" and req["fallbacks"] == "default"
    assert req["betas"] == [agent.FALLBACK_BETA] and "cache_control" not in req


async def test_tool_errors_go_back_to_the_model_flagged():
    fake = FakeClient(msg(tool_use(drug="atorvastatn"), stop="tool_use"), msg(text("Not found.")))
    r = await agent.ask("price of atorvastatn", client=fake)
    result = fake.requests[1]["messages"][-1]["content"][0]
    assert result["is_error"] and "Did you mean" in result["content"]
    assert r["tool_calls"][0]["is_error"] and not r["sources"]


async def test_turn_cap_stops_the_loop():
    fake = FakeClient(*[msg(tool_use(), stop="tool_use") for _ in range(agent.MAX_TURNS)])
    r = await agent.ask("price of atorvastatin 40 mg", client=fake)
    assert len(fake.requests) == agent.MAX_TURNS and r["answer"].startswith("Stopped")


async def test_refusal_reads_as_out_of_scope():
    r = await agent.ask("price of atorvastatin", client=FakeClient(msg(stop="refusal")))
    assert r["refused"] and r["answer"].startswith(agent.OUT_OF_SCOPE)
