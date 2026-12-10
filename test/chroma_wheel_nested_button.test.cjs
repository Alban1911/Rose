// ROSE-ChromaWheel must not fight itself over its button when the carousel
// item holds the thumbnail wrapper that has it (issue #617): the item took the
// wrapper's button for its own and removed it at each scan, the wrapper made
// it again, ~150 times a second, and the champion select stopped drawing.
//   node --test test/chroma_wheel_nested_button.test.cjs
"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const PLUGIN = path.join(__dirname, "..", "Pengu Loader", "plugins", "ROSE-ChromaWheel", "index.js");
const source = fs.readFileSync(PLUGIN, "utf8").replace(/\r\n/g, "\n");

// A top-level declaration of the plugin, by its name, up to the next one
function declaration(start) {
  const at = source.indexOf(start);
  assert.ok(at >= 0, `${start} is in the plugin`);
  const end = source.indexOf("\n  }\n", at);
  return source.slice(at, end + 4);
}

class Element {
  constructor(...classes) {
    this.classList = new Set(classes);
    this.classList.contains = this.classList.has;
    this.children = [];
    this.parent = null;
  }
  appendChild(child) { child.parent = this; this.children.push(child); return child; }
  remove() {
    if (this.parent) this.parent.children = this.parent.children.filter((c) => c !== this);
    this.parent = null;
  }
  querySelector(selector) {  // ".class", anywhere below
    const name = selector.slice(1);
    for (const child of this.children) {
      if (child.classList.has(name)) return child;
      const deeper = child.querySelector(selector);
      if (deeper) return deeper;
    }
    return null;
  }
  get className() { return [...this.classList].join(" "); }
  set className(value) { value.split(" ").forEach((c) => this.classList.add(c)); }
}

function plugin() {
  let created = 0;
  const context = {
    Date, WeakMap, Set, Map, Number, Array, Boolean, String,
    BUTTON_CLASS: "lu-chroma-button", HOL_SKIN_IDS: new Set(), championLocked: true,
    skinMonitorState: { skinId: null, hasChromas: false }, championSkinCache: new Map(),
    pendingChampionRequests: new Set(), log: { debug() {}, info() {}, warn() {} },
    emitBridgeLog() {}, getCachedSkinData: () => null, getSkinIdFromContext: () => null,
    getNumericId: (v) => (v == null || !Number.isFinite(Number(v)) ? null : Number(v)),
    hasConfirmedLockedSkinState: () => true, hasKnownChromas: () => false,
    getChampionIdFromContext: () => null, fetchChampionSkinData: async () => null,
    getSkinOffset: () => null, updateButtonVisibility() {},
    createFakeButton: () => { created += 1; return new Element("lu-chroma-button"); },
  };
  context.BUTTON_SELECTOR = `.${context.BUTTON_CLASS}`;
  vm.createContext(context);
  vm.runInContext([
    declaration("  function ownButton("),
    "  const BUTTON_RECREATE_MS = 400;\n  const buttonCreatedAt = new WeakMap();\n",
    declaration("  function isCurrentSkinItem("),
    declaration("  function ensureFakeButton("),
    "this.ensureFakeButton = ensureFakeButton;",
  ].join("\n"), context);
  return { ensure: context.ensureFakeButton, created: () => created };
}

test("a carousel item leaves the button of the wrapper inside it alone", () => {
  const { ensure, created } = plugin();
  const item = new Element("skin-selection-item");
  const wrapper = item.appendChild(new Element("thumbnail-wrapper", "active-skin"));
  for (let scan = 0; scan < 20; scan += 1) {
    ensure(item);  // as scanSkinSelection does: the carousel items, then the wrappers
    ensure(wrapper);
  }
  assert.equal(created(), 1);
  assert.ok(wrapper.querySelector(".lu-chroma-button"));
});

test("a button something else keeps removing is not made again at once", () => {
  const { ensure, created } = plugin();
  const wrapper = new Element("thumbnail-wrapper", "active-skin");
  for (let scan = 0; scan < 20; scan += 1) {
    ensure(wrapper);
    wrapper.children = [];  // the page drew the wrapper again, without it
  }
  assert.equal(created(), 1);
});
