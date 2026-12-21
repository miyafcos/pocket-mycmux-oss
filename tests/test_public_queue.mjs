import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";

const source = readFileSync(new URL("../web/app.js", import.meta.url), "utf8");
function declaration(name) {
  const start = source.indexOf("function " + name + "(");
  const end = source.indexOf("\n}", start);
  assert.ok(start >= 0 && end > start, name);
  return source.slice(start, end + 2);
}
const code = ["reconcileOptimistic", "talkEventKeys", "numericCursor",
  "validCursorWatermark", "reservationStatusKey"].map(declaration).join("\n");

for (const [status, cursor, retained] of [
  ["pending", "2", 1], ["delivering", "2", 1], ["failed", "2", 1],
  ["delivered", "1", 1], ["delivered", "2", 0],
]) {
  const message = { agy: true, reservationId: "r", localId: "l", text: "sample", cursorWatermark: 1 };
  const sandbox = {
    claimedTalkEvents: new Map(), optimisticMessages: new Map(),
    messagesFor: () => [message], findLane: () => null,
  };
  vm.runInNewContext(code, sandbox);
  sandbox.reconcileOptimistic("session", [{ role: "user", text: "sample", cursor }], [{ id: "r", status }]);
  assert.equal(sandbox.optimisticMessages.get("session").length, retained, status + "/" + cursor);
  assert.equal(sandbox.claimedTalkEvents.get("session").size, 1 - retained);
}
console.log("PASS: 5 queued message cases");
