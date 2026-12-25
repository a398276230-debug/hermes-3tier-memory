"""PIMC embedding backends; importing this module needs no optional dependencies."""

import hashlib
import json
import logging
import math
import os
import struct
from itertools import chain
from numbers import Real
from pathlib import Path
from threading import Lock
from urllib.parse import urlsplit


log = logging.getLogger(__name__)
_DEFAULT_MODEL = 'Xenova/all-MiniLM-L6-v2'
_HASH_ID = 'legacy-hash-512'  # Matches the fingerprint assigned to existing store blobs.
_HASH_BACKEND = 'local-hash-fallback'
_ONNX_BACKEND = 'local-onnx'
_REMOTE_BACKEND = 'openai-compatible'
_LOCAL_UNAVAILABLE = 'local:unavailable'


def pack(vector) -> bytes:
    """Store native float32 values, the same layout as the legacy `'512f'` blobs."""
    return struct.pack(f'{len(vector)}f', *vector)


def unpack(blob) -> list[float]:
    """Read a float32 blob of any dimension; reject truncated values."""
    return [value for (value,) in struct.iter_unpack('f', blob)]


def _fingerprint(backend, *identity):
    data = json.dumps(identity, ensure_ascii=True, separators=(',', ':')).encode()
    return f'{backend}:v1:{hashlib.sha256(data).hexdigest()}'


def _file_digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def _default_caches():
    cache = Path(os.environ.get('XDG_CACHE_HOME') or Path.home() / '.cache')
    hf_home = Path(os.environ.get('HF_HOME') or cache / 'huggingface')
    hub = os.environ.get('HF_HUB_CACHE') or os.environ.get('HUGGINGFACE_HUB_CACHE')
    yield cache / 'pimc'
    yield Path(hub) if hub else hf_home / 'hub'
    yield Path(os.environ.get('TRANSFORMERS_CACHE') or cache / 'transformers')


def _directory_pairs(directory, tokenizer=None):
    tokenizer = tokenizer or directory / 'tokenizer.json'
    yield directory / 'model.onnx', tokenizer
    yield directory / 'onnx' / 'model.onnx', tokenizer


def _local_pairs(cfg, model):
    tokenizer = Path(cfg['tokenizer_path']).expanduser() if cfg.get('tokenizer_path') else None
    onnx = cfg.get('onnx_path') or cfg.get('model_path')
    if onnx:
        path = Path(onnx).expanduser()
        yield path, tokenizer or path.with_name('tokenizer.json')
    cache = Path(cfg['cache_dir']).expanduser() if cfg.get('cache_dir') else None
    if cfg.get('model_dir'):
        directory = Path(cfg['model_dir']).expanduser()
        if cache is not None and not directory.anchor and '..' not in directory.parts:
            yield from _directory_pairs(cache / directory, tokenizer)
        yield from _directory_pairs(directory, tokenizer)
    if cache is not None:
        yield from _directory_pairs(cache, tokenizer)

    model_path = Path(model)
    valid_model_path = not (model_path.anchor or '..' in model_path.parts) and bool(model_path.parts)
    for root in chain(() if cache is None else (cache,), _default_caches()):
        if not valid_model_path:
            continue
        for directory in (root / model_path, root / 'models' / model_path, root / 'embeddings' / model_path,
                          root / model_path.name):
            yield from _directory_pairs(directory, tokenizer)
        # Hugging Face Hub snapshots keep the tokenizer at the snapshot root.
        repo = root / ('models--' + '--'.join(model_path.parts))
        for snapshots in (repo / 'snapshots', root / 'hub' / repo.name / 'snapshots'):
            for snapshot in sorted(snapshots.glob('*'), reverse=True):
                yield from _directory_pairs(snapshot, tokenizer)


def _endpoint_identity(url):
    # Do not include URL userinfo, queries or fragments (which may contain secrets).
    endpoint = urlsplit(url or '')
    return endpoint.scheme, endpoint.netloc.rsplit('@', 1)[-1].lower(), endpoint.path.rstrip('/')


def _remote_dimensions_field(base_url):
    host = (urlsplit(base_url or '').hostname or '').lower()
    if host == 'voyageai.com' or host.endswith('.voyageai.com'):
        return 'output_dimension'
    return 'dimensions'


def _unit(vector):
    if not isinstance(vector, (list, tuple)) or not vector:
        raise ValueError('missing embedding values')
    if any(isinstance(x, bool) or not isinstance(x, Real) for x in vector):
        raise ValueError('non-numeric embedding values')
    values = [float(x) for x in vector]
    if not all(map(math.isfinite, values)):
        raise ValueError('non-finite embedding values')
    scale = max(map(abs, values))
    if not scale:
        raise ValueError('zero embedding')
    scaled = [x / scale for x in values]
    norm = math.hypot(*scaled)
    return [x / norm for x in scaled]


def _pool(batch, mask, pooling):
    if len(batch) != 1:
        raise ValueError('expected one embedding')
    values = batch[0]
    if hasattr(values, 'tolist'):
        values = values.tolist()
    if values and isinstance(values[0], (list, tuple)):
        if len(values) != len(mask) or not all(len(row) == len(values[0]) for row in values):
            raise ValueError('invalid token embeddings')
        rows = [row for row, keep in zip(values, mask) if keep]
        if not rows:
            raise ValueError('no unmasked tokens')
        if pooling == 'cls':
            return rows[0]
        return [math.fsum(column) / len(rows) for column in zip(*rows)]
    return values


class Embeddings:
    """Encode with an OpenAI-compatible remote service or a local ONNX model.

    ``provider`` defaults to ``local`` (Xenova/all-MiniLM-L6-v2); it can also
    be ``openai-compatible``. Remote passes transport configuration through to
    post_json and sends optional ``dimensions`` in the payload. Local looks for
    model.onnx and tokenizer.json in ``model_dir``, ``cache_dir`` and standard
    local caches; ``onnx_path`` and ``tokenizer_path`` can select explicit files.
    No local model pair means legacy hashing; failed inference never switches
    vector spaces. An empty result tells the caller to skip vector storage/search.
    """

    def __init__(self, cfg):
        from .config import _ServiceConfig
        self._cfg = _ServiceConfig(cfg, hermes_home=getattr(cfg, 'hermes_home', None))
        raw_provider = str(self._cfg.get('provider') or 'local').strip().lower()
        if not self._cfg.get('enabled', True) or raw_provider in ('off', 'disabled', 'none'):
            self.backend = self.embedding_model_id = 'disabled'
            return
        if raw_provider in ('local', 'local-onnx', 'onnx'):
            provider = 'local'
        elif raw_provider in ('openai-compatible', 'openai', 'synapse', 'remote'):
            provider = _REMOTE_BACKEND
        else:
            provider = raw_provider
        if not self._cfg.get('base_url') and self._cfg.get('endpoint'):
            self._cfg['base_url'] = self._cfg['endpoint']
        self._dimensions = self._cfg.get('dimensions')
        self._local = None
        self._lock = Lock()

        if provider == _REMOTE_BACKEND:
            self.backend = _REMOTE_BACKEND
            if self._dimensions is not None and (type(self._dimensions) is not int or self._dimensions < 1):
                raise ValueError('embedding dimensions must be a positive integer')
            self._model = self._cfg.get('model')
            self.embedding_model_id = _fingerprint(
                'remote', _endpoint_identity(self._cfg.get('base_url')), self._model, self._dimensions,
            )
        elif provider == 'local':
            self._configure_local()
        else:
            raise ValueError('unknown embedding provider')

    def _configure_local(self):
        model = self._cfg.get('model') or _DEFAULT_MODEL
        try:
            pair = next(((onnx, tokenizer) for onnx, tokenizer in _local_pairs(self._cfg, model)
                         if onnx.is_file() and tokenizer.is_file()), None)
            if pair is None:
                self.backend, self.embedding_model_id = _HASH_BACKEND, _HASH_ID
                return
            self._model_path, self._tokenizer_path = (path.absolute() for path in pair)
            self._local_digests = _file_digest(self._model_path), _file_digest(self._tokenizer_path)
        except OSError:
            log.warning('Cannot read PIMC ONNX artifacts; embeddings unavailable')
            self.backend, self.embedding_model_id = _ONNX_BACKEND, _LOCAL_UNAVAILABLE
            return
        self.backend = _ONNX_BACKEND
        self._max_length = self._cfg.get('max_length', 512)
        self._pooling = self._cfg.get('pooling', 'mean')
        if type(self._max_length) is not int or self._max_length < 1 or self._pooling not in ('mean', 'cls'):
            raise ValueError('invalid local embedding truncation or pooling configuration')
        self.embedding_model_id = _fingerprint(_ONNX_BACKEND, self._local_digests, self._max_length, self._pooling)

    def _encode_local(self, text):
        with self._lock:
            if self._local is None:
                import numpy as np
                import onnxruntime as ort
                from tokenizers import Tokenizer

                tokenizer = Tokenizer.from_file(str(self._tokenizer_path))
                tokenizer.enable_truncation(max_length=self._max_length)
                session = ort.InferenceSession(str(self._model_path), providers=['CPUExecutionProvider'])
                if self._local_digests != (_file_digest(self._model_path), _file_digest(self._tokenizer_path)):
                    raise ValueError('local embedding artifacts changed; reload configuration')
                outputs = [item.name for item in session.get_outputs()]
                output = next((name for name in ('sentence_embedding', 'sentence_embeddings', 'last_hidden_state')
                               if name in outputs), outputs[0] if len(outputs) == 1 else None)
                if output is None:
                    raise ValueError('no unambiguous embedding output')
                self._local = np, tokenizer, session, session.get_inputs(), output
            np, tokenizer, session, inputs, output = self._local

        encoding = tokenizer.encode(text)
        fields = {'input_ids': encoding.ids, 'attention_mask': encoding.attention_mask,
                  'token_type_ids': encoding.type_ids}
        feeds = {item.name: np.asarray([fields[item.name]], dtype=(
            np.int32 if item.type == 'tensor(int32)' else np.int64)) for item in inputs}
        batch, = session.run([output], feeds)
        return _pool(batch, encoding.attention_mask, self._pooling)

    def _remote_budget_blocked(self) -> bool:
        from .usage import budget_reached
        if budget_reached(self._cfg):
            log.warning('PiMC embedding budget reached; skipping remote request')
            return True
        return False

    def _encode_remote(self, text, *, source='unknown', scope_key=None, project=None):
        from .config import post_json
        from .http_diagnostics import _SEND_DIAG
        from .usage import classify_remote_error, estimate_input_tokens, record_usage

        if not isinstance(self._model, str) or not self._model.strip():
            raise ValueError('remote embedding model required')
        payload = {'model': self._model, 'input': text}
        if self._dimensions is not None:
            payload[_remote_dimensions_field(self._cfg.get('base_url'))] = self._dimensions
        diag = {}
        token = _SEND_DIAG.set(diag)
        try:
            result = post_json(self._cfg, '/embeddings', payload)
            data = result['data']
            size = len(text) if isinstance(text, list) else 1
            if not isinstance(data, list) or len(data) != size:
                raise ValueError('unexpected embedding count')
            if size > 1:
                data.sort(key=lambda row: row['index'])
                if [row['index'] for row in data] != list(range(size)):
                    raise ValueError('invalid embedding coordinates')
            vectors = [row['embedding'] for row in data]
            if self._dimensions is not None and any(len(v) != self._dimensions for v in vectors):
                raise ValueError('unexpected embedding dimension')
            normalized = [_unit(v) for v in vectors]
        except Exception as exc:
            err_code, req_id = classify_remote_error(exc, diag)
            record_usage(
                self._cfg, model=self._model, total_tokens=0, source=source,
                scope_key=scope_key, project=project, status='error',
                error_code=err_code, request_id=req_id,
            )
            raise
        finally:
            _SEND_DIAG.reset(token)

        usage_block = result.get('usage') if isinstance(result, dict) else None
        raw_total = usage_block.get('total_tokens') if isinstance(usage_block, dict) else None
        if isinstance(raw_total, int) and not isinstance(raw_total, bool) and raw_total >= 0:
            total_tokens, estimated = raw_total, False
        else:
            total_tokens, estimated = estimate_input_tokens(text), True
        req_id = diag.get('request_id') or (result.get('id') if isinstance(result, dict) else None)
        record_usage(
            self._cfg, model=self._model, total_tokens=total_tokens, source=source,
            scope_key=scope_key, project=project, status='ok',
            estimated_tokens=estimated, request_id=req_id,
        )
        return normalized if isinstance(text, list) else normalized[0]

    def encode_batch(self, texts, *, source='unknown', scope_key=None, project=None):
        """Bound each background indexing pass to one upstream request."""
        if not texts:
            return []
        if self.backend != _REMOTE_BACKEND:
            return [self.encode(text, source=source, scope_key=scope_key, project=project) for text in texts]
        if self._remote_budget_blocked():
            return []
        try:
            return self._encode_remote(texts, source=source, scope_key=scope_key, project=project)
        except Exception:
            log.warning('PIMC batch embedding failed; retaining lexical search')
            return []

    def encode(self, text, *, source='unknown', scope_key=None, project=None) -> list[float]:
        if self.backend == 'disabled' or self.embedding_model_id == _LOCAL_UNAVAILABLE:
            return []
        if self.backend == _HASH_BACKEND:
            from .store import embedding

            vector = embedding(text)
            return vector if any(vector) else []
        if self.backend == _REMOTE_BACKEND and self._remote_budget_blocked():
            return []
        try:
            if self.backend == _ONNX_BACKEND:
                return _unit(self._encode_local(text))
            return self._encode_remote(text, source=source, scope_key=scope_key, project=project)
        except Exception:
            # Exception messages may include credentials, request text, URLs or local paths.
            log.warning('PIMC %s embedding failed; skipping vector', self.backend)
            return []

    def check_fingerprints(self, iterable_of_strings) -> None:
        if any(model_id != self.embedding_model_id for model_id in iterable_of_strings):
            log.warning('PIMC embedding fingerprint mismatch; rebuild incompatible vectors before using them')

    def usage_status(self, *, now=None) -> dict:
        from .usage import usage_status
        return usage_status(self._cfg, now=now)

    def status(self) -> dict:
        return {'backend': self.backend, 'embedding_model_id': self.embedding_model_id}
