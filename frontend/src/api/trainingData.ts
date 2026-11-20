import apiClient from "./client";
import { API_BASE_URL } from "./config";

export type CollectionConfig = {
  topic: string; query_count: number; language: "en" | "es"; categories: string[];
  intents: string[]; seed_questions: string[]; provider: string; top_k: number;
  max_search_calls: number; delay_seconds: number; allowed_domains: string[];
  blocked_domains: string[]; source_terms_reviewed: boolean;
};
export type ProviderOption = { id: string; configured: boolean; top_k_limit: number; language_policy: string };
export type Overview = { questions: number; search_results: number; unique_webpages: number; processed_records: number;
  dataset_versions: number; failed_jobs: number; pending_jobs: number; providers: ProviderOption[]; enabled: boolean };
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
export const trainingData = {
  overview: () => apiClient.get<Overview>(`${root}/overview`).then(r => r.data),
  preview: (config: CollectionConfig) => apiClient.post<Preview>(`${root}/preview`, config).then(r => r.data),
  create: (config: CollectionConfig) => apiClient.post<Job>(`${root}/jobs`, config).then(r => r.data),
  jobs: (offset = 0) => apiClient.get<Paginated<Job>>(`${root}/jobs`, {params: {offset, limit: 10}}).then(r => r.data),
  action: (id: string, action: "pause" | "resume") => apiClient.post<Job>(`${root}/jobs/${id}/${action}`).then(r => r.data),
  records: (id: string, q: string, offset: number) => apiClient.get<Paginated<RecordSummary>>(`${root}/records`, {params: {job_id: id, q, offset, limit: 25}}).then(r => r.data),
  questions: (id: string, q: string, status: string, offset: number) => apiClient.get<Paginated<Question>>(`${root}/questions`, {params: {job_id: id, q, status: status || undefined, offset, limit: 25}}).then(r => r.data),
  record: (id: number) => apiClient.get<Record<string, unknown>>(`${root}/records/${id}`).then(r => r.data),
  versions: (id: string, offset = 0) => apiClient.get<Paginated<Version>>(`${root}/versions`, {params: {job_id: id, offset, limit: 25}}).then(r => r.data),
  seal: (id: string) => apiClient.post(`${root}/jobs/${id}/versions/seal`).then(r => r.data),
  exportUrl: (id: string, format: "jsonl" | "csv" | "manifest") => `${API_BASE_URL}${root}/versions/${encodeURIComponent(id)}/export?format=${format}`,
};
