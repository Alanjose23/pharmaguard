import json

import pytest
from mcp import Client

from pharmaguard.tools import LabelOut, Passage, bounded, mcp


async def call(name, args):
    async with Client(mcp) as c:
        return await c.call_tool(name, args)


async def test_three_read_only_tools():
    async with Client(mcp) as c:
        tools = (await c.list_tools()).tools
    assert sorted(t.name for t in tools) == ["compare_therapeutic_alternatives", "lookup_cms_drug_price",
                                             "search_fda_label_section"]
    for t in tools:
        assert t.annotations.read_only_hint and not t.annotations.destructive_hint
        assert "Use when" in t.description and "Do not use" in t.description


async def test_price_by_name_collapses_ndcs():
    r = await call("lookup_cms_drug_price", {"drug": "atorvastatin 40 mg"})
    m = r.structured_content["matches"]
    assert not r.is_error and m[0]["description"] == "ATORVASTATIN 40 MG TABLET"
    assert m[0]["ndc_count"] > 1 and "not what a patient" in r.structured_content["note"]


async def test_price_by_ndc_has_history():
    r = await call("lookup_cms_drug_price", {"drug": "82009017910"})
    assert r.structured_content["matches"][0]["example_ndc"] == "82009017910"
    assert r.structured_content["price_changes"]


async def test_not_found_says_what_to_try():
    r = await call("lookup_cms_drug_price", {"drug": "atorvastatn"})
    assert r.is_error and "Did you mean: ATORVASTATIN" in r.content[0].text


async def test_arguments_are_validated():
    r = await call("search_fda_label_section", {"drug": "x", "query": "dose", "section": "nonsense"})
    assert r.is_error and "drug" in r.content[0].text and "section" in r.content[0].text


async def test_label_search_follows_section_hint():
    r = await call("search_fda_label_section", {"drug": "levothyroxine", "query": "boxed warning"})
    assert r.structured_content["passages"][0]["section"] == "boxed_warning"


async def test_alternatives_for_a_brand_give_the_generic_price():
    r = await call("compare_therapeutic_alternatives", {"drug": "crestor 10 mg tablet"})
    brand = r.structured_content["brand_vs_generic"]
    assert brand[0]["description"] == "CRESTOR 10 MG TABLET"
    assert float(brand[0]["generic_unit_price"]) < float(brand[0]["brand_unit_price"])


async def test_alternatives_include_the_drug_class():
    r = await call("compare_therapeutic_alternatives", {"drug": "atorvastatin"})
    assert "HMG-CoA" in r.structured_content["drug_class"]
    assert {c["ingredient"] for c in r.structured_content["same_class"]} >= {"SIMVASTATIN", "LOVASTATIN"}


@pytest.mark.parametrize("limit", [300, 1000])
def test_byte_budget_trims_rows(limit):
    out = LabelOut(drug="X", generic="X", set_id="s", label_effective="2026",
                   passages=[Passage(section="dosage", text="y" * 200) for _ in range(5)])
    out = bounded(out, ("passages",), limit)
    assert len(out.model_dump_json()) <= limit and out.truncated
    assert json.loads(out.model_dump_json())["passages"] or limit == 300
