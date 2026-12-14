# PharmaGuard Cloud

> **Public reference data only. Not medical advice. Do not enter patient or personal health information.**

What U.S. pharmacies pay for a drug (CMS NADAC, 1,148,056 weekly price rows) and what its
FDA label says (openFDA Structured Product Labeling, 228 labels), answered by a Claude agent
that routes each question to a cheap or a strong model, cites what it quotes, and reports the
model, cache hit, latency and dollar cost of every answer. The same three tools are a public
MCP server.

**Live:** `<URL after first deploy>` · **MCP:** `<URL>/mcp` (Streamable HTTP, protocol `2026-07-28`)

It productionizes [PharmaCLI](https://github.com/Alanjose23/pharmacli), which ran locally on
Ollama. Local containers hide the hard production problems: unbounded token spend, silent
multi-step tool failures, prompt regressions, and no cloud governance. This project addresses
each one.

```mermaid
flowchart LR
  U[Browser] -->|HTTPS| S
  C[Any MCP client] -->|/mcp| S
  subgraph S[ECS Express Mode: one Fargate task]
    A[/api/ask/] --> R{router}
    R -->|single lookup| H[Haiku 5.5]
    R -->|two drugs / interaction| W[Sonnet 5.5]
    H & W <-->|tool calls| M[MCP server: 3 read-only tools]
    MCP[/mcp/] --> M
    M --> D[(SQLite: NADAC + label passages, FTS5)]
  end
  S -.->|OpenTelemetry| L[Langfuse]
```

## The tools

Narrow, typed and read-only (`readOnlyHint`). Each has Pydantic input and output schemas, a
hard byte budget on its result (4-6 KB, rows dropped and `truncated: true` set), and errors
that say what to try next (`Did you mean: ATORVASTATIN?`). The web agent calls them through
the same MCP server that external clients use, so both share one schema and one validation
path.

| tool | use when | do not use for |
|---|---|---|
| `lookup_cms_drug_price` | what a drug costs pharmacies; how an NDC's price moved | patient, cash or insurer prices; anything clinical |
| `search_fda_label_section` | what the label says: dosing, boxed warning, contraindications, interactions, populations | prices; advice for a specific person |
| `compare_therapeutic_alternatives` | cheaper generic, cheaper equivalent, same-class options | deciding a switch for a person |

Why not let the agent write SQL over 1.1M rows? A typed tool can't be prompt-injected into a
`DROP`, can't return 40 MB into the context, and can be tested.

## Results

Retrieval and routing, measured with no model calls (`evals/run.py --retrieval`, runs in CI):

| metric | value |
|---|---|
| Retrieval Recall@5 (89 cases with gold facts) | **0.910** |
| Router accuracy (93 in-scope cases) | **0.978** |

Full agent, 120 golden cases, four policies: **not run yet** (it calls the API; estimated at
roughly $5 for all four policies). Running it writes this table into `evals/results/summary.json`:

| policy | Recall@5 | citation faithfulness | out-of-scope refusal | p50 / p95 TTFT | $ per 1,000 queries |
|---|---|---|---|---|---|
| Always-Fast (Haiku 5.5) | | | | | |
| Always-Workhorse (Sonnet 5.5) | | | | | |
| Complexity-Routed + cached | | | | | |
| Complexity-Routed, no cache | | | | | |

How it is scored:
- **Citation faithfulness is a check, not a judge.** Every sentence the answer quotes must
  appear word for word in a passage the agent retrieved, and every price it states must appear
  in a tool result. No LLM grades another LLM.
- **The 120 cases:** 30 label questions, 18 drug pairs and 27 out-of-scope or patient-specific
  questions, all from PharmaCLI's hand-written answer keys; plus 23 price and 22
  cheaper-generic questions drawn from the database, whose gold answers are the CMS numbers.
- **Caveat:** the retrieval heuristics (section hints, table indexing) were tuned while
  watching this set, and there is no held-out split.

## Cost and abuse controls (OWASP LLM10, unbounded consumption)

- Per IP: 6 questions a minute and 40 a day; 60 MCP requests a minute.
- Per question: at most 6 model calls, 4,096 output tokens each, and 60,000 tokens in total.
- Per day: `DAILY_BUDGET_USD` (default $2) of live spend. Past it, only cached answers are
  served.
- Repeated questions, the example buttons included, are served from cache at $0.
- **Set a spend limit on the Anthropic Console workspace.** It is the only hard cap; the
  others live in one task's memory.
- Input that looks like personal data (SSN, phone number, email, DOB, MRN) is rejected with
  a 422 before any model call, and the model refuses questions about a specific person.
- The data is public (CMS, openFDA) and contains no PHI. Never connect real pharmacy or EHR
  data to this without a BAA chain.

## Run it locally

```bash
uv sync                                                  # Python 3.12, installs pharmacli for the evals
uv run python evals/make_cases.py ../pharmacli           # label/pair/refusal cases (their set ids)
uv run python scripts/build_data.py ../pharmacli/pharmacli.db   # ~3 min: NADAC copy + openFDA labels
uv run python evals/make_cases.py ../pharmacli           # again: adds the price cases
(cd web && npm ci && npm run build)
ANTHROPIC_API_KEY=... uv run uvicorn pharmaguard.app:app --port 8000   # http://localhost:8000
uv run pytest -q                                         # 31 tests, on the committed tests/fixture.db
uv run python evals/run.py --retrieval                   # free
uv run python evals/run.py --policy routed fast workhorse routed-nocache   # billed
```

`pharmacli.db` comes from `pharmacli fetch` in PharmaCLI. `build_data.py` copies only its
public `nadac` table, never the shelf, cost or package tables.

## Deploy (AWS, Terraform, GitHub Actions over OIDC)

The infrastructure has two Terraform roots, so CI can deploy but never grant itself
permissions:

- `infra/bootstrap`, applied once by you with admin credentials: the S3 bucket for state and
  data, the ECS execution and infrastructure roles, the GitHub OIDC provider, and a deploy
  role that only `main` of this repo can assume.
- `infra/app`, applied by CI on every push to `main`: ECR, the Secrets Manager secret, the
  CloudWatch log group, and the ECS Express Mode service, which gets a public HTTPS URL with
  no load balancer to configure.

```bash
terraform -chdir=infra/bootstrap init && terraform -chdir=infra/bootstrap apply
B=$(terraform -chdir=infra/bootstrap output -raw bucket)
aws s3 cp data/pharmaguard.db s3://$B/data/pharmaguard.db
terraform -chdir=infra/app init -backend-config="bucket=$B" && terraform -chdir=infra/app apply   # no service yet
aws secretsmanager put-secret-value --secret-id pharmaguard/app \
  --secret-string '{"ANTHROPIC_API_KEY":"sk-ant-...","OTEL_EXPORTER_OTLP_HEADERS":""}'
```

Then, in the GitHub repo, set the variables `AWS_DEPLOY_ROLE_ARN` (bootstrap output) and
`AWS_BUCKET`, and push to `main`. For Langfuse, also set the variable
`OTLP_ENDPOINT=https://us.cloud.langfuse.com/api/public/otel`, and set the secret's
`OTEL_EXPORTER_OTLP_HEADERS` to
`authorization=Basic%20<base64 of public:secret key>,x-langfuse-ingestion-version=4`.

**Why ECS Express Mode, not Kubernetes?** One stateless container needs no cluster to run.
App Runner was the obvious choice, but it closed to new customers on 2026-04-30, and AWS
names Express Mode as its successor.

## Known limits

- NADAC is as of the 2026-09-23 file. Rerun `pharmacli fetch --update` and `build_data.py`
  to refresh.
- Labels cover the 300 most-listed NADAC ingredients plus the eval's labels: 228 labels in
  all.
- A brand without its own label (Lipitor) still gets its NADAC generic price, but no
  same-class comparison.
- The router is a keyword rule plus a count of drug names. Two cases that name two drugs but
  need only one label go to the stronger model.
- Rate limits, the answer cache and the daily budget are per task, so the service is pinned
  to one task.
