// Run with: node tests/frontend_smoke.cjs (no installed dependencies).
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const source = fs.readFileSync(path.join(__dirname, "../src/mnt/designer/static/js/script.js"), "utf8");
const startupCode = source.slice(0, source.indexOf("  let selectedGateType")) + "globalThis.started = true; });";
for (const missing of ["ace", "ace/theme/chrome", "ace/mode/verilog", null]) {
  const startup = {
    document: { querySelector: () => ({ content: "session-token" }) },
    $: Object.assign(() => ({ ready: (callback) => callback() }), {
      ajaxPrefilter(callback) {
        for (const [type, crossDomain, expected] of [["POST", false, 3], ["GET", false, 0], ["POST", true, 0]]) {
          const headers = [];
          callback({ type, crossDomain }, {}, { setRequestHeader: (...args) => headers.push(args) });
          assert.equal(headers.length, expected);
          if (expected) assert.deepEqual(headers, [
            ["X-CSRF-Token", "session-token"], ["X-Layout-Revision", "empty"], ["X-Source-Revision", "empty"],
          ]);
        }
      },
    }), started: false,
    ace: missing === "ace" ? undefined : { require: (name) => name !== missing },
    updateMessageArea(_message, type) { assert.equal(type, "danger"); },
  };
  vm.runInNewContext(startupCode, startup);
  assert.equal(startup.started, missing === null, "missing verified Ace modules must stop initialization");
}
console.log("PASS: blocked Ace startup imports cannot fall back to unchecked downloads");

// Execute the actual editor handlers without loading Ace, Cytoscape, or a browser.
const editorCode = source.slice(source.indexOf("  let selectedGateType"), source.indexOf("  // Initialize Cytoscape instance"));
const importCode = source.slice(
  source.indexOf("  // Trigger file input when the import verilog button is clicked"),
  source.indexOf("  // Gate selection"),
);
const loadCode = source.slice(source.indexOf("  function loadEditor()"), source.indexOf("  function placeGateLocally"));
function createEditor() {
  const handlers = {}, pending = [], timers = new Map(), statuses = {};
  let code = "", changed = () => {}, timerId = 0, readOnly = false;
  const editor = {
    session: { setMode() {}, on(_event, callback) { changed = callback; } },
    setTheme() {}, setOptions() {}, focus() {},
    getReadOnly() { return readOnly; }, setReadOnly(value) { readOnly = value; },
    getValue() { return code; }, setValue(value) { code = value; changed(); },
  };
  const dollar = (selector) => ({
    on(event, callback) { handlers[selector + ":" + event] = callback; return this; },
    text(value) { statuses[selector] = value; return this; },
    attr() { return this; }, prop() { return this; }, addClass() { return this; },
  });
  dollar.ajax = (options) => pending.push(options);
  const context = {
    ace: { edit: () => editor }, $: dollar,
    document: { getElementById: () => ({ requestSubmit() {} }) },
    FormData: class { append() {} }, confirm: () => false, updateMessageArea() {},
    setTimeout(callback) { timers.set(++timerId, callback); return timerId; },
    clearTimeout(id) { timers.delete(id); },
  };
  vm.createContext(context);
  vm.runInContext(editorCode + importCode + loadCode + "\nglobalThis.subject = { replaceEditorCode, loadEditor, get valid() { return valid_verilog; } };", context);
  const flush = () => { const queued = [...timers.values()]; timers.clear(); queued.forEach((fn) => fn()); };
  const complete = (request, data = { success: true }) => { request.success({sourceRevision: "saved-revision", ...data}); request.complete?.(); };
  return { context, editor, pending, handlers, flush, complete, statuses };
}

for (const httpError of [false, true]) {
  for (const initialLoadDuringImport of [false, true]) {
    const { context, editor, pending, handlers, flush, complete } = createEditor();
    const saved = { success: true, code: "saved circuit" };
    context.subject.loadEditor();
    handlers["#import-verilog-file-input:change"].call({ files: [{}], value: "invalid.v" });
    if (initialLoadDuringImport) complete(pending[0], saved);
    if (httpError) {
      pending[1].error({ responseJSON: { error: "File too large" } }, "error", "HTTP 413");
      pending[1].complete();
    } else {
      complete(pending[1], { success: false, error: "Invalid Verilog" });
    }
    flush();
    assert.equal(pending[2].url, "/get_verilog_code", "failed import must restore an untouched editor, not reset the saved circuit");
    complete(pending[2], saved);
    if (!initialLoadDuringImport) complete(pending[0], { success: true, code: "stale circuit" });
    assert.equal(editor.getValue(), saved.code);
    assert.equal(context.subject.valid, true);
    assert.equal(pending.filter((request) => request.type === "POST").length, 1, "recovery must not write to the server");
  }
}

{
  const { context, editor, pending, handlers, complete } = createEditor();
  context.subject.loadEditor();
  handlers["#import-verilog-file-input:change"].call({ files: [{}], value: "invalid.v" });
  complete(pending[1], { success: false, error: "Invalid Verilog" });
  editor.setValue("new local circuit");
  complete(pending[2], { success: true, code: "saved circuit" });
  complete(pending[0], { success: true, code: "saved circuit" });
  assert.equal(editor.getValue(), "new local circuit", "recovery must not replace edits made after import failure");
}

{
  const { context, editor, pending, handlers, complete } = createEditor();
  context.subject.loadEditor();
  handlers["#import-verilog-file-input:change"].call({ files: [{}], value: "valid.v" });
  complete(pending[1], { success: true, code: "imported circuit" });
  complete(pending[0], { success: true, code: "stale circuit" });
  assert.equal(editor.getValue(), "imported circuit", "successful import must win over the initial load");
  assert.equal(pending.length, 2, "successful import must not trigger a recovery request");
}
console.log("PASS: failed imports preserve saved circuits during initial loading, and stale loads cannot replace edits/imports");

const { context, editor, pending, handlers, flush, complete, statuses } = createEditor();

context.subject.replaceEditorCode("first");
assert.equal(context.subject.valid, false);
flush();
assert.equal(pending.length, 1);
editor.setValue("second");
assert.equal(context.subject.valid, false);
flush();
assert.equal(pending.length, 1, "saves must not overlap");
complete(pending[0]);
assert.equal(context.subject.valid, false, "stale save must not validate newer edits");
assert.equal(pending.length, 2);
assert.equal(JSON.parse(pending[1].data).code, "second");
complete(pending[1]);
assert.equal(context.subject.valid, true);
assert.equal(statuses["#editor-status"], "Saved");
handlers["#load-example-button:click"]();
assert.equal(editor.getValue(), "second", "declining example replacement must preserve code");

context.subject.replaceEditorCode("");
handlers["#import-verilog-file-input:change"].call({ files: [{}], value: "invalid.v" });
assert.equal(pending[2].url, "/import_verilog_code");
complete(pending[2], { success: false, error: "Invalid Verilog" });
flush();
assert.equal(pending[3].url, "/reset_editor", "failed import must not discard a pending empty-editor reset");
complete(pending[3]);
assert.equal(context.subject.valid, false);
assert.equal(editor.getValue(), "");
assert.equal(statuses["#editor-status"], "Ready");
console.log("PASS: serialized saves, immediate invalidation, stale replies, confirmation, and empty-editor recovery");

// Use the actual algorithm callbacks: invalid forms must stop before any request.
for (const [name, start, end] of [
  ["gold", "  // Gold Button Click Event", "  // Exact Algorithm Apply Button"],
  ["exact", "  // Exact Algorithm Apply Button", "  function toggleCustomRelocations"],
  ["optimization", '  // Event listener for the "Optimize" button', "  // Trigger file input when the import verilog button"],
]) {
  let formValid = false, callback, request;
  const values = {
    "#exact-num-threads": "1", "#exact-timeout": "1000",
    "#gold-timeout": "1000", "#gold-num-vertex-expansions": "4", "#optimization-timeout": "1000",
  };
  const dollar = (selector) => ({
    on(_event, handler) { callback = handler; },
    prop() { return this; }, text() { return this; },
    val() { return values[selector] ?? ""; },
  });
  dollar.ajax = (options) => { request = options; };
  const runLayout = source.slice(source.indexOf("  function runLayout("), source.indexOf('  $("#ortho-button").on'));
  vm.runInNewContext(runLayout + source.slice(source.indexOf(start), source.indexOf(end)), {
    $: dollar, valid_verilog: true, editingLayout: false, updateMessageArea() {},
    beginProgress() { return { id: "run-id" }; },
    document: { getElementById(id) { if (id === `${name}Modal`) return null; assert.equal(id, `${name}-params-form`); return { reportValidity: () => formValid }; } },
  });
  callback();
  assert.equal(request, undefined, `${name} must not submit an invalid form`);
  formValid = true;
  callback();
  assert.equal(request.url, `/apply_${name}`);
  assert.equal(request.headers["X-Progress-ID"], "run-id");
  if (name === "exact") {
    const params = JSON.parse(request.data);
    assert.equal(params.upper_bound_x, 1000, "only optional blank bounds use the default");
    assert.equal(params.upper_bound_y, 1000);
    assert.equal(params.timeout, 1000, "valid timeouts must be preserved");
    assert.equal(params.upper_bound_area, undefined);
    values["#exact-upper-bound-area"] = "24";
    callback();
    assert.equal(JSON.parse(request.data).upper_bound_area, 24);
  } else if (name === "gold") {
    assert.equal(JSON.parse(request.data).seed, undefined);
    values["#gold-seed"] = "0";
    values["#gold-input-spacing"] = "2";
    values["#gold-vary-spacing:checked"] = values["#gold-straight-inverters:checked"] = "true";
    callback();
    const params = JSON.parse(request.data);
    assert.equal(params.seed, 0);
    assert.equal(params.tiles_to_skip_between_pis, 2);
    assert.equal(params.randomize_tiles_to_skip_between_pis, true);
    assert.equal(params.straight_inverters, true);
  }
}
console.log("PASS: algorithm forms validate before submitting and preserve optional Exact defaults");

{
  let selected, message, errorHandler;
  const dollar = (selector) => {
    selected = selector;
    return { removeClass() { return this; }, addClass() { return this; }, text(value) { message = value; }, on() {} };
  };
  dollar.ajax = (options) => { errorHandler = options.error; };
  const feedback = { $: dollar, invalidateEquivalence() {}, valid_verilog: true, editorRevision: 0, layoutRevision: 0 };
  vm.createContext(feedback);
  vm.runInContext(source.slice(source.indexOf("  // Message area update function"), source.indexOf("  // Handle layout creation")), feedback);
  vm.runInContext('updateMessageArea("Visible failure", "danger")', feedback);
  assert.equal(selected, "#message-area");
  vm.runInContext('updateMessageArea("Visible failure", "danger", { id: "sidbGateDesignModal" })', feedback);
  assert.equal(selected, "#message-area, #sidbGateDesignModal .modal-status");
  assert.equal(message, "Visible failure");
  feedback.$ = Object.assign(() => ({ on(_event, callback) { callback(); } }), { ajax: dollar.ajax });
  feedback.updateMessageArea = (value) => { message = value; };
  vm.runInContext(source.slice(source.indexOf("  // Check Equivalence"), source.indexOf('  $("#equivalence-area .close-equivalence")')), feedback);
  errorHandler({ responseJSON: { error: "Network not found." } }, "error", "NOT FOUND");
  assert.equal(message, "Failed to check equivalence: Network not found.");
}
console.log("PASS: errors reach the visible dialog and preserve backend explanations");

// Data-mapped rendering must refresh wire direction, cleared tiles, and named gates.
{
  const rendering = { currentClock: { hexagonal: false }, tilePitch: 60, hexRowHeight: Math.sqrt(3) / 2 };
  vm.createContext(rendering);
  vm.runInContext(
    source.slice(source.indexOf("  function tileImage("), source.indexOf("  // In handlePlaceGate function")) +
    source.slice(source.indexOf("  function updateGateLabel("), source.indexOf("  function deleteGate(")),
    rendering,
  );
  const data = { gateType: "BUF", tileNumber: 1, color: "#ffffff", label: "BUF" };
  const edges = [{ source: "left", target: "wire" }, { source: "wire", target: "bottom" }]
    .map((edge) => ({ data: (key) => edge[key] }));
  const node = {
    id: () => "wire", position: () => ({ x: 60, y: 60 }), connectedEdges: () => edges,
    data(key, value) {
      if (typeof key === "object") Object.assign(data, key);
      else if (arguments.length === 2) data[key] = value;
      else return data[key];
    },
  };
  rendering.cy = { getElementById: (id) => ({ position: () => id === "left" ? { x: 0, y: 60 } : { x: 60, y: 120 } }) };
  const image = (type, ...routes) => `data:image/svg+xml;utf8,${encodeURIComponent(rendering.createTileNumberSVG(1, type, ...routes))}`;
  rendering.updateGateLabel(node);
  assert.equal(data.image, image("buf", [[-1, 0]], [[0, 1]]));
  assert.match(decodeURIComponent(data.image), /rotate\(90 /);
  rendering.cy.getElementById = (id) => ({ position: () => id === "left" ? { x: 120, y: 60 } : { x: 60, y: 0 } });
  rendering.updateGateLabel(node);
  assert.match(decodeURIComponent(data.image), /M90 49 L49 49/);
  assert.match(decodeURIComponent(data.image), /rotate\(-90 /);
  assert.equal(data.backgroundColor, "palegoldenrod");
  assert.equal(data.label, "");
  // CFE can have two horizontal outputs. Each native wire must turn toward its own sink.
  data.gateType = "BUFK";
  data.routes = [[[0, -1], [-1, 0]], [[0, 1], [1, 0]]];
  rendering.updateGateLabel(node);
  const cfe = decodeURIComponent(data.image);
  assert.match(cfe, /M49 8 Q49 49 19 49/);
  assert.match(cfe, /M49 90 Q49 49 79 49/);
  assert.match(cfe, /rotate\(180 /);
  assert.match(cfe, /rotate\(0 /);
  // An even-row crossing receives one vertical index offset on each diagonal.
  rendering.currentClock.hexagonal = true;
  Object.assign(data, { gateType: "BUFC", y: 2, routes: [[[0, -1], [1, 1]], [[1, -1], [0, 1]]] });
  rendering.updateGateLabel(node);
  const h = Math.sqrt(3) / 2;
  assert.equal(data.image, image("bufc", [], [], [[[-0.5, -h], [0.5, h]], [[0.5, -h], [-0.5, h]]]));
  rendering.currentClock.hexagonal = false;
  data.gateType = "";
  rendering.updateGateLabel(node);
  assert.equal(data.image, image(""), "cleared tiles must lose the wire image");
  assert.equal(data.backgroundColor, data.color);
  Object.assign(data, { gateType: "PI", label: "named input" });
  rendering.updateGateLabel(node);
  assert.equal(data.image, image("pi"));
  assert.equal(data.backgroundColor, "lightgreen");
  assert.equal(data.label, "named input", "repainting must preserve user-provided names");
}
console.log("PASS: data-mapped rendering preserves wire orientation, cleared tiles, and gate names");

const exportCode = source.slice(source.indexOf("  // Export Layout"), source.indexOf("  // Trigger file input when the import button is clicked"));
context.canvasRevision = "rendered-layout";
context.window = { location: { href: "/designer" } };
context.updateMessageArea = (message, type) => { statuses.message = message; statuses.type = type; };
vm.runInContext(exportCode, context);
const exportClick = handlers[Object.keys(handlers).find((key) => key.includes("#export-qca-layout-button"))];
context.subject.replaceEditorCode("unsaved circuit");
(async () => {
  for (const jsonError of [true, false]) {
    context.fetch = async (route, options) => {
      assert.equal(route, "/export_qca_layout");
      assert.equal(options.headers["X-Layout-Revision"], "rendered-layout");
      return { ok: jsonError, status: jsonError ? 200 : 500, headers: { get: () => jsonError ? "application/json" : "text/html" }, json: async () => ({ error: "Unsupported layout" }) };
    };
    const button = { id: "export-qca-layout-button", disabled: false };
    const request = exportClick.call(button);
    assert.equal(button.disabled, true);
    await request;
    assert.equal(button.disabled, false);
    assert.equal(statuses.type, "danger");
    assert.match(statuses.message, jsonError ? /Unsupported layout/ : /HTTP 500/);
    assert.equal(context.window.location.href, "/designer");
    assert.equal(editor.getValue(), "unsaved circuit", "failed export must preserve editor contents");
  }
  console.log("PASS: JSON and HTTP export failures preserve the page/editor and restore the export button");

  const values = {
    "#sidb-canvas-count": "3", "#sidb-design-mode": "QUICKCELL", "#sidb-export-format": "svg",
    "#sidb-epsilon-r": "5.6", "#sidb-lambda-tf": "5.0", "#sidb-mu-minus": "-0.32", "#sidb-charge-base": "3",
    "#sidb-timeout": "55",
  };
  const button = { disabled: false }, controls = Object.keys(values).map(() => ({ disabled: false }));
  const downloads = [], requests = [];
  let submit, validatePositive, formValid = false, running = false, finishRequest, feedback;
  const form = { reportValidity: () => formValid, querySelectorAll: () => controls };
  const gateDesign = {
    beginProgress() {
      running = true;
      return { id: "run-id", stop() { running = false; } };
    },
    csrfToken: "session-token", canvasRevision: "rendered-layout",
    $: (selector) => ({
      on(_event, callback) {
        if (selector === "#sidb-gate-design-form") submit = callback;
        if (selector === "#sidb-epsilon-r, #sidb-lambda-tf") validatePositive = callback;
      },
      val: () => values[selector], addClass() {},
    }),
    document: {
      getElementById(id) { if (id === "sidbGateDesignModal") return null; assert.equal(id, "run-sidb-gate-design"); return button; },
      createElement: () => ({ click() { downloads.push(this.download); }, remove() {} }),
      body: { appendChild() {} },
    },
    URL: { createObjectURL: () => "blob:designed-layout", revokeObjectURL() {} },
    setTimeout(callback) { callback(); },
    updateMessageArea(message, type) { feedback = { message, type }; },
    updateLayout() { assert.fail("gate design must not overwrite the editable layout"); },
    fetch(route, options) {
      assert.equal(route, "/design_sidb_layout");
      assert.equal(options.method, "POST");
      assert.equal(options.headers["Content-Type"], "application/json");
      assert.equal(options.headers["X-CSRF-Token"], "session-token");
      assert.equal(options.headers["X-Progress-ID"], "run-id");
      requests.push(JSON.parse(options.body));
      return new Promise((resolve) => { finishRequest = resolve; });
    },
  };
  vm.runInNewContext(exportCode, gateDesign);
  for (const value of [0, -1, NaN, 5.6, 1e-9]) {
    let validationMessage;
    validatePositive.call({ valueAsNumber: value, setCustomValidity(message) { validationMessage = message; } });
    assert.equal(validationMessage, value > 0 ? "" : "Enter a value greater than zero.");
  }
  const clickDesign = () => submit.call(form, { preventDefault() {} });
  await clickDesign();
  assert.equal(requests.length, 0, "invalid input must not submit a search");
  formValid = true;
  button.disabled = true;
  await clickDesign();
  assert.equal(requests.length, 0, "unavailable gate design must not submit a search");
  button.disabled = false;

  for (const outcome of ["error", "svg", "sqd"]) {
    values["#sidb-export-format"] = outcome === "error" ? "svg" : outcome;
    values["#sidb-design-mode"] = outcome === "sqd" ? "RANDOM" : outcome === "error" ? "AUTOMATIC_EXHAUSTIVE_GATE_DESIGNER" : "QUICKCELL";
    values["#sidb-canvas-count"] = outcome === "error" ? "1" : "3";
    if (outcome === "sqd") Object.assign(values, {
      "#sidb-epsilon-r": "6.2", "#sidb-lambda-tf": "7.0", "#sidb-mu-minus": "-2.8e-1", "#sidb-charge-base": "2",
      "#sidb-timeout": "12",
    });
    const request = clickDesign();
    assert.equal(button.disabled, true);
    assert.ok(controls.every((control) => control.disabled));
    assert.equal(running, true);
    const count = requests.length;
    await clickDesign();
    assert.equal(requests.length, count, "a duplicate click must not start another search");
    assert.deepEqual(requests.at(-1), {
      number_of_canvas_sidbs: Number(values["#sidb-canvas-count"]),
      design_mode: values["#sidb-design-mode"], export_format: values["#sidb-export-format"],
      epsilon_r: outcome === "sqd" ? 6.2 : 5.6, lambda_tf: outcome === "sqd" ? 7 : 5,
      mu_minus: outcome === "sqd" ? -0.28 : -0.32, base: outcome === "sqd" ? 2 : 3,
      timeout: outcome === "sqd" ? 12000 : 55000,
    });
    finishRequest(outcome === "error"
      ? { ok: false, status: 400, headers: { get: () => "application/json" }, json: async () => ({ success: false, error: "No SiDB implementation found." }) }
      : { ok: true, headers: { get: () => "application/octet-stream" }, blob: async () => ({}) });
    await request;
    assert.equal(button.disabled, false);
    assert.ok(controls.every((control) => !control.disabled));
    assert.equal(running, false);
    assert.equal(feedback.type, outcome === "error" ? "danger" : "success");
    if (outcome === "error") assert.match(feedback.message, /No SiDB implementation found/);
    else assert.equal(downloads.at(-1), `layout_sidb_designed.${outcome}`);
  }
  assert.equal(downloads.length, 2);
  console.log("PASS: SiDB design validates inputs, blocks duplicate searches, restores controls on errors, and downloads SVG/SiQAD without changing the layout");
})().catch((error) => { console.error(error); process.exitCode = 1; });
