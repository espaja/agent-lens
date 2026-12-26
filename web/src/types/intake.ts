export type IntakeVerdict =
  | "APPLY"
  | "PARTIAL"
  | "KEEP_CURRENT"
  | "SKIP_DEFER"
  | "SKIP_REJECT";

export type IntakeAbsorptionLevel =
  | "L1_RULE_OR_GATE"
  | "L2_PATTERN_PORT"
  | "L3_DEPENDENCY_ADOPT"
  | "NONE";

export type IntakeEvidenceConfidence =
  | "VERIFIED_BY_CODE"
  | "CLAIMED_ONLY"
  | "CONCEPTUAL";

export type IntakeStatus =
  | "NEEDS_PASTE"
  | "PENDING_HANDOFF"
  | "ADOPTED"
  | "ARCHIVED_COVERED"
  | "DEFERRED"
  | "ARCHIVED_REJECTED";

export type IntakeFetchDepth =
  | "readme_only"
  | "tree_and_core_files"
  | "full_article"
  | "insufficient";

export interface IntakePainEntry {
  id: string;
  summary: string;
}

export interface IntakeTargetProfile {
  project_id: string;
  repo_root_path: string;
  source_file: string;
  positioning: string;
  stack_constraints: string[];
  architecture_redlines: string[];
  non_goals: string[];
  current_baseline: string[];
  pain_ledger: IntakePainEntry[];
  profile_hash: string;
  canonical_yaml: string;
}

export interface IntakeAdversarialCritique {
  value_proof: string;
  cost_and_conflict: string;
  blind_spots: string | null;
}

export interface IntakeHandoffContract {
  absorbed_scope: string;
  excluded_scope: string;
  acceptance_invariants: string[];
  agent_prompt: string;
}

export interface IntakeVerdictPayload {
  verdict: IntakeVerdict;
  absorption_level: IntakeAbsorptionLevel;
  matched_pain_ids: string[];
  evidence_confidence: IntakeEvidenceConfidence;
  extracted_essence: string;
  adversarial_critique: IntakeAdversarialCritique;
  prior_comparison: string | null;
  revisit_trigger: string | null;
  archive_tldr: string;
  handoff_contract: IntakeHandoffContract | null;
}

export interface IntakeEvaluationItem {
  evaluation_id: string;
  source_fingerprint: string;
  project_id: string;
  profile_hash: string;
  normalized_focus_hint: string;
  input_url: string;
  canonical_url: string;
  source_type: "repo" | "article";
  fetch_depth: IntakeFetchDepth;
  evidence_origin?: "fetched" | "pasted";
  license_spdx: string;
  clean_room_only: boolean;
  focus_hint: string | null;
  extracted_snapshot: string;
  verdict: IntakeVerdict | null;
  absorption_level: IntakeAbsorptionLevel | null;
  matched_pain_ids: string[];
  evidence_confidence: IntakeEvidenceConfidence | null;
  extracted_essence: string;
  archive_tldr: string;
  revisit_trigger: string | null;
  verdict_payload: IntakeVerdictPayload | null;
  handoff_contract: IntakeHandoffContract | null;
  status: IntakeStatus;
  model_used: string;
  created_at: string;
  updated_at: string;
}

export interface IntakeWakeupItem {
  evaluation: IntakeEvaluationItem;
  matched_pains: IntakePainEntry[];
  matched_terms: string[];
  has_new_pain_match: boolean;
  score: number;
}

export interface IntakeProjectItem {
  project_id: string;
  repo_root_path: string;
  last_profile_hash: string;
  changed_pain_ids: string[];
  updated_at: string;
  profile: IntakeTargetProfile | null;
  profile_error: string | null;
  profile_changed: boolean;
  wakeups: IntakeWakeupItem[];
}

export interface IntakeDiscoveredWorkspace {
  workspaceName: string;
  repoRootPath: string;
  hasProfile: boolean;
  sourceFile: string | null;
  projectId: string | null;
  positioning: string | null;
  profileHash: string | null;
  painCount: number;
  profileError: string | null;
}

export interface IntakeInferenceCapabilities {
  defaultProvider: "codex" | "openai" | "none";
  codexAvailable: boolean;
  codexModel: string | null;
  openaiConfigured: boolean;
  openaiBaseUrl: string;
  openaiModel: string;
}

export interface IntakeProjectsResponse {
  ok: boolean;
  projects: IntakeProjectItem[];
  discovered: IntakeDiscoveredWorkspace[];
  wakeups: IntakeWakeupItem[];
  capabilities: IntakeInferenceCapabilities;
  bookmarkletHref: string;
}

export interface IntakeEvaluationsResponse {
  ok: boolean;
  evaluations: IntakeEvaluationItem[];
  counts: Record<IntakeStatus, number>;
  wakeups: IntakeWakeupItem[];
}

export interface IntakeEvaluateRequest {
  target_project_id?: string;
  repo_root_path?: string;
  url?: string;
  raw_text?: string;
  focus_hint?: string;
  provider?: "codex" | "openai";
  model?: string;
  force_refresh?: boolean;
  dry_run?: boolean;
  paste_recovery?: boolean;
  evaluation_id?: string;
}

export interface IntakeEvaluateResponse {
  ok: boolean;
  cached: boolean;
  dryRun?: boolean;
  qualityGateTriggered: boolean;
  qualityGateReason?: string;
  message?: string;
  llmCalls: number;
  profile?: IntakeTargetProfile;
  evaluation?: IntakeEvaluationItem;
  prompt?: string | null;
  sourceMeta?: {
    canonical_url: string;
    source_type: string;
    fetch_depth: string;
    license_spdx: string;
    clean_room_only: boolean;
    focus_hint: string | null;
    source_fingerprint: string;
    sampled_files: string[];
    sanitized_chars: number;
  };
  wakeups: IntakeWakeupItem[];
}

export interface IntakeStatusResponse {
  ok: boolean;
  evaluation: IntakeEvaluationItem;
  painClosureHints: IntakePainEntry[];
}
