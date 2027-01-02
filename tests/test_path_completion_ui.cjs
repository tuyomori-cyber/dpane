const assert = require("assert");
const fs = require("fs");
const vm = require("vm");

class Element {
  constructor(tag = "div") {
    const customProperties = new Map();
    this.tag = tag; this.children = []; this.events = {}; this.dataset = {}; this.style = new Proxy({
      setProperty(name, value) { customProperties.set(name, value); },
      getPropertyValue(name) { return customProperties.get(name) || ""; }
    }, { set(target, name, value) { if (String(name).startsWith("--")) throw new Error("Use setProperty for custom CSS properties"); target[name] = value; return true; } });
    this.hidden = false;
    this.value = ""; this.selectionStart = this.selectionEnd = 0; this.className = ""; this.attributes = {};
    const classes = new Set();
    this.classList = {
      toggle(name, force) { const enabled = force === undefined ? !classes.has(name) : force; if (enabled) classes.add(name); else classes.delete(name); return enabled; },
      add(...names) { names.forEach(name => classes.add(name)); }, remove(...names) { names.forEach(name => classes.delete(name)); },
      contains(name) { return classes.has(name); }
    };
  }
  set innerHTML(value) {
    this.parts = {};
    for (const name of ["path", "status", "status-row", "selected-name", "entry-list", "up", "back", "close-pane", "minimize-pane", "maximize-pane", "split-horizontal", "split-vertical", "entry-icon", "entry-name", "toggle-times", "bookmark-toggle", "pane-title"]) {
      if (value.includes(name)) { this.parts[name] = new Element(); this.parts[name].parent = this; }
    }
  }
  querySelector(selector) { return this.parts?.[selector === "summary" ? selector : selector.slice(1)] || this.children.find(child => selector === "button" ? child.tag === "button" : child.className === selector.slice(1)) || null; }
  querySelectorAll(selector) {
    if (selector === ".split-horizontal, .split-vertical") return [this.parts?.["split-horizontal"], this.parts?.["split-vertical"]].filter(Boolean);
    return selector === "button" ? this.children : this.children.filter(child => child.className === selector.slice(1));
  }
  append(...items) { for (const item of items) { item.parent = this; this.children.push(item); } }
  replaceChildren(...items) { this.children = []; this.append(...items); }
  remove() { if (this.parent) this.parent.children = this.parent.children.filter(item => item !== this); }
  contains(node) { return this === node || this.children.some(child => child.contains(node)); }
  addEventListener(name, fn) { (this.events[name] ||= []).push(fn); }
  setAttribute(name, value) { this.attributes[name] = value; }
  setPointerCapture(pointerId) { this.pointerId = pointerId; }
  hasPointerCapture(pointerId) { return this.pointerId === pointerId; }
  releasePointerCapture(pointerId) { if (this.pointerId === pointerId) this.pointerId = null; }
  focus() { document.activeElement = this; }
  scrollIntoView() {}
  getBoundingClientRect() { return { left: 0, bottom: 20, width: 200 }; }
  setSelectionRange(start, end) { this.selectionStart = start; this.selectionEnd = end; }
  closest(selector) { let node = this; while (node) { if (selector === "#workspace" && node === workspace) return node; if (selector === "#external-sidebar" && node === ids["#external-sidebar"]) return node; if (selector === ".entry" && node.className === "entry") return node; node = node.parent; } return null; }
  fire(name, props = {}) {
    const event = { target: this, key: "", preventDefault() { this.prevented = true; }, stopImmediatePropagation() { this.stopped = true; }, ...props };
    for (const fn of this.events[name] || []) { fn(event); if (event.stopped) break; }
    return event;
  }
}

const workspace = new Element("main");
const ids = { "#workspace": workspace, "#external-sidebar": new Element(), "#sidebar-resizer": new Element(), "#add-normal-pane": new Element(), "#open-sidebar-normal": new Element(), "#toggle-external-sidebar": new Element(), "#ui-scale": new Element(), "#ui-scale-value": new Element(), "#show-hidden-entries": new Element(), "#show-shortcut-hints": new Element(), "#show-all-errors": new Element(), "#startup-pane-count": new Element(), "#max-visible-panes": new Element(), "#pane-bar": new Element(), "#error-log-button": new Element(), "#error-log-panel": new Element(), "#minimized-button": new Element(), "#minimized-list": new Element(), ".view-menu": new Element(), ".help-menu": new Element(), ".settings-menu": new Element(), "#reset-keybindings": new Element(), "#shortcut-menu-key": new Element(), "#shortcut-page": new Element(), "#open-shortcuts": new Element(), "#close-shortcuts": new Element(), "#bookmark-menu-button": new Element(), "#bookmark-popup": new Element() };
ids[".pane-bar-row"] = new Element();
ids["#open-trash"] = new Element();
ids["#external-sidebar"].hidden = true;
ids["#bookmark-popup"].hidden = true;
ids["#minimized-list"].hidden = true;
ids["#error-log-panel"].hidden = true;
ids["#show-hidden-entries"].checked = true;
ids["#show-shortcut-hints"].checked = true;
ids["#show-all-errors"].checked = false;
ids["#ui-scale"].value = "100";
ids["#startup-pane-count"].value = "3";
ids["#max-visible-panes"].value = "0";
ids["#shortcut-page"].hidden = true;
const document = { body: new Element("body"), activeElement: null, events: {}, readyState: "loading", pointTarget: null, querySelector: id => ids[id], querySelectorAll: () => [], createElement: tag => new Element(tag), elementFromPoint() { return this.pointTarget; }, addEventListener(name, fn) { (this.events[name] ||= []).push(fn); } };
document.createTextNode = text => { const node = new Element("text"); node.textContent = text; return node; };
const calls = [], directoryCalls = [], closeCalls = [], scaleCalls = [], operationCalls = [], settingsCalls = [], paintCalls = [], detailCalls = [];
const bookmarkCalls = [], resetCalls = [];
const alerts = [];
const window = { alert: message => alerts.push(message), dpaneKeybindings: { splitRight: "Ctrl+Shift+L", splitDown: "Ctrl+Shift+J", closePane: "Ctrl+Shift+W", toggleTimes: "Ctrl+T", showShortcuts: "Ctrl+K", nextPane: "Ctrl+Tab", previousPane: "Ctrl+Shift+Tab", pane1: "Alt+1", pane2: "Alt+2", pane3: "Alt+3", pane4: "Alt+4", pane5: "Alt+5", pane6: "Alt+6", pane7: "Alt+7", pane8: "Alt+8", chooseApplication: "Ctrl+Shift+O", execute: "Ctrl+Shift+E" }, innerWidth: 1200, innerHeight: 800, events: {}, addEventListener(name, fn) { (this.events[name] ||= []).push(fn); }, webkit: { messageHandlers: { bookmarks: { postMessage: value => bookmarkCalls.push(value) }, directoryListing: { postMessage: value => directoryCalls.push(value) }, pathCompletion: { postMessage: value => calls.push(value) }, closeWindow: { postMessage: value => closeCalls.push(value) }, uiScale: { postMessage: value => scaleCalls.push(value) }, saveViewSettings: { postMessage: value => settingsCalls.push(value) }, fileOperation: { postMessage: value => operationCalls.push(value) }, startupPaint: { postMessage: value => paintCalls.push(value) }, startupDetail: { postMessage: value => detailCalls.push(value) } } } };
const errorLogCalls = [];
const externalCompleteCalls = [];
window.webkit.messageHandlers.externalRequestComplete = { postMessage: value => externalCompleteCalls.push(value) };
const trashCalls = [];
window.webkit.messageHandlers.trashOperation = { postMessage: value => trashCalls.push(value) };
window.webkit.messageHandlers.errorLog = { postMessage: value => errorLogCalls.push(value) };
const openCalls = [];
window.webkit.messageHandlers.resetKeybindings = { postMessage: value => resetCalls.push(value) };
window.webkit.messageHandlers.fileOpen = { postMessage: value => openCalls.push(value) };
const timers = new Map(); let nextTimer = 0;
const setTimeout = fn => { const id = ++nextTimer; timers.set(id, fn); return id; };
const clearTimeout = id => timers.delete(id);
const flush = () => { const pending = [...timers.values()]; timers.clear(); pending.forEach(fn => fn()); };
vm.runInNewContext(fs.readFileSync(process.argv[2], "utf8"), { window, document, performance, setTimeout, clearTimeout, requestAnimationFrame: fn => fn() });
const find = (node, predicate) => [ ...(predicate(node) ? [node] : []), ...node.children.flatMap(child => find(child, predicate)) ];
const pane = find(workspace, node => node.className === "pane")[0];
const input = pane.querySelector(".path");
window.dirGroup.receiveDirectory({ paneId: "1", path: "/home/test", entries: [
  { name: "link", directory: false, icon: "document", isSymlink: true },
  { name: "broken", directory: false, icon: "broken-link", isSymlink: true },
  { name: "unexpected", directory: false, icon: "not-supported" }
] });
const iconEntries = pane.querySelector(".entry-list").children;
assert.equal(iconEntries[0].querySelector(".entry-icon").children[0].className, "symlink-mark");
assert.equal(iconEntries[1].querySelector(".entry-icon").children.length, 0);
const firstName = iconEntries[0].querySelector(".entry-name");
firstName.clientWidth = 40; firstName.scrollWidth = 100;
iconEntries[0].fire("mouseenter");
assert.equal(iconEntries[0].title, "link");
firstName.clientWidth = 100;
iconEntries[0].fire("mousemove");
assert.equal(iconEntries[0].title, "");
iconEntries[0].fire("click");
assert.equal(pane.querySelector(".selected-name").textContent, "link");
iconEntries[1].fire("click", { ctrlKey: true });
assert.equal(pane.querySelector(".selected-name").textContent, "broken");
assert.equal(pane.querySelector(".selected-name").title, "broken");
iconEntries[1].fire("click", { ctrlKey: true });
assert.equal(pane.querySelector(".selected-name").textContent, "link");
pane.querySelector(".status").className = "status error";
pane.querySelector(".status").textContent = "error";
iconEntries[0].fire("click");
assert.equal(pane.querySelector(".status").textContent, "error");
pane.querySelector(".status").className = "status";
pane.querySelector(".entry-list").fire("click", { button: 0 });
assert.equal(pane.querySelector(".selected-name").textContent, "");
input.value = "/home/test";
const firstPathClick = input.fire("pointerdown", { button: 0 });
assert.equal(firstPathClick.prevented, true);
assert.strictEqual(document.activeElement, input);
assert.equal(input.selectionStart, 0);
assert.equal(input.selectionEnd, input.value.length);
const secondPathClick = input.fire("pointerdown", { button: 0 });
assert.equal(secondPathClick.prevented, undefined);
input.focus();
function type(value, cursor = value.length) { input.value = value; input.setSelectionRange(cursor, cursor); input.fire("input"); }
function reply(request, candidates, common, count = candidates.length) { window.dirGroup.receivePathCompletion({ paneId: request.paneId, requestId: request.requestId, candidates, common, count }); }
function dropdown() { return document.body.children.find(node => node.className === "path-completions"); }

type("~/Do"); flush();
const stale = calls.at(-1);
type("~/Doc"); flush();
const current = calls.at(-1);
reply(stale, ["Downloads"], "Downloads");
assert(dropdown().hidden);
reply(current, ["Documents"], "Documents");
assert(!dropdown().hidden);
assert(input.fire("keydown", { key: "Tab" }).prevented);
assert.equal(input.value, "~/Documents/");

type("~/Do"); flush();
reply(calls.at(-1), ["Documents", "Downloads"], "Do");
input.fire("keydown", { key: "ArrowDown" });
assert(input.fire("keydown", { key: "Enter" }).prevented);
assert.equal(input.value, "~/Documents/");

type("~/Do");
assert(input.fire("keydown", { key: "Tab" }).prevented);
const immediate = calls.at(-1);
reply(immediate, ["Documents", "Downloads"], "Do");
assert.equal(input.value, "~/Do");
assert(!dropdown().hidden);
assert(!input.fire("keydown", { key: "Tab", shiftKey: true }).prevented);

type("~/Doc/child", 5); flush();
reply(calls.at(-1), ["Documents"], "Documents");
input.fire("keydown", { key: "Tab" });
assert.equal(input.value, "~/Documents/child");

type("~/Do"); flush();
const beforeBlur = calls.at(-1);
input.fire("blur"); document.activeElement = document.body;
reply(beforeBlur, ["Documents"], "Documents");
assert(dropdown().hidden);

input.focus(); type("~/Doc"); flush();
const beforeEscape = calls.at(-1);
assert(input.fire("keydown", { key: "Escape" }).prevented);
reply(beforeEscape, ["Documents"], "Documents");
assert(dropdown().hidden);

input.focus(); type("~/unfinished");
window.dirGroup.receiveDirectory({ paneId: "1", path: "/home/test", entries: [] });
assert.equal(input.value, "~/unfinished");
assert.strictEqual(document.activeElement, input);
input.fire("keydown", { key: "Enter" });
assert.equal(directoryCalls.at(-1).path, "~/unfinished");
pane.querySelector(".up").fire("click");
assert.equal(directoryCalls.at(-1).path, "/home/test/..");
ids["#ui-scale"].value = "130";
ids["#ui-scale"].fire("input");
assert.equal(document.body.style.getPropertyValue("--ui-scale"), "1.3");
assert.equal(ids["#ui-scale-value"].textContent, "130%");
assert.equal(settingsCalls.at(-1).uiScale, 130);
const scaleList = pane.querySelector(".entry-list");
assert.equal(scaleList.fire("wheel", { ctrlKey: false, deltaY: -1 }).prevented, undefined);
assert.equal(scaleList.fire("wheel", { ctrlKey: true, deltaY: -1 }).prevented, true);
assert.equal(document.body.style.getPropertyValue("--pane-scale"), "1.1");
assert.equal(settingsCalls.at(-1).paneScale, 110);
assert.equal(settingsCalls.at(-1).uiScale, 130);
const otherPane = find(workspace, node => node.className === "pane" && node !== pane)[0];
assert.equal(otherPane.querySelector(".status-row").fire("wheel", { ctrlKey: true, deltaY: 1 }).prevented, true);
assert.equal(settingsCalls.at(-1).paneScale, 100);
for (let i = 0; i < 10; i++) scaleList.fire("wheel", { ctrlKey: true, deltaY: -1 });
assert.equal(settingsCalls.at(-1).paneScale, 150);
for (let i = 0; i < 5; i++) scaleList.fire("wheel", { ctrlKey: true, deltaY: 1 });
assert.equal(settingsCalls.at(-1).paneScale, 100);
ids["#startup-pane-count"].value = "4";
ids["#startup-pane-count"].fire("change");
assert.equal(settingsCalls.at(-1).startupPaneCount, 4);

ids["#open-shortcuts"].fire("click");
assert(!ids["#shortcut-page"].hidden);
ids["#close-shortcuts"].fire("click");
assert(ids["#shortcut-page"].hidden);
const openShortcut = { target: input, key: "k", ctrlKey: true, shiftKey: false, altKey: false, metaKey: false,
  preventDefault() { this.prevented = true; } };
for (const handler of document.events.keydown) handler(openShortcut);
assert(openShortcut.prevented);
assert(!ids["#shortcut-page"].hidden);
const toggleShortcut = { target: ids["#close-shortcuts"], key: "k", ctrlKey: true, preventDefault() { this.prevented = true; } };
for (const handler of document.events.keydown) handler(toggleShortcut);
assert(toggleShortcut.prevented);
assert(ids["#shortcut-page"].hidden);
for (const handler of document.events.keydown) handler(openShortcut);
const closeShortcut = { target: ids["#close-shortcuts"], key: "Escape", preventDefault() { this.prevented = true; } };
for (const handler of document.events.keydown) handler(closeShortcut);
assert(closeShortcut.prevented);
assert(ids["#shortcut-page"].hidden);
ids[".help-menu"].open = true;
ids[".view-menu"].open = true;
ids[".view-menu"].fire("toggle");
assert(!ids[".help-menu"].open);
ids[".view-menu"].open = true;
ids[".help-menu"].open = true;
ids[".help-menu"].fire("toggle");
assert(!ids[".view-menu"].open);
for (const menu of [ids[".settings-menu"], ids[".help-menu"]]) {
  const inside = new Element();
  menu.append(inside);
  menu.open = true;
  for (const handler of document.events.click) handler({ target: inside });
  assert(menu.open);
  for (const handler of document.events.click) handler({ target: workspace });
  assert(!menu.open);
}

window.dirGroup.receiveDirectory({ paneId: "1", path: "/home/test", entries: [
  { name: ".hidden", directory: true, modified: 1700000000 }, { name: ".file", directory: false, modified: null }, { name: "visible", directory: true, modified: 1700000000 }
] });
window.dirGroup.receiveDirectory({ paneId: "2", path: "/home/other", entries: [
  { name: ".second", directory: true }, { name: ".config", directory: false }
] });
const secondPane = find(workspace, node => node.className === "pane" && node.dataset.paneId === "2")[0];
assert.equal(pane.querySelector(".entry-list").children.length, 3);
const entries = pane.querySelector(".entry-list").children;
entries[1].fire("click");
pane.querySelector(".entry-list").fire("contextmenu", { target: entries[1], clientX: 0, clientY: 0 });
const fileMenu = document.body.children.find(node => node.className === "file-menu");
fileMenu.children.find(node => node.dataset.action === "set_default").fire("click");
assert.equal(openCalls.at(-1).setDefault, true);
assert.equal(openCalls.at(-1).path, "/home/test/.file");
const list = pane.querySelector(".entry-list");
list.getBoundingClientRect = () => ({ left: 0, right: 200, top: 0, bottom: 200 });
entries.forEach((entry, index) => { entry.getBoundingClientRect = () => ({ left: 0, right: 200, top: index * 30, bottom: index * 30 + 30 }); });
list.fire("pointerdown", { button: 0, pointerId: 1, clientX: 100, clientY: 120 });
list.fire("pointermove", { pointerId: 1, clientX: 50, clientY: 10 });
assert(document.body.children.some(node => node.className === "selection-box"));
list.fire("pointerup", { pointerId: 1 });
list.fire("click", { button: 0 });
assert(!document.body.children.some(node => node.className === "selection-box"));
pane.fire("pointerdown");
const longPressCopy = { target: pane, key: "c", ctrlKey: true, preventDefault() { this.prevented = true; } };
for (const handler of document.events.keydown) handler(longPressCopy);
assert.deepEqual(operationCalls.at(-1).paths, ["/home/test/.hidden", "/home/test/.file", "/home/test/visible"]);
operationCalls.length = 0;
entries[0].fire("click");
entries[2].fire("click", { ctrlKey: true });
entries[1].fire("click", { shiftKey: true });
const dragData = { values: {}, setData(type, value) { this.values[type] = value; }, setDragImage(image) { this.image = image; } };
entries[1].fire("dragstart", { dataTransfer: dragData });
assert.equal(dragData.effectAllowed, "copy");
assert.equal(dragData.image.className, "entry-icon folder-icon drag-image");
assert(!dragData.image.textContent);
assert.equal(dragData.values["text/uri-list"], "file:///home/test/.file\r\nfile:///home/test/visible");
assert(pane.fire("dragover", { dataTransfer: dragData }).prevented);
assert.equal(dragData.dropEffect, "none");
assert(pane.fire("drop", { dataTransfer: dragData }).prevented);
assert(secondPane.fire("dragover", { dataTransfer: dragData }).prevented);
assert.equal(dragData.dropEffect, "copy");
assert(secondPane.fire("drop", { dataTransfer: dragData }).prevented);
assert.equal(operationCalls.at(-1).action, "drag_copy");
assert.equal(operationCalls.at(-1).paneId, "2");
assert.equal(operationCalls.at(-1).path, "/home/other");
assert.deepEqual(operationCalls.at(-1).paths, ["/home/test/.file", "/home/test/visible"]);
assert(!secondPane.fire("drop", { dataTransfer: dragData }).prevented);
operationCalls.length = 0;
const singleDrag = { values: {}, setData(type, value) { this.values[type] = value; } };
entries[0].fire("pointerdown", { button: 0, pointerId: 5, clientX: 20, clientY: 10 });
flush();
entries[0].fire("dragstart", { dataTransfer: singleDrag });
assert.equal(singleDrag.values["text/uri-list"], "file:///home/test/.hidden");
entries[0].fire("dragend");
assert(!secondPane.fire("dragover", { dataTransfer: singleDrag }).prevented);
entries[1].fire("click");
entries[2].fire("click", { ctrlKey: true });
pane.fire("pointerdown");
const copySelection = { target: pane, key: "c", ctrlKey: true, preventDefault() { this.prevented = true; } };
for (const handler of document.events.keydown) handler(copySelection);
assert(copySelection.prevented);
assert.deepEqual(operationCalls.at(-1).paths, ["/home/test/.file", "/home/test/visible"]);
operationCalls.length = 0;
pane.querySelector(".entry-list").fire("click", { button: 2 });
for (const handler of document.events.keydown) handler(copySelection);
assert.deepEqual(operationCalls.at(-1).paths, ["/home/test/.file", "/home/test/visible"]);
operationCalls.length = 0;
pane.querySelector(".entry-list").fire("click", { button: 0 });
for (const handler of document.events.keydown) handler(copySelection);
assert.equal(operationCalls.length, 0);
entries[1].fire("click");
entries[2].fire("click", { ctrlKey: true });
assert.match(pane.querySelector(".status").textContent, /3 件 · 2 件選択 · ↑↓/);
ids["#show-shortcut-hints"].checked = false;
ids["#show-shortcut-hints"].fire("change");
assert.equal(pane.querySelector(".status").textContent, "3 件 · 2 件選択");
assert.equal(settingsCalls.at(-1).showShortcutHints, false);
assert.doesNotMatch(secondPane.querySelector(".status").textContent, /Ctrl\+Tab/);
window.dirGroup.receiveOpenResult({ paneId: "2", error: "テストエラー" });
entries[0].fire("click");
assert.equal(pane.querySelector(".status").textContent, "3 件 · 1 件選択");
ids["#show-shortcut-hints"].checked = true;
ids["#show-shortcut-hints"].fire("change");
assert.match(pane.querySelector(".status").textContent, /3 件 · 1 件選択 · ↑↓/);
assert.equal(secondPane.querySelector(".status").textContent, "テストエラー");
window.dirGroup.receiveDirectory({ paneId: "2", path: "/home/other", entries: [
  { name: ".second", directory: true }, { name: ".config", directory: false }
] });
assert.match(secondPane.querySelector(".status").textContent, /Ctrl\+Tab/);
entries[0].fire("click");
input.focus();
type("~/editing");
pane.querySelector(".toggle-times").fire("click");
assert.equal(pane.querySelector(".toggle-times").attributes["aria-pressed"], "true");
assert(pane.querySelector(".entry-list").classList.contains("show-modified"));
assert.match(pane.querySelector(".entry-list").children[0].children[0].textContent, /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$/);
assert.equal(pane.querySelector(".entry-list").children[1].children[0].textContent, "—");
assert.equal(secondPane.querySelector(".entry-list").children[0].children.length, 0);
const timeShortcut = { target: input, key: "t", ctrlKey: true, preventDefault() { this.prevented = true; } };
for (const handler of document.events.keydown) handler(timeShortcut);
assert(timeShortcut.prevented);
assert.equal(pane.querySelector(".toggle-times").attributes["aria-pressed"], "false");
assert(!pane.querySelector(".entry-list").classList.contains("show-modified"));
assert.equal(pane.querySelector(".entry-list").children[0].children.length, 0);
assert.strictEqual(document.activeElement, input);
assert.equal(input.value, "~/editing");
const focusedEntry = pane.querySelector(".entry-list").children[0];
focusedEntry.focus();
const focusedTimeShortcut = { target: focusedEntry, key: "t", ctrlKey: true, preventDefault() { this.prevented = true; } };
for (const handler of document.events.keydown) handler(focusedTimeShortcut);
assert.strictEqual(document.activeElement, focusedEntry);
assert.strictEqual(pane.querySelector(".entry-list").children[0], focusedEntry);
input.focus();
for (const handler of document.events.keydown) handler(timeShortcut);
secondPane.querySelector(".toggle-times").fire("click");
window.dirGroup.receiveDirectory({ paneId: "2", path: "/home/other", entries: [
  { name: ".second", directory: true, modified: 1700000000 }, { name: ".config", directory: false }
] });
assert.equal(secondPane.querySelector(".toggle-times").attributes["aria-pressed"], "true");
assert.equal(secondPane.querySelector(".entry-list").children[0].children.length, 1);
pane.querySelector(".entry-list").children[1].fire("click", { ctrlKey: true });
ids["#show-hidden-entries"].checked = false;
ids["#show-hidden-entries"].fire("change");
assert.equal(settingsCalls.at(-1).showHiddenEntries, false);
assert.equal(pane.querySelector(".entry-list").children.length, 1);
assert.equal(pane.querySelector(".entry-list").children[0].querySelector(".entry-name").textContent, "visible");
assert.equal(secondPane.querySelector(".entry-list").children.length, 0);
pane.focus();
const deletion = { target: pane, key: "Delete", preventDefault() { this.prevented = true; } };
for (const handler of document.events.keydown) handler(deletion);
assert(deletion.prevented);
assert.equal(operationCalls.length, 0); // Hidden selected files and folders must not remain selected.
ids["#show-hidden-entries"].checked = true;
ids["#show-hidden-entries"].fire("change");
assert.equal(pane.querySelector(".entry-list").children.length, 3);
assert.equal(secondPane.querySelector(".entry-list").children.length, 2);
input.focus();
const switchPane = { target: input, key: "Tab", ctrlKey: true, preventDefault() { this.prevented = true; } };
for (const handler of document.events.keydown) handler(switchPane);
assert(switchPane.prevented);
assert.equal(document.activeElement.dataset.paneId, "2");
const targetedPane = find(workspace, node => node.className === "pane" && node.dataset.paneId === "1")[0];
window.dirGroup.receiveDirectory({ paneId: "1", path: "/home/test", entries: [
  { name: "a", directory: false }, { name: "b", directory: false }, { name: "c", directory: false },
  { name: "d", directory: false }, { name: "e", directory: false }, { name: "f", directory: false }
] });
const gridEntries = targetedPane.querySelector(".entry-list").children;
[[0, 0], [250, 0], [0, 30], [250, 30], [0, 60], [500, 0]].forEach(([left, top], index) => {
  gridEntries[index].getBoundingClientRect = () => ({ left, right: left + 200, top, bottom: top + 20 });
});
const selectedGridEntry = () => [...gridEntries].find(entry => entry.classList.contains("selected"));
targetedPane.fire("pointerdown");
gridEntries[2].fire("click");
const gridKey = key => {
  const event = { target: targetedPane, key, preventDefault() { this.prevented = true; } };
  for (const handler of document.events.keydown) handler(event);
  assert(event.prevented);
};
gridKey("ArrowRight");
assert.strictEqual(selectedGridEntry(), gridEntries[3]);
gridKey("ArrowDown");
assert.strictEqual(selectedGridEntry(), gridEntries[3]); // The next row in this column does not exist.
gridKey("ArrowLeft");
assert.strictEqual(selectedGridEntry(), gridEntries[2]);
gridEntries[4].fire("click");
gridKey("ArrowRight");
assert.strictEqual(selectedGridEntry(), gridEntries[4]); // The adjacent column has no matching row.
const gridList = targetedPane.querySelector(".entry-list");
gridList.clientWidth = 500;
targetedPane.querySelector(".toggle-times").fire("click");
assert.equal(gridList.style.getPropertyValue("--entry-columns"), "1");
targetedPane.querySelector(".toggle-times").fire("click");
assert.equal(gridList.style.getPropertyValue("--entry-columns"), "2");
for (const [width, columns] of [[968, 3], [969, 4], [1212, 5], [1455, 6], [1698, 7]]) {
  gridList.clientWidth = width;
  targetedPane.querySelector(".toggle-times").fire("click");
  assert.equal(gridList.style.getPropertyValue("--entry-columns"), "1");
  targetedPane.querySelector(".toggle-times").fire("click");
  assert.equal(gridList.style.getPropertyValue("--entry-columns"), String(columns));
}
gridEntries.forEach((entry, index) => {
  const left = index * 250;
  entry.getBoundingClientRect = () => ({ left, right: left + 200, top: 0, bottom: 20 });
});
gridEntries[3].fire("click");
gridKey("ArrowRight");
assert.strictEqual(selectedGridEntry(), gridEntries[4]);
gridKey("ArrowRight");
assert.strictEqual(selectedGridEntry(), gridEntries[5]);
gridKey("ArrowLeft");
assert.strictEqual(selectedGridEntry(), gridEntries[4]);
window.dirGroup.receiveDirectory({ paneId: "1", path: "/home/test", entries: [
  { name: "Docs", directory: true }, { name: "Downloads", directory: true },
  { name: "docs.txt", directory: false }, { name: "日本語.txt", directory: false }
] });
const searchBox = targetedPane.children.find(child => child.className === "incremental-search");
const searchInput = searchBox.children[0];
assert.equal(searchInput.attributes.placeholder, undefined);
const searchEntries = targetedPane.querySelector(".entry-list").children;
const searchKey = (target, key, props = {}) => {
  const event = { target, key, ...props, preventDefault() { this.prevented = true; } };
  for (const handler of document.events.keydown) handler(event);
  return event;
};
targetedPane.fire("pointerdown");
assert(searchKey(targetedPane, "d").prevented);
assert(!searchBox.hidden);
assert.equal(searchInput.value, "d");
assert(searchEntries[0].classList.contains("selected"));
searchInput.value = "DOC";
searchInput.fire("input");
assert(searchEntries[0].classList.contains("selected"));
searchKey(searchInput, "ArrowDown");
assert(searchEntries[2].classList.contains("selected"));
searchKey(searchInput, "ArrowDown");
assert(searchEntries[0].classList.contains("selected"));
searchKey(searchInput, "ArrowUp");
assert(searchEntries[2].classList.contains("selected"));
searchInput.value = "missing";
searchInput.fire("input");
assert(searchEntries[2].classList.contains("selected"));
const opensBeforeNoMatch = openCalls.length;
searchKey(searchInput, "Enter");
assert.equal(openCalls.length, opensBeforeNoMatch);
assert(searchBox.hidden);
searchKey(targetedPane, "f", { ctrlKey: true });
assert(!searchBox.hidden);
searchInput.value = "日本語";
searchInput.fire("input", { isComposing: true });
assert(searchEntries[2].classList.contains("selected"));
searchInput.fire("compositionend");
assert(searchEntries[3].classList.contains("selected"));
searchKey(searchInput, "Escape");
assert(searchBox.hidden);
assert(searchEntries[3].classList.contains("selected"));
searchKey(targetedPane, "d");
searchInput.value = "docs.txt";
searchInput.fire("input");
searchKey(searchInput, "Enter");
assert.equal(openCalls.at(-1).path, "/home/test/docs.txt");
assert(searchBox.hidden);
targetedPane.querySelector(".split-horizontal").fire("click");
assert.equal(directoryCalls.at(-1).path, "/home/test");
assert.equal(document.activeElement.dataset.paneId, "4");
const newPane = find(workspace, node => node.className === "pane" && node.dataset.paneId === "4")[0];
let displayed = find(workspace, node => node.className === "pane");
assert.deepEqual(displayed.map(node => node.dataset.paneId), ["1", "4", "2", "3"]);
assert.deepEqual(displayed.map(node => node.querySelector(".pane-title").textContent), ["1: test", "2: test", "3: other", "4: Documents"]);
window.dirGroup.receiveBookmarks({ action: "add", paths: ["/home/test"] });
ids["#bookmark-menu-button"].fire("click");
ids["#bookmark-popup"].children[0].fire("contextmenu", { clientX: 0, clientY: 0 });
const context = document.body.children.find(node => node.className === "bookmark-context");
const destinations = context.children.find(node => node.className === "bookmark-send").children[1].children;
assert.deepEqual(destinations.map(node => node.textContent), ["Pane 1へ送る", "Pane 2へ送る", "Pane 3へ送る", "Pane 4へ送る"]);
destinations[1].fire("click");
assert.equal(bookmarkCalls.at(-1).paneId, "4");
newPane.querySelector(".close-pane").fire("click");
displayed = find(workspace, node => node.className === "pane");
assert.deepEqual(displayed.map(node => node.querySelector(".pane-title").textContent), ["1: test", "2: other", "3: Documents"]);
for (let i = 0; i < 5; i++) targetedPane.querySelector(".split-horizontal").fire("click");
let paneList = find(workspace, node => node.className === "pane");
assert.equal(paneList.length, 8);
for (let number = 1; number <= 8; number++) {
  const event = { target: targetedPane, key: String(number), altKey: true, preventDefault() { this.prevented = true; } };
  for (const handler of document.events.keydown) handler(event);
  assert(event.prevented);
  assert.strictEqual(document.activeElement, paneList[number - 1]);
}
const customPaneBindings = { ...window.dpaneKeybindings, pane8: "Ctrl+8" };
window.dirGroup.receiveKeybindingsReset({ bindings: customPaneBindings });
const customPaneKey = { target: targetedPane, key: "8", ctrlKey: true, preventDefault() { this.prevented = true; } };
for (const handler of document.events.keydown) handler(customPaneKey);
assert(customPaneKey.prevented);
assert.strictEqual(document.activeElement, paneList[7]);
window.dirGroup.receiveKeybindingsReset({ bindings: window.dpaneKeybindings });

targetedPane.querySelector(".split-vertical").fire("click");
assert.equal(find(workspace, node => node.className === "pane").length, 9);
const ninthPane = find(workspace, node => node.className === "pane" && node.dataset.paneId === "10")[0];
assert(ninthPane);
ninthPane.querySelector(".minimize-pane").fire("click");
assert.equal(find(workspace, node => node.className === "pane").length, 8);
ids["#pane-bar"].children.at(-1).fire("click");
assert.equal(find(workspace, node => node.className === "pane").length, 9);
find(workspace, node => node.className === "pane" && node.dataset.paneId === "10")[0].querySelector(".close-pane").fire("click");
for (let i = 0; i < 22; i++) targetedPane.querySelector(".split-horizontal").fire("click");
assert.equal(find(workspace, node => node.className === "pane").length, 30);
const thirtyPaneOrder = find(workspace, node => node.className === "pane");
const eighthKey = { target: targetedPane, key: "8", altKey: true, preventDefault() { this.prevented = true; } };
for (const handler of document.events.keydown) handler(eighthKey);
assert(eighthKey.prevented);
assert.strictEqual(document.activeElement, thirtyPaneOrder[7]);
for (let id = 32; id >= 11; id--) {
  find(workspace, node => node.className === "pane" && node.dataset.paneId === String(id))[0].querySelector(".close-pane").fire("click");
}
assert.equal(find(workspace, node => node.className === "pane").length, 8);
for (let id = 9; id >= 5; id--) {
  const added = find(workspace, node => node.className === "pane" && node.dataset.paneId === String(id))[0];
  added.querySelector(".close-pane").fire("click");
}
const pane3 = find(workspace, node => node.className === "pane" && node.dataset.paneId === "3")[0];
pane3.querySelector(".close-pane").fire("click");
assert.deepEqual(find(workspace, node => node.className === "pane").map(node => node.dataset.paneId), ["1", "2"]);
const remainingBeforeLateReply = find(workspace, node => node.className === "pane");
window.dirGroup.receiveDirectory({ paneId: "3", path: "/late", entries: [{ name: "late", directory: false }] });
assert.deepEqual(find(workspace, node => node.className === "pane"), remainingBeforeLateReply);
const pane2 = find(workspace, node => node.className === "pane" && node.dataset.paneId === "2")[0];
pane2.querySelector(".close-pane").fire("click");
pane.querySelector(".close-pane").fire("click");
assert.equal(closeCalls.length, 1);
window.dpaneInitialViewSettings = { uiScale: 120, paneScale: 90, showHiddenEntries: false, showShortcutHints: false, startupPaneCount: 3, maxVisiblePanes: 0 };
window.dpaneStartupTiming = true;
const perfForTiming = { now: () => performance.now(), getEntriesByType(type) {
  if (type === "resource") return [{ name: "file:///local/ui/style.css", startTime: 1, responseEnd: 3, duration: 2 }, { name: "file:///private/name", startTime: 2, responseEnd: 4, duration: 2 }];
  if (type === "navigation") return [{ domContentLoadedEventStart: 5, domContentLoadedEventEnd: 6, loadEventStart: 8, loadEventEnd: 9 }];
  return [];
} };
vm.runInNewContext(fs.readFileSync(process.argv[2], "utf8"), { window, document, performance: perfForTiming, setTimeout, clearTimeout, requestAnimationFrame: fn => fn() });
assert.equal(ids["#ui-scale"].value, "120");
assert.equal(ids["#ui-scale-value"].textContent, "120%");
assert.equal(document.body.style.getPropertyValue("--pane-scale"), "0.9");
assert.equal(ids["#show-hidden-entries"].checked, false);
assert.equal(ids["#show-shortcut-hints"].checked, false);
document.readyState = "interactive";
document.events.DOMContentLoaded.forEach(handler => handler());
document.readyState = "complete";
window.events.load.forEach(handler => handler());
window.dirGroup.receiveDirectory({ paneId: "1", path: "/home/test", entries: [
  { name: ".hidden", directory: false }, { name: "visible", directory: false }
] });
const restoredPane = find(workspace, node => node.className === "pane" && node.dataset.paneId === "1")[0];
assert.equal(restoredPane.querySelector(".entry-list").children.length, 1);
assert.doesNotMatch(restoredPane.querySelector(".status").textContent, /Ctrl\+Tab/);
assert.equal(paintCalls.length, 0);
window.dirGroup.receiveDirectories([
  { paneId: "2", path: "/home/other", entries: [] },
  { paneId: "3", error: "読み込みエラー" }
]);
assert.equal(paintCalls.length, 1);
assert.deepEqual(detailCalls.map(item => item.event), ["js-start", "initial-layout", "dom-content-loaded", "window-load", "list-receive", "list-render", "list-receive", "list-render", "list-receive", "list-render"]);
assert.equal(detailCalls[4].readyState, "complete");
assert.equal(detailCalls[5].paneId, "1");
assert.equal(detailCalls[5].count, 1);
assert.equal(detailCalls[9].count, 0);
window.dirGroup.receiveDirectory({ paneId: "3", path: "/home/other", entries: [] });
assert.equal(paintCalls.length, 1);
assert.equal(detailCalls.length, 10);
flush();
assert.deepEqual(detailCalls.slice(10).map(item => item.event), ["resource-summary", "resource", "resource", "navigation"]);
assert.equal(detailCalls[11].kind, "style.css");
assert.equal(detailCalls[12].kind, "other");
assert(!JSON.stringify(detailCalls).includes("private"));
window.dpaneStartupReply = true;
document.readyState = "loading";
const replies = [];
window.webkit.messageHandlers.initialDirectoryReply = { postMessage(request) {
  const reply = { request };
  replies.push(reply);
  return { then(handler) { reply.resolve = handler; return { catch(reject) { reply.reject = reject; } }; } };
} };
const detailStart = detailCalls.length;
vm.runInNewContext(fs.readFileSync(process.argv[2], "utf8"), { window, document, performance: perfForTiming, setTimeout, clearTimeout, requestAnimationFrame: fn => fn() });
assert.deepEqual(replies.map(reply => reply.request.paneId), ["1", "2", "3"]);
replies[0].resolve({ paneId: "1", path: "/home/test", entries: [{ name: "visible", directory: false }] });
const replyPane = find(workspace, node => node.className === "pane" && node.dataset.paneId === "1")[0];
assert.equal(replyPane.querySelector(".entry-list").children.length, 1);
assert(detailCalls.slice(detailStart).some(item => item.event === "list-receive" && item.readyState === "loading"));
const beforeNormalRequest = directoryCalls.length;
replyPane.querySelector(".up").fire("click");
assert.equal(directoryCalls.length, beforeNormalRequest + 1);
replyPane.querySelector(".bookmark-toggle").fire("click");
assert.equal(bookmarkCalls.at(-1).action, "add");
assert.equal(bookmarkCalls.at(-1).path, "/home/test");
window.dirGroup.receiveBookmarks({ action: "add", paths: ["/home/test"] });
assert.equal(replyPane.querySelector(".bookmark-toggle").textContent, "★");
ids["#bookmark-menu-button"].fire("click");
assert.equal(ids["#bookmark-popup"].children[0].children[0].textContent, "📁 test");
ids["#bookmark-popup"].children[0].children[1].fire("click");
assert.equal(bookmarkCalls.at(-1).newPane, true);
const countBeforeError = find(workspace, node => node.className === "pane").length;
window.dirGroup.receiveBookmarks({ error: "読み込みエラー" });
assert.equal(find(workspace, node => node.className === "pane").length, countBeforeError);
window.dirGroup.receiveBookmarks({ action: "open", paneId: "1", newPane: true, path: "/home/test", entries: [] });
assert.equal(find(workspace, node => node.className === "pane").length, countBeforeError + 1);
replyPane.querySelector(".up").fire("click");
const parentRequest = directoryCalls.at(-1);
window.dirGroup.receiveDirectory({ paneId: "1", requestId: parentRequest.requestId, path: "/home", entries: [] });
assert.equal(replyPane.querySelector(".back").disabled, false);
replyPane.querySelector(".back").fire("click");
let backRequest = directoryCalls.at(-1);
assert.equal(backRequest.path, "/home/test");
window.dirGroup.receiveDirectory({ paneId: "1", requestId: backRequest.requestId, error: "アクセスできません" });
assert.equal(replyPane.querySelector(".back").disabled, false);
replyPane.querySelector(".back").fire("click");
backRequest = directoryCalls.at(-1);
window.dirGroup.receiveDirectory({ paneId: "1", requestId: parentRequest.requestId, path: "/stale", entries: [] });
window.dirGroup.receiveDirectory({ paneId: "1", requestId: backRequest.requestId, path: "/home/test", entries: [] });
assert.equal(replyPane.querySelector(".back").disabled, true);
assert.equal(replyPane.querySelector(".path").value, "~");
const replyPane2 = find(workspace, node => node.className === "pane" && node.dataset.paneId === "2")[0];
replies[1].resolve({ paneId: "2", requestId: replies[1].request.requestId, path: "/other", entries: [] });
assert.equal(replyPane2.querySelector(".back").disabled, true);
ids["#reset-keybindings"].fire("click");
assert(resetCalls.length > 0);
const customBindings = { ...window.dpaneKeybindings, showShortcuts: "Ctrl+Shift+H" };
window.dirGroup.receiveKeybindingsReset({ bindings: customBindings });
assert.equal(ids["#shortcut-menu-key"].textContent, "Ctrl+Shift+H");
const customShortcut = { target: replyPane, key: "H", ctrlKey: true, shiftKey: true, preventDefault() { this.prevented = true; } };
for (const handler of document.events.keydown) handler(customShortcut);
assert(customShortcut.prevented);
assert.equal(ids["#shortcut-page"].hidden, false);
for (const handler of document.events.keydown) handler(customShortcut);
assert.equal(ids["#shortcut-page"].hidden, true);
window.dirGroup.receiveKeybindingsReset({ bindings: window.dpaneKeybindings });
assert.equal(ids["#shortcut-menu-key"].textContent, "Ctrl+K");
// Maximize preserves the layout; minimizing all panes leaves a usable restore menu.
const currentPanes = () => find(workspace, node => node.className === "pane");
const beforeMaximize = currentPanes().length;
replyPane.querySelector(".maximize-pane").fire("click");
assert.equal(currentPanes().length, 1);
replyPane.querySelector(".maximize-pane").fire("click");
assert.equal(currentPanes().length, beforeMaximize);
replyPane.querySelector(".maximize-pane").fire("click");
const paneSwitch = { target: replyPane, key: "Tab", code: "Tab", ctrlKey: true, preventDefault() {} };
// Only the latest initialization's handler belongs to this workspace state.
const normalOrder = ["1", "4", "2", "3"];
document.events.keydown.at(-2)(paneSwitch);
assert.equal(currentPanes().length, 1);
assert.equal(currentPanes()[0].dataset.paneId, normalOrder[1]);
assert.strictEqual(document.activeElement, currentPanes()[0]);
const previousSwitch = { ...paneSwitch, shiftKey: true };
document.events.keydown.at(-2)(previousSwitch);
assert.equal(currentPanes()[0].dataset.paneId, normalOrder[0]);
document.events.keydown.at(-2)(previousSwitch);
assert.equal(currentPanes()[0].dataset.paneId, normalOrder.at(-1));
document.events.keydown.at(-2)(paneSwitch);
assert.equal(currentPanes()[0].dataset.paneId, normalOrder[0]);
currentPanes()[0].querySelector(".maximize-pane").fire("click");
assert.equal(currentPanes().length, beforeMaximize);
while (currentPanes().length) currentPanes()[0].querySelector(".minimize-pane").fire("click");
assert.equal(ids["#pane-bar"].children.length, beforeMaximize);
assert(ids["#pane-bar"].children.every(button => !/^\d+: /.test(button.textContent)));
const closesBefore = closeCalls.length;
ids["#pane-bar"].children[0].fire("click");
assert.equal(currentPanes().length, 1);
currentPanes()[0].querySelector(".close-pane").fire("click");
assert.equal(closeCalls.length, closesBefore);
assert.equal(currentPanes().length, 0);
window.dirGroup.receiveBookmarks({ action: "add", paths: ["/home/test"] });
ids["#bookmark-popup"].children[0].children[0].fire("click");
assert.equal(bookmarkCalls.at(-1).newPane, true);
window.dirGroup.receiveBookmarks({ action: "open", newPane: true, path: "/home/test", entries: [] });
assert.equal(currentPanes().length, 1);
ids["#pane-bar"].children[0].fire("click");
assert.equal(currentPanes().length, 2);
assert.equal(workspace.children[0].className, "split horizontal");
// Bookmarks can open another pane even when eight panes are minimized.
for (let i = 0; i < 4; i++) currentPanes()[0].querySelector(".split-horizontal").fire("click");
while (currentPanes().length) currentPanes()[0].querySelector(".minimize-pane").fire("click");
window.dirGroup.receiveBookmarks({ action: "add", paths: ["/home/test"] });
const callsAtLimit = bookmarkCalls.length;
ids["#bookmark-popup"].children[0].children[0].fire("click");
assert.equal(bookmarkCalls.length, callsAtLimit + 1);
assert.equal(bookmarkCalls.at(-1).newPane, true);
window.dirGroup.receiveBookmarks({ action: "open", newPane: true, path: "/home/test", entries: [] });
assert.equal(currentPanes().length, 1);
assert.equal(ids["#pane-bar"].children.length, 9);
currentPanes()[0].querySelector(".close-pane").fire("click");
assert.equal(currentPanes().length, 0);
ids["#pane-bar"].children[0].fire("click");
assert.equal(currentPanes().length, 1);
// Folder buttons preserve creation order and distinguish maximized and minimized panes.
const bar = ids["#pane-bar"];
assert.equal(bar.children[0].className, "pane-bar-visible");
assert.equal(bar.children[1].className, "pane-bar-minimized");
assert(/^1: /.test(bar.children[0].textContent));
assert(!/^\d+: /.test(bar.children[1].textContent));
bar.children[0].fire("click");
assert.equal(bar.children[0].className, "pane-bar-maximized");
document.events.keydown.at(-2)({ ...paneSwitch, target: currentPanes()[0] });
assert.equal(bar.children[0].className, "pane-bar-maximized");
assert.equal(currentPanes().length, 1);
bar.children[1].fire("click");
assert.equal(currentPanes().length, 2);
assert.equal(bar.children[0].className, "pane-bar-visible");
assert.equal(bar.children[1].className, "pane-bar-visible");
const secondDisplayed = currentPanes()[1];
bar.children[0].fire("click");
document.events.keydown.at(-2)({ ...paneSwitch, target: currentPanes()[0] });
assert.strictEqual(currentPanes()[0], secondDisplayed);
assert.equal(bar.children[1].className, "pane-bar-maximized");
document.events.keydown.at(-2)({ ...previousSwitch, target: currentPanes()[0] });
assert.equal(bar.children[0].className, "pane-bar-maximized");
document.events.keydown.at(-2)({ target: currentPanes()[0], key: "2", altKey: true, preventDefault() {} });
assert.equal(currentPanes().length, 2);
assert.strictEqual(document.activeElement, secondDisplayed);
bar.children[0].fire("click");
bar.children[1].fire("click");
assert.equal(currentPanes().length, 1);
assert.strictEqual(currentPanes()[0], secondDisplayed);
assert.equal(bar.children[1].className, "pane-bar-maximized");
bar.children[1].fire("click");
assert.equal(currentPanes().length, 2);
const stableButtons = [...bar.children];
const updatedPaneId = currentPanes()[0].dataset.paneId;
window.dirGroup.receiveDirectory({ paneId: updatedPaneId, path: "/new/folder", entries: [] });
assert.strictEqual(bar.children[0], stableButtons[0]);
assert.equal(bar.children[0].textContent, "1: folder");
assert.equal(currentPanes()[0].querySelector(".pane-title").textContent, "1: folder");
assert.equal(bar.children[0].title, "/new/folder");
const secondPaneId = currentPanes()[1].dataset.paneId;
window.dirGroup.receiveDirectory({ paneId: secondPaneId, path: "/new/folder", entries: [] });
assert.equal(bar.children[1].textContent, "2: folder");
assert.equal(currentPanes()[1].querySelector(".pane-title").textContent, "2: folder");
assert.equal(bar.children[0].title, bar.children[1].title);
bar.children[1].fire("click");
assert.equal(currentPanes().length, 1);
assert.equal(currentPanes()[0].dataset.paneId, secondPaneId);

// A settled pane may release its view; restore reloads it and preserves selection and scroll.
window.dpaneStartupReply = false;
window.dpaneStartupTiming = false;
vm.runInNewContext(fs.readFileSync(process.argv[2], "utf8"), { window, document, performance, setTimeout, clearTimeout, requestAnimationFrame: fn => fn() });
let evictPane = currentPanes().find(node => node.dataset.paneId === "1");
const initialRequest = directoryCalls.filter(call => call.paneId === "1").at(-1);
window.dirGroup.receiveDirectory({ paneId: "1", requestId: initialRequest.requestId, path: "/data", entries: [{ name: "keep", directory: false }, { name: "gone", directory: false }] });
evictPane.querySelector(".entry-list").children[0].fire("click");
evictPane.querySelector(".entry-list").scrollTop = 42;
evictPane.querySelector(".entry-list").scrollLeft = 12;
// Model WebKit clearing scroll offsets when a pane leaves the document.
const replaceWorkspaceChildren = workspace.replaceChildren;
workspace.replaceChildren = function (...items) {
  for (const oldPane of find(this, node => node.className === "pane")) {
    oldPane.querySelector(".entry-list").scrollTop = 0;
    oldPane.querySelector(".entry-list").scrollLeft = 0;
  }
  return replaceWorkspaceChildren.apply(this, items);
};
evictPane.querySelector(".minimize-pane").fire("click");
workspace.replaceChildren = replaceWorkspaceChildren;
ids["#pane-bar"].children[0].fire("click");
const regenerated = currentPanes().find(node => node.dataset.paneId === "1");
assert.notStrictEqual(regenerated, evictPane);
const restoreRequest = directoryCalls.at(-1);
assert.equal(restoreRequest.paneId, "1");
window.dirGroup.receiveDirectory({ paneId: "1", requestId: initialRequest.requestId, path: "/stale", entries: [] });
assert.equal(regenerated.querySelector(".path").value, "/data");
window.dirGroup.receiveDirectory({ paneId: "1", requestId: restoreRequest.requestId, path: "/data", entries: [{ name: "keep", directory: false }] });
assert(regenerated.querySelector(".entry-list").children[0].classList.contains("selected"));
assert.equal(regenerated.querySelector(".entry-list").scrollTop, 42);
assert.equal(regenerated.querySelector(".entry-list").scrollLeft, 12);
// An unfinished path edit keeps the view intact.
regenerated.querySelector(".path").value = "/unfinished";
regenerated.querySelector(".minimize-pane").fire("click");
ids["#pane-bar"].children[0].fire("click");
assert.strictEqual(currentPanes().find(node => node.dataset.paneId === "1"), regenerated);
assert.equal(regenerated.querySelector(".path").value, "/unfinished");
regenerated.querySelector(".path").value = "/data";
regenerated.querySelector(".entry-list").fire("click", { button: 0 });
regenerated.querySelector(".minimize-pane").fire("click");
ids["#pane-bar"].children[0].fire("click");
const emptySelectionPane = currentPanes().find(node => node.dataset.paneId === "1");
assert.notStrictEqual(emptySelectionPane, regenerated);
const emptySelectionRequest = directoryCalls.at(-1);
window.dirGroup.receiveDirectory({ paneId: "1", requestId: emptySelectionRequest.requestId, path: "/data", entries: [{ name: "keep", directory: false }] });
assert(!emptySelectionPane.querySelector(".entry-list").children[0].classList.contains("selected"));
// A pending navigation keeps its view and accepts the original response.
emptySelectionPane.querySelector(".up").fire("click");
const pendingRequest = directoryCalls.at(-1);
emptySelectionPane.querySelector(".minimize-pane").fire("click");
window.dirGroup.receiveDirectory({ paneId: "1", requestId: pendingRequest.requestId, path: "/", entries: [] });
ids["#pane-bar"].children[0].fire("click");
assert.strictEqual(currentPanes().find(node => node.dataset.paneId === "1"), emptySelectionPane);
assert.equal(emptySelectionPane.querySelector(".path").value, "/");

// Limits affect displayed panes, while minimized panes remain available.
window.dpaneInitialViewSettings = { uiScale: 100, paneScale: 100, showHiddenEntries: true, showShortcutHints: true, startupPaneCount: 3, maxVisiblePanes: 8 };
vm.runInNewContext(fs.readFileSync(process.argv[2], "utf8"), { window, document, performance, setTimeout, clearTimeout, requestAnimationFrame: fn => fn() });
const splitSource = currentPanes()[0];
for (let i = 0; i < 6; i++) splitSource.querySelector(".split-horizontal").fire("click");
assert.equal(currentPanes().length, 8);
assert.equal(ids["#pane-bar"].children.length, 9);
assert.equal(ids["#pane-bar"].children[0].className, "pane-bar-visible");
assert.equal(ids["#pane-bar"].children[1].className, "pane-bar-minimized");
ids["#minimized-button"].fire("click");
assert.equal(ids["#minimized-list"].hidden, false);
assert.equal(ids["#minimized-list"].children.length, 1);
ids["#minimized-list"].children[0].fire("click");
let replacement = document.body.children.find(node => node.className === "pane-replacement");
assert(replacement);
replacement.children[0].children.at(-2).fire("click");
assert.equal(currentPanes().length, 1);
assert.equal(currentPanes()[0].dataset.paneId, "2");
currentPanes()[0].querySelector(".maximize-pane").fire("click");
assert.equal(currentPanes().length, 8);
ids["#max-visible-panes"].value = "1";
ids["#max-visible-panes"].fire("change");
assert.equal(currentPanes().length, 1);
assert.equal(settingsCalls.at(-1).maxVisiblePanes, 1);
currentPanes()[0].querySelector(".split-horizontal").fire("click");
assert.equal(currentPanes().length, 1);
assert.equal(ids["#pane-bar"].children.length, 10);
ids["#pane-bar"].children[0].fire("click");
replacement = document.body.children.find(node => node.className === "pane-replacement");
assert(replacement);
replacement.children[0].children[1].fire("click");
assert.equal(currentPanes().length, 1);
assert.equal(currentPanes()[0].dataset.paneId, "1");
ids["#max-visible-panes"].value = "0";
ids["#max-visible-panes"].fire("change");
ids["#pane-bar"].children[1].fire("click");
assert.equal(currentPanes().length, 2);
window.dpaneInitialViewSettings = { uiScale: 100, paneScale: 100, showHiddenEntries: true, showShortcutHints: true, startupPaneCount: 3, maxVisiblePanes: 1 };
vm.runInNewContext(fs.readFileSync(process.argv[2], "utf8"), { window, document, performance, setTimeout, clearTimeout, requestAnimationFrame: fn => fn() });
assert.deepEqual(currentPanes().map(node => node.dataset.paneId), ["3"]);
assert.equal(ids["#pane-bar"].children.length, 3);
const failingDirectory = directoryCalls.filter(call => call.paneId === "3").at(-1);
window.dirGroup.receiveDirectory({ paneId: "3", requestId: failingDirectory.requestId, error: "アクセスできません" });
assert.equal(errorLogCalls.at(-1).kind, "directory");
assert.equal(errorLogCalls.at(-1).target, failingDirectory.path);
const errorRecord = { id: "abc", kind: "directory", target: "/missing", message: "アクセスできません", first: "a", last: "b", count: 2, confirmed: false };
window.dirGroup.receiveErrorLog({ records: [errorRecord], unconfirmed: 1, discarded: 1, saveError: "disk full", loadError: null });
assert.equal(ids["#error-log-button"].textContent, "エラー 1・保存失敗");
ids["#error-log-button"].events.click.at(-1)();
assert.equal(ids["#error-log-panel"].hidden, false);
const errorItems = ids["#error-log-panel"].children;
assert(errorItems.some(item => item.textContent.includes("古い記録 1 件")));
errorItems.find(item => item.textContent === "保存を再試行").fire("click");
assert.equal(errorLogCalls.at(-1).action, "retry");
errorItems.find(item => item.className === "error-log-record").children[1].fire("click");
assert.equal(errorLogCalls.at(-1).action, "confirm");
assert.equal(errorLogCalls.at(-1).id, "abc");
ids["#error-log-panel"].scrollTop = 25;
window.dirGroup.receiveErrorLog({ records: [{ ...errorRecord, confirmed: true }], unconfirmed: 0, discarded: 0, saveError: null, loadError: null });
assert.equal(ids["#error-log-button"].textContent, "エラー 0");
assert.equal(ids["#error-log-panel"].children[0].textContent, "未確認のエラーはありません。");
assert.equal(ids["#error-log-panel"].scrollTop, 25);
ids["#show-all-errors"].checked = true;
ids["#show-all-errors"].events.change.at(-1)();
assert.equal(ids["#error-log-panel"].children[0].className, "error-log-record");
assert(ids["#error-log-panel"].children[0].children[0].textContent.includes("確認済み"));
assert.equal(ids["#error-log-panel"].children[0].children.length, 1);
ids["#show-all-errors"].checked = false;
ids["#show-all-errors"].events.change.at(-1)();
assert.equal(ids["#error-log-panel"].children[0].textContent, "未確認のエラーはありません。");
window.dirGroup.receiveOpenResult({ paneId: "3", requestedPath: "/missing/file", error: "開けません" });
assert.equal(errorLogCalls.at(-1).kind, "open");
assert.equal(errorLogCalls.at(-1).target, "/missing/file");
window.dirGroup.receiveFileOperation({ paneId: "3", error: "一部失敗", errorDetails: "対象と理由" });
assert.equal(errorLogCalls.at(-1).kind, "file_operation");
assert(errorLogCalls.at(-1).message.includes("対象と理由"));
window.dirGroup.receiveBookmarks({ error: "ブックマークに失敗", requestedPath: "/missing/bookmark" });
assert.equal(errorLogCalls.at(-1).kind, "bookmark");
assert.equal(errorLogCalls.at(-1).target, "/missing/bookmark");
console.log("Path completion UI checks passed.");

// The sidebar uses the common file operations without entering the split layout.
const normalPaneIdsBeforeSidebar = currentPanes().map(item => item.dataset.paneId);
const paneBarBeforeSidebar = ids["#pane-bar"].children.length;
ids["#toggle-external-sidebar"].events.click.at(-1)();
const sidebarElement = ids["#external-sidebar"].children[0];
const sidebarPaneId = sidebarElement.dataset.paneId;
assert.equal(ids["#external-sidebar"].hidden, false);
assert.equal(ids["#pane-bar"].children.length, paneBarBeforeSidebar);
assert.deepEqual(currentPanes().map(item => item.dataset.paneId), normalPaneIdsBeforeSidebar);
assert(sidebarElement.querySelector(".split-horizontal").hidden);
assert(sidebarElement.querySelector(".maximize-pane").hidden);
const sidebarInitialRequest = directoryCalls.at(-1);
assert.equal(sidebarInitialRequest.paneId, sidebarPaneId);
window.dirGroup.receiveDirectory({ paneId: sidebarPaneId, requestId: sidebarInitialRequest.requestId, path: "/side", entries: [{ name: "file", directory: false }] });
sidebarElement.fire("pointerdown");
sidebarElement.querySelector(".entry-list").children[0].fire("click");
const sidebarCopy = { target: sidebarElement, key: "c", ctrlKey: true, preventDefault() {} };
document.events.keydown.at(-2)(sidebarCopy);
assert.equal(operationCalls.at(-1).paneId, sidebarPaneId);
assert.equal(operationCalls.at(-1).action, "copy");
assert.deepEqual(operationCalls.at(-1).paths, ["/side/file"]);
sidebarElement.querySelector(".path").value = "/next";
sidebarElement.querySelector(".path").fire("keydown", { key: "Enter" });
const sidebarNextRequest = directoryCalls.at(-1);
window.dirGroup.receiveDirectory({ paneId: sidebarPaneId, requestId: sidebarNextRequest.requestId, path: "/next", entries: [] });
sidebarElement.querySelector(".back").fire("click");
assert.equal(directoryCalls.at(-1).path, "/side");
const backSidebarRequest = directoryCalls.at(-1);
window.dirGroup.receiveDirectory({ paneId: sidebarPaneId, requestId: backSidebarRequest.requestId, path: "/side", entries: [{ name: "file", directory: false }] });
ids["#toggle-external-sidebar"].events.click.at(-1)();
assert(ids["#external-sidebar"].hidden);
ids["#toggle-external-sidebar"].events.click.at(-1)();
assert.strictEqual(ids["#external-sidebar"].children[0], sidebarElement);
assert.equal(sidebarElement.querySelector(".path").value, "/side");

const normalTarget = currentPanes()[0];
const dragFromSidebar = { values: {}, setData(type, value) { this.values[type] = value; }, setDragImage() {} };
sidebarElement.querySelector(".entry-list").children[0].fire("dragstart", { dataTransfer: dragFromSidebar });
normalTarget.fire("drop", { dataTransfer: dragFromSidebar });
assert.equal(operationCalls.at(-1).action, "drag_copy");
assert.equal(operationCalls.at(-1).paneId, normalTarget.dataset.paneId);
assert.deepEqual(operationCalls.at(-1).paths, ["/side/file"]);
normalTarget.fire("pointerdown");
const normalPaste = { target: normalTarget, key: "v", ctrlKey: true, preventDefault() {} };
document.events.keydown.at(-2)(normalPaste);
assert.equal(operationCalls.at(-1).action, "paste");
assert.equal(operationCalls.at(-1).paneId, normalTarget.dataset.paneId);
window.dirGroup.receiveDirectory({ paneId: normalTarget.dataset.paneId, path: "/normal", entries: [{ name: "from-normal", directory: false }] });
const dragFromNormal = { values: {}, setData(type, value) { this.values[type] = value; }, setDragImage() {} };
const normalEntry = normalTarget.querySelector(".entry-list").children[0];
normalEntry.fire("click");
normalEntry.fire("dragstart", { dataTransfer: dragFromNormal });
sidebarElement.fire("drop", { dataTransfer: dragFromNormal });
assert.equal(operationCalls.at(-1).action, "drag_copy");
assert.equal(operationCalls.at(-1).paneId, sidebarPaneId);
assert.deepEqual(operationCalls.at(-1).paths, ["/normal/from-normal"]);

// External requests move the single sidebar in order and retain navigation history.
ids["#external-sidebar"].replaceChildren();
ids["#external-sidebar"].hidden = true;
window.dpaneInitialPaths = [];
vm.runInNewContext(fs.readFileSync(process.argv[2], "utf8"), { window, document, performance, setTimeout, clearTimeout, requestAnimationFrame: fn => fn() });
window.dirGroup.externalAccepted(50);
window.dirGroup.openExternalRequest({ sequence: 50, path: "/a", listing: { path: "/a", entries: [] } });
assert.equal(externalCompleteCalls.at(-1).sequence, 50);
const requestSidebar = ids["#external-sidebar"].children[0];
const requestSidebarId = requestSidebar.dataset.paneId;
assert.equal(requestSidebar.querySelector(".path").value, "/a");
window.dirGroup.openExternalRequest({ sequence: 51, path: "/b", listing: { path: "/b", entries: [] } });
window.dirGroup.openExternalRequest({ sequence: 52, path: "/c", listing: { path: "/c", entries: [] } });
assert.equal(requestSidebar.querySelector(".path").value, "/c");
requestSidebar.querySelector(".back").fire("click");
assert.equal(directoryCalls.at(-1).path, "/b");
const externalBack = directoryCalls.at(-1);
window.dirGroup.receiveDirectory({ paneId: requestSidebarId, requestId: externalBack.requestId, path: "/b", entries: [] });
requestSidebar.querySelector(".back").fire("click");
assert.equal(directoryCalls.at(-1).path, "/a");
const externalBackA = directoryCalls.at(-1);
window.dirGroup.receiveDirectory({ paneId: requestSidebarId, requestId: externalBackA.requestId, path: "/a", entries: [] });
const completedBeforeFailure = externalCompleteCalls.length;
window.dirGroup.openExternalRequest({ sequence: 53, path: "/bad", listing: { error: "failed" } });
assert.equal(externalCompleteCalls.length, completedBeforeFailure + 1);
assert.equal(requestSidebar.querySelector(".path").value, "/a");
assert.equal(errorLogCalls.at(-1).kind, "external");
requestSidebar.querySelector(".path").focus();
requestSidebar.querySelector(".path").value = "/editing";
window.dirGroup.openExternalRequest({ sequence: 54, path: "/d", listing: { path: "/d", entries: [] } });
assert.equal(externalCompleteCalls.at(-1).sequence, 53);
requestSidebar.querySelector(".path").value = "/a";
requestSidebar.querySelector(".path").fire("input");
flush();
assert.equal(externalCompleteCalls.at(-1).sequence, 54);
assert.equal(requestSidebar.querySelector(".path").value, "/d");
assert.strictEqual(document.activeElement, requestSidebar.querySelector(".path"));
window.dirGroup.openExternalRequest({ sequence: 54, path: "/d", listing: { path: "/d", entries: [] } });
assert.equal(externalCompleteCalls.filter(x => x.sequence === 54).length, 1);

// Closing the last normal pane leaves a visible sidebar usable; closing that
// last remaining sidebar requests the normal application shutdown.
ids["#external-sidebar"].replaceChildren();
ids["#external-sidebar"].hidden = true;
window.dpaneInitialPaths = ["/initial"];
vm.runInNewContext(fs.readFileSync(process.argv[2], "utf8"), { window, document, performance, setTimeout, clearTimeout, requestAnimationFrame: fn => fn() });
ids["#toggle-external-sidebar"].events.click.at(-1)();
const finalSidebar = ids["#external-sidebar"].children[0];
const closeCount = closeCalls.length;
find(workspace, node => node.className === "pane")[0].querySelector(".close-pane").fire("click");
assert.equal(closeCalls.length, closeCount);
assert.equal(ids["#external-sidebar"].hidden, false);
assert.equal(find(workspace, node => node.className === "pane").length, 0);
assert.strictEqual(document.activeElement, finalSidebar);
finalSidebar.querySelector(".close-pane").fire("click");
assert.equal(closeCalls.length, closeCount + 1);
assert.equal(ids["#external-sidebar"].hidden, false);

// New arrivals reopen a hidden sidebar immediately, while its edited path is
// preserved and accepted requests remain ordered until editing is cancelled.
ids["#external-sidebar"].replaceChildren();
ids["#external-sidebar"].hidden = true;
window.dpaneInitialPaths = ["/normal"];
vm.runInNewContext(fs.readFileSync(process.argv[2], "utf8"), { window, document, performance, setTimeout, clearTimeout, requestAnimationFrame: fn => fn() });
const normalForPending = find(workspace, node => node.className === "pane")[0];
window.dirGroup.receiveDirectory({ paneId: normalForPending.dataset.paneId, path: "/normal", entries: [] });
normalForPending.querySelector(".path").focus();
normalForPending.querySelector(".path").value = "/normal-editing";
window.dirGroup.externalAccepted(1);
const pendingSidebar = ids["#external-sidebar"].children[0];
assert.equal(ids["#external-sidebar"].hidden, false);
assert.equal(pendingSidebar.querySelector(".external-pending-notice").hidden, false);
window.dirGroup.openExternalRequest({ sequence: 1, path: "/a", listing: { path: "/a", entries: [] } });
assert.equal(pendingSidebar.querySelector(".path").value, "/a");
assert.equal(normalForPending.querySelector(".path").value, "/normal-editing");
assert.strictEqual(document.activeElement, normalForPending.querySelector(".path"));
assert.equal(pendingSidebar.querySelector(".external-pending-notice").hidden, true);
pendingSidebar.querySelector(".path").focus();
pendingSidebar.querySelector(".path").value = "/editing";
window.dirGroup.externalAccepted(2);
window.dirGroup.openExternalRequest({ sequence: 2, path: "/b", listing: { path: "/b", entries: [] } });
ids["#toggle-external-sidebar"].events.click.at(-1)();
assert.equal(ids["#external-sidebar"].hidden, true);
window.dirGroup.externalAccepted(3);
assert.equal(ids["#external-sidebar"].hidden, false);
assert.equal(pendingSidebar.querySelector(".path").value, "/editing");
assert.equal(pendingSidebar.querySelector(".external-pending-notice").hidden, false);
pendingSidebar.querySelector(".path").fire("keydown", { key: "Escape" });
flush();
assert.equal(pendingSidebar.querySelector(".path").value, "/b");
assert.equal(pendingSidebar.querySelector(".external-pending-notice").hidden, false);
window.dirGroup.openExternalRequest({ sequence: 3, path: "/c", listing: { path: "/c", entries: [] } });
assert.equal(pendingSidebar.querySelector(".path").value, "/c");
assert.equal(pendingSidebar.querySelector(".external-pending-notice").hidden, true);
assert.deepEqual(externalCompleteCalls.slice(-3).map(call => call.sequence), [1, 2, 3]);
ids["#open-sidebar-normal"].events.click.at(-1)();
assert.equal(directoryCalls.at(-1).path, "/c");
assert.equal(ids["#external-sidebar"].hidden, false);

// The boundary supports pointer and keyboard resizing and persists the value.
ids["#external-sidebar"].parentElement = { getBoundingClientRect: () => ({ width: 1000, right: 1000 }) };
const resizer = ids["#sidebar-resizer"];
resizer.events.pointerdown.at(-1)({ button: 0, pointerId: 99, preventDefault() {} });
resizer.events.pointermove.at(-1)({ pointerId: 99, clientX: 520 });
resizer.events.pointerup.at(-1)({ pointerId: 99 });
assert.equal(ids["#external-sidebar"].style.flexBasis, "480px");
assert.equal(settingsCalls.at(-1).sidebarWidth, 480);
resizer.events.keydown.at(-1)({ key: "ArrowLeft", preventDefault() {} });
assert.equal(settingsCalls.at(-1).sidebarWidth, 500);

// Typing into a newly opened sidebar before its first listing is also protected.
ids["#external-sidebar"].replaceChildren();
ids["#external-sidebar"].hidden = true;
window.dpaneInitialPaths = ["/normal"];
vm.runInNewContext(fs.readFileSync(process.argv[2], "utf8"), { window, document, performance, setTimeout, clearTimeout, requestAnimationFrame: fn => fn() });
window.dirGroup.externalAccepted(1);
const firstSidebar = ids["#external-sidebar"].children[0];
firstSidebar.querySelector(".path").focus();
firstSidebar.querySelector(".path").value = "/typing";
const beforeFirstCompletion = externalCompleteCalls.length;
window.dirGroup.openExternalRequest({ sequence: 1, path: "/first", listing: { path: "/first", entries: [] } });
assert.equal(externalCompleteCalls.length, beforeFirstCompletion);
assert.equal(firstSidebar.querySelector(".path").value, "/typing");
firstSidebar.querySelector(".path").fire("keydown", { key: "Escape" });
flush();
assert.equal(firstSidebar.querySelector(".path").value, "/first");
assert.equal(externalCompleteCalls.length, beforeFirstCompletion + 1);

// Opening trash waits while the external pane has an uncommitted path.
firstSidebar.querySelector(".path").focus();
firstSidebar.querySelector(".path").fire("compositionstart");
const trashCallsBeforeIme = trashCalls.length;
ids["#open-trash"].events.click.at(-1)();
assert.equal(trashCalls.length, trashCallsBeforeIme);
find(ids[".pane-bar-row"], node => node.tag === "button" && node.textContent === "キャンセル")[0].fire("click");
firstSidebar.querySelector(".path").fire("compositionend");
firstSidebar.querySelector(".path").value = "/unfinished";
const trashCallsBeforePending = trashCalls.length;
ids["#open-trash"].events.click.at(-1)();
assert.equal(trashCalls.length, trashCallsBeforePending);
assert.equal(firstSidebar.querySelector(".path").value, "/unfinished");
const pendingCancel = find(ids[".pane-bar-row"], node => node.tag === "button" && node.textContent === "キャンセル");
assert.ok(pendingCancel.length);
pendingCancel[0].fire("click");
firstSidebar.querySelector(".path").fire("keydown", { key: "Escape" });
flush();

// Trash uses its own controls and an accepted external request cancels confirmation.
ids["#open-trash"].events.click.at(-1)();
const trashListCall = trashCalls.at(-1);
assert.equal(trashListCall.action, "list");
window.dirGroup.receiveTrash({ type: "listing", requestId: trashListCall.requestId, generation: 7,
  entries: [{ id: "opaque", name: "item", original: "/original", deleted: "" }] });
let trashPanel = ids["#external-sidebar"].children.find(child => child.className === "trash-panel");
const buttons = () => find(trashPanel, node => node.tag === "button");
buttons().find(button => button.textContent === "表示中を全選択").fire("click");
buttons().find(button => button.textContent === "選択を元の場所に戻す").fire("click");
assert.ok(buttons().some(button => button.textContent === "復元する"));
window.dirGroup.externalAccepted(2);
assert.ok(!buttons().some(button => button.textContent === "復元する"));
assert.equal(find(trashPanel, node => node.tag === "input").length, 0);
window.dirGroup.receiveTrash({ type: "listing", requestId: trashListCall.requestId, generation: 7,
  entries: [{ id: "opaque", name: "late", original: "/original", deleted: "" }] });
assert.equal(find(trashPanel, node => node.tag === "input").length, 0);
window.dirGroup.openExternalRequest({ sequence: 2, path: "/after-trash", listing: { path: "/after-trash", entries: [] } });
assert.equal(trashPanel.hidden, true);
assert.equal(firstSidebar.querySelector(".path").value, "/after-trash");

// A late listing or error must not replace the most recent listing.
ids["#open-trash"].events.click.at(-1)();
const listingA = trashCalls.at(-1);
buttons().find(button => button.textContent === "更新").fire("click");
const listingB = trashCalls.at(-1);
window.dirGroup.receiveTrash({type:"listing", requestId:listingB.requestId, generation:9,
  entries:[{id:"new", name:"new", original:"/new", deleted:""}]});
window.dirGroup.receiveTrash({type:"listing", requestId:listingA.requestId, generation:8,
  entries:[], error:"late error"});
assert.ok(find(trashPanel, node => node.textContent === "new — /new ").length);
assert.ok(!find(trashPanel, node => String(node.textContent || "").includes("late error")).length);
window.dirGroup.receiveTrash({type:"listing", requestId:listingB.requestId, generation:9,
  entries:Array.from({length:100}, (_, i) => ({id:String(i), name:String(i), original:"/x", deleted:""}))});
buttons().find(button => button.textContent === "表示中を全選択").fire("click");
buttons().find(button => button.textContent === "選択を元の場所に戻す").fire("click");
buttons().find(button => button.textContent === "復元する").fire("click");
assert.equal(trashCalls.at(-1).ids.length, 100);
window.dirGroup.receiveTrash({type:"started", id:10});
buttons().find(button => button.textContent === "戻る／閉じる").fire("click");
assert.equal(trashCalls.at(-1).action, "invalidate");
assert.equal(trashPanel.hidden, false);
window.dirGroup.receiveTrash({type:"results", results:[], running:false});
assert.equal(trashPanel.hidden, false);
ids["#open-trash"].events.click.at(-1)();
assert.equal(trashPanel.hidden, false);
buttons().find(button => button.textContent === "戻る／閉じる").fire("click");
assert.equal(trashPanel.hidden, true);
assert.equal(firstSidebar.querySelector(".path").value, "/after-trash");

// A background refresh retains a normal pane's dirty input and selection,
// including when an external request arrives and a stale response is delivered.
const q4Normal = find(workspace, node => node.className === "pane" && node.dataset.paneId === "1")[0];
window.dirGroup.receiveDirectory({paneId:"1", path:"/home/test", entries:[{name:"keep", directory:false}]});
q4Normal.querySelector(".entry-list").children[0].fire("click");
q4Normal.querySelector(".path").value = "/unfinished-normal";
firstSidebar.querySelector(".path").focus();
window.dirGroup.receiveTrash({type:"results", results:[], running:false, refresh:true});
const q4Refresh = directoryCalls.filter(call => call.paneId === "1").at(-1);
window.dirGroup.externalAccepted(3);
window.dirGroup.receiveDirectory({paneId:"1", requestId:q4Refresh.requestId - 1,
  path:"/stale", entries:[]});
window.dirGroup.receiveDirectory({paneId:"1", requestId:q4Refresh.requestId,
  path:"/home/test", entries:[{name:"keep", directory:false}]});
assert.equal(q4Normal.querySelector(".path").value, "/unfinished-normal");
assert.equal(q4Normal.querySelector(".selected-name").textContent, "keep");
