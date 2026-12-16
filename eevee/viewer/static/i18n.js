// English source strings double as keys. Never translate user content or tool output.
export const locale = document.documentElement.lang;
const messages = locale === "ja" ? await (await fetch("/ja.json")).json() : {};

export function t(key, ...values) {
  const text = messages[key] ?? key;
  return values.length ? text.replace(/\{(\d+)\}/g, (_, n) => values[n]) : text;
}
