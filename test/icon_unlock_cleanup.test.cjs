// ROSE-IconUnlock must not leave an interval, MutationObserver or <style> tag
// behind each time a new icon is picked: run with
//   node --test test/icon_unlock_cleanup.test.cjs
// ROSE_ICON_UNLOCK_PLUGIN=<path> runs it against another copy of the plugin.
"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const PLUGIN = process.env.ROSE_ICON_UNLOCK_PLUGIN ||
  path.join(__dirname, "..", "Pengu Loader", "plugins", "ROSE-IconUnlock", "index.js");

function makeElement() {
  const el = {
    _removed: false,
    style: {},
    dataset: {},
    classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
    children: [],
    set textContent(v) { this._textContent = v; },
    get textContent() { return this._textContent; },
    appendChild(child) { el.children.push(child); return child; },
    append(...kids) { el.children.push(...kids); },
    remove() { el._removed = true; },
    addEventListener() {},
    removeEventListener() {},
    setAttribute() {},
    matches: () => false,
    querySelector: () => null,
    querySelectorAll: () => [],
  };
  return el;
}

test("re-picking an icon leaves no interval, observer or style tag behind", async () => {
  const createdElements = [];
  const intervals = new Set();
  const observers = [];
  const loadHandlers = [];
  let nextTimerId = 1;
  let storedIconId = null;

  const document = {
    head: makeElement(),
    body: makeElement(),
    readyState: "complete",
    createElement() {
      const el = makeElement();
      createdElements.push(el);
      return el;
    },
    getElementById(id) {
      return createdElements.find((el) => el.id === id && !el._removed) || null;
    },
    querySelector: () => null, // the icon editor screen is never open in this test
    querySelectorAll: () => [],
    addEventListener() {},
    removeEventListener() {},
  };

  const context = {
    document,
    console: { info() {}, warn() {}, error() {}, log() {} },
    MutationObserver: class {
      constructor(cb) { this.cb = cb; this.disconnected = false; observers.push(this); }
      observe() {}
      disconnect() { this.disconnected = true; }
    },
    setInterval(fn) { const id = nextTimerId++; intervals.add(id); return id; },
    clearInterval(id) { intervals.delete(id); },
    setTimeout(_fn) { return nextTimerId++; }, // the periodic/delayed re-applies never fire here
    clearTimeout() {},
    fetch: () => Promise.reject(new Error("no Rose client in tests")),
  };
  context.window = {
    DataStore: {
      async get() { return storedIconId; },
      async set(_key, value) { storedIconId = value; },
    },
    addEventListener(type, fn) { if (type === "load") loadHandlers.push(fn); },
  };
  vm.createContext(context);
  vm.runInContext(fs.readFileSync(PLUGIN, "utf8"), context, { filename: PLUGIN });

  assert.equal(loadHandlers.length, 1, "plugin registers exactly one load handler");
  loadHandlers[0]();
  await new Promise((resolve) => setTimeout(resolve, 0));

  assert.ok(context.window.RoseIconUnlock, "plugin constructed itself on load");
  const instance = context.window.RoseIconUnlock;

  // Only the editor-button watcher interval runs before any icon is picked
  assert.equal(intervals.size, 1, "just the button watcher's interval so far");
  assert.equal(observers.length, 0);
  assert.equal(document.getElementById("rose.icon-unlock-style"), null);

  // Pick an icon: the watcher interval keeps running, plus one re-apply
  // interval and one observer for the override itself
  await context.window.DataStore.set("rose.icon-unlock.selected-icon", 4568);
  await instance.applySavedIcon();
  assert.equal(intervals.size, 2, "button watcher + one re-apply interval");
  assert.equal(observers.filter((o) => !o.disconnected).length, 1, "one live observer after the first pick");
  const firstStyle = document.getElementById("rose.icon-unlock-style");
  assert.ok(firstStyle, "style tag added after the first pick");
  assert.match(firstStyle.textContent, /profile-icons\/4568\.jpg/);

  // Pick a different icon: the old re-apply interval/observer/style must be
  // gone, not just added to - never two of each running at once.
  await context.window.DataStore.set("rose.icon-unlock.selected-icon", 29);
  await instance.applySavedIcon();
  assert.equal(intervals.size, 2, "still just button watcher + one re-apply interval");
  assert.equal(observers.filter((o) => !o.disconnected).length, 1, "still only one live observer");
  assert.equal(firstStyle._removed, true, "the first style tag was removed, not left behind");
  const secondStyle = document.getElementById("rose.icon-unlock-style");
  assert.match(secondStyle.textContent, /profile-icons\/29\.jpg/);
});
