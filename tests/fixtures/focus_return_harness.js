// Fake-DOM harness for test_return_focus_survives_the_reload_that_rerenders_the_opener.
// The test prepends the real keyOf (fd-shared-styles.js), OPENER_ATTRS and the
// panel's _opener/_returnFocus/_focusOpener (as class P) before running this.
/* global P, keyOf */
let active = null;
const body = { tagName: "BODY", isConnected: true };
globalThis.document = { body };
globalThis.window = { _fd: { keyOf, deepActive: () => active || body } };

const match = (sel, n) => {
  if (sel.startsWith("#")) return n.id === sel.slice(1);
  return [...sel.matchAll(/\[([^=]+)="([^"]*)"\]/g)].every(([, k, v]) => n.attrs[k] === v);
};
const mkRoot = () => ({
  nodes: [],
  querySelector(sel) { return this.nodes.find((n) => n.isConnected && match(sel, n)) || null; },
});
const mk = (root, attrs = {}) => {
  const n = {
    nodeType: 1, id: "", attrs, isConnected: true, disabled: false,
    hasAttribute(k) { return k in this.attrs; },
    getAttribute(k) { return this.attrs[k]; },
    getRootNode() { return root; },
    focus() { if (this.isConnected) active = this; },
  };
  root.nodes.push(n);
  return n;
};
const gone = (n) => { n.isConnected = false; if (active === n) active = null; };
const tick = () => new Promise((r) => setTimeout(r, 0));
const deferred = () => {
  let resolve;
  const p = new Promise((r) => { resolve = r; });
  return { p, resolve };
};

async function run(name, { goneEarly = false, userMoves = false, attrs = { "data-act": "planwizard" } } = {}) {
  const root = mkRoot();
  const p = new P();
  const title = mk(root, { "data-title": "1" });
  p._focusTitle = () => title.isConnected && title.focus();
  const opener = mk(root, attrs);
  opener.focus();
  const ref = p._opener();
  // the layer is open: focus sits inside it
  active = mk(mkRoot(), {});
  const reload = deferred();
  if (goneEarly) gone(opener); // fd-questions paints "loading" synchronously
  p._returnFocus(ref, reload.p);
  const placed = active;
  let other = null;
  if (userMoves) { other = mk(mkRoot(), {}); other.focus(); }
  // the GET resolves and the container re-renders: opener and title are new nodes
  gone(opener);
  gone(title);
  const again = mk(root, { ...attrs });
  reload.resolve();
  await tick();
  return {
    name,
    placedOpener: placed === opener,
    placedTitle: placed === title,
    onReplacement: active === again,
    onOther: other !== null && active === other,
    onBody: !active,
  };
}

(async () => {
  const out = [
    await run("home"),
    await run("questions", { goneEarly: true }),
    await run("moved", { userMoves: true }),
    await run("nokey", { attrs: {} }),
  ];
  process.stdout.write(JSON.stringify(out));
})();
