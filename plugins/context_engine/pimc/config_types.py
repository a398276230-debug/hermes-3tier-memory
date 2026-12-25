"""PiMC defaults and service types."""
import re


_SECTIONS = ('historian', 'dreamer', 'embedding', 'memory')
_SERVICE = dict(model=None, enabled=True, base_url=None, api_key_env=None, timeout_s=30.0)
_DEFAULT_CACHE_TTL = 300
_DEFAULT_FREE_QUOTA_TOKENS = 200_000_000
_NEVER_CACHE_TTL = 315_360_000  # 10 years in seconds (finite JSON-safe sentinel for "never")
_DEFAULT_EXECUTE_THRESHOLD = 65
_MIN_EXECUTE_THRESHOLD = 20
_MAX_EXECUTE_THRESHOLD = 90
_MIN_THRESHOLD_TOKENS = 5000
_MAX_THRESHOLD_TOKENS = 2_000_000
_PROMPT_PRESETS = ('full', 'light', 'off')
_PROMPT_OPTION_KEYS = ('guidance_override_path', 'tool_descriptions')
_COMPACTION = dict(protect_last_n=12, max_tail_messages=40, tail_tokens=16000, stage_tokens=12000)
_PI_SECTIONS = ('historian', 'dreamer')
_PI_FIELDS = ('model', 'base_url', 'api_key_env', 'timeout_s', 'provider')
_EMBEDDING_FIELDS = (
    'provider', 'model_dir', 'cache_dir', 'dimensions', 'endpoint',
    'usage_enabled', 'usage_db', 'free_quota_tokens',
    'price_per_million_usd', 'monthly_budget_usd', 'hard_stop',
)
_MEMORY_FIELDS = ('budget_tokens', 'scope_key')
_EXTRA_FIELDS = {'embedding': _EMBEDDING_FIELDS, 'memory': _MEMORY_FIELDS}
_ENV_NAME = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')
_DURATION_RE = re.compile(r'^\s*(\d+(?:\.\d+)?)\s*(ms|s|sec|secs|m|min|mins|h|hr|hrs|d|day|days)?\s*$', re.I)
_STRING = r'"(?:[^"\\]|\\.)*"'
_COMMENTS = re.compile(rf'{_STRING}|//[^\r\n]*|/\*[\s\S]*?\*/')
_TRAILING_COMMA = re.compile(rf'{_STRING}|,(?=\s*[\]}}])')


class ConfigError(ValueError):
    """Invalid configuration, without the file contents or field values."""


class APIError(RuntimeError):
    """Remote request failed, without exposing request or response contents."""

    def __init__(self, message, *, diagnostics=None):
        super().__init__(message)
        self.diagnostics = diagnostics


class _ServiceConfig(dict):
    """Dict-compatible service config carrying optional profile home metadata out-of-band."""

    __slots__ = ('hermes_home',)

    def __init__(self, *args, hermes_home=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.hermes_home = hermes_home

    def copy(self):
        return _ServiceConfig(self, hermes_home=self.hermes_home)
