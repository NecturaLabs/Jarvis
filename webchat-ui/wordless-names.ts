const LETTERS = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ";
const DIGITS = "0123456789";
const ONE = LETTERS + "$_";
const MIDDLE = LETTERS + DIGITS;

/**
 * The n-th short name for the built script: one character, or letters and digits ending in a digit.
 * So shortening never spells a word by chance: `tools/check_private.py` reads the built script too.
 */
export function wordlessName(n: number): string {
  if (n < ONE.length) return ONE[n];
  n -= ONE.length;
  let middle = 0; // the characters between the first letter and the last digit
  while (n >= LETTERS.length * MIDDLE.length ** middle * DIGITS.length) {
    n -= LETTERS.length * MIDDLE.length ** middle * DIGITS.length;
    middle += 1;
  }
  let name = DIGITS[n % DIGITS.length];
  n = Math.floor(n / DIGITS.length);
  for (let i = 0; i < middle; i += 1) {
    name = MIDDLE[n % MIDDLE.length] + name;
    n = Math.floor(n / MIDDLE.length);
  }
  return LETTERS[n] + name;
}
