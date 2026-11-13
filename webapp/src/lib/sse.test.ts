import { describe, expect, it, vi } from "vitest";

import type { AnswerDelta } from "./events";
import { flushSse, parseSse, streamGlobal, streamSession, toSessionEvent } from "./sse";

describe("parseSse", () => {
  it("parses id/event/data frames and keeps the trailing partial frame", () => {
    const parsed = parseSse('id: 4\nevent: stage\ndata: {"node":"plan"}\n\nid: 5\nevent: ver');
    expect(parsed.frames).toEqual([
      { id: "4", event: "stage", data: '{"node":"plan"}', ts: null, epoch: null },
    ]);
    expect(parsed.rest).toBe("id: 5\nevent: ver");
  });

  it("normalises CRLF and ignores comments and retry lines", () => {
    const parsed = parseSse(
      ": keep-alive\r\n\r\nretry: 3000\r\n\r\nid: 1\r\nevent: done\r\ndata: {}\r\n\r\n",
    );
    expect(parsed.frames).toEqual([{ id: "1", event: "done", data: "{}", ts: null, epoch: null }]);
    expect(parsed.rest).toBe("");
  });

  it("joins multi-line data with a newline", () => {
    const parsed = parseSse("event: x\ndata: a\ndata: b\n\n");
    expect(parsed.frames[0]?.data).toBe("a\nb");
  });

  it("drops frames without data", () => {
    expect(parseSse("event: ping\n\n").frames).toEqual([]);
  });

  it("carries the bus epoch of the frame", () => {
    const parsed = parseSse("id: 1\nevent: stage\nepoch: bus-7\ndata: {}\n\n");
    expect(parsed.frames[0]?.epoch).toBe("bus-7");
  });
});

describe("toSessionEvent", () => {
  it("decodes an event frame", () => {
    const parsed = parseSse('id: 7\nevent: hitl_pending\ndata: {"type":"plan"}\n\n');
    const event = toSessionEvent(parsed.frames[0]!);
    expect(event).toMatchObject({ seq: 7, kind: "hitl_pending", payload: { type: "plan" } });
  });

  it("carries the server timestamp of the stored event", () => {
    const parsed = parseSse(
      'id: 3\nevent: stage\nts: 2026-01-01T00:00:00+00:00\ndata: {"node":"plan"}\n\n',
    );
    expect(toSessionEvent(parsed.frames[0]!)?.created_at).toBe("2026-01-01T00:00:00+00:00");
  });

  it("returns null for unknown frames or invalid JSON", () => {
    expect(toSessionEvent({ id: null, event: null, data: "{}", ts: null, epoch: null })).toBeNull();
    expect(
      toSessionEvent({ id: "1", event: "stage", data: "not json", ts: null, epoch: null }),
    ).toBeNull();
  });
});

describe("flushSse", () => {
  it("delivers a complete frame that lost its terminating blank line", () => {
    const frames = flushSse('id: 9\nevent: done\ndata: {"status":"done"}');
    expect(frames).toEqual([
      { id: "9", event: "done", data: '{"status":"done"}', ts: null, epoch: null },
    ]);
  });

  it("ignores a truncated JSON payload and an empty tail", () => {
    expect(flushSse("")).toEqual([]);
    expect(flushSse('id: 9\nevent: stage\ndata: {"node"')).toEqual([
      { id: "9", event: "stage", data: '{"node"', ts: null, epoch: null },
    ]);
  });
});

function sseResponse(chunks: string[]): Response {
  const encoder = new TextEncoder();
  return new Response(
    new ReadableStream<Uint8Array>({
      start(controller) {
        for (const chunk of chunks) controller.enqueue(encoder.encode(chunk));
        controller.close();
      },
    }),
    { status: 200, headers: { "content-type": "text/event-stream" } },
  );
}

function stateResponse(status: string): Response {
  return new Response(JSON.stringify({ status }), {
    status: 200,
    headers: { "content-type": "application/json" },
  });
}

describe("streamSession", () => {
  it("delivers a last frame written without its blank line before closing", async () => {
    const calls: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string) => {
        calls.push(input);
        if (input.includes("/state")) return stateResponse("done");
        return sseResponse(['id: 2\nevent: verdict\ndata: {"verdict":"approved"}']);
      }),
    );
    const seen: number[] = [];
    let closed: string | null = null;
    await new Promise<void>((resolve) => {
      streamSession("s1", 1, {
        onEvent: (event) => seen.push(event.seq),
        onClose: (reason) => {
          closed = reason;
          resolve();
        },
      });
    });
    expect(seen).toEqual([2]);
    expect(closed).toBe("terminal");
    vi.unstubAllGlobals();
  });

  it("closes the stream when the session was refused", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string) => {
        if (input.includes("/state")) return stateResponse("refused");
        return sseResponse(["id: 1\nevent: stage\ndata: {}\n\n"]);
      }),
    );
    let closed: string | null = null;
    await new Promise<void>((resolve) => {
      streamSession("s3", 0, {
        onEvent: () => {},
        onClose: (reason) => {
          closed = reason;
          resolve();
        },
      });
    });
    expect(closed).toBe("terminal");
    vi.unstubAllGlobals();
  });

  it("reconnects from the last applied seq after a dropped stream", async () => {
    const eventsCalls: string[] = [];
    let stream = 0;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string) => {
        // The resumed stream delivers the terminal event; from then on the
        // session is really done, so the client stops.
        if (input.includes("/state")) return stateResponse(stream >= 2 ? "done" : "running");
        eventsCalls.push(input);
        stream += 1;
        if (stream === 1) return sseResponse(["id: 1\nevent: stage\ndata: {}\n\n"]);
        return sseResponse(['id: 2\nevent: done\ndata: {"status":"done"}\n\n']);
      }),
    );
    const seen: number[] = [];
    let reconnects = 0;
    await new Promise<void>((resolve) => {
      streamSession("s2", 0, {
        onEvent: (event) => seen.push(event.seq),
        onReconnect: () => {
          reconnects += 1;
        },
        onClose: (reason) => {
          if (reason === "terminal") resolve();
        },
      });
    });
    expect(seen).toEqual([1, 2]);
    expect(reconnects).toBe(1);
    expect(eventsCalls[1]).toContain("after=1");
    vi.unstubAllGlobals();
  });

  it("resumes after done while the server says the session is alive", async () => {
    const eventsCalls: string[] = [];
    let streams = 0;
    let status = "running";
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string) => {
        if (input.includes("/state")) return stateResponse(status);
        eventsCalls.push(input);
        streams += 1;
        if (streams === 1) {
          return sseResponse(['id: 1\nevent: done\ndata: {"status":"done"}\n\n']);
        }
        // The next round finished: the server now reports a terminal status.
        status = "done";
        return sseResponse([]);
      }),
    );
    const seen: number[] = [];
    let reconnects = 0;
    await new Promise<void>((resolve) => {
      streamSession("s4", 0, {
        onEvent: (event) => seen.push(event.seq),
        onReconnect: () => {
          reconnects += 1;
        },
        onClose: (reason) => {
          if (reason === "terminal") resolve();
        },
      });
    });
    expect(seen).toEqual([1]);
    expect(reconnects).toBe(1);
    expect(eventsCalls[1]).toContain("after=1");
    vi.unstubAllGlobals();
  });

  it("reconnects when the stream goes silent", async () => {
    const scheduled: { callback: () => void; ms: number; cleared?: boolean }[] = [];
    const timers = {
      set: (callback: () => void, ms: number) => {
        const handle = { callback, ms };
        scheduled.push(handle);
        return handle;
      },
      clear: (handle: unknown) => {
        (handle as { cleared?: boolean }).cleared = true;
      },
    };
    let events = 0;
    let status = "running";
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string) => {
        if (input.includes("/state")) return stateResponse(status);
        events += 1;
        if (events === 1) {
          // A stream that sends nothing and never closes: read() hangs.
          return new Response(new ReadableStream<Uint8Array>({ start() {} }), {
            status: 200,
            headers: { "content-type": "text/event-stream" },
          });
        }
        status = "done";
        return sseResponse([]);
      }),
    );
    let reconnects = 0;
    const closed = new Promise<void>((resolve) => {
      streamSession(
        "s5",
        1,
        {
          onEvent: () => {},
          onReconnect: () => {
            reconnects += 1;
          },
          onClose: (reason) => {
            if (reason === "terminal") resolve();
          },
        },
        { idleTimeoutMs: 1000, timers },
      );
    });
    await new Promise((resolve) => setTimeout(resolve, 0));
    const watchdog = scheduled.find((handle) => handle.ms === 1000 && !handle.cleared);
    expect(watchdog).toBeDefined();
    watchdog?.callback();
    await new Promise((resolve) => setTimeout(resolve, 0));
    const resume = scheduled.find((handle) => handle.ms === 500 && !handle.cleared);
    expect(resume).toBeDefined();
    resume?.callback();
    await closed;
    expect(reconnects).toBe(1);
    vi.unstubAllGlobals();
  });

  it("reports a changed bus epoch once, never the first one", async () => {
    const epochs: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string) => {
        if (String(input).includes("/state")) return stateResponse("done");
        return sseResponse([
          'id: 1\nevent: stage\nepoch: bus-a\ndata: {"node":"plan"}\n\n',
          'id: 2\nevent: stage\nepoch: bus-a\ndata: {"node":"run"}\n\n',
          'id: 3\nevent: stage\nepoch: bus-b\ndata: {"node":"run"}\n\n',
        ]);
      }),
    );
    await new Promise<void>((resolve) => {
      streamSession("s7", 0, {
        onEvent: () => {},
        onEpochChange: (epoch) => epochs.push(epoch),
        onClose: (reason) => {
          if (reason === "terminal") resolve();
        },
      });
    });
    // The first token is the baseline; only the restart is announced.
    expect(epochs).toEqual(["bus-b"]);
    vi.unstubAllGlobals();
  });

  it("fires onClose exactly once when the caller stops twice", async () => {
    const reasons: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string) => {
        if (String(input).includes("/state")) return stateResponse("running");
        // A stream that stays open: the caller owns the close.
        return new Response(new ReadableStream<Uint8Array>({ start() {} }), {
          status: 200,
          headers: { "content-type": "text/event-stream" },
        });
      }),
    );
    const stop = streamSession("s8", 0, {
      onEvent: () => {},
      onClose: (reason) => reasons.push(reason),
    });
    await new Promise((resolve) => setTimeout(resolve, 0));
    stop();
    stop();
    expect(reasons).toEqual(["stopped"]);
    vi.unstubAllGlobals();
  });

  it("delivers one read's frames as a single batch", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: string) => {
        if (input.includes("/state")) return stateResponse("done");
        // Both frames in one chunk: one read, one store update.
        return sseResponse([
          'id: 1\nevent: stage\ndata: {}\n\nid: 2\nevent: done\ndata: {"status":"done"}\n\n',
        ]);
      }),
    );
    const batches: number[][] = [];
    await new Promise<void>((resolve) => {
      streamSession("s6", 0, {
        onEvents: (events) => batches.push(events.map((event) => event.seq)),
        onClose: (reason) => {
          if (reason === "terminal") resolve();
        },
      });
    });
    expect(batches).toEqual([[1, 2]]);
    vi.unstubAllGlobals();
  });
});

describe("toSessionEvent — answer_delta", () => {
  it("passes a streaming chunk frame through like any other event", () => {
    const parsed = parseSse('id: 12\nevent: answer_delta\ndata: {"text_delta":"Прив"}\n\n');
    const payload = { text_delta: "Прив" } satisfies AnswerDelta;
    expect(toSessionEvent(parsed.frames[0]!)).toMatchObject({
      seq: 12,
      kind: "answer_delta",
      payload,
    });
  });
});

describe("streamGlobal", () => {
  it("surfaces an expired browser session instead of retrying forever", async () => {
    const forbidden = vi.fn();
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response("", { status: 401 })),
    );
    const stop = streamGlobal(() => {}, { onForbidden: forbidden });
    await vi.waitFor(() => expect(forbidden).toHaveBeenCalledTimes(1));
    stop();
    vi.unstubAllGlobals();
  });
});
