import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";

const source = readFileSync("mission_control/web/app.js", "utf8");
const classList = { add() {}, remove() {}, toggle() {} };
const element = {
  addEventListener() {}, classList, content: "live", insertAdjacentHTML() {},
  setAttribute() {}, textContent: "", innerHTML: "",
};
const context = {
  Date, Intl, Promise, console,
  document: {addEventListener() {}, body: {contains: () => true},
    querySelector: () => element, querySelectorAll: () => [], visibilityState: "hidden"},
  fetch: () => new Promise(() => {}),
  setInterval() {}, window: {confirm: () => true},
};
context.globalThis = context;
vm.createContext(context);
vm.runInContext(`${source}\n;globalThis.syncTest = {formatSyncBytes,
  render(value) { syncMetrics = value; renderSyncMetrics(); return app.innerHTML; }};`, context);
const {syncTest} = context;

test("decimal byte size formatting uses readable units and rounds at boundaries", () => {
  assert.equal(syncTest.formatSyncBytes(null), "—");
  assert.equal(syncTest.formatSyncBytes(0), "0 B");
  assert.equal(syncTest.formatSyncBytes(999), "999 B");
  assert.equal(syncTest.formatSyncBytes(1500), "1.5 KB");
  assert.equal(syncTest.formatSyncBytes(999950), "1 MB");
  assert.equal(syncTest.formatSyncBytes(12490000), "12.5 MB");
  assert.equal(syncTest.formatSyncBytes(16702955362), "16.7 GB");
  assert.equal(syncTest.formatSyncBytes(1050000000000), "1.1 TB");
});

test("sync card displays rounded size with exact byte tooltip", () => {
  const html = syncTest.render({status:"ok", generated_at:"2026-12-28T21:00:00Z",
    sources:[{id:"camera-a",label:"Camera A",status:"idle",files:12,bytes:16702955362},
      {id:"b-camera",label:"Camera B",status:"never-seen",files:0,bytes:0},
      {id:"c-camera",label:"Camera C",status:"unknown",files:null,bytes:null},
      {id:"pat-accepted",label:"Pat archived originals",status:"idle",files:3,bytes:null}],
    history:[], jobs:[]});
  assert.match(html, /title="16,702,955,362 bytes">16\.7 GB<\/dd>/);
  assert.match(html, /title="0 bytes">0 B<\/dd>/);
  assert.match(html, /<dt>Size<\/dt><dd>—<\/dd>/);
  assert.match(html, /immutable archive, not locked phone photos or proof of a Restic backup/);
  assert.match(html, /<details class="sync-info"><summary aria-label="About sync metrics"/);
  assert.match(html, /class="sync-info-content"/);
  assert.match(html, /Waiting for first upload/);
  assert.match(html, /Not checked recently/);
  assert.doesNotMatch(html, /<p class="muted-copy">File counts are current receipts/);
});
