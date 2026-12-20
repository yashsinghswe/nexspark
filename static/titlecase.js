/* Title Case for headings, buttons, labels and other short UI text, on every page.
   A stylesheet can only capitalise every word ("Type DELETE To Confirm"); real Title Case keeps small words
   lowercase ("Type DELETE to Confirm"). Data shown inside these elements (in <b>, <code>, <kbd> or .raw:
   emails, keys, file names, names people typed) is never changed. */
(function () {
  const SEL = "h1,h2,h3,.btn,.tabs button,.seg button,label:not(.li),dt,.kpi .kl,.ring span,.badge,.nav>a .lbl,.util .lbl," +
    ".menu button,.lchips span,.st span,.navl,.ptabs button,.tabs a,.chip,.sbtn,.pane-ft button,th,.pinrow .lbl";
  const SKIP = ".agree,.legal,.tip-i,.tag,label .m,label .hint,b,code,kbd,.raw,input,textarea,select,option,#jobTitle,.gh,.drop h3,#wdrop h3,.who h3,.drop p,script,style";
  const SMALL = new Set("a an and as at but by for from in into nor of on or per the to vs via with".split(" "));

  function word(w, first) {
    // leave anything that isn't a plain lowercase word: emails, links, "e.g.", numbers, mixed case like "iOS"
    if (!/^[a-z]/.test(w) || /[@/:]|^[a-z]\.[a-z]/.test(w) || /[A-Z]/.test(w)) return w;
    if (!first && SMALL.has(w.replace(/[^a-z]/g, ""))) return w;
    return w.replace(/(^|-)([a-z])/g, (m, d, c) => d + c.toUpperCase());  // "full-time" -> "Full-Time"
  }

  function fix(el) {
    if (el.closest(SKIP)) return;
    let first = true;
    const walk = document.createTreeWalker(el, NodeFilter.SHOW_TEXT, {
      acceptNode: n => n.parentElement && n.parentElement.closest(SKIP) ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT
    });
    for (let n = walk.nextNode(); n; n = walk.nextNode()) {
      const parts = n.data.split(/(\s+)/);
      let changed = false;
      for (let i = 0; i < parts.length; i++) {
        if (!parts[i] || /^\s+$/.test(parts[i])) continue;
        const w = word(parts[i], first);
        first = false;
        if (w !== parts[i]) { parts[i] = w; changed = true; }
      }
      if (changed) n.data = parts.join("");
    }
  }

  function scan(root) {
    if (root.nodeType !== 1) return;
    if (root.matches(SEL)) fix(root);
    root.querySelectorAll(SEL).forEach(fix);
    const up = root.parentElement && root.parentElement.closest(SEL);
    if (up) fix(up);
  }

  function start() {
    scan(document.body);
    new MutationObserver(list => {
      for (const m of list) {
        if (m.type === "characterData") {
          const el = m.target.parentElement && m.target.parentElement.closest(SEL);
          if (el) fix(el);
        } else m.addedNodes.forEach(n => n.nodeType === 1 ? scan(n) : n.parentElement && scan(n.parentElement));
      }
    }).observe(document.body, {childList: true, subtree: true, characterData: true});
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start); else start();
})();
