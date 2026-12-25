/** Where the user is, such as "Europe/Paris", so Jarvis knows their day and time. "" when nobody can say. */
export function timeZone(): string {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || "";
  } catch {
    return "";
  }
}
