import assert from "node:assert/strict";
import test from "node:test";
import { normalizeCallerPhone, normalizeOriginalPhone } from "./phone.mjs";

test("normalizes US and international numbers", () => {
  assert.equal(normalizeCallerPhone("(202) 555-0123"), "12025550123");
  assert.equal(normalizeCallerPhone("+1 (202) 555-0123"), "12025550123");
  assert.equal(normalizeCallerPhone("+44 20 7946 0958"), "442079460958");
  assert.equal(normalizeCallerPhone("442079460958"), "442079460958");
  assert.equal(normalizeCallerPhone("+1234567"), "1234567");
});

test("rejects malformed or ambiguous numbers", () => {
  for (const phone of ["", "abc2025550123", "1234567", "0123456789", "+01234567", "+1+2025550123", "+1234567890123456"]) {
    assert.throws(() => normalizeCallerPhone(phone), Error);
  }
});

test("preserves original stored keys when editing and retrying", () => {
  assert.equal(normalizeOriginalPhone(""), "");
  assert.equal(normalizeOriginalPhone("+1 (202) 555-0123"), "12025550123");
  assert.equal(normalizeOriginalPhone("202-555-0123"), "2025550123");
  assert.equal(normalizeCallerPhone("202-555-0123", "2025550123"), "2025550123");
  assert.equal(normalizeCallerPhone("+1 202 555 0123", "2025550123"), "12025550123");
  assert.throws(() => normalizeOriginalPhone("short"), Error);
});
