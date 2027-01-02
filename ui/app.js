(() => {
  const startupJsStart = window.dpaneStartupTiming ? performance.now() : 0;
  function reportStartup(event, extra = {}) {
    if (!window.dpaneStartupTiming) return;
    if (window.dpaneStartupSummary && !["dom-content-loaded", "window-load", "dom-already", "load-already"].includes(event)) return;
    window.webkit.messageHandlers.startupDetail.postMessage({
      event, elapsed: performance.now() - startupJsStart, ...extra
    });
  }
  function reportResourceTimings() {
    if (typeof performance.getEntriesByType !== "function") {
      reportStartup("performance-unavailable");
      return;
    }
    const relativeTime = value => Number.isFinite(value) && value > 0 ? value - startupJsStart : null;
    const entries = performance.getEntriesByType("resource");
    reportStartup("resource-summary", { count: entries.length });
    entries.slice(0, 30).forEach(entry => {
      const name = entry.name.split(/[?#]/, 1)[0];
      const kind = name.endsWith("/style.css") ? "style.css" : name.endsWith("/app.js") ? "app.js" : "other";
      reportStartup("resource", {
        kind, start: relativeTime(entry.startTime), end: relativeTime(entry.responseEnd), duration: entry.duration
      });
    });
    const navigation = performance.getEntriesByType("navigation")[0];
    if (!navigation) {
      reportStartup("navigation-unavailable");
      return;
    }
    reportStartup("navigation", {
      domStart: relativeTime(navigation.domContentLoadedEventStart),
      domEnd: relativeTime(navigation.domContentLoadedEventEnd),
      loadStart: relativeTime(navigation.loadEventStart),
      loadEnd: relativeTime(navigation.loadEventEnd)
    });
  }
  reportStartup("js-start");
  if (window.dpaneStartupTiming) {
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", () => reportStartup("dom-content-loaded"), { once: true });
    } else reportStartup("dom-already");
    if (document.readyState !== "complete") {
      window.addEventListener("load", () => {
        reportStartup("window-load");
        if (!window.dpaneStartupSummary) setTimeout(reportResourceTimings, 0);
      }, { once: true });
    } else {
      reportStartup("load-already");
      if (!window.dpaneStartupSummary) setTimeout(reportResourceTimings, 0);
    }
  }
  const workspace = document.querySelector("#workspace");
  const sidebar = document.querySelector("#external-sidebar");
  const sidebarButton = document.querySelector("#toggle-external-sidebar");
  const sidebarResizer = document.querySelector("#sidebar-resizer");
  const addNormalButton = document.querySelector("#add-normal-pane");
  const openSidebarNormalButton = document.querySelector("#open-sidebar-normal");
  // Number shortcuts remain limited to eight when the pane retention limit changes.
  const PANE_SHORTCUT_COUNT = 8;
  const ENTRY_COLUMN_MIN_WIDTH = 240;
  const FILE_ICON_TYPES = new Set(["text", "document", "code", "image", "audio", "video", "archive", "executable", "unknown", "broken-link"]);
  const defaultPaths = ["~", "~/Downloads", "~/Documents", "~/Pictures"];
  const panes = new Map();
  const scaleInput = document.querySelector("#ui-scale");
  const scaleValue = document.querySelector("#ui-scale-value");
  const hiddenEntriesInput = document.querySelector("#show-hidden-entries");
  const shortcutHintsInput = document.querySelector("#show-shortcut-hints");
  const showAllErrorsInput = document.querySelector("#show-all-errors");
  const startupPaneCountInput = document.querySelector("#startup-pane-count");
  const maxVisiblePanesInput = document.querySelector("#max-visible-panes");
  const viewMenu = document.querySelector(".view-menu");
  const helpMenu = document.querySelector(".help-menu");
  const settingsMenu = document.querySelector(".settings-menu");
  let keybindings = window.dpaneKeybindings;
  const bookmarkButton = document.querySelector("#bookmark-menu-button");
  const bookmarkPopup = document.querySelector("#bookmark-popup");
  let bookmarkPaths = window.dpaneInitialBookmarks?.paths || [];
  let bookmarkError = window.dpaneInitialBookmarks?.error || "";
  const shortcutPage = document.querySelector("#shortcut-page");
  const openShortcutsButton = document.querySelector("#open-shortcuts");
  const closeShortcutsButton = document.querySelector("#close-shortcuts");
  const initialSettings = window.dpaneInitialViewSettings;
  if (initialSettings) {
    scaleInput.value = String(initialSettings.uiScale);
    scaleValue.textContent = `${initialSettings.uiScale}%`;
    hiddenEntriesInput.checked = initialSettings.showHiddenEntries;
    shortcutHintsInput.checked = initialSettings.showShortcutHints;
    startupPaneCountInput.value = String(initialSettings.startupPaneCount);
    maxVisiblePanesInput.value = String(initialSettings.maxVisiblePanes ?? 8);
  }
  let showHiddenEntries = hiddenEntriesInput.checked;
  let paneScale = initialSettings?.paneScale ?? 100;
  let sidebarWidth = initialSettings?.sidebarWidth ?? 360;
  sidebar.style.flexBasis = `${sidebarWidth}px`;
  document.body.style.setProperty("--ui-scale", String(Number(scaleInput.value) / 100));
  document.body.style.setProperty("--pane-scale", String(paneScale / 100));
  let showShortcutHints = shortcutHintsInput.checked;
  const startupPaneCount = Number(startupPaneCountInput.value);
  const initialPaths = Array.isArray(window.dpaneInitialPaths) ? window.dpaneInitialPaths : null;
  const initialPaneCount = initialPaths === null ? startupPaneCount : initialPaths.length;
  let maxVisiblePanes = Number(maxVisiblePanesInput.value || 0);
  let nextPaneId = 1;
  let layout;
  let activePane;
  let sidebarPane = null;
  let maximizedPaneId = null;
  const paneBar = document.querySelector("#pane-bar");
  const minimizedButton = document.querySelector("#minimized-button");
  const minimizedList = document.querySelector("#minimized-list");
  const errorLogButton = document.querySelector("#error-log-button");
  const errorLogPanel = document.querySelector("#error-log-panel");
  let errorLogState = window.dpaneInitialErrorLog || { records: [], unconfirmed: 0, discarded: 0, saveError: null };
  let paneDrag = null;
  let paneReplacementOpen = false;
  let externalCandidate = null;
  let lastExternalCompleted = 0;
  let lastExternalAccepted = 0;
  let trashMode = false;
  let trashWasHidden = false;
  let trashPending = false;
  let trashRunning = false;
  let trashConfirm = false;
  let trashRequest = 0;
  let trashGeneration = null;
  let trashEntries = [];
  const trashSelected = new Set();
  const trashPanel = document.createElement("section");
  trashPanel.className = "trash-panel";
  trashPanel.tabIndex = -1;
  trashPanel.hidden = true;
  trashPanel.setAttribute("aria-label", "ゴミ箱");
  const trashResults = document.createElement("section");
  trashResults.className = "trash-results";
  trashResults.setAttribute("aria-live", "polite");
  document.querySelector(".pane-bar-row").append(trashResults);
  const trashPendingNotice = document.createElement("span");
  trashPendingNotice.setAttribute("role", "status");
  document.querySelector(".pane-bar-row").append(trashPendingNotice);
  const trashSend = data => window.webkit.messageHandlers.trashOperation.postMessage(data);

  function updateExternalNotice() {
    if (sidebarPane?.view?.externalNotice) {
      sidebarPane.view.externalNotice.hidden = lastExternalAccepted <= lastExternalCompleted;
    }
  }

  // Selecting a normal pane does not discard an accepted sidebar request.
  function cancelExternalDisplay() {}

  function externalDisplayBlocked() {
    const pane = sidebarPane;
    if (trashMode) return trashRunning;
    return paneReplacementOpen || !!paneDrag || !!(pane?.view &&
      (pane.composingPath || pane.view.input.value !== (pane.hasLocation ? displayPath(pane.path) : "") ||
       pane.pendingDirectory || pane.pendingActions));
  }

  function showExternalCandidate() {
    if (!externalCandidate) { maybeOpenTrash(); return; }
    if (externalDisplayBlocked()) return;
    if (trashMode) leaveTrashForExternal();
    const request = externalCandidate;
    externalCandidate = null;
    if (request.listing.error) {
      recordError("external", request.path, request.listing.error);
    } else {
      showSidebar(false, false);
      const pane = sidebarPane;
      pane.pendingDirectory = { historyAction: "navigate", path: request.path, external: true };
      window.dirGroup.receiveDirectory({ ...request.listing, paneId: pane.id });
    }
    lastExternalCompleted = request.sequence;
    updateExternalNotice();
    window.webkit.messageHandlers.externalRequestComplete.postMessage({ sequence: request.sequence, generation: request.generation });
    setTimeout(maybeOpenTrash, 0);
  }
  const initialPaneIds = new Set(Array.from({ length: initialPaneCount }, (_value, index) => String(index + 1)));
  const pendingInitialListings = window.dpaneStartupTiming ? new Set(initialPaneIds) : null;
  const initialReplyRequests = window.dpaneStartupReply ? new Set(initialPaneIds) : null;

  function markInitialListingRendered(paneId) {
    if (!pendingInitialListings || !pendingInitialListings.delete(paneId) || pendingInitialListings.size) return;
    requestAnimationFrame(() => requestAnimationFrame(() => {
      window.webkit.messageHandlers.startupPaint.postMessage({});
    }));
  }

  function saveViewSettings() {
    window.webkit.messageHandlers.saveViewSettings.postMessage({
      uiScale: Number(scaleInput.value), paneScale, showHiddenEntries, showShortcutHints, startupPaneCount: Number(startupPaneCountInput.value), maxVisiblePanes, sidebarWidth
    });
  }

  function matchesShortcut(event, name) {
    const parts = keybindings[name].split("+");
    const key = parts.pop();
    const eventKey = (event.key === "Tab" || event.key === "ISO_Left_Tab" || event.code === "Tab") ? "Tab"
      : (event.shiftKey && /^Digit[0-9]$/.test(event.code || "") ? event.code.slice(-1) : event.key.toUpperCase());
    return eventKey === (key === "Tab" ? key : key.toUpperCase()) &&
      !!event.ctrlKey === parts.includes("Ctrl") && (!!event.shiftKey || event.key === "ISO_Left_Tab") === parts.includes("Shift") &&
      !!event.altKey === parts.includes("Alt") && !!event.metaKey === parts.includes("Meta");
  }

  function updateShortcutLabels(statusIsDefault = new Map()) {
    document.querySelectorAll("[data-bindings]").forEach(node => {
      node.textContent = node.dataset.bindings.split(" ").map(name => keybindings[name]).join(" / ");
    });
    document.querySelector("#shortcut-menu-key").textContent = keybindings.showShortcuts;
    panes.forEach(pane => {
      if (!pane.view) return;
      pane.view.element.querySelector(".split-horizontal").title = `右にペインを追加 (${keybindings.splitRight})`;
      pane.view.element.querySelector(".split-vertical").title = `下にペインを追加 (${keybindings.splitDown})`;
      pane.view.element.querySelector(".toggle-times").title = `更新日時の表示切替 (${keybindings.toggleTimes})`;
      if (statusIsDefault.get(pane)) pane.view.status.textContent = defaultStatus(pane);
    });
  }

  function closeShortcuts() {
    shortcutPage.hidden = true;
    focusPane(activePane);
  }

  function openShortcuts() {
    helpMenu.open = false;
    shortcutPage.hidden = false;
    closeShortcutsButton.focus();
  }

  function displayPath(path) {
    return path.startsWith("/home/") ? path.replace(/^\/home\/[^/]+/, "~") : path;
  }

  function requestDirectory(pane, path, historyAction = "navigate") {
    if (!pane.view) return;
    closeIncrementalSearch(pane);
    const requestId = ++pane.directoryRequestId;
    pane.pendingDirectory = { id: requestId, historyAction, path };
    pane.view.backButton.disabled = true;
    pane.view.status.textContent = "読み込み中…";
    pane.view.status.className = "status";
    if (initialReplyRequests?.delete(pane.id)) {
      window.webkit.messageHandlers.initialDirectoryReply.postMessage({ paneId: pane.id, path, requestId })
        .then(response => window.dirGroup.receiveDirectory(response))
        .catch(() => window.dirGroup.receiveDirectory({ paneId: pane.id, requestId, error: "一覧を取得できませんでした。" }));
      return;
    }
    window.webkit.messageHandlers.directoryListing.postMessage({ paneId: pane.id, path, requestId });
  }

  function hideCompletion(pane, invalidate = true) {
    const state = pane.view.completion;
    if (!state) return;
    clearTimeout(state.timer);
    state.list.hidden = true;
    state.selected = -1;
    if (invalidate) {
      state.id++;
      state.result = null;
      state.wantTab = false;
      state.active = false;
    }
  }

  function requestCompletion(pane, wantTab = false, delay = 150) {
    const state = pane.view.completion;
    clearTimeout(state.timer);
    state.id++;
    state.value = pane.view.input.value;
    state.cursor = pane.view.input.selectionStart;
    state.selected = -1;
    state.result = null;
    state.wantTab = wantTab;
    state.active = true;
    state.list.hidden = true;
    const id = state.id;
    const prefix = state.value.slice(0, state.cursor);
    if (pane.view.input.selectionEnd !== state.cursor || !(prefix.startsWith("/") || prefix.startsWith("~/"))) { state.active = false; return; }
    const send = () => {
      state.timer = null;
      if (document.activeElement !== pane.view.input || id !== state.id) return;
      window.webkit.messageHandlers.pathCompletion.postMessage({ paneId: pane.id, requestId: id, path: prefix });
    };
    if (delay === 0) send();
    else state.timer = setTimeout(send, delay);
  }

  function positionCompletion(pane) {
    const rect = pane.view.input.getBoundingClientRect();
    const list = pane.view.completion.list;
    const zoom = Number(scaleInput.value) / 100;
    list.style.left = `${rect.left / zoom}px`;
    list.style.top = `${rect.bottom / zoom}px`;
    list.style.width = `${rect.width / zoom}px`;
  }

  function positionFixedMenu(element, event) {
    const zoom = Number(scaleInput.value) / 100;
    const rect = element.getBoundingClientRect();
    element.style.left = `${Math.max(0, Math.min(event.clientX, window.innerWidth - rect.width)) / zoom}px`;
    element.style.top = `${Math.max(0, Math.min(event.clientY, window.innerHeight - rect.height)) / zoom}px`;
  }

  function renderCompletion(pane) {
    const state = pane.view.completion;
    const result = state.result;
    state.list.replaceChildren();
    if (!result || !result.candidates.length) { state.list.hidden = true; return; }
    result.candidates.forEach((name, index) => {
      const button = document.createElement("button");
      button.type = "button";
      button.tabIndex = -1;
      button.className = "completion-option";
      button.textContent = `${name}/`;
      button.setAttribute("role", "option");
      button.setAttribute("aria-selected", String(index === state.selected));
      button.classList.toggle("selected", index === state.selected);
      button.addEventListener("pointerdown", event => event.preventDefault());
      button.addEventListener("click", () => applyCompletion(pane, name, true));
      state.list.append(button);
    });
    if (result.count > result.candidates.length) {
      const note = document.createElement("div");
      note.className = "completion-note";
      note.textContent = `${result.count} 件中 ${result.candidates.length} 件を表示`;
      state.list.append(note);
    }
    positionCompletion(pane);
    state.list.hidden = false;
    if (state.selected >= 0) state.list.children[state.selected].scrollIntoView({ block: "nearest" });
  }

  function applyCompletion(pane, name, complete) {
    const state = pane.view.completion;
    if (!name || document.activeElement !== pane.view.input || pane.view.input.value !== state.value || pane.view.input.selectionStart !== state.cursor) return;
    const left = state.value.slice(0, state.cursor);
    const parent = left.slice(0, left.lastIndexOf("/") + 1);
    const afterCursor = state.value.slice(state.cursor);
    const slash = afterCursor.indexOf("/");
    const rest = slash < 0 ? "" : afterCursor.slice(slash);
    const suffix = complete ? (rest || "/") : rest;
    pane.view.input.value = parent + name + suffix;
    const cursor = parent.length + name.length + (complete ? 1 : 0);
    pane.view.input.setSelectionRange(cursor, cursor);
    if (complete) {
      hideCompletion(pane);
      requestCompletion(pane);
    } else {
      state.value = pane.view.input.value;
      state.cursor = cursor;
      state.selected = -1;
      renderCompletion(pane);
    }
  }

  function setupCompletion(pane) {
    const list = document.createElement("div");
    list.className = "path-completions";
    list.hidden = true;
    list.setAttribute("role", "listbox");
    document.body.append(list);
    pane.view.completion = { list, id: pane.completionGeneration || 0, selected: -1, result: null, timer: null, wantTab: false, active: false };
    pane.view.input.addEventListener("input", () => requestCompletion(pane));
    pane.view.input.addEventListener("click", () => requestCompletion(pane));
    pane.view.input.addEventListener("blur", () => hideCompletion(pane));
    pane.view.input.addEventListener("keyup", event => {
      if (["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) requestCompletion(pane);
    });
    pane.view.input.addEventListener("keydown", event => {
      const state = pane.view.completion;
      if (event.isComposing) return;
      if (event.key === "Tab" && !event.shiftKey && !event.ctrlKey && !event.altKey && !event.metaKey) {
        event.preventDefault();
        if (pane.view.input.value === "~") {
          pane.view.input.value = "~/";
          requestCompletion(pane);
        } else if (state.result && state.value === pane.view.input.value && state.cursor === pane.view.input.selectionStart) {
          applyCompletion(pane, state.result.common, state.result.count === 1);
        } else requestCompletion(pane, true, 0);
      } else if ((event.key === "ArrowDown" || event.key === "ArrowUp") && !state.list.hidden && state.result) {
        event.preventDefault();
        const count = state.result.candidates.length;
        state.selected = state.selected < 0 ? (event.key === "ArrowDown" ? 0 : count - 1)
          : (state.selected + (event.key === "ArrowDown" ? 1 : -1) + count) % count;
        renderCompletion(pane);
      } else if (event.key === "Enter" && state.selected >= 0 && !state.list.hidden) {
        event.preventDefault();
        event.stopImmediatePropagation();
        applyCompletion(pane, state.result.candidates[state.selected], true);
      } else if (event.key === "Escape" && state.active) {
        event.preventDefault();
        hideCompletion(pane);
      }
    });
  }

  function requestOpen(pane, path, choose = false, setDefault = false) {
    pane.pendingActions = (pane.pendingActions || 0) + 1;
    pane.view.status.textContent = "ファイルを開いています…";
    pane.view.status.className = "status";
    window.webkit.messageHandlers.fileOpen.postMessage({ paneId: pane.id, path, choose, setDefault });
  }

  function fileAction(pane, action) {
    const [entry] = selectedEntries(pane);
    if (selectedEntries(pane).length !== 1 || entry.directory) return;
    const path = `${pane.path}/${entry.name}`;
    if (action === "execute") {
      pane.pendingActions = (pane.pendingActions || 0) + 1;
      pane.view.status.textContent = "実行するファイルを確認しています…";
      pane.view.status.className = "status";
      window.webkit.messageHandlers.fileExecute.postMessage({ paneId: pane.id, path });
    } else requestOpen(pane, path, action === "choose", action === "set_default");
  }

  function fileOperation(pane, action) {
    const usesFolder = ["paste", "new_folder", "new_file"].includes(action);
    const entries = selectedEntries(pane);
    if (!usesFolder && !entries.length) return;
    if (action === "rename" && entries.length !== 1) return;
    const request = { paneId: pane.id, action, path: pane.path };
    if (!usesFolder) request.paths = entries.map(entry => `${pane.path}/${entry.name}`);
    pane.view.status.textContent = "ファイル操作を処理しています…";
    pane.pendingActions = (pane.pendingActions || 0) + 1;
    pane.view.status.className = "status";
    window.webkit.messageHandlers.fileOperation.postMessage(request);
  }

  const menu = document.createElement("div");
  menu.className = "file-menu";
  menu.hidden = true;
  menu.setAttribute("role", "menu");
  for (const [label, action] of [["開く", "open"], ["別のアプリで開く", "choose"], ["既定のアプリを変更", "set_default"], ["実行", "execute"], ["名前を変更", "rename"], ["新しいフォルダ", "new_folder"], ["新しいファイル", "new_file"]]) {
    const button = document.createElement("button");
    button.textContent = label;
    button.dataset.action = action;
    button.setAttribute("role", "menuitem");
    button.addEventListener("click", () => {
      menu.hidden = true;
      if (activePane) {
        if (action.startsWith("new_") || action === "rename") fileOperation(activePane, action);
        else fileAction(activePane, action);
      }
    });
    menu.append(button);
  }
  document.body.append(menu);
  document.addEventListener("pointerdown", event => {
    if (!menu.contains(event.target)) menu.hidden = true;
    if (!viewMenu.contains(event.target)) viewMenu.open = false;
  });

  function showFileMenu(event, pane, index) {
    event.preventDefault();
    if (index >= 0 && !pane.selectedNames.has(pane.listing.entries[index].name)) selectEntry(pane, index, false);
    focusPane(pane);
    const selected = selectedEntries(pane);
    const isFile = selected.length === 1 && !selected[0].directory;
    menu.querySelectorAll("button").forEach(button => {
      const action = button.dataset.action;
      button.hidden = action === "rename" ? selected.length !== 1 : !action.startsWith("new_") && !isFile;
    });
    menu.hidden = false;
    positionFixedMenu(menu, event);
  }

  function setActivePane(pane) {
    if (activePane && activePane !== pane) closeIncrementalSearch(activePane);
    activePane = pane;
    panes.forEach(item => item.view?.element.classList.toggle("focused", item === pane));
  }

  function focusPane(pane) {
    if (!pane) return;
    setActivePane(pane);
    requestAnimationFrame(() => {
      if (activePane === pane && panes.has(pane.id)) pane.view.element.focus({ preventScroll: true });
    });
  }

  function normalPanes() {
    return [...panes.values()].filter(pane => pane.kind === "normal");
  }

  function visiblePanes() {
    function collect(node) {
      if (!node) return [];
      return node.paneId ? [panes.get(node.paneId)] : [...collect(node.first), ...collect(node.second)];
    }
    return collect(layout);
  }

  function splitNode(first, second, direction) {
    return { first, second, direction, ratio: 0.5 };
  }

  function paneNode(pane) {
    return { paneId: pane.id };
  }

  function isMinimized(pane) {
    return !visiblePanes().includes(pane);
  }

  function replacePane(node, pane, replacement) {
    if (node.paneId === pane.id) return replacement;
    if (!node.paneId) {
      node.first = replacePane(node.first, pane, replacement);
      node.second = replacePane(node.second, pane, replacement);
    }
    return node;
  }

  function removePane(node, pane) {
    if (!node) return null;
    if (node.paneId) return node.paneId === pane.id ? null : node;
    node.first = removePane(node.first, pane);
    node.second = removePane(node.second, pane);
    if (!node.first) return node.second;
    if (!node.second) return node.first;
    return node;
  }

  function siblingOf(node, pane) {
    if (!node || node.paneId) return null;
    if (node.first.paneId === pane.id) return node.second;
    if (node.second.paneId === pane.id) return node.first;
    return siblingOf(node.first, pane) || siblingOf(node.second, pane);
  }

  function firstPane(node) {
    return node.paneId ? panes.get(node.paneId) : firstPane(node.first);
  }

  function renderLayout() {
    function render(node) {
      if (node.paneId) return panes.get(node.paneId).view.element;
      const split = document.createElement("div");
      split.className = `split ${node.direction}`;
      const first = document.createElement("div");
      const second = document.createElement("div");
      first.className = second.className = "split-child";
      const divider = document.createElement("div");
      divider.className = "divider";
      divider.title = node.direction === "horizontal" ? "左右の幅を変更" : "上下の高さを変更";
      const applyRatio = () => {
        first.style.flex = `${node.ratio} 1 0`;
        second.style.flex = `${1 - node.ratio} 1 0`;
      };
      applyRatio();
      divider.addEventListener("pointerdown", event => {
        event.preventDefault();
        divider.setPointerCapture(event.pointerId);
        divider.classList.add("dragging");
      });
      divider.addEventListener("pointermove", event => {
        if (!divider.hasPointerCapture(event.pointerId)) return;
        const bounds = split.getBoundingClientRect();
        const horizontal = node.direction === "horizontal";
        const total = (horizontal ? bounds.width : bounds.height) - 6;
        if (total <= 0) return;
        const position = (horizontal ? event.clientX - bounds.left : event.clientY - bounds.top) - 3;
        node.ratio = Math.max(0.1, Math.min(0.9, position / total));
        applyRatio();
        requestAnimationFrame(() => visiblePanes().forEach(updateEntryColumnCount));
      });
      divider.addEventListener("lostpointercapture", () => divider.classList.remove("dragging"));
      first.append(render(node.first));
      second.append(render(node.second));
      split.append(first, divider, second);
      return split;
    }
    workspace.replaceChildren(...(maximizedPaneId ? [panes.get(maximizedPaneId).view.element] : layout ? [render(layout)] : []));
    panes.forEach(pane => {
      if (!pane.view) return;
      const button = pane.view.element.querySelector(".maximize-pane");
      button.textContent = pane.id === maximizedPaneId ? "❐" : "□";
      button.title = pane.id === maximizedPaneId ? "最大化を解除" : "このペインを最大化";
      button.setAttribute("aria-label", button.title);
    });
    renderPaneBar();
    requestAnimationFrame(() => visiblePanes().forEach(updateEntryColumnCount));
  }

  function clearMaximized() {
    if (!maximizedPaneId) return;
    maximizedPaneId = null;
    if (activePane && activePane.kind === "normal" && !visiblePanes().includes(activePane)) setActivePane(visiblePanes()[0] || null);
    renderLayout();
  }

  function toggleMaximized(pane) {
    hideCompletion(pane);
    if (maximizedPaneId === pane.id && isMinimized(pane)) {
      clearMaximized();
      if (activePane) focusPane(activePane);
      return;
    }
    maximizedPaneId = maximizedPaneId === pane.id ? null : pane.id;
    renderLayout();
    focusPane(pane);
  }

  function renderPaneBar() {
    const displayed = visiblePanes();
    const buttons = normalPanes().map(pane => {
      if (!pane.barButton) {
        pane.barButton = document.createElement("button");
        pane.barButton.type = "button";
        pane.barButton.addEventListener("click", () => {
          cancelExternalDisplay();
          if (pane.id === maximizedPaneId && isMinimized(pane)) {
            clearMaximized();
            if (activePane) focusPane(activePane);
          } else if (isMinimized(pane)) restorePane(pane);
          else toggleMaximized(pane);
        });
      }
      const minimized = isMinimized(pane);
      const maximized = pane.id === maximizedPaneId;
      const state = maximized ? "最大化中" : minimized ? "最小化中" : "表示中";
      pane.barButton.className = maximized ? "pane-bar-maximized" : minimized ? "pane-bar-minimized" : "pane-bar-visible";
      const name = pane.path.split("/").filter(Boolean).pop() || "/";
      const index = displayed.indexOf(pane);
      const label = index < 0 ? name : `${index + 1}: ${name}`;
      pane.barButton.textContent = label;
      const title = pane.view?.element.querySelector(".pane-title");
      if (title) { title.textContent = label; title.title = pane.path; }
      pane.barButton.title = pane.path;
      pane.barButton.setAttribute("aria-label", `${pane.barButton.textContent}、${state}、${pane.path}`);
      return pane.barButton;
    });
    const current = Array.from(paneBar.children);
    if (current.length !== buttons.length || buttons.some((button, index) => current[index] !== button)) {
      paneBar.replaceChildren(...buttons);
    }
  }

  function closeMinimizedList() {
    minimizedList.hidden = true;
    minimizedButton.setAttribute("aria-expanded", "false");
  }

  function openMinimizedList() {
    minimizedList.replaceChildren();
    const minimized = normalPanes().filter(isMinimized);
    if (!minimized.length) {
      const message = document.createElement("p");
      message.textContent = "最小化したペインはありません。";
      minimizedList.append(message);
    }
    minimized.forEach(pane => {
      const button = document.createElement("button");
      button.type = "button";
      button.textContent = pane.path.split("/").filter(Boolean).pop() || "/";
      button.title = pane.path;
      button.addEventListener("click", () => { cancelExternalDisplay(); closeMinimizedList(); restorePane(pane); });
      minimizedList.append(button);
    });
    minimizedList.hidden = false;
    minimizedButton.setAttribute("aria-expanded", "true");
  }

  function recordError(kind, target, message) {
    const bounded = value => value.length > 60000 ? `${value.slice(0, 60000)}…（一部省略）` : value;
    window.webkit.messageHandlers.errorLog.postMessage({ action: "record", kind, target: bounded(target || ""), message: bounded(String(message)) });
  }

  function renderErrorLog() {
    const scrollTop = errorLogPanel.scrollTop;
    errorLogButton.textContent = `エラー ${errorLogState.unconfirmed}${errorLogState.saveError ? "・保存失敗" : ""}`;
    errorLogPanel.replaceChildren();
    if (errorLogState.saveError) {
      const warning = document.createElement("p");
      warning.className = "error-log-save-error";
      warning.textContent = errorLogState.loadError
        ? `既存のログを読み込めません: ${errorLogState.loadError}\n既存ファイルを退避または修復してから再起動してください。保存できていない記録は終了すると失われます。`
        : `ログの保存に失敗しました: ${errorLogState.saveError}\n保存できていない記録は終了すると失われる場合があります。`;
      const retry = document.createElement("button");
      retry.type = "button";
      retry.textContent = "保存を再試行";
      retry.addEventListener("click", () => window.webkit.messageHandlers.errorLog.postMessage({ action: "retry" }));
      errorLogPanel.append(warning);
      if (!errorLogState.loadError) errorLogPanel.append(retry);
    }
    if (errorLogState.discarded) {
      const discarded = document.createElement("p");
      discarded.textContent = `容量上限により古い記録 ${errorLogState.discarded} 件を削除しました。未確認の記録も含まれる場合があります。`;
      errorLogPanel.append(discarded);
    }
    const records = showAllErrorsInput.checked ? errorLogState.records : errorLogState.records.filter(record => !record.confirmed);
    if (!records.length) {
      const empty = document.createElement("p");
      empty.textContent = showAllErrorsInput.checked ? "エラーの記録はありません。" : "未確認のエラーはありません。";
      errorLogPanel.append(empty);
    }
    [...records].reverse().forEach(record => {
      const row = document.createElement("article");
      row.className = "error-log-record";
      const details = document.createElement("p");
      const kind = { directory: "フォルダの読み込み", bookmark: "ブックマーク", open: "ファイルを開く", file_operation: "ファイル操作" }[record.kind] || record.kind;
      details.textContent = `${record.confirmed ? "確認済み" : "未確認"} · ${kind}\n${record.target}\n${record.message}${record.truncated ? " …（一部省略）" : ""}\n初回: ${record.first} / 最終: ${record.last} / ${record.count}回`;
      row.append(details);
      if (!record.confirmed) {
        const confirm = document.createElement("button");
        confirm.type = "button";
        confirm.textContent = "確認済みにする";
        confirm.addEventListener("click", () => window.webkit.messageHandlers.errorLog.postMessage({ action: "confirm", id: record.id }));
        row.append(confirm);
      }
      errorLogPanel.append(row);
    });
    if (Number.isFinite(scrollTop)) errorLogPanel.scrollTop = scrollTop;
  }

  function minimizePane(pane) {
    if (pane.id === maximizedPaneId && isMinimized(pane)) {
      clearMaximized();
      if (activePane) focusPane(activePane);
      return;
    }
    if (!visiblePanes().includes(pane)) return;
    const savedScroll = { top: pane.view.list.scrollTop, left: pane.view.list.scrollLeft };
    clearMaximized();
    const sibling = siblingOf(layout, pane);
    const next = sibling ? firstPane(sibling) : null;
    hideCompletion(pane);
    closeIncrementalSearch(pane);
    layout = removePane(layout, pane);
    setActivePane(next);
    renderLayout();
    if (!pane.pendingDirectory && !pane.pendingActions && !paneDrag && !pane.composingPath &&
        pane.view.input.value === displayPath(pane.path)) {
      pane.savedScroll = savedScroll;
      destroyPaneView(pane);
      pane.listing = { entries: [], allEntries: [], truncated: false };
      pane.selectedIndex = pane.selectionAnchor = -1;
    } else pane.savedScroll = savedScroll;
    if (next) focusPane(next);
    else paneBar.querySelector("button")?.focus();
  }

  function restorePane(pane) {
    if (!panes.has(pane.id) || !isMinimized(pane)) return;
    if (maxVisiblePanes && visiblePanes().length >= maxVisiblePanes) {
      choosePaneReplacement(pane);
      return;
    }
    clearMaximized();
    const reload = !pane.view;
    if (reload) createPaneView(pane);
    layout = layout ? replacePane(layout, activePane, splitNode(paneNode(activePane), paneNode(pane), "horizontal")) : paneNode(pane);
    renderLayout();
    focusPane(pane);
    if (reload) {
      updateBookmarkButtons();
      pane.selectInitial = false;
      requestDirectory(pane, pane.path, "restore");
    } else restorePaneScroll(pane);
  }

  function choosePaneReplacement(pane) {
    if (paneReplacementOpen) return;
    paneReplacementOpen = true;
    const dialog = document.createElement("div");
    dialog.className = "pane-replacement";
    dialog.setAttribute("role", "dialog");
    dialog.setAttribute("aria-modal", "true");
    dialog.setAttribute("aria-label", "復元するペインの表示方法");
    const panel = document.createElement("div");
    panel.className = "pane-replacement-panel";
    const message = document.createElement("p");
    message.textContent = "表示中のペインと入れ替えるか、最大化してください。";
    panel.append(message);
    const dismiss = () => { dialog.remove(); paneReplacementOpen = false; setTimeout(showExternalCandidate, 0); };
    const close = () => { dismiss(); pane.barButton?.focus(); };
    visiblePanes().forEach((target, index) => {
      const button = document.createElement("button");
      button.type = "button";
      button.textContent = `${index + 1}: ${target.path.split("/").filter(Boolean).pop() || "/"} と入れ替え`;
      button.title = target.path;
      button.addEventListener("click", () => {
        dismiss();
        minimizePane(target);
        restorePane(pane);
      });
      panel.append(button);
    });
    const maximize = document.createElement("button");
    maximize.type = "button";
    maximize.textContent = "最大化して表示";
    maximize.addEventListener("click", () => {
      dismiss();
      clearMaximized();
      const reload = !pane.view;
      if (reload) createPaneView(pane);
      maximizedPaneId = pane.id;
      renderLayout();
      focusPane(pane);
      if (reload) {
        updateBookmarkButtons();
        pane.selectInitial = false;
        requestDirectory(pane, pane.path, "restore");
      } else restorePaneScroll(pane);
    });
    const cancel = document.createElement("button");
    cancel.type = "button";
    cancel.textContent = "キャンセル";
    cancel.addEventListener("click", close);
    dialog.addEventListener("keydown", event => { if (event.key === "Escape") { event.preventDefault(); close(); } });
    panel.append(maximize, cancel);
    dialog.append(panel);
    document.body.append(dialog);
    cancel.focus();
  }

  function restorePaneScroll(pane) {
    if (!pane.savedScroll) return;
    const view = pane.view;
    const saved = pane.savedScroll;
    pane.savedScroll = null;
    requestAnimationFrame(() => requestAnimationFrame(() => {
      if (pane.view !== view || (!visiblePanes().includes(pane) && maximizedPaneId !== pane.id)) return;
      updateEntryColumnCount(pane);
      view.list.scrollTop = saved.top || 0;
      view.list.scrollLeft = saved.left || 0;
    }));
  }

  function addPane(direction, source = activePane, path = source?.path, load = true) {
    if (layout && (!source || !visiblePanes().includes(source))) return;
    clearMaximized();
    if (maxVisiblePanes && visiblePanes().length >= maxVisiblePanes) {
      const visible = visiblePanes();
      const candidates = normalPanes().filter(pane => visible.includes(pane) && (maxVisiblePanes === 1 || pane !== source));
      if (candidates.length) minimizePane(candidates[0]);
    }
    const pane = makePane(path, false, load);
    layout = layout ? replacePane(layout, source, splitNode(paneNode(source), paneNode(pane), direction)) : paneNode(pane);
    renderLayout();
    focusPane(pane);
    return pane;
  }

  function applyVisiblePaneLimit() {
    while (maxVisiblePanes && visiblePanes().length > maxVisiblePanes) {
      const visible = visiblePanes();
      const oldest = normalPanes().find(pane => visible.includes(pane));
      minimizePane(oldest);
    }
  }

  function updateBookmarkButtons() {
    panes.forEach(pane => {
      if (!pane.view?.bookmarkButton) return;
      const registered = bookmarkPaths.includes(pane.path);
      pane.view.bookmarkButton.textContent = registered ? "★" : "☆";
      pane.view.bookmarkButton.setAttribute("aria-label", registered ? "ブックマークを解除" : "ブックマークに登録");
      pane.view.bookmarkButton.title = registered ? "ブックマークを解除" : "ブックマークに登録";
    });
  }

  const bookmarkContext = document.createElement("div");
  bookmarkContext.className = "bookmark-context";
  bookmarkContext.hidden = true;
  document.body.append(bookmarkContext);

  function closeBookmarks() {
    bookmarkPopup.hidden = true;
    bookmarkContext.hidden = true;
    bookmarkButton.setAttribute("aria-expanded", "false");
  }

  function openBookmark(path, pane, newPane = false) {
    if (!layout) newPane = true;
    if (layout && (!pane || !visiblePanes().includes(pane))) return;
    if (maximizedPaneId && pane && pane.id !== maximizedPaneId) clearMaximized();
    closeBookmarks();
    let requestId;
    if (!newPane) {
      requestId = ++pane.directoryRequestId;
      pane.pendingDirectory = { id: requestId, historyAction: "navigate", path };
      pane.view.backButton.disabled = true;
    }
    window.webkit.messageHandlers.bookmarks.postMessage({ action: "open", path, paneId: pane?.id, newPane, requestId });
  }

  function showBookmarkContext(event, path) {
    event.preventDefault();
    bookmarkContext.replaceChildren();
    const addAction = (label, action, disabled = false) => {
      const button = document.createElement("button");
      button.textContent = label;
      button.disabled = disabled;
      button.addEventListener("click", action);
      bookmarkContext.append(button);
      return button;
    };
    addAction("開く", () => openBookmark(path, activePane));
    addAction("新規ペインで開く", () => openBookmark(path, activePane, true));
    const send = document.createElement("div");
    send.className = "bookmark-send";
    const sendButton = document.createElement("button");
    sendButton.textContent = "送る ▶";
    sendButton.disabled = !visiblePanes().length;
    const submenu = document.createElement("div");
    submenu.className = "bookmark-submenu";
    visiblePanes().forEach((pane, index) => {
      const item = document.createElement("button");
      item.textContent = `Pane ${index + 1}へ送る`;
      item.addEventListener("click", () => openBookmark(path, pane));
      submenu.append(item);
    });
    send.append(sendButton, submenu);
    bookmarkContext.append(send);
    addAction("ブックマークを削除", () => {
      bookmarkContext.hidden = true;
      window.webkit.messageHandlers.bookmarks.postMessage({ action: "remove", path });
    });
    bookmarkContext.hidden = false;
    positionFixedMenu(bookmarkContext, event);
    const zoom = Number(scaleInput.value) / 100;
    submenu.classList.toggle("opens-left", event.clientX + bookmarkContext.getBoundingClientRect().width + 170 * zoom > window.innerWidth);
    submenu.classList.toggle("opens-up", event.clientY + panes.size * 35 * zoom > window.innerHeight);
  }

  function renderBookmarks() {
    bookmarkPopup.replaceChildren();
    if (bookmarkError || !bookmarkPaths.length) {
      const message = document.createElement("p");
      message.textContent = bookmarkError || "ブックマークはありません。";
      bookmarkPopup.append(message);
    }
    bookmarkPaths.forEach(path => {
      const row = document.createElement("div");
      row.className = "bookmark-row";
      row.addEventListener("contextmenu", event => showBookmarkContext(event, path));
      const open = document.createElement("button");
      open.className = "bookmark-open";
      open.textContent = `📁 ${path.split("/").filter(Boolean).pop() || "/"}`;
      open.title = path;
      open.addEventListener("click", () => openBookmark(path, activePane));
      const add = document.createElement("button");
      add.textContent = "⊞";
      add.title = "新規ペインで開く";
      add.addEventListener("click", () => openBookmark(path, activePane, true));
      row.append(open, add);
      bookmarkPopup.append(row);
    });
  }

  function closePane(closing = activePane) {
    if (!closing || !panes.has(closing.id)) return;
    if (closing.kind === "normal" && normalPanes().length === 1 && sidebar.hidden) {
      window.webkit.messageHandlers.closeWindow.postMessage({});
      return;
    }
    const wasVisible = visiblePanes().includes(closing);
    clearMaximized();
    const sibling = wasVisible ? siblingOf(layout, closing) : null;
    const next = sibling ? firstPane(sibling) : wasVisible ? null : activePane;
    layout = removePane(layout, closing);
    panes.delete(closing.id);
    if (!next) setActivePane(null);
    else if (activePane === closing) setActivePane(next);
    if (closing.view) destroyPaneView(closing);
    renderLayout();
    if (next) focusPane(next);
    else if (!sidebar.hidden && sidebarPane) focusPane(sidebarPane);
    else paneBar.querySelector("button")?.focus();
  }

  function moveActivePane(offset) {
    cancelExternalDisplay();
    const visible = visiblePanes();
    if (!visible.length) return;
    const currentIndex = Math.max(0, visible.indexOf(activePane));
    const next = visible[(currentIndex + offset + visible.length) % visible.length];
    if (maximizedPaneId && maximizedPaneId !== next.id) {
      maximizedPaneId = next.id;
      renderLayout();
    }
    focusPane(next);
  }

  function focusPaneByNumber(number) {
    cancelExternalDisplay();
    clearMaximized();
    const pane = visiblePanes()[number - 1];
    if (pane) focusPane(pane);
  }

  function selectedEntries(pane) {
    return pane.listing.entries.filter(entry => pane.selectedNames.has(entry.name));
  }

  function closeIncrementalSearch(pane) {
    if (!pane?.view?.searchBox) return;
    pane.view.searchBox.hidden = true;
    pane.view.searchInput.value = "";
    pane.searchMatches = [];
  }

  function updateIncrementalSearch(pane) {
    const query = pane.view.searchInput.value.normalize("NFC").toLowerCase();
    pane.searchMatches = query ? pane.listing.entries.flatMap((entry, index) =>
      entry.name.normalize("NFC").toLowerCase().startsWith(query) ? [index] : []) : [];
    if (pane.searchMatches.length) selectEntry(pane, pane.searchMatches[0]);
  }

  function openIncrementalSearch(pane, initial = "") {
    pane.view.searchBox.hidden = false;
    pane.view.searchInput.value = initial;
    updateIncrementalSearch(pane);
    pane.view.searchInput.focus({ preventScroll: true });
    pane.view.searchInput.setSelectionRange(initial.length, initial.length);
  }

  function moveSearchMatch(pane, direction) {
    const matches = pane.searchMatches;
    if (!matches.length) return;
    const current = matches.indexOf(pane.selectedIndex);
    const next = current < 0 ? (direction > 0 ? 0 : matches.length - 1)
      : (current + direction + matches.length) % matches.length;
    selectEntry(pane, matches[next]);
  }

  function defaultStatus(pane) {
    const selected = pane.selectedNames.size ? ` · ${pane.selectedNames.size} 件選択` : "";
    const hints = showShortcutHints ? ` · ↑↓←→ / Enter / Backspace / F5 · ${keybindings.nextPane} / ${Array.from({ length: PANE_SHORTCUT_COUNT }, (_, index) => keybindings[`pane${index + 1}`]).join(" / ")}` : "";
    return `${pane.listing.entries.length} 件${pane.listing.truncated ? "（取得上限 1,000 件）" : ""}${selected}${hints}`;
  }

  function updateSelection(pane, scroll = true) {
    const buttons = [...pane.view.list.querySelectorAll(".entry")];
    buttons.forEach((button, index) => button.classList.toggle("selected", pane.selectedNames.has(pane.listing.entries[index].name)));
    if (scroll && pane.selectedIndex >= 0 && buttons[pane.selectedIndex]) {
      buttons[pane.selectedIndex].scrollIntoView({ block: "nearest" });
    }
    if (pane.view.status?.className === "status") pane.view.status.textContent = defaultStatus(pane);
    const current = pane.listing.entries[pane.selectedIndex];
    const selected = current && pane.selectedNames.has(current.name) ? current : pane.listing.entries.find(entry => pane.selectedNames.has(entry.name));
    const name = selected?.name ?? "";
    pane.view.selectedName.textContent = name;
    pane.view.selectedName.title = name;
    pane.view.element.querySelector(".status-row").classList.toggle("has-selection", !!name);
  }

  function selectRange(pane, index, scroll = true) {
    const anchor = pane.selectionAnchor >= 0 ? pane.selectionAnchor : (pane.selectedIndex >= 0 ? pane.selectedIndex : index);
    pane.selectedNames.clear();
    for (let item = Math.min(anchor, index); item <= Math.max(anchor, index); item++) {
      pane.selectedNames.add(pane.listing.entries[item].name);
    }
    pane.selectionAnchor = anchor;
    pane.selectedIndex = index;
    updateSelection(pane, scroll);
  }

  function selectEntry(pane, index, scroll = true, event = null) {
    if (index < 0 || index >= pane.listing.entries.length) return;
    if (event?.shiftKey) {
      selectRange(pane, index, scroll);
      return;
    } else if (event?.ctrlKey) {
      const name = pane.listing.entries[index].name;
      if (pane.selectedNames.has(name)) pane.selectedNames.delete(name);
      else pane.selectedNames.add(name);
      pane.selectionAnchor = pane.selectedNames.size ? index : -1;
    } else {
      pane.selectedNames = new Set([pane.listing.entries[index].name]);
      pane.selectionAnchor = index;
    }
    pane.selectedIndex = pane.selectedNames.size ? index : -1;
    updateSelection(pane, scroll);
  }

  function visualColumns(pane) {
    const columns = [];
    [...pane.view.list.querySelectorAll(".entry")].forEach((button, index) => {
      const rect = button.getBoundingClientRect();
      let column = columns.find(item => Math.abs(item.left - rect.left) < 2);
      if (!column) {
        column = { left: rect.left, items: [] };
        columns.push(column);
      }
      column.items.push({ index, top: rect.top });
    });
    columns.sort((left, right) => left.left - right.left);
    columns.forEach(column => column.items.sort((top, bottom) => top.top - bottom.top || top.index - bottom.index));
    return columns;
  }

  function moveSelection(pane, direction, extend = false) {
    if (!pane.listing.entries.length) return;
    if (pane.selectedIndex < 0) {
      const first = direction === "up" || direction === "left" ? pane.listing.entries.length - 1 : 0;
      selectEntry(pane, first, true, extend ? { shiftKey: true } : null);
      return;
    }
    const columns = visualColumns(pane);
    const columnIndex = columns.findIndex(column => column.items.some(item => item.index === pane.selectedIndex));
    if (columnIndex < 0) return;
    const rowIndex = columns[columnIndex].items.findIndex(item => item.index === pane.selectedIndex);
    let next;
    if (direction === "up") next = columns[columnIndex].items[rowIndex - 1];
    else if (direction === "down") next = columns[columnIndex].items[rowIndex + 1];
    else {
      const adjacent = columns[columnIndex + (direction === "left" ? -1 : 1)];
      next = adjacent?.items[rowIndex];
    }
    if (next) selectEntry(pane, next.index, true, extend ? { shiftKey: true } : null);
  }

  function setupEntryDrag(button, pane, index) {
    button.draggable = true;
    button.addEventListener("dragstart", event => {
      if (!event.dataTransfer) {
        event.preventDefault();
        return;
      }
      if (!pane.selectedNames.has(pane.listing.entries[index].name)) selectEntry(pane, index, false);
      const paths = selectedEntries(pane).map(entry => `${pane.path.replace(/\/$/, "")}/${entry.name}`);
      const uris = paths.map(path => `file://${path.split("/").map(encodeURIComponent).join("/")}`);
      paneDrag = { source: pane, paths };
      event.dataTransfer.effectAllowed = "copy";
      event.dataTransfer.setData("text/uri-list", uris.join("\r\n"));
      if (paths.length > 1) {
        const image = document.createElement("div");
        image.className = "entry-icon folder-icon drag-image";
        document.body.append(image);
        event.dataTransfer.setDragImage(image, 10, 10);
        requestAnimationFrame(() => image.remove());
      }
    });
    button.addEventListener("dragend", () => { paneDrag = null; setTimeout(showExternalCandidate, 0); });
  }

  function setupBlankSelection(pane) {
    let selection = null;
    let suppressClick = false;
    pane.view.list.addEventListener("pointerdown", event => {
      if (event.button !== 0 || event.target !== pane.view.list) return;
      suppressClick = false;
      selection = { x: event.clientX, y: event.clientY, pointerId: event.pointerId, box: null };
      pane.view.list.setPointerCapture(event.pointerId);
    });
    pane.view.list.addEventListener("pointermove", event => {
      if (!selection || event.pointerId !== selection.pointerId) return;
      if (!selection.box && Math.hypot(event.clientX - selection.x, event.clientY - selection.y) < 4) return;
      if (!selection.box) {
        selection.box = document.createElement("div");
        selection.box.className = "selection-box";
        document.body.append(selection.box);
      }
      const bounds = pane.view.list.getBoundingClientRect();
      const x = Math.max(bounds.left, Math.min(bounds.right, event.clientX));
      const y = Math.max(bounds.top, Math.min(bounds.bottom, event.clientY));
      const left = Math.min(selection.x, x), right = Math.max(selection.x, x);
      const top = Math.min(selection.y, y), bottom = Math.max(selection.y, y);
      Object.assign(selection.box.style, { left: `${left}px`, top: `${top}px`, width: `${right - left}px`, height: `${bottom - top}px` });
      const buttons = [...pane.view.list.querySelectorAll(".entry")];
      pane.selectedNames.clear();
      buttons.forEach((button, index) => {
        const rect = button.getBoundingClientRect();
        if (rect.left < right && rect.right > left && rect.top < bottom && rect.bottom > top) pane.selectedNames.add(pane.listing.entries[index].name);
      });
      pane.selectedIndex = buttons.findIndex((_button, index) => pane.selectedNames.has(pane.listing.entries[index].name));
      pane.selectionAnchor = pane.selectedIndex;
      updateSelection(pane, false);
    });
    const finish = event => {
      if (!selection || event.pointerId !== selection.pointerId) return;
      suppressClick = !!selection.box;
      selection.box?.remove();
      selection = null;
      if (pane.view.list.hasPointerCapture(event.pointerId)) pane.view.list.releasePointerCapture(event.pointerId);
    };
    pane.view.list.addEventListener("pointerup", finish);
    pane.view.list.addEventListener("pointercancel", finish);
    pane.view.list.addEventListener("lostpointercapture", finish);
    pane.view.list.addEventListener("click", event => {
      if (suppressClick) { suppressClick = false; return; }
      if (event.target !== pane.view.list || event.button !== 0) return;
      pane.selectedNames.clear();
      pane.selectedIndex = pane.selectionAnchor = -1;
      updateSelection(pane, false);
    });
  }

  function updateEntryColumnCount(pane) {
    if (!pane.view) return;
    const width = pane.view.list.clientWidth;
    const count = pane.showModified || !Number.isFinite(width) ? 1
      : Math.max(1, Math.floor((width + 3) / (ENTRY_COLUMN_MIN_WIDTH + 3)));
    pane.view.list.style.setProperty("--entry-columns", String(count));
  }

  function formatModified(seconds) {
    if (typeof seconds !== "number" || !Number.isFinite(seconds)) return "—";
    const date = new Date(seconds * 1000);
    if (Number.isNaN(date.getTime())) return "—";
    const two = value => String(value).padStart(2, "0");
    return `${date.getFullYear()}-${two(date.getMonth() + 1)}-${two(date.getDate())} ${two(date.getHours())}:${two(date.getMinutes())}`;
  }

  function toggleModifiedTimes(pane) {
    pane.showModified = !pane.showModified;
    pane.view.timeButton.setAttribute("aria-pressed", String(pane.showModified));
    pane.view.list.classList.toggle("show-modified", pane.showModified);
    updateEntryColumnCount(pane);
    pane.view.list.querySelectorAll(".entry").forEach((button, index) => {
      updateEntryTimestamp(button, pane.listing.entries[index], pane.showModified);
    });
  }

  function updateEntryTimestamp(button, entry, show) {
    const existing = button.querySelector(".entry-time");
    if (!show) { if (existing) existing.remove(); return; }
    const modified = existing || document.createElement("span");
    modified.className = "entry-time";
    modified.textContent = formatModified(entry.modified);
    if (!existing) button.append(modified);
  }

  function activateSelectedEntry(pane) {
    const [entry] = selectedEntries(pane);
    if (selectedEntries(pane).length !== 1) return;
    const path = `${pane.path}/${entry.name}`;
    if (entry.directory) requestDirectory(pane, path);
    else requestOpen(pane, path);
  }

  function handlePaneKeydown(event) {
    if (trashMode && trashPanel.contains(event.target)) return;
    if (paneReplacementOpen) return;
    if (!shortcutPage.hidden) {
      if (!event.isComposing && (event.key === "Escape" || matchesShortcut(event, "showShortcuts"))) {
        event.preventDefault();
        closeShortcuts();
      }
      return;
    }
    if (!activePane) {
      if (!event.isComposing && matchesShortcut(event, "showShortcuts")) { event.preventDefault(); openShortcuts(); }
      return;
    }
    if (event.key === "Escape" && viewMenu.open && viewMenu.contains(event.target)) {
      event.preventDefault();
      viewMenu.open = false;
      viewMenu.querySelector("summary").focus();
      return;
    }
    if (event.key === "Escape" && !menu.hidden) {
      event.preventDefault();
      menu.hidden = true;
      focusPane(activePane);
      return;
    }
    if (event.isComposing) return;
    if (event.target === activePane.view.searchInput) {
      if (matchesShortcut(event, "nextPane") || matchesShortcut(event, "previousPane")) {
        event.preventDefault(); moveActivePane(matchesShortcut(event, "nextPane") ? 1 : -1); return;
      }
      if (event.key === "Escape") {
        event.preventDefault(); closeIncrementalSearch(activePane); focusPane(activePane);
      } else if (event.key === "ArrowDown" || event.key === "ArrowUp") {
        event.preventDefault(); moveSearchMatch(activePane, event.key === "ArrowDown" ? 1 : -1);
      } else if (event.key === "Enter") {
        event.preventDefault();
        const hasMatch = activePane.searchMatches.length > 0;
        closeIncrementalSearch(activePane); focusPane(activePane);
        if (hasMatch) activateSelectedEntry(activePane);
      }
      return;
    }
    if (matchesShortcut(event, "showShortcuts")) {
      event.preventDefault(); openShortcuts(); return;
    }
    for (const [name, action] of [["splitRight", () => { if (activePane.kind === "normal") { cancelExternalDisplay(); addPane("horizontal"); } }], ["splitDown", () => { if (activePane.kind === "normal") { cancelExternalDisplay(); addPane("vertical"); } }], ["closePane", () => activePane.kind === "sidebar" ? hideSidebar() : closePane()]]) {
      if (matchesShortcut(event, name)) { event.preventDefault(); action(); return; }
    }
    if (matchesShortcut(event, "toggleTimes") && (event.target === document.body || event.target.closest("#workspace") || event.target.closest("#external-sidebar"))) {
      event.preventDefault(); toggleModifiedTimes(activePane); return;
    }
    for (const [name, offset] of [["nextPane", 1], ["previousPane", -1]]) {
      if (matchesShortcut(event, name)) { event.preventDefault(); moveActivePane(offset); return; }
    }
    for (let number = 1; number <= PANE_SHORTCUT_COUNT; number++) {
      if (matchesShortcut(event, `pane${number}`)) { event.preventDefault(); focusPaneByNumber(number); return; }
    }
    if (event.target === activePane.view.input || (!event.target.closest("#workspace") && !event.target.closest("#external-sidebar") && event.target !== document.body)) return;
    for (const [name, action] of [["chooseApplication", "choose"], ["execute", "execute"]]) {
      if (matchesShortcut(event, name)) { event.preventDefault(); menu.hidden = true; fileAction(activePane, action); return; }
    }
    const onList = event.target === activePane.view.element || !!event.target.closest(".entry");
    if (onList && event.ctrlKey && !event.shiftKey && !event.altKey && !event.metaKey && event.key.toLowerCase() === "f") {
      event.preventDefault(); openIncrementalSearch(activePane); return;
    }
    if (onList && !event.ctrlKey && !event.altKey && !event.metaKey && event.key.length === 1 && event.key !== " ") {
      event.preventDefault(); openIncrementalSearch(activePane, event.key); return;
    }
    if (event.ctrlKey && !event.shiftKey && !event.altKey && !event.metaKey && ["c", "x", "v"].includes(event.key.toLowerCase())) {
      event.preventDefault();
      const action = { c: "copy", x: "cut", v: "paste" }[event.key.toLowerCase()];
      fileOperation(activePane, action);
    }
    else if (event.key === "Delete" && !event.ctrlKey && !event.shiftKey && !event.altKey && !event.metaKey) {
      event.preventDefault();
      fileOperation(activePane, "trash");
    }
    else if (event.key === "F2" && !event.ctrlKey && !event.shiftKey && !event.altKey && !event.metaKey) {
      event.preventDefault();
      fileOperation(activePane, "rename");
    }
    else if (event.key === "ArrowDown") { event.preventDefault(); moveSelection(activePane, "down", event.shiftKey); }
    else if (event.key === "ArrowUp") { event.preventDefault(); moveSelection(activePane, "up", event.shiftKey); }
    else if (event.key === "ArrowLeft") { event.preventDefault(); moveSelection(activePane, "left", event.shiftKey); }
    else if (event.key === "ArrowRight") { event.preventDefault(); moveSelection(activePane, "right", event.shiftKey); }
    else if (event.key === "Enter") { event.preventDefault(); activateSelectedEntry(activePane); }
    else if (event.key === "Backspace") {
      event.preventDefault();
      activePane.view.element.querySelector(".up").click();
    } else if (event.key === "F5") {
      event.preventDefault();
      requestDirectory(activePane, activePane.path);
    }
  }

  function makePane(path, selectInitial = true, load = true, kind = "normal") {
    const id = String(nextPaneId++);
    const pane = { id, kind, path, listing: { entries: [], allEntries: [], truncated: false }, selectedNames: new Set(), selectedIndex: -1,
      selectionAnchor: -1, selectInitial, showModified: false, history: [], hasLocation: false, directoryRequestId: 0 };
    panes.set(id, pane);
    createPaneView(pane);
    if (load) requestDirectory(pane, pane.path);
    updateBookmarkButtons();
    return pane;
  }

  function createPaneView(pane) {
    pane.view = {};
    const { id } = pane;
    const element = document.createElement("section");
    element.className = "pane";
    element.dataset.paneId = id;
    pane.view.element = element;
    element.innerHTML = `
      <div class="pane-header"><span class="pane-title">Pane ${id}</span>
        <button class="back" title="前のフォルダへ戻る" aria-label="前のフォルダへ戻る" disabled>←</button>
        <button class="up" title="親フォルダへ">↑</button>
        <button class="bookmark-toggle" title="ブックマークに登録" aria-label="ブックマークに登録">☆</button>
        <input class="path" aria-label="フォルダのパス">
        <button class="split-horizontal" title="右にペインを追加 (${keybindings.splitRight})" aria-label="右にペインを追加">||</button>
        <button class="split-vertical" title="下にペインを追加 (${keybindings.splitDown})" aria-label="下にペインを追加">＝</button>
        <button class="minimize-pane" title="このペインを最小化" aria-label="このペインを最小化">−</button>
        <button class="maximize-pane" title="このペインを最大化" aria-label="このペインを最大化">□</button>
        <button class="close-pane" title="このペインを閉じる" aria-label="このペインを閉じる">×</button>
        </div><div class="status-row"><p class="status">準備中…</p><span class="selected-name"></span>
        <button class="toggle-times" aria-pressed="false" title="更新日時の表示切替 (${keybindings.toggleTimes})">Update times</button>
        </div><div class="entry-list"></div>`;
    pane.view.input = element.querySelector(".path");
    pane.view.input.value = pane.hasLocation ? displayPath(pane.path) : "";
    pane.view.backButton = element.querySelector(".back");
    pane.view.backButton.disabled = !pane.history.length;
    pane.view.backButton.addEventListener("click", () => {
      if (pane.history.length && !pane.pendingDirectory) requestDirectory(pane, pane.history[pane.history.length - 1], "back");
    });
    pane.view.bookmarkButton = element.querySelector(".bookmark-toggle");
    pane.view.bookmarkButton.addEventListener("click", () => {
      const registered = bookmarkPaths.includes(pane.path);
      window.webkit.messageHandlers.bookmarks.postMessage({ action: registered ? "remove" : "add", path: pane.path });
    });
    setupCompletion(pane);
    pane.view.status = element.querySelector(".status");
    pane.view.selectedName = element.querySelector(".selected-name");
    pane.view.timeButton = element.querySelector(".toggle-times");
    pane.view.timeButton.addEventListener("click", () => toggleModifiedTimes(pane));
    pane.view.list = element.querySelector(".entry-list");
    pane.view.timeButton.setAttribute("aria-pressed", String(pane.showModified));
    pane.view.list.classList.toggle("show-modified", pane.showModified);
    const onScaleWheel = event => {
      if (!event.ctrlKey || !event.deltaY) return;
      event.preventDefault();
      const next = Math.max(70, Math.min(150, paneScale + (event.deltaY < 0 ? 10 : -10)));
      if (next === paneScale) return;
      paneScale = next;
      document.body.style.setProperty("--pane-scale", String(paneScale / 100));
      panes.forEach(updateEntryColumnCount);
      saveViewSettings();
    };
    pane.view.list.addEventListener("wheel", onScaleWheel, { passive: false });
    element.querySelector(".status-row").addEventListener("wheel", onScaleWheel, { passive: false });
    setupBlankSelection(pane);
    pane.view.searchBox = document.createElement("div");
    pane.view.searchBox.className = "incremental-search";
    pane.view.searchBox.hidden = true;
    pane.view.searchInput = document.createElement("input");
    pane.view.searchInput.setAttribute("aria-label", "一覧の名前を検索");
    pane.view.searchBox.append(pane.view.searchInput);
    element.append(pane.view.searchBox);
    pane.searchMatches = [];
    pane.view.searchInput.addEventListener("input", event => { if (!event.isComposing) updateIncrementalSearch(pane); });
    pane.view.searchInput.addEventListener("compositionend", () => updateIncrementalSearch(pane));
    updateEntryColumnCount(pane);
    if (typeof ResizeObserver === "function") {
      pane.view.entryResizeObserver = new ResizeObserver(() => updateEntryColumnCount(pane));
      pane.view.entryResizeObserver.observe(pane.view.list);
    }
    element.addEventListener("dragover", event => {
      if (!paneDrag || !panes.has(paneDrag.source.id)) return;
      event.preventDefault();
      if (event.dataTransfer) event.dataTransfer.dropEffect = paneDrag.source === pane ? "none" : "copy";
    });
    element.addEventListener("drop", event => {
      if (!paneDrag || !panes.has(paneDrag.source.id)) return;
      event.preventDefault();
      if (paneDrag.source === pane) return;
      const paths = paneDrag.paths;
      paneDrag = null;
      pane.view.status.textContent = "ファイル操作を処理しています…";
      pane.pendingActions = (pane.pendingActions || 0) + 1;
      pane.view.status.className = "status";
      window.webkit.messageHandlers.fileOperation.postMessage({ paneId: pane.id, action: "drag_copy", path: pane.path, paths });
    });
    pane.view.list.addEventListener("contextmenu", event => {
      const entry = event.target.closest(".entry");
      const index = entry ? [...pane.view.list.querySelectorAll(".entry")].indexOf(entry) : -1;
      showFileMenu(event, pane, index);
    });
    element.tabIndex = 0;
    const go = () => { hideCompletion(pane); pane.submittingPath = pane.view.input.value; requestDirectory(pane, pane.view.input.value.trim()); };
    element.querySelector(".split-horizontal").addEventListener("click", () => { cancelExternalDisplay(); addPane("horizontal", pane); });
    element.querySelector(".split-vertical").addEventListener("click", () => { cancelExternalDisplay(); addPane("vertical", pane); });
    element.querySelector(".minimize-pane").addEventListener("click", () => { cancelExternalDisplay(); minimizePane(pane); });
    element.querySelector(".maximize-pane").addEventListener("click", () => { cancelExternalDisplay(); toggleMaximized(pane); });
    if (pane.kind === "sidebar") {
      [".split-horizontal", ".split-vertical", ".minimize-pane", ".maximize-pane"].forEach(selector => { element.querySelector(selector).hidden = true; });
      element.querySelector(".pane-title").textContent = "外部要求";
      element.querySelector(".close-pane").title = "サイドバーを閉じる";
      element.querySelector(".close-pane").setAttribute("aria-label", "サイドバーを閉じる");
      pane.view.externalNotice = document.createElement("span");
      pane.view.externalNotice.className = "external-pending-notice";
      pane.view.externalNotice.textContent = "外部要求を処理中・保留中";
      pane.view.externalNotice.setAttribute("role", "status");
      pane.view.externalNotice.hidden = lastExternalAccepted <= lastExternalCompleted;
      element.append(pane.view.externalNotice);
    }
    element.querySelector(".close-pane").addEventListener("click", () => pane.kind === "sidebar" ? hideSidebar() : closePane(pane));
    pane.view.input.addEventListener("pointerdown", event => {
      if (event.button !== 0 || document.activeElement === pane.view.input) return;
      event.preventDefault();
      pane.view.input.focus();
      pane.view.input.setSelectionRange(0, pane.view.input.value.length);
    });
    pane.view.input.addEventListener("keydown", event => {
      if (event.isComposing) return;
      if (event.key === "Enter") go();
      else if (event.key === "Escape" && pane.kind === "sidebar" && !pane.pendingDirectory &&
               pane.view.input.value !== (pane.hasLocation ? displayPath(pane.path) : "")) {
        event.preventDefault();
        hideCompletion(pane);
        pane.view.input.value = pane.hasLocation ? displayPath(pane.path) : "";
        setTimeout(showExternalCandidate, 0);
      }
    });
    pane.view.input.addEventListener("compositionstart", () => { pane.composingPath = true; });
    pane.view.input.addEventListener("compositionend", () => { pane.composingPath = false; setTimeout(showExternalCandidate, 0); });
    pane.view.input.addEventListener("input", () => setTimeout(showExternalCandidate, 0));
    element.querySelector(".up").addEventListener("click", () => {
      const path = pane.path || pane.view.input.value;
      requestDirectory(pane, `${path.replace(/\/$/, "")}/..`);
    });
    element.addEventListener("pointerdown", event => {
      if (pane !== activePane) cancelExternalDisplay();
      setActivePane(pane);
      if (!pane.view.searchBox.contains(event.target)) closeIncrementalSearch(pane);
      if (!event.target.closest(".path") && !pane.view.searchBox.contains(event.target)) focusPane(pane);
    });
    element.addEventListener("focusin", () => setActivePane(pane));
  }

  function destroyPaneView(pane) {
    pane.view.entryResizeObserver?.disconnect();
    hideCompletion(pane);
    pane.completionGeneration = pane.view.completion.id;
    pane.view.completion.list.remove();
    pane.view.element.remove();
    pane.view = null;
  }

  function renderEntries(pane, selectedNames = pane.selectedNames, selectFirst = false) {
    const cursorName = pane.listing.entries[pane.selectedIndex]?.name;
    pane.listing.entries = pane.listing.allEntries.filter(entry => showHiddenEntries || !entry.name.startsWith("."));
    const available = new Set(pane.listing.entries.map(entry => entry.name));
    pane.selectedNames = new Set([...selectedNames].filter(name => available.has(name)));
    pane.selectedIndex = pane.listing.entries.findIndex(entry => entry.name === cursorName);
    if (pane.selectedIndex < 0) pane.selectedIndex = pane.listing.entries.findIndex(entry => pane.selectedNames.has(entry.name));
    if (!pane.selectedNames.size && selectFirst && pane.listing.entries.length) {
      pane.selectedNames.add(pane.listing.entries[0].name);
      pane.selectedIndex = 0;
    }
    pane.selectionAnchor = pane.selectedIndex;
    pane.view.list.replaceChildren(...pane.listing.entries.map((entry, index) => {
      const button = document.createElement("button");
      button.className = "entry";
      const iconType = entry.directory ? "folder" : (FILE_ICON_TYPES.has(entry.icon) ? entry.icon : "unknown");
      button.innerHTML = `<span class="entry-icon ${iconType === "folder" ? "folder-icon" : `type-${iconType}`}" aria-hidden="true"></span><span class="entry-name"></span>`;
      if (entry.isSymlink && iconType !== "broken-link") {
        const mark = document.createElement("span");
        mark.className = "symlink-mark";
        button.querySelector(".entry-icon").append(mark);
      }
      const nameElement = button.querySelector(".entry-name");
      nameElement.textContent = entry.name;
      const updateNameTooltip = () => {
        button.title = nameElement.scrollWidth > nameElement.clientWidth ? entry.name : "";
      };
      button.addEventListener("mouseenter", updateNameTooltip);
      button.addEventListener("mousemove", updateNameTooltip);
      updateEntryTimestamp(button, entry, pane.showModified);
      setupEntryDrag(button, pane, index);
      button.addEventListener("click", event => selectEntry(pane, index, false, event));
      button.addEventListener("dblclick", () => activateSelectedEntry(pane));
      return button;
    }));
    updateSelection(pane, false);
    if (!pane.view.searchBox.hidden) updateIncrementalSearch(pane);
  }

  function trashButton(label, callback) {
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = label;
    button.addEventListener("click", callback);
    return button;
  }

  function requestTrashList() {
    trashSelected.clear();
    trashGeneration = null;
    trashEntries = [];
    trashRequest += 1;
    renderTrash("ゴミ箱を読み込み中…");
    trashSend({ action: "list", requestId: trashRequest });
  }

  function renderTrash(message = "") {
    if (!trashMode) return;
    trashPanel.replaceChildren();
    const title = document.createElement("h2");
    title.textContent = "ゴミ箱";
    const controls = document.createElement("div");
    controls.append(trashButton("戻る／閉じる", closeTrash),
      trashButton("更新", () => { if (!trashRunning && !trashConfirm) requestTrashList(); }),
      trashButton("表示中を全選択", () => { if (!trashRunning && !trashConfirm) { trashEntries.forEach(item => trashSelected.add(item.id)); renderTrash(); } }),
      trashButton("選択解除", () => { if (!trashRunning && !trashConfirm) { trashSelected.clear(); renderTrash(); } }),
      trashButton("選択を元の場所に戻す", () => { if (!trashRunning && trashGeneration !== null && trashSelected.size) { trashConfirm = true; renderTrash(); } }));
    trashPanel.append(title, controls);
    if (trashConfirm) {
      const confirm = document.createElement("div");
      confirm.setAttribute("role", "alert");
      confirm.append(document.createTextNode(`${trashSelected.size} 件を元の場所に戻しますか？ `),
        trashButton("キャンセル", () => { trashConfirm = false; trashSend({ action: "invalidate" }); requestTrashList(); }),
        trashButton("復元する", () => { trashConfirm = false; trashRunning = true; trashSend({ action: "restore", generation: trashGeneration, ids: [...trashSelected] }); renderTrash("復元を開始しています…"); }));
      trashPanel.append(confirm);
    }
    const status = document.createElement("p");
    status.setAttribute("role", "status");
    status.textContent = message || (trashRunning ? "復元中です…" : `${trashEntries.length} 件表示（全選択は表示中のみ）`);
    trashPanel.append(status);
    const list = document.createElement("div");
    list.className = "trash-list";
    for (const item of trashEntries) {
      const label = document.createElement("label");
      const checkbox = document.createElement("input");
      checkbox.type = "checkbox";
      checkbox.checked = trashSelected.has(item.id);
      checkbox.disabled = trashRunning || trashConfirm;
      checkbox.addEventListener("change", () => checkbox.checked ? trashSelected.add(item.id) : trashSelected.delete(item.id));
      const text = document.createElement("span");
      text.textContent = `${item.name} — ${item.original || "元の場所不明"} ${item.deleted || ""}${item.error ? ` (${item.error})` : ""}`;
      label.append(checkbox, text);
      list.append(label);
    }
    trashPanel.append(list);
  }

  function maybeOpenTrash() {
    if (!trashPending || trashMode || externalCandidate || lastExternalAccepted > lastExternalCompleted || externalDisplayBlocked()) return;
    trashPending = false;
    trashPendingNotice.replaceChildren();
    trashWasHidden = sidebar.hidden;
    showSidebar(false, false);
    trashMode = true;
    sidebarPane.view.element.hidden = true;
    sidebar.append(trashPanel);
    trashPanel.hidden = false;
    requestTrashList();
    trashPanel.focus();
  }

  function openTrash() {
    if (trashMode) { trashPanel.focus(); return; }
    trashPending = true;
    maybeOpenTrash();
    if (trashPending) {
      trashPendingNotice.replaceChildren(document.createTextNode("ゴミ箱の表示を保留中 "), trashButton("キャンセル", () => { trashPending = false; trashPendingNotice.replaceChildren(); }));
    }
  }

  function leaveTrashForExternal() {
    trashMode = false;
    trashConfirm = false;
    trashRequest += 1;
    trashSelected.clear();
    trashPanel.hidden = true;
    sidebarPane.view.element.hidden = false;
  }

  function closeTrash() {
    if (trashRunning) { trashSend({ action: "invalidate" }); renderTrash("実行中の項目を待ち、残りを中止します。"); return; }
    trashSend({ action: "invalidate" });
    leaveTrashForExternal();
    if (trashWasHidden) {
      sidebar.hidden = true;
      sidebarResizer.hidden = true;
      sidebarButton.setAttribute("aria-expanded", "false");
      if (activePane === sidebarPane) { const next = visiblePanes()[0]; if (next) focusPane(next); else setActivePane(null); }
    } else focusPane(sidebarPane);
  }

  function renderTrashResults(results) {
    trashResults.replaceChildren();
    for (const result of results || []) {
      const details = document.createElement("details");
      const summary = document.createElement("summary");
      const counts = { success: 0, failed: 0, unknown: 0, unstarted: 0 };
      result.items.forEach(item => { counts[item.status] += 1; });
      summary.textContent = `復元結果: 成功 ${counts.success} / 失敗 ${counts.failed} / 不明 ${counts.unknown} / 未着手 ${counts.unstarted}`;
      summary.title = summary.textContent;
      details.append(summary);
      const body = document.createElement("div");
      body.className = "trash-result-body";
      result.items.forEach(item => { const p = document.createElement("p"); p.textContent = `${item.name} (${item.original}) — ${ {success: "成功", failed: "失敗", unknown: "結果不明", unstarted: "未着手"}[item.status] }: ${item.reason}`; body.append(p); });
      body.append(trashButton("閉じる", () => { details.open = false; summary.focus(); }),
        trashButton("確認済み", () => trashSend({ action: "acknowledge", id: result.id })));
      details.append(body);
      trashResults.append(details);
    }
  }

  window.dirGroup = {
    externalAccepted(sequence) {
      if (!Number.isSafeInteger(sequence) || sequence <= lastExternalCompleted) return;
      lastExternalAccepted = Math.max(lastExternalAccepted, sequence);
      if (trashMode) {
        trashConfirm = false;
        trashSelected.clear();
        trashEntries = [];
        trashGeneration = null;
        trashRequest += 1;
        renderTrash(trashRunning ? "実行中の項目を待ち、外部要求を保留中です。" : "外部要求を保留中です。");
      }
      showSidebar(false, false);
      updateExternalNotice();
    },
    openExternalRequest(request) {
      if (!request || !Number.isSafeInteger(request.sequence) || typeof request.path !== "string" || !request.listing) return;
      if (request.sequence <= lastExternalCompleted || externalCandidate) return;
      lastExternalAccepted = Math.max(lastExternalAccepted, request.sequence);
      showSidebar(false, false);
      updateExternalNotice();
      externalCandidate = request;
      showExternalCandidate();
    },
    receiveTrash(response) {
      if (!response) return;
      if (response.type === "listing") {
        if (!trashMode || response.requestId !== trashRequest) return;
        trashGeneration = response.error ? null : response.generation;
        trashEntries = response.entries || [];
        renderTrash(response.error ? `一覧取得に失敗しました: ${response.error}` : (response.more ? "1,000件まで表示しています。全選択は表示中のみです。" : ""));
      } else if (response.type === "started") {
        trashRunning = true;
        renderTrash();
      } else if (response.type === "stopping") {
        renderTrash("実行中の項目を待ち、残りを中止します。");
      } else if (response.type === "results") {
        trashRunning = !!response.running;
        renderTrashResults(response.results);
        if (response.refresh) {
          panes.forEach(item => { if (item.kind === "normal" && !item.pendingDirectory) requestDirectory(item, item.path, "refresh"); });
          if (trashMode && lastExternalAccepted <= lastExternalCompleted) requestTrashList();
        }
        showExternalCandidate();
      } else if (response.type === "error") {
        trashRunning = !!response.running;
        renderTrash(response.message);
        showExternalCandidate();
      }
    },
    openExternalPaths(paths) {
      if (!Array.isArray(paths)) return;
      let newest = null;
      paths.forEach(path => {
        if (typeof path !== "string") return;
        if (!layout) newest = addPane("horizontal", null, path);
        else if (!maxVisiblePanes || visiblePanes().length < maxVisiblePanes) newest = addPane("horizontal", activePane, path);
        else {
          newest = makePane(path);
          renderLayout();
        }
      });
      if (newest) {
        maximizedPaneId = newest.id;
        renderLayout();
        focusPane(newest);
      }
    },
    receiveErrorLog(response) {
      errorLogState = response;
      renderErrorLog();
    },
    receiveDirectories(responses) {
      responses.forEach(response => window.dirGroup.receiveDirectory(response));
    },
    receiveDirectory(response) {
      const pane = panes.get(response.paneId);
      if (!pane) return;
      if (!pane.view) return;
      if (response.requestId !== undefined && response.requestId !== pane.directoryRequestId) return;
      const pending = pane.pendingDirectory;
      pane.pendingDirectory = null;
      pane.view.backButton.disabled = !pane.history.length;
      const measuring = pendingInitialListings?.has(response.paneId);
      const renderStarted = measuring ? performance.now() : 0;
      if (measuring) reportStartup("list-receive", { paneId: response.paneId, readyState: document.readyState });
      const preserveInput = pending?.historyAction === "refresh"
        ? pane.view.input.value !== (pane.hasLocation ? displayPath(pane.path) : "")
        : document.activeElement === pane.view.input &&
          (pending?.external ? pane.view.input.value !== (pane.hasLocation ? displayPath(pane.path) : "") :
            (pane.submittingPath === undefined || pane.view.input.value !== pane.submittingPath));
      pane.submittingPath = undefined;
      if (response.error) {
        recordError("directory", pending?.path || pane.path, response.error);
        pane.view.status.textContent = response.error;
        pane.view.status.className = "status error";
        if (pane === activePane && !preserveInput) focusPane(pane);
        if (measuring) reportStartup("list-render", { paneId: response.paneId, count: 0, duration: performance.now() - renderStarted });
        markInitialListingRendered(response.paneId);
        showExternalCandidate();
        return;
      }
      const pathChanged = pane.path !== response.path;
      if (pane.hasLocation && pathChanged) {
        if (pending?.historyAction === "back") pane.history.pop();
        else pane.history.push(pane.path);
      }
      pane.path = response.path;
      renderPaneBar();
      pane.hasLocation = true;
      pane.view.backButton.disabled = !pane.history.length;
      updateBookmarkButtons();
      pane.listing.allEntries = response.entries;
      pane.listing.truncated = response.truncated;
      let selectedNames = pathChanged ? new Set() : pane.selectedNames;
      if (pane.pendingSelection) {
        if (response.path === pane.pendingSelection.directory) {
          selectedNames = new Set(pane.pendingSelection.names);
        }
        pane.pendingSelection = null;
      }
      renderEntries(pane, selectedNames, !selectedNames.size && pane.selectInitial);
      if (pending?.historyAction === "restore" && pane.savedScroll) {
        restorePaneScroll(pane);
      }
      pane.selectInitial = true;
      if (!preserveInput) pane.view.input.value = displayPath(response.path);
      pane.view.status.textContent = defaultStatus(pane);
      pane.view.status.className = "status";
      if (pane.operationNotice) {
        pane.view.status.textContent = pane.operationNotice.text;
        pane.view.status.className = pane.operationNotice.error ? "status error" : "status";
        pane.operationNotice = null;
      }
      if (pane === activePane && !preserveInput && !pending?.external) focusPane(pane);
      if (measuring) reportStartup("list-render", { paneId: response.paneId, count: pane.listing.entries.length, duration: performance.now() - renderStarted });
      markInitialListingRendered(response.paneId);
      showExternalCandidate();
    },
    receiveKeybindingsReset(response) {
      if (response.error) { window.alert(response.error); return; }
      const statusIsDefault = new Map([...panes.values()].filter(pane => pane.view).map(pane => [pane, pane.view.status.textContent === defaultStatus(pane)]));
      keybindings = response.bindings;
      updateShortcutLabels(statusIsDefault);
    },
    receiveBookmarks(response) {
      const errorTarget = response.requestedPath || panes.get(response.paneId)?.pendingDirectory?.path || panes.get(response.paneId)?.path || "";
      if (response.action === "open" && !response.newPane && response.requestId !== undefined) {
        const pane = panes.get(response.paneId);
        if (!pane || response.requestId !== pane.directoryRequestId) return;
        if (response.error) {
          pane.pendingDirectory = null;
          pane.view.backButton.disabled = !pane.history.length;
        }
      }
      if (response.error) {
        recordError("bookmark", errorTarget, response.error);
        bookmarkError = response.error;
        renderBookmarks();
        bookmarkPopup.hidden = false;
        bookmarkButton.setAttribute("aria-expanded", "true");
        return;
      }
      bookmarkError = "";
      if (response.paths) {
        bookmarkPaths = response.paths;
        updateBookmarkButtons();
        renderBookmarks();
      } else if (response.action === "open") {
        let pane = panes.get(response.paneId);
        if (response.newPane) {
          pane = addPane("horizontal", pane, response.path, false);
          delete response.requestId;
        }
        if (!pane) return;
        window.dirGroup.receiveDirectory({ ...response, paneId: pane.id });
        focusPane(pane);
      }
    },
    receivePathCompletion(response) {
      const pane = panes.get(response.paneId);
      if (!pane?.view) return;
      const state = pane.view.completion;
      if (response.requestId !== state.id || document.activeElement !== pane.view.input ||
          pane.view.input.value !== state.value || pane.view.input.selectionStart !== state.cursor || pane.view.input.selectionEnd !== state.cursor) return;
      state.result = response;
      if (state.wantTab) {
        state.wantTab = false;
        if (response.common) applyCompletion(pane, response.common, response.count === 1);
      }
      if (state.result === response) renderCompletion(pane);
    },
    receiveOpenResult(response) {
      const pane = panes.get(response.paneId);
      if (!pane) {
        if (response.error) recordError("open", response.requestedPath || "", response.error);
        return;
      }
      pane.pendingActions = Math.max(0, (pane.pendingActions || 0) - 1);
      setTimeout(showExternalCandidate, 0);
      if (!pane.view) return;
      if (response.error) {
        recordError("open", response.requestedPath || pane.path, response.error);
        pane.view.status.textContent = response.error;
        pane.view.status.className = "status error";
        if (pane === activePane) focusPane(pane);
        return;
      }
      pane.view.status.textContent = response.cancelled ? "操作をキャンセルしました。" : `${response.message}: ${displayPath(response.path)}`;
      pane.view.status.className = "status";
      if (pane === activePane) focusPane(pane);
    },
    receiveFileOperation(response) {
      const pane = panes.get(response.paneId);
      if (response.error) recordError("file_operation", pane?.path || "", response.errorDetails ? `${response.error}\n${response.errorDetails}` : response.error);
      if (pane) pane.pendingActions = Math.max(0, (pane.pendingActions || 0) - 1);
      setTimeout(showExternalCandidate, 0);
      if (pane && response.selectedNames && pane.path === response.selectedDirectory) {
        pane.pendingSelection = { names: response.selectedNames, directory: response.selectedDirectory };
      }
      if (pane && response.refresh) pane.operationNotice = { text: response.error || response.message, error: !!response.error };
      if (response.refresh) panes.forEach(item => requestDirectory(item, item.path));
      if (!pane?.view) return;
      pane.view.status.textContent = response.error || response.message;
      pane.view.status.className = response.error ? "status error" : "status";
      if (pane === activePane && document.activeElement !== pane.view.input) focusPane(pane);
    }
  };

  function hideSidebar() {
    if (trashMode && trashRunning) { trashSend({ action: "invalidate" }); renderTrash("実行中の項目を待ち、残りを中止します。"); return; }
    if (trashMode) { trashSend({ action: "invalidate" }); leaveTrashForExternal(); }
    if (!normalPanes().length) {
      window.webkit.messageHandlers.closeWindow.postMessage({});
      return;
    }
    sidebar.hidden = true;
    sidebarResizer.hidden = true;
    sidebarButton.setAttribute("aria-expanded", "false");
    if (activePane === sidebarPane) {
      const next = maximizedPaneId ? panes.get(maximizedPaneId) : visiblePanes()[0];
      if (next) focusPane(next);
      else setActivePane(null);
    }
  }

  function showSidebar(focus = true, load = true) {
    if (!sidebarPane) {
      sidebarPane = makePane("~", false, load, "sidebar");
      sidebar.replaceChildren(sidebarPane.view.element);
    }
    sidebar.hidden = false;
    sidebarResizer.hidden = false;
    sidebarButton.setAttribute("aria-expanded", "true");
    if (focus) focusPane(sidebarPane);
  }

  sidebarButton.addEventListener("click", () => sidebar.hidden ? showSidebar() : hideSidebar());
  document.querySelector("#open-trash").addEventListener("click", openTrash);
  function addNormalAt(path) {
    const visible = visiblePanes();
    const source = activePane?.kind === "normal" && visible.includes(activePane) ? activePane : visible[0];
    addPane("horizontal", source || null, path);
  }
  addNormalButton.addEventListener("click", () => addNormalAt("~"));
  openSidebarNormalButton.addEventListener("click", () => {
    if (!trashMode && sidebarPane?.hasLocation) addNormalAt(sidebarPane.path);
  });
  sidebarResizer.addEventListener("pointerdown", event => {
    if (event.button !== 0) return;
    event.preventDefault();
    sidebarResizer.setPointerCapture(event.pointerId);
  });
  sidebarResizer.addEventListener("pointermove", event => {
    if (!sidebarResizer.hasPointerCapture(event.pointerId)) return;
    const bounds = sidebar.parentElement.getBoundingClientRect();
    sidebarWidth = Math.round(Math.max(140, Math.min(4000, bounds.width - 80, bounds.right - event.clientX)));
    sidebar.style.flexBasis = `${sidebarWidth}px`;
  });
  sidebarResizer.addEventListener("pointerup", event => {
    if (!sidebarResizer.hasPointerCapture(event.pointerId)) return;
    sidebarResizer.releasePointerCapture(event.pointerId);
    saveViewSettings();
  });
  sidebarResizer.addEventListener("keydown", event => {
    if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
    event.preventDefault();
    sidebarWidth = Math.max(140, Math.min(4000, sidebarWidth + (event.key === "ArrowLeft" ? 20 : -20)));
    sidebar.style.flexBasis = `${sidebarWidth}px`;
    saveViewSettings();
  });

  const initial = (initialPaths === null ? defaultPaths.slice(0, startupPaneCount) : initialPaths).map(path => makePane(path));
  if (initial.length === 1) layout = paneNode(initial[0]);
  else if (initial.length === 2) layout = splitNode(paneNode(initial[0]), paneNode(initial[1]), "horizontal");
  else if (initial.length === 3) layout = splitNode(paneNode(initial[0]), splitNode(paneNode(initial[1]), paneNode(initial[2]), "vertical"), "horizontal");
  else if (initial.length === 4) layout = splitNode(splitNode(paneNode(initial[0]), paneNode(initial[1]), "vertical"),
                           splitNode(paneNode(initial[2]), paneNode(initial[3]), "vertical"), "horizontal");
  else if (initial.length > 4) layout = initial.map(paneNode).reduce((tree, pane) => splitNode(tree, pane, "horizontal"));
  renderLayout();
  renderErrorLog();
  applyVisiblePaneLimit();
  if (initialPaths !== null && initial.length) maximizedPaneId = initial[initial.length - 1].id;
  renderLayout();
  focusPane(maximizedPaneId ? panes.get(maximizedPaneId) : visiblePanes()[0]);
  updateShortcutLabels();
  if (window.dpaneKeybindingsError) setTimeout(() => window.alert(window.dpaneKeybindingsError), 0);
  reportStartup("initial-layout");
  document.addEventListener("keydown", handlePaneKeydown, true);
  bookmarkButton.addEventListener("click", () => {
    const opening = bookmarkPopup.hidden;
    closeBookmarks();
    if (opening) {
      viewMenu.open = false;
      helpMenu.open = false;
      settingsMenu.open = false;
      renderBookmarks();
      bookmarkPopup.hidden = false;
      bookmarkButton.setAttribute("aria-expanded", "true");
    }
  });
  document.addEventListener("click", event => {
    if (!bookmarkPopup.contains(event.target) && !bookmarkButton.contains(event.target) && !bookmarkContext.contains(event.target)) closeBookmarks();
    if (!settingsMenu.contains(event.target)) settingsMenu.open = false;
    if (!helpMenu.contains(event.target)) helpMenu.open = false;
    if (!minimizedList.contains(event.target) && !minimizedButton.contains(event.target)) closeMinimizedList();
  });
  minimizedButton.addEventListener("click", () => {
    if (minimizedList.hidden) openMinimizedList(); else closeMinimizedList();
  });
  errorLogButton.addEventListener("click", () => {
    errorLogPanel.hidden = !errorLogPanel.hidden;
    errorLogButton.setAttribute("aria-expanded", String(!errorLogPanel.hidden));
  });
  document.addEventListener("keydown", event => { if (event.key === "Escape") closeBookmarks(); });
  viewMenu.addEventListener("toggle", () => {
    if (viewMenu.open) { helpMenu.open = false; settingsMenu.open = false; closeBookmarks(); }
  });
  helpMenu.addEventListener("toggle", () => {
    if (helpMenu.open) { viewMenu.open = false; settingsMenu.open = false; closeBookmarks(); }
  });
  settingsMenu.addEventListener("toggle", () => {
    if (settingsMenu.open) { viewMenu.open = false; helpMenu.open = false; closeBookmarks(); }
  });
  document.querySelector("#reset-keybindings").addEventListener("click", () => {
    settingsMenu.open = false;
    window.webkit.messageHandlers.resetKeybindings.postMessage({});
  });
  openShortcutsButton.addEventListener("click", () => {
    openShortcuts();
  });
  closeShortcutsButton.addEventListener("click", closeShortcuts);
  scaleInput.addEventListener("input", () => {
    const percent = Number(scaleInput.value);
    scaleValue.textContent = `${percent}%`;
    document.body.style.setProperty("--ui-scale", String(percent / 100));
    saveViewSettings();
  });
  startupPaneCountInput.addEventListener("change", saveViewSettings);
  showAllErrorsInput.addEventListener("change", renderErrorLog);
  maxVisiblePanesInput.addEventListener("change", () => {
    const value = maxVisiblePanesInput.value.trim();
    const number = Number(value);
    if (!value || !Number.isInteger(number) || number < 0 || number > 999) {
      maxVisiblePanesInput.value = String(maxVisiblePanes);
      return;
    }
    maxVisiblePanes = number;
    applyVisiblePaneLimit();
    saveViewSettings();
  });
  hiddenEntriesInput.addEventListener("change", () => {
    showHiddenEntries = hiddenEntriesInput.checked;
    panes.forEach(pane => {
      if (!pane.view) return;
      renderEntries(pane, pane.selectedNames);
      pane.view.status.textContent = defaultStatus(pane);
      pane.view.status.className = "status";
    });
    saveViewSettings();
  });
  shortcutHintsInput.addEventListener("change", () => {
    const statusIsDefault = new Map([...panes.values()].filter(pane => pane.view).map(pane => [pane, pane.view.status.textContent === defaultStatus(pane)]));
    showShortcutHints = shortcutHintsInput.checked;
    panes.forEach(pane => {
      if (pane.view && statusIsDefault.get(pane)) pane.view.status.textContent = defaultStatus(pane);
    });
    saveViewSettings();
  });
  trashSend({ action: "results" });
})();
