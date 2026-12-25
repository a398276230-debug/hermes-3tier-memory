"""Offline regressions for the PIMC embedding adapter."""

import math
import struct
import sys
from types import ModuleType, SimpleNamespace

import pytest

from . import config, store
from .embeddings import Embeddings, pack, unpack


@pytest.fixture(autouse=True)
def isolated_model_caches(tmp_path, monkeypatch):
    monkeypatch.setenv('XDG_CACHE_HOME', str(tmp_path / 'xdg-cache'))
    for name in ('HF_HOME', 'HF_HUB_CACHE', 'HUGGINGFACE_HUB_CACHE', 'TRANSFORMERS_CACHE'):
        monkeypatch.delenv(name, raising=False)


def test_pack_legacy_and_variable_dimensions():
    values = [i / 8 for i in range(512)]
    legacy = struct.pack('512f', *values)
    assert unpack(legacy) == values
    assert pack(values) == legacy
    assert unpack(pack([0.25, -0.5, 0.75])) == [0.25, -0.5, 0.75]
    assert unpack(pack([])) == []
    with pytest.raises(struct.error):
        unpack(legacy[:-1])


def test_local_without_model_reuses_legacy_hash(tmp_path, monkeypatch):
    encoder = Embeddings({})
    incomplete = tmp_path / 'incomplete'
    incomplete.mkdir()
    (incomplete / 'model.onnx').write_bytes(b'no tokenizer next to this model')
    missing = Embeddings({'provider': 'local', 'model_dir': incomplete})
    text = 'Hermes 本地记忆'
    assert encoder.backend == missing.backend == 'local-hash-fallback'
    assert encoder.embedding_model_id == missing.embedding_model_id == 'legacy-hash-512'
    assert encoder.encode(text) == store.embedding(text)
    assert len(encoder.encode(text)) == 512
    assert math.hypot(*encoder.encode(text)) == pytest.approx(1)
    assert encoder.encode('') == []

    # Verify the call really goes through the legacy store helper at encode time.
    monkeypatch.setattr(store, 'embedding', lambda text: [1.0])
    assert encoder.encode(text) == [1.0]


def test_fingerprint_mismatch_warning_does_not_log_ids(caplog):
    encoder = Embeddings({})
    encoder.check_fingerprints(iter([encoder.embedding_model_id]))
    assert not caplog.records
    encoder.check_fingerprints(iter([encoder.embedding_model_id, 'sensitive-old-id', 'other-id']))
    assert len(caplog.records) == 1
    assert caplog.records[0].levelname == 'WARNING'
    assert 'fingerprint mismatch' in caplog.text
    assert 'sensitive-old-id' not in caplog.text


def test_disabled_never_discovers_a_model_or_encodes(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail('disabled embeddings must not discover a model or encode')

    monkeypatch.setattr(Embeddings, '_configure_local', unexpected)
    monkeypatch.setattr(store, 'embedding', unexpected)
    monkeypatch.setattr(config, 'post_json', unexpected)
    for provider in ('local', 'openai-compatible'):
        encoder = Embeddings({'provider': provider, 'enabled': False})
        assert encoder.backend == 'disabled'
        assert encoder.encode('test') == []
        assert isinstance(encoder.embedding_model_id, str)


def test_remote_payload_fingerprint_and_safe_status(monkeypatch):
    cfg = {'provider': 'openai-compatible', 'base_url': 'https://example.invalid/v1',
           'api_key_env': 'PIMC_TEST_EMBEDDING_KEY', 'timeout_s': 1.5,
           'model': 'embedding-model', 'dimensions': 2}
    calls = []

    def fake_post(config, path, payload):
        calls.append((config, path, payload))
        return {'data': [{'embedding': [3, 4]}]}

    monkeypatch.setattr(config, 'post_json', fake_post)
    encoder = Embeddings(cfg)
    assert encoder.encode('文档') == pytest.approx([0.6, 0.8])
    assert calls == [(cfg, '/embeddings', {'model': 'embedding-model', 'input': '文档', 'dimensions': 2})]
    assert Embeddings(dict(cfg, api_key_env='ROTATED_KEY')).embedding_model_id == encoder.embedding_model_id
    for change in ({'model': 'other'}, {'dimensions': 3}, {'base_url': 'https://other.invalid/v1'}):
        assert Embeddings(dict(cfg, **change)).embedding_model_id != encoder.embedding_model_id
    assert encoder.status() == {'backend': 'openai-compatible', 'embedding_model_id': encoder.embedding_model_id}
    for secret in ('embedding-model', 'example.invalid', 'PIMC_TEST_EMBEDDING_KEY'):
        assert secret not in repr(encoder.status())


def test_voyage_endpoint_uses_output_dimension(monkeypatch):
    cfg = {'provider': 'openai-compatible', 'base_url': 'https://api.voyageai.com/v1',
           'model': 'voyage-4-large', 'dimensions': 1024}
    calls = []

    def fake_post(config, path, payload):
        calls.append(payload)
        return {'data': [{'embedding': [1.0] * 1024, 'index': 0}]}

    monkeypatch.setattr(config, 'post_json', fake_post)
    encoder = Embeddings(cfg)
    assert len(encoder.encode('voyage test')) == 1024
    assert calls == [{'model': 'voyage-4-large', 'input': 'voyage test', 'output_dimension': 1024}]


def test_http_transport_uses_timeout_and_api_key_env(monkeypatch):
    calls = []

    def fake_http_post(url, **kwargs):
        calls.append((url, kwargs))
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {'data': [{'embedding': [3, 4]}]})

    monkeypatch.setattr(config, 'httpx', SimpleNamespace(post=fake_http_post))
    monkeypatch.setenv('PIMC_TEST_EMBEDDING_KEY', 'offline-test-secret')
    encoder = Embeddings({'provider': 'openai-compatible', 'model': 'test-model', 'dimensions': 2,
                          'base_url': 'https://example.invalid/v1/', 'timeout_s': 5.25,
                          'api_key_env': 'PIMC_TEST_EMBEDDING_KEY'})
    assert encoder.encode('test') == pytest.approx([0.6, 0.8])
    assert calls == [('https://example.invalid/v1/embeddings', {
        'json': {'model': 'test-model', 'input': 'test', 'dimensions': 2},
        'headers': {'Authorization': 'Bearer offline-test-secret'}, 'timeout': 5.25,
    })]
    assert 'offline-test-secret' not in repr(encoder.status())


@pytest.mark.parametrize('response', [
    RuntimeError('do-not-log-this-api-key'), {}, {'data': []},
    {'data': [{'embedding': [1]}]}, {'data': [{'embedding': [0, 0]}]},
    {'data': [{'embedding': [float('nan'), 1]}]}, {'data': [{'embedding': [float('inf'), 1]}]},
    {'data': [{'embedding': ['3', 4]}]}, {'data': [{'embedding': [True, 4]}]},
])
def test_remote_failure_never_hashes(monkeypatch, caplog, response):
    def fake_post(*args):
        if isinstance(response, Exception):
            raise response
        return response

    monkeypatch.setattr(config, 'post_json', fake_post)
    hash_calls = []
    monkeypatch.setattr(store, 'embedding', lambda text: hash_calls.append(text) or [1.0])
    encoder = Embeddings({'provider': 'openai-compatible', 'model': 'test-model', 'dimensions': 2})
    before = encoder.embedding_model_id
    assert encoder.encode('do-not-log-this-text') == []
    assert hash_calls == []
    assert encoder.embedding_model_id == before
    assert encoder.backend == 'openai-compatible'
    assert 'embedding failed' in caplog.text
    assert 'do-not-log-this' not in caplog.text


@pytest.fixture
def local_model(tmp_path):
    model = tmp_path / 'test.onnx'
    tokenizer = tmp_path / 'tokenizer.json'
    model.write_bytes(b'mock ONNX artifact')
    tokenizer.write_text('{}', encoding='utf-8')
    return {'provider': 'local', 'onnx_path': model}, model, tokenizer


@pytest.fixture
def onnx_mock(monkeypatch):
    state = SimpleNamespace(loads=0, output=[[[4, 0], [0, 3], [100, 100]]])

    class FakeTokenizer:
        @classmethod
        def from_file(cls, path):
            state.tokenizer_path = path
            return cls()

        def enable_truncation(self, *, max_length):
            state.max_length = max_length

        def encode(self, text):
            state.text = text
            return SimpleNamespace(ids=[101, 42, 0], attention_mask=[1, 1, 0], type_ids=[0, 0, 0])

    class FakeSession:
        def __init__(self, path, *, providers):
            state.loads += 1
            state.model_path = path
            state.providers = providers

        def get_inputs(self):
            return [SimpleNamespace(name=name, type=dtype) for name, dtype in (
                ('input_ids', 'tensor(int64)'), ('attention_mask', 'tensor(int32)'),
                ('token_type_ids', 'tensor(int64)'),
            )]

        def get_outputs(self):
            return [SimpleNamespace(name='unused'), SimpleNamespace(name='last_hidden_state')]

        def run(self, outputs, feeds):
            state.outputs, state.feeds = outputs, feeds
            if isinstance(state.output, Exception):
                raise state.output
            return [state.output]

    numpy = ModuleType('numpy')
    numpy.int32, numpy.int64 = 'int32', 'int64'
    # pytest.approx also probes sys.modules['numpy'] when comparing vectors.
    numpy.ndarray = type('ndarray', (), {})
    numpy.isscalar = lambda value: isinstance(value, (bool, int, float, complex, str, bytes))
    numpy.bool_ = bool
    numpy.asarray = lambda value, *, dtype: (value, dtype)
    onnxruntime = ModuleType('onnxruntime')
    onnxruntime.InferenceSession = FakeSession
    tokenizers = ModuleType('tokenizers')
    tokenizers.Tokenizer = FakeTokenizer
    for module in (numpy, onnxruntime, tokenizers):
        monkeypatch.setitem(sys.modules, module.__name__, module)
    return state


def test_local_onnx_pooling_is_masked_and_session_reused(local_model, onnx_mock):
    cfg, model, tokenizer = local_model
    encoder = Embeddings(dict(cfg, max_length=64))
    assert onnx_mock.loads == 0
    assert encoder.encode('测试') == pytest.approx([0.8, 0.6])
    assert onnx_mock.model_path == str(model)
    assert onnx_mock.tokenizer_path == str(tokenizer)
    assert onnx_mock.providers == ['CPUExecutionProvider']
    assert onnx_mock.max_length == 64
    assert onnx_mock.text == '测试'
    assert onnx_mock.outputs == ['last_hidden_state']
    assert onnx_mock.feeds == {'input_ids': ([[101, 42, 0]], 'int64'),
                               'attention_mask': ([[1, 1, 0]], 'int32'),
                               'token_type_ids': ([[0, 0, 0]], 'int64')}
    onnx_mock.output = [[0, 10, 0]]  # Also support already-pooled outputs.
    assert encoder.encode('again') == [0.0, 1.0, 0.0]
    assert onnx_mock.loads == 1


@pytest.mark.parametrize('source', ['model_dir', 'cache_dir', 'default_hub'])
def test_local_discovers_complete_cached_model(tmp_path, onnx_mock, source):
    if source == 'model_dir':
        directory = tmp_path / 'local-model'
        cfg = {'model_dir': directory}
        model = directory / 'model.onnx'
    elif source == 'cache_dir':
        cache = tmp_path / 'custom-cache'
        directory = cache / 'custom-org' / 'custom-model'
        cfg = {'cache_dir': cache, 'model': 'custom-org/custom-model'}
        model = directory / 'model.onnx'
    else:
        hub = tmp_path / 'xdg-cache' / 'huggingface' / 'hub'
        directory = hub / 'models--Xenova--all-MiniLM-L6-v2' / 'snapshots' / 'test-rev'
        cfg = {}
        model = directory / 'onnx' / 'model.onnx'
    model.parent.mkdir(parents=True)
    model.write_bytes(b'mock ONNX artifact')
    tokenizer = directory / 'tokenizer.json'
    tokenizer.write_text('{}', encoding='utf-8')

    encoder = Embeddings(cfg)
    assert encoder.backend == 'local-onnx'
    assert encoder.encode('test') == pytest.approx([0.8, 0.6])
    assert onnx_mock.model_path == str(model)
    assert onnx_mock.tokenizer_path == str(tokenizer)


def test_local_fingerprint_tracks_artifacts_and_settings(local_model, onnx_mock):
    cfg, model, tokenizer = local_model
    before = Embeddings(cfg)
    assert before.embedding_model_id.startswith('local-onnx:v1:')
    cls_encoder = Embeddings(dict(cfg, pooling='cls'))
    assert cls_encoder.encode('test') == [1.0, 0.0]
    assert before.embedding_model_id != cls_encoder.embedding_model_id
    assert before.embedding_model_id != Embeddings(dict(cfg, max_length=64)).embedding_model_id
    model.write_bytes(b'updated ONNX model')
    after_model_update = Embeddings(cfg)
    assert before.embedding_model_id != after_model_update.embedding_model_id
    assert before.encode('artifact replaced before loading') == []
    tokenizer.write_text('{"updated": true}', encoding='utf-8')
    assert after_model_update.embedding_model_id != Embeddings(cfg).embedding_model_id


def test_local_errors_do_not_fall_back_to_hash(local_model, onnx_mock, monkeypatch, caplog):
    cfg, model, tokenizer = local_model
    encoder = Embeddings(cfg)
    hash_calls = []
    monkeypatch.setattr(store, 'embedding', lambda text: hash_calls.append(text) or [1.0])
    onnx_mock.output = RuntimeError('do-not-log-this-model-path')
    assert encoder.encode('test') == []
    assert encoder.backend == 'local-onnx'
    assert model.name not in repr(encoder.status())
    assert 'do-not-log-this' not in caplog.text
    tokenizer.unlink()
    assert encoder.encode('test') == []
    assert hash_calls == []
    assert Embeddings(cfg).backend == 'local-hash-fallback'


def test_local_optional_dependency_missing(local_model, monkeypatch):
    cfg, _, _ = local_model
    monkeypatch.setitem(sys.modules, 'numpy', None)
    encoder = Embeddings(cfg)
    assert encoder.encode('test') == []
    assert encoder.backend == 'local-onnx'
