"""Find and fill the fields of an application form. Shared by every platform with normal HTML forms.

Typical use inside `PlatformBot.complete_application`, once the form has rendered:

    fields = scan_fields(form)
    error = answer_fields(form, fields, self.answer_fn, job_meta, qa)
"""

from __future__ import annotations

import re
import threading
from typing import Any

from playwright.sync_api import Locator

from src.bot_common import AnswerFn
from src.gemini_ai import ScreeningDecision

_SCAN_FIELDS_JS = """(root) => {
                const isVisible = (el) => {
                    if (!el) return false;
                    const style = window.getComputedStyle(el);
                    if (style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity || '1') <= 0.05) {
                        return false;
                    }
                    const rect = el.getBoundingClientRect();
                    return rect.width > 0 && rect.height > 0;
                };

                const clean = (s) => (s || '').replace(/\\s+/g, ' ').trim();

                const getLabelFor = (el) => {
                    // Set by a platform's prepare_form when the page does not link the question.
                    if (el.dataset.botQuestion) return clean(el.dataset.botQuestion);
                    if (el.id) {
                        const lbl = root.querySelector(`label[for="${CSS.escape(el.id)}"]`);
                        if (lbl) return clean(lbl.textContent);
                    }
                    const wrapLabel = el.closest('label');
                    if (wrapLabel) return clean(wrapLabel.textContent);
                    if (el.getAttribute('aria-label')) return clean(el.getAttribute('aria-label'));
                    const fieldWrap = el.closest('fieldset, [data-test*="field"], .field, .form-group, div');
                    if (fieldWrap) {
                        const lbl = fieldWrap.querySelector('legend, label, .label, [class*="label"]');
                        if (lbl && !lbl.contains(el)) return clean(lbl.textContent);
                    }
                    const prev = el.previousElementSibling;
                    if (prev) return clean(prev.textContent);
                    return clean(el.getAttribute('placeholder') || el.getAttribute('name') || '');
                };

                const isRequired = (el, labelText) => {
                    if (el.required || el.getAttribute('aria-required') === 'true' || el.getAttribute('data-required') === 'true') {
                        return true;
                    }
                    const txt = (labelText || '').toLowerCase();
                    if (txt.includes('optional')) return false;
                    if (txt.includes('*') || txt.includes('(required)') || txt.endsWith(' required')) return true;
                    const fieldWrap = el.closest('fieldset, [data-test*="field"], .field, .form-group');
                    if (fieldWrap) {
                        const lbl = fieldWrap.querySelector('legend, label, .label, [class*="label"]');
                        const lt = clean(lbl ? lbl.textContent : '').toLowerCase();
                        if (lt.includes('optional')) return false;
                        if (lt.includes('*') || lt.includes('(required)')) return true;
                    }
                    return false;
                };

                const fields = [];
                const seenRadioGroups = new Set();
                const seenCheckboxGroups = new Set();

                // Assign stable temp marker so Python can locate exact elements reliably
                let counter = 0;
                const tagEl = (el) => {
                    const id = `wf_f_${counter++}`;
                    el.setAttribute('data-wf-idx', id);
                    return id;
                };

                const nodes = root.querySelectorAll('input, textarea, select');
                for (const el of nodes) {
                    if (el.disabled || el.hasAttribute('data-bot-ignore')) continue;
                    const tag = el.tagName.toLowerCase();
                    const type = (el.getAttribute('type') || '').toLowerCase();
                    if (type === 'hidden' || type === 'submit' || type === 'button' || type === 'file') continue;

                    if (tag === 'input' && type === 'radio') {
                        const groupKey = el.name || el.dataset.botGroup || `radio_${counter}`;
                        if (seenRadioGroups.has(groupKey)) continue;
                        seenRadioGroups.add(groupKey);

                        const groupInputs = Array.from(
                            el.name
                                ? root.querySelectorAll(`input[type="radio"][name="${CSS.escape(el.name)}"]`)
                                : [el]
                        ).filter((r) => !r.disabled);

                        const fieldset = el.closest('fieldset, [role="radiogroup"], [data-test*="field"], .field, .form-group');
                        let qLabel = '';
                        if (fieldset) {
                            const legend = fieldset.querySelector('legend, .question, [class*="question"], [class*="label"]');
                            if (legend) qLabel = clean(legend.textContent);
                        }
                        if (el.dataset.botQuestion) qLabel = clean(el.dataset.botQuestion);
                        if (!qLabel) qLabel = clean(el.name || 'Choose an option');

                        const options = [];
                        let alreadySelected = false;
                        for (const r of groupInputs) {
                            if (r.checked) alreadySelected = true;
                            const lbl = (r.id
                                ? root.querySelector(`label[for="${CSS.escape(r.id)}"]`)
                                : null) || r.closest('label');
                            const optText = clean(r.dataset.botOption || (lbl ? lbl.textContent : r.value));
                            if (!optText) continue;
                            const optIdx = tagEl(r);
                            options.push({ text: optText, value: r.value || '', idx: optIdx });
                        }
                        const isInvalid = (el) => {
                            try {
                                return el.getAttribute('aria-invalid') === 'true'
                                    || (typeof el.matches === 'function' && el.matches(':invalid'));
                            } catch (_) {
                                return false;
                            }
                        };
                        if (options.length > 0 && !alreadySelected) {
                            fields.push({
                                kind: 'radio',
                                label: qLabel,
                                placeholder: '',
                                name: el.name || '',
                                id: el.id || '',
                                required: groupInputs.some((r) => isRequired(r, qLabel)),
                                invalid: groupInputs.some((r) => isInvalid(r)),
                                value: '',
                                options,
                            });
                        }
                        continue;
                    }

                    if (tag === 'input' && type === 'checkbox') {
                        const groupKey = el.dataset.botGroup || el.name || `cb_${counter}`;
                        if (seenCheckboxGroups.has(groupKey)) continue;
                        seenCheckboxGroups.add(groupKey);

                        const groupInputs = Array.from(
                            el.dataset.botGroup
                                ? root.querySelectorAll(`input[type="checkbox"][data-bot-group="${el.dataset.botGroup}"]`)
                                : el.name
                                ? root.querySelectorAll(`input[type="checkbox"][name="${CSS.escape(el.name)}"]`)
                                : [el]
                        ).filter((c) => !c.disabled);

                        const fieldset = el.closest('fieldset, [role="group"], [data-test*="field"], .field, .form-group');
                        let qLabel = '';
                        if (fieldset) {
                            const legend = fieldset.querySelector('legend, .question, [class*="question"], [class*="label"]');
                            if (legend) qLabel = clean(legend.textContent);
                        }
                        if (el.dataset.botQuestion) qLabel = clean(el.dataset.botQuestion);
                        if (!qLabel) qLabel = getLabelFor(el);

                        const options = [];
                        let anyChecked = false;
                        for (const c of groupInputs) {
                            if (c.checked) anyChecked = true;
                            const lbl = c.id
                                ? root.querySelector(`label[for="${CSS.escape(c.id)}"]`)
                                : c.closest('label');
                            const optText = clean(c.dataset.botOption || (lbl ? lbl.textContent : c.value)) || 'Yes';
                            const optIdx = tagEl(c);
                            options.push({ text: optText, idx: optIdx });
                        }
                        if (options.length > 0 && !anyChecked) {
                            fields.push({
                                kind: 'checkbox',
                                label: qLabel,
                                placeholder: '',
                                name: el.name || '',
                                id: el.id || '',
                                required: groupInputs.some((c) => isRequired(c, qLabel)),
                                invalid: groupInputs.some((c) => {
                                    try {
                                        return c.getAttribute('aria-invalid') === 'true'
                                            || (typeof c.matches === 'function' && c.matches(':invalid'));
                                    } catch (_) {
                                        return false;
                                    }
                                }),
                                value: '',
                                options,
                            });
                        }
                        continue;
                    }

                    if (!isVisible(el)) continue;

                    const label = getLabelFor(el);
                    const required = isRequired(el, label);
                    const idx = tagEl(el);
                    const role = (el.getAttribute('role') || '').toLowerCase();
                    const ariaAutocomplete = (el.getAttribute('aria-autocomplete') || '').toLowerCase();
                    const selectCtrl = el.closest(
                        '[class*="select__control" i], [class*="-control"], [class*="select" i], [role="combobox"], [data-test*="select" i]'
                    );
                    const isSelectInput = Boolean(
                        /^react-select/i.test(el.id || '') ||
                        role === 'combobox' ||
                        ariaAutocomplete === 'list' ||
                        el.hasAttribute('aria-controls') ||
                        (tag === 'input' && type === 'text' && selectCtrl)
                    );
                    const containerText = selectCtrl ? clean(selectCtrl.textContent).slice(0, 140) : '';

                    const isFieldInvalid = (() => {
                        try {
                            return el.getAttribute('aria-invalid') === 'true'
                                || Boolean(el.dataset.botError)
                                || (typeof el.matches === 'function' && el.matches(':invalid'));
                        } catch (_) {
                            return false;
                        }
                    })();
                    const error = clean(el.dataset.botError);

                    if (tag === 'select') {
                        const opts = Array.from(el.options)
                            .map((o) => clean(o.textContent))
                            .filter((t) => t && !/^select|^choose|^--/i.test(t));
                        fields.push({
                            kind: 'select',
                            idx,
                            label,
                            placeholder: '',
                            name: el.name || '',
                            id: el.id || '',
                            required,
                            invalid: isFieldInvalid,
                            error,
                            value: el.value || '',
                            options: opts.map((t) => ({ text: t, idx })),
                            isSelectInput: true,
                            containerText,
                        });
                    } else if (tag === 'textarea') {
                        fields.push({
                            kind: 'textarea',
                            idx,
                            label,
                            placeholder: el.getAttribute('placeholder') || '',
                            name: el.name || '',
                            id: el.id || '',
                            required,
                            invalid: isFieldInvalid,
                            error,
                            value: clean(el.value || ''),
                            options: [],
                            isSelectInput: false,
                            containerText: '',
                        });
                    } else {
                        const inputMode = (el.getAttribute('inputmode') || '').toLowerCase();
                        const kind = (type === 'number' || inputMode === 'numeric' || inputMode === 'decimal')
                            ? 'number'
                            : 'text';
                        fields.push({
                            kind,
                            idx,
                            label,
                            placeholder: el.getAttribute('placeholder') || '',
                            name: el.name || '',
                            id: el.id || '',
                            required,
                            invalid: isFieldInvalid,
                            error,
                            value: clean(el.value || ''),
                            options: [],
                            isSelectInput,
                            containerText,
                        });
                    }
                }
                return fields;
            }"""


# Marks up what `scan_fields` cannot work out alone. Only `complete_form` uses this.
_LABEL_FIELDS_JS = """(form) => {
  const FIELD = 'input:not([type=hidden]):not([type=file]):not([type=submit]), textarea, select';
  const clean = (s) => (s || '').replace(/\\s+/g, ' ').trim();
  const text = (el) => (el ? clean(el.innerText ?? el.textContent) : '');
  const ariaName = (el) => {
    const ids = (el.getAttribute('aria-labelledby') || '').split(/\\s+/).filter(Boolean);
    return clean(ids.map((id) => text(document.getElementById(id))).join(' '))
      || clean(el.getAttribute('aria-label'));
  };
  const ownLabel = (el) =>
    text(el.id ? form.querySelector(`label[for="${CSS.escape(el.id)}"]`) : null) || text(el.closest('label'));
  // Nearest text above an element that does not belong to another field.
  const textBefore = (el) => {
    for (let node = el; node && node !== form; node = node.parentElement) {
      const parts = [];
      for (let prev = node.previousSibling; prev; prev = prev.previousSibling) {
        if (prev.nodeType === 1 && (prev.matches(FIELD) || prev.querySelector(FIELD))) break;
        const value = prev.nodeType === 1 ? text(prev) : clean(prev.textContent);
        if (value) parts.unshift(value);
      }
      if (parts.length) return clean(parts.join(' '));
    }
    return '';
  };

  const fields = Array.from(form.querySelectorAll(FIELD));
  let groups = 0;
  for (const el of fields) {
    const isRadio = el.type === 'radio';
    if (!isRadio && el.type !== 'checkbox') {
      if (!ownLabel(el) && !ariaName(el)) {
        const question = textBefore(el);
        if (question) el.dataset.botQuestion = question;
      }
      continue;
    }
    if (el.dataset.botGroup) continue;
    let box = el.closest('fieldset, [role="radiogroup"], [role="group"]');
    let members = box ? Array.from(box.querySelectorAll(`input[type=${el.type}]`)) : [el];
    if (isRadio && el.name) members = fields.filter((f) => f.type === 'radio' && f.name === el.name);
    if (!box || !members.every((m) => box.contains(m))) {
      box = el.parentElement;
      while (box !== form && !members.every((m) => box.contains(m))) box = box.parentElement;
    }
    groups += 1;
    const legend = box === form ? '' : text(box.querySelector('legend')) || ariaName(box);
    const alone = !isRadio && members.length === 1;
    for (const member of members) {
      const parentText = text(member.parentElement);
      const safeParent = (!legend || !parentText.includes(legend)) ? parentText : '';
      const rawOption = ownLabel(member) || ariaName(member) || text(member.nextElementSibling)
        || safeParent || clean(member.value);
      member.dataset.botGroup = String(groups);
      const question = alone ? (ownLabel(member) || ariaName(member) || text(member.nextElementSibling) || parentText) : (legend || textBefore(box === form ? el : box));
      if (question) member.dataset.botQuestion = question;
      const option = alone ? 'Yes' : rawOption;
      if (option && option !== question) member.dataset.botOption = option;
    }
  }
  // A single optional tick box ("send me updates") is left alone unless the form asks for it.
  for (const el of fields.filter((f) => f.type === 'checkbox')) {
    const alone = fields.filter((f) => f.type === 'checkbox' && f.dataset.botGroup === el.dataset.botGroup).length === 1;
    const required = el.required || el.getAttribute('aria-required') === 'true'
      || /\\*|\\brequired\\b/i.test(el.dataset.botQuestion || '')
      || el.dataset.botError || el.getAttribute('aria-invalid') === 'true';
    el.toggleAttribute('data-bot-ignore', alone && !required);
  }
  return fields.map((f) => f.id || f.name || f.type);
}"""

# Finds the field each new message belongs to: the closest one above it in the same block.
_MARK_ERRORS_JS = """([form, lines]) => {
  const FIELD = 'input:not([type=hidden]):not([type=file]):not([type=submit]), textarea, select';
  const clean = (s) => (s || '').replace(/\\s+/g, ' ').trim();
  form.querySelectorAll('[data-bot-error]').forEach((el) => el.removeAttribute('data-bot-error'));
  const elements = Array.from(form.querySelectorAll('*')).filter((el) => el.innerText);
  for (const line of lines) {
    const matches = elements.filter((el) => clean(el.innerText) === line
      && !Array.from(el.children).some((child) => clean(child.innerText) === line));
    for (const message of matches) {
      let block = message.parentElement;
      while (block && block !== form && !block.querySelector(FIELD)) block = block.parentElement;
      if (!block || block === form) continue;
      const inside = Array.from(block.querySelectorAll(FIELD));
      const above = inside.filter(
        (el) => el.compareDocumentPosition(message) & Node.DOCUMENT_POSITION_FOLLOWING
      );
      (above.pop() || inside[0]).dataset.botError = line;
    }
  }
}"""

# Character counters such as "8/100" also change when a box is filled in.
_COUNTER_RE = re.compile(r"^\W*\d+\s*(?:/|of)\s*\d+")


def label_fields(root: Locator) -> list[str]:
    """Attach question and choice text to fields whose labels are empty. Returns the field ids."""
    return root.evaluate(_LABEL_FIELDS_JS)


def new_messages(before: str, after: str) -> list[str]:
    """Lines that appeared in the form's text, such as "This field is required"."""
    old = {" ".join(line.split()) for line in before.splitlines()}
    lines = dict.fromkeys(" ".join(line.split()) for line in after.splitlines())
    return [
        line
        for line in lines
        if line not in old and re.search(r"[^\W\d]", line) and not _COUNTER_RE.match(line)
    ]


def mark_errors(root: Locator, messages: list[str]) -> None:
    """Mark the fields these messages are about, so `scan_fields` reports them as invalid."""
    root.evaluate("(form, lines) => (" + _MARK_ERRORS_JS + ")([form, lines])", messages)


def scan_fields(root: Locator) -> list[dict[str, Any]]:
    """Describe the form's unanswered radio and checkbox groups, and its visible inputs.

    Each field has `kind` (radio, checkbox, select, textarea, number, text), `label`, `required`,
    `invalid`, `value`, and `options`. File inputs, hidden inputs, and disabled inputs are left out.
    """
    return root.evaluate(_SCAN_FIELDS_JS)


def field_locator(root: Locator, idx: str) -> Locator:
    return root.locator(f"[data-wf-idx='{idx}']").first


def answer_fields(
    root: Locator,
    fields: list[dict[str, Any]],
    answer_fn: AnswerFn,
    job_meta: dict[str, Any],
    qa: list[dict[str, str]],
    *,
    stop_event: threading.Event | None = None,
) -> str | None:
    """Answer every field that is still empty or invalid, adding each answer to `qa`.

    Returns None on success, or a note that `ApplyResult.from_note` understands.
    """
    for field in fields:
        if stop_event is not None and stop_event.is_set():
            return "Stopped by user."
        value = field["value"]
        if field["kind"] == "select" and re.match(r"select|choose|--", value, re.IGNORECASE):
            value = ""  # The placeholder choice.
        if field["kind"] not in {"radio", "checkbox"} and value and not field["invalid"]:
            continue  # Keep what the site pre-filled from the user's profile.
        label = field["label"] or field["placeholder"]
        question = label or "Please answer this application question."
        if field.get("error"):
            question += f'\n(The form did not accept "{value}". Its message: {field["error"]})'
        raw_options = [option["text"] for option in field["options"]]
        if len(raw_options) == 1 and raw_options[0].strip().lower() == label.strip().lower():
            raw_options = []
        decision = answer_fn(
            question,
            raw_options or None,
            field["kind"],
            job_meta,
            qa,
        )
        try:
            fill_field(root, field, decision)
            if field["kind"] == "text" and field["isSelectInput"]:
                _pick_suggestion(root, decision.answer)
        except Exception as exc:  # noqa: BLE001
            return f"Could not fill field '{label}': {exc}"
        entry = {
            "question": label or field["kind"],
            "answer": decision.answer,
            "source": decision.source,
            "reasoning": decision.reasoning,
        }
        # A corrected answer replaces the one the form rejected.
        qa[:] = [old for old in qa if not (field.get("error") and old["question"] == entry["question"])]
        qa.append(entry)
    return None


def _pick_suggestion(root: Locator, answer: str) -> None:
    """Search-as-you-type boxes only count once a suggestion from their list is chosen."""
    options = root.page.locator("[role='option']").filter(visible=True)
    try:
        options.first.wait_for(timeout=3_000)
    except Exception:  # noqa: BLE001
        return  # A plain text box after all.
    first_word = re.split(r"[\s,]", answer.strip())[0]
    match = options.filter(has_text=first_word) if first_word else options
    (match if match.count() else options).first.click(timeout=3_000)


def fill_field(root: Locator, field: dict[str, Any], decision: ScreeningDecision) -> None:
    """Put an answer into one scanned field. Raises if the page refuses it."""
    kind = field["kind"]
    options: list[dict[str, str]] = field["options"]
    chosen = decision.selected_options or [decision.answer]

    if kind in {"radio", "checkbox"} and options:
        targets = {text.strip().lower() for text in chosen if text and text.strip()}
        matches = [o for o in options if o["text"].strip().lower() in targets] or options[:1]
        for option in matches[:1] if kind == "radio" else matches:
            click_input_or_label(field_locator(root, option["idx"]))
    elif kind == "select":
        select = field_locator(root, field["idx"])
        try:
            select.select_option(label=chosen[0])
        except Exception:  # noqa: BLE001
            if options:
                select.select_option(label=options[0]["text"])
    else:
        field_locator(root, field["idx"]).fill(decision.answer, timeout=5_000)


def click_input_or_label(input_loc: Locator) -> None:
    try:
        input_loc.check(timeout=2_500, force=True)
        return
    except Exception:  # noqa: BLE001
        pass

    # Custom-styled Wellfound radios/checkboxes (e.g. qualification.location.action)
    # often position the native <input> outside the viewport while keeping the <label> visible.
    input_loc.evaluate(
        """(el) => {
            if (el.id) {
                const lbl = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
                if (lbl) {
                    lbl.scrollIntoView({ block: 'center' });
                    lbl.click();
                    if (el.checked) return;
                }
            }
            const wrap = el.closest('label');
            if (wrap) {
                wrap.scrollIntoView({ block: 'center' });
                wrap.click();
                if (el.checked) return;
            }
            el.click();
        }"""
    )
