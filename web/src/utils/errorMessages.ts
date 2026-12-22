import { ApiError } from "../api/client";

const NETWORK_ERROR_MSG = "Unable to reach the local Agent Lens server. Make sure it is running and retry.";
const REMOTE_NETWORK_MSG = "Unable to reach remote repository. Check your network connection and try again.";

const MACHINE_CODE_MAP: Record<string, string> = {
  csrf_origin_forbidden: "Local security check failed. Refresh the page and try again.",
  request_body_too_large: "Payload exceeds the size limit. Shorten the input and retry.",
  invalid_json_body: "Invalid request payload. Check your input and retry.",
  secret_path_blocked: "This file is protected by safety rules and cannot be accessed.",
  path_outside_allowlist: "This file is outside allowed paths and cannot be accessed.",
  permission_denied: "Permission denied for this file or configuration.",
  file_not_found: "Target file or configuration no longer exists. Refresh and retry.",
  binary_file_not_supported: "Binary file preview is not supported.",
  invalid_card_id: "Invalid ticket ID format. Refresh the tray and retry.",
  invalid_card_schema: "Ticket schema is incomplete and cannot be approved. Re-generate or inspect source.",
  empty_inbox_text: "Enter a task or improvement idea first.",
  inbox_text_too_long: "Input is too long (max 2,000 characters). Trim it and retry.",
  invalid_job_kind: "Unsupported job type. Refresh the page and retry.",
  no_approved_cards: "Execution queue is empty. Approve at least one card first.",
  card_not_found: "Ticket no longer exists or already changed state. Refresh and retry.",
  review_not_found: "Review ticket no longer exists or was already processed. Refresh and retry.",
  job_already_running: "Another bounty job is already running. Wait for it to finish first.",
  lock_busy: "Another local job is operating on this repository. Try again shortly.",
  wrong_base_branch: "Target repo is not on its configured base branch. Switch branches before merging.",
  dirty_target_repo: "Target repo has uncommitted local edits. Commit or stash them before merging.",
  merge_conflict: "Merge conflict detected. Merge was aborted automatically to keep base branch clean.",
  invalid_bounty_mode: "Invalid bounty mode. Choose Deliver or Explore.",
  empty_bounty_prompt: "Enter a task or exploration goal first.",
  bounty_prompt_too_long: "Bounty description is too long (max 4,000 characters).",
  target_not_found: "Target repository configuration not found. Check settings and retry.",
};

const TECHNICAL_RE = /\b(?:Traceback|HTTP Error|HTTP\s+\d{3}|URLError|OSError|JSONDecodeError|PermissionError|ConnectionRefusedError|timed out|Name or service not known|Failed to fetch)\b|\[Errno\s+\d+\]|\b(?:Type|Syntax|Value|Key|Runtime)Error:/i;
const REMOTE_NET_RE = /\b(?:rate limit|timed out|URLError|Name or service not known|Temporary failure in name resolution|SSLError|RemoteDisconnected|ConnectionResetError)\b/i;
const HAS_CJK_RE = /[\u4e00-\u9fff]/;

export function isAbortError(err: unknown): boolean {
  return Boolean(err && typeof err === "object" && (err as { name?: unknown }).name === "AbortError");
}

export function sanitizeServerMessage(raw: string | undefined | null, fallback: string): string {
  const trimmed = typeof raw === "string" ? raw.trim() : "";
  if (!trimmed || trimmed.includes("\n") || TECHNICAL_RE.test(trimmed) || HAS_CJK_RE.test(trimmed)) return fallback;
  const redacted = trimmed.replace(/\/(?:Users|home)\/[^/\s]+\//g, "~/");
  return redacted.length > 220 ? `${redacted.slice(0, 219)}...` : redacted;
}

export function normalizeManageError(err: unknown, fallback: string): string {
  if (isAbortError(err)) return fallback;
  if (err instanceof TypeError) return NETWORK_ERROR_MSG;
  if (err instanceof Error && !(err instanceof ApiError)) {
    return /Failed to fetch|Load failed|NetworkError|fetch failed|Network request failed/i.test(err.message)
      ? NETWORK_ERROR_MSG
      : fallback;
  }
  if (err instanceof ApiError) {
    if (err.code && err.code in MACHINE_CODE_MAP) return MACHINE_CODE_MAP[err.code];
    if (err.serverMessage && REMOTE_NET_RE.test(err.serverMessage)) return REMOTE_NETWORK_MSG;
    const sanitized = sanitizeServerMessage(err.serverMessage, "");
    if (err.status === 403) return sanitized || "Local security check failed. Refresh the page and try again.";
    if (err.status === 404) return sanitized || "Target file or configuration no longer exists. Refresh and retry.";
    if (err.status === 408 || err.status === 504) return "Request timed out. Check your connection and try again.";
    if (err.status === 413) return "Payload exceeds the size limit. Shorten the input and retry.";
    if (err.status === 429) return "Too many requests to remote host. Try again shortly.";
    if (err.status === 400 || err.status === 422) return sanitized || fallback;
    if (err.status >= 500) return "Local server failed to process the request. Try again shortly.";
    return sanitized || fallback;
  }
  return fallback;
}
