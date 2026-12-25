"""Bounded source and loose Git object reads for Dreamer. Never executes Git."""
import difflib
import hashlib
import re
import stat
import zlib
from dataclasses import dataclass

from .facts import unsafe_fact

_SOURCE_LIMIT = 256000
_OBJECT_LIMIT = 2 * 1024 * 1024
_OID = re.compile(r'[0-9a-fA-F]{40}|[0-9a-fA-F]{64}')
_PRIVATE = re.compile(r'\[private\]|-----BEGIN [^-\n]*PRIVATE KEY-----|'
                      r'''\b(?:password|passwd|secret|token)\b['"\s]*[:=]\s*["'][^"'\n]+''', re.I)


def _read(path, limit, *, git=False):
    if path is None:
        return None
    try:
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 1024
                or (not git and info.st_nlink > 1)):
            return None
        with path.open('rb') as handle:
            return handle.read(limit + 1)
    except OSError:
        return None


def _decode(raw):
    if raw is not None and b'\0' not in raw:
        try:
            return raw.decode('utf-8-sig').replace('\r\n', '\n')
        except UnicodeError:
            pass
    return None


def _private(text):
    return unsafe_fact(text) or bool(_PRIVATE.search(text))


def read_source(path, limit=96000):
    raw = _read(path, limit)
    return _decode(raw[:limit]) if raw is not None else None


@dataclass(frozen=True)
class Source:
    status: str
    content: str | None = None
    digest: str | None = None
    truncated: bool = False


def snapshot(root, rel, resolve):
    path = resolve(root, rel)
    if path is not None:
        try:
            path.lstat()
        except FileNotFoundError:
            return Source('missing', digest='missing')
        except OSError:
            return Source('unavailable')
    raw = _read(path, _SOURCE_LIMIT)
    if raw is None:
        return Source('unavailable')
    truncated = len(raw) > _SOURCE_LIMIT
    content = _decode(raw[:_SOURCE_LIMIT])
    if content is None or _private(content):
        return Source('unavailable')
    digest = None if truncated else hashlib.sha256(raw).hexdigest()
    return Source('current', content, digest, truncated)


class GitEvidence:
    def __init__(self, root, resolve):
        self.root, self.resolve = root, resolve
        self.head = self._head()
        self._commits = {}

    def _read(self, rel, limit):
        raw = _read(self.resolve(self.root, '.git/' + rel, git=True), limit, git=True)
        return raw if raw is not None and len(raw) <= limit else b''

    def _head(self):
        value = self._read('HEAD', 512).decode('ascii', 'replace').strip()
        if value.startswith('ref: refs/'):
            ref = value[5:]
            if self.resolve(self.root, '.git/' + ref, git=True) is None:
                return None
            value = self._read(ref, 512).decode('ascii', 'replace').strip()
            if not value:
                for line in self._read('packed-refs', _OBJECT_LIMIT).decode('ascii', 'replace').splitlines():
                    oid, _, name = line.partition(' ')
                    if name == ref:
                        value = oid
                        break
        return value.lower() if _OID.fullmatch(value) else None

    def _object(self, oid, kind):
        if not oid or not _OID.fullmatch(oid):
            return None
        raw = self._read(f'objects/{oid[:2]}/{oid[2:]}', _OBJECT_LIMIT)
        if not raw:
            return None
        try:
            decoder = zlib.decompressobj()
            data = decoder.decompress(raw, _OBJECT_LIMIT + 1)
        except zlib.error:
            return None
        if len(data) > _OBJECT_LIMIT or not decoder.eof or decoder.unused_data:
            return None
        header, _, body = data.partition(b'\0')
        if header != f'{kind} {len(body)}'.encode('ascii'):
            return None
        digest = hashlib.sha1 if len(oid) == 40 else hashlib.sha256
        return body if digest(data).hexdigest() == oid else None

    def commit(self, oid):
        if oid not in self._commits:
            value = _decode(self._object(oid, 'commit')) or ''
            headers, _, message = value.partition('\n\n')
            tree = next((line[5:] for line in headers.splitlines() if line.startswith('tree ')), None)
            parent = next((line[7:] for line in headers.splitlines() if line.startswith('parent ')), None)
            subject = next(iter(message.splitlines()), '')
            self._commits[oid] = (tree, parent, '' if _private(subject) else subject[:240])
        return self._commits[oid]

    def blob(self, oid, rel):
        tree, _, _ = self.commit(oid)
        parts = rel.split('/')
        for index, name in enumerate(parts):
            if not tree or not oid:
                return 'unavailable', None
            entries = self._object(tree, 'tree')
            if entries is None:
                return 'unavailable', None
            mode, tree = _tree_entry(entries, name.encode('utf-8'), len(oid) // 2)
            if tree is None:
                return 'absent', None
            if index < len(parts) - 1 and mode != b'40000':
                return 'unavailable', None
        if mode not in (b'100644', b'100755'):
            return 'unavailable', None
        raw = self._object(tree, 'blob')
        content = _decode(raw) if raw is not None and len(raw) <= _SOURCE_LIMIT else None
        return ('text', content) if content is not None and not _private(content) else ('unavailable', None)

    def context(self, rel, source, previous_head):
        _, parent, subject = self.commit(self.head)
        base_status, base = self.blob(self.head, rel)
        baseline = previous_head if previous_head and previous_head != self.head else parent
        old_status, old = self.blob(baseline, rel)
        current = source.content if source.status == 'current' else None
        context = {'head': self.head, 'commit_subject': subject, 'head_blob': base_status}
        if base_status == 'text' and source.status == 'missing':
            context['status'] = 'deleted'
            context['diff'] = _diff(base, '', 'HEAD/' + rel, '/dev/null')
        elif base_status == 'text' and current is not None and not source.truncated:
            context['status'] = 'unchanged' if base == current else 'modified'
            context['diff'] = _diff(base, current, 'HEAD/' + rel, 'WORKTREE/' + rel)
        elif base_status == 'absent' and current is not None:
            context['status'] = 'untracked'
        else:
            context['status'] = 'unavailable'
        if old_status in ('text', 'absent') and base_status in ('text', 'absent') and old != base:
            context['baseline'] = baseline
            context['commit_diff'] = _diff(old or '', base or '', 'BASE/' + rel, 'HEAD/' + rel)
        return context


def _tree_entry(entries, name, oid_bytes):
    pos = 0
    while pos < len(entries):
        end = entries.find(b'\0', pos)
        if end < 0 or end + 1 + oid_bytes > len(entries):
            break
        mode, _, entry = entries[pos:end].partition(b' ')
        if entry == name:
            return mode, entries[end + 1:end + 1 + oid_bytes].hex()
        pos = end + 1 + oid_bytes
    return None, None


def _diff(before, after, old_path, new_path):
    if before == after:
        return ''
    # Cap both the matching cost and the text sent to the reviewer.
    chunks = difflib.unified_diff(before.splitlines()[:3000], after.splitlines()[:3000],
                                  fromfile=old_path, tofile=new_path, n=3, lineterm='')
    size, output = 0, []
    for line in chunks:
        output.append(line[:12000 - size])
        size += len(line) + 1
        if size >= 12000:
            break
    return '\n'.join(output)


def excerpt(source, needles, start=None):
    lines = (source.content or '').splitlines()
    if start is not None:
        indexes = range(start - 1, min(len(lines), start + 79))
    else:
        hits = [i for i, line in enumerate(lines) if any(needle in line for needle in needles)]
        indexes = sorted({i for hit in hits[:4]
                          for i in range(max(0, hit - 8), min(len(lines), hit + 24))})
        if not indexes:
            indexes = range(min(len(lines), 80))
    output, length = [], 0
    for i in indexes:
        line = f'{i + 1}: {lines[i]}'[:1000]
        if length + len(line) > 7000:
            break
        output.append(line)
        length += len(line) + 1
    return '\n'.join(output), len(lines)


def collect(git, paths, sources, names, previous_head):
    evidence = []
    for rel in paths:
        source = sources[rel]
        sample, lines = excerpt(source, names)
        evidence.append({'path': rel, 'source_status': source.status, 'source_excerpt': sample,
                         'lines_available': lines, 'source_truncated': source.truncated,
                         'git': git.context(rel, source, previous_head)})
    return evidence
