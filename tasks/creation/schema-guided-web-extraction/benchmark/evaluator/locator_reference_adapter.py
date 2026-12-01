"""Resolve public trace locators without changing the submitted trace.

The interface lets a trace locator identify the actual affected source path, the
control that was operated, a record identity or a patch sequence. The validator
compares locators with its canonical source/identity targets (a data page such as
assets/site/pages/<name>-2.json, or a descriptive control name). This module makes
two further reference forms comparable when they resolve in the active, immutable
case assets:

- the control operated in the active entry page, written as the page path followed
  by that control's DOM id selector (`#id`, `tag#id`, `[id="id"]`) or its complete
  CSS path, for a set_mode/load_more event that carries the step's state and a
  screenshot; and
- an exact source row (`<file>.ndjson#line=N`, optionally `&sequence=S`) or JSON
  Pointer (`<file>.json#/0/field`).

A bare page path names neither the operated control nor the loaded data, so it is
not resolved. Nothing is added to the trace: no action, state or observation.
"""
import json
import re
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote


VOID = set('area base br col embed hr img input link meta param source track wbr'.split())


class Controls(HTMLParser):
    def __init__(self):
        super().__init__()
        self.stack = []
        self.counts = [{}]
        self.nodes = {}

    def handle_starttag(self, tag, attrs):
        count = self.counts[-1]
        count[tag] = count.get(tag, 0) + 1
        part = f'{tag}:nth-of-type({count[tag]})'
        path = ' > '.join(self.stack + [part])
        attributes = dict(attrs)
        if attributes.get('id'):
            self.nodes[attributes['id']] = (tag, path)
        if tag not in VOID:
            self.stack.append(part)
            self.counts.append({})

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i].startswith(tag + ':'):
                del self.stack[i:]
                del self.counts[i + 1:]
                break


def _source_fragment(case_dir, locator):
    match = re.fullmatch(r'(assets/[^\s#?]+)#(.+)', unquote(locator))
    if not match:
        return None
    relative, fragment = match.groups()
    path = (case_dir / relative).resolve()
    try:
        path.relative_to((case_dir / 'assets').resolve())
    except ValueError:
        return None
    if not path.is_file() or path.is_symlink():
        return None
    try:
        if path.suffix.lower() in ('.ndjson', '.jsonl'):
            line = re.fullmatch(r'(?:line=|/line/)([1-9][0-9]*)(?:&sequence=([0-9]+))?', fragment)
            if not line:
                return None
            rows = path.read_text(encoding='utf-8').splitlines()
            node = json.loads(rows[int(line[1]) - 1])
            if line[2] is not None and (not isinstance(node, dict) or node.get('sequence') != int(line[2])):
                return None
        elif path.suffix.lower() == '.json' and fragment.startswith('/'):
            node = json.loads(path.read_text(encoding='utf-8'))
            for token in fragment[1:].split('/'):
                token = token.replace('~1', '/').replace('~0', '~')
                node = node[int(token)] if isinstance(node, list) else node[token]
        else:
            return None
    except (OSError, UnicodeError, ValueError, IndexError, KeyError, TypeError):
        return None
    # A whole source or collection cannot stand for all its entities. Only an
    # explicitly addressed row/object or scalar is eligible for dereferencing.
    if isinstance(node, dict):
        scalar = {k: v for k, v in node.items() if isinstance(v, (str, int, float, bool)) or v is None}
    elif isinstance(node, (str, int, float, bool)) or node is None:
        scalar = node
    else:
        return None
    return {'source': relative, 'fragment': fragment, 'resolved': scalar}


def _control_reference(case_dir, locator, entry, control_id):
    if not isinstance(control_id, str) or not control_id:
        return False
    # The source may be written case-relative or relative to assets/site.
    variants = [entry]
    if entry.startswith('assets/site/'):
        variants.append(entry[len('assets/site/'):])
    selector = None
    for variant in variants:
        if locator.startswith(variant):
            rest = locator[len(variant):].strip()
            if rest.startswith('::'):
                rest = rest[2:].strip()
            elif rest.startswith('#'):
                rest = rest[1:].strip()
            selector = rest
            break
    if not selector:
        return False
    path = (case_dir / entry).resolve()
    try:
        path.relative_to((case_dir / 'assets').resolve())
        parser = Controls()
        parser.feed(path.read_text(encoding='utf-8'))
        tag, absolute = parser.nodes[control_id]
    except (OSError, UnicodeError, ValueError, KeyError):
        return False
    # Support the exact DOM ID selectors and the browser's complete CSS path;
    # an unrelated selector or another control cannot acquire this binding.
    accepted = {control_id, '#' + control_id, tag + '#' + control_id, absolute}
    for quote in ('"', "'"):
        attr = '[id=' + quote + control_id + quote + ']'
        accepted.update((attr, tag + attr))
    return selector in accepted


def normalize_events(case_dir, events, state_steps, control_ids):
    """Return a private comparison view and an exact original-reference audit."""
    case_dir = Path(case_dir).resolve()
    entry = state_steps[0]['target'] if state_steps else None
    next_control, mode_control = control_ids or (None, None)
    bindings, normalized = [], []
    for index, event in enumerate(events):
        if not isinstance(event, dict) or not isinstance(event.get('locator'), str):
            normalized.append(event)
            continue
        original = event['locator']
        references = []
        row = _source_fragment(case_dir, original)
        if row is not None:
            references.append(row)
        for step in state_steps:
            if step['action'] not in ('load_more', 'set_mode'):
                continue
            if event.get('action') != step['action'] or event.get('state') != step['state'] or not event.get('screenshot'):
                continue
            control = next_control if step['action'] == 'load_more' else mode_control
            if _control_reference(case_dir, original, entry, control):
                references.append({'source': entry, 'control_id': control, 'state': step['state'], 'canonical_target': step['target']})
        value = dict(event)
        if references:
            value['locator'] = original + ' [resolved active-case references: ' + json.dumps(references, ensure_ascii=False, sort_keys=True) + ']'
            bindings.append({'event_index': index, 'action_id': event.get('action_id'), 'original_locator': original, 'references': references})
        normalized.append(value)
    return normalized, bindings
