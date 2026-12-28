import type { AttentionItem, Intervention } from "../types/attention";

/** Apply the deadline even if a server response arrives late. */
export function requestStatus(request: Intervention, now = Date.now()) {
  if (now < request.expiresAt * 1000) return request.status;
  return request.kind === "question" ? "gone" : "unverified";
}

export function needsVerification(request?: Intervention): request is Intervention & { status: "unverified" } {
  return request?.status === "unverified" && request.kind !== "question";
}

/** A session may have a failure plus several independent open requests. */
export interface QueueEntry {
  key: string;
  item: AttentionItem;
  request?: Intervention;
  sameTurn: boolean;
  level: "waiting" | "warning" | "review" | "other";
  risk: boolean;
  unverified: boolean;
}

function isWaiting(request: Intervention) {
  return request.kind !== "question" && !request.turnUnavailable && request.status === "waiting";
}

export function queueEntries(items: AttentionItem[], stale: boolean): QueueEntry[] {
  const entries: QueueEntry[] = [];
  const seen = new Set<string>();
  const firstInTurn = new Map<string, QueueEntry>();
  function append(item: AttentionItem, request?: Intervention) {
    if (request && seen.has(request.id)) return;
    if (request) seen.add(request.id);
    const key = request ? "request:" + request.id
      : item.compositeKey + (item.unverifiedPrompt ? "|" + item.observationId : "");
    // A secondary request does not own the primary event's command or failures.
    const primary = request === item.intervention;
    const command = primary && item.commandRisk;
    const risk = !!command && (["danger", "unknown", "write"].includes(command.highestRisk)
      || command.parseStatus !== "complete" || command.truncated);
    const unverified = !!(request ? request.turnUnavailable || needsVerification(request)
      || (stale && request.kind !== "question") : item.unverifiedPrompt);
    // A hook alone can say needs_input during the settling interval. Only a
    // verified intervention can earn the primary action or the waiting count.
    const provisional = !request && !unverified && item.kind === "live_observation" && item.attention === "needs_input";
    let level: QueueEntry["level"] = "other";
    if (request && !stale && isWaiting(request)) level = "waiting";
    else if (!provisional && (request || unverified || item.attention !== "none")) {
      level = risk || (primary && (item.kind === "goal_alert" || item.attention === "loop_risk")) ? "warning" : "review";
    }
    const entry = { key, item, request, level, risk, unverified, sameTurn: false };
    if (request) {
      const turnKey = request.sessionId + ":" + request.turn;
      const first = firstInTurn.get(turnKey);
      if (first) first.sameTurn = entry.sameTurn = true;
      else firstInTurn.set(turnKey, entry);
    }
    entries.push(entry);
  }
  for (const item of items) {
    append(item, item.intervention);
    for (const request of item.otherInterventions ?? []) append(item, request);
  }
  return entries;
}
