"""The three read-only MCP tools. The web app's agent calls them through this same server."""

from typing import Annotated, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from pharmaguard import data

Section = Literal["boxed_warning", "indications", "dosage", "dosage_forms", "contraindications",
                  "warnings", "adverse_reactions", "interactions", "specific_populations",
                  "overdosage", "pharmacology", "how_supplied", "counseling"]
DrugName = Annotated[str, Field(min_length=2, max_length=80, description=(
    "Drug as a person would name it: generic or brand, optionally with strength"
    " ('atorvastatin', 'Lipitor 40 mg'), or an 11-digit NDC."))]
Limit = Annotated[int, Field(ge=1, le=10, description="Most rows to return.")]


class PriceRow(BaseModel):
    description: str
    unit_price: str
    unit_price_max: str | None = None
    pricing_unit: str
    rate_class: str
    otc: str
    ndc_count: int
    example_ndc: str


class PriceChange(BaseModel):
    effective_date: str
    unit_price: str


class PriceOut(BaseModel):
    as_of_date: str
    total_matches: int | None = None
    matches: list[PriceRow]
    price_changes: list[PriceChange] = []
    note: str
    truncated: bool = False


class Passage(BaseModel):
    section: str
    text: str


class LabelOut(BaseModel):
    drug: str
    generic: str
    set_id: str
    label_effective: str
    passages: list[Passage]
    truncated: bool = False


class SameMolecule(BaseModel):
    description: str
    unit_price: str
    pricing_unit: str
    ndc_count: int


class BrandGeneric(BaseModel):
    description: str
    brand_unit_price: str
    generic_unit_price: str
    pricing_unit: str
    saving_pct: float


class ClassAlternative(BaseModel):
    ingredient: str
    description: str
    unit_price: str
    pricing_unit: str


class AlternativesOut(BaseModel):
    as_of_date: str
    molecule: str
    drug_class: str | None
    same_molecule: list[SameMolecule]
    brand_vs_generic: list[BrandGeneric]
    same_class: list[ClassAlternative]
    note: str
    truncated: bool = False


def bounded[M: BaseModel](model: M, lists: tuple[str, ...], limit: int) -> M:
    # a hard byte budget per result: drop rows from the longest list until the JSON fits
    while len(model.model_dump_json()) > limit and any(getattr(model, f) for f in lists):
        getattr(model, max(lists, key=lambda f: len(getattr(model, f)))).pop()
        model.truncated = True
    return model


mcp = MCPServer(
    "pharmaguard",
    instructions="Read-only U.S. drug reference: CMS NADAC acquisition prices and FDA label text."
                 " Public reference data only. Not medical advice; never send patient information.")
READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True,
                            open_world_hint=False)


@mcp.tool(annotations=READ_ONLY, description=(
    "Current CMS NADAC price per unit (what U.S. retail pharmacies pay to acquire a drug), one row"
    " per product description, with the NADAC file date. Given an 11-digit NDC it also returns that"
    " product's recent price changes.\n"
    "Use when: the question is what a drug costs pharmacies, or how its NADAC price moved.\n"
    "Do not use for: what a patient, cash customer or insurer pays (NADAC is not that); cheaper"
    " substitutes (use compare_therapeutic_alternatives); anything clinical."))
def lookup_cms_drug_price(drug: DrugName, max_results: Limit = 5) -> PriceOut:
    try:
        return bounded(PriceOut(**data.prices(drug, max_results)), ("matches", "price_changes"), 4000)
    except data.NotFound as e:
        raise ToolError(str(e)) from None


@mcp.tool(annotations=READ_ONLY, description=(
    "Verbatim passages from one drug's FDA label (Structured Product Labeling via openFDA), best"
    " matches for `query` first, optionally limited to one section.\n"
    "Use when: the question is what the label says: dosing, warnings, boxed warning,"
    " contraindications, interactions, use in pregnancy or other populations. For two drugs"
    " together, call once per drug with the other drug's name in `query`.\n"
    "Do not use for: prices; advice for a specific person; anything the label would not contain."))
def search_fda_label_section(
    drug: DrugName,
    query: Annotated[str, Field(min_length=2, max_length=300, description=(
        "What to find in the label, in plain words ('maximum daily dose in adults').")) ],
    section: Annotated[Section | None, Field(description="Limit to this label section.")] = None,
    max_passages: Annotated[int, Field(ge=1, le=5, description="Most passages to return.")] = 5,
) -> LabelOut:
    try:
        return bounded(LabelOut(**data.label_passages(drug, query, section, max_passages)),
                       ("passages",), 6000)
    except data.NotFound as e:
        raise ToolError(str(e)) from None


@mcp.tool(annotations=READ_ONLY, description=(
    "Cheaper options for a drug by NADAC price: the cheapest products of the same molecule, the"
    " generic price NADAC carries for a brand, and other drugs in the same FDA established"
    " pharmacologic class.\n"
    "Use when: the question asks for a cheaper generic, a cheaper equivalent, or alternatives in"
    " the same class.\n"
    "Do not use for: deciding a switch for a person (that is a prescriber's call); a single"
    " price (use lookup_cms_drug_price)."))
def compare_therapeutic_alternatives(drug: DrugName, max_results: Limit = 5) -> AlternativesOut:
    try:
        return bounded(AlternativesOut(**data.alternatives(drug, max_results)),
                       ("same_molecule", "brand_vs_generic", "same_class"), 4000)
    except data.NotFound as e:
        raise ToolError(str(e)) from None
