// Tiny Python tokenizer for read-only code viewing (no HTML injection: output is plain tokens).

export type TokenType = "kw" | "builtin" | "str" | "comment" | "num" | "fn" | "deco" | "plain";

export interface Token {
  type: TokenType;
  text: string;
}

const KEYWORDS = new Set([
  "False", "None", "True", "and", "as", "assert", "async", "await", "break", "class", "continue", "def", "del",
  "elif", "else", "except", "finally", "for", "from", "global", "if", "import", "in", "is", "lambda", "nonlocal",
  "not", "or", "pass", "raise", "return", "try", "while", "with", "yield",
]);

const BUILTINS = new Set([
  "abs", "all", "any", "bool", "dict", "enumerate", "filter", "float", "int", "isinstance", "len", "list", "map",
  "max", "min", "print", "range", "reversed", "round", "set", "sorted", "str", "sum", "tuple", "zip", "input",
]);

const TOKEN_RE =
  /("""[\s\S]*?(?:"""|$)|'''[\s\S]*?(?:'''|$)|"(?:\\.|[^"\\\n])*"?|'(?:\\.|[^'\\\n])*'?)|(#[^\n]*)|(@[A-Za-z_][\w.]*)|(\b\d+(?:\.\d+)?\b)|([A-Za-z_]\w*)|(\s+)|([^\s])/g;

/** Returns tokens grouped by line. */
export function tokenizePython(code: string): Token[][] {
  const tokens: Token[] = [];
  let prevWord = "";
  for (const m of code.matchAll(TOKEN_RE)) {
    const [text, str, comment, deco, num, word] = m;
    let type: TokenType = "plain";
    if (str) type = "str";
    else if (comment) type = "comment";
    else if (deco) type = "deco";
    else if (num) type = "num";
    else if (word) {
      if (KEYWORDS.has(word)) type = "kw";
      else if (prevWord === "def" || prevWord === "class") type = "fn";
      else if (BUILTINS.has(word)) type = "builtin";
    }
    if (word) prevWord = word;
    else if (!/^\s+$/.test(text)) prevWord = "";
    tokens.push({ type, text });
  }
  const lines: Token[][] = [[]];
  for (const t of tokens) {
    const parts = t.text.split("\n");
    parts.forEach((part, i) => {
      if (i > 0) lines.push([]);
      if (part) lines[lines.length - 1].push({ type: t.type, text: part });
    });
  }
  return lines;
}
