"""Architecture limits apply to runtime files, never to tests or reference bundles."""
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1] / 'plugins' / 'context_engine' / 'pimc'


def test_l1_size_and_dependency_limits():
    violations = []
    for source in sorted(ROOT.rglob('*.py')):
        if 'tests' in source.parts or source.name.startswith('test_'):
            continue
        text = source.read_text(encoding='utf-8')
        size = len(text.splitlines())
        limit = 300 if source.stem.startswith(('engine', 'config', 'prompt', 'store', 'tools', 'host_backends')) else 350
        if size > limit:
            violations.append(f'{source.name}: {size} > {limit}')
        if 'hermes_3tier' in text or 'plugins.memory.' in text:
            violations.append(f'{source.name}: direct dependency on a memory provider')
    assert not violations, violations
