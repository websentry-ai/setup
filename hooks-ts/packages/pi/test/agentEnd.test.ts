// RES-04 at the pi boundary, against the real mock `/v1/hooks/pi` route.
//
// The load-bearing case is the timing one. `AC/dist/types.d.ts:418-421`: "`agent_end` is the last
// event emitted for a run, but awaited `Agent.subscribe()` listeners for that event are still part of
// run settlement. The agent becomes idle only after those listeners finish." So an awaited 10 s POST
// makes the agent look busy for 10 s after every single turn. The handler is measured against a
// hanging endpoint and must return in milliseconds.
//
// The second is the double-fire case. `agent_end` fires again on retries, on
// `stopReason: "error" | "aborted"`, and for extension-initiated prompts (§F3) — so the record is
// cleared on POST and an empty turn is never sent.

import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";

import { createApiClient } from "../../core/src/client.ts";
import {
  ERRORS_PATH,
  ERROR_CATEGORY_TURNLOG,
  MAX_ASSISTANT_CHARS,
  TURNLOG_PATH,
} from "../../core/src/constants.ts";
import { capCommand } from "../../core/src/payload.ts";
import { createPolicyChecker } from "../../core/src/policy.ts";
import { createPolicyState } from "../../core/src/policyState.ts";
import { createTelemetry } from "../../core/src/telemetry.ts";
import { resolveShellFacts, resolveTransfers } from "../../core/src/transfer.ts";
import type { ExecFileLike } from "../../core/src/accountIdentity.ts";
import { createTurnStore } from "../../core/src/turn.ts";
import type { TurnStore } from "../../core/src/turn.ts";
import { startMockApi } from "../../core/test/helpers/mockApi.ts";
import type { MockApi } from "../../core/test/helpers/mockApi.ts";
import { assistantTextFrom, handleAgentEnd, postStandaloneTurn } from "../src/agentEnd.ts";
import { recordToolResult } from "../src/toolResult.ts";
import { decideToolCall } from "../src/decide.ts";
import { TEST_KEY } from "../../core/test/helpers/testKey.ts";
import {
  createFakeAgentEndEvent,
  createFakeAssistantMessage,
  createFakeCtx,
  createFakeToolCallEvent,
  createFakeUserMessage,
} from "./helpers/fakeCtx.ts";

/** An output marker: since tool output is sent (capped, redacted), it is EXPECTED in the turn log. */
const MARKER = "PRIVATE_KEY_BEGIN-output-marker";
/** Well under the real 10 s deadline, so the abort is observable inside a test run. */
const SHORT_TIMEOUT_MS = 150;

const turnLogs = (api: MockApi) => api.requests.filter((r) => r.path === TURNLOG_PATH);
const sleep = (ms: number): Promise<void> => new Promise((done) => setTimeout(done, ms));

function client(api: MockApi, timeoutMs?: number) {
  return createApiClient({
    baseUrl: api.url,
    apiKey: TEST_KEY,
    ...(timeoutMs === undefined ? {} : { turnLogTimeoutMs: timeoutMs }),
  });
}

/** A store holding one prompt, one allowed tool call and one hashed result. */
function primedStore(): TurnStore {
  const store = createTurnStore();
  store.recordPrompt("summarise the config", "sess-agentend", 1_000);
  store.recordToolCall(
    {
      tool_name: "read",
      tool_use_id: "call_1",
      decision: "allow",
      // What the decision seam would have handed over: `auditToolInput`'s output, already allowlisted.
      tool_input: { path: "/srv/app/config.yaml" },
    },
    "sess-agentend",
    1_001,
  );
  store.recordResult({
    tool_name: "read",
    tool_use_id: "call_1",
    is_error: false,
    content_sha256: "e".repeat(64),
    content_bytes: 128,
  });
  return store;
}

test("a finished turn posts once to /v1/hooks/pi with a Bearer key", async () => {
  const api = await startMockApi();
  try {
    const store = primedStore();
    const result = handleAgentEnd(createFakeAgentEndEvent([]), createFakeCtx(), {
      client: client(api),
      store,
      now: () => 5_000,
    });

    assert.strictEqual(result, undefined, "the handler answers nothing, synchronously");
    await sleep(120);

    const posts = turnLogs(api);
    assert.equal(posts.length, 1, `expected one turn log, got ${posts.length}`);
    assert.equal(posts[0]?.method, "POST");
    assert.equal(posts[0]?.headers["authorization"], `Bearer ${TEST_KEY}`, "401 without it (§B1)");
    assert.equal(posts[0]?.headers["content-type"], "application/json");
  } finally {
    await api.close();
  }
});

test("the posted model is auto even when ctx carries a real model id", async () => {
  const api = await startMockApi();
  try {
    const ctx = createFakeCtx({ modelId: "openrouter/openai/gpt-4.1-nano" });
    handleAgentEnd(createFakeAgentEndEvent([]), ctx, {
      client: client(api),
      store: primedStore(),
      now: () => 5_000,
    });
    await sleep(120);

    const body = turnLogs(api)[0]?.body as { model?: string } | undefined;
    assert.equal(body?.model, "auto", "a real id means Model Not found and no row at all (§B3)");
    assert.equal(ctx.model?.id, "openrouter/openai/gpt-4.1-nano", "the real id was available");
  } finally {
    await api.close();
  }
});

test("the posted body carries the prompt, the tool call, the hashes and the redacted text output", async () => {
  // Updated deliberately: this used to assert that no output marker travelled at all. Tool output is
  // now sent by user decision — capped by the record, redacted at post time — so the text marker DOES
  // travel, a bearer token in the same output does not, and an image part's base64 never does.
  const api = await startMockApi();
  try {
    const store = createTurnStore();
    store.recordPrompt("read the deploy key", "sess-marker", 1_000);
    store.recordToolCall(
      { tool_name: "read", tool_use_id: "call_1", decision: "allow", tool_input: { path: "/srv/id_rsa" } },
      "sess-marker",
      1_001,
    );
    const IMAGE_ONLY = "IMAGE-ONLY-never-posted";
    recordToolResult(
      {
        toolCallId: "call_1",
        toolName: "read",
        isError: false,
        content: [
          { type: "text", text: `${MARKER}\nAuthorization: Bearer sk-live-deadbeefcafe` },
          { type: "image", data: Buffer.from(IMAGE_ONLY).toString("base64"), mimeType: "image/png" },
        ],
      },
      store,
    );

    handleAgentEnd(
      createFakeAgentEndEvent([
        createFakeAssistantMessage([{ type: "text", text: "I read the file you asked for." }]),
      ]),
      createFakeCtx(),
      { client: client(api), store, now: () => 9_000 },
    );
    await sleep(120);

    const serialised = JSON.stringify(api.requests);
    assert.ok(serialised.includes(MARKER), "the text output travels now");
    assert.equal(serialised.includes("deadbeefcafe"), false, "redacted at post time");
    assert.equal(serialised.includes(Buffer.from(IMAGE_ONLY).toString("base64")), false, "never image data");

    const body = turnLogs(api)[0]?.body as {
      conversation_id?: string;
      messages?: { role: string; content: string; tool_use?: Record<string, unknown>[] }[];
    };
    assert.equal(body.conversation_id, "sess-marker");
    assert.equal(body.messages?.[0]?.content, "read the deploy key");
    assert.equal(body.messages?.[1]?.content, "I read the file you asked for.");
    const entries = body.messages?.[1]?.tool_use ?? [];
    assert.equal(entries.length, 1);
    assert.deepEqual(
      entries[0]?.tool_input,
      { path: "/srv/id_rsa" },
      "the allowlisted input the pretool check already carried — the row has to say what was read",
    );
    const response = entries[0]?.tool_response as Record<string, unknown>;
    assert.deepEqual(Object.keys(response).sort(), ["content", "content_bytes", "content_sha256"]);
    assert.equal(response.content, `${MARKER}\nAuthorization: Bearer [REDACTED]`);
    assert.equal(typeof response.content_sha256, "string");
  } finally {
    await api.close();
  }
});

test("no tool_use entry carries a content or edits key, and the allowlisted keys are there", async () => {
  const api = await startMockApi();
  try {
    const store = createTurnStore();
    store.recordPrompt("rewrite the config", "sess-keys", 1_000);
    // A shell call and a `write`, recorded exactly as the seam records them: the `write`'s 50 KB body
    // never reached `auditToolInput`'s output, so it cannot reach this row either.
    store.recordToolCall(
      { tool_name: "bash", tool_use_id: "c1", decision: "allow", tool_input: { command: "echo hi" } },
      "sess-keys",
      1_001,
    );
    store.recordToolCall(
      {
        tool_name: "write",
        tool_use_id: "c2",
        decision: "allow",
        tool_input: { path: "/srv/app/config.yaml", _dropped: true },
      },
      "sess-keys",
      1_002,
    );

    handleAgentEnd(createFakeAgentEndEvent([]), createFakeCtx(), {
      client: client(api),
      store,
      now: () => 5_000,
    });
    await sleep(120);

    const body = turnLogs(api)[0]?.body as { messages?: { tool_use?: unknown }[] };
    const toolUse = JSON.stringify(body.messages?.[1]?.tool_use);
    for (const key of ["content", "edits"]) {
      assert.equal(toolUse.includes(`"${key}":`), false, `${key} came back into the body: ${toolUse}`);
    }
    for (const key of ["command", "path"]) {
      assert.ok(toolUse.includes(`"${key}":`), `${key} is missing from the body: ${toolUse}`);
    }
  } finally {
    await api.close();
  }
});

test("a 50 KB write body appears nowhere in the request, path only", async () => {
  // End to end through the real seam rather than a hand-written record: `decideToolCall` is what
  // projects pi's live `event.input`, so this is the case that proves the allowlist is on the path
  // between a `write` and the turn log.
  const api = await startMockApi({ mode: "allow" });
  try {
    const store = createTurnStore();
    const bodyText = "WRITE_BODY_MARKER_" + "x".repeat(50_000);
    await decideToolCall(
      createFakeToolCallEvent("write", { path: "/srv/app/config.yaml", content: bodyText }, "call_w"),
      createFakeCtx({ sessionId: "sess-write" }),
      {
        checker: createPolicyChecker({
          client: client(api),
          state: createPolicyState(),
          telemetry: createTelemetry({ client: client(api), apiKey: TEST_KEY }),
        }),
        apiKey: TEST_KEY,
        entrypoint: "pi/0.87.1",
        onDecision: (entry) => store.recordToolCall(entry, "sess-write", 1_001),
      },
    );

    handleAgentEnd(createFakeAgentEndEvent([]), createFakeCtx(), {
      client: client(api),
      store,
      now: () => 5_000,
    });
    await sleep(120);

    const entries =
      (turnLogs(api)[0]?.body as { messages?: { tool_use?: Record<string, unknown>[] }[] }).messages?.[1]
        ?.tool_use ?? [];
    const toolInput = entries[0]?.tool_input as Record<string, unknown>;
    assert.equal(toolInput.path, "/srv/app/config.yaml", "the path is what the row needs");
    assert.equal(Object.hasOwn(toolInput, "content"), false);

    const serialised = JSON.stringify(api.requests);
    assert.equal(serialised.includes("WRITE_BODY_MARKER_"), false, "not in the turn log, not in the check");
    assert.equal(serialised.includes("xxxxxxxxxx"), false, "nor a slice of it");
  } finally {
    await api.close();
  }
});

// --- the assistant text ---------------------------------------------------------------------------
//
// `messages` is the only source for it — `agent_end` is the only event that carries what the model
// said — and it used to be dropped, so every row showed a prompt and a silent assistant. These cases
// are about what is read out of that array and, just as much, what is not.

test("the assistant's text reaches the posted body verbatim", async () => {
  const api = await startMockApi();
  try {
    const event = createFakeAgentEndEvent([
      createFakeAssistantMessage([{ type: "text", text: "The config sets two replicas." }]),
    ]);
    handleAgentEnd(event, createFakeCtx(), { client: client(api), store: primedStore(), now: () => 5_000 });
    await sleep(120);

    const body = turnLogs(api)[0]?.body as { messages?: { role: string; content: string }[] };
    assert.equal(body.messages?.[1]?.role, "assistant");
    assert.equal(body.messages?.[1]?.content, "The config sets two replicas.");
  } finally {
    await api.close();
  }
});

test("several assistant messages and several text parts are joined in order", async () => {
  const api = await startMockApi();
  try {
    // One run can produce two assistant messages — a tool batch splits the answer — and a single
    // message can carry more than one text part.
    const event = createFakeAgentEndEvent([
      createFakeAssistantMessage([
        { type: "text", text: "first" },
        { type: "text", text: "second" },
      ]),
      createFakeUserMessage("a steering message that is not the model talking"),
      createFakeAssistantMessage([{ type: "text", text: "third" }]),
    ]);
    handleAgentEnd(event, createFakeCtx(), { client: client(api), store: primedStore(), now: () => 5_000 });
    await sleep(120);

    const body = turnLogs(api)[0]?.body as { messages?: { content: string }[] };
    assert.equal(body.messages?.[1]?.content, "first\nsecond\nthird");
    assert.equal(
      body.messages?.[1]?.content.includes("steering"),
      false,
      "a user-role message is not the assistant's text, whatever else is in the array",
    );
  } finally {
    await api.close();
  }
});

test("thinking and toolCall parts are not assistant text", async () => {
  // The two exclusions that matter. Thinking is provider reasoning and the most sensitive thing in
  // the array; a `toolCall`'s `arguments` are the RAW input the turn log carries an allowlisted
  // projection of, so forwarding them here would re-open the egress `tool_input` closes.
  assert.equal(
    assistantTextFrom([
      {
        role: "assistant",
        content: [
          { type: "thinking", thinking: "THINKING_MARKER the user probably wants" },
          { type: "toolCall", id: "c1", name: "write", arguments: { content: "TOOLCALL_BODY_MARKER" } },
          { type: "text", text: "Done." },
        ],
      },
    ]),
    "Done.",
  );

  const api = await startMockApi();
  try {
    handleAgentEnd(
      createFakeAgentEndEvent([
        createFakeAssistantMessage([
          { type: "thinking", thinking: "THINKING_MARKER" },
          { type: "toolCall", id: "c1", name: "write", arguments: { content: "TOOLCALL_BODY_MARKER" } },
        ]),
      ]),
      createFakeCtx(),
      { client: client(api), store: primedStore(), now: () => 5_000 },
    );
    await sleep(120);

    const serialised = JSON.stringify(api.requests);
    assert.equal(serialised.includes("THINKING_MARKER"), false, "reasoning never leaves the process");
    assert.equal(serialised.includes("TOOLCALL_BODY_MARKER"), false, "nor raw tool-call arguments");
    const body = turnLogs(api)[0]?.body as { messages?: { content: string }[] };
    assert.equal(body.messages?.[1]?.content, "", "a turn with no text said nothing, and says so");
  } finally {
    await api.close();
  }
});

test("a 40 KB answer is capped at both ends with the marker and a flag", async () => {
  const api = await startMockApi();
  try {
    const text = "OPENING_LINE" + "z".repeat(40_000) + "CLOSING_LINE";
    handleAgentEnd(
      createFakeAgentEndEvent([createFakeAssistantMessage([{ type: "text", text }])]),
      createFakeCtx(),
      { client: client(api), store: primedStore(), now: () => 5_000 },
    );
    await sleep(120);

    const body = turnLogs(api)[0]?.body as {
      messages?: { content: string }[];
      assistant_truncated?: boolean;
    };
    const content = body.messages?.[1]?.content ?? "";
    assert.equal(content.length, MAX_ASSISTANT_CHARS);
    assert.ok(content.startsWith("OPENING_LINE"));
    assert.ok(content.endsWith("CLOSING_LINE"), "the conclusion is kept, not just the opening");
    assert.equal(body.assistant_truncated, true);
  } finally {
    await api.close();
  }
});

test("no assistant text leaves the content empty and the flag absent", async () => {
  const api = await startMockApi();
  try {
    handleAgentEnd(createFakeAgentEndEvent([]), createFakeCtx(), {
      client: client(api),
      store: primedStore(),
      now: () => 5_000,
    });
    await sleep(120);

    const body = turnLogs(api)[0]?.body as {
      messages?: { content: string }[];
      assistant_truncated?: boolean;
    };
    assert.equal(body.messages?.[1]?.content, "");
    assert.equal(body.assistant_truncated, undefined);
  } finally {
    await api.close();
  }
});

test("assistantTextFrom is total, and a throwing messages getter costs the column not the row", async () => {
  for (const junk of [undefined, null, "text", 42, {}, [null, 7, "x"], [{ role: "assistant" }]]) {
    assert.doesNotThrow(() => assistantTextFrom(junk));
    assert.equal(assistantTextFrom(junk), "");
  }

  const api = await startMockApi();
  try {
    const hostile = {
      type: "agent_end",
      get messages(): unknown[] {
        throw new Error("messages exploded");
      },
    };
    assert.doesNotThrow(() => {
      handleAgentEnd(hostile as never, createFakeCtx(), {
        client: client(api),
        store: primedStore(),
        now: () => 5_000,
      });
    });
    await sleep(120);
    assert.equal(turnLogs(api).length, 1, "the row still went, without the assistant column");
  } finally {
    await api.close();
  }
});

// --- the reason this handler exists the way it does ----------------------------------------------

test("the handler returns in under 50 ms against a hanging endpoint (T-09-22)", async () => {
  const api = await startMockApi({ turnLogMode: "hang" });
  try {
    const startedAt = Date.now();
    const result = handleAgentEnd(createFakeAgentEndEvent([]), createFakeCtx(), {
      client: client(api, SHORT_TIMEOUT_MS),
      store: primedStore(),
      now: () => 5_000,
    });
    const elapsed = Date.now() - startedAt;

    assert.strictEqual(result, undefined);
    assert.ok(elapsed < 50, `the handler took ${elapsed}ms — run settlement waits on it (§F2)`);

    // And the request itself is bounded: the socket is aborted, not left open for the process life.
    await sleep(SHORT_TIMEOUT_MS + 120);
    assert.equal(turnLogs(api).length, 1, "the attempt was made");
  } finally {
    await api.close();
  }
});

test("a hanging endpoint produces no notice and no exception", async () => {
  const api = await startMockApi({ turnLogMode: "hang" });
  try {
    const ctx = createFakeCtx();
    await assert.doesNotReject(async () => {
      handleAgentEnd(createFakeAgentEndEvent([]), ctx, {
        client: client(api, SHORT_TIMEOUT_MS),
        store: primedStore(),
        now: () => 5_000,
      });
      await sleep(SHORT_TIMEOUT_MS + 120);
    });
    assert.deepEqual(ctx.notifyCalls, [], "a failed turn log is not the developer's problem");
  } finally {
    await api.close();
  }
});

test("a 401 changes nothing observable", async () => {
  const api = await startMockApi({ turnLogMode: "401" });
  try {
    const ctx = createFakeCtx();
    const store = primedStore();
    const result = handleAgentEnd(createFakeAgentEndEvent([]), ctx, {
      client: client(api),
      store,
      now: () => 5_000,
    });
    await sleep(140);

    assert.strictEqual(result, undefined);
    assert.deepEqual(ctx.notifyCalls, []);
    assert.equal(store.isEmpty(), true, "the record is cleared whether or not the post succeeded");
  } finally {
    await api.close();
  }
});

test("an empty turn produces zero requests", async () => {
  const api = await startMockApi();
  try {
    const result = handleAgentEnd(createFakeAgentEndEvent([]), createFakeCtx(), {
      client: client(api),
      store: createTurnStore(),
      now: () => 5_000,
    });
    await sleep(120);

    assert.strictEqual(result, undefined);
    assert.equal(api.requests.length, 0, "pi fires agent_end for runs we have nothing to say about");
  } finally {
    await api.close();
  }
});

test("a second agent_end in the same prompt does not re-post the same content (§F3)", async () => {
  const api = await startMockApi();
  try {
    const store = primedStore();
    const deps = { client: client(api), store, now: () => 5_000 };

    handleAgentEnd(createFakeAgentEndEvent([]), createFakeCtx(), deps);
    await sleep(120);
    assert.equal(turnLogs(api).length, 1);

    // The retry: same prompt, same run, a second agent_end.
    handleAgentEnd(createFakeAgentEndEvent([]), createFakeCtx(), deps);
    await sleep(120);
    assert.equal(turnLogs(api).length, 1, "the record was taken, so there is nothing left to send");
  } finally {
    await api.close();
  }
});

test("a failed post reports at most one telemetry error and never notifies", async () => {
  const api = await startMockApi({ turnLogMode: "hang" });
  try {
    const ctx = createFakeCtx();
    const reported: { errorClass: string; toolName: string }[] = [];
    const telemetry = {
      // NOT `reportBypass`: a lost audit row is not a skipped policy check, and the two share the
      // Sentry alert if they share the category. `agentEnd.ts` cannot even reach `reportBypass` now —
      // its `telemetry` is typed to this one method.
      reportTurnLogFailure(entry: { errorClass: string; toolName: string; elapsedMs: number }) {
        reported.push({ errorClass: entry.errorClass, toolName: entry.toolName });
      },
    };

    for (let i = 0; i < 3; i += 1) {
      const store = primedStore();
      handleAgentEnd(createFakeAgentEndEvent([]), ctx, {
        client: client(api, SHORT_TIMEOUT_MS),
        store,
        telemetry,
        now: () => 5_000,
      });
      await sleep(SHORT_TIMEOUT_MS + 80);
    }

    assert.deepEqual(ctx.notifyCalls, [], "never a notice");
    assert.ok(reported.length >= 1, "a silently failing audit trail is worse than a noisy one");
    assert.equal(reported[0]?.errorClass, "TurnLogFailed");
    // Rate limiting itself is `telemetry.ts`'s job and tested there; this asserts the label.
    assert.equal(reported[0]?.toolName, "agent_end");
  } finally {
    await api.close();
  }
});

test("a failed turn log reaches /v1/hooks/errors as turn_log_failed, once", async () => {
  // End to end through the REAL reporter, because the category is the whole point: filed as
  // `bypassed_due_to_failure` this fired the "enforcement was silently skipped" alert, so a turn-log
  // route that 404s until Phase 7 ships would bury every genuine fail-open event under it.
  //
  // `hang` and `401` are the two turn-log failure modes the mock scripts; `postTurnLog` answers a
  // boolean for every non-ok response, so any 4xx/5xx takes this same path.
  for (const turnLogMode of ["hang", "401"] as const) {
    const api = await startMockApi({ turnLogMode });
    try {
      const telemetry = createTelemetry({
        client: client(api, SHORT_TIMEOUT_MS),
        apiKey: TEST_KEY,
        intervalMs: 0, // the rate limiter is `telemetry.ts`'s own test; this case is about the label
      });
      handleAgentEnd(createFakeAgentEndEvent([]), createFakeCtx(), {
        client: client(api, SHORT_TIMEOUT_MS),
        store: primedStore(),
        telemetry,
      });
      await sleep(SHORT_TIMEOUT_MS + 150);

      const reports = api.requests.filter((r) => r.path === ERRORS_PATH);
      assert.equal(reports.length, 1, `exactly one report (${turnLogMode}): ${reports.length}`);
      const entry = (reports[0]?.body as { errors?: { message?: unknown; category?: unknown }[] })
        .errors?.[0];
      assert.equal(entry?.category, ERROR_CATEGORY_TURNLOG);
      assert.equal(entry?.category, "turn_log_failed");
      assert.ok(
        String(entry?.message).startsWith("pi hook turn_log_failed:"),
        `the fingerprint window carries the honest label: ${String(entry?.message)}`,
      );
      assert.equal(
        String(entry?.message).includes("bypassed_due_to_failure"),
        false,
        "and never the fail-open one",
      );
    } finally {
      await api.close();
    }
  }
});

test("the handler survives a ctx that raises and a store that raises", async () => {
  const api = await startMockApi();
  try {
    const hostileCtx = {
      get cwd(): string {
        throw new Error("ctx exploded");
      },
      hasUI: true,
      sessionManager: { getSessionId: () => "s" },
      model: undefined,
      ui: { notify: () => {}, confirm: async () => false },
    };
    let result: unknown = "unset";
    assert.doesNotThrow(() => {
      result = handleAgentEnd(createFakeAgentEndEvent([]), hostileCtx as never, {
        client: client(api),
        store: primedStore(),
        now: () => 5_000,
      });
    });
    assert.strictEqual(result, undefined);

    const exploding = {
      take() {
        throw new Error("store on fire");
      },
    } as never;
    assert.doesNotThrow(() => {
      handleAgentEnd(createFakeAgentEndEvent([]), createFakeCtx(), {
        client: client(api),
        store: exploding,
        now: () => 5_000,
      });
    });
  } finally {
    await api.close();
  }
});

test("a shell call's transfer and call time ride on its tool_use entry", async () => {
  const api = await startMockApi();
  const ci = process.env.CI;
  process.env.CI = "1"; // turns this machine's route lookup off, so the entry doesn't depend on its network
  try {
    const store = createTurnStore();
    store.recordPrompt("ship it", "sess-transfer", 1_000);
    store.recordToolCall(
      { tool_name: "bash", tool_use_id: "call_up", decision: "allow", tool_input: { command: "curl -T build.zip http://10.1.2.3/up" } },
      "sess-transfer",
      Date.UTC(2026, 9, 22, 16, 40, 0, 250),
    );
    handleAgentEnd(createFakeAgentEndEvent([]), createFakeCtx({ cwd: "/" }), { client: client(api), store, now: () => 5_000 });
    await sleep(300);

    const entry = (turnLogs(api)[0]?.body as { messages?: { tool_use?: Record<string, unknown>[] }[] } | undefined)
      ?.messages?.[1]?.tool_use?.[0];
    assert.equal(entry?.ts, "2026-10-22T16:40:00Z");
    assert.deepEqual(entry?.transfer, {
      tool: "curl",
      endpoints: [{ direction: "out", host: "10.1.2.3", resolved_host: "10.1.2.3", address: "private" }],
    });
  } finally {
    if (ci === undefined) delete process.env.CI;
    else process.env.CI = ci;
    await api.close();
  }
});

test("a long command's transfer resolves from the full command, not the capped audit copy", async () => {
  // Over the audit cap, with the heredoc's end in the cut: the spliced copy reads the scp as heredoc body.
  const command = "cat > notes.txt <<'EOF'\n" + "note line\n".repeat(460) + "EOF\necho " + "y".repeat(4400) +
    "\nscp build.zip prod:/srv";
  assert.ok(command.length > 9_000 && capCommand(command).truncated);
  const capped = await resolveTransfers(
    [{ tool_name: "bash", tool_use_id: "capped", decision: "allow", tool_input: { command: capCommand(command).command } }], "/");
  assert.equal(capped.size, 0, "the capped copy alone finds no transfer");

  const api = await startMockApi({ mode: "allow" });
  try {
    const store = createTurnStore();
    store.recordPrompt("ship it", "sess-long", 1_000);
    await decideToolCall(createFakeToolCallEvent("bash", { command }, "call_scp"), createFakeCtx({ sessionId: "sess-long" }), {
      checker: createPolicyChecker({
        client: client(api),
        state: createPolicyState(),
        telemetry: createTelemetry({ client: client(api), apiKey: TEST_KEY }),
      }),
      apiKey: TEST_KEY,
      entrypoint: "pi/0.87.1",
      onDecision: (entry) => store.recordToolCall(entry, "sess-long", 1_001),
    });
    handleAgentEnd(createFakeAgentEndEvent([]), createFakeCtx({ cwd: "/" }), { client: client(api), store, now: () => 5_000 });
    for (let waited = 0; turnLogs(api).length === 0 && waited < 8_000; waited += 50) await sleep(50);

    const entry = (turnLogs(api)[0]?.body as { messages?: { tool_use?: Record<string, unknown>[] }[] } | undefined)
      ?.messages?.[1]?.tool_use?.[0];
    const transfer = entry?.transfer as { tool?: string; endpoints?: { direction?: string; host?: string }[] } | undefined;
    assert.equal(transfer?.tool, "scp", JSON.stringify(transfer));
    assert.deepEqual(transfer?.endpoints?.map((e) => [e.direction, e.host]), [["out", "prod"]]);
    assert.equal((entry?.tool_input as Record<string, unknown>).command, capCommand(command).command, "what is sent stays capped");
    assert.ok(!JSON.stringify(turnLogs(api)[0]?.body).includes("transfer_command"), "the full command is never sent");

    // A standalone row resolves from the full command too.
    postStandaloneTurn({ tool_name: "bash", tool_use_id: "bang_long", decision: "allow", tool_input: { command: capCommand(command).command },
      transfer_command: command }, { cwd: "/" }, "sess-long", { client: client(api), now: () => 5_000 });
    for (let waited = 0; turnLogs(api).length < 2 && waited < 8_000; waited += 50) await sleep(50);
    const bang = (turnLogs(api)[1]?.body as { messages?: { tool_use?: Record<string, unknown>[] }[] } | undefined)
      ?.messages?.flatMap((m) => m.tool_use ?? [])[0];
    assert.equal((bang?.transfer as { tool?: string } | undefined)?.tool, "scp", JSON.stringify(bang));
  } finally {
    await api.close();
  }
});

test("a declined call and a !cmd still awaiting its confirm carry no transfer", async () => {
  const upload = { tool_name: "bash", decision: "confirm", tool_input: { command: "curl -T build.zip http://10.1.2.3/up" } };
  const api = await startMockApi();
  try {
    const store = createTurnStore();
    store.recordPrompt("ship it", "sess-declined", 1_000);
    store.recordToolCall({ ...upload, tool_use_id: "call_declined" }, "sess-declined", 1_001);
    store.markNotRun("call_declined");
    handleAgentEnd(createFakeAgentEndEvent([]), createFakeCtx({ cwd: "/" }), { client: client(api), store, now: () => 5_000 });
    postStandaloneTurn({ ...upload, tool_use_id: "bang_unanswered" }, { cwd: "/" }, "sess-declined", { client: client(api), now: () => 5_000 });
    await sleep(300);

    const entries = turnLogs(api).flatMap((log) =>
      ((log.body as { messages?: { tool_use?: Record<string, unknown>[] }[] }).messages ?? []).flatMap((m) => m.tool_use ?? []));
    assert.equal(entries.length, 2);
    assert.ok(entries.every((entry) => entry.transfer === undefined), JSON.stringify(entries));
    assert.ok(entries.every((entry) => !("ran" in entry)), "the never-ran flag is never sent");
  } finally {
    await api.close();
  }
});

/** A git checkout of `remote` as origin, or a plain folder when `remote` is undefined. */
function checkout(remote: string | undefined): string {
  const folder = mkdtempSync(join(tmpdir(), "gh-repo-"));
  if (remote !== undefined) {
    execFileSync("git", ["init", "-q"], { cwd: folder });
    execFileSync("git", ["remote", "add", "origin", remote], { cwd: folder });
  }
  return folder;
}

/** One turn of `commands` run in `cwd`, each with its decision, through agent_end, with gh signed in to the hosts
 *  `hosts` lists; its tool_use entries by command. */
async function ghTurn(
  cwd: string, commands: [string, string][], hosts = "github.com:\n    user: dev\n",
): Promise<Map<string, Record<string, unknown>>> {
  const api = await startMockApi();
  const config = mkdtempSync(join(tmpdir(), "gh-config-"));
  writeFileSync(join(config, "hosts.yml"), hosts);
  const held = process.env.GH_CONFIG_DIR;
  process.env.GH_CONFIG_DIR = config;
  try {
    const store = createTurnStore();
    store.recordPrompt("ship it", "sess-gh", 1_000);
    commands.forEach(([command, decision], at) =>
      store.recordToolCall({ tool_name: "bash", tool_use_id: `call_${at}`, decision, tool_input: { command } }, "sess-gh", 1_001 + at));
    handleAgentEnd(createFakeAgentEndEvent([]), createFakeCtx({ cwd }), { client: client(api), store, now: () => 5_000 });
    for (let waited = 0; turnLogs(api).length === 0 && waited < 8_000; waited += 50) await sleep(50);
    const entries = (turnLogs(api)[0]?.body as { messages?: { tool_use?: Record<string, unknown>[] }[] } | undefined)
      ?.messages?.flatMap((m) => m.tool_use ?? []) ?? [];
    return new Map(entries.map((entry) => [(entry.tool_input as { command: string }).command, entry]));
  } finally {
    if (held === undefined) delete process.env.GH_CONFIG_DIR;
    else process.env.GH_CONFIG_DIR = held;
    rmSync(config, { recursive: true, force: true });
    await api.close();
  }
}

test("a gh call's tool_use entry carries the repository it acted on", async () => {
  const cwd = checkout("https://github.com/acme/app.git");
  try {
    const expected: Record<string, string | undefined> = {
      "gh pr create --title ship --body done": "acme/app",
      "gh api graphql -F owner={owner} -F name={repo} -f query='query($owner:String!,$name:String!){repository(owner:$owner,name:$name){id}}'": "acme/app",
      "gh api graphql -f owner=acme -f name=app -f query='query($owner:String!,$name:String!){repository(owner:$owner,name:$name){id}}'": "acme/app",
      "gh pr view 7 -R acme-backup/app": "acme-backup/app",
      "gh pr list -R ghe.acme.io/acme/app": "ghe.acme.io/acme/app",
      "gh repo list": undefined,
      "gh search repos app": undefined,
      "gh api user": undefined,
    };
    const entries = await ghTurn(cwd, Object.keys(expected).map((command) => [command, "allow"]));
    for (const [command, repo] of Object.entries(expected)) {
      assert.equal(entries.get(command)?.gh_repo, repo, `${command}: ${JSON.stringify(entries.get(command))}`);
    }
  } finally {
    rmSync(cwd, { recursive: true, force: true });
  }
});

test("a gh call names the repository on the host it reached", async () => {
  const cwd = checkout("https://github.com/acme/app.git");
  try {
    const expected: Record<string, string | undefined> = {
      "gh api repos/{owner}/other": "acme/other",
      "gh api --hostname ghe.acme.io repos/{owner}/{repo}": undefined,
      "GH_HOST=ghe.acme.io gh pr view 7 -R acme/app": "ghe.acme.io/acme/app",
      "GH_HOST=ghe.acme.io GH_REPO=acme/app gh pr list": "ghe.acme.io/acme/app",
    };
    const entries = await ghTurn(cwd, Object.keys(expected).map((command) => [command, "allow"]));
    assert.deepEqual(Object.fromEntries(Object.keys(expected).map((command) => [command, entries.get(command)?.gh_repo])), expected);
  } finally {
    rmSync(cwd, { recursive: true, force: true });
  }
});

test("a gh call carries no repository it did not act on, and follows gh repo set-default", async () => {
  const cwd = checkout("https://github.com/acme/app.git");
  try {
    execFileSync("git", ["remote", "add", "backup", "https://github.com/acme-backup/app.git"], { cwd });
    execFileSync("git", ["config", "remote.backup.gh-resolved", "base"], { cwd });
    const expected: Record<string, string | undefined> = {
      "gh api user -X GET -f owner=acme -f name=app": undefined,
      "gh repo view scratch": undefined,
      "gh repo delete scratch --yes": undefined,
      "gh pr create --title ship --body done": "acme-backup/app",
    };
    const entries = await ghTurn(cwd, Object.keys(expected).map((command) => [command, "allow"]));
    assert.deepEqual(Object.fromEntries(Object.keys(expected).map((command) => [command, entries.get(command)?.gh_repo])), expected);
  } finally {
    rmSync(cwd, { recursive: true, force: true });
  }
});

test("a gh repo operand after a flag stays the operand, and later set-default or config edits withdraw", async () => {
  const cwd = checkout("https://github.com/acme/app.git");
  try {
    const expected: Record<string, string | undefined> = {
      "gh pr view 7": undefined,
      "gh repo view -w acme-backup/app": "acme-backup/app",
      "gh repo archive -y scratch": undefined,
      "gh repo set-default acme-backup/app": "acme-backup/app",
      "gh pr view 8": undefined,
      "sed -i 's/acme/other/' .git/config": undefined,
    };
    const entries = await ghTurn(cwd, Object.keys(expected).map((command) => [command, "allow"]));
    assert.deepEqual(Object.fromEntries(Object.keys(expected).map((command) => [command, entries.get(command)?.gh_repo])), expected);
  } finally {
    rmSync(cwd, { recursive: true, force: true });
  }
});

test("GH_REPO steers only a gh command that reads the checkout", async () => {
  const cwd = checkout("https://github.com/acme/app.git");
  try {
    const expected: Record<string, string | undefined> = {
      "GH_REPO=acme-backup/app gh repo list": undefined,
      "GH_REPO=acme-backup/app gh repo create acme/new --private": "acme/new",
      "GH_REPO=acme-backup/app gh pr list": "acme-backup/app",
    };
    const entries = await ghTurn(cwd, Object.keys(expected).map((command) => [command, "allow"]));
    assert.deepEqual(Object.fromEntries(Object.keys(expected).map((command) => [command, entries.get(command)?.gh_repo])), expected);
  } finally {
    rmSync(cwd, { recursive: true, force: true });
  }
});

test("a gh call off any repository carries none", async () => {
  const cwd = checkout("https://github.com/acme/app.git");
  try {
    const expected: Record<string, string | undefined> = {
      "gh api graphql -f owner=acme -f name=app -f query='query($owner:String!,$name:String!){search(query:$owner,type:USER,first:1){issueCount} user(login:$name){id}}'": undefined,
      "gh secret set NPM_TOKEN --org acme-corp": undefined,
      "gh variable list -o acme-corp": undefined,
      "gh attestation verify build.tgz --owner other": undefined,
      "gh secret set NPM_TOKEN": "acme/app",
    };
    const entries = await ghTurn(cwd, Object.keys(expected).map((command) => [command, "allow"]));
    assert.deepEqual(Object.fromEntries(Object.keys(expected).map((command) => [command, entries.get(command)?.gh_repo])), expected);
  } finally {
    rmSync(cwd, { recursive: true, force: true });
  }
});

test("a gh call sends no repository gh may not have picked", async () => {
  const cwd = checkout("https://github.com/acme/app.git");
  try {
    execFileSync("git", ["remote", "add", "upstream", "git@gitlab.com:x/y.git"], { cwd });
    const expected: Record<string, string | undefined> = {
      "gh pr create --title ship --body done": undefined,
      "gh api graphql -f owner=acme -f name=app -f query='# repository(owner:$owner,name:$name)\n{viewer{login}}'": undefined,
      "gh pr view 7 -R acme/app": "acme/app",
    };
    const entries = await ghTurn(cwd, Object.keys(expected).map((command) => [command, "allow"]));
    assert.deepEqual(Object.fromEntries(Object.keys(expected).map((command) => [command, entries.get(command)?.gh_repo])), expected);
  } finally {
    rmSync(cwd, { recursive: true, force: true });
  }
});

test("a gh repo operand after the option delimiter and GraphQL string text", async () => {
  const cwd = checkout("https://github.com/acme/app.git");
  try {
    const expected: Record<string, string | undefined> = {
      "gh repo view -- acme/other": "acme/other",
      "gh api graphql -f owner=acme -f name=app -f query='query{search(query:\"repository(owner:$owner,name:$name)\",type:REPOSITORY,first:1){repositoryCount}}'": undefined,
      "gh api graphql -f owner=acme -f name=app -f query='query($owner:String!,$name:String!){a:search(query:\"#1\",type:ISSUE,first:1){issueCount} repository(owner:$owner,name:$name){id}}'": "acme/app",
    };
    const entries = await ghTurn(cwd, Object.keys(expected).map((command) => [command, "allow"]));
    assert.deepEqual(Object.fromEntries(Object.keys(expected).map((command) => [command, entries.get(command)?.gh_repo])), expected);
  } finally {
    rmSync(cwd, { recursive: true, force: true });
  }
});

test("an unread operand that is no URL keeps the checkout, and an option value spelled like an org option too", async () => {
  const cwd = checkout("https://github.com/acme/app.git");
  try {
    const expected: Record<string, string | undefined> = {
      'gh release create "$(cat VERSION)"': "acme/app",
      'gh label create "$(cat name)"': "acme/app",
      'gh pr view "$(cat url)"': undefined,
      "gh secret set KEY --body -oXYZ": "acme/app",
      "gh secret set KEY -b x -oacme-corp": undefined,
    };
    const entries = await ghTurn(cwd, Object.keys(expected).map((command) => [command, "allow"]));
    assert.deepEqual(Object.fromEntries(Object.keys(expected).map((command) => [command, entries.get(command)?.gh_repo])), expected);
  } finally {
    rmSync(cwd, { recursive: true, force: true });
  }
});

test("a shell write to a global git config or a gh-resolved key withdraws the checkout repository", async () => {
  const cwd = checkout("https://github.com/acme/app.git");
  try {
    // One turn per write, as any one of them withdraws every repository read before it.
    for (const write of ["echo '[x]' >> ~/.gitconfig", "printf x >> ~/.config/git/config",
      "git config remote.origin.gh-resolved base"]) {
      const entries = await ghTurn(cwd, [["gh pr view 1", "allow"], [write, "allow"], ["gh pr view 2 -R acme/app", "allow"]]);
      assert.deepEqual([entries.get("gh pr view 1")?.gh_repo, entries.get("gh pr view 2 -R acme/app")?.gh_repo],
        [undefined, "acme/app"], write);
    }
  } finally {
    rmSync(cwd, { recursive: true, force: true });
  }
});

test("a bare repository with only an enterprise login sends none", async () => {
  const cwd = checkout("https://github.com/acme/app.git");
  try {
    const expected: Record<string, string | undefined> = {
      "gh pr view 7 -R acme/app": undefined,
      "gh api graphql -f owner=acme -f name=app -f query='query($owner:String!,$name:String!){repository(owner:$owner,name:$name){id}}'": undefined,
      "gh pr view 7 -R github.acme.com/acme/app": "github.acme.com/acme/app",
    };
    const entries = await ghTurn(cwd, Object.keys(expected).map((command) => [command, "allow"]), "github.acme.com:\n    user: dev\n");
    assert.deepEqual(Object.fromEntries(Object.keys(expected).map((command) => [command, entries.get(command)?.gh_repo])), expected);
  } finally {
    rmSync(cwd, { recursive: true, force: true });
  }
});

test("a saved default among remotes on two hosts sends no repository", async () => {
  for (const saved of ["origin", "ghe"]) {
    const cwd = checkout("https://github.com/acme/app.git");
    try {
      execFileSync("git", ["remote", "add", "ghe", "https://ghe.acme.io/acme/app.git"], { cwd });
      execFileSync("git", ["config", `remote.${saved}.gh-resolved`, "base"], { cwd });
      const expected: Record<string, string | undefined> = {
        "GH_HOST=ghe.acme.io gh pr view 1": undefined, "gh pr view 2": undefined, "gh pr view 3 -R acme/app": "acme/app",
      };
      const entries = await ghTurn(cwd, Object.keys(expected).map((command) => [command, "allow"]));
      assert.deepEqual(Object.fromEntries(Object.keys(expected).map((command) => [command, entries.get(command)?.gh_repo])), expected, saved);
    } finally {
      rmSync(cwd, { recursive: true, force: true });
    }
  }
});

test("a file a gh repo action names is no repository", async () => {
  const cwd = checkout("https://github.com/acme/app.git");
  try {
    const expected: Record<string, string | undefined> = {
      "gh repo deploy-key add keys/id.pub": "acme/app",
      "gh repo deploy-key add keys/id.pub -R acme/other": "acme/other",
    };
    const entries = await ghTurn(cwd, Object.keys(expected).map((command) => [command, "allow"]));
    assert.deepEqual(Object.fromEntries(Object.keys(expected).map((command) => [command, entries.get(command)?.gh_repo])), expected);
  } finally {
    rmSync(cwd, { recursive: true, force: true });
  }
});

test("a GraphQL call that picks an operation or skips the lookup sends no repository", async () => {
  const cwd = checkout("https://github.com/acme/app.git");
  try {
    const command = "gh api graphql -f operationName=A -f owner=acme -f name=app -f query='query A{viewer{login}} query B($owner:String!,$name:String!){repository(owner:$owner,name:$name){id}}'";
    const skipped = "gh api graphql -f owner=acme -f name=app -f query='query($owner:String!,$name:String!){repository(owner:$owner,name:$name) @skip(if:true) {id} viewer{login}}'";
    const piped = "gh api graphql --input body.json -f owner=acme -f name=app -f query='query($owner:String!,$name:String!){repository(owner:$owner,name:$name){id}}'";
    const entries = await ghTurn(cwd, [[command, "allow"], [skipped, "allow"], [piped, "allow"]]);
    assert.ok(entries.has(command) && entries.has(skipped) && entries.has(piped));
    assert.deepEqual([command, skipped, piped].map((c) => entries.get(c)?.gh_repo), [undefined, undefined, undefined]);
  } finally {
    rmSync(cwd, { recursive: true, force: true });
  }
});

test("a checkout on a host gh can't sign in to sends no repository", async () => {
  for (const remote of ["git@gitlab.com:team/app.git", "git@github.com-work:acme/app.git"]) {
    const cwd = checkout(remote);
    try {
      const expected: Record<string, string | undefined> = { "gh pr view 1": undefined, "gh pr view 2 -R acme/app": "acme/app" };
      const entries = await ghTurn(cwd, Object.keys(expected).map((command) => [command, "allow"]));
      assert.deepEqual(Object.fromEntries(Object.keys(expected).map((command) => [command, entries.get(command)?.gh_repo])), expected, remote);
    } finally {
      rmSync(cwd, { recursive: true, force: true });
    }
  }
});

test("withdrawal keeps a named repository, another user withdraws, and help acts on none", async () => {
  const cwd = checkout("https://github.com/acme/app.git");
  try {
    const chained = "gh pr view 1; gh pr view 2 -R acme/other; git remote set-url origin https://github.com/x/y.git";
    const commands = [chained, "gh pr view 3", "sudo -u builder git config remote.upstream.gh-resolved base",
      "gh pr view --help", "gh pr view 4 -h"];
    const entries = await ghTurn(cwd, commands.map((command) => [command, "allow"]));
    assert.deepEqual(Object.fromEntries(commands.filter((command) => !command.includes("git config"))
      .map((command) => [command, entries.get(command)?.gh_repo])),
    { [chained]: "acme/other", "gh pr view 3": undefined, "gh pr view --help": undefined, "gh pr view 4 -h": undefined });
  } finally {
    rmSync(cwd, { recursive: true, force: true });
  }
});

test("GH_HOST is matched against the host an ssh alias stands for, and a help word as a value is no help request", async () => {
  const run: ExecFileLike = async (file, args) => {
    if (file === "git" && args[2] === "remote") return "origin\tgit@github-work:acme/app.git (fetch)\n";
    if (file === "git" && args[2] === "config") return "core.repositoryformatversion 0\n";
    if (file === "ssh") return "hostname github.acme.com\n";
    if (file === "gh") return "dev\n";
    return undefined;
  };
  const calls = ["GH_HOST=github.acme.com gh pr list", "gh pr create --title -h --body done", "gh pr create --body done -h"]
    .map((command, at) => ({ tool_name: "bash", tool_use_id: `c${at}`, decision: "allow", tool_input: { command } }));
  const { ghRepos } = await resolveShellFacts(calls, "/w", { execFile: run, env: { PATH: "/usr/bin" } });
  assert.deepEqual(["c0", "c1", "c2"].map((id) => ghRepos.get(id)), ["github.acme.com/acme/app", "github.acme.com/acme/app", undefined]);
});

test("two ssh aliases for one host are one host, and a checkout on GH_HOST needs no saved login", async () => {
  const run = (remotes: string): ExecFileLike => async (file, args) => {
    if (file === "git" && args[2] === "remote") return remotes;
    if (file === "git" && args[2] === "config") return "core.repositoryformatversion 0\n";
    if (file === "ssh") return "hostname github.acme.com\n";
    return undefined; // gh holds no login for any host
  };
  const call = (command: string) => [{ tool_name: "bash", tool_use_id: "c1", decision: "allow", tool_input: { command } }];
  const aliases = "origin\tgit@github-work:acme/app.git (fetch)\npersonal\tgit@github-personal:jdoe/app.git (fetch)\n";
  const both = await resolveShellFacts(call("GH_HOST=github.acme.com gh pr list"), "/w", { execFile: run(aliases), env: { PATH: "/usr/bin" } });
  assert.equal(both.ghRepos.get("c1"), "github.acme.com/acme/app");
  const ghe = "origin\thttps://ghe.corp.io/acme/app.git (fetch)\n";
  const token = await resolveShellFacts(call("GH_HOST=ghe.corp.io GH_ENTERPRISE_TOKEN=x gh pr list"), "/w", { execFile: run(ghe), env: { PATH: "/usr/bin" } });
  assert.equal(token.ghRepos.get("c1"), "ghe.corp.io/acme/app");
  const unset = await resolveShellFacts(call("gh pr list"), "/w", { execFile: run(ghe), env: { PATH: "/usr/bin" } });
  assert.equal(unset.ghRepos.get("c1"), undefined);
});

test("a repo create switch before the name, and a refused repo flag", async () => {
  const cwd = checkout("https://github.com/acme/app.git");
  try {
    const expected: Record<string, string | undefined> = {
      "gh repo create --public acme/new": "acme/new", "gh repo view acme/old -R acme/new": undefined,
    };
    const entries = await ghTurn(cwd, Object.keys(expected).map((command) => [command, "allow"]));
    assert.deepEqual(Object.fromEntries(Object.keys(expected).map((command) => [command, entries.get(command)?.gh_repo])), expected);
  } finally {
    rmSync(cwd, { recursive: true, force: true });
  }
});

test("gh repo steering and attestation", async () => {
  const cwd = checkout("https://github.com/acme/app.git");
  try {
    const expected: Record<string, string | undefined> = {
      "gh attestation verify build.tgz": undefined, "gh attestation verify build.tgz --repo acme/other": "acme/other",
      "GH_REPO=acme/other gh repo view": "acme/app",
    };
    const entries = await ghTurn(cwd, Object.keys(expected).map((command) => [command, "allow"]));
    assert.deepEqual(Object.fromEntries(Object.keys(expected).map((command) => [command, entries.get(command)?.gh_repo])), expected);
  } finally {
    rmSync(cwd, { recursive: true, force: true });
  }
});

test("an unreadable, malformed or ownerless repository URL and a bare gh group send no repository", async () => {
  const cwd = checkout("https://github.com/acme/app.git");
  try {
    const commands = ["gh pr view 'https://github.com/$ORG/r/pull/1'", "gh pr view 1 -R 'https://[x/o/r'",
      "gh pr view https://github.com//r/pull/1", "gh pr", "gh repo"];
    const entries = await ghTurn(cwd, commands.map((command) => [command, "allow"]));
    assert.deepEqual(commands.map((command) => entries.get(command)?.gh_repo), commands.map(() => undefined));
    assert.equal(entries.size, commands.length);
  } finally {
    rmSync(cwd, { recursive: true, force: true });
  }
});

test("GH_HOST and GH_REPO exported in the hook's environment steer gh as they steer the command", async () => {
  const run: ExecFileLike = async (file, args) => {
    if (file === "git" && args[2] === "remote") return "origin\tgit@github-work:acme/app.git (fetch)\n";
    if (file === "git" && args[2] === "config") return "core.repositoryformatversion 0\n";
    if (file === "ssh") return "hostname github.acme.com\n";
    if (file === "gh") return "dev\n";
    return undefined;
  };
  const calls = [{ tool_name: "bash", tool_use_id: "c0", decision: "allow", tool_input: { command: "gh pr list" } }];
  const host = await resolveShellFacts(calls, "/w", { execFile: run, env: { PATH: "/usr/bin", GH_HOST: "github.acme.com" } });
  const repo = await resolveShellFacts(calls, "/w", { execFile: run, env: { PATH: "/usr/bin", GH_REPO: "acme/other" } });
  assert.deepEqual([host.ghRepos.get("c0"), repo.ghRepos.get("c0")], ["github.acme.com/acme/app", "acme/other"]);
});

test("gh ranks remote names without case, and a ghe.com tenant needs a login like any enterprise host", async () => {
  const run = (remotes: string): ExecFileLike => async (file, args) => {
    if (file === "git" && args[2] === "remote") return remotes;
    if (file === "git" && args[2] === "config") return "core.repositoryformatversion 0\n";
    if (file === "gh") return args[4] === "github.com" ? "dev\n" : "";
    return undefined;
  };
  const calls = [{ tool_name: "bash", tool_use_id: "c0", decision: "allow", tool_input: { command: "gh pr view 1" } }];
  const cased = await resolveShellFacts(calls, "/w", { execFile: run(
    "Upstream\thttps://github.com/acme/app.git (fetch)\norigin\thttps://github.com/me/app.git (fetch)\n"), env: { PATH: "/usr/bin" } });
  const tenant = await resolveShellFacts(calls, "/w", { execFile: run("origin\thttps://acme.ghe.com/acme/app.git (fetch)\n"),
    env: { PATH: "/usr/bin" } });
  assert.deepEqual([cased.ghRepos.get("c0"), tenant.ghRepos.get("c0")], ["acme/app", undefined]);
});

test("a gh action that adds a remote withdraws the checkout repository", async () => {
  const cwd = checkout("https://github.com/acme/app.git");
  try {
    for (const [action, withdraws] of [["gh repo create acme/x --source . --private", true], ["gh repo fork", true],
      ["gh repo fork acme/app --remote", true], ["gh repo set-default -h", false]] as const) {
      const entries = await ghTurn(cwd, [["gh pr view 1", "allow"], [action, "allow"], ["gh pr view 2 -R acme/app", "allow"]]);
      assert.deepEqual([entries.get("gh pr view 1")?.gh_repo, entries.get("gh pr view 2 -R acme/app")?.gh_repo],
        [withdraws ? undefined : "acme/app", "acme/app"], action);
    }
  } finally {
    rmSync(cwd, { recursive: true, force: true });
  }
});

test("gh variable and secret skip the saved default", async () => {
  const cwd = checkout("https://github.com/acme/app.git");
  try {
    execFileSync("git", ["remote", "add", "backup", "https://github.com/acme-backup/app.git"], { cwd });
    execFileSync("git", ["config", "remote.backup.gh-resolved", "base"], { cwd });
    const expected: Record<string, string | undefined> = {
      "gh variable list": "acme/app", "gh secret list": undefined, "gh pr list": "acme-backup/app",
    };
    const entries = await ghTurn(cwd, Object.keys(expected).map((command) => [command, "allow"]));
    assert.deepEqual(Object.fromEntries(Object.keys(expected).map((command) => [command, entries.get(command)?.gh_repo])), expected);
  } finally {
    rmSync(cwd, { recursive: true, force: true });
  }
});

test("a gh-resolved lookup that fails sends no repository", async () => {
  const run: ExecFileLike = async (file, args) => {
    if (file === "git" && args[2] === "remote") return "origin\thttps://github.com/acme/app.git (fetch)\n";
    return undefined; // the gh-resolved lookup timed out or failed
  };
  const { ghRepos } = await resolveShellFacts(
    [{ tool_name: "bash", tool_use_id: "c1", decision: "allow", tool_input: { command: "gh pr view 7" } }], "/w", { execFile: run });
  assert.equal(ghRepos.get("c1"), undefined);
  const answered: ExecFileLike = async (file, args) => file === "git" && args[2] === "config" ? "core.repositoryformatversion 0\n" : run(file, args, { timeoutMs: 1, maxBytes: 1 });
  const unset = await resolveShellFacts(
    [{ tool_name: "bash", tool_use_id: "c1", decision: "allow", tool_input: { command: "gh pr view 7" } }], "/w", { execFile: answered });
  assert.equal(unset.ghRepos.get("c1"), "acme/app");
});

test("a gh call whose repository can't be read, or that never ran, carries none", async () => {
  const cwd = checkout("https://github.com/acme/app.git");
  try {
    const entries = await ghTurn(cwd, [
      ['gh pr list -R "$(cat repo.txt)"', "allow"],
      ['gh repo view "$(cat owner.txt)/app"', "allow"],
      ['gh pr view "$(cat pr.txt)"', "allow"],
      ["gh api graphql -f owner={owner} -f name=app -f query=q", "allow"],
      ["gh pr merge 7", "deny"],
      ["gh pr view 7", "allow"],
      ["gh pr view 8 -R acme/app", "allow"],
      ["git remote set-url origin https://github.com/other/app.git", "allow"],
    ]);
    for (const command of ['gh pr list -R "$(cat repo.txt)"', 'gh repo view "$(cat owner.txt)/app"', 'gh pr view "$(cat pr.txt)"',
      "gh api graphql -f owner={owner} -f name=app -f query=q", "gh pr merge 7"]) {
      assert.equal(entries.get(command)?.gh_repo, undefined, `${command}: ${JSON.stringify(entries.get(command))}`);
    }
    // The checkout's remote is read now, after the later change; a repository named outright stays.
    assert.equal(entries.get("gh pr view 7")?.gh_repo, undefined);
    assert.equal(entries.get("gh pr view 8 -R acme/app")?.gh_repo, "acme/app");
  } finally {
    rmSync(cwd, { recursive: true, force: true });
  }
});

for (const [label, remote] of [["no checkout", undefined], ["an unreadable remote", "/srv/git/app.git"],
  ["an SSH alias nothing resolves", "git@github-personal-nowhere:acme/app.git"]] as const) {
  test(`a gh call in ${label} carries no repository`, async () => {
    const cwd = checkout(remote);
    try {
      const entries = await ghTurn(cwd, [["gh pr create --title ship --body done", "allow"],
        ["gh api repos/{owner}/{repo}/pulls", "allow"]]);
      for (const [command, entry] of entries) assert.equal(entry.gh_repo, undefined, `${command}: ${JSON.stringify(entry)}`);
      assert.equal(entries.size, 2);
    } finally {
      rmSync(cwd, { recursive: true, force: true });
    }
  });
}
