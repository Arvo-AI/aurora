/** As much of a chat message as this needs. */
export interface SaidSoFar {
  sender: string;
  toolCalls?: Array<{ tool_name: string; output?: unknown }>;
}

/**
 * The index of the person's latest message when Aurora, answering it, started a run that adds its
 * result to the chat when it ends (setting up monitors by itself). -1 otherwise.
 */
export function awaitsLateReply(messages: SaidSoFar[]): number {
  let lastAsk = -1;
  messages.forEach((m, i) => { if (m.sender === 'user') lastAsk = i; });
  const started = messages.slice(lastAsk + 1).some((m) => (m.toolCalls ?? []).some((tc) =>
    tc.tool_name === 'manage_alert' && /status\W+started/.test(typeof tc.output === 'string' ? tc.output : JSON.stringify(tc.output ?? ''))));
  return started ? lastAsk : -1;
}
