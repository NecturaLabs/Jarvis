import { MAINTENANCE, ServiceUnavailableError } from "@/lib/connection";

/**
 * Download a kept reply's audio. A phone drops a download when it suspends the page or changes
 * network, and the browser then rejects with its own words ("Load failed"): such a drop is tried
 * once more, and a connection that stays down is reported as the site being unreachable.
 */
export async function loadReplyAudio(request: () => Promise<Response>): Promise<Blob> {
  for (let attempt = 0; ; attempt++) {
    try {
      const response = await request();
      return await response.blob();
    } catch (error) {
      const dropped = error instanceof TypeError || error instanceof ServiceUnavailableError;
      if (!dropped) throw error;
      if (attempt > 0) throw new ServiceUnavailableError(MAINTENANCE, { cause: error });
    }
  }
}
