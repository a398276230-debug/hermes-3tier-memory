import json
import os

import pytest

from pimc import config


@pytest.fixture
def roots(tmp_path, monkeypatch):
    for name in tuple(os.environ):
        if name.startswith('PIMC_') or name == 'HERMES_HOME':
            monkeypatch.delenv(name)
    monkeypatch.setenv('PI_CODING_AGENT_DIR', str(tmp_path / 'user' / '.pi' / 'agent'))
    if config.httpx is not None:
        def no_network(*args, **kwargs):
            pytest.fail('Unexpected network call')

        monkeypatch.setattr(config.httpx, 'post', no_network)
    return dict(home=tmp_path / 'user', hermes_home=tmp_path / 'hermes')


def put(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')


def write_catalog(roots, providers):
    put(roots['home'] / '.pi' / 'agent' / 'models.json', json.dumps({'providers': providers}))


def test_defaults_work_offline_and_each_call_is_independent(roots):
    cfg = config.load_config(**roots)
    offline = dict(model=None, enabled=True, base_url=None, api_key_env=None, timeout_s=30.0)
    historian_offline = dict(offline, promote_facts=True)
    assert cfg['historian'] == historian_offline
    assert cfg['dreamer'] == offline
    assert cfg['embedding'] == dict(
        offline, model='Xenova/all-MiniLM-L6-v2', provider='local',
        model_dir=None, cache_dir=None, dimensions=None,
        usage_enabled=True, usage_db='', free_quota_tokens=200_000_000,
        price_per_million_usd=0.0, monthly_budget_usd=0.0, hard_stop=True,
    )
    assert cfg['memory'] == dict(offline, budget_tokens=8000, scope_key=None)
    assert cfg['cache_ttl'] == 300
    assert cfg['execute_threshold_percentage'] == 65
    assert cfg['execute_threshold_tokens'] == {}
    cfg['historian']['model'] = 'changed'
    cfg['execute_threshold_percentage'] = 70
    assert cfg['dreamer'] == offline
    fresh = config.load_config(**roots)
    assert fresh['historian'] == historian_offline
    assert fresh['execute_threshold_percentage'] == 65
    assert not any(root.exists() for root in roots.values())


def test_jsonc_yaml_env_and_partial_override_precedence(roots, monkeypatch):
    put(roots['home'] / '.config' / 'cortexkit' / 'magic-context.jsonc', r'''
    {
        // comments, escaped quotes, and trailing commas
        "cache_ttl": 240,
        "historian": {"pi": {"model": "first", "base_url": "https://local.invalid/v1/", "timeout_s": 19}},
        "memory": {"scope_key": "group/\"//quoted\"/* literal */",},
        "execute_threshold_percentage": 70,
        "execute_threshold_tokens": {"default": 200000,},
    }
    ''')
    put(roots['hermes_home'] / 'config.yaml', '''
model:
  default: should-not-be-inherited
  api_key: raw-yaml-key
pimc:
  cache_ttl: 200
  execute_threshold_percentage: 60
  memory:
    budget_tokens: 900
  historian:
    pi:
      model: second
''')
    put(roots['hermes_home'] / 'pimc.jsonc', 'MUST NOT READ')
    put(roots['home'] / '.config' / 'pimc' / 'config.jsonc', 'MUST NOT READ')
    put(roots['home'] / '.pi' / 'agent' / 'pimc.jsonc', 'MUST NOT READ')
    cfg = config.load_config(**roots)
    assert cfg['cache_ttl'] == 200
    assert cfg['historian']['model'] == 'second'
    assert cfg['memory']['budget_tokens'] == 900
    assert cfg['dreamer']['model'] is None
    assert cfg['historian']['base_url'] == 'https://local.invalid/v1'
    assert cfg['execute_threshold_percentage'] == 60
    assert cfg['execute_threshold_tokens'] == {'default': 200000}
    assert cfg['memory']['scope_key'] == 'group/"//quoted"/* literal */'
    assert 'raw-yaml-key' not in json.dumps(cfg)

    monkeypatch.setenv('PIMC_CACHE_TTL', '150')
    monkeypatch.setenv('PIMC_HISTORIAN_ENABLED', 'off')
    monkeypatch.setenv('PIMC_HISTORIAN_PI_MODEL', 'third')
    monkeypatch.setenv('PIMC_EXECUTE_THRESHOLD_PERCENTAGE', '65')
    from_env = config.load_config(**roots)
    assert from_env['cache_ttl'] == 150
    assert from_env['execute_threshold_percentage'] == 65
    assert from_env['historian']['model'] == 'third'
    assert not from_env['historian']['enabled']
    overrides = {'historian': {'pi': {'model': 'final'}}, 'dreamer': {'pi': {'timeout_s': 6}}, 'cache_ttl': 120}
    cfg = config.load_config(overrides, **roots)
    assert cfg['cache_ttl'] == 120
    assert cfg['historian'] == dict(from_env['historian'], model='final', timeout_s=19)
    assert cfg['dreamer']['enabled'] and cfg['dreamer']['timeout_s'] == 6
    assert cfg['embedding']['timeout_s'] == 30
    assert cfg['execute_threshold_percentage'] == 65
    assert overrides == {'historian': {'pi': {'model': 'final'}}, 'dreamer': {'pi': {'timeout_s': 6}}, 'cache_ttl': 120}


def test_home_argument_and_hermes_environment_are_distinct(roots, monkeypatch):
    put(roots['home'] / '.hermes' / 'config.yaml', 'pimc:\n  cache_ttl: 250\n')
    put(roots['hermes_home'] / 'config.yaml', 'pimc:\n  cache_ttl: 275\n')
    assert config.load_config(home=roots['home'])['cache_ttl'] == 250
    monkeypatch.setenv('HERMES_HOME', str(roots['hermes_home']))
    assert config.load_config(home=roots['home'])['cache_ttl'] == 275
    assert config.load_config(home=roots['home'], hermes_home=roots['home'] / '.hermes')['cache_ttl'] == 250


def test_models_catalog_resolves_only_known_prefixes_and_never_stores_keys(roots, monkeypatch):
    monkeypatch.setenv('CATALOG_TOKEN', 'fake-token-from-environment')
    write_catalog(roots, {
        'remote': {'baseUrl': 'https://remote.invalid/v1/', 'apiKey': 'CATALOG_TOKEN', 'models': [
            {'id': 'vendor/special', 'baseUrl': 'https://model.invalid/v1', 'apiKey': '${MODEL_TOKEN}'},
        ]},
        'literal': {'baseUrl': 'https://literal.invalid/v1', 'apiKey': 'fake-raw-catalog-key'},
        'command': {'baseUrl': 'http://localhost:9999/v1', 'apiKey': '!must-not-run'},
    })
    overrides = {
        'historian': {'pi': {'model': 'remote/vendor/special', 'api_key': 'fake-inline-key'}},
        'dreamer': {'pi': {'model': 'remote/vendor/other'}},
        'embedding': {'model': 'literal/embedding'},
        'memory': {'headers': {'Authorization': 'fake-header-key'}},
    }
    cfg = config.load_config(overrides, **roots)
    assert cfg['historian']['model'] == 'vendor/special'
    assert cfg['historian']['base_url'] == 'https://model.invalid/v1'
    assert cfg['historian']['api_key_env'] == 'MODEL_TOKEN'
    assert cfg['dreamer']['model'] == 'vendor/other'
    assert cfg['dreamer']['base_url'] == 'https://remote.invalid/v1'
    assert cfg['dreamer']['api_key_env'] == 'CATALOG_TOKEN'
    assert cfg['embedding']['api_key_env'] is cfg['memory']['api_key_env'] is None
    dumped = json.dumps(cfg)
    for secret in ('fake-token-from-environment', 'fake-inline-key', 'fake-raw-catalog-key',
                   'fake-header-key', '!must-not-run'):
        assert secret not in dumped
    other = config.load_config({'historian': {'pi': {'model': 'literal/h'}},
                                'dreamer': {'pi': {'model': 'command/d'}}}, **roots)
    assert other['historian']['model'] == 'h' and other['historian']['api_key_env'] is None
    assert other['dreamer']['model'] == 'd' and other['dreamer']['api_key_env'] is None
    unknown = config.load_config({'historian': {'pi': {'model': 'unknown/some/model'}}}, **roots)['historian']
    assert unknown['model'] == 'unknown/some/model'
    assert unknown['base_url'] is None


def test_independent_connection_overrides_and_credential_boundaries(roots):
    write_catalog(roots, {
        'a': {'baseUrl': 'https://a.invalid/v1', 'api_key_env': 'A_TOKEN'},
        'b': {'baseUrl': 'https://b.invalid/v1', 'api_key_env': 'B_TOKEN'},
    })
    put(roots['hermes_home'] / 'config.yaml', json.dumps({'pimc': {
        'historian': {'pi': {'model': 'a/h', 'base_url': 'https://proxy.invalid/v1', 'api_key_env': 'HIST_TOKEN'}},
        'dreamer': {'pi': {'model': 'a/d'}},
        'embedding': {'model': 'b/e'},
    }}))
    cfg = config.load_config({
        'historian': {'pi': {'model': 'b/new'}},
        'dreamer': {'pi': {'base_url': 'https://override.invalid/v1'}},
        'memory': {'base_url': 'https://username:fake-password@host.invalid/v1?key=fake-query-token'},
    }, **roots)
    assert cfg['historian']['model'] == 'new'
    assert (cfg['historian']['base_url'], cfg['historian']['api_key_env']) == ('https://b.invalid/v1', 'B_TOKEN')
    assert (cfg['dreamer']['base_url'], cfg['dreamer']['api_key_env']) == ('https://override.invalid/v1', None)
    assert cfg['embedding']['model'] == 'b/e' and cfg['embedding']['api_key_env'] is None
    assert cfg['memory']['base_url'] is None
    assert 'fake-' not in json.dumps(cfg)
    cleared = config.load_config({'historian': {'pi': {'model': None, 'api_key_env': None}}}, **roots)
    assert cleared['historian']['enabled'] is True
    assert cleared['historian']['model'] is cleared['historian']['api_key_env'] is None


def test_explicit_pi_endpoint_embedding_mode_and_memory_toggle(roots, monkeypatch):
    # Deliberately point Pi at a temporary nondefault directory, not the user's agent.
    pi = roots['home'] / 'alternate-agent'
    monkeypatch.setenv('PI_CODING_AGENT_DIR', str(pi))
    put(pi / 'models.json', '{"providers":{"known":{"baseUrl":"https://known.invalid/v1"}}}')
    monkeypatch.setenv('PIMC_EMBEDDING_DIMENSIONS', '512')
    monkeypatch.setenv('PIMC_MEMORY_ENABLED', 'false')
    cfg = config.load_config({
        'historian': {'pi': {'model': 'example-openai/demo-chat', 'base_url': 'http://localhost:9999/v1'}},
        'dreamer': {'pi': {'model': 'known/org/model'}},
        'embedding': {'provider': 'openai-compatible', 'model': 'known/org/embedding',
                      'base_url': 'https://embedding.invalid/v1', 'model_dir': 'models', 'cache_dir': 'cache'},
    }, **roots)
    assert cfg['historian']['model'] == 'demo-chat'
    assert cfg['historian']['base_url'] == 'http://localhost:9999/v1'
    assert cfg['dreamer']['model'] == 'org/model' and cfg['dreamer']['base_url'] == 'https://known.invalid/v1'
    assert cfg['embedding'] == {
        'provider': 'openai-compatible', 'model': 'known/org/embedding', 'enabled': True,
        'base_url': 'https://embedding.invalid/v1', 'timeout_s': 30, 'api_key_env': None,
        'model_dir': 'models', 'cache_dir': 'cache', 'dimensions': 512,
        'usage_enabled': True, 'usage_db': '', 'free_quota_tokens': 200_000_000,
        'price_per_million_usd': 0.0, 'monthly_budget_usd': 0.0, 'hard_stop': True,
    }
    assert cfg['historian']['enabled'] and cfg['dreamer']['enabled']
    assert not cfg['memory']['enabled']
    assert config.load_config({'memory': {'enabled': True}}, **roots)['memory']['enabled']


def test_invalid_files_do_not_echo_contents(roots):
    path = roots['hermes_home'] / 'config.yaml'
    put(path, 'pimc: !unsupported fake-yaml-secret\n')
    with pytest.raises(config.ConfigError) as error:
        config.load_config(**roots)
    assert 'fake-yaml-secret' not in str(error.value)
    assert error.value.__context__ is None
    path.unlink()
    put(roots['home'] / '.config' / 'cortexkit' / 'magic-context.jsonc', '{"api_key": "fake-json-secret",')
    with pytest.raises(config.ConfigError) as error:
        config.load_config(**roots)
    assert 'fake-json-secret' not in str(error.value)
    assert error.value.__context__ is None


def test_post_and_chat_use_runtime_credentials_and_json_objects(roots, monkeypatch, caplog, capsys):
    cfg = config.load_config({'historian': {
        'model': 'demo', 'base_url': 'https://api.invalid/v1/', 'api_key_env': 'RUNTIME_TOKEN', 'timeout_s': 7,
    }}, **roots)['historian']
    calls = []

    def post(url, **kwargs):
        calls.append((url, kwargs))
        body = ({'data': [{'embedding': [0.12]}]} if url.endswith('/embeddings') else
                {'choices': [{'message': {'content': '{"title":"章节"}'}}]})
        return config.httpx.Response(200, json=body, request=config.httpx.Request('POST', url))

    monkeypatch.setattr(config.httpx, 'post', post)
    monkeypatch.setenv('RUNTIME_TOKEN', 'fake-rotating-secret')
    payload = {'model': 'demo', 'input': ['abc']}
    assert config.post_json(cfg, '/embeddings', payload) == {'data': [{'embedding': [0.12]}]}
    assert calls[0] == ('https://api.invalid/v1/embeddings', dict(
        json=payload, headers={'Authorization': 'Bearer fake-rotating-secret'}, timeout=7,
    ))
    monkeypatch.delenv('RUNTIME_TOKEN')
    assert config.chat_json(cfg, 'Return an object', {'message': '中文'}) == {'title': '章节'}
    url, kwargs = calls[1]
    assert url == 'https://api.invalid/v1/chat/completions'
    assert kwargs['headers'] == {}
    assert kwargs['json']['model'] == 'demo'
    assert kwargs['json']['response_format'] == {'type': 'json_object'}
    system, user = kwargs['json']['messages']
    assert system == {'role': 'system', 'content': 'Return an object'}
    assert user['role'] == 'user' and json.loads(user['content']) == {'message': '中文'}
    assert 'fake-rotating-secret' not in json.dumps(cfg) + caplog.text + ''.join(capsys.readouterr())


@pytest.mark.parametrize('status, body', [
    (401, {'error': 'fake-secret-from-server'}),
    (200, ['fake-secret-from-server']),
    (200, {'choices': [{'message': {'content': '["fake-secret-from-server"]'}}]}),
    (200, {'choices': []}),
])
def test_chat_failures_are_exceptions_without_raw_request_or_response(roots, monkeypatch, status, body):
    monkeypatch.setenv('RUNTIME_TOKEN', 'fake-secret-from-env')

    def post(url, *, headers, **kwargs):
        request = config.httpx.Request('POST', url, headers=headers)
        return config.httpx.Response(status, json=body, request=request)

    monkeypatch.setattr(config.httpx, 'post', post)
    cfg = config.load_config({'dreamer': {
        'model': 'demo', 'base_url': 'https://api.invalid/v1', 'api_key_env': 'RUNTIME_TOKEN',
    }}, **roots)['dreamer']
    with pytest.raises(config.APIError) as error:
        config.chat_json(cfg, 'Return JSON', {})
    assert 'fake-secret' not in str(error.value)
    assert error.value.__context__ is None


def test_no_requests_for_disabled_offline_or_unrecognized_path(roots):
    cfg = config.load_config({'dreamer': {
        'model': 'demo', 'base_url': 'https://api.invalid/v1', 'enabled': False,
    }}, **roots)
    for section, path in (('historian', '/embeddings'), ('dreamer', '/chat/completions'),
                          ('dreamer', '//other.invalid/embeddings')):
        with pytest.raises(config.APIError):
            config.post_json(cfg[section], path, {})


def test_compaction_thresholds_precedence_and_validation(roots, monkeypatch):
    default_cfg = config.load_config(**roots)
    assert default_cfg['compaction'] == dict(
        protect_last_n=12, max_tail_messages=40, tail_tokens=16000, stage_tokens=12000,
    )
    put(roots['hermes_home'] / 'config.yaml', '''pimc:
  compaction:
    protect_last_n: 2
    max_tail_messages: 6
    tail_tokens: 300
    stage_tokens: 150
''')
    monkeypatch.setenv('PIMC_COMPACTION_STAGE_TOKENS', '120')
    loaded = config.load_config(**roots)
    assert loaded['compaction'] == dict(
        protect_last_n=2, max_tail_messages=6, tail_tokens=300, stage_tokens=120,
    )
    with pytest.raises(config.ConfigError):
        config.load_config({'compaction': {'protect_last_n': 10, 'max_tail_messages': 4}}, **roots)


def test_execute_threshold_config_uses_official_ranges_and_per_model_maps(roots):
    cfg = config.load_config({
        'execute_threshold_percentage': {'default': 65, 'example/demo-chat': 70},
        'execute_threshold_tokens': {'default': 200000, 'demo-chat': 250000},
    }, **roots)
    assert cfg['execute_threshold_percentage'] == {'default': 65, 'example/demo-chat': 70}
    assert cfg['execute_threshold_tokens'] == {'default': 200000, 'demo-chat': 250000}
    for bad in (19, 91, {'default': 10}, {'default': 65, 'm': 95}):
        with pytest.raises(config.ConfigError):
            config.load_config({'execute_threshold_percentage': bad}, **roots)
    for bad in (4999, 2000001, {'default': 0}):
        with pytest.raises(config.ConfigError):
            config.load_config({'execute_threshold_tokens': bad}, **roots)


def test_prompt_surface_config_precedence_and_validation(roots, monkeypatch):
    assert config.load_config(**roots)['prompt_surface'] == 'full'
    put(roots['home'] / '.config' / 'cortexkit' / 'magic-context.jsonc', '''
    {
        "prompt_surface": {
            "default": "full",
            "models": {"example/demo-chat": "light", "fast/*": "light"},
            "guidance_override_path": "~/.config/cortexkit/custom.md",
            "tool_descriptions": {"ctx_reduce": "custom"}
        }
    }
    ''')
    cfg = config.load_config(**roots)
    assert cfg['prompt_surface'] == {'default': 'full', 'example/demo-chat': 'light', 'fast/*': 'light'}
    monkeypatch.setenv('PIMC_PROMPT_SURFACE', 'light')
    assert config.load_config(**roots)['prompt_surface'] == 'light'
    monkeypatch.setenv('PIMC_PROMPT_SURFACE', '{"default":"light","pro":"full"}')
    assert config.load_config(**roots)['prompt_surface'] == {
        'default': 'light', 'example/demo-chat': 'light', 'fast/*': 'light', 'pro': 'full',
    }
    for bad in ('unknown', 123, {}, {'default': 'verbose'}, {'models': {'m': 'bad'}}):
        with pytest.raises(config.ConfigError):
            config.load_config({'prompt_surface': bad}, **roots)


def test_historian_promote_facts_precedence_env_and_validation(roots, monkeypatch):
    assert config.load_config(**roots)['historian']['promote_facts'] is True
    put(roots['home'] / '.config' / 'cortexkit' / 'magic-context.jsonc',
        '{"historian": {"promote_facts": false, "pi": {"model": "m1"}}}')
    assert config.load_config(**roots)['historian']['promote_facts'] is False

    put(roots['hermes_home'] / 'config.yaml',
        'pimc:\n  historian:\n    promote_facts: true\n')
    assert config.load_config(**roots)['historian']['promote_facts'] is True

    # Profile .env and PIMC_HISTORIAN_PROMOTE_FACTS override YAML; overrides layer wins last.
    put(roots['hermes_home'] / '.env', 'PIMC_HISTORIAN_PROMOTE_FACTS=false\n')
    assert config.load_config(**roots)['historian']['promote_facts'] is False
    assert config.load_config({'historian': {'promote_facts': True}}, **roots)['historian']['promote_facts'] is True

    # Boolean section shorthand toggles enabled without clobbering promote_facts.
    assert config.load_config({'historian': False}, **roots)['historian']['promote_facts'] is False

    (roots['hermes_home'] / '.env').unlink()
    monkeypatch.setenv('PIMC_HISTORIAN_PROMOTE_FACTS', 'off')
    assert config.load_config(**roots)['historian']['promote_facts'] is False
    monkeypatch.setenv('PIMC_HISTORIAN_PROMOTE_FACTS', '1')
    assert config.load_config(**roots)['historian']['promote_facts'] is True

    monkeypatch.setenv('PIMC_HISTORIAN_PROMOTE_FACTS', 'not-a-bool')
    with pytest.raises(config.ConfigError, match='historian\\.promote_facts'):
        config.load_config(**roots)
    monkeypatch.delenv('PIMC_HISTORIAN_PROMOTE_FACTS')

    for bad in ('maybe', '', 2, -1, 1.5, None, [], {}):
        with pytest.raises(config.ConfigError, match='historian\\.promote_facts'):
            config.load_config({'historian': {'promote_facts': bad}}, **roots)


def test_embedding_usage_and_budget_fields_precedence_env_and_validation(roots, monkeypatch):
    defaults = config.load_config(**roots)['embedding']
    assert defaults['usage_enabled'] is True
    assert defaults['usage_db'] == ''
    assert defaults['free_quota_tokens'] == 200_000_000
    assert defaults['price_per_million_usd'] == 0.0
    assert defaults['monthly_budget_usd'] == 0.0
    assert defaults['hard_stop'] is True
    assert defaults.hermes_home == str(roots['hermes_home'])

    put(roots['home'] / '.config' / 'cortexkit' / 'magic-context.jsonc', json.dumps({
        'embedding': {
            'usage_enabled': False,
            'usage_db': 'rel/jsonc.db',
            'free_quota_tokens': 100_000_000,
            'price_per_million_usd': 0.06,
            'monthly_budget_usd': 2.5,
            'hard_stop': False,
        },
    }))
    put(roots['hermes_home'] / 'config.yaml', '''pimc:
  embedding:
    usage_enabled: true
    usage_db: rel/yaml.db
    free_quota_tokens: 150000000
    monthly_budget_usd: 5.0
''')
    from_yaml = config.load_config(**roots)['embedding']
    assert from_yaml['usage_enabled'] is True
    assert from_yaml['usage_db'] == 'rel/yaml.db'
    assert from_yaml['free_quota_tokens'] == 150_000_000
    assert from_yaml['price_per_million_usd'] == pytest.approx(0.06)
    assert from_yaml['monthly_budget_usd'] == pytest.approx(5.0)
    assert from_yaml['hard_stop'] is False

    monkeypatch.setenv('PIMC_EMBEDDING_USAGE_ENABLED', '0')
    monkeypatch.setenv('PIMC_EMBEDDING_USAGE_DB', 'env/usage.sqlite')
    monkeypatch.setenv('PIMC_EMBEDDING_FREE_QUOTA_TOKENS', '50000000')
    monkeypatch.setenv('PIMC_EMBEDDING_PRICE_PER_MILLION_USD', '0.12')
    monkeypatch.setenv('PIMC_EMBEDDING_MONTHLY_BUDGET_USD', '9.75')
    monkeypatch.setenv('PIMC_EMBEDDING_HARD_STOP', 'yes')
    from_env = config.load_config(**roots)['embedding']
    assert from_env['usage_enabled'] is False
    assert from_env['usage_db'] == 'env/usage.sqlite'
    assert from_env['free_quota_tokens'] == 50_000_000
    assert from_env['price_per_million_usd'] == pytest.approx(0.12)
    assert from_env['monthly_budget_usd'] == pytest.approx(9.75)
    assert from_env['hard_stop'] is True

    over = config.load_config({'embedding': {'usage_enabled': True, 'monthly_budget_usd': 0}}, **roots)['embedding']
    assert over['usage_enabled'] is True and over['monthly_budget_usd'] == 0.0

    for key, bad_values in (
        ('usage_enabled', ('maybe', 2, [])),
        ('hard_stop', ('invalid', -1, {})),
        ('usage_db', (123, True, ['x'], {'a': 1})),
        ('free_quota_tokens', (0, -10, 1.5, True, 'abc')),
        ('price_per_million_usd', (-0.01, float('nan'), float('inf'), False, 'abc')),
        ('monthly_budget_usd', (-1, float('nan'), True, 'abc')),
    ):
        for bad in bad_values:
            monkeypatch.delenv(f'PIMC_EMBEDDING_{key.upper()}', raising=False)
            with pytest.raises(config.ConfigError, match=f'embedding\\.{key}'):
                config.load_config({'embedding': {key: bad}}, **roots)
