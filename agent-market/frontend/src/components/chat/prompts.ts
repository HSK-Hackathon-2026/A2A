// Example requests shown by Delego (home page and the conversation app).
export const QUICK_PROMPTS: { text: string; tag: string; tone: "plain" | "approval" | "block" }[] = [
  {
    text: "Translate 'Agents now pay each other' into Korean, then draw a picture about that sentence",
    tag: "Translate + image · 2 delegations",
    tone: "plain",
  },
  { text: "Draw a city night view in poster quality (ultra)", tag: "Over per-transaction limit · $1.32", tone: "block" },
  { text: "Draw a cat in HD quality", tag: "Needs human approval · $0.088", tone: "approval" },
  { text: "Search the latest news on HSP stablecoin payments", tag: "Web search", tone: "plain" },
];
