import apiClient from "./client";
import { API_BASE_URL } from "./config";

export type CollectionConfig = {
  topic: string; query_count: number; language: "en" | "es"; categories: string[];
  intents: string[]; seed_questions: string[]; provider: string; top_k: number;
  max_search_calls: number; delay_seconds: number; allowed_domains: string[];
  blocked_domains: string[]; source_terms_reviewed: boolean;
  seed_ids: string[]; seed_sampling_seed: number; seed_stratify_by: string; seed_terms_reviewed: boolean;
};
export type ProviderOption = { id: string; configured: boolean; top_k_limit: number; language_policy: string };
export type Overview = { questions: number; search_results: number; unique_webpages: number; processed_records: number;
  dataset_versions: number; failed_jobs: number; pending_jobs: number; providers: ProviderOption[]; enabled: boolean;
  answer_generation_enabled?: boolean; answer_engine?: string; answer_model?: string };
export type Preview = { questions: number; examples: {text: string}[]; search_calls_upper_bound: number;
  webpages_upper_bound: number; generation_api_calls: number; estimated_cost_usd: number | null;
  cost_note: string; provider: ProviderOption; enabled: boolean };
export type Job = { id: string; status: string; config: CollectionConfig; calls_used: number; error: string | null;
  question_counts: Record<string, number>; processed_records: number; search_results: number };
export type RecordSummary = { id: number; query: string; url: string; rank: number; provider: string };
export type Question = { id: number; text: string; status: string; error: string | null; generation: Record<string, unknown> };
export type Version = { id: string; created_at: string; manifest: { record_count: number; quality: Record<string, unknown>; schema: Record<string, unknown> } };
export type Paginated<T> = { items: T[]; total: number };
const root = "/api/v1/training-data";
let csrfToken = "";
let sessionRequest: Promise<void> | null = null;
async function ensureSession(force = false) {
  if (force) csrfToken = "";
  if (csrfToken) return;
  if (!sessionRequest) sessionRequest = apiClient.get<{csrf_token: string}>(`${root}/session`, {withCredentials: true})
    .then(response => { csrfToken = response.data.csrf_token; })
    .finally(() => { sessionRequest = null; });
  await sessionRequest;
}
async function call<T>(method: "get" | "post", url: string, data?: unknown, config?: object) {
  await ensureSession();
  const headers = method === "post" ? {"X-CSRF-Token": csrfToken} : undefined;
  try {
    return method === "get"
      ? await apiClient.get<T>(url, {...config, withCredentials: true})
      : await apiClient.post<T>(url, data, {...config, headers, withCredentials: true});
  } catch (error) {
    if ((error as {response?: {status?: number}}).response?.status !== 401) throw error;
    await ensureSession(true);
    const retryHeaders = method === "post" ? {"X-CSRF-Token": csrfToken} : undefined;
    return method === "get"
      ? apiClient.get<T>(url, {...config, withCredentials: true})
      : apiClient.post<T>(url, data, {...config, headers: retryHeaders, withCredentials: true});
  }
}
export const trainingData = {
  overview: async () => (await call<Overview>("get", `${root}/overview`)).data,
  preview: async (config: CollectionConfig) => (await call<Preview>("post", `${root}/preview`, config)).data,
  create: async (config: CollectionConfig) => (await call<Job>("post", `${root}/jobs`, config)).data,
  jobs: async (offset = 0) => (await call<Paginated<Job>>("get", `${root}/jobs`, undefined, {params: {offset, limit: 10}})).data,
  action: async (id: string, action: "pause" | "resume") => (await call<Job>("post", `${root}/jobs/${id}/${action}`)).data,
  records: async (id: string, q: string, offset: number) => (await call<Paginated<RecordSummary>>("get", `${root}/records`, undefined, {params: {job_id: id, q, offset, limit: 25}})).data,
  questions: async (id: string, q: string, status: string, offset: number) => (await call<Paginated<Question>>("get", `${root}/questions`, undefined, {params: {job_id: id, q, status: status || undefined, offset, limit: 25}})).data,
  record: async (id: number) => (await call<Record<string, unknown>>("get", `${root}/records/${id}`)).data,
  versions: async (id: string, offset = 0) => (await call<Paginated<Version>>("get", `${root}/versions`, undefined, {params: {job_id: id, offset, limit: 25}})).data,
  seal: async (id: string) => (await call("post", `${root}/jobs/${id}/versions/seal`)).data,
  seedSample: (count = 20, seed = 1729, stratify_by = "category") => call<{items: Array<Record<string, unknown>>}>("get", `${root}/seeds/geo-bench/sample`, undefined, {params: {count, seed, stratify_by}}).then(r => r.data),
  generateAnswers: (id: string, seed = 1729) => call("post", `${root}/jobs/${id}/answers/generate`, {seed}).then(r => r.data),
  answers: (id: string) => call<Paginated<Record<string, unknown>>>("get", `${root}/jobs/${id}/answers`).then(r => r.data),
  reviewQueue: (id: string) => call<{items: Array<Record<string, unknown>>; quality: Record<string, unknown>}>("get", `${root}/jobs/${id}/review-queue`).then(r => r.data),
  submitReview: (id: string, label: string, note: string) => call("post", `${root}/candidate-labels/${id}/reviews`, {label, note}).then(r => r.data),
  exportUrl: (id: string, format: "jsonl" | "research-jsonl" | "csv" | "manifest") => `${API_BASE_URL}${root}/versions/${encodeURIComponent(id)}/export?format=${format}`,
};
