"""Perception (MacPilot Slices 1-2): the screenshot, plus the page's DOM/accessibility structure.

Slice 1's baseline is the screenshot: a PNG of the viewport. Slice 2 (#36) adds the structure the grounder and
planner work from: every visible interactive element with a ref (e1, e2, ...), its role and accessible name
(derived from the DOM: aria-label, its <label>, its text, placeholder or value), its current value, and its box
normalised to 0-1000 across the viewport, plus the page's readable text. The refs are stamped onto the page as
data-macpilot-ref attributes, so the actor can find the element the grounder chose. A screenshot-only path is the
future ablation (the DESIGN.md §4 perception arm), not built here.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from macpilot.coords import Viewport


@dataclass(frozen=True)
class Observation:
    screenshot: Path
    viewport: Viewport


@dataclass(frozen=True)
class Perception:
    url: str
    title: str
    elements: list[dict[str, Any]]
    text: list[str]
    viewport: Viewport
    screenshot: Path | None = None
    digest: str = field(default="")

    def element(self, ref: str) -> dict[str, Any] | None:
        return next((e for e in self.elements if e["ref"] == ref), None)


def observe(page, path: str | Path) -> Observation:
    """Capture the viewport as a PNG at `path`; return it with the viewport size (CSS px)."""
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(out), type="png", full_page=False)
    size = page.viewport_size
    return Observation(out, Viewport(int(size["width"]), int(size["height"])))


SNAPSHOT_JS = r"""
() => {
  const vw = window.innerWidth, vh = window.innerHeight;
  document.querySelectorAll('[data-macpilot-ref]').forEach(e => e.removeAttribute('data-macpilot-ref'));
  const visible = el => {
    const s = getComputedStyle(el), r = el.getBoundingClientRect();
    return s.display !== 'none' && s.visibility !== 'hidden' && r.width > 0 && r.height > 0;
  };
  const clean = s => (s || '').replace(/\s+/g, ' ').trim();
  const role = el => {
    if (el.getAttribute('role')) return el.getAttribute('role');
    const t = el.tagName.toLowerCase(), type = (el.getAttribute('type') || '').toLowerCase();
    if (t === 'a') return 'link';
    if (t === 'button') return 'button';
    if (t === 'select') return 'combobox';
    if (t === 'textarea') return 'textbox';
    if (t === 'input') {
      if (['submit', 'button', 'reset'].includes(type)) return 'button';
      if (type === 'checkbox' || type === 'radio') return type;
      if (type === 'search') return 'searchbox';
      return 'textbox';
    }
    return t;
  };
  const name = el => clean(el.getAttribute('aria-label'))
    || (el.labels && el.labels.length ? clean(el.labels[0].innerText) : '')
    || clean(el.innerText) || clean(el.getAttribute('placeholder'))
    || (el.tagName === 'INPUT' ? clean(el.value) : '') || clean(el.getAttribute('name'));
  const elements = [];
  let n = 0;
  for (const el of document.querySelectorAll('a[href], button, input, select, textarea, [role=button], [role=link]')) {
    if (!visible(el) || (el.type || '') === 'hidden') continue;
    const ref = 'e' + (++n);
    el.setAttribute('data-macpilot-ref', ref);
    const r = el.getBoundingClientRect();
    const form = el.form || el.closest('form');
    const t = (el.getAttribute('type') || '').toLowerCase();
    const submits = !!form && ((el.tagName === 'BUTTON' && (t === '' || t === 'submit')) || (el.tagName === 'INPUT' && t === 'submit'));
    const e = {ref, role: role(el), name: name(el),
               box: [r.left / vw * 1000, r.top / vh * 1000, r.right / vw * 1000, r.bottom / vh * 1000].map(v => Math.round(v))};
    if (el.tagName === 'A') { const u = new URL(el.href, location.href); e.href = u.origin === location.origin ? u.pathname + u.search : u.href; if (el.hasAttribute('download')) e.download = true; }
    if (['INPUT', 'TEXTAREA', 'SELECT'].includes(el.tagName) && !['submit', 'button', 'checkbox', 'radio'].includes(t)) e.value = el.type === 'password' && el.value ? '•••' : el.value;
    if (t === 'checkbox' || t === 'radio') e.checked = el.checked;
    if (el.tagName === 'SELECT') e.options = [...el.options].map(o => clean(o.text));
    if (submits) e.submits = {method: (form.getAttribute('method') || 'get').toLowerCase(), action: new URL(form.action, location.href).pathname};
    if (el.disabled) e.disabled = true;
    elements.push(e);
  }
  const text = [];
  for (const el of document.querySelectorAll('h1, h2, h3, p, li, dt, dd, tr, label')) {
    if (!visible(el)) continue;
    const s = el.tagName === 'TR' ? [...el.cells].map(c => clean(c.innerText)).join(' | ') : clean(el.innerText);
    if (s && !text.includes(s)) text.push(s);
  }
  return {url: location.href, title: document.title, elements, text};
}
"""


def perceive(page, screenshot_path: str | Path | None = None) -> Perception:
    """The screenshot (if a path is given) and the DOM/AX snapshot of the page as it is now."""
    shot = observe(page, screenshot_path).screenshot if screenshot_path is not None else None
    snap = page.evaluate(SNAPSHOT_JS)
    size = page.viewport_size
    digest = hashlib.sha256(json.dumps([snap["url"], snap["elements"], snap["text"]], sort_keys=True).encode()).hexdigest()
    return Perception(snap["url"], snap["title"], snap["elements"], snap["text"],
                      Viewport(int(size["width"]), int(size["height"])), shot, digest)


def describe(p: Perception, origin: str, max_text: int = 4000) -> str:
    """The perception as the planner reads it: the page URL, the elements, the page text."""
    lines = [f"Page: {p.url}  (title: {p.title})", "Elements:"]
    for e in p.elements:
        bits = [f"{e['ref']} {e['role']} \"{e['name']}\""]
        if "href" in e:
            bits.append(f"href={e['href']}")
        if "value" in e:
            bits.append(f"value=\"{e['value']}\"")
        if "checked" in e:
            bits.append(f"checked={str(e['checked']).lower()}")
        if "options" in e:
            bits.append("options=" + json.dumps(e["options"]))
        if "submits" in e:
            bits.append(f"submits the form ({e['submits']['method'].upper()} {e['submits']['action']})")
        if e.get("download"):
            bits.append("downloads a file")
        if e.get("disabled"):
            bits.append("disabled")
        lines.append("  " + " ".join(bits))
    text, used = [], 0
    for t in p.text:
        if used + len(t) > max_text:
            text.append("…(text truncated)")
            break
        text.append("  " + t)
        used += len(t)
    return "\n".join(lines + ["Text:"] + text)
