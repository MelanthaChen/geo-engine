// @vitest-environment jsdom
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";
import { TrainingDataCollection } from "./TrainingDataCollection";
import { Sidebar } from "@/components/Sidebar";
import { trainingData } from "@/api/trainingData";

vi.mock("@/api/trainingData", () => ({trainingData: {
  overview: vi.fn(), preview: vi.fn(), create: vi.fn(), jobs: vi.fn(), action: vi.fn(),
  records: vi.fn(), questions: vi.fn(), record: vi.fn(), versions: vi.fn(), seal: vi.fn(),
  seedSample: vi.fn(), generateAnswers: vi.fn(), answers: vi.fn(), reviewQueue: vi.fn(), submitReview: vi.fn(),
  exportUrl: (id: string, format: string) => `/export/${id}?format=${format}`,
}}));
vi.mock("@/contexts/PropertyContext", () => ({useProperty: () => ({activeProperty: {brand_name: "Test"}})}));
vi.mock("@/components/PropertySelector", () => ({PropertySelector: () => <span>Property</span>}));
const overview = {questions: 3, search_results: 3, unique_webpages: 1, processed_records: 3,
  dataset_versions: 1, failed_jobs: 0, pending_jobs: 0, enabled: true,
  providers: [{id: "exa", configured: true, top_k_limit: 10, language_policy: "query text"}]};
const config = {topic: "Solar", query_count: 3, language: "en" as const, categories: [], intents: ["informational"], seed_questions: [], seed_ids: [], seed_sampling_seed: 2027, seed_stratify_by: "category", seed_terms_reviewed: false, provider: "exa", top_k: 5, max_search_calls: 3, delay_seconds: 2, allowed_domains: [], blocked_domains: [], source_terms_reviewed: true};
const job = {id: "job-1", status: "completed", config, calls_used: 3, error: null, question_counts: {collected: 3}, processed_records: 3, search_results: 3};

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(trainingData.overview).mockResolvedValue(overview);
  vi.mocked(trainingData.jobs).mockResolvedValue({items: [job], total: 1});
  vi.mocked(trainingData.records).mockResolvedValue({items: [{id: 1, query: "How do solar panels work?", url: "https://example.org", rank: 2, provider: "fixture"}], total: 30});
  vi.mocked(trainingData.questions).mockResolvedValue({items: [{id: 1, text: "Failed question", status: "uncertain", error: "Not replayed", generation: {source: "template"}}], total: 1});
  vi.mocked(trainingData.versions).mockResolvedValue({items: [{id: "version-1", created_at: "2026-11-20", manifest: {record_count: 3, quality: {unreviewed_labels: 3}, schema: {schema_version: "geo-observations-v1"}}}], total: 1});
  vi.mocked(trainingData.answers).mockResolvedValue({items: [], total: 0});
  vi.mocked(trainingData.reviewQueue).mockResolvedValue({items: [], quality: {review_queue_count: 0}});
  vi.mocked(trainingData.seedSample).mockResolvedValue({items: []});
  vi.mocked(trainingData.preview).mockResolvedValue({questions: 20, examples: [{text: "What is solar?"}], search_calls_upper_bound: 20, webpages_upper_bound: 100, generation_api_calls: 0, estimated_cost_usd: null, cost_note: "Review plan pricing", provider: overview.providers[0], enabled: true});
  vi.mocked(trainingData.create).mockResolvedValue(job);
  vi.mocked(trainingData.action).mockResolvedValue(job);
  vi.mocked(trainingData.record).mockResolvedValue({analysis: {label: {status: "unreviewed"}}, snapshot: {raw_html: "<h1>Evidence</h1>"}});
});
afterEach(cleanup);

describe("GEO Training Data", () => {
  it("reuses the teacher workflow sidebar entry", () => {
    render(<MemoryRouter><Sidebar /></MemoryRouter>);
    expect(screen.getByRole("link", {name: "GEO Training Data"}).getAttribute("href")).toBe("/teacher-pipeline");
    expect(screen.queryByRole("link", {name: "Teacher Pipeline"})).toBeNull();
  });
  it("previews cost before starting and invalidates preview after edits", async () => {
    const user = userEvent.setup(); render(<TrainingDataCollection />);
    await user.type(screen.getByLabelText("Topic / industry"), "Solar");
    await user.click(screen.getByLabelText(/I have reviewed/));
    await user.click(screen.getByRole("button", {name: "Preview API usage"}));
    await screen.findByText("Review plan pricing");
    expect(trainingData.create).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", {name: "Start collection"}));
    await waitFor(() => expect(trainingData.create).toHaveBeenCalledTimes(1));
    await user.click(screen.getByRole("button", {name: "Preview API usage"}));
    await screen.findByRole("button", {name: "Start collection"});
    await user.type(screen.getByLabelText("Topic / industry"), " panels");
    expect(screen.queryByRole("button", {name: "Start collection"})).toBeNull();
  });
  it("keeps collection disabled when the backend gate is closed", async () => {
    vi.mocked(trainingData.preview).mockResolvedValue({...await trainingData.preview(config), enabled: false});
    const user = userEvent.setup(); render(<TrainingDataCollection />);
    await user.type(screen.getByLabelText("Topic / industry"), "Solar");
    await user.click(screen.getByRole("button", {name: "Preview API usage"}));
    const start = await screen.findByRole("button", {name: "Start collection"});
    expect((start as HTMLButtonElement).disabled).toBe(true);
  });
  it("explores evidence, paginates, filters failures and exposes version exports", async () => {
    const user = userEvent.setup(); render(<TrainingDataCollection />);
    await user.click(await screen.findByRole("button", {name: "Explore"}));
    await user.click(await screen.findByRole("button", {name: "How do solar panels work?"}));
    await screen.findByText(/Original evidence, GEO features/);
    expect(trainingData.record).toHaveBeenCalledWith(1);
    const explorer = screen.getByText("Dataset Explorer").closest("section")!;
    await user.click(within(explorer).getByRole("button", {name: "Next"}));
    await waitFor(() => expect(trainingData.records).toHaveBeenCalledWith("job-1", "", 25));
    await user.selectOptions(screen.getByLabelText("Explorer view"), "questions");
    await user.selectOptions(screen.getByLabelText("Question status"), "uncertain");
    await waitFor(() => expect(trainingData.questions).toHaveBeenCalledWith("job-1", "", "uncertain", 0));
    expect(screen.getByText("Not replayed")).toBeTruthy();
    expect(screen.getByRole("link", {name: "Export JSONL"}).getAttribute("href")).toBe("/export/version-1?format=jsonl");
  });
  it("shows errors and invokes safe retry without creating a duplicate job", async () => {
    vi.mocked(trainingData.jobs).mockResolvedValue({items: [{...job, status: "failed", error: "Search timeout; not replayed"}], total: 1});
    const user = userEvent.setup(); render(<TrainingDataCollection />);
    await screen.findByText("Search timeout; not replayed");
    await user.click(screen.getByRole("button", {name: "Resume / safe retry"}));
    expect(trainingData.action).toHaveBeenCalledWith("job-1", "resume");
    expect(trainingData.create).not.toHaveBeenCalled();
  });
});
