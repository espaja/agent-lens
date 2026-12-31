import type { ReviewTurn } from "./sessionReviewData";

export type State = "direct" | "quoted" | "recorded" | "changed" | "partial" | "unmatched" | "unknown";
export type Check = {
  turn: number;
  revision: string;
  replyRevision?: string;
  states: State[];
  differences?: Record<number, [number, number]>;
  promptTail?: string;
  unindexed?: string;
};
export type Point = {
  at: number;
  before?: number | null;
  after?: number | null;
  next?: number | null;
  history?: boolean;
  replies?: number;
  results?: number;
  encrypted?: boolean;
  storedReplies?: number;
  replyRefs?: Record<string, number[]>;
  repliesIncomplete?: boolean;
};
export type Report = {
  id: string;
  app: string;
  turn: number;
  start: number;
  events: Point[];
  checks: Check[];
  partial: boolean;
};
export type CheckedRequest = Check & { row: ReviewTurn; verified: number };

export async function verifyVisibleText(text: string, expected: string | undefined) {
  const bytes = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text));
  const signature = Array.from(new Uint8Array(bytes), (n) => n.toString(16).padStart(2, "0")).join("");
  if (signature !== expected) throw Error("Original changed");
}

export function present(state: State) {
  return state === "direct" || state === "quoted";
}

export function evidence(state: State, zh: boolean) {
  const labels = {
    direct: ["新上下文中有提问原文", "Verbatim in the replacement history"],
    quoted: ["压缩摘要中有提问原文", "Quoted in the checkpoint summary"],
    recorded: ["本地有完整记录，无法确认是否传给模型", "Stored locally, delivery to the model unverified"],
    changed: ["同一条消息的文本有变化", "The same message ID has different text"],
    partial: ["只找到不完整的保留记录", "Only a partial record was found"],
    unmatched: ["可见记录里没有匹配到原文", "No exact match in the visible record"],
    unknown: ["缺少可核对的记录", "No comparable record"],
  };
  return labels[state][zh ? 0 : 1];
}
