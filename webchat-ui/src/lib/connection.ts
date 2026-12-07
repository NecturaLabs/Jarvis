import type { Profile } from "@/types";

// Gateway failures and Cloudflare origin/tunnel outages, not application or auth errors.
const UNAVAILABLE_STATUSES = new Set([502, 503, 504, 521, 522, 523, 524, 530]);

export class ServiceUnavailableError extends Error {}

export async function loadInitialProfile(request: () => Promise<Response>): Promise<Profile> {
  let response: Response;
  try {
    response = await request();
  } catch (error) {
    // Fetch rejects with a TypeError when the browser cannot reach the API.
    // Keep the catch around Fetch only, so invalid JSON is not an outage.
    if (error instanceof TypeError) {
      throw new ServiceUnavailableError("Jarvis is under maintenance.", { cause: error });
    }
    throw error;
  }
  if (UNAVAILABLE_STATUSES.has(response.status)) {
    throw new ServiceUnavailableError("Jarvis is under maintenance.");
  }
  if (!response.ok) throw new Error("Couldn’t load Jarvis Chat.");
  return (await response.json()) as Profile;
}
