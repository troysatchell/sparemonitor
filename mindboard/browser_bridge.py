"""Unified Native Browser State & Sub-15ms Semantic Agent Browser Bridge for SpareMonitor.

Single unified browser (native macOS WKWebView with persistent cookies, multi-tab strip,
Phone/Desktop viewport toggle, and live localhost auto-refresh) with automatic per-origin
agent safety:
  - Local dev origins (`localhost`, `127.0.0.1`, `::1`, `*.localhost`,
    `/preview-file/*`, `/_preview/*`): automatically **Autonomous Agent R/W**
    (navigate, reload, click @e1, fill @e2, eval, live console.error & HTTP 4xx/5xx).
  - External web origins (`github.com`, `x.com`, `google.com`, etc.): default to
    `copilot` ON so agents can act directly in SpareMonitor's browser whenever asked
    (users can cycle `readonly` → `copilot` → `auto` in-pane at any time:
    `copilot` pauses for 1-tap approval before destructive/submit actions, while
    `auto` skips those confirmation prompts). `eval` is disabled on external origins
    by default.
  - Always yields to the user on CAPTCHA/anti-bot challenges or payment/password/2FA fields.

Backward-compatible channel aliases (`dev`, `web`, `browser`) all operate on the same
unified browser state.

Zero background polling threads: commands dispatch over SpareMonitor's existing SSE
connection (or native WKScriptMessageHandler) and wake the waiting HTTP caller via
a per-command threading.Event in ~5-15ms.
"""
from __future__ import annotations

import html.parser
import os
import re
import threading
import time
import urllib.error
import urllib.request
import uuid
from typing import Any, Callable
from urllib.parse import urlparse

VALID_CHANNELS = ("dev", "web", "browser")
WEB_MODES = ("readonly", "copilot", "auto")
READ_ONLY_SAFE_ACTIONS = frozenset(
    {"status", "snapshot", "read", "console", "network", "tabs", "profiles", "open", "navigate", "new_tab", "switch_tab", "screenshot", "await_human"}
)
MUTATING_WEB_ACTIONS = frozenset(
    {"reload", "back", "forward", "click", "dblclick", "hover", "fill", "press", "scroll", "select", "eval", "close_tab", "upload", "batch"}
)

_BLOCKED_UPLOAD_SEGMENTS = frozenset(
    {".ssh", ".aws", ".gnupg", ".kube", ".docker", "keychains", "cookies"}
)
_BLOCKED_UPLOAD_BASENAMES = frozenset(
    {".env", ".npmrc", ".netrc", ".pypirc", "credentials", "id_rsa", "id_ed25519", "id_ecdsa"}
)


def validate_upload_paths(payload: dict[str, Any] | None) -> tuple[list[str], str | None]:
    """Validate local file path(s) for browser file upload.

    Requires existing regular files inside the user's home directory and rejects
    sensitive credential directories/dotfiles.
    """
    raw_paths: list[str] = []
    if isinstance(payload, dict):
        if isinstance(payload.get("paths"), list):
            raw_paths.extend(str(p).strip() for p in payload["paths"] if str(p).strip())
        single = str(payload.get("path") or "").strip()
        if single and single not in raw_paths:
            raw_paths.insert(0, single)
    if not raw_paths:
        return [], "Missing required `path` (or `paths`) for browser file upload."

    home_real = os.path.realpath(os.path.expanduser("~"))
    resolved: list[str] = []
    for raw in raw_paths:
        expanded = os.path.expanduser(raw)
        real = os.path.realpath(expanded)
        try:
            rel = os.path.relpath(real, home_real)
        except ValueError:
            return [], f"Upload path must reside inside home directory: {raw}"
        if rel == ".." or rel.startswith(".." + os.sep):
            return [], f"Upload path outside home directory is blocked: {raw}"
        parts_lower = [part.lower() for part in rel.split(os.sep)]
        if any(part in _BLOCKED_UPLOAD_SEGMENTS for part in parts_lower):
            return [], f"Upload from sensitive directory is blocked: {raw}"
        base_lower = os.path.basename(real).lower()
        if base_lower in _BLOCKED_UPLOAD_BASENAMES or base_lower.startswith(".env."):
            return [], f"Upload of sensitive credential file is blocked: {raw}"
        if not os.path.isfile(real):
            return [], f"Upload file not found or not a regular file: {raw}"
        resolved.append(real)
    return resolved, None

CHALLENGE_PATTERNS = re.compile(
    r"\b(recaptcha|hcaptcha|cf-turnstile|cloudflare\s+turnstile|verify\s+you\s+are\s+human|are\s+you\s+a\s+robot|arkose|funcaptcha|datadome|captcha-delivery|perimeterx|px-captcha|awswaf|ak-challenge)\b",
    re.IGNORECASE,
)
PAYMENT_FIELD_PATTERNS = re.compile(
    r"\b(cc-number|cc-csc|cc-exp|card[_-]?number|cvv|cvc|stripe-card|braintree|password|one[-_]?time[-_]?code|otp|totp|2fa|passcode|api[-_]?key|ssn|social[-_]?security|tax[-_]?id|routing[-_]?number|account[-_]?number|iban|client[-_]?secret|access[-_]?token|private[-_]?key)\b",
    re.IGNORECASE,
)
DESTRUCTIVE_EXTERNAL_ACTION_PATTERNS = re.compile(
    r"\b("
    r"place\s+(?:your\s+)?order|complete\s+(?:your\s+)?purchase|buy\s+now|pay\s+(?:now|\$\s*\d)|"
    r"wire\s+transfer|send\s+(?:money|payment|wire)|confirm\s+(?:payment|purchase|transfer)|"
    r"delete\s+(?:my\s+|this\s+|your\s+)?(?:account|repository|repo|project|workspace|organization|database|cluster)|"
    r"terminate\s+(?:account|instance)|submit\s+(?:your\s+)?application"
    r")\b",
    re.IGNORECASE,
)


# Injected into both /_preview/<port>/ HTML pages (Dev Browser) AND native macOS
# Real Browser WKWebView via WKUserScript (atDocumentStart) so every page exposes
# sub-15ms @e1/@e2 semantic refs, clean Markdown extraction, and live error telemetry.
BROWSER_AGENT_JS = r"""
(function() {
  if (window.__mbAgent && window.__mbAgent._v === 7) return;
  const MAX_LOG = 40;
  const consoleErrors = [];
  const networkFailures = [];
  let lastSnapId = 0;
  let refRegistry = new Map();
  let elOffsets = new WeakMap();
  const isLocalOrigin = (function() {
    try {
      const h = String((window.location && window.location.hostname) || '').toLowerCase();
      return h === 'localhost' || h === '127.0.0.1' || h === '::1' || h === '[::1]' || h.endsWith('.localhost');
    } catch (_) {
      return false;
    }
  })();

  function pushBounded(arr, item) {
    arr.push(item);
    if (arr.length > MAX_LOG) arr.shift();
  }

  function safeStr(v, maxLen) {
    try {
      if (v === null || v === undefined) return '';
      if (typeof v === 'string') return v.slice(0, maxLen || 320);
      if (v instanceof Error) return ((v.name || 'Error') + ': ' + (v.message || '')).slice(0, maxLen || 320);
      return JSON.stringify(v).slice(0, maxLen || 320);
    } catch (_) {
      return String(v).slice(0, maxLen || 320);
    }
  }

  // Only instrument console.error / fetch / XHR on local dev origins so external
  // auth, 2-step verification, and anti-fraud scripts never see tampered globals.
  if (isLocalOrigin) {
    // 1. Capture console.error, uncaught exceptions, and unhandled rejections
    const origErr = console.error;
    console.error = function() {
      try {
        const msg = Array.prototype.map.call(arguments, function(a) { return safeStr(a, 240); }).join(' ');
        if (msg) pushBounded(consoleErrors, { type: 'console.error', message: msg, at: Date.now() });
      } catch (_) {}
      if (origErr) return origErr.apply(this, arguments);
    };

    window.addEventListener('error', function(ev) {
      try {
        const msg = (ev && ev.message) ? (ev.message + (ev.filename ? ' (' + ev.filename + ':' + (ev.lineno || 0) + ')' : '')) : 'Uncaught error';
        pushBounded(consoleErrors, { type: 'exception', message: safeStr(msg, 300), at: Date.now() });
      } catch (_) {}
    });

    window.addEventListener('unhandledrejection', function(ev) {
      try {
        pushBounded(consoleErrors, { type: 'unhandledrejection', message: safeStr(ev && ev.reason, 300), at: Date.now() });
      } catch (_) {}
    });

    // 2. Capture failed fetch() and XMLHttpRequest (HTTP 4xx/5xx & network errors)
    if (window.fetch && !window.fetch.__mbWrapped) {
      const origFetch = window.fetch;
      const wrappedFetch = function(input, init) {
        const url = typeof input === 'string' ? input : (input && input.url ? input.url : '');
        const method = (init && init.method) || (input && input.method) || 'GET';
        return origFetch.apply(this, arguments).then(function(resp) {
          if (resp && resp.status >= 400) {
            pushBounded(networkFailures, {
              method: String(method).toUpperCase(),
              url: safeStr(url, 240),
              status: resp.status,
              statusText: safeStr(resp.statusText, 80),
              at: Date.now()
            });
          }
          return resp;
        }, function(err) {
          pushBounded(networkFailures, {
            method: String(method).toUpperCase(),
            url: safeStr(url, 240),
            status: 0,
            statusText: safeStr(err, 120),
            at: Date.now()
          });
          throw err;
        });
      };
      wrappedFetch.__mbWrapped = true;
      window.fetch = wrappedFetch;
    }

    if (window.XMLHttpRequest && !XMLHttpRequest.prototype.__mbWrapped) {
      const origOpen = XMLHttpRequest.prototype.open;
      const origSend = XMLHttpRequest.prototype.send;
      XMLHttpRequest.prototype.open = function(method, url) {
        this.__mbMethod = method || 'GET';
        this.__mbUrl = url || '';
        return origOpen.apply(this, arguments);
      };
      XMLHttpRequest.prototype.send = function() {
        const xhr = this;
        xhr.addEventListener('loadend', function() {
          if (xhr.status >= 400 || xhr.status === 0) {
            pushBounded(networkFailures, {
              method: String(xhr.__mbMethod || 'GET').toUpperCase(),
              url: safeStr(xhr.__mbUrl || '', 240),
              status: xhr.status,
              statusText: safeStr(xhr.statusText || (xhr.status === 0 ? 'Network error' : ''), 80),
              at: Date.now()
            });
          }
        });
        return origSend.apply(this, arguments);
      };
      XMLHttpRequest.prototype.__mbWrapped = true;
    }
  }

  function isVisible(el) {
    if (!el || el.nodeType !== 1) return false;
    if (el.hidden || el.getAttribute('aria-hidden') === 'true') return false;
    const cs = window.getComputedStyle(el);
    if (!cs || cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity || '1') < 0.02) return false;
    const r = el.getBoundingClientRect();
    return r.width >= 3 && r.height >= 3;
  }

  function cleanText(s, maxLen) {
    return String(s || '').replace(/\s+/g, ' ').trim().slice(0, maxLen || 140);
  }

  function labelFor(el) {
    const aria = el.getAttribute('aria-label');
    if (aria) return cleanText(aria, 120);
    const labelledBy = el.getAttribute('aria-labelledby');
    if (labelledBy) {
      const target = document.getElementById(labelledBy);
      if (target) return cleanText(target.innerText || target.textContent, 120);
    }
    if (el.id) {
      try {
        const lbl = document.querySelector('label[for="' + CSS.escape(el.id) + '"]');
        if (lbl) return cleanText(lbl.innerText || lbl.textContent, 120);
      } catch (_) {}
    }
    const ph = el.getAttribute('placeholder');
    let txt = cleanText(el.innerText || el.textContent || el.value || ph || el.getAttribute('title') || '', 120);
    if (!txt) {
      const img = el.querySelector && el.querySelector('img[alt]');
      if (img && img.getAttribute('alt')) txt = cleanText(img.getAttribute('alt'), 120);
    }
    if (!txt) {
      const svgTitle = el.querySelector && el.querySelector('svg title');
      if (svgTitle) txt = cleanText(svgTitle.textContent, 120);
    }
    if (!txt) {
      const nestedAria = el.querySelector && el.querySelector('[aria-label]');
      if (nestedAria) txt = cleanText(nestedAria.getAttribute('aria-label'), 120);
    }
    if (!txt) txt = cleanText(el.getAttribute('name') || '', 120);
    return txt;
  }

  function isVisibleChallengeEl(el) {
    if (!isVisible(el)) return false;
    if (el.closest && el.closest('.grecaptcha-badge')) return false;
    const r = el.getBoundingClientRect();
    if (r.width < 40 || r.height < 32) return false;
    if (el.tagName && el.tagName.toLowerCase() === 'iframe') {
      const src = String(el.getAttribute('src') || '').toLowerCase();
      // Ignore invisible / badge reCAPTCHA v3 anchor frames that sit off-flow on normal apps (Spotify, Gmail, Notion)
      if (src.includes('recaptcha') && !src.includes('bframe') && !src.includes('challenge')) {
        if (r.width < 220 || r.height < 60) return false;
      }
    }
    return true;
  }

  function collectRoots(rootNode, ox, oy, depth, out) {
    if (!rootNode || depth > 4) return;
    out.push({ root: rootNode, ox: ox, oy: oy });
    let all;
    try {
      all = rootNode.querySelectorAll('*');
    } catch (_) {
      return;
    }
    for (let i = 0; i < all.length; i++) {
      const node = all[i];
      if (node.shadowRoot) {
        collectRoots(node.shadowRoot, ox, oy, depth + 1, out);
      }
      if (depth <= 2 && node.tagName && node.tagName.toLowerCase() === 'iframe') {
        try {
          if (!isVisible(node)) continue;
          const cd = node.contentDocument;
          if (cd && cd.documentElement) {
            const fr = node.getBoundingClientRect();
            if (fr.width >= 8 && fr.height >= 8) {
              collectRoots(cd, ox + fr.left, oy + fr.top, depth + 1, out);
            }
          }
        } catch (_) {
          // Cross-origin iframe: leave 100% untouched for security and anti-bot stealth
        }
      }
    }
  }

  function queryAllDeep(selector) {
    const roots = [];
    collectRoots(document, 0, 0, 0, roots);
    const items = [];
    for (let r = 0; r < roots.length; r++) {
      const entry = roots[r];
      let matched;
      try {
        matched = entry.root.querySelectorAll(selector);
      } catch (_) {
        continue;
      }
      for (let m = 0; m < matched.length; m++) {
        const el = matched[m];
        try { elOffsets.set(el, [entry.ox, entry.oy]); } catch (_) {}
        items.push(el);
      }
    }
    return items;
  }

  function computeLayerSig() {
    const base = String(location.href || '').split('#')[0];
    let dlgParts = [];
    try {
      const dlgs = queryAllDeep('dialog[open], [role="dialog"], [role="alertdialog"], [aria-modal="true"]');
      for (let i = 0; i < dlgs.length; i++) {
        if (!isVisible(dlgs[i])) continue;
        dlgParts.push((dlgs[i].id || dlgs[i].getAttribute('aria-label') || dlgs[i].tagName).slice(0, 24));
      }
    } catch (_) {}
    return base + '|d:' + dlgParts.length + ':' + dlgParts.join(',');
  }

  function detectGate() {
    const captchaNodes = queryAllDeep(
      'iframe[src*="recaptcha"], iframe[src*="hcaptcha"], iframe[src*="turnstile"], ' +
      'iframe[src*="captcha-delivery.com"], iframe[src*="datadome"], iframe[src*="perimeterx"], ' +
      'iframe[src*="arkoselabs"], iframe[src*="funcaptcha"], ' +
      '.cf-turnstile, .g-recaptcha, .h-captcha, #challenge-running, ' +
      '#px-captcha, #amzn-captcha-verify-button, awswaf-captcha, #ak-challenge, #sec-if-cpt-container'
    );
    for (let i = 0; i < captchaNodes.length; i++) {
      if (isVisibleChallengeEl(captchaNodes[i])) {
        return 'captcha_or_challenge';
      }
    }
    const titleTxt = cleanText(document.title || '', 240);
    const bodyRaw = (document.body && document.body.innerText) || '';
    const bodyTxt = cleanText(bodyRaw.slice(0, 1600), 1600);
    if (/\b(just a moment|attention required|verify you are human|are you a robot|cloudflare turnstile|security check required|pardon our interruption|access to this page has been denied)\b/i.test(titleTxt)) {
      return 'captcha_or_challenge';
    }
    if (bodyRaw.length < 4000 && /\b(verify you are human|are you a robot|cloudflare turnstile|security check required|complete the captcha|press and hold to confirm you are human)\b/i.test(bodyTxt)) {
      return 'captcha_or_challenge';
    }
    return '';
  }

  function isSensitivePaymentElement(el) {
    if (!el) return false;
    const elType = String(el.type || el.getAttribute('type') || '').toLowerCase();
    if (elType === 'password') return true;
    const ac = String(el.getAttribute('autocomplete') || '').toLowerCase();
    if (/(?:password|one-time-code|cc-number|cc-csc|cc-exp)/i.test(ac)) return true;
    const blob = [
      ac,
      el.getAttribute('name') || '',
      el.getAttribute('id') || '',
      el.getAttribute('placeholder') || '',
      el.getAttribute('aria-label') || ''
    ].join(' ');
    return /\b(cc-number|cc-csc|cc-exp|card[_-]?number|cvv|cvc|password|one[-_]?time[-_]?code|otp|totp|2fa|passcode|api[-_]?key|ssn|social[-_]?security|tax[-_]?id|routing[-_]?number|account[-_]?number|iban|client[-_]?secret|access[-_]?token|private[-_]?key)\b/i.test(blob);
  }

  function snapshot(maxItems, opts) {
    const limit = Math.max(10, Math.min(200, Number(maxItems) || 110));
    const offset = Math.max(0, Number((opts && opts.offset) || 0));
    const viewportOnly = Boolean(opts && opts.viewport_only);
    const vpW = window.innerWidth || 1280;
    const vpH = window.innerHeight || 800;
    const staleRefs = queryAllDeep('[data-mb-ref]');
    for (let s = 0; s < staleRefs.length; s++) {
      staleRefs[s].removeAttribute('data-mb-ref');
    }
    refRegistry = new Map();
    lastSnapId += 1;
    const snapId = 's-' + lastSnapId;
    const sel = 'a[href], button, input, textarea, select, summary, label[for], [role="button"], [role="link"], [role="tab"], [role="menuitem"], [role="checkbox"], [role="radio"], [role="option"], [role="switch"], [role="combobox"], [contenteditable="true"]';
    const nodes = queryAllDeep(sel);
    const allMatched = [];
    let idx = 1;
    for (let i = 0; i < nodes.length; i++) {
      const el = nodes[i];
      if (!isVisible(el)) continue;
      const tag = el.tagName.toLowerCase();
      if (tag === 'label') {
        const rootDoc = el.getRootNode ? el.getRootNode() : document;
        const forId = el.getAttribute('for');
        const ctl = (forId && rootDoc.getElementById) ? rootDoc.getElementById(forId) : el.querySelector('input');
        const ctlType = ctl ? String(ctl.getAttribute('type') || '').toLowerCase() : '';
        if (ctlType !== 'radio' && ctlType !== 'checkbox' && ctlType !== 'file') continue;
      }
      const type = (el.getAttribute('type') || '').toLowerCase();
      const lbl = labelFor(el);
      const nameAttr = cleanText(el.getAttribute('name') || '', 60);
      const phAttr = cleanText(el.getAttribute('placeholder') || '', 80);
      const hrefAttr = tag === 'a' ? cleanText(el.href || el.getAttribute('href') || '', 200) : '';
      const isFormControl = tag === 'input' || tag === 'textarea' || tag === 'select' || el.isContentEditable;
      if (!isFormControl && !lbl && !phAttr && !nameAttr && !hrefAttr) continue;
      const rInfo = rectInfoFor(el);
      const rect = rInfo.rect || [0, 0, 0, 0];
      if (viewportOnly && (rect[0] + rect[2] < 0 || rect[1] + rect[3] < 0 || rect[0] > vpW || rect[1] > vpH)) {
        continue;
      }
      const ref = '@e' + idx++;
      el.setAttribute('data-mb-ref', ref);
      refRegistry.set(ref, el);
      const isPwd = type === 'password';
      const isSens = isSensitivePaymentElement(el);
      allMatched.push({
        ref: ref,
        tag: tag,
        role: el.getAttribute('role') || tag,
        type: type,
        label: lbl,
        name: nameAttr,
        placeholder: phAttr,
        value: (isPwd || isSens) ? '••••••' : cleanText(el.value || '', 80),
        href: hrefAttr,
        disabled: Boolean(el.disabled || el.getAttribute('aria-disabled') === 'true'),
        checked: typeof el.checked === 'boolean' ? el.checked : null,
        sensitive_payment: isSens,
        rect: rect
      });
    }
    const elements = allMatched.slice(offset, offset + limit);
    const headings = [];
    const hNodes = queryAllDeep('h1, h2, h3');
    for (let j = 0; j < hNodes.length && headings.length < 24; j++) {
      if (!isVisible(hNodes[j])) continue;
      const ht = cleanText(hNodes[j].innerText || hNodes[j].textContent, 140);
      if (ht) headings.push({ level: hNodes[j].tagName.toLowerCase(), text: ht });
    }
    const selection = cleanText((window.getSelection && window.getSelection().toString()) || '', 1200);
    return {
      ok: true,
      snap_id: snapId,
      layer_sig: computeLayerSig(),
      url: String(location.href || ''),
      title: String(document.title || ''),
      gate: detectGate(),
      selection: selection,
      headings: headings,
      elements: elements,
      total_elements: allMatched.length,
      offset: offset,
      has_more: (offset + elements.length) < allMatched.length,
      console_errors: consoleErrors.slice(-15),
      network_failures: networkFailures.slice(-15),
      viewport: { width: vpW, height: vpH, scrollY: Math.round(window.scrollY || 0) }
    };
  }

  function readMarkdown(maxChars) {
    const budget = Math.max(800, Math.min(40000, Number(maxChars) || 14000));
    const root = document.querySelector('main, article, [role="main"]') || document.body;
    if (!root) {
      return { ok: true, url: String(location.href || ''), title: String(document.title || ''), markdown: '', selection: '' };
    }
    const lines = [];
    if (document.title) lines.push('# ' + cleanText(document.title, 200), '');
    const blocks = root.querySelectorAll('h1, h2, h3, h4, p, li, pre, blockquote');
    const seen = new Set();
    let total = lines.join('\n').length;
    for (let i = 0; i < blocks.length; i++) {
      const b = blocks[i];
      if (!isVisible(b)) continue;
      if (b.closest('nav, footer, [aria-hidden="true"]')) continue;
      const tag = b.tagName.toLowerCase();
      const txt = tag === 'pre'
        ? String(b.innerText || b.textContent || '').trim().slice(0, 1200)
        : cleanText(b.innerText || b.textContent || '', 600);
      if (!txt || seen.has(tag + ':' + txt)) continue;
      seen.add(tag + ':' + txt);
      let formatted = txt;
      if (tag === 'h1') formatted = '\n## ' + txt;
      else if (tag === 'h2') formatted = '\n## ' + txt;
      else if (tag === 'h3' || tag === 'h4') formatted = '\n### ' + txt;
      else if (tag === 'li') formatted = '- ' + txt;
      else if (tag === 'blockquote') formatted = '> ' + txt;
      else if (tag === 'pre') formatted = '```\n' + txt + '\n```';
      lines.push(formatted);
      total += formatted.length + 1;
      if (total >= budget) break;
    }
    if (lines.length <= 4 || total < 320) {
      const spaBlocks = root.querySelectorAll('[role="row"], [role="listitem"], [role="article"], tr');
      for (let k = 0; k < spaBlocks.length; k++) {
        const sb = spaBlocks[k];
        if (!isVisible(sb)) continue;
        if (sb.closest('nav, footer, [aria-hidden="true"]')) continue;
        const txt = cleanText(sb.innerText || sb.textContent || '', 400);
        if (!txt || seen.has('spa:' + txt)) continue;
        seen.add('spa:' + txt);
        const formatted = '- ' + txt;
        lines.push(formatted);
        total += formatted.length + 1;
        if (total >= budget) break;
      }
    }
    if ((lines.length <= 2 || total < 220) && root) {
      const fallbackText = String(root.innerText || (document.body && document.body.innerText) || '')
        .split('\n')
        .map(function(ln) { return ln.replace(/\s+/g, ' ').trim(); })
        .filter(Boolean)
        .slice(0, 120)
        .join('\n');
      if (fallbackText) lines.push(fallbackText.slice(0, Math.max(400, budget - total)));
    }
    return {
      ok: true,
      url: String(location.href || ''),
      title: String(document.title || ''),
      gate: detectGate(),
      selection: cleanText((window.getSelection && window.getSelection().toString()) || '', 2000),
      markdown: lines.join('\n').trim().slice(0, budget)
    };
  }

  function findByRefAttr(normRef) {
    const clean = normRef.replace(/"/g, '');
    const regEl = refRegistry.get(clean);
    if (regEl) return regEl;
    const found = queryAllDeep('[data-mb-ref="' + clean + '"]');
    return found.length > 0 ? found[0] : null;
  }

  function resolveTarget(cmd) {
    const ref = String(cmd.ref || '').trim();
    if (ref) {
      const normRef = ref.startsWith('@') ? ref : ('@' + ref);
      let el = findByRefAttr(normRef);
      if (!el && lastSnapId === 0) {
        // Cold call on an unsnapshotted document: index once safely
        snapshot(140);
        el = findByRefAttr(normRef);
      }
      if (!el || !el.isConnected || !isVisible(el)) {
        return { __staleRef: normRef };
      }
      return el;
    }
    if (cmd.selector) {
      const deepHits = queryAllDeep(String(cmd.selector));
      for (let i = 0; i < deepHits.length; i++) {
        if (isVisible(deepHits[i])) return deepHits[i];
      }
      return deepHits.length > 0 ? deepHits[0] : null;
    }
    if (cmd.text) {
      const snap = snapshot(160);
      const needle = String(cmd.text).toLowerCase();
      const hit = snap.elements.find(function(it) { return (it.label || '').toLowerCase().includes(needle); });
      if (hit) return findByRefAttr(hit.ref);
    }
    return null;
  }

  function setNativeValue(el, val) {
    const tag = el.tagName.toLowerCase();
    const win = (el.ownerDocument && el.ownerDocument.defaultView) || window;
    const proto = tag === 'textarea' ? win.HTMLTextAreaElement.prototype : win.HTMLInputElement.prototype;
    const desc = proto && Object.getOwnPropertyDescriptor(proto, 'value');
    if (desc && desc.set) desc.set.call(el, val);
    else el.value = val;
    el.dispatchEvent(new Event('input', { bubbles: true }));
    el.dispatchEvent(new Event('change', { bubbles: true }));
  }

  function fillContentEditable(el, val) {
    const doc = el.ownerDocument || document;
    const win = doc.defaultView || window;
    const strVal = String(val ?? '');
    try {
      el.focus({ preventScroll: true });
      const sel = win.getSelection && win.getSelection();
      if (sel && doc.createRange) {
        const range = doc.createRange();
        range.selectNodeContents(el);
        sel.removeAllRanges();
        sel.addRange(range);
      }
      if (typeof doc.execCommand === 'function') {
        const ok = strVal === ''
          ? doc.execCommand('delete', false, null)
          : doc.execCommand('insertText', false, strVal);
        if (ok) return;
      }
    } catch (_) {}
    try {
      el.dispatchEvent(new InputEvent('beforeinput', { bubbles: true, cancelable: true, inputType: 'insertText', data: strVal }));
    } catch (_) {}
    el.textContent = strVal;
    try {
      el.dispatchEvent(new InputEvent('input', { bubbles: true, inputType: 'insertText', data: strVal }));
    } catch (_) {
      el.dispatchEvent(new Event('input', { bubbles: true }));
    }
  }

  function rectInfoFor(el) {
    if (!el || !el.getBoundingClientRect) return { rect: null, point: null };
    const r = el.getBoundingClientRect();
    const off = elOffsets.get(el) || [0, 0];
    const x = Math.round(r.left + off[0]);
    const y = Math.round(r.top + off[1]);
    const w = Math.max(1, Math.round(r.width));
    const h = Math.max(1, Math.round(r.height));
    return {
      rect: [x, y, w, h],
      point: [Math.round(x + w * 0.5), Math.round(y + h * 0.5)]
    };
  }

  function staleRefErrorResponse(staleRef) {
    const fresh = snapshot(90);
    fresh.ok = false;
    fresh.status = 'stale_ref';
    fresh.stale_ref = staleRef;
    fresh.error = 'Element ' + staleRef + ' changed or disappeared after a page update — inspect the fresh @e1 snapshot below.';
    return fresh;
  }

  function act(cmd) {
    const action = String((cmd && cmd.action) || 'snapshot');
    const wantSnap = !(cmd && cmd._no_auto_snapshot);
    if (action === 'snapshot') return snapshot(cmd.limit, { offset: cmd.offset, viewport_only: cmd.viewport_only });
    if (action === 'read') return readMarkdown(cmd.max_chars);
    if (action === 'console') return { ok: true, url: String(location.href || ''), console_errors: consoleErrors.slice() };
    if (action === 'network') return { ok: true, url: String(location.href || ''), network_failures: networkFailures.slice() };

    const gate = detectGate();
    if (gate) {
      return {
        ok: false,
        status: 'yield_to_human',
        gate: gate,
        error: 'Anti-bot / CAPTCHA challenge detected on page. Yielding to user to complete directly in SpareMonitor.'
      };
    }

    if (action === 'scroll') {
      let scrolledInfo = { rect: null, point: [Math.round(window.innerWidth * 0.5), Math.round(window.innerHeight * 0.5)] };
      if (cmd.to === 'top') window.scrollTo({ top: 0, behavior: 'instant' });
      else if (cmd.to === 'bottom') window.scrollTo({ top: document.documentElement.scrollHeight, behavior: 'instant' });
      else if (cmd.ref || cmd.selector) {
        const t = resolveTarget(cmd);
        if (t && t.__staleRef) return staleRefErrorResponse(t.__staleRef);
        if (!t) return { ok: false, error: 'Scroll target not found' };
        t.scrollIntoView({ block: 'center', behavior: 'instant' });
        scrolledInfo = rectInfoFor(t);
      } else {
        window.scrollBy({ left: Number(cmd.dx) || 0, top: Number(cmd.dy) || 480, behavior: 'instant' });
      }
      const baseScroll = wantSnap ? snapshot(80) : { ok: true, url: String(location.href || ''), layer_sig: computeLayerSig() };
      baseScroll.action = 'scroll';
      baseScroll.rect = scrolledInfo.rect;
      baseScroll.point = scrolledInfo.point;
      return baseScroll;
    }

    if (action === 'press') {
      const rawKey = String(cmd.key || 'Enter');
      const isShiftTab = rawKey === 'Shift+Tab' || (rawKey === 'Tab' && Boolean(cmd.shift));
      const key = isShiftTab ? 'Tab' : (rawKey === 'Space' ? ' ' : rawKey);
      const codeMap = { Enter: 'Enter', Escape: 'Escape', Tab: 'Tab', Backspace: 'Backspace', ' ': 'Space', ArrowDown: 'ArrowDown', ArrowUp: 'ArrowUp' };
      const keyCodeMap = { Enter: 13, Escape: 27, Tab: 9, Backspace: 8, ' ': 32, ArrowDown: 40, ArrowUp: 38 };
      let active = document.activeElement || document.body;
      if (active && active.tagName && active.tagName.toLowerCase() === 'iframe') {
        try { if (active.contentDocument && active.contentDocument.activeElement) active = active.contentDocument.activeElement; } catch (_) {}
      }
      let pInfo = active && active !== document.body ? rectInfoFor(active) : { rect: null, point: [Math.round(window.innerWidth * 0.5), Math.round(window.innerHeight * 0.5)] };
      const kbInit = { key: key, code: codeMap[key] || key, keyCode: keyCodeMap[key] || 0, which: keyCodeMap[key] || 0, shiftKey: isShiftTab, bubbles: true, cancelable: true };
      const notCancelled = active.dispatchEvent(new KeyboardEvent('keydown', kbInit));
      if (key === 'Escape') {
        document.dispatchEvent(new KeyboardEvent('keydown', kbInit));
      }
      if (notCancelled) {
        if (key === 'Tab') {
          const tabbables = queryAllDeep('a[href], button:not([disabled]), input:not([disabled]):not([type="hidden"]), textarea:not([disabled]), select:not([disabled]), [tabindex]:not([tabindex="-1"]), [contenteditable="true"]')
            .filter(isVisible);
          if (tabbables.length > 0) {
            const curIdx = tabbables.indexOf(active);
            const nextIdx = curIdx < 0 ? 0 : (curIdx + (isShiftTab ? -1 : 1) + tabbables.length) % tabbables.length;
            try { tabbables[nextIdx].focus(); } catch (_) {}
            active = tabbables[nextIdx];
            pInfo = rectInfoFor(active);
          }
        } else if (key === 'Backspace' && active && !isSensitivePaymentElement(active)) {
          const aTag = (active.tagName || '').toLowerCase();
          if (aTag === 'input' || aTag === 'textarea') {
            const curV = String(active.value || '');
            const s0 = typeof active.selectionStart === 'number' ? active.selectionStart : curV.length;
            const s1 = typeof active.selectionEnd === 'number' ? active.selectionEnd : curV.length;
            const nextV = s0 !== s1 ? (curV.slice(0, s0) + curV.slice(s1)) : curV.slice(0, Math.max(0, s0 - 1));
            setNativeValue(active, nextV);
          } else if (active.isContentEditable) {
            try { (active.ownerDocument || document).execCommand('delete', false, null); } catch (_) {}
          }
        } else if (key === ' ' && active) {
          const aTag = (active.tagName || '').toLowerCase();
          const aRole = (active.getAttribute && active.getAttribute('role')) || '';
          const aType = (active.getAttribute && (active.getAttribute('type') || '').toLowerCase()) || '';
          if (aTag === 'button' || (aTag === 'input' && (aType === 'checkbox' || aType === 'radio' || aType === 'button' || aType === 'submit')) || aRole === 'checkbox' || aRole === 'switch' || aRole === 'button') {
            active.click();
          }
        } else if (key === 'Enter' && active && active.form) {
          if (active.form.requestSubmit) active.form.requestSubmit();
          else active.form.submit();
        }
      }
      active.dispatchEvent(new KeyboardEvent('keyup', kbInit));
      if (key === 'Escape') {
        document.dispatchEvent(new KeyboardEvent('keyup', kbInit));
      }
      const basePress = wantSnap ? snapshot(80) : { ok: true, url: String(location.href || ''), layer_sig: computeLayerSig() };
      basePress.action = 'press';
      basePress.key = rawKey;
      basePress.rect = pInfo.rect;
      basePress.point = pInfo.point;
      return basePress;
    }

    if (action === 'eval') {
      if (!isLocalOrigin && !(cmd && cmd._allow_external_eval === true)) {
        return {
          ok: false,
          status: 'eval_blocked',
          error: 'JavaScript eval is disabled on external websites.'
        };
      }
      try {
        const fn = new Function('return (' + String(cmd.expression || 'null') + ')');
        const res = fn();
        return { ok: true, result: res === undefined ? null : JSON.parse(JSON.stringify(res)) };
      } catch (err) {
        return { ok: false, error: safeStr(err, 280) };
      }
    }

    if (action === 'upload') {
      let el = resolveTarget(cmd);
      if (el && el.__staleRef) return staleRefErrorResponse(el.__staleRef);
      if (!el) {
        const fileInputs = queryAllDeep('input[type="file"]:not([disabled]), input[type="file"]');
        el = fileInputs.length > 0 ? fileInputs[0] : null;
      }
      if (!el) {
        return { ok: false, error: 'File upload input not found on page (' + (cmd.ref || cmd.selector || cmd.text || 'input[type="file"]') + ')' };
      }
      if (isSensitivePaymentElement(el)) {
        return {
          ok: false,
          status: 'yield_to_human',
          gate: 'payment_field',
          error: 'Sensitive payment, password, or 2FA input detected. Yielding to user to complete directly in SpareMonitor.'
        };
      }
      try { el.scrollIntoView({ block: 'nearest', inline: 'nearest' }); } catch (_) {}
      const upInfo = rectInfoFor(el);
      try { el.focus({ preventScroll: true }); } catch (_) {}
      el.click();
      return {
        ok: true,
        action: 'upload',
        target: labelFor(el) || el.getAttribute('name') || el.getAttribute('id') || 'input[type="file"]',
        rect: upInfo.rect,
        point: upInfo.point,
        layer_sig: computeLayerSig(),
        url: String(location.href || '')
      };
    }

    if (action === 'click' || action === 'dblclick' || action === 'hover' || action === 'fill' || action === 'select') {
      const el = resolveTarget(cmd);
      if (el && el.__staleRef) return staleRefErrorResponse(el.__staleRef);
      if (!el) {
        return { ok: false, error: 'Target element not found (' + (cmd.ref || cmd.selector || cmd.text || '') + ')' };
      }
      if (action !== 'hover' && isSensitivePaymentElement(el)) {
        return {
          ok: false,
          status: 'yield_to_human',
          gate: 'payment_field',
          error: 'Sensitive payment, password, or 2FA input detected. Yielding to user to complete directly in SpareMonitor.'
        };
      }
      el.scrollIntoView({ block: 'nearest', inline: 'nearest' });
      const info = rectInfoFor(el);
      const cx = info.point ? info.point[0] : 0;
      const cy = info.point ? info.point[1] : 0;
      const tgtLabel = labelFor(el) || cmd.ref || cmd.selector;
      const win = (el.ownerDocument && el.ownerDocument.defaultView) || window;
      const evOpts = { bubbles: true, cancelable: true, view: win, clientX: cx, clientY: cy, button: 0, buttons: 1 };

      if (action === 'hover') {
        const hoverOpts = { ...evOpts, buttons: 0 };
        if (typeof win.PointerEvent === 'function') {
          el.dispatchEvent(new win.PointerEvent('pointerenter', { ...hoverOpts, bubbles: false }));
          el.dispatchEvent(new win.PointerEvent('pointerover', hoverOpts));
          el.dispatchEvent(new win.PointerEvent('pointermove', hoverOpts));
        }
        el.dispatchEvent(new win.MouseEvent('mouseenter', { ...hoverOpts, bubbles: false }));
        el.dispatchEvent(new win.MouseEvent('mouseover', hoverOpts));
        el.dispatchEvent(new win.MouseEvent('mousemove', hoverOpts));
        const out = wantSnap ? snapshot(85) : { ok: true, url: String(location.href || ''), layer_sig: computeLayerSig() };
        out.ok = true;
        out.action = 'hover';
        out.target = tgtLabel;
        out.rect = info.rect;
        out.point = info.point;
        return out;
      }

      if (action === 'click' || action === 'dblclick') {
        const isDouble = action === 'dblclick' || Boolean(cmd.double);
        try { el.focus({ preventScroll: true }); } catch (_) {}
        if (typeof win.PointerEvent === 'function') {
          el.dispatchEvent(new win.PointerEvent('pointerover', evOpts));
          el.dispatchEvent(new win.PointerEvent('pointerdown', evOpts));
        }
        el.dispatchEvent(new win.MouseEvent('mouseover', evOpts));
        el.dispatchEvent(new win.MouseEvent('mousedown', evOpts));
        if (typeof win.PointerEvent === 'function') {
          el.dispatchEvent(new win.PointerEvent('pointerup', { ...evOpts, buttons: 0 }));
        }
        el.dispatchEvent(new win.MouseEvent('mouseup', { ...evOpts, buttons: 0 }));
        el.click();
        if (isDouble) {
          if (typeof win.PointerEvent === 'function') {
            el.dispatchEvent(new win.PointerEvent('pointerdown', { ...evOpts, detail: 2 }));
            el.dispatchEvent(new win.PointerEvent('pointerup', { ...evOpts, buttons: 0, detail: 2 }));
          }
          el.dispatchEvent(new win.MouseEvent('mousedown', { ...evOpts, detail: 2 }));
          el.dispatchEvent(new win.MouseEvent('mouseup', { ...evOpts, buttons: 0, detail: 2 }));
          el.click();
          el.dispatchEvent(new win.MouseEvent('dblclick', { ...evOpts, buttons: 0, detail: 2 }));
        }
        const out = wantSnap ? snapshot(85) : { ok: true, url: String(location.href || ''), layer_sig: computeLayerSig() };
        out.ok = true;
        out.action = isDouble ? 'dblclick' : 'click';
        out.target = tgtLabel;
        out.rect = info.rect;
        out.point = info.point;
        return out;
      }
      if (action === 'fill') {
        try { el.focus({ preventScroll: true }); } catch (_) {}
        if (el.isContentEditable) {
          fillContentEditable(el, cmd.value);
        } else {
          setNativeValue(el, String(cmd.value ?? ''));
        }
        if (cmd.submit) {
          el.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true }));
          if (el.form) {
            if (el.form.requestSubmit) el.form.requestSubmit();
            else el.form.submit();
          }
        }
        const out = (wantSnap && cmd.submit) ? snapshot(85) : { ok: true, url: String(location.href || ''), layer_sig: computeLayerSig() };
        out.ok = true;
        out.action = 'fill';
        out.target = tgtLabel;
        out.submitted = Boolean(cmd.submit);
        out.rect = info.rect;
        out.point = info.point;
        return out;
      }
      if (action === 'select') {
        const want = String(cmd.value ?? '').trim();
        const wantLow = want.toLowerCase();
        let matchedOpt = null;
        if (el.options && el.options.length > 0) {
          const optsArr = Array.from(el.options);
          matchedOpt =
            optsArr.find(function(o) { return o.value === want; }) ||
            optsArr.find(function(o) { return String(o.value || '').toLowerCase() === wantLow; }) ||
            optsArr.find(function(o) { return cleanText(o.text || o.label || '', 120).toLowerCase() === wantLow; }) ||
            optsArr.find(function(o) { return wantLow && cleanText(o.text || o.label || '', 120).toLowerCase().includes(wantLow); });
        }
        if (matchedOpt) {
          el.value = matchedOpt.value;
        } else {
          el.value = want;
        }
        el.dispatchEvent(new Event('input', { bubbles: true }));
        el.dispatchEvent(new Event('change', { bubbles: true }));
        const out = wantSnap ? snapshot(85) : { ok: true, url: String(location.href || ''), layer_sig: computeLayerSig() };
        out.ok = true;
        out.action = 'select';
        out.target = tgtLabel;
        out.value = el.value;
        out.selected_label = matchedOpt ? cleanText(matchedOpt.text || matchedOpt.label || '', 120) : '';
        out.rect = info.rect;
        out.point = info.point;
        return out;
      }
    }

    return { ok: false, error: 'Unsupported browser action: ' + action };
  }

  window.__mbAgent = { _v: 7, snapshot: snapshot, read: readMarkdown, act: act };
})();
""".strip()


class _SimpleHTMLToMarkdown(html.parser.HTMLParser):
    """Lightweight stdlib HTML -> clean Markdown fallback when a tab has not pushed DOM state yet."""

    SKIP_TAGS = {"script", "style", "noscript", "svg", "nav", "footer", "head"}

    def __init__(self) -> None:
        super().__init__()
        self._skip_depth = 0
        self._in_title = False
        self.title = ""
        self._buf: list[str] = []
        self._cur: list[str] = []

    def _flush(self, prefix: str = "") -> None:
        txt = re.sub(r"\s+", " ", "".join(self._cur)).strip()
        self._cur.clear()
        if txt:
            self._buf.append(f"{prefix}{txt}")

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in self.SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        if t == "title":
            self._in_title = True
        elif t in ("h1", "h2", "h3", "p", "li", "blockquote", "pre"):
            self._flush()

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self.SKIP_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if self._skip_depth:
            return
        if t == "title":
            self._in_title = False
        elif t == "h1":
            self._flush("\n## ")
        elif t == "h2":
            self._flush("\n## ")
        elif t == "h3":
            self._flush("\n### ")
        elif t == "li":
            self._flush("- ")
        elif t == "blockquote":
            self._flush("> ")
        elif t in ("p", "pre", "div", "section", "article"):
            self._flush()

    def handle_data(self, data: str) -> None:
        if self._skip_depth:
            return
        if self._in_title:
            self.title += data
        else:
            self._cur.append(data)

    def to_markdown(self, max_chars: int = 12000) -> tuple[str, str]:
        self._flush()
        clean_title = re.sub(r"\s+", " ", self.title).strip()
        lines: list[str] = []
        if clean_title:
            lines.append(f"# {clean_title}\n")
        seen: set[str] = set()
        for line in self._buf:
            s = line.strip()
            if s and s not in seen:
                seen.add(s)
                lines.append(line)
        return clean_title, "\n".join(lines).strip()[:max_chars]


def normalize_browser_url(raw: str, *, server_port: int = 8844) -> str:
    """Turn user/agent input ('localhost:3000', ':8798', 'github.com', 'search query') into a valid HTTP(S) URL.

    Never resolves `file://` URIs or arbitrary local filesystem paths (allowed workspace HTML
    files must be mapped to `/preview-file/<repo>/<rel>` by server.py).
    """
    s = (raw or "").strip()
    if not s:
        return ""
    if s.lower().startswith("file://"):
        return ""
    if re.match(r"^https?://", s, re.IGNORECASE) or s.startswith("about:"):
        return s
    if s.startswith(("/preview-file/", "/_preview/")):
        return f"http://127.0.0.1:{server_port}{s}"
    if re.match(r"^:\d{2,5}(/.*)?$", s):
        return f"http://127.0.0.1{s}"
    if re.match(r"^(?:localhost|127\.0\.0\.1)(:\d{2,5})?(/.*)?$", s, re.IGNORECASE):
        return f"http://{s}"
    if re.match(r"^\d{4,5}(/.*)?$", s):
        return f"http://127.0.0.1:{s}"
    clean_file_part = s.split("#", 1)[0].split("?", 1)[0]
    # Never resolve arbitrary local filesystem paths (e.g. /etc/passwd or ~/.ssh/id_rsa)
    if s.startswith(("/", "~", "./", "../")):
        return ""
    # Domain-like token without spaces (host segment before first '/' must contain a TLD dot and not be a bare .html file)
    first_seg = clean_file_part.split("/", 1)[0]
    if (
        " " not in s
        and not s.startswith(("/", "."))
        and "." in first_seg
        and not first_seg.lower().endswith((".html", ".htm", ".md"))
    ):
        return f"https://{s}"
    from urllib.parse import quote_plus

    return f"https://www.google.com/search?q={quote_plus(s)}"


def _allow_external_eval() -> bool:
    """Return True when JS eval is explicitly opted in on external origins (SPAREMONITOR_ALLOW_EXTERNAL_EVAL=1)."""
    raw = str(os.environ.get("SPAREMONITOR_ALLOW_EXTERNAL_EVAL", "0")).strip().lower()
    return raw in ("1", "true", "yes", "on")


def is_local_dev_url(url: str) -> bool:
    """Return True when `url` targets a loopback dev server or SpareMonitor local file preview."""
    raw = (url or "").strip()
    if not raw:
        return False
    lower = raw.lower()
    if lower.startswith("file://"):
        return False
    if lower.startswith(("/preview-file/", "/_preview/")):
        return True
    if re.match(r"^:\d{2,5}(/.*)?$", raw) or re.match(r"^\d{4,5}(/.*)?$", raw):
        return True
    try:
        candidate = raw if "://" in raw else f"http://{raw}"
        p = urlparse(candidate)
        if p.scheme not in ("http", "https"):
            return False
        host = (p.hostname or "").lower()
        if host in ("127.0.0.1", "localhost", "::1"):
            return True
        if host.endswith(".localhost"):
            return True
    except Exception:
        return False
    return False


def domain_label_for_url(url: str) -> str:
    if not url or url.startswith("about:"):
        return "New Tab"
    try:
        p = urlparse(url)
        host = (p.hostname or "").lower()
        if host.startswith("www."):
            host = host[4:]
        if host in ("127.0.0.1", "localhost") and p.port:
            return f":{p.port}"
        return host or url[:28]
    except Exception:
        return url[:28]


class BrowserBridge:
    """Thread-safe coordinator for SpareMonitor's Unified Browser & Agent RPC queue.

    Uses one shared browser state (`web` / `browser` / `dev` aliases all point to it):
    localhost origins are always Agent R/W, and external web origins default to Co-Pilot
    ON (with optional Read-Only toggle in-pane).
    """

    def __init__(self, default_mode: str = "copilot", *, confirm_destructive: bool | None = None) -> None:
        self._lock = threading.Lock()
        self._act_lock = threading.RLock()
        self._act_owner_tid: int | None = None
        self._pending: dict[str, tuple[threading.Event, dict[str, Any]]] = {}
        self._agent_opened_tab_ids: set[str] = set()
        self._human_yield: dict[str, Any] | None = None
        self._human_yield_ev = threading.Event()
        self._human_yield_resolution: dict[str, Any] = {}
        self._approved_destructive: dict[str, float] = {}
        self._last_live_client_at: float = 0.0
        init_mode = str(default_mode or "copilot").strip().lower()
        if init_mode not in WEB_MODES:
            init_mode = "copilot"
        self._confirm_destructive: bool = (init_mode != "auto") if confirm_destructive is None else bool(confirm_destructive)
        self._state: dict[str, Any] = {
            "channel": "web",
            "mode": init_mode,  # external web mode: 'readonly' | 'copilot' (default) | 'auto' (localhost is always autonomous R/W)
            "confirm_destructive": self._confirm_destructive,
            "open": False,
            "engine": "web-fallback",  # upgraded to 'macos-wkwebview' when native bridge connects
            "viewport": "desktop",
            "url": "",
            "title": "Browser",
            "selection": "",
            "markdown": "",
            "headings": [],
            "elements": [],
            "snap_id": "",
            "layer_sig": "",
            "console_errors": [],
            "network_failures": [],
            "tabs": [],
            "active_tab_id": "",
            "profiles": [],
            "active_profile_id": "default",
            "supports_isolated_profiles": True,
            "updated_at": 0.0,
        }

    def _snapshot_for_channel(self, ch: str) -> dict[str, Any]:
        st = dict(self._state)
        st["channel"] = "dev" if ch == "dev" else "web"
        st["is_local"] = is_local_dev_url(str(st.get("url") or ""))
        if ch == "dev":
            st["mode"] = "autonomous"
            st["effective_mode"] = "autonomous"
        else:
            st["effective_mode"] = "autonomous" if st["is_local"] else st.get("mode", "copilot")
        st["confirm_destructive"] = bool(self._confirm_destructive)
        st["human_yield"] = dict(self._human_yield) if isinstance(self._human_yield, dict) else None
        return st

    def get_status(self, channel: str | None = None) -> dict[str, Any]:
        with self._lock:
            if channel in VALID_CHANNELS:
                norm = "dev" if channel == "dev" else "web"
                return {"ok": True, "channel": norm, "state": self._snapshot_for_channel(norm)}
            web_snap = self._snapshot_for_channel("web")
            dev_snap = self._snapshot_for_channel("dev")
            return {
                "ok": True,
                "unified": True,
                "browser": web_snap,
                "dev": dev_snap,
                "web": web_snap,
            }

    def set_web_mode(self, mode: str | None = None, *, confirm_destructive: bool | None = None) -> dict[str, Any]:
        with self._lock:
            has_mode = mode is not None and bool(str(mode).strip())
            if has_mode:
                norm = str(mode).strip().lower()
                if norm not in WEB_MODES:
                    raise ValueError(f"mode must be one of {WEB_MODES}")
                self._state["mode"] = norm
                if confirm_destructive is None:
                    self._confirm_destructive = norm != "auto"
                    self._state["confirm_destructive"] = self._confirm_destructive
            if confirm_destructive is not None:
                self._confirm_destructive = bool(confirm_destructive)
                self._state["confirm_destructive"] = self._confirm_destructive
                if not has_mode:
                    if not self._confirm_destructive and self._state.get("mode") == "copilot":
                        self._state["mode"] = "auto"
                    elif self._confirm_destructive and self._state.get("mode") == "auto":
                        self._state["mode"] = "copilot"
            self._state["updated_at"] = time.time()
            return self._snapshot_for_channel("web")

    def update_channel_state(self, channel: str, patch: dict[str, Any]) -> dict[str, Any]:
        ch = str(channel or "web").strip().lower()
        if ch not in VALID_CHANNELS:
            raise ValueError(f"channel must be one of {VALID_CHANNELS}")
        with self._lock:
            st = self._state
            for key in (
                "open",
                "engine",
                "viewport",
                "url",
                "title",
                "selection",
                "markdown",
                "headings",
                "elements",
                "snap_id",
                "layer_sig",
                "console_errors",
                "network_failures",
                "tabs",
                "active_tab_id",
                "profiles",
                "active_profile_id",
                "supports_isolated_profiles",
            ):
                if key in patch and patch[key] is not None:
                    st[key] = patch[key]
            if "mode" in patch and patch["mode"] in WEB_MODES:
                st["mode"] = patch["mode"]
            if patch.get("engine") == "macos-wkwebview" or patch.get("open"):
                self._last_live_client_at = time.time()
            st["updated_at"] = time.time()
            return self._snapshot_for_channel(ch)

    def get_human_yield(self) -> dict[str, Any] | None:
        with self._lock:
            return dict(self._human_yield) if isinstance(self._human_yield, dict) else None

    def resolve_human_yield(
        self,
        yield_id: str | None = None,
        *,
        action: str = "complete",
        resolution: str = "",
        broadcast_fn: Callable[[str, Any], None] | None = None,
    ) -> dict[str, Any]:
        norm_act = "cancel" if str(action or "").strip().lower() in ("cancel", "stop", "abort", "dismiss") else "complete"
        norm_res = str(resolution or ("user_cancelled" if norm_act == "cancel" else "user_confirmed")).strip()
        with self._lock:
            cur = self._human_yield
            if not cur:
                return {"ok": True, "active": False, "already_resolved": True}
            req_yid = str(yield_id or "").strip()
            cur_yid = str(cur.get("yield_id") or "")
            if req_yid and cur_yid and req_yid != cur_yid:
                return {"ok": False, "error": "Stale yield_id", "active_yield_id": cur_yid}
            self._human_yield_resolution = {
                "yield_id": cur_yid,
                "action": norm_act,
                "resolution": norm_res,
                "resolved_at": time.time(),
            }
            self._human_yield = None
            self._human_yield_ev.set()
        if broadcast_fn is not None:
            try:
                broadcast_fn(
                    "browser_human_yield",
                    {
                        "active": False,
                        "yield_id": cur_yid,
                        "action": norm_act,
                        "resolution": norm_res,
                    },
                )
            except Exception:
                pass
        return {"ok": True, "active": False, "yield_id": cur_yid, "action": norm_act, "resolution": norm_res}

    def check_permission(self, channel: str, action: str, payload: dict[str, Any] | None = None) -> tuple[bool, dict[str, Any] | None]:
        ch = str(channel or "web").strip().lower()
        act = str(action or "snapshot").strip().lower()
        if ch not in VALID_CHANNELS:
            return False, {"ok": False, "error": f"Unknown browser channel: {ch} (expected 'web', 'dev', or 'browser')"}
        if act == "await_human":
            return True, None

        # Guardrail 1: never automate CAPTCHA / anti-bot challenges or raw payment card inputs
        blob = " ".join(
            str((payload or {}).get(k) or "")
            for k in ("ref", "selector", "text", "expression", "url")
        )
        if CHALLENGE_PATTERNS.search(blob):
            return False, {
                "ok": False,
                "status": "yield_to_human",
                "gate": "captcha_or_challenge",
                "error": "Automated interaction with CAPTCHA / human-verification challenges is blocked. Complete it directly in SpareMonitor.",
            }
        if act in ("fill", "click", "eval") and PAYMENT_FIELD_PATTERNS.search(blob):
            return False, {
                "ok": False,
                "status": "yield_to_human",
                "gate": "payment_field",
                "error": "Automated entry on payment, password, or 2FA fields is blocked. Complete it directly in SpareMonitor.",
            }

        # Guardrail 1b: block arbitrary JS eval on external origins by default unless explicitly opted in via SPAREMONITOR_ALLOW_EXTERNAL_EVAL=1
        if act == "eval" and not bool((payload or {}).get("user_initiated")):
            with self._lock:
                cur_url = str(self._state.get("url") or "")
            raw_eval_target = str((payload or {}).get("url") or "").strip()
            eval_url = normalize_browser_url(raw_eval_target) if raw_eval_target else cur_url
            allow_ext_eval = _allow_external_eval()
            if not is_local_dev_url(eval_url) and not allow_ext_eval:
                return False, {
                    "ok": False,
                    "status": "eval_blocked",
                    "channel": "web",
                    "url": eval_url,
                    "error": (
                        "JavaScript eval is disabled on external websites by default. "
                        "Use localhost/local previews or set SPAREMONITOR_ALLOW_EXTERNAL_EVAL=1 to allow."
                    ),
                }

        # Guardrail 1c: validate upload file paths before dispatching to native WKWebView
        if act == "upload":
            resolved_paths, err = validate_upload_paths(payload)
            if err:
                return False, {
                    "ok": False,
                    "status": "upload_blocked",
                    "channel": "web",
                    "error": err,
                }
            if isinstance(payload, dict):
                payload["paths"] = resolved_paths
                payload["path"] = resolved_paths[0]

        # Guardrail 2: Automatic Per-Origin Safety Boundary
        # - Localhost / 127.0.0.1 / /preview-file/ origins are automatically Agent R/W
        # - External websites default to Read-Only unless Co-Pilot is explicitly enabled
        is_mutating = act in MUTATING_WEB_ACTIONS and act not in READ_ONLY_SAFE_ACTIONS
        if is_mutating and not bool((payload or {}).get("user_initiated")):
            with self._lock:
                mode = self._state["mode"]
                active_url = str(self._state.get("url") or "")
                active_tab_id = str(self._state.get("active_tab_id") or "")
                tabs = list(self._state.get("tabs") or [])
                agent_tabs = set(self._agent_opened_tab_ids)

            if act == "close_tab":
                target_tid = str((payload or {}).get("tab_id") or active_tab_id).strip()
                if target_tid and target_tid in agent_tabs:
                    return True, None
                tab_match = next((t for t in tabs if isinstance(t, dict) and str(t.get("id") or "") == target_tid), None)
                if tab_match and is_local_dev_url(str(tab_match.get("url") or "")):
                    return True, None

            raw_target = str((payload or {}).get("url") or "").strip()
            target_url = normalize_browser_url(raw_target) if raw_target else active_url

            if is_local_dev_url(target_url):
                return True, None
            # Preserve legacy `dev` channel autonomy when no external URL is targeted
            if ch == "dev" and not raw_target and (not active_url or is_local_dev_url(active_url)):
                return True, None
            if mode == "readonly":
                return False, {
                    "ok": False,
                    "status": "readonly_blocked",
                    "channel": "web",
                    "mode": "readonly",
                    "url": target_url,
                    "error": (
                        "Browser is in Read-Only mode for external websites. "
                        "Agents can read/snapshot/open/switch tabs or act freely on localhost tabs; "
                        "flip the `Co-Pilot` / `Auto` pill in SpareMonitor's Browser bar to allow agent clicks here."
                    ),
                }
        return True, None

    def complete_command(self, cmd_id: str, result: dict[str, Any]) -> bool:
        cid = str(cmd_id or "").strip()
        if not cid:
            return False
        with self._lock:
            entry = self._pending.get(cid)
            if not entry:
                return False
            ev, box = entry
            box.update(result if isinstance(result, dict) else {"ok": True, "result": result})
            patch: dict[str, Any] = {}
            for k in (
                "url",
                "title",
                "selection",
                "markdown",
                "headings",
                "elements",
                "snap_id",
                "layer_sig",
                "console_errors",
                "network_failures",
                "tabs",
                "active_tab_id",
                "profiles",
                "active_profile_id",
                "supports_isolated_profiles",
                "engine",
            ):
                if k in box and box[k] is not None:
                    patch[k] = box[k]
            if patch:
                self._state.update(patch)
                self._state["updated_at"] = time.time()
            self._last_live_client_at = time.time()
            ev.set()
            return True

    @staticmethod
    def _default_human_reason(gate: str) -> str:
        g = str(gate or "custom").strip().lower()
        if g == "captcha_or_challenge":
            return "Complete the verification check below — agent resumes automatically once cleared."
        if g == "payment_field":
            return "Enter password, 2FA, or payment details below, then click Resume Agent."
        if g == "login_or_2fa":
            return "Sign in or approve 2FA below, then click Resume Agent."
        if g == "confirm_destructive":
            return "Review this high-impact action below, then click Approve Action to proceed."
        return "Complete this step in SpareMonitor, then click Resume Agent."

    @staticmethod
    def _looks_like_auth_url(raw_url: str) -> bool:
        try:
            p = (urlparse(str(raw_url or "")).path or "").lower()
        except Exception:
            p = str(raw_url or "").lower()
        return bool(re.search(r"(?:^|/)(?:login|signin|sign-in|auth|oauth|2fa|mfa|otp|verify|challenge|sso)(?:/|$|\?)", p))

    def await_human_handoff(
        self,
        channel: str,
        broadcast_fn: Callable[[str, Any], None],
        *,
        gate: str = "custom",
        reason: str = "",
        url: str = "",
        tab_id: str = "",
        timeout: float = 90.0,
        poll_interval: float = 1.1,
    ) -> dict[str, Any]:
        ch = "dev" if str(channel or "web").strip().lower() == "dev" else "web"
        norm_gate = str(gate or "custom").strip().lower()
        if norm_gate not in ("captcha_or_challenge", "payment_field", "login_or_2fa", "confirm_destructive", "custom"):
            norm_gate = "custom"
        wait_s = max(1.0, min(300.0, float(timeout or 90.0)))
        step_s = max(0.08, min(2.5, float(poll_interval or 1.1)))

        with self._lock:
            cur_url = str(url or self._state.get("url") or "").strip()
            cur_tab_id = str(tab_id or self._state.get("active_tab_id") or "").strip()
            cur_title = str(self._state.get("title") or "").strip()
            self._state["open"] = True

        domain = domain_label_for_url(cur_url) if cur_url else "current page"
        msg_reason = str(reason or "").strip() or self._default_human_reason(norm_gate)
        yid = f"hy-{uuid.uuid4().hex[:10]}"
        started_wall = time.time()
        yield_meta: dict[str, Any] = {
            "active": True,
            "yield_id": yid,
            "channel": ch,
            "gate": norm_gate,
            "reason": msg_reason,
            "url": cur_url,
            "domain": domain,
            "title": cur_title,
            "tab_id": cur_tab_id,
            "timeout_s": round(wait_s, 1),
            "started_at": started_wall,
        }
        with self._lock:
            self._human_yield = dict(yield_meta)
            self._human_yield_resolution = {}
            self._human_yield_ev.clear()

        try:
            broadcast_fn("browser_human_yield", dict(yield_meta))
        except Exception:
            pass

        initial_url = cur_url
        initial_was_auth = self._looks_like_auth_url(initial_url)
        deadline = time.monotonic() + wait_s

        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                break
            signaled = self._human_yield_ev.wait(timeout=min(step_s, rem))
            if signaled:
                with self._lock:
                    res_meta = dict(self._human_yield_resolution)
                if res_meta.get("action") == "cancel":
                    return {
                        "ok": False,
                        "status": "human_cancelled",
                        "channel": ch,
                        "gate": norm_gate,
                        "yield_id": yid,
                        "url": cur_url,
                        "error": "User stopped browser handoff in SpareMonitor.",
                    }
                snap = self.execute_command(
                    ch,
                    "snapshot",
                    {"limit": 90, "_skip_human_hold": True},
                    broadcast_fn,
                    timeout=min(2.5, max(0.3, deadline - time.monotonic() + 1.0)),
                )
                return {
                    **snap,
                    "ok": True,
                    "status": "human_completed",
                    "human_cleared": True,
                    "resolution": str(res_meta.get("resolution") or "user_confirmed"),
                    "previous_gate": norm_gate,
                    "yield_id": yid,
                }

            # Read-only poll of live tab state (zero scripted clicks; strictly observes human completion)
            rem_after = deadline - time.monotonic()
            if rem_after <= 0.05:
                break
            snap = self.execute_command(
                ch,
                "snapshot",
                {"limit": 75, "_skip_human_hold": True},
                broadcast_fn,
                timeout=min(1.8, max(0.15, rem_after)),
            )
            if not snap.get("live_client"):
                continue
            live_url = str(snap.get("url") or "").strip()
            if live_url:
                cur_url = live_url
                with self._lock:
                    if self._human_yield and self._human_yield.get("yield_id") == yid:
                        self._human_yield["url"] = cur_url
                        self._human_yield["domain"] = domain_label_for_url(cur_url)
                        self._human_yield["title"] = str(snap.get("title") or "")

            live_gate = str(snap.get("gate") or "").strip()
            if norm_gate == "captcha_or_challenge":
                if not live_gate and cur_url and cur_url != "about:blank":
                    time.sleep(min(0.22, max(0.0, deadline - time.monotonic())))
                    snap2 = self.execute_command(
                        ch,
                        "snapshot",
                        {"limit": 90, "_skip_human_hold": True},
                        broadcast_fn,
                        timeout=min(2.0, max(0.2, deadline - time.monotonic() + 0.6)),
                    )
                    if not str(snap2.get("gate") or "").strip():
                        self.resolve_human_yield(yid, action="complete", resolution="gate_cleared", broadcast_fn=broadcast_fn)
                        return {
                            **snap2,
                            "ok": True,
                            "status": "human_completed",
                            "human_cleared": True,
                            "resolution": "gate_cleared",
                            "previous_gate": norm_gate,
                            "yield_id": yid,
                        }
            elif norm_gate == "login_or_2fa" and initial_was_auth:
                has_sensitive = any(
                    isinstance(el, dict) and bool(el.get("sensitive_payment"))
                    for el in (snap.get("elements") or [])
                )
                if (
                    cur_url
                    and cur_url != initial_url
                    and not self._looks_like_auth_url(cur_url)
                    and not live_gate
                    and not has_sensitive
                ):
                    self.resolve_human_yield(yid, action="complete", resolution="auth_navigated", broadcast_fn=broadcast_fn)
                    return {
                        **snap,
                        "ok": True,
                        "status": "human_completed",
                        "human_cleared": True,
                        "resolution": "auth_navigated",
                        "previous_gate": norm_gate,
                        "yield_id": yid,
                    }

        # Timed out waiting for human
        with self._lock:
            if self._human_yield and self._human_yield.get("yield_id") == yid:
                self._human_yield = None
        try:
            broadcast_fn(
                "browser_human_yield",
                {"active": False, "yield_id": yid, "action": "timeout", "resolution": "timeout"},
            )
        except Exception:
            pass
        return {
            "ok": False,
            "status": "yield_to_human",
            "timed_out": True,
            "channel": ch,
            "gate": norm_gate,
            "yield_id": yid,
            "url": cur_url,
            "error": (
                f"Timed out after {int(round(wait_s))}s waiting for human completion in SpareMonitor ({norm_gate}). "
                "Call `sparemonitor_browser_await_human` to keep waiting once the user is ready."
            ),
        }

    def _resolve_cached_cursor_target(self, action: str, body: dict[str, Any]) -> dict[str, Any] | None:
        if action not in ("click", "dblclick", "hover", "fill", "select", "upload", "scroll", "press"):
            return None
        with self._lock:
            elems = list(self._state.get("elements") or [])
            cur_url = str(self._state.get("url") or "")
        is_local = is_local_dev_url(cur_url)
        ref = str(body.get("ref") or "").strip()
        if ref and not ref.startswith("@"):
            ref = "@" + ref
        text_q = str(body.get("text") or "").strip().lower()
        sel_q = str(body.get("selector") or "").strip()
        hit: dict[str, Any] | None = None
        if ref:
            hit = next((e for e in elems if isinstance(e, dict) and str(e.get("ref") or "") == ref), None)
        if hit is None and text_q:
            hit = next((e for e in elems if isinstance(e, dict) and text_q in str(e.get("label") or "").lower()), None)
        rect = hit.get("rect") if isinstance(hit, dict) and isinstance(hit.get("rect"), list) and len(hit["rect"]) == 4 else None
        point = None
        if rect:
            point = [int(round(rect[0] + rect[2] * 0.5)), int(round(rect[1] + rect[3] * 0.5))]
        raw_lbl = (
            (str(hit.get("label") or hit.get("placeholder") or hit.get("name") or "").strip() if isinstance(hit, dict) else "")
            or str(body.get("text") or ref or sel_q or "").strip()
        )
        short_tgt = raw_lbl[:24] + ("…" if len(raw_lbl) > 24 else "")
        if action == "click":
            badge = f"Click · {short_tgt}" if short_tgt else "Click"
        elif action == "dblclick":
            badge = f"Double-Click · {short_tgt}" if short_tgt else "Double-Click"
        elif action == "hover":
            badge = f"Hover · {short_tgt}" if short_tgt else "Hover"
        elif action == "fill":
            hit_meta = f"{raw_lbl} {sel_q} {(hit.get('name') or '') if isinstance(hit, dict) else ''}"
            hit_type = str((hit.get("type") or "") if isinstance(hit, dict) else "").lower()
            is_secret = bool(
                (isinstance(hit, dict) and (hit_type == "password" or hit.get("sensitive_payment")))
                or PAYMENT_FIELD_PATTERNS.search(hit_meta)
                or re.search(r"\b(secret|token|passwd|pwd)\b", hit_meta, re.IGNORECASE)
            )
            is_search = hit_type == "search" or "search" in hit_meta.lower()
            if is_secret:
                badge = 'Type · "••••••"'
            elif is_local or is_search:
                val_s = str(body.get("value") or "").strip()
                if len(val_s) > 18:
                    val_s = val_s[:18] + "…"
                badge = f'Type · "{val_s}"' if val_s else (f"Type · {short_tgt}" if short_tgt else "Type")
            else:
                # External non-search form field: show field label on Screen 2 so screen-shares never flash typed PII
                badge = f"Type · {short_tgt}" if short_tgt else "Type"
        elif action == "select":
            badge = f"Select · {str(body.get('value') or short_tgt)[:20]}"
        elif action == "upload":
            fn = os.path.basename(str(body.get("path") or (body.get("paths") or [""])[0] or ""))
            badge = f"Upload · {fn[:22]}" if fn else "Upload file"
        elif action == "press":
            badge = f"Key · {str(body.get('key') or 'Enter')[:14]}"
        else:
            badge = f"Scroll · {str(body.get('to') or short_tgt or 'page')[:16]}"
        return {
            "action": action,
            "label": badge,
            "target_label": raw_lbl,
            "rect": rect,
            "point": point,
        }

    def execute_batch(
        self,
        channel: str,
        steps: list[dict[str, Any]],
        broadcast_fn: Callable[[str, Any], None],
        *,
        step_delay_ms: int = 90,
        human_timeout: float = 90.0,
    ) -> dict[str, Any]:
        ch = "dev" if str(channel or "web").strip().lower() == "dev" else "web"
        if not isinstance(steps, list) or not steps:
            return {"ok": False, "error": "Non-empty `steps` list is required for batch execution."}
        if len(steps) > 25:
            return {"ok": False, "error": "Batch supports at most 25 steps per call."}
        delay_s = max(0.0, min(0.6, float(step_delay_ms) / 1000.0))
        total = len(steps)
        completed: list[dict[str, Any]] = []

        with self._lock:
            prev_url = str(self._state.get("url") or "")
            prev_layer_sig = str(self._state.get("layer_sig") or "")
        pinned_tab_id = str(steps[0].get("tab_id") or "") if isinstance(steps[0], dict) else ""

        for idx, raw_step in enumerate(steps):
            if not isinstance(raw_step, dict):
                return {"ok": False, "error": f"Step {idx + 1} must be an object.", "completed_steps": completed}
            s_act = str(raw_step.get("action") or "").strip().lower()
            if not s_act:
                return {"ok": False, "error": f"Step {idx + 1} is missing `action`.", "completed_steps": completed}
            if s_act in ("wait", "sleep"):
                ms = max(10, min(3000, int(raw_step.get("ms") or raw_step.get("duration_ms") or 150)))
                time.sleep(ms / 1000.0)
                completed.append({"step": idx + 1, "action": "wait", "ok": True, "ms": ms})
                continue

            s_body = {k: v for k, v in raw_step.items() if k != "action"}
            if pinned_tab_id and "tab_id" not in s_body:
                s_body["tab_id"] = pinned_tab_id
            # Refresh element rects automatically after `scroll` steps so subsequent cursor moves glide to post-scroll coords
            s_body["_no_auto_snapshot"] = (s_act != "scroll")
            s_body["_cursor_step"] = idx + 1
            s_body["_cursor_total"] = total
            s_body["human_timeout"] = human_timeout

            res = self.execute_command(ch, s_act, s_body, broadcast_fn)
            step_rec = {
                "step": idx + 1,
                "action": s_act,
                "ok": bool(res.get("ok")),
                "target": str(res.get("target") or s_body.get("ref") or s_body.get("selector") or s_body.get("text") or ""),
                "url": str(res.get("url") or prev_url),
            }
            if not res.get("ok"):
                snap = self.execute_command(
                    ch, "snapshot", {"limit": 90, "_skip_human_hold": True, "_no_auto_snapshot": True}, broadcast_fn, timeout=2.2
                )
                return {
                    **(snap if snap.get("ok") else {}),
                    "ok": False,
                    "action": "batch",
                    "failed_step": idx + 1,
                    "steps_total": total,
                    "steps_completed": len(completed),
                    "completed_steps": completed + [step_rec],
                    "status": res.get("status", "step_failed"),
                    "error": res.get("error") or f"Step {idx + 1} ({s_act}) failed.",
                }

            completed.append(step_rec)
            if res.get("human_cleared"):
                return {
                    **res,
                    "ok": True,
                    "action": "batch",
                    "stopped_after_human_handoff": True,
                    "steps_total": total,
                    "steps_completed": len(completed),
                    "completed_steps": completed,
                }

            cur_u = str(res.get("url") or prev_url)
            cur_layer_sig = str(res.get("layer_sig") or prev_layer_sig)
            url_changed = bool(prev_url and cur_u and cur_u.split("#", 1)[0] != prev_url.split("#", 1)[0])
            layer_changed = bool(
                prev_layer_sig
                and cur_layer_sig
                and cur_layer_sig != prev_layer_sig
                and s_act in ("click", "dblclick", "press", "select")
            )
            nav_likely = s_act in ("open", "navigate", "new_tab") or url_changed or layer_changed
            prev_url = cur_u
            if cur_layer_sig:
                prev_layer_sig = cur_layer_sig

            # If a step navigated or opened/closed a modal dialog and remaining steps rely on old @eN refs, stop cleanly with fresh snapshot
            if nav_likely and idx < total - 1:
                next_uses_ref = any(
                    isinstance(rem, dict) and bool(str(rem.get("ref") or "").strip())
                    for rem in steps[idx + 1 :]
                )
                time.sleep(0.06)
                fresh = self.execute_command(
                    ch, "snapshot", {"limit": 90, "_skip_human_hold": True, "_no_auto_snapshot": True}, broadcast_fn, timeout=2.5
                )
                if next_uses_ref:
                    stop_reason = "layer_changed_refresh_refs" if (layer_changed and not url_changed) else "page_navigated_refresh_refs"
                    return {
                        **fresh,
                        "ok": True,
                        "action": "batch",
                        "navigated_early": True,
                        "stopped_reason": stop_reason,
                        "steps_total": total,
                        "steps_completed": len(completed),
                        "completed_steps": completed,
                        "note": f"Stopped after step {idx + 1} ({stop_reason}); use fresh @e1 refs below for remaining steps.",
                    }

            if idx < total - 1 and delay_s > 0:
                time.sleep(delay_s)

        time.sleep(0.035)
        final_snap = self.execute_command(
            ch, "snapshot", {"limit": 90, "_skip_human_hold": True, "_no_auto_snapshot": True}, broadcast_fn, timeout=2.5
        )
        return {
            **(final_snap if final_snap.get("ok") else {}),
            "ok": True,
            "action": "batch",
            "steps_total": total,
            "steps_completed": len(completed),
            "completed_steps": completed,
        }

    def execute_command(
        self,
        channel: str,
        action: str,
        payload: dict[str, Any] | None,
        broadcast_fn: Callable[[str, Any], None],
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        ch = str(channel or "web").strip().lower()
        act = str(action or "snapshot").strip().lower()
        if act == "status":
            return self.get_status(ch)
        body_peek = payload if isinstance(payload, dict) else {}
        skip_hold_peek = bool(body_peek.get("_skip_human_hold", False))
        me = threading.get_ident()
        with self._lock:
            active_hy = dict(self._human_yield) if isinstance(self._human_yield, dict) else None
            owner = self._act_owner_tid
        if active_hy and owner is not None and owner != me and not skip_hold_peek:
            return {
                "ok": False,
                "status": "busy_awaiting_human",
                "channel": "dev" if ch == "dev" else "web",
                "yield_id": active_hy.get("yield_id", ""),
                "gate": active_hy.get("gate", "custom"),
                "url": active_hy.get("url", ""),
                "error": "Another agent turn is currently waiting on human browser confirmation in SpareMonitor.",
            }
        acquired = self._act_lock.acquire(timeout=8.0)
        if not acquired:
            return {
                "ok": False,
                "status": "browser_busy",
                "channel": "dev" if ch == "dev" else "web",
                "error": "SpareMonitor Browser is busy executing another agent batch; retry in a moment.",
            }
        prev_owner = self._act_owner_tid
        self._act_owner_tid = me
        try:
            return self._execute_command_locked(ch, act, payload, broadcast_fn, timeout=timeout)
        finally:
            self._act_owner_tid = prev_owner
            self._act_lock.release()

    def _check_destructive_external_gate(
        self,
        ch: str,
        act: str,
        body: dict[str, Any],
        cursor_hint: dict[str, Any] | None,
        broadcast_fn: Callable[[str, Any], None],
        *,
        skip_hold: bool,
        explicit_await: Any,
        human_timeout: float,
        poll_iv: float,
        timeout: float | None,
    ) -> dict[str, Any] | None:
        if act not in ("click", "dblclick") and not (act == "fill" and bool(body.get("submit"))):
            return None
        if bool(body.get("user_initiated")):
            return None
        with self._lock:
            enabled = self._confirm_destructive
            cur_url = str(self._state.get("url") or "")
        if not enabled or is_local_dev_url(cur_url):
            return None
        target_lbl = " ".join(
            part
            for part in (
                str((cursor_hint or {}).get("target_label") or "").strip(),
                str(body.get("text") or "").strip(),
                str(body.get("selector") or "").strip(),
            )
            if part
        ).strip()
        if not target_lbl or not DESTRUCTIVE_EXTERNAL_ACTION_PATTERNS.search(target_lbl):
            return None
        dom = domain_label_for_url(cur_url) if cur_url else "external site"
        approval_key = f"{dom}|{act}|{target_lbl.lower()[:64]}"
        now_ts = time.time()
        with self._lock:
            exp = self._approved_destructive.get(approval_key, 0.0)
            if exp > now_ts:
                self._approved_destructive.pop(approval_key, None)
                return None

        short_lbl = target_lbl[:42] + ("…" if len(target_lbl) > 42 else "")
        prompt_reason = f"Approve '{short_lbl}' on {dom}?"
        can_hold = (
            not skip_hold
            and (
                explicit_await is True
                or (
                    explicit_await is not False
                    and (now_ts - self._last_live_client_at) < 120.0
                    and (timeout is None or float(timeout) >= 10.0)
                )
            )
        )
        if not can_hold:
            return {
                "ok": False,
                "status": "yield_to_human",
                "gate": "confirm_destructive",
                "channel": "dev" if ch == "dev" else "web",
                "url": cur_url,
                "target": short_lbl,
                "error": f"Human confirmation required before executing '{short_lbl}' on {dom}.",
            }
        hr = self.await_human_handoff(
            ch,
            broadcast_fn,
            gate="confirm_destructive",
            reason=prompt_reason,
            url=cur_url,
            tab_id=str(body.get("tab_id") or ""),
            timeout=human_timeout,
            poll_interval=poll_iv,
        )
        if not hr.get("ok"):
            return hr
        with self._lock:
            self._approved_destructive[approval_key] = time.time() + 20.0
        return None

    def _execute_command_locked(
        self,
        ch: str,
        act: str,
        payload: dict[str, Any] | None,
        broadcast_fn: Callable[[str, Any], None],
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        body = dict(payload or {})
        skip_hold = bool(body.pop("_skip_human_hold", False))
        no_auto_snap = bool(body.get("_no_auto_snapshot", False))
        cursor_step = int(body.pop("_cursor_step", 0) or 0)
        cursor_total = int(body.pop("_cursor_total", 0) or 0)
        explicit_await = body.get("await_human")
        human_timeout = float(body.get("human_timeout") or (timeout if (act == "await_human" and timeout is not None) else 90.0))
        poll_iv = float(body.pop("_poll_interval", 1.1) or 1.1)

        if act == "batch":
            p_tid = str(body.get("tab_id") or "").strip()
            raw_steps = body.get("steps") if isinstance(body.get("steps"), list) else []
            if p_tid and raw_steps and isinstance(raw_steps[0], dict) and "tab_id" not in raw_steps[0]:
                raw_steps = [{**raw_steps[0], "tab_id": p_tid}, *raw_steps[1:]]
            return self.execute_batch(
                ch,
                raw_steps,
                broadcast_fn,
                step_delay_ms=int(body.get("step_delay_ms") if body.get("step_delay_ms") is not None else 90),
                human_timeout=human_timeout,
            )

        if act == "await_human":
            return self.await_human_handoff(
                ch,
                broadcast_fn,
                gate=str(body.get("gate") or "custom"),
                reason=str(body.get("reason") or ""),
                url=str(body.get("url") or ""),
                tab_id=str(body.get("tab_id") or ""),
                timeout=human_timeout,
                poll_interval=poll_iv,
            )

        allowed, denial = self.check_permission(ch, act, body)
        if not allowed and denial is not None:
            if (
                not skip_hold
                and denial.get("status") == "yield_to_human"
                and (
                    explicit_await is True
                    or (
                        explicit_await is not False
                        and (time.time() - self._last_live_client_at) < 120.0
                        and (timeout is None or float(timeout) >= 10.0)
                    )
                )
            ):
                return self.await_human_handoff(
                    ch,
                    broadcast_fn,
                    gate=str(denial.get("gate") or "custom"),
                    reason=str(body.get("reason") or ""),
                    timeout=human_timeout,
                    poll_interval=poll_iv,
                )
            return denial

        with self._lock:
            prior_tab_ids = {str(t.get("id") or "") for t in (self._state.get("tabs") or []) if isinstance(t, dict)}

        if act in ("navigate", "open", "new_tab") and body.get("url"):
            norm_u = normalize_browser_url(str(body["url"]))
            if not norm_u:
                return {"ok": False, "error": "Unsupported or disallowed browser URL."}
            body["url"] = norm_u
            with self._lock:
                self._state["url"] = body["url"]
                self._state["open"] = True
                self._state["updated_at"] = time.time()

        if act == "eval" and _allow_external_eval():
            body["_allow_external_eval"] = True

        if act == "status":
            return self.get_status(ch)

        cmd_id = f"bcmd-{uuid.uuid4().hex[:12]}"
        ev = threading.Event()
        result_box: dict[str, Any] = {"channel": ch}
        with self._lock:
            self._pending[cmd_id] = (ev, result_box)

        cmd_msg = {
            "cmd_id": cmd_id,
            "channel": ch,
            "action": act,
            **body,
        }
        if timeout is None:
            wait_timeout = 4.5 if act in ("open", "navigate", "new_tab", "screenshot") else 3.5
        else:
            wait_timeout = float(timeout)
        cursor_hint = self._resolve_cached_cursor_target(act, body)
        destructive_denial = self._check_destructive_external_gate(
            ch,
            act,
            body,
            cursor_hint,
            broadcast_fn,
            skip_hold=skip_hold,
            explicit_await=explicit_await,
            human_timeout=human_timeout,
            poll_iv=poll_iv,
            timeout=timeout,
        )
        if destructive_denial is not None:
            return destructive_denial
        if cursor_hint and (cursor_hint.get("point") or act in ("scroll", "press")):
            try:
                broadcast_fn(
                    "browser_cursor",
                    {
                        "active": True,
                        "phase": "move",
                        **cursor_hint,
                        "step": cursor_step,
                        "total": cursor_total,
                        "step_index": cursor_step,
                        "step_total": cursor_total,
                    },
                )
            except Exception:
                pass

        try:
            broadcast_fn("browser_cmd", cmd_msg)
            finished = ev.wait(timeout=max(0.15, wait_timeout))
        finally:
            with self._lock:
                self._pending.pop(cmd_id, None)

        if finished:
            result_box.setdefault("ok", True)
            result_box["channel"] = ch
            result_box["live_client"] = True
            if result_box.get("ok") and cursor_hint:
                final_rect = result_box.get("rect") if isinstance(result_box.get("rect"), list) else cursor_hint.get("rect")
                final_pt = result_box.get("point") if isinstance(result_box.get("point"), list) else cursor_hint.get("point")
                if not final_pt and isinstance(final_rect, list) and len(final_rect) == 4:
                    final_pt = [int(round(final_rect[0] + final_rect[2] * 0.5)), int(round(final_rect[1] + final_rect[3] * 0.5))]
                if final_pt or act in ("scroll", "press"):
                    try:
                        broadcast_fn(
                            "browser_cursor",
                            {
                                "active": True,
                                "phase": "impact",
                                "action": act,
                                "label": cursor_hint["label"],
                                "rect": final_rect,
                                "point": final_pt,
                                "step": cursor_step,
                                "total": cursor_total,
                                "step_index": cursor_step,
                                "step_total": cursor_total,
                            },
                        )
                    except Exception:
                        pass
            if act in ("open", "new_tab"):
                new_tabs = result_box.get("tabs") or []
                with self._lock:
                    for t in new_tabs:
                        if isinstance(t, dict):
                            tid = str(t.get("id") or "")
                            if tid and tid not in prior_tab_ids:
                                self._agent_opened_tab_ids.add(tid)
            elif act == "close_tab":
                closed_tid = str(body.get("tab_id") or "")
                if closed_tid:
                    with self._lock:
                        self._agent_opened_tab_ids.discard(closed_tid)

            # Seamless Human Handoff: if a live action hit Cloudflare Turnstile / CAPTCHA / password / 2FA / payment,
            # auto-pop the Browser Pane with the Frosted Yellow handoff bar and resume as soon as the user finishes!
            if not skip_hold and explicit_await is not False:
                res_status = str(result_box.get("status") or "")
                res_gate = str(result_box.get("gate") or "")
                should_auto_hold = (
                    res_status == "yield_to_human"
                    or (act in ("open", "navigate", "new_tab") and res_gate == "captcha_or_challenge")
                    or (explicit_await is True and bool(res_gate))
                )
                if should_auto_hold and (timeout is None or float(timeout) >= 10.0 or explicit_await is True):
                    return self.await_human_handoff(
                        ch,
                        broadcast_fn,
                        gate=res_gate or "captcha_or_challenge",
                        reason=str(body.get("reason") or ""),
                        url=str(result_box.get("url") or body.get("url") or ""),
                        tab_id=str(result_box.get("active_tab_id") or body.get("tab_id") or ""),
                        timeout=human_timeout,
                        poll_interval=poll_iv,
                    )
            # Auto-attach fresh @e1 snapshot after single-step navigations or clicks so agents skip extra snapshot turns!
            if (
                not no_auto_snap
                and result_box.get("ok")
                and "elements" not in result_box
                and (
                    act in ("open", "navigate", "new_tab", "click", "dblclick", "hover", "press", "select")
                    or (act == "fill" and bool(body.get("submit")))
                )
            ):
                time.sleep(0.035)
                auto_snap = self.execute_command(
                    ch,
                    "snapshot",
                    {"limit": 85, "_skip_human_hold": True, "_no_auto_snapshot": True},
                    broadcast_fn,
                    timeout=2.0,
                )
                if auto_snap.get("ok") and auto_snap.get("live_client"):
                    for k in ("url", "title", "gate", "headings", "elements", "console_errors", "network_failures"):
                        if k in auto_snap and auto_snap[k] is not None:
                            result_box[k] = auto_snap[k]
                    if act in ("open", "navigate", "new_tab") and not skip_hold and explicit_await is not False:
                        if str(result_box.get("gate") or "") == "captcha_or_challenge" and (timeout is None or float(timeout) >= 10.0):
                            return self.await_human_handoff(
                                ch,
                                broadcast_fn,
                                gate="captcha_or_challenge",
                                reason=str(body.get("reason") or ""),
                                url=str(result_box.get("url") or body.get("url") or ""),
                                tab_id=str(result_box.get("active_tab_id") or body.get("tab_id") or ""),
                                timeout=human_timeout,
                                poll_interval=poll_iv,
                            )

            if not skip_hold and act in ("snapshot", "read") and str(result_box.get("gate") or "") == "captcha_or_challenge":
                result_box["human_action_required"] = True
                result_box["hint"] = (
                    "Human verification challenge is visible on this tab. "
                    "Call `sparemonitor_browser_await_human` (with gate='captcha_or_challenge') to spotlight the tab for the user and auto-resume once cleared."
                )
            return result_box

        # Graceful fallback when no live SpareMonitor window responded within timeout
        return self._fallback_execute(ch, act, body)

    def _fallback_execute(self, channel: str, action: str, body: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            cached = self._snapshot_for_channel(channel)

        target_url = str(body.get("url") or cached.get("url") or "").strip()
        if action in ("navigate", "open", "new_tab") and target_url:
            fetched = self._fetch_url_markdown(target_url)
            self.update_channel_state(
                channel,
                {
                    "open": True,
                    "url": target_url,
                    "title": fetched.get("title") or domain_label_for_url(target_url),
                    "markdown": fetched.get("markdown") or "",
                },
            )
            return {
                "ok": True,
                "channel": channel,
                "action": action,
                "url": target_url,
                "title": fetched.get("title") or domain_label_for_url(target_url),
                "live_client": False,
                "note": "Queued URL on SpareMonitor state (open SpareMonitor window to see live render).",
            }

        if action == "read":
            if cached.get("markdown"):
                return {
                    "ok": True,
                    "channel": channel,
                    "url": cached.get("url", ""),
                    "title": cached.get("title", ""),
                    "selection": cached.get("selection", ""),
                    "markdown": cached.get("markdown", ""),
                    "live_client": False,
                    "cached": True,
                }
            if target_url and target_url.startswith(("http://", "https://")):
                fetched = self._fetch_url_markdown(target_url)
                if fetched.get("ok"):
                    self.update_channel_state(channel, {"title": fetched.get("title", ""), "markdown": fetched.get("markdown", "")})
                    return {**fetched, "channel": channel, "live_client": False}
            return {
                "ok": False,
                "channel": channel,
                "url": target_url,
                "error": f"No active tab loaded in SpareMonitor `{channel}` browser yet.",
            }

        if action == "snapshot":
            return {
                "ok": True,
                "channel": channel,
                "url": cached.get("url", ""),
                "title": cached.get("title", ""),
                "selection": cached.get("selection", ""),
                "headings": cached.get("headings", []),
                "elements": cached.get("elements", []),
                "console_errors": cached.get("console_errors", []),
                "network_failures": cached.get("network_failures", []),
                "live_client": False,
                "cached": True,
            }

        if action in ("console", "network"):
            return {
                "ok": True,
                "channel": channel,
                "url": cached.get("url", ""),
                "console_errors": cached.get("console_errors", []),
                "network_failures": cached.get("network_failures", []),
                "live_client": False,
            }

        if action == "tabs":
            return {
                "ok": True,
                "channel": channel,
                "tabs": cached.get("tabs", []),
                "active_tab_id": cached.get("active_tab_id", ""),
                "profiles": cached.get("profiles", []),
                "active_profile_id": cached.get("active_profile_id", "default"),
                "live_client": False,
            }

        if action == "profiles":
            return {
                "ok": True,
                "channel": channel,
                "profiles": cached.get("profiles", []),
                "active_profile_id": cached.get("active_profile_id", "default"),
                "supports_isolated_profiles": bool(cached.get("supports_isolated_profiles", True)),
                "live_client": False,
            }

        return {
            "ok": False,
            "channel": channel,
            "action": action,
            "live_client": False,
            "error": f"No live SpareMonitor `{channel}` browser pane responded. Ensure SpareMonitor is open and the `{channel}` browser has a loaded page.",
        }

    @staticmethod
    def _is_safe_fallback_url(url: str, *, allow_loopback: bool = False) -> bool:
        import ipaddress
        import socket

        try:
            parsed = urllib.parse.urlparse(url)
            if parsed.scheme not in ("http", "https") or not parsed.hostname:
                return False
            host = parsed.hostname.strip().lower()
            port = parsed.port or (443 if parsed.scheme == "https" else 80)
            if host in ("localhost", "127.0.0.1", "::1"):
                if not allow_loopback:
                    return False
                denied_ports = {8844, 11434, 9222, 9229, 8200, 6379, 5432, 3306, 27017, 2375, 2376}
                return 1024 <= port <= 65535 and port not in denied_ports
            if host.endswith(".local") or host in ("0.0.0.0", "metadata.google.internal", "metadata"):
                return False
            for info in socket.getaddrinfo(host, port):
                ip_obj = ipaddress.ip_address(info[4][0])
                if (
                    ip_obj.is_private
                    or ip_obj.is_loopback
                    or ip_obj.is_link_local
                    or ip_obj.is_multicast
                    or ip_obj.is_reserved
                ):
                    return False
            return True
        except Exception:
            return False

    @staticmethod
    def _fetch_url_markdown(url: str, timeout: float = 4.0) -> dict[str, Any]:
        try:
            parsed_init = urllib.parse.urlparse(url)
            init_loopback = (parsed_init.hostname or "").strip().lower() in ("localhost", "127.0.0.1", "::1")
            if not BrowserBridge._is_safe_fallback_url(url, allow_loopback=init_loopback):
                return {
                    "ok": False,
                    "url": url,
                    "title": domain_label_for_url(url),
                    "markdown": "",
                    "error": "Blocked unsafe or private network URL in fallback fetch",
                }

            class _SafeRedirect(urllib.request.HTTPRedirectHandler):
                def redirect_request(self, req, fp, code, msg, headers, newurl):
                    resolved = urllib.parse.urljoin(req.full_url, newurl)
                    # External URLs can NEVER redirect to loopback; loopback can only redirect to safe loopback
                    if not BrowserBridge._is_safe_fallback_url(resolved, allow_loopback=init_loopback):
                        raise urllib.error.URLError(f"Blocked unsafe redirect target: {resolved}")
                    return super().redirect_request(req, fp, code, msg, headers, resolved)

            req = urllib.request.Request(
                url,
                headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.2 Safari/605.1.15"},
            )
            handlers: list[Any] = [_SafeRedirect()]
            if init_loopback:
                handlers.insert(0, urllib.request.ProxyHandler({}))
            opener = urllib.request.build_opener(*handlers)
            with opener.open(req, timeout=timeout) as resp:
                raw = resp.read(350_000).decode("utf-8", errors="replace")
            parser = _SimpleHTMLToMarkdown()
            parser.feed(raw)
            title, md = parser.to_markdown(14000)
            return {"ok": True, "url": url, "title": title or domain_label_for_url(url), "markdown": md}
        except Exception as exc:
            return {"ok": False, "url": url, "title": domain_label_for_url(url), "markdown": "", "error": str(exc)}


class WebPinStore:
    """Atomic, mtime_ns-cached store for web pages pinned onto SpareMonitor project constellations."""

    def __init__(self, path: Any) -> None:
        from pathlib import Path as _Path

        self.path = _Path(path)
        self._lock = threading.Lock()
        self._cached_mtime_ns: int = -1
        self._cached_items: list[dict[str, Any]] = []

    def list_pins(self) -> list[dict[str, Any]]:
        import json as _json

        with self._lock:
            try:
                st = self.path.stat()
            except OSError:
                self._cached_mtime_ns = -1
                self._cached_items = []
                return []
            if st.st_mtime_ns == self._cached_mtime_ns:
                return list(self._cached_items)
            try:
                raw = _json.loads(self.path.read_text(encoding="utf-8", errors="replace"))
                items = [x for x in (raw.get("pins") or []) if isinstance(x, dict) and x.get("url")]
            except Exception:
                items = []
            self._cached_mtime_ns = st.st_mtime_ns
            self._cached_items = items
            return list(items)

    def add_pin(
        self,
        *,
        url: str,
        title: str = "",
        summary: str = "",
        quote: str = "",
        workspace_root: str = "",
        parent_id: str = "",
        channel: str = "web",
    ) -> dict[str, Any]:
        import hashlib
        import json as _json
        from datetime import datetime as _dt

        norm_url = normalize_browser_url(url)
        if not norm_url:
            raise ValueError("URL is required to pin a browser tab")
        url_hash = hashlib.sha1(f"{workspace_root}|{norm_url}".encode("utf-8")).hexdigest()[:10]
        pin_id = f"webpin-{url_hash}"
        dom = domain_label_for_url(norm_url)
        clean_title = re.sub(r"\s+", " ", (title or dom)).strip()[:72] or dom
        now_ts = time.time()
        now_iso_str = _dt.now().astimezone().isoformat(timespec="seconds")

        record = {
            "id": pin_id,
            "url": norm_url,
            "domain": dom,
            "title": clean_title,
            "summary": (summary or f"Pinned reference from {dom} ({norm_url}).").strip()[:600],
            "quote": (quote or "").strip()[:360],
            "workspace_root": str(workspace_root or "").strip(),
            "parent_id": str(parent_id or "").strip(),
            "channel": channel if channel in VALID_CHANNELS else "web",
            "mtime": now_ts,
            "created_at": now_iso_str,
            "updated_at": now_iso_str,
        }

        items = [x for x in self.list_pins() if x.get("id") != pin_id]
        items.insert(0, record)
        items = items[:40]
        self._write(items, _json)
        return record

    def remove_pin(self, pin_id: str) -> bool:
        import json as _json

        pid = str(pin_id or "").strip()
        items = self.list_pins()
        kept = [x for x in items if x.get("id") != pid]
        if len(kept) == len(items):
            return False
        self._write(kept, _json)
        return True

    def _write(self, items: list[dict[str, Any]], _json: Any) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(_json.dumps({"pins": items}, indent=2, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.path)
            try:
                self._cached_mtime_ns = self.path.stat().st_mtime_ns
            except OSError:
                self._cached_mtime_ns = -1
            self._cached_items = list(items)


class WebHistoryStore:
    """Atomic, mtime_ns-cached store for remembered SpareMonitor browser addresses."""

    MAX_ENTRIES = 500

    def __init__(self, path: Any) -> None:
        from pathlib import Path as _Path

        self.path = _Path(path)
        self._lock = threading.Lock()
        self._cached_mtime_ns: int = -1
        self._cached_items: list[dict[str, Any]] = []

    @staticmethod
    def _canonicalize_url(raw: str) -> str:
        norm = normalize_browser_url(raw)
        if not norm:
            return ""
        low = norm.lower()
        if low.startswith(("about:", "data:", "javascript:", "blob:")):
            return ""
        try:
            parsed = urllib.parse.urlsplit(norm)
        except Exception:
            return ""
        if parsed.scheme not in ("http", "https"):
            return ""
        host = (parsed.hostname or "").lower()
        if not host:
            return ""
        # Skip ephemeral search result pages and OAuth sign-in hops so real sites stay crisp
        path_low = (parsed.path or "").lower()
        if host in ("www.google.com", "google.com") and path_low.startswith("/search"):
            return ""
        if host == "accounts.google.com" and ("/signin" in path_low or "/oauth" in path_low or "/o/oauth" in path_low):
            return ""
        # Strip empty trailing fragment and normalize bare root slash
        path = parsed.path or "/"
        if path == "/" and not parsed.query and not parsed.fragment:
            return f"{parsed.scheme}://{parsed.netloc}/"
        return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path, parsed.query, parsed.fragment))

    @staticmethod
    def _is_generic_title(title: str, host: str) -> bool:
        t = (title or "").strip().lower()
        if not t:
            return True
        if t in ("new tab", "untitled", "loading", "loading...", "web"):
            return True
        h = (host or "").strip().lower()
        return bool(h and (t == h or t == f"www.{h}"))

    def list_entries(self, limit: int = 250) -> list[dict[str, Any]]:
        import json as _json

        with self._lock:
            items = self._read_unlocked(_json)
            if limit and limit > 0:
                return list(items[:limit])
            return list(items)

    def record(self, url: str, title: str = "", *, typed: bool = False) -> dict[str, Any] | None:
        import json as _json

        canon = self._canonicalize_url(url)
        if not canon:
            return None
        host = domain_label_for_url(canon)
        clean_title = re.sub(r"\s+", " ", str(title or "")).strip()[:140]
        now_ts = time.time()

        with self._lock:
            items = self._read_unlocked(_json)
            existing: dict[str, Any] | None = None
            rest: list[dict[str, Any]] = []
            for it in items:
                if it.get("url") == canon:
                    existing = dict(it)
                else:
                    rest.append(it)

            if existing is not None:
                prev_ts = float(existing.get("last_visited") or 0.0)
                # Avoid double-counting rapid sync ticks for the same navigation within 3s
                if typed or (now_ts - prev_ts) >= 3.0:
                    existing["visits"] = int(existing.get("visits") or 1) + 1
                if typed:
                    existing["typed"] = int(existing.get("typed") or 0) + 1
                existing["last_visited"] = now_ts
                existing["host"] = host
                prev_title = str(existing.get("title") or "").strip()
                if clean_title and (not prev_title or not self._is_generic_title(clean_title, host) or self._is_generic_title(prev_title, host)):
                    existing["title"] = clean_title
                record = existing
            else:
                record = {
                    "url": canon,
                    "host": host,
                    "title": clean_title if (clean_title and not self._is_generic_title(clean_title, host)) else host,
                    "visits": 1,
                    "typed": 1 if typed else 0,
                    "last_visited": now_ts,
                }

            rest.insert(0, record)
            if len(rest) > self.MAX_ENTRIES:
                # Keep highest frecency entries when pruning
                rest.sort(
                    key=lambda x: (
                        int(x.get("typed") or 0) * 6.0
                        + int(x.get("visits") or 1) * 2.0
                        + max(0.0, 1.0 - (now_ts - float(x.get("last_visited") or 0.0)) / (60.0 * 60.0 * 24.0 * 30.0)) * 8.0
                    ),
                    reverse=True,
                )
                rest = rest[: self.MAX_ENTRIES]
            self._write_unlocked(rest, _json)
            return dict(record)

    def remove(self, url: str) -> bool:
        import json as _json

        target = str(url or "").strip()
        canon = self._canonicalize_url(target) or target
        with self._lock:
            items = self._read_unlocked(_json)
            kept = [x for x in items if x.get("url") != target and x.get("url") != canon]
            if len(kept) == len(items):
                return False
            self._write_unlocked(kept, _json)
            return True

    def clear(self) -> None:
        import json as _json

        with self._lock:
            self._write_unlocked([], _json)

    def _read_unlocked(self, _json: Any) -> list[dict[str, Any]]:
        try:
            st = self.path.stat()
        except OSError:
            self._cached_mtime_ns = -1
            self._cached_items = []
            return []
        if st.st_mtime_ns == self._cached_mtime_ns:
            return list(self._cached_items)
        try:
            raw = _json.loads(self.path.read_text(encoding="utf-8", errors="replace"))
            items = [x for x in (raw.get("history") or []) if isinstance(x, dict) and x.get("url")]
        except Exception:
            items = []
        self._cached_mtime_ns = st.st_mtime_ns
        self._cached_items = items
        return list(items)

    def _write_unlocked(self, items: list[dict[str, Any]], _json: Any) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(_json.dumps({"history": items}, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.path)
        try:
            self._cached_mtime_ns = self.path.stat().st_mtime_ns
        except OSError:
            self._cached_mtime_ns = -1
        self._cached_items = list(items)


CHROMIUM_BROWSER_SPECS: tuple[tuple[str, str, str], ...] = (
    ("chrome", "Google Chrome", "Library/Application Support/Google/Chrome"),
    ("vivaldi", "Vivaldi", "Library/Application Support/Vivaldi"),
    ("arc", "Arc", "Library/Application Support/Arc/User Data"),
    ("dia", "Dia", "Library/Application Support/Dia/User Data"),
    ("brave", "Brave", "Library/Application Support/BraveSoftware/Brave-Browser"),
    ("edge", "Microsoft Edge", "Library/Application Support/Microsoft Edge"),
    ("opera", "Opera", "Library/Application Support/com.operasoftware.Opera"),
    ("chrome-canary", "Chrome Canary", "Library/Application Support/Google/Chrome Canary"),
    ("chromium", "Chromium", "Library/Application Support/Chromium"),
)

# (id, short_label, full_name, bundle_id, family, app_names)
EXTERNAL_BROWSER_SPECS: tuple[tuple[str, str, str, str, str, tuple[str, ...]], ...] = (
    ("vivaldi", "Vivaldi", "Vivaldi", "com.vivaldi.Vivaldi", "chromium", ("Vivaldi.app",)),
    ("chrome", "Chrome", "Google Chrome", "com.google.Chrome", "chromium", ("Google Chrome.app",)),
    ("safari", "Safari", "Safari", "com.apple.Safari", "safari", ("Safari.app",)),
    ("arc", "Arc", "Arc", "company.thebrowser.Browser", "arc", ("Arc.app",)),
    ("dia", "Dia", "Dia", "company.thebrowser.dia", "chromium", ("Dia.app",)),
    ("brave", "Brave", "Brave", "com.brave.Browser", "chromium", ("Brave Browser.app",)),
    ("firefox", "Firefox", "Firefox", "org.mozilla.firefox", "firefox", ("Firefox.app",)),
    ("edge", "Edge", "Microsoft Edge", "com.microsoft.edgemac", "chromium", ("Microsoft Edge.app",)),
    ("zen", "Zen", "Zen", "app.zen-browser.zen", "firefox", ("Zen.app", "Zen Browser.app")),
    ("orion", "Orion", "Orion", "com.kagi.kagimacOS", "safari", ("Orion.app",)),
    ("opera", "Opera", "Opera", "com.operasoftware.Opera", "chromium", ("Opera.app",)),
    ("chrome-canary", "Canary", "Chrome Canary", "com.google.Chrome.canary", "chromium", ("Google Chrome Canary.app",)),
    ("chromium", "Chromium", "Chromium", "org.chromium.Chromium", "chromium", ("Chromium.app",)),
)

_BUNDLE_TO_BROWSER_ID: dict[str, str] = {
    spec[3].lower(): spec[0] for spec in EXTERNAL_BROWSER_SPECS
}


def detect_default_browser_bundle_id(home: Any = None) -> str:
    """Detect the user's macOS system default HTTPS/HTTP browser bundle ID without launching apps."""
    import plistlib
    from pathlib import Path as _Path

    base_home = _Path(home) if home is not None else _Path.home()
    ls_plist = base_home / "Library/Preferences/com.apple.LaunchServices/com.apple.launchservices.secure.plist"
    if ls_plist.is_file():
        try:
            with ls_plist.open("rb") as fh:
                data = plistlib.load(fh)
            handlers = data.get("LSHandlers")
            if isinstance(handlers, list):
                for scheme in ("https", "http"):
                    for entry in handlers:
                        if not isinstance(entry, dict):
                            continue
                        if str(entry.get("LSHandlerURLScheme") or "").strip().lower() != scheme:
                            continue
                        role = str(entry.get("LSHandlerRoleAll") or "").strip()
                        if role and role.lower() != "ai.mindboard.app":
                            return role
        except Exception:
            pass
    return ""


def list_external_browsers(home: Any = None, app_dirs: list[Any] | None = None) -> dict[str, Any]:
    """Discover installed external browsers on macOS and identify the user's system default browser."""
    from pathlib import Path as _Path

    base_home = _Path(home) if home is not None else _Path.home()
    if app_dirs is not None:
        roots = [_Path(p) for p in app_dirs]
    else:
        roots = [
            _Path("/Applications"),
            base_home / "Applications",
            _Path("/System/Volumes/Preboot/Cryptexes/App/System/Applications"),
            _Path("/System/Applications"),
        ]

    default_bundle_raw = detect_default_browser_bundle_id(home=base_home)
    default_bundle_low = default_bundle_raw.lower()

    installed: list[dict[str, Any]] = []
    for bid, short_label, full_name, bundle_id, family, app_names in EXTERNAL_BROWSER_SPECS:
        found_path: str = ""
        for root in roots:
            for app_name in app_names:
                cand = root / app_name
                if cand.exists():
                    found_path = str(cand)
                    break
            if found_path:
                break
        if not found_path:
            continue
        is_def = bool(default_bundle_low and bundle_id.lower() == default_bundle_low)
        installed.append(
            {
                "id": bid,
                "short_label": short_label,
                "name": full_name,
                "bundle_id": bundle_id,
                "family": family,
                "app_path": found_path,
                "is_default": is_def,
            }
        )

    # If the user's default browser is a custom app not in EXTERNAL_BROWSER_SPECS, inspect its .app bundle
    if default_bundle_low and not any(b["is_default"] for b in installed):
        import plistlib

        for root in roots:
            if not root.is_dir():
                continue
            try:
                entries = list(root.iterdir())
            except OSError:
                continue
            matched = False
            for entry in entries:
                if entry.suffix.lower() != ".app":
                    continue
                info_plist = entry / "Contents" / "Info.plist"
                if not info_plist.is_file():
                    continue
                try:
                    with info_plist.open("rb") as fh:
                        pl = plistlib.load(fh)
                    cbid = str(pl.get("CFBundleIdentifier") or "").strip()
                except Exception:
                    continue
                if cbid.lower() == default_bundle_low and cbid.lower() != "ai.mindboard.app":
                    disp = str(pl.get("CFBundleDisplayName") or pl.get("CFBundleName") or entry.stem).strip() or entry.stem
                    short = disp.replace("Google ", "").replace("Microsoft ", "").replace(" Browser", "").strip() or disp
                    installed.insert(
                        0,
                        {
                            "id": cbid.lower(),
                            "short_label": short,
                            "name": disp,
                            "bundle_id": cbid,
                            "family": "generic",
                            "app_path": str(entry),
                            "is_default": True,
                        },
                    )
                    matched = True
                    break
            if matched:
                break

    # Sort default browser first, then Chrome -> Safari -> remaining catalog order
    priority = {"chrome": 1, "vivaldi": 2, "arc": 3, "safari": 4, "brave": 5, "firefox": 6, "edge": 7}
    installed.sort(key=lambda b: (0 if b.get("is_default") else 1, priority.get(b["id"], 50)))

    default_entry = next((b for b in installed if b.get("is_default")), None) or (installed[0] if installed else None)
    if default_entry and not any(b.get("is_default") for b in installed):
        default_entry["is_default"] = True

    return {
        "default_browser_id": default_entry["id"] if default_entry else "chrome",
        "default_browser": default_entry,
        "browsers": installed,
    }


def resolve_external_browser(
    preferred_id: str = "auto",
    *,
    home: Any = None,
    app_dirs: list[Any] | None = None,
) -> dict[str, Any]:
    """Resolve user-chosen browser ID (or 'auto' -> system default) against installed browsers."""
    cat = list_external_browsers(home=home, app_dirs=app_dirs)
    browsers: list[dict[str, Any]] = cat["browsers"]
    pref = str(preferred_id or "auto").strip().lower()
    picked: dict[str, Any] | None = None
    if pref and pref != "auto":
        picked = next(
            (b for b in browsers if b["id"].lower() == pref or b["bundle_id"].lower() == pref),
            None,
        )
    if picked is None:
        picked = cat["default_browser"]
    if picked is None:
        picked = {
            "id": "safari",
            "short_label": "Safari",
            "name": "Safari",
            "bundle_id": "com.apple.Safari",
            "family": "safari",
            "app_path": "/Applications/Safari.app",
            "is_default": True,
        }
    return {
        "preferred": pref or "auto",
        "effective": picked,
        "default_browser": cat["default_browser"],
        "browsers": browsers,
    }


_QUARTZ_LIBS_LOCK = threading.Lock()
_QUARTZ_LIBS: tuple[Any, Any] | None = None


def _query_sparemonitor_quartz_window_bounds(*, target_width_hint: float = 0.0) -> dict[str, float] | None:
    """Read SpareMonitor's live on-screen window bounds in Quartz top-left coordinates via stdlib ctypes."""
    import ctypes
    import sys

    if sys.platform != "darwin":
        return None

    global _QUARTZ_LIBS
    try:
        with _QUARTZ_LIBS_LOCK:
            if _QUARTZ_LIBS is None:
                cf = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
                cg = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
                cf.CFArrayGetCount.argtypes = [ctypes.c_void_p]
                cf.CFArrayGetCount.restype = ctypes.c_long
                cf.CFArrayGetValueAtIndex.argtypes = [ctypes.c_void_p, ctypes.c_long]
                cf.CFArrayGetValueAtIndex.restype = ctypes.c_void_p
                cf.CFDictionaryGetValue.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
                cf.CFDictionaryGetValue.restype = ctypes.c_void_p
                cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
                cf.CFStringCreateWithCString.restype = ctypes.c_void_p
                cf.CFStringGetCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32]
                cf.CFStringGetCString.restype = ctypes.c_bool
                cf.CFNumberGetValue.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
                cf.CFNumberGetValue.restype = ctypes.c_bool
                cf.CFRelease.argtypes = [ctypes.c_void_p]
                cg.CGWindowListCopyWindowInfo.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
                cg.CGWindowListCopyWindowInfo.restype = ctypes.c_void_p
                _QUARTZ_LIBS = (cf, cg)
            cf, cg = _QUARTZ_LIBS

        class _CGPoint(ctypes.Structure):
            _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]

        class _CGSize(ctypes.Structure):
            _fields_ = [("width", ctypes.c_double), ("height", ctypes.c_double)]

        class _CGRect(ctypes.Structure):
            _fields_ = [("origin", _CGPoint), ("size", _CGSize)]

        cg.CGRectMakeWithDictionaryRepresentation.argtypes = [ctypes.c_void_p, ctypes.POINTER(_CGRect)]
        cg.CGRectMakeWithDictionaryRepresentation.restype = ctypes.c_bool

        k_utf8 = 0x08000100
        k_owner = cf.CFStringCreateWithCString(None, b"kCGWindowOwnerName", k_utf8)
        k_layer = cf.CFStringCreateWithCString(None, b"kCGWindowLayer", k_utf8)
        k_bounds = cf.CFStringCreateWithCString(None, b"kCGWindowBounds", k_utf8)
        arr = cg.CGWindowListCopyWindowInfo(1 | 16, 0)
        candidates: list[dict[str, float]] = []
        if arr:
            buf = ctypes.create_string_buffer(256)
            for idx in range(cf.CFArrayGetCount(arr)):
                d = cf.CFArrayGetValueAtIndex(arr, idx)
                ov = cf.CFDictionaryGetValue(d, k_owner)
                if not ov or not cf.CFStringGetCString(ov, buf, 256, k_utf8):
                    continue
                owner = buf.value.decode("utf-8", "replace").lower()
                if "sparemonitor" not in owner and "mindboard" not in owner:
                    continue
                lv = cf.CFDictionaryGetValue(d, k_layer)
                layer = ctypes.c_int(0)
                if lv:
                    cf.CFNumberGetValue(lv, 9, ctypes.byref(layer))
                if layer.value != 0:
                    continue
                bv = cf.CFDictionaryGetValue(d, k_bounds)
                rect = _CGRect()
                if bv and cg.CGRectMakeWithDictionaryRepresentation(bv, ctypes.byref(rect)):
                    if rect.size.width >= 320 and rect.size.height >= 260:
                        candidates.append(
                            {
                                "x": float(rect.origin.x),
                                "y": float(rect.origin.y),
                                "width": float(rect.size.width),
                                "height": float(rect.size.height),
                            }
                        )
            cf.CFRelease(arr)
        cf.CFRelease(k_owner)
        cf.CFRelease(k_layer)
        cf.CFRelease(k_bounds)
        if not candidates:
            return None
        if target_width_hint > 200:
            candidates.sort(key=lambda w: abs(w["width"] - target_width_hint))
            return candidates[0]
        candidates.sort(key=lambda w: -(w["width"] * w["height"]))
        return candidates[0]
    except Exception:
        return None


def compute_pane_quartz_bounds(
    pane_rect: dict[str, Any] | None,
    *,
    window_metrics: dict[str, Any] | None = None,
    host_window_bounds: dict[str, float] | None = None,
) -> dict[str, int] | None:
    """Convert SpareMonitor's browser pane DOM rect into global Quartz top-left {left, top, right, bottom}."""
    pr = pane_rect if isinstance(pane_rect, dict) else {}
    wm = window_metrics if isinstance(window_metrics, dict) else {}

    def _num(d: dict[str, Any], key: str, default: float = 0.0) -> float:
        try:
            return float(d.get(key, default))
        except (TypeError, ValueError):
            return default

    dom_x = _num(pr, "left", _num(pr, "x", 0.0))
    dom_y = _num(pr, "top", _num(pr, "y", 0.0))
    dom_w = _num(pr, "width", 0.0)
    dom_h = _num(pr, "height", 0.0)
    detached = bool(pr.get("detached"))

    outer_w = _num(wm, "outerWidth", 0.0)
    inner_w = _num(wm, "innerWidth", 0.0)
    inner_h = _num(wm, "innerHeight", 0.0)
    outer_h = _num(wm, "outerHeight", 0.0)

    win_bounds = host_window_bounds
    if win_bounds is None:
        win_bounds = _query_sparemonitor_quartz_window_bounds(target_width_hint=outer_w or inner_w)

    if win_bounds is not None:
        wx = float(win_bounds["x"])
        wy = float(win_bounds["y"])
        ww = float(win_bounds["width"])
        wh = float(win_bounds["height"])
        if detached or dom_w < 120 or dom_h < 120:
            left = int(round(wx))
            top = int(round(wy))
            width = max(360, int(round(ww)))
            height = max(320, int(round(wh)))
            return {
                "left": left,
                "top": top,
                "right": left + width,
                "bottom": top + height,
                "width": width,
                "height": height,
            }
        chrome_top = max(0.0, wh - inner_h) if (inner_h > 100 and wh >= inner_h) else 0.0
        chrome_left = max(0.0, (ww - inner_w) * 0.5) if (inner_w > 100 and ww >= inner_w) else 0.0
        left = int(round(wx + chrome_left + dom_x))
        top = int(round(wy + chrome_top + dom_y))
        width = max(360, int(round(dom_w)))
        height = max(320, int(round(dom_h)))
        return {
            "left": left,
            "top": top,
            "right": left + width,
            "bottom": top + height,
            "width": width,
            "height": height,
        }

    # Fallback when running inside a regular browser tab without SpareMonitor.app window
    if dom_w >= 120 and dom_h >= 120 and ("screenX" in wm or "screenY" in wm):
        sx = _num(wm, "screenX", 0.0)
        sy = _num(wm, "screenY", 0.0)
        chrome_top = max(0.0, outer_h - inner_h) if (outer_h >= inner_h and inner_h > 0) else 0.0
        left = int(round(sx + dom_x))
        top = int(round(sy + chrome_top + dom_y))
        width = max(360, int(round(dom_w)))
        height = max(320, int(round(dom_h)))
        return {
            "left": left,
            "top": top,
            "right": left + width,
            "bottom": top + height,
            "width": width,
            "height": height,
        }
    return None


def popout_in_external_browser(
    url: str,
    *,
    browser_id: str = "auto",
    pane_rect: dict[str, Any] | None = None,
    window_metrics: dict[str, Any] | None = None,
    host_window_bounds: dict[str, float] | None = None,
    home: Any = None,
    app_dirs: list[Any] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Open `url` in a new window of the user's main browser sized & positioned over SpareMonitor's browser pane."""
    import subprocess
    import urllib.parse

    raw = str(url or "").strip()
    if not raw or raw == "about:blank":
        raw = "https://www.google.com"
    elif "://" not in raw and not raw.startswith("/"):
        # Only prepend https:// to bare hostnames (e.g. 'stripe.com/pay'), never to explicit URI schemes like 'javascript:...' or 'data:...'
        scheme_m = re.match(r"^([a-zA-Z][a-zA-Z0-9+.-]*):(.*)$", raw)
        if scheme_m and not re.match(r"^//|^\d+(?:/|$)", scheme_m.group(2)):
            return {"ok": False, "error": "Only http:// and https:// URLs can be popped out into an external browser."}
        raw = "https://" + raw

    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return {"ok": False, "error": "Only http:// and https:// URLs can be popped out into an external browser."}

    resolved = resolve_external_browser(browser_id, home=home, app_dirs=app_dirs)
    target = resolved["effective"]
    bounds = compute_pane_quartz_bounds(
        pane_rect,
        window_metrics=window_metrics,
        host_window_bounds=host_window_bounds,
    )

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "url": raw,
            "browser": target,
            "bounds": bounds,
        }

    bundle_id = str(target.get("bundle_id") or "")
    family = str(target.get("family") or "generic")
    app_path = str(target.get("app_path") or "")

    positioned = False
    if bounds and bundle_id:
        b_args = [
            raw,
            bundle_id,
            str(bounds["left"]),
            str(bounds["top"]),
            str(bounds["right"]),
            str(bounds["bottom"]),
        ]
        script = ""
        if family == "chromium":
            # Set bounds twice so cross-monitor moves (e.g. 1728x1117 laptop -> 2560x1440 upper monitor)
            # move to the target screen first and then expand to full pane height without clamping.
            script = (
                "on run argv\n"
                "  set targetURL to item 1 of argv\n"
                "  set bid to item 2 of argv\n"
                "  set qL to (item 3 of argv) as integer\n"
                "  set qT to (item 4 of argv) as integer\n"
                "  set qR to (item 5 of argv) as integer\n"
                "  set qB to (item 6 of argv) as integer\n"
                "  tell application id bid\n"
                "    set w to make new window\n"
                "    set bounds of w to {qL, qT, qR, qB}\n"
                "    set URL of active tab of w to targetURL\n"
                "    set bounds of w to {qL, qT, qR, qB}\n"
                "    activate\n"
                "  end tell\n"
                "end run\n"
            )
        elif family == "safari":
            script = (
                "on run argv\n"
                "  set targetURL to item 1 of argv\n"
                "  set bid to item 2 of argv\n"
                "  set qL to (item 3 of argv) as integer\n"
                "  set qT to (item 4 of argv) as integer\n"
                "  set qR to (item 5 of argv) as integer\n"
                "  set qB to (item 6 of argv) as integer\n"
                "  tell application id bid\n"
                "    make new document with properties {URL:targetURL}\n"
                "    set bounds of front window to {qL, qT, qR, qB}\n"
                "    set bounds of front window to {qL, qT, qR, qB}\n"
                "    activate\n"
                "  end tell\n"
                "end run\n"
            )
        elif family == "arc":
            script = (
                "on run argv\n"
                "  set targetURL to item 1 of argv\n"
                "  set bid to item 2 of argv\n"
                "  set qL to (item 3 of argv) as integer\n"
                "  set qT to (item 4 of argv) as integer\n"
                "  set qR to (item 5 of argv) as integer\n"
                "  set qB to (item 6 of argv) as integer\n"
                "  tell application id bid\n"
                "    make new window\n"
                "    tell front window to make new tab with properties {URL:targetURL}\n"
                "    try\n"
                "      set bounds of front window to {qL, qT, qR, qB}\n"
                "      set bounds of front window to {qL, qT, qR, qB}\n"
                "    end try\n"
                "    activate\n"
                "  end tell\n"
                "end run\n"
            )

        if script:
            try:
                proc = subprocess.run(
                    ["osascript", "-e", script, *b_args],
                    capture_output=True,
                    text=True,
                    timeout=4.0,
                    check=False,
                )
                if proc.returncode == 0:
                    positioned = True
            except Exception:
                positioned = False

    if not positioned:
        open_cmd = ["open"]
        if app_path:
            open_cmd.extend(["-a", app_path])
        elif bundle_id:
            open_cmd.extend(["-b", bundle_id])
        open_cmd.append(raw)
        try:
            subprocess.run(open_cmd, capture_output=True, text=True, timeout=4.0, check=False)
        except Exception as exc:
            return {"ok": False, "error": f"Failed launching {target.get('name') or 'browser'}: {exc}"}

        # Best-effort System Events window position/size alignment for non-AppleScript browsers (Firefox, Zen, etc.)
        if bounds and bundle_id:
            ax_script = (
                "on run argv\n"
                "  set bid to item 1 of argv\n"
                "  set qL to (item 2 of argv) as integer\n"
                "  set qT to (item 3 of argv) as integer\n"
                "  set qW to (item 4 of argv) as integer\n"
                "  set qH to (item 5 of argv) as integer\n"
                "  delay 0.18\n"
                "  tell application \"System Events\"\n"
                "    set procList to every application process whose bundle identifier is bid\n"
                "    if (count of procList) > 0 then\n"
                "      tell item 1 of procList\n"
                "        if (count of windows) > 0 then\n"
                "          set position of window 1 to {qL, qT}\n"
                "          set size of window 1 to {qW, qH}\n"
                "          set position of window 1 to {qL, qT}\n"
                "        end if\n"
                "      end tell\n"
                "    end if\n"
                "  end tell\n"
                "end run\n"
            )
            try:
                res_ax = subprocess.run(
                    [
                        "osascript",
                        "-e",
                        ax_script,
                        bundle_id,
                        str(bounds["left"]),
                        str(bounds["top"]),
                        str(bounds["width"]),
                        str(bounds["height"]),
                    ],
                    capture_output=True,
                    text=True,
                    timeout=2.5,
                    check=False,
                )
                positioned = res_ax.returncode == 0
            except Exception:
                pass

    return {
        "ok": True,
        "url": raw,
        "browser": target,
        "bounds": bounds,
        "positioned": positioned,
    }


def _inspect_chromium_cookie_metadata(cookie_file: Any) -> dict[str, Any]:
    """Read-only, zero-secret cookie metadata summary (counts & session-presence booleans only).

    NEVER reads cookie values or encrypted blobs, and never touches macOS Keychain.
    Copies Cookies (+ WAL/SHM sidecars if present) to an isolated 0700 temp directory
    so a running Chromium browser is never locked or mutated.
    """
    import shutil as _shutil
    import sqlite3 as _sqlite3
    import tempfile as _tempfile
    from pathlib import Path as _Path

    summary: dict[str, Any] = {
        "active_cookies": 0,
        "gmail_slots": 0,
        "x_multi_account": False,
        "has_x": False,
        "has_reddit": False,
        "has_github": False,
        "has_google": False,
    }
    cpath = _Path(cookie_file)
    if not cpath.exists():
        return summary

    win_epoch_offset = 11_644_473_600.0
    now_unix = time.time()
    try:
        with _tempfile.TemporaryDirectory(prefix="sm-cookie-meta-") as td:
            try:
                os.chmod(td, 0o700)
            except OSError:
                pass
            dst = _Path(td) / "Cookies"
            _shutil.copy2(cpath, dst)
            try:
                os.chmod(dst, 0o600)
            except OSError:
                pass
            for ext in ("-wal", "-shm"):
                side = _Path(f"{cpath}{ext}")
                if side.exists():
                    dst_side = _Path(f"{dst}{ext}")
                    try:
                        _shutil.copy2(side, dst_side)
                        os.chmod(dst_side, 0o600)
                    except OSError:
                        pass
            con = _sqlite3.connect(f"file:{dst}?mode=ro", uri=True, timeout=0.6)
            try:
                cur = con.cursor()
                cols = {r[1] for r in cur.execute("PRAGMA table_info(cookies)").fetchall()}
                where_np = "top_frame_site_key = ''" if "top_frame_site_key" in cols else "1=1"
                active_clause = f"({where_np}) AND (expires_utc = 0 OR (expires_utc / 1000000.0 - ?) > ?)"
                row = cur.execute(
                    f"SELECT COUNT(*) FROM cookies WHERE {active_clause}",
                    (win_epoch_offset, now_unix),
                ).fetchone()
                summary["active_cookies"] = int(row[0] if row else 0)

                gmail_rows = cur.execute(
                    f"""SELECT DISTINCT path FROM cookies
                        WHERE {active_clause}
                          AND host_key = 'mail.google.com'
                          AND path LIKE '/mail/u/%'""",
                    (win_epoch_offset, now_unix),
                ).fetchall()
                slots: set[str] = set()
                for (pth,) in gmail_rows:
                    m = re.match(r"^/mail/u/(\d+)(?:/|$)", str(pth or ""))
                    if m:
                        slots.add(m.group(1))
                summary["gmail_slots"] = len(slots)

                key_rows = cur.execute(
                    f"""SELECT host_key, name FROM cookies
                        WHERE {active_clause}
                          AND host_key IN ('.x.com', 'x.com', '.twitter.com', '.google.com', 'accounts.google.com', '.reddit.com', 'www.reddit.com', '.github.com', 'github.com')""",
                    (win_epoch_offset, now_unix),
                ).fetchall()
                for host_key, name in key_rows:
                    hk = str(host_key or "").lower()
                    nm = str(name or "")
                    if hk in (".x.com", "x.com", ".twitter.com"):
                        if nm == "auth_multi":
                            summary["x_multi_account"] = True
                            summary["has_x"] = True
                        elif nm == "auth_token":
                            summary["has_x"] = True
                    elif hk in (".google.com", "accounts.google.com"):
                        if nm in ("SID", "__Secure-1PSID", "LSID", "__Host-1PLSID"):
                            summary["has_google"] = True
                    elif hk in (".reddit.com", "www.reddit.com"):
                        if nm in ("reddit_session", "token_v2", "session_tracker"):
                            summary["has_reddit"] = True
                    elif hk in (".github.com", "github.com"):
                        if nm in ("user_session", "__Host-user_session_same_site"):
                            summary["has_github"] = True
            finally:
                con.close()
    except Exception:
        pass
    return summary


def list_local_chrome_profiles(home: Any = None) -> list[dict[str, Any]]:
    """Read-only metadata discovery of local Chromium profiles (Vivaldi, Chrome, Arc, Brave, Edge, etc.)."""
    import json as _json
    from pathlib import Path as _Path

    base_home = _Path(home) if home is not None else _Path.home()
    default_bundle = detect_default_browser_bundle_id(home=base_home).lower()
    default_browser_id = _BUNDLE_TO_BROWSER_ID.get(default_bundle, "")

    profiles: list[dict[str, Any]] = []
    for browser_id, label, rel_root in CHROMIUM_BROWSER_SPECS:
        root = base_home / rel_root
        if not root.exists():
            continue
        info_cache: dict[str, dict[str, Any]] = {}
        local_state = root / "Local State"
        if local_state.exists():
            try:
                raw = _json.loads(local_state.read_text(encoding="utf-8", errors="replace"))
                cache = raw.get("profile", {}).get("info_cache", {})
                if isinstance(cache, dict):
                    info_cache = {k: v for k, v in cache.items() if isinstance(v, dict)}
            except Exception:
                info_cache = {}
        candidate_dirs: list[str] = list(info_cache.keys())
        try:
            for child in sorted(root.iterdir()):
                if not child.is_dir():
                    continue
                cname = child.name
                if cname in ("Guest Profile", "System Profile", "Snapshots"):
                    continue
                if cname in candidate_dirs:
                    continue
                if cname == "Default" or cname.startswith("Profile "):
                    if (child / "Cookies").exists() or (child / "Network" / "Cookies").exists():
                        candidate_dirs.append(cname)
        except OSError:
            pass
        if not candidate_dirs:
            candidate_dirs = ["Default"]
        for pdir in candidate_dirs:
            prof_path = root / pdir
            cookie_file = prof_path / "Cookies"
            if not cookie_file.exists():
                cookie_file = prof_path / "Network" / "Cookies"
            if not cookie_file.exists():
                continue
            cookies_mtime = 0.0
            for candidate_f in (cookie_file, _Path(f"{cookie_file}-wal")):
                try:
                    if candidate_f.exists():
                        cookies_mtime = max(cookies_mtime, float(candidate_f.stat().st_mtime))
                except OSError:
                    pass
            meta = info_cache.get(pdir, {})
            raw_name = str(meta.get("name") or "").strip()
            gaia_name = str(meta.get("gaia_name") or "").strip()
            email = str(meta.get("user_name") or "").strip()
            emails: list[str] = []
            if email:
                emails.append(email)
            prefs_path = prof_path / "Preferences"
            if prefs_path.exists():
                try:
                    pdata = _json.loads(prefs_path.read_text(encoding="utf-8", errors="replace"))
                    accts = pdata.get("account_info")
                    if isinstance(accts, list):
                        for item in accts:
                            if isinstance(item, dict):
                                em = str(item.get("email") or "").strip()
                                if em and em.lower() not in {e.lower() for e in emails}:
                                    emails.append(em)
                except Exception:
                    pass
            if not email and emails:
                email = emails[0]
            display = gaia_name or raw_name or pdir
            try:
                active_time = float(meta.get("active_time") or 0.0)
            except (TypeError, ValueError):
                active_time = 0.0
            cmeta = _inspect_chromium_cookie_metadata(cookie_file)
            profiles.append(
                {
                    "id": f"{browser_id}::{pdir}",
                    "browser_id": browser_id,
                    "browser": label,
                    "profile_dir": pdir,
                    "name": display,
                    "profile_label": raw_name or pdir,
                    "email": email,
                    "emails": emails,
                    "active_time": active_time,
                    "cookies_mtime": cookies_mtime,
                    "is_default_browser": bool(default_browser_id and browser_id == default_browser_id),
                    **cmeta,
                }
            )
    profiles.sort(
        key=lambda p: (
            0 if int(p.get("active_cookies") or 0) > 0 else 1,
            0 if (p.get("is_default_browser") and int(p.get("active_cookies") or 0) > 0) else 1,
            -float(p.get("cookies_mtime") or 0.0),
            -int(p.get("active_cookies") or 0),
            -float(p.get("active_time") or 0.0),
            p["name"].lower(),
        )
    )
    return profiles
