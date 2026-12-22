/**
 * The language a reply is written in, so the lines around it ("Thinking…", "Thought for",
 * "Done in", "Stopped") read in that language too. The script settles it where only one language uses it;
 * Latin text is told apart by its most common words, and English is the default.
 */

interface Labels {
  thinking: string;
  thoughtFor: (took: string) => string;
  doneIn: (took: string) => string;
  stopped: string;
}

const LABELS = {
  en: { thinking: "Thinking…", thoughtFor: (t) => `Thought for ${t}`, doneIn: (t) => `Done in ${t}`, stopped: "Stopped" },
  he: { thinking: "חושב…", thoughtFor: (t) => `חשב במשך ${t}`, doneIn: (t) => `לקח ${t}`, stopped: "נעצר" },
  ar: { thinking: "يفكّر…", thoughtFor: (t) => `فكّر لمدة ${t}`, doneIn: (t) => `اكتمل خلال ${t}`, stopped: "توقّف" },
  es: { thinking: "Pensando…", thoughtFor: (t) => `Pensó durante ${t}`, doneIn: (t) => `Listo en ${t}`, stopped: "Detenido" },
  fr: { thinking: "Réflexion…", thoughtFor: (t) => `A réfléchi pendant ${t}`, doneIn: (t) => `Terminé en ${t}`, stopped: "Arrêté" },
  de: { thinking: "Denkt nach…", thoughtFor: (t) => `Hat ${t} nachgedacht`, doneIn: (t) => `Fertig in ${t}`, stopped: "Gestoppt" },
  it: { thinking: "Sta pensando…", thoughtFor: (t) => `Ha pensato per ${t}`, doneIn: (t) => `Completato in ${t}`, stopped: "Interrotto" },
  pt: { thinking: "Pensando…", thoughtFor: (t) => `Pensou por ${t}`, doneIn: (t) => `Concluído em ${t}`, stopped: "Interrompido" },
  ru: { thinking: "Думает…", thoughtFor: (t) => `Думал ${t}`, doneIn: (t) => `Готово за ${t}`, stopped: "Остановлено" },
  hi: { thinking: "सोच रहा है…", thoughtFor: (t) => `${t} तक सोचा`, doneIn: (t) => `${t} में पूरा हुआ`, stopped: "रोका गया" },
  ja: { thinking: "考え中…", thoughtFor: (t) => `${t}考えました`, doneIn: (t) => `${t}で完了`, stopped: "停止しました" },
  zh: { thinking: "思考中…", thoughtFor: (t) => `思考了 ${t}`, doneIn: (t) => `用时 ${t}`, stopped: "已停止" },
  ko: { thinking: "생각 중…", thoughtFor: (t) => `${t} 동안 생각함`, doneIn: (t) => `${t} 만에 완료`, stopped: "중지됨" },
} satisfies Record<string, Labels>;

export type ReplyLanguage = keyof typeof LABELS;

const SCRIPTS: [RegExp, ReplyLanguage][] = [
  [/\p{Script=Hebrew}/u, "he"],
  [/\p{Script=Arabic}/u, "ar"],
  [/\p{Script=Cyrillic}/u, "ru"],
  [/\p{Script=Devanagari}/u, "hi"],
  [/\p{Script=Hangul}/u, "ko"],
  [/[\p{Script=Hiragana}\p{Script=Katakana}]/u, "ja"],
  [/\p{Script=Han}/u, "zh"],
];

// Each language's most frequent short words; one shared by two languages counts for both.
const WORDS: Partial<Record<ReplyLanguage, Set<string>>> = {
  en: new Set("the and is are to of it you that in for this with be on was have not".split(" ")),
  es: new Set("el los las que es en del por para una con está pero como más muy también".split(" ")),
  fr: new Set("le les des est et une pour dans pas que vous avec sur il ce je ne".split(" ")),
  de: new Set("der die das und ist nicht ein eine ich sie mit auf für zu den auch".split(" ")),
  it: new Set("il che di non per una sono con gli della è anche più questo ma".split(" ")),
  pt: new Set("o os que não uma para com é um em do da mais você são está".split(" ")),
};

const SAMPLE = 600;

/** Code, links and markup say nothing about the language: keep only the prose. */
function prose(text: string): string {
  return text
    .replace(/```[\s\S]*?(?:```|$)/gu, " ")
    .replace(/`[^`\n]*`/gu, " ")
    .replace(/https?:\/\/\S+/gu, " ")
    .slice(0, SAMPLE);
}

export function detectReplyLanguage(text: string): ReplyLanguage {
  const sample = prose(text);
  const letters = new Map<ReplyLanguage | "latin", number>();
  for (const ch of sample) {
    if (!/\p{L}/u.test(ch)) continue;
    const found = SCRIPTS.find(([script]) => script.test(ch));
    const key = found ? found[1] : /\p{Script=Latin}/u.test(ch) ? "latin" : undefined;
    if (key) letters.set(key, (letters.get(key) ?? 0) + 1);
  }
  let best: ReplyLanguage | "latin" = "latin";
  for (const [key, count] of letters) if (count > (letters.get(best) ?? 0)) best = key;
  // Kana in Han text is Japanese: Japanese writes most of its words in Han characters.
  if (best === "zh" && letters.has("ja")) return "ja";
  if (best !== "latin") return best;

  const tokens = sample.toLowerCase().match(/\p{L}+/gu) ?? [];
  let lang: ReplyLanguage = "en";
  let score = 0;
  for (const [key, words] of Object.entries(WORDS) as [ReplyLanguage, Set<string>][]) {
    const hits = tokens.filter((token) => words.has(token)).length;
    if (hits > score) [lang, score] = [key, hits];
  }
  return score >= 2 ? lang : "en";
}

/** The direction the language is written in, for the lines labelled in it. */
export function languageDir(lang: ReplyLanguage): "rtl" | "ltr" {
  return lang === "he" || lang === "ar" ? "rtl" : "ltr";
}

export function replyLabels(lang: ReplyLanguage): Labels {
  return LABELS[lang];
}

// Their short units are clipped words ("שנ׳", "ث") that read badly in a line of prose: spelled out.
const SPELLED_OUT = new Set<ReplyLanguage>(["he", "ar"]);

// The browser's own Hebrew says "1 דקה ו-1 שניה"; people say "דקה ושנייה".
const HEBREW = {
  hour: ["שעה", "שעתיים", "שעות"],
  minute: ["דקה", "שתי דקות", "דקות"],
  second: ["שנייה", "שתי שניות", "שניות"],
} as const;

function spelledOut(lang: ReplyLanguage, hours: number, minutes: number, seconds: number): string {
  const unit = (name: keyof typeof HEBREW, value: number) => {
    const [one, two, many] = HEBREW[name];
    if (lang === "he") return value === 1 ? one : value === 2 ? two : `${Number(value.toFixed(2))} ${value > 0 && value < 1 ? one : many}`;
    // After "for" and "in" the dual takes its other ending: "ثانيتين", not "ثانيتان".
    return new Intl.NumberFormat(lang, { style: "unit", unit: name, unitDisplay: "long", maximumFractionDigits: 2 })
      .format(value).replace(/تان$/u, "تين");
  };
  const parts = [
    ...(hours ? [unit("hour", hours)] : []),
    ...(minutes ? [unit("minute", minutes)] : []),
    ...(seconds || (!hours && !minutes) ? [unit("second", seconds)] : []),
  ];
  return new Intl.ListFormat(lang, { type: "conjunction", style: "long" }).format(parts);
}

/**
 * A duration in the language's own units ("2.4s", "4 Min., 20 Sek.", "4 דקות ו-20 שניות"): to the
 * hundredth of a second, or with `tenths` to one fixed decimal under a minute and whole seconds
 * above it. Browsers without Intl.DurationFormat get the English short form.
 */
export function formatDuration(seconds: number, lang: ReplyLanguage, { tenths = false } = {}): string {
  const step = !tenths ? 1 : seconds < 59.95 ? 10 : 100;
  const total = Math.round((seconds * 100) / step) * step;
  const hours = Math.floor(total / 360000);
  const minutes = Math.floor(total / 6000) % 60;
  const whole = Math.floor((total % 6000) / 100);
  const hundredths = total % 100;
  const fixed = tenths && !hours && !minutes;
  if (SPELLED_OUT.has(lang)) return spelledOut(lang, hours, minutes, whole + hundredths / 100);
  if (typeof Intl.DurationFormat !== "function") {
    const secs = fixed ? (whole + hundredths / 100).toFixed(1) : String(whole + hundredths / 100);
    return [
      hours && `${hours}h`,
      minutes && `${minutes}m`,
      (whole || hundredths || (!hours && !minutes)) && `${secs}s`,
    ].filter(Boolean).join(" ");
  }
  return new Intl.DurationFormat(lang, {
    style: "narrow",
    milliseconds: "numeric",
    ...(fixed ? { fractionalDigits: 1 } : {}),
    ...(hours || minutes ? {} : { secondsDisplay: "always" as const }),
  }).format({ hours, minutes, seconds: whole, milliseconds: hundredths * 10 });
}
