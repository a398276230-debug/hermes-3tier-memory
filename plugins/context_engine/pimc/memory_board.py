"""Budgeted Slot 2 board. Category names come from an allowlist, never from model markup."""
from html import escape
from .store import tokens


GROUPS = {'primer':'primers','architecture':'architecture','pitfall':'pitfalls','decision':'decisions',
          'preference':'preferences','convention':'conventions','rule':'conventions'}


def project_block(store, project, budget):
    groups = {}
    budget -= tokens('<project-memory>\n</project-memory>')
    rows = store.db.execute('''SELECT id,category,content FROM memories WHERE scope_key=? AND status='active'
        AND (expires_at IS NULL OR expires_at>unixepoch())
        ORDER BY importance DESC,updated_at DESC,id DESC''', (project,))
    for key, category, text in rows:
        name = GROUPS.get(category.lower(), 'facts')
        line = f'#{key}: {escape(text, quote=False)}\n'
        cost = tokens(line) + (tokens(f'<{name}>\n</{name}>\n') if name not in groups else 0)
        if cost <= budget:
            groups.setdefault(name, []).append(line)
            budget -= cost
    if not groups:
        return ''
    body = ''.join(f'<{k}>\n{"".join(v)}</{k}>\n' for k,v in groups.items())
    return '<project-memory>\n' + body + '</project-memory>'
