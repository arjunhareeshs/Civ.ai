"""Reviewed, read-only page scripts. The agent picks one by `script_id`; it can never send JavaScript.

None of these read password/OTP values, hidden inputs, cookies or storage.
"""

from __future__ import annotations

from .schemas import ScriptId

_VIS = "const vis = el => !!(el && (el.offsetWidth || el.offsetHeight || el.getClientRects().length));"
_LABEL = r"""
const labelFor = el => {
  if (el.id) { const l = document.querySelector(`label[for="${CSS.escape(el.id)}"]`); if (l) return l.innerText.trim(); }
  const wrap = el.closest('label'); if (wrap) return wrap.innerText.trim();
  const by = el.getAttribute('aria-labelledby');
  if (by) { const l = document.getElementById(by); if (l) return l.innerText.trim(); }
  return el.getAttribute('aria-label') || el.getAttribute('placeholder') || el.name || '';
};
const secretType = el => ['password'].includes(el.type) || el.autocomplete === 'one-time-code';
"""

SCRIPTS: dict[ScriptId, str] = {
    ScriptId.EXTRACT_VISIBLE_TEXT: "(args) => {" + _VIS + r"""
  const max = args.max || 4000;
  const parts = [];
  const walker = document.createTreeWalker(document.body || document, NodeFilter.SHOW_TEXT);
  let n; let total = 0;
  while ((n = walker.nextNode()) && total < max) {
    const p = n.parentElement;
    if (!p || !vis(p) || ['SCRIPT','STYLE','NOSCRIPT'].includes(p.tagName)) continue;
    const t = n.textContent.replace(/\s+/g, ' ').trim();
    if (t) { parts.push(t); total += t.length + 1; }
  }
  return parts.join(' ').slice(0, max);
}""",
    ScriptId.LIST_FORM_CONTROLS: "() => {" + _VIS + _LABEL + r"""
  return [...document.querySelectorAll('input, select, textarea')]
    .filter(el => vis(el) && !['hidden','submit','button','image','reset'].includes(el.type))
    .slice(0, 60)
    .map(el => ({
      label: labelFor(el).slice(0, 120),
      type: el.tagName === 'SELECT' ? 'select' : el.tagName === 'TEXTAREA' ? 'textarea' : (el.type || 'text'),
      value: secretType(el) ? (el.value ? '****' : '')
           : el.tagName === 'SELECT' ? (el.value ? (el.selectedOptions[0]?.text || '') : '')
           : (['checkbox','radio'].includes(el.type) ? (el.checked ? 'checked' : '') : el.value),
      required: el.required || el.getAttribute('aria-required') === 'true',
      disabled: el.disabled,
      options: el.tagName === 'SELECT' ? [...el.options].map(o => o.text.trim()).filter(Boolean).slice(0, 40) : [],
    }));
}""",
    ScriptId.GET_ACCESSIBILITY_SUMMARY: "() => {" + _VIS + r"""
  const txt = el => (el.innerText || el.value || el.getAttribute('aria-label') || el.title || '').trim().slice(0, 100);
  const h = document.querySelector('h1') || document.querySelector('h2') || document.querySelector('[role=heading]');
  return {
    url: location.href, title: document.title, heading: h ? h.innerText.trim().slice(0, 200) : '',
    buttons: [...document.querySelectorAll('button, input[type=submit], input[type=button], [role=button]')]
               .filter(vis).map(txt).filter(Boolean).slice(0, 30),
    links: [...document.querySelectorAll('a[href]')].filter(vis).map(txt).filter(Boolean).slice(0, 40),
    dialogs: [...document.querySelectorAll('dialog[open], [role=dialog], [role=alertdialog], [aria-modal=true]')]
               .filter(vis).map(txt).filter(Boolean).slice(0, 5),
  };
}""",
    ScriptId.FIND_VALIDATION_ERRORS: "() => {" + _VIS + r"""
  const sel = '[role=alert], .error, .errors, .invalid-feedback, .field-validation-error, .text-danger, [aria-invalid=true] + *';
  const msgs = [...document.querySelectorAll(sel)].filter(vis).map(e => e.innerText.trim()).filter(Boolean);
  const invalid = [...document.querySelectorAll('input:invalid, select:invalid, textarea:invalid')]
    .filter(vis).map(e => e.validationMessage).filter(Boolean);
  return [...new Set([...msgs, ...invalid])].slice(0, 10);
}""",
    ScriptId.GET_TABLE_ROWS: "(args) => {" + _VIS + r"""
  const maxRows = args.max_rows || 15;
  return [...document.querySelectorAll('table')].filter(vis).slice(0, 3).map(t =>
    [...t.rows].slice(0, maxRows).map(r => [...r.cells].map(c => c.innerText.trim().slice(0, 80))));
}""",
    ScriptId.DETECT_LOGIN_OR_OTP: "() => {" + _VIS + _LABEL + r"""
  const fields = [...document.querySelectorAll('input')].filter(vis);
  return {
    password_field: fields.some(f => f.type === 'password'),
    otp_field: fields.some(f => f.autocomplete === 'one-time-code' || /otp|one.?time/i.test(labelFor(f) + ' ' + f.name)),
    captcha: !!document.querySelector('img[src*=captcha i], [class*=captcha i], iframe[src*=recaptcha], iframe[src*=hcaptcha]'),
    file_input: fields.some(f => f.type === 'file'),
  };
}""",
    ScriptId.DETECT_MODAL_OVERLAY: "() => {" + _VIS + r"""
  const W = innerWidth, H = innerHeight;
  const blockers = [...document.querySelectorAll('body *')].filter(el => {
    const s = getComputedStyle(el);
    if (!['fixed','sticky'].includes(s.position) || s.visibility === 'hidden' || s.display === 'none') return false;
    const r = el.getBoundingClientRect();
    return r.width * r.height > 0.3 * W * H && parseFloat(s.opacity || '1') > 0.1;
  }).slice(0, 3);
  return blockers.map(el => (el.innerText || '').trim().slice(0, 160)).filter(Boolean);
}""",
    ScriptId.DETECT_SCROLL_CONTAINER: r"""() => {
  const root = document.scrollingElement || document.documentElement;
  let best = root, bestH = root.scrollHeight - root.clientHeight;
  for (const el of document.querySelectorAll('main, [role=main], div, section')) {
    const s = getComputedStyle(el);
    if (!/(auto|scroll)/.test(s.overflowY)) continue;
    const extra = el.scrollHeight - el.clientHeight;
    if (extra > bestH && el.clientHeight > 200) { best = el; bestH = extra; }
  }
  return { is_root: best === root, scroll_height: best.scrollHeight, client_height: best.clientHeight,
           scroll_top: best.scrollTop };
}""",
}


async def run(page, script_id: ScriptId, arguments: dict | None = None):
    src = SCRIPTS[ScriptId(script_id)]
    if src.startswith("(args)"):
        return await page.evaluate(src, arguments or {})
    return await page.evaluate(src)
