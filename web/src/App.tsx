import { useEffect, useState, type FormEvent } from "react";

type Policy = "routed" | "fast" | "workhorse";
type ToolCall = { name: string; input: Record<string, unknown>; is_error: boolean; bytes: number; ms: number };
type Source = { tool: string; result: Record<string, unknown> };
type Answer = {
  answer: string; refused: boolean; policy: Policy; tier: string; model: string;
  ttft_ms: number | null; total_ms: number; cost_usd: number; cache_hit: boolean; cached: boolean;
  usage: Record<string, number>; tool_calls: ToolCall[]; sources: Source[];
};

const POLICIES: Record<Policy, string> = {
  routed: "Routed by complexity",
  fast: "Always fast (Haiku 5.5)",
  workhorse: "Always workhorse (Sonnet 5.5)",
};

export default function App() {
  const [question, setQuestion] = useState("");
  const [policy, setPolicy] = useState<Policy>("routed");
  const [examples, setExamples] = useState<string[]>([]);
  const [result, setResult] = useState<Answer | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    fetch("/api/examples").then((r) => r.json()).then((d) => setExamples(d.examples)).catch(() => {});
  }, []);

  async function ask(q: string, e?: FormEvent) {
    e?.preventDefault();
    if (q.trim().length < 3) return;
    setQuestion(q);
    setBusy(true);
    setError("");
    try {
      const r = await fetch("/api/ask", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ question: q, policy }),
      });
      const body = await r.json();
      if (!r.ok) throw new Error(typeof body.detail === "string" ? body.detail : "Invalid question.");
      setResult(body);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <main>
      <p className="banner" role="note">
        Public reference data only. Not medical advice. Do not enter patient or personal health information.
      </p>
      <h1>PharmaGuard</h1>
      <p className="lede">
        What U.S. pharmacies pay for a drug (CMS NADAC) and what its FDA label says, answered by a
        Claude agent that cites its sources. The same tools are an MCP server at <code>/mcp</code>.
      </p>

      <form onSubmit={(e) => ask(question, e)}>
        <label htmlFor="q">Question</label>
        <textarea id="q" rows={3} maxLength={500} value={question}
                  onChange={(e) => setQuestion(e.target.value)} placeholder="Is there a cheaper generic for Crestor 10 mg?" />
        <div className="row">
          <label htmlFor="policy">Model routing</label>
          <select id="policy" value={policy} onChange={(e) => setPolicy(e.target.value as Policy)}>
            {Object.entries(POLICIES).map(([k, v]) => <option key={k} value={k}>{v}</option>)}
          </select>
          <button type="submit" disabled={busy || question.trim().length < 3}>{busy ? "Asking…" : "Ask"}</button>
        </div>
      </form>

      <div className="examples" aria-label="Example questions">
        {examples.map((x) => <button key={x} type="button" disabled={busy} onClick={() => ask(x)}>{x}</button>)}
      </div>

      <section aria-live="polite" aria-busy={busy}>
        {error && <p className="error" role="alert">{error}</p>}
        {result && <Result r={result} />}
      </section>
    </main>
  );
}

function Result({ r }: { r: Answer }) {
  return (
    <article>
      <dl className="stats">
        <div><dt>Model</dt><dd>{r.model} ({r.tier})</dd></div>
        <div><dt>Prompt cache</dt><dd>{r.cache_hit ? `hit, ${r.usage.cache_read ?? 0} tokens` : "miss"}</dd></div>
        <div><dt>First token</dt><dd>{r.ttft_ms == null ? "–" : `${Math.round(r.ttft_ms)} ms`}</dd></div>
        <div><dt>Total</dt><dd>{Math.round(r.total_ms)} ms</dd></div>
        <div><dt>Cost</dt><dd>{r.cached ? "$0 (answer cached)" : `$${r.cost_usd.toFixed(6)}`}</dd></div>
      </dl>
      <p className="answer">{r.answer}</p>
      {r.tool_calls.length > 0 && (
        <>
          <h2>Tool calls</h2>
          <ol className="calls">
            {r.tool_calls.map((c, i) => (
              <li key={i} className={c.is_error ? "bad" : ""}>
                <code>{c.name}({JSON.stringify(c.input)})</code> {c.bytes} bytes, {c.ms} ms{c.is_error && ", error"}
              </li>
            ))}
          </ol>
        </>
      )}
      {r.sources.length > 0 && (
        <>
          <h2>Sources</h2>
          {r.sources.map((s, i) => (
            <details key={i}>
              <summary>{s.tool}</summary>
              <pre>{JSON.stringify(s.result, null, 2)}</pre>
            </details>
          ))}
        </>
      )}
    </article>
  );
}
