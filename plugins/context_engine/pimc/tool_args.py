"""Argument normalization for PiMC context tools."""
import re

from .store import MARK

_TAG_TOKEN_RE = re.compile(rf'^\s*(?:{MARK}|#)?\s*(\d+)\s*(?:{MARK})?\s*$')
_RANGE_PART_RE = re.compile(rf'^\s*(?:{MARK}|#)?\s*(\d+)\s*(?:{MARK})?(?:\s*(?:\.\.|-|:)\s*(?:{MARK}|#)?\s*(\d+)\s*(?:{MARK})?)?\s*$')
_IMITATED_STUB_RE = re.compile(rf'\[reduced\s+{MARK}(\d+){MARK}[^\]]*\]')


def coerce_tag_int(value):
    if isinstance(value, bool):
        raise ValueError('boolean is not a valid integer')
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        m = _IMITATED_STUB_RE.search(value)
        if m:
            return int(m.group(1))
        m = _TAG_TOKEN_RE.match(value)
        if m:
            return int(m.group(1))
    raise ValueError(f'expected integer tag, got {type(value).__name__}')


def parse_tag_spec(spec) -> list[int]:
    """Parse integer list, ``§12§`` strings, or compact ``"3-5, 8"`` range notation."""
    if spec is None:
        return []
    if isinstance(spec, (int, bool)):
        return [coerce_tag_int(spec)]
    if isinstance(spec, str):
        tags = []
        for piece in spec.split(','):
            piece = piece.strip()
            if not piece:
                continue
            stub_m = _IMITATED_STUB_RE.search(piece)
            if stub_m:
                tags.append(int(stub_m.group(1)))
                continue
            m = _RANGE_PART_RE.match(piece)
            if not m:
                raise ValueError(f'invalid tag specification: {piece!r}')
            lo = int(m.group(1))
            hi = int(m.group(2)) if m.group(2) is not None else lo
            if lo < 1 or hi < lo or (hi - lo) > 5000:
                raise ValueError(f'invalid tag range: {piece!r}')
            tags.extend(range(lo, hi + 1))
        return list(dict.fromkeys(tags))
    if isinstance(spec, (list, tuple)):
        tags = []
        for elem in spec:
            if isinstance(elem, str) and (',' in elem or '-' in elem or '..' in elem):
                tags.extend(parse_tag_spec(elem))
            else:
                tags.append(coerce_tag_int(elem))
        return list(dict.fromkeys(tags))
    raise ValueError('expected tag integers or range string')


def unwrap_tool_args(name: str, raw_args) -> dict:
    """Unwrap imitated wrappers and ``§N§`` string tag literals before dispatching."""
    if not isinstance(raw_args, dict):
        raise ValueError('tool arguments must be an object')
    args = dict(raw_args)
    for wrapper in ('arguments', 'params', 'parameters'):
        if set(args.keys()) == {wrapper} and isinstance(args[wrapper], dict):
            args = dict(args[wrapper])
            break
    for int_field in ('tag', 'start', 'end', 'id', 'chapter_id', 'limit', 'from_tag', 'to_tag'):
        if int_field in args and args[int_field] is not None and not isinstance(args[int_field], int):
            args[int_field] = coerce_tag_int(args[int_field])
        elif int_field in args and isinstance(args[int_field], bool):
            raise ValueError(f'{int_field} must be an integer')
    for list_field in ('note_ids', 'ids'):
        if list_field in args and args[list_field] is not None:
            args[list_field] = parse_tag_spec(args[list_field])
    if name == 'ctx_reduce':
        if 'drop_tags' in args and args['drop_tags'] is not None:
            args['drop_tags'] = parse_tag_spec(args['drop_tags'])
        if 'drop' in args and args['drop'] is not None:
            parsed_drop = parse_tag_spec(args.pop('drop'))
            existing = list(args.get('drop_tags') or ())
            args['drop_tags'] = list(dict.fromkeys([*existing, *parsed_drop]))
    return args
