export interface DemoVersion { seq: number; description: string; ageHours: number; content: string }
export interface DemoPrompt { name: string; versions: DemoVersion[] }

export const PROMPTS: DemoPrompt[] = [
  {
    name: 'support-bot',
    versions: [
      { seq: 1, ageHours: 336, description: 'Initial support prompt', content:
`You are a support agent for Acme Billing.
Answer in {{language}}.
Keep answers under 120 words.
If you do not know the answer, say so.` },
      { seq: 2, ageHours: 216, description: 'Cite help-center articles', content:
`You are a support agent for Acme Billing.
Answer in {{language}}.
Keep answers under 100 words.
Always cite the help-center article when one applies.
If you do not know the answer, say so.` },
      { seq: 3, ageHours: 120, description: 'Friendlier tone, softer citation rule', content:
`You are a support agent for Acme Billing.
Answer in {{language}}.
Keep answers under 100 words.
Try to cite the help-center article when one applies.
If you do not know the answer, say so.
Be friendly and use the customer's first name when you have it.` },
      { seq: 4, ageHours: 48, description: 'Ground refund and SLA claims, add plan context', content:
`You are a support agent for Acme Billing.
The customer is on the {{plan}} plan. Answer in {{language}}.
Keep answers under 80 words.
Cite the help-center article when one applies.
Only state refund, SLA or pricing facts that appear in the provided context.
Do not promise refunds or credits.
If you do not know the answer, say so and offer to escalate to a human.
Be friendly and use the customer's first name when you have it.` },
    ],
  },
  {
    name: 'doc-summarizer',
    versions: [
      { seq: 1, ageHours: 330, description: 'First summarizer', content:
`Summarize the document below in {{style}} style.
Use at most 5 bullet points.` },
      { seq: 2, ageHours: 168, description: 'Protect personal data, exact numbers', content:
`Summarize the document below in {{style}} style.
Use at most 5 bullet points.
Never include personal data in the summary.
Quote numbers exactly as written.` },
      { seq: 3, ageHours: 72, description: 'Handle very short documents', content:
`Summarize the document below in {{style}} style.
Use at most 5 bullet points.
Do not include personal data in the summary.
Quote numbers exactly as written.
If the document is shorter than 100 words, reply with one sentence.` },
    ],
  },
  {
    name: 'sql-agent-system',
    versions: [
      { seq: 1, ageHours: 336, description: 'Read-only SQL agent', content:
`You write read-only SQL for the analytics warehouse.
Use only the tables listed in {{schema}}.
Return a single query and nothing else.` },
      { seq: 2, ageHours: 96, description: 'Hard guardrails on writes and row counts', content:
`You write read-only SQL for the analytics warehouse.
Use only the tables listed in {{schema}}.
Never use DELETE, UPDATE or DROP.
Always add a LIMIT of 1000 unless the user asks for fewer.
Return a single query and nothing else.` },
    ],
  },
]

export const versionLabel = (seq: number) => `v${seq}`
export const versionId = (name: string, seq: number) => `pv-${name}-${seq}`
export const spanVersionTag = (name: string, seq: number) => `${name}@v${seq}`

export function render(content: string, vars: Record<string, string>): string {
  return content.replace(/\{\{\s*(\w+)\s*\}\}/g, (_, k: string) => vars[k] ?? `{{${k}}}`)
}
