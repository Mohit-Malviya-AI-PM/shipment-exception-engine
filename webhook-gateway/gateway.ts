// Webhook gateway: the edge that carriers call. It verifies the HMAC over the raw body,
// answers 2xx fast, and appends the verified payload to a queue file for the Python
// pipeline to consume. Duplicates are fine here; the pipeline's idempotency key absorbs them.
import { createHmac, timingSafeEqual } from "node:crypto";
import { appendFileSync } from "node:fs";
import { createServer, type IncomingMessage, type ServerResponse } from "node:http";

export type Verdict = { ok: true } | { ok: false; status: number; reason: string };

export function verifySignature(rawBody: Buffer, signatureHex: string | undefined, secret: string): Verdict {
  if (!signatureHex) return { ok: false, status: 401, reason: "missing signature" };
  const expected = createHmac("sha256", secret).update(rawBody).digest();
  let given: Buffer;
  try {
    given = Buffer.from(signatureHex, "hex");
  } catch {
    return { ok: false, status: 401, reason: "malformed signature" };
  }
  if (given.length !== expected.length || !timingSafeEqual(given, expected)) {
    return { ok: false, status: 401, reason: "signature mismatch" };
  }
  return { ok: true };
}

export function handle(raw: Buffer, signature: string | undefined, secret: string, queuePath: string): Verdict {
  const MAX_BYTES = 256 * 1024;
  if (raw.length > MAX_BYTES) return { ok: false, status: 413, reason: "body too large" };
  const v = verifySignature(raw, signature, secret);
  if (!v.ok) return v;
  try {
    JSON.parse(raw.toString("utf8"));
  } catch {
    return { ok: false, status: 400, reason: "invalid JSON" };
  }
  // Store the raw verified bytes (base64) so the Python side can re-verify and reprocess later.
  appendFileSync(queuePath, JSON.stringify({ received_at: new Date().toISOString(),
    signature, body_b64: raw.toString("base64") }) + "\n");
  return { ok: true };
}

export function start(port: number, secret: string, queuePath: string) {
  return createServer((req: IncomingMessage, res: ServerResponse) => {
    if (req.method !== "POST" || req.url !== "/webhooks/carrier-a") {
      res.writeHead(404).end();
      return;
    }
    const chunks: Buffer[] = [];
    req.on("data", (c: Buffer) => chunks.push(c));
    req.on("end", () => {
      const v = handle(Buffer.concat(chunks), req.headers["x-signature"] as string | undefined, secret, queuePath);
      if (v.ok) res.writeHead(202).end("accepted");
      else res.writeHead(v.status).end(v.reason);
    });
  }).listen(port);
}

if (process.argv[1]?.endsWith("gateway.ts")) {
  const secret = process.env.CARRIER_A_SECRET;
  if (!secret) throw new Error("CARRIER_A_SECRET is not set: refusing to start without a signing secret");
  start(Number(process.env.PORT ?? 8787), secret, process.env.QUEUE_PATH ?? "queue.jsonl");
  console.log("webhook gateway listening");
}
