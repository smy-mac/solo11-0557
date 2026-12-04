import json

LIMIT = 1_000_000
REV_LIMIT = 1_000_000_000


class Rejected(ValueError):
    pass


def require(condition, reason):
    if not condition:
        raise Rejected(reason)


def fields(value, required='', optional=''):
    required, optional = set(required.split()), set(optional.split())
    require(type(value) is dict and required <= value.keys() <= required | optional,
            'FIELDS')
    return value


def integer(value, low=1, high=LIMIT):
    require(type(value) is int and low <= value <= high, 'INTEGER_RANGE')
    return value


def text(value):
    require(type(value) is str and bool(value.strip()) and
            all(ord(char) >= 32 and not 0xD800 <= ord(char) <= 0xDFFF for char in value), 'IDENTIFIER')
    return value


def array(value):
    require(type(value) is list and len(value) <= 1000, 'ARRAY')
    return value


def mapping(value):
    require(type(value) is dict and len(value) <= 1000, 'MAP')
    for key in value:
        text(key)
    return value


def read(path):
    def pairs(items):
        result = dict(items)
        require(len(result) == len(items), 'DUPLICATE_KEY')
        return result

    def invalid(_):
        raise Rejected('NON_INTEGER_NUMBER')

    with open(path, encoding='utf-8') as stream:
        return json.load(stream, object_pairs_hook=pairs, parse_float=invalid,
                         parse_constant=invalid)


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True)
