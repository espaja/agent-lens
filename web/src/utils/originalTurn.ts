import type { SessionTurn } from "../types/lens";

// The archive and run parser have different coverage. Never substitute an
// adjacent or renumbered message merely because a page exists.
export function hasOriginal(
  page: { messages: { turn: number; role: string; stamp: string; body: string }[] },
  turn: SessionTurn,
): boolean {
  const prompt = (turn.fullPrompt || turn.userPrompt).trim();
  if (!prompt) return false;
  return page.messages.some((message) => {
    if (
      message.turn !== turn.turnIndex ||
      !["user", "intent", "command", "attachment"].includes(message.role)
    )
      return false;
    if (turn.inputStamp && turn.inputStamp !== message.stamp) return false;
    const body = message.body.trim();
    return (
      body === prompt || (!!turn.inputStamp && turn.fullPrompt.length >= 1200 && body.startsWith(prompt))
    );
  });
}
