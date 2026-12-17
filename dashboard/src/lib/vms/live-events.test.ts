import assert from "node:assert/strict";
import test from "node:test";
import { decodeEventPage, LiveEventClient } from "./live-events.ts";

const event = {
  event_id: 17,
  timestamp_s: 1735689600,
  event_type: "permit_denied",
  entity_id: "VISITOR-17",
  severity: "warning",
  message: "No active permit",
  zone_id: "server_room",
  source_module: "permits",
};

test("decodes the Python event-log response shape", () => {
  const page = decodeEventPage({
    events: [event],
    next_after_id: 17,
    stream_id: "0123456789abcdef0123456789abcdef",
  });
  assert.equal(page.events[0]?.event_id, 17);
  assert.equal(page.next_after_id, 17);
});

test("rejects malformed event payloads instead of silently dropping them", () => {
  assert.throws(
    () =>
      decodeEventPage({
        events: [{ ...event, severity: "urgent" }],
        next_after_id: 17,
        stream_id: "0123456789abcdef0123456789abcdef",
      }),
    /invalid fields/,
  );
  assert.throws(
    () =>
      decodeEventPage({
        events: [],
        next_after_id: "17",
        stream_id: "0123456789abcdef0123456789abcdef",
      }),
    /next_after_id/,
  );
});

test("live client polls the REST endpoint with its event cursor", async () => {
  let requestedUrl = "";
  const client = new LiveEventClient("/v1/events", async (input, init) => {
    requestedUrl = String(input);
    assert.equal(init?.credentials, "same-origin");
    return new Response(
      JSON.stringify({
        events: [event],
        next_after_id: 17,
        stream_id: "0123456789abcdef0123456789abcdef",
      }),
      { headers: { "Content-Type": "application/json" } },
    );
  });
  const connected = new Promise<void>((resolve) => {
    client.subscribe(() => {
      if (client.getSnapshot().connection === "connected") resolve();
    });
  });

  client.start();
  await connected;
  client.stop();

  assert.equal(new URL(requestedUrl).searchParams.get("after_id"), "0");
  assert.equal(client.getSnapshot().events[0]?.event_id, 17);
  assert.equal(client.getSnapshot().nextAfterId, 17);
});

test("live client resets its cursor and event list when the server restarts", async () => {
  const firstStream = "0123456789abcdef0123456789abcdef";
  const secondStream = "fedcba9876543210fedcba9876543210";
  let requests = 0;
  const client = new LiveEventClient("/v1/events", async () => {
    requests += 1;
    const restarted = requests > 1;
    return new Response(
      JSON.stringify({
        events: [{ ...event, event_id: restarted ? 1 : 17 }],
        next_after_id: restarted ? 1 : 17,
        stream_id: restarted ? secondStream : firstStream,
      }),
      { headers: { "Content-Type": "application/json" } },
    );
  });
  const restarted = new Promise<void>((resolve) => {
    client.subscribe(() => {
      if (client.getSnapshot().streamId === secondStream) resolve();
      else if (client.getSnapshot().streamId === firstStream) {
        client.stop();
        client.start();
      }
    });
  });

  client.start();
  await restarted;
  client.stop();

  assert.equal(requests, 2);
  assert.deepEqual(client.getSnapshot().events.map((item) => item.event_id), [1]);
  assert.equal(client.getSnapshot().nextAfterId, 1);
});
