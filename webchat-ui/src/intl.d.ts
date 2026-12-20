// Intl.DurationFormat is Baseline since 2025-03 but not yet in TypeScript 5.9's lib files.
declare namespace Intl {
  interface DurationFormatOptions {
    style?: "long" | "short" | "narrow" | "digital";
    milliseconds?: "long" | "short" | "narrow" | "numeric";
    secondsDisplay?: "always" | "auto";
    fractionalDigits?: number;
  }

  interface DurationInput {
    hours?: number;
    minutes?: number;
    seconds?: number;
    milliseconds?: number;
  }

  class DurationFormat {
    constructor(locales?: string | string[], options?: DurationFormatOptions);
    format(duration: DurationInput): string;
  }
}
