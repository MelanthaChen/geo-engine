import { useCallback, useEffect, useState, type ReactNode } from "react";
import { Button } from "../../@/components/ui/button";
import { Page, PageHeader, SectionHeader, SummaryCard, SummaryGrid, EmptyState, fieldClassName } from "@/components/layout/PageLayout";
import { trainingData, type CollectionConfig, type Job, type Overview, type Preview, type Paginated, type RecordSummary, type Question, type Version } from "@/api/trainingData";

const initial: CollectionConfig = { topic: "", query_count: 20, language: "en", categories: [],
  intents: ["informational", "comparison", "commercial", "how_to", "troubleshooting"], seed_questions: [],
  provider: "exa", top_k: 5, max_search_calls: 20, delay_seconds: 2,
  allowed_domains: [], blocked_domains: [], source_terms_reviewed: false };
const panel = "space-y-4 rounded-xl border border-zinc-800 bg-zinc-950 p-5";
function Field({label, children}: {label: string; children: ReactNode}) {
  return <label className="block space-y-2 text-sm text-zinc-300"><span>{label}</span>{children}</label>;
}
function errorText(reason: unknown) {
  const detail = (reason as {response?: {data?: {detail?: unknown}}}).response?.data?.detail;
  return typeof detail === "string" ? detail : detail ? JSON.stringify(detail) : "The request failed. Check the backend connection and retry.";
}
function Pager({offset, total, size, change}: {offset: number; total: number; size: number; change: (offset: number) => void}) {
  return <div className="flex items-center gap-3 text-sm text-zinc-400">
    <Button variant="outline" disabled={!offset} onClick={() => change(Math.max(0, offset - size))}>Previous</Button>
    <span>{total ? offset + 1 : 0}–{Math.min(offset + size, total)} of {total}</span>
    <Button variant="outline" disabled={offset + size >= total} onClick={() => change(offset + size)}>Next</Button>
  </div>;
}

export function TrainingDataCollection() {
  const [overview, setOverview] = useState<Overview | null>(null);
  const [config, setConfig] = useState(initial);
  const [preview, setPreview] = useState<Preview | null>(null);
  const [jobs, setJobs] = useState<Paginated<Job>>({items: [], total: 0});
  const [jobOffset, setJobOffset] = useState(0);
  const [selected, setSelected] = useState("");
  const [records, setRecords] = useState<Paginated<RecordSummary>>({items: [], total: 0});
  const [questions, setQuestions] = useState<Paginated<Question>>({items: [], total: 0});
  const [versions, setVersions] = useState<Paginated<Version>>({items: [], total: 0});
  const [versionOffset, setVersionOffset] = useState(0);
  const [versionId, setVersionId] = useState("");
  const [q, setQ] = useState("");
  const [status, setStatus] = useState("");
  const [offset, setOffset] = useState(0);
  const [view, setView] = useState<"records" | "questions">("records");
  const [detail, setDetail] = useState<Record<string, unknown> | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [refreshToken, setRefreshToken] = useState(0);
  const update = <K extends keyof CollectionConfig>(key: K, value: CollectionConfig[K]) => {
    setConfig(current => ({...current, [key]: value})); setPreview(null);
  };
  const perform = async (work: () => Promise<unknown>) => {
    setBusy(true); setError("");
    try { await work(); setRefreshToken(value => value + 1); }
    catch (reason) { setError(errorText(reason)); }
    finally { setBusy(false); }
  };
  const chooseJob = (id: string) => { setSelected(id); setOffset(0); setVersionOffset(0); setVersionId(""); setDetail(null); setRecords({items: [], total: 0}); setQuestions({items: [], total: 0}); setVersions({items: [], total: 0}); };
  const refresh = useCallback(async () => {
    const [summary, page] = await Promise.all([trainingData.overview(), trainingData.jobs(jobOffset)]);
    return {summary, page};
  }, [jobOffset]);
  useEffect(() => {
    let alive = true;
    const load = () => refresh().then(({summary, page}) => {
      if (alive) { setOverview(summary); setJobs(page); }
    }).catch(reason => { if (alive) setError(errorText(reason)); });
    void load();
    const timer = window.setInterval(load, 5000);
    return () => { alive = false; window.clearInterval(timer); };
  }, [refresh, refreshToken]);
  useEffect(() => {
    if (!selected) return;
    let alive = true;
    const timer = window.setTimeout(() => {
      Promise.all([trainingData.records(selected, q, offset), trainingData.questions(selected, q, status, offset), trainingData.versions(selected, versionOffset)])
        .then(([rows, queries, datasets]) => { if (alive) { setRecords(rows); setQuestions(queries); setVersions(datasets); } })
        .catch(reason => { if (alive) setError(errorText(reason)); });
    }, 200);
    return () => { alive = false; window.clearTimeout(timer); };
  }, [selected, q, status, offset, versionOffset, refreshToken, jobs]);
  const version = versions.items.find(row => row.id === versionId) ?? versions.items[0];

  return <Page>
    <PageHeader eyebrow="Research datasets" title="GEO Training Data" description="Collect questions, search results and source evidence for future GEO research. Collections are workspace-wide. Search rank is an observation; AI citations and supervised labels are not inferred." />
    {error && <div role="alert" className="rounded-lg border border-red-900 bg-red-950/40 p-4 text-sm text-red-200">{error}</div>}
    <SummaryGrid>
      {([['Questions', overview?.questions], ['Search results', overview?.search_results], ['Unique webpages', overview?.unique_webpages], ['Processed records', overview?.processed_records], ['Dataset versions', overview?.dataset_versions], ['Failed / pending jobs', overview ? `${overview.failed_jobs} / ${overview.pending_jobs}` : undefined]] as const).map(([label, value]) => <SummaryCard key={label} label={label} value={value ?? "—"} />)}
    </SummaryGrid>
    <section className={panel}>
      <SectionHeader title="New Collection" description="Offline synthetic questions use a finite, versioned template policy. Add topic categories or seed questions for larger collections." />
      <div className="grid gap-4 md:grid-cols-2 xl:grid-cols-3">
        <Field label="Topic / industry"><input className={fieldClassName} value={config.topic} onChange={e => update("topic", e.target.value)} /></Field>
        <Field label="Query count"><input type="number" min={1} max={10000} className={fieldClassName} value={config.query_count} onChange={e => update("query_count", Number(e.target.value))} /></Field>
        <Field label="Language"><select className={fieldClassName} value={config.language} onChange={e => update("language", e.target.value as "en" | "es")}><option value="en">English</option><option value="es">Español</option></select></Field>
        <Field label="Search provider"><select className={fieldClassName} value={config.provider} onChange={e => update("provider", e.target.value)}>{(overview?.providers ?? [{id: "exa", configured: false}, {id: "brave", configured: false}, {id: "google", configured: false}]).map(provider => <option key={provider.id} value={provider.id}>{provider.id}{provider.configured ? "" : " (not configured)"}</option>)}</select></Field>
        <Field label="Top-K results"><input type="number" min={1} max={10} className={fieldClassName} value={config.top_k} onChange={e => update("top_k", Number(e.target.value))} /></Field>
        <Field label="Maximum search calls"><input type="number" min={1} max={10000} className={fieldClassName} value={config.max_search_calls} onChange={e => update("max_search_calls", Number(e.target.value))} /></Field>
        <Field label="Minimum request spacing (seconds)"><input type="number" min={1} max={60} className={fieldClassName} value={config.delay_seconds} onChange={e => update("delay_seconds", Number(e.target.value))} /></Field>
        <Field label="Categories (one per line)"><textarea className={`${fieldClassName} h-24 py-2`} value={config.categories.join("\n")} onChange={e => update("categories", e.target.value.split("\n"))} /></Field>
        <Field label="Seed questions (one per line)"><textarea className={`${fieldClassName} h-24 py-2`} value={config.seed_questions.join("\n")} onChange={e => update("seed_questions", e.target.value.split("\n"))} /></Field>
        <Field label="Allowed domains (one per line; empty allows public HTTPS)"><textarea className={`${fieldClassName} h-24 py-2`} value={config.allowed_domains.join("\n")} onChange={e => update("allowed_domains", e.target.value.split("\n"))} /></Field>
        <Field label="Blocked domains (one per line)"><textarea className={`${fieldClassName} h-24 py-2`} value={config.blocked_domains.join("\n")} onChange={e => update("blocked_domains", e.target.value.split("\n"))} /></Field>
      </div>
      <fieldset className="flex flex-wrap gap-4 text-sm text-zinc-300"><legend className="mb-2">User intent</legend>{initial.intents.map(intent => <label key={intent} className="flex items-center gap-2"><input type="checkbox" checked={config.intents.includes(intent)} onChange={e => update("intents", e.target.checked ? [...config.intents, intent] : config.intents.filter(item => item !== intent))} />{intent.replaceAll("_", " ")}</label>)}</fieldset>
      <label className="flex items-start gap-2 text-sm text-zinc-400"><input type="checkbox" checked={config.source_terms_reviewed} onChange={e => update("source_terms_reviewed", e.target.checked)} />I have reviewed provider and source reuse terms, and configured domain restrictions as needed.</label>
      <Button disabled={busy || !config.topic.trim()} onClick={() => void perform(async () => {
        const cleaned = {...config, categories: config.categories.filter(v => v.trim()), seed_questions: config.seed_questions.filter(v => v.trim()), allowed_domains: config.allowed_domains.filter(v => v.trim()), blocked_domains: config.blocked_domains.filter(v => v.trim())};
        setConfig(cleaned); setPreview(await trainingData.preview(cleaned));
      })}>Preview API usage</Button>
      {preview && <div className="space-y-3 rounded-lg border border-zinc-700 p-4 text-sm text-zinc-300">
        <p>{preview.questions} questions · up to {preview.search_calls_upper_bound} search calls · up to {preview.webpages_upper_bound} source pages · {preview.generation_api_calls} generation API calls.</p>
        <p>{preview.cost_note}</p><p>{preview.provider.language_policy}</p>
        <details><summary className="cursor-pointer">Preview questions</summary><ul className="mt-2 list-disc space-y-1 pl-5">{preview.examples.map(row => <li key={row.text}>{row.text}</li>)}</ul></details>
        {!preview.enabled && <p>Live collection is disabled by the server. Preview and existing dataset exports remain available.</p>}
        <Button disabled={busy || !preview.enabled || !preview.provider.configured || !config.source_terms_reviewed} onClick={() => void perform(async () => {const job = await trainingData.create(config); chooseJob(job.id); setPreview(null);})}>Start collection</Button>
      </div>}
    </section>
    <section className={panel}>
      <SectionHeader title="Collection Jobs" description="Pause takes effect after the current operation. Safe retry resumes checkpoints and never replays a dispatched search. Identical configurations reuse the existing collection." />
      {!jobs.items.length ? <EmptyState>No collections yet. Preview a collection to get started.</EmptyState> : jobs.items.map(job => <div key={job.id} className="flex flex-wrap items-center justify-between gap-3 border-b border-zinc-800 pb-4">
        <div className="min-w-0 text-sm"><button className="font-medium text-blue-300 underline" onClick={() => chooseJob(job.id)}>{job.config.topic}</button><p className="mt-1 text-zinc-400">{job.status} · {job.calls_used}/{job.config.query_count} searches dispatched · {job.processed_records}/{job.search_results} records processed</p><p className="break-all text-xs text-zinc-500">{job.id}</p>{job.error && <p className="mt-1 max-w-2xl text-amber-300">{job.error}</p>}</div>
        <div className="flex gap-2"><Button variant="outline" onClick={() => chooseJob(job.id)}>Explore</Button>{["running", "queued"].includes(job.status) ? <Button disabled={busy} variant="outline" onClick={() => void perform(() => trainingData.action(job.id, "pause"))}>Pause</Button> : ["paused", "failed"].includes(job.status) && <Button disabled={busy || !overview?.enabled} variant="outline" onClick={() => void perform(() => trainingData.action(job.id, "resume"))}>Resume / safe retry</Button>}</div>
      </div>)}
      <Pager offset={jobOffset} total={jobs.total} size={10} change={setJobOffset} />
    </section>
    <section className={panel}>
      <SectionHeader title="Dataset Explorer" description={selected ? `Collection ${selected}` : "Choose a collection above to inspect questions, source evidence and labels."} />
      {selected && <>
        <div className="flex flex-wrap gap-3">
          <select aria-label="Explorer view" className={`${fieldClassName} max-w-48`} value={view} onChange={e => {setView(e.target.value as typeof view); setOffset(0);}}><option value="records">Webpage records</option><option value="questions">Questions / errors</option></select>
          <input aria-label="Search dataset" placeholder="Search queries or webpage URLs" className={`${fieldClassName} max-w-md`} value={q} onChange={e => {setQ(e.target.value); setOffset(0);}} />
          {view === "questions" && <select aria-label="Question status" className={`${fieldClassName} max-w-48`} value={status} onChange={e => {setStatus(e.target.value); setOffset(0);}}>{["", "pending", "requesting", "collected", "failed", "uncertain"].map(value => <option key={value} value={value}>{value || "All statuses"}</option>)}</select>}
        </div>
        {view === "records" ? records.items.map(row => <div key={row.id} className="space-y-1 border-b border-zinc-800 pb-3 text-sm"><button className="text-left text-blue-300 underline" onClick={() => void perform(async () => setDetail(await trainingData.record(row.id)))}>{row.query}</button><p className="break-all text-zinc-400">#{row.rank} · {row.provider} · {row.url}</p><p className="text-xs text-zinc-500">Observed search order · label unreviewed</p></div>) : questions.items.map(row => <div key={row.id} className="border-b border-zinc-800 pb-3 text-sm text-zinc-300"><p>{row.text}</p><p className="text-zinc-500">{row.status}</p>{row.error && <p className="text-amber-300">{row.error}</p>}<details><summary>Generation provenance</summary><pre className="overflow-auto text-xs">{JSON.stringify(row.generation, null, 2)}</pre></details></div>)}
        {(view === "records" ? records.total : questions.total) === 0 && <EmptyState>No matching {view}.</EmptyState>}
        <Pager offset={offset} total={view === "records" ? records.total : questions.total} size={25} change={setOffset} />
        {detail && <details open className="rounded-lg bg-black p-4"><summary className="cursor-pointer text-sm">Original evidence, GEO features, labels and provenance</summary><pre className="mt-3 max-h-[36rem] overflow-auto whitespace-pre-wrap break-all text-xs text-zinc-400">{JSON.stringify(detail, null, 2)}</pre></details>}
      </>}
    </section>
    <section className={panel}>
      <SectionHeader title="Dataset Export" description="Immutable versions include unavailable-page records and quality counts. JSONL and CSV preserve nested evidence; use the manifest for schema and provenance. Model training is not implemented." />
      {selected && <Button variant="outline" disabled={busy} onClick={() => void perform(() => trainingData.seal(selected))}>Seal current paused / finished collection</Button>}
      {versions.items.length && selected ? <>
        <Field label="Dataset version"><select className={fieldClassName} value={version?.id ?? ""} onChange={e => setVersionId(e.target.value)}>{versions.items.map(row => <option key={row.id} value={row.id}>{row.created_at} · {row.manifest.record_count} records · {row.id}</option>)}</select></Field>
        {version && <><div className="flex flex-wrap gap-4">{(["jsonl", "csv", "manifest"] as const).map(format => <a key={format} className="text-sm text-blue-300 underline" href={trainingData.exportUrl(version.id, format)}>Export {format.toUpperCase()}</a>)}</div><details><summary className="cursor-pointer text-sm text-zinc-300">Schema and quality summary</summary><pre className="mt-3 max-h-80 overflow-auto text-xs text-zinc-400">{JSON.stringify(version.manifest, null, 2)}</pre></details></>}
        <Pager offset={versionOffset} total={versions.total} size={25} change={setVersionOffset} />
      </> : <EmptyState>Finish or pause a collection to create its first version.</EmptyState>}
    </section>
  </Page>;
}
