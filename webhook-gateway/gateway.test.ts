import { createHmac } from "node:crypto";
import { mkdtempSync, readFileSync, existsSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import assert from "node:assert/strict";
import { handle, verifySignature } from "./gateway.ts";

const secret = "demo-carrier-a-secret";
const body = Buffer.from(JSON.stringify({ tracking: "T1", code: "DL", ts: "2026-12-08T12:00:00-05:00" }));
const sig = createHmac("sha256", secret).update(body).digest("hex");

test("accepts a correctly signed body and queues it", () => {
  const q = join(mkdtempSync(join(tmpdir(), "gw-")), "q.jsonl");
  assert.deepEqual(handle(body, sig, secret, q), { ok: true });
  const line = JSON.parse(readFileSync(q, "utf8").trim());
  assert.equal(Buffer.from(line.body_b64, "base64").toString(), body.toString());
});

test("rejects missing, malformed and wrong signatures without queueing", () => {
  const q = join(mkdtempSync(join(tmpdir(), "gw-")), "q.jsonl");
  for (const s of [undefined, "zz", "00".repeat(32)]) {
    const v = handle(body, s, secret, q);
    assert.equal(v.ok, false);
  }
  assert.equal(existsSync(q), false);
});

test("rejects oversized bodies and invalid JSON", () => {
  const q = join(mkdtempSync(join(tmpdir(), "gw-")), "q.jsonl");
  const big = Buffer.alloc(300 * 1024, 97);
  assert.equal((handle(big, "00", secret, q) as { status: number }).status, 413);
  const notJson = Buffer.from("not json");
  const s2 = createHmac("sha256", secret).update(notJson).digest("hex");
  assert.equal((handle(notJson, s2, secret, q) as { status: number }).status, 400);
});

test("signature check is over raw bytes, so re-serialized JSON fails", () => {
  const reserialized = Buffer.from(JSON.stringify(JSON.parse(body.toString()), null, 2));
  assert.equal(verifySignature(reserialized, sig, secret).ok, false);
});
