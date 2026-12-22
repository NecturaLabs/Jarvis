/** The values of a shared option list (`contracts/choices.json`), in its order. */
export function valuesOf<List extends object>(list: List): (keyof List & string)[] {
  return Object.keys(list) as (keyof List & string)[];
}

/** A shared option list as a menu shows it: each value with its label. */
export function optionsOf<List extends object>(list: List): { value: keyof List & string; label: string }[] {
  return Object.entries(list).map(([value, label]) => ({ value: value as keyof List & string, label: String(label) }));
}
