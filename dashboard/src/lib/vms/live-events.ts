import type { Severity, VmsEvent } from "./event-log";

export type LiveEventSnapshot = {
  connection: "connecting" | "connected" | "disconnected";
  events: VmsEvent[];
  nextAfterId: number;
  streamId: string | null;
  lastUpdatedAt: number | null;
  lastError: string | null;
};

type EventPage = {
  events: VmsEvent[];
  next_after_id: number;
  stream_id: string;
};

const SEVERITIES = new Set<Severity>(["info", "warning", "alert", "critical"]);
const PAGE_SIZE = 200;
const MAX_EVENTS = 900;

export function decodeEventPage(value: unknown): EventPage {
  if (!value || typeof value !== "object") {
    throw new Error("Event API returned a non-object response");
  }
  const page = value as Record<string, unknown>;
  if (
    !Array.isArray(page.events) ||
    !Number.isSafeInteger(page.next_after_id) ||
    (page.next_after_id as number) < 0 ||
    typeof page.stream_id !== "string" ||
    !/^[a-f0-9]{32}$/.test(page.stream_id)
  ) {
    throw new Error("Event API response must contain events, next_after_id, and stream_id");
  }
  const events = page.events.map((item): VmsEvent => {
    if (!item || typeof item !== "object") {
      throw new Error("Event API returned an invalid event");
    }
    const event = item as Record<string, unknown>;
    if (
      !Number.isSafeInteger(event.event_id) ||
      typeof event.timestamp_s !== "number" ||
      !Number.isFinite(event.timestamp_s) ||
      typeof event.event_type !== "string" ||
      typeof event.entity_id !== "string" ||
      typeof event.message !== "string" ||
      typeof event.severity !== "string" ||
      !SEVERITIES.has(event.severity as Severity) ||
      (event.zone_id !== null && typeof event.zone_id !== "string") ||
      (event.source_module !== null && typeof event.source_module !== "string")
    ) {
      throw new Error("Event API returned an event with invalid fields");
    }
    return event as VmsEvent;
  });
  return {
    events,
    next_after_id: page.next_after_id as number,
    stream_id: page.stream_id,
  };
}

export class LiveEventClient {
  private readonly endpoint: string;
  private readonly fetcher: typeof fetch;
  private listeners = new Set<() => void>();
  private timer: ReturnType<typeof setTimeout> | null = null;
  private controller: AbortController | null = null;
  private stopped = true;
  private generation = 0;
  private retryMs = 1000;
  private snapshot: LiveEventSnapshot = {
    connection: "connecting",
    events: [],
    nextAfterId: 0,
    streamId: null,
    lastUpdatedAt: null,
    lastError: null,
  };

  constructor(endpoint = "/v1/events", fetcher: typeof fetch = fetch) {
    this.endpoint = endpoint;
    this.fetcher = fetcher;
  }

  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener);
    return () => this.listeners.delete(listener);
  };

  getSnapshot = (): LiveEventSnapshot => this.snapshot;
  getServerSnapshot = (): LiveEventSnapshot => this.snapshot;

  start(): void {
    if (!this.stopped) return;
    this.stopped = false;
    const generation = ++this.generation;
    this.setConnection("connecting");
    void this.poll(generation);
  }

  stop(): void {
    this.stopped = true;
    this.generation += 1;
    if (this.timer) clearTimeout(this.timer);
    this.timer = null;
    this.controller?.abort();
    this.controller = null;
  }

  private async poll(generation: number): Promise<void> {
    if (this.stopped || generation !== this.generation) return;
    const controller = new AbortController();
    this.controller = controller;
    try {
      const baseUrl = typeof window === "undefined" ? "http://localhost" : window.location.href;
      const url = new URL(this.endpoint, baseUrl);
      url.searchParams.set("after_id", String(this.snapshot.nextAfterId));
      url.searchParams.set("limit", String(PAGE_SIZE));
      if (this.snapshot.streamId) {
        url.searchParams.set("stream_id", this.snapshot.streamId);
      }
      const response = await this.fetcher(url, {
        credentials: "same-origin",
        headers: { Accept: "application/json" },
        signal: controller.signal,
      });
      if (!response.ok) throw new Error(`Event API returned HTTP ${response.status}`);
      const page = decodeEventPage(await response.json());
      const restarted = this.snapshot.streamId !== null && this.snapshot.streamId !== page.stream_id;
      const existingEvents = restarted ? [] : this.snapshot.events;
      const knownIds = new Set(existingEvents.map((event) => event.event_id));
      const newEvents = page.events.filter((event) => !knownIds.has(event.event_id));
      const events = [...existingEvents, ...newEvents].slice(-MAX_EVENTS);
      this.snapshot = {
        connection: "connected",
        events,
        nextAfterId: restarted ? page.next_after_id : Math.max(this.snapshot.nextAfterId, page.next_after_id),
        streamId: page.stream_id,
        lastUpdatedAt: Date.now(),
        lastError: null,
      };
      this.retryMs = 1000;
      this.emit();
    } catch (error) {
      if (
        this.stopped ||
        generation !== this.generation ||
        (error instanceof DOMException && error.name === "AbortError")
      ) {
        return;
      }
      this.snapshot = {
        ...this.snapshot,
        connection: "disconnected",
        lastError: error instanceof Error ? error.message : String(error),
      };
      this.emit();
      this.retryMs = Math.min(this.retryMs * 2, 30_000);
    } finally {
      if (this.controller === controller) this.controller = null;
      if (!this.stopped && generation === this.generation) {
        const delay = this.snapshot.connection === "connected" ? 1000 : this.retryMs;
        this.timer = setTimeout(() => void this.poll(generation), delay);
      }
    }
  }

  private setConnection(connection: LiveEventSnapshot["connection"]): void {
    if (this.snapshot.connection === connection) return;
    this.snapshot = { ...this.snapshot, connection };
    this.emit();
  }

  private emit(): void {
    for (const listener of this.listeners) listener();
  }
}
