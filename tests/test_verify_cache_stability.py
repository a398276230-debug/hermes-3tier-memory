import json
import subprocess
import sys
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / 'scripts' / 'verify_cache_stability.py'


def test_offline_cache_cli():
    result = subprocess.run([sys.executable, '-B', str(SCRIPT)], capture_output=True, check=True)
    report = json.loads(result.stdout)
    assert report['status'] == 'PASS' and report['cold_refresh']
    assert report['turns'] == 10 and report['unique_prefixes'] == 1
    assert len(bytes.fromhex(report['prefix_sha256'])) == 32
    assert report['privacy_cases'] == report['blocked_canaries'] == 4


def test_gate_cannot_be_shortened():
    result = subprocess.run([sys.executable, '-B', str(SCRIPT), '--turns', '9'], capture_output=True)
    assert result.returncode != 0 and b'10 hot turns' in result.stderr
