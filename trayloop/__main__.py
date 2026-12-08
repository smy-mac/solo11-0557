import argparse
import sqlite3
import sys

from . import audit, storage
from .validation import Rejected, encode, read


def parser():
    root = argparse.ArgumentParser(prog='python -m trayloop')
    sub = root.add_subparsers(dest='command', required=True)
    for command in ('init', 'seed', 'sort', 'merge', 'load', 'tow', 'step', 'show', 'audit', 'demo'):
        options = sub.add_parser(command)
        if command != 'demo':
            options.add_argument('--db', required=True)
        if command in ('sort', 'merge', 'load', 'tow'):
            options.add_argument('action', choices=['feed', 'correct'] if command == 'sort'
                                 else ['book'] if command == 'tow' else ['offer'])
        if command in ('seed', 'sort', 'merge', 'load', 'tow', 'step'):
            options.add_argument('--file', required=True)
        if command == 'show':
            options.add_argument('--tick', type=int)
            for identity in ('tray', 'bag', 'flight'):
                options.add_argument('--' + identity)
    return root


def run(args):
    command = args.command
    if command == 'demo':
        from .demo import run_demo
        result = run_demo()
        return (0 if result['ok'] else 2), result
    with storage.connect(args.db, create=command == 'init', readonly=command in ('show', 'audit')) as db:
        if command == 'init':
            storage.initialize(db)
            return 0, dict(schema_version=storage.VERSION)
        if command in ('show', 'audit'):
            with storage.transaction(db):
                if command == 'audit':
                    result = audit.verify(db)
                    return (0 if result['ok'] else 2), result
                result = audit.describe(db, tick=args.tick, tray=args.tray, bag=args.bag, flight=args.flight)
                return (2 if result.get('ok') is False else 0), result
        data = read(args.file)
        action = getattr(args, 'action', None)
        return 0, storage.submit(db, ' '.join(filter(None, (command, action))), data)


def main():
    args = parser().parse_args()
    try:
        status, result = run(args)
    except (ValueError, UnicodeError, RecursionError) as error:
        status, result = 2, dict(ok=False, reason=str(error) if isinstance(error, Rejected) else 'INVALID_JSON')
    except OSError as error:
        status, result = 2, dict(ok=False, reason='INPUT_FILE', detail=str(error))
    except sqlite3.Error as error:
        status, result = 3, dict(ok=False, reason='STORAGE', detail=str(error))
    print(encode(result), file=sys.stderr if status and not args.command == 'demo' else sys.stdout)
    return status


if __name__ == '__main__':
    sys.exit(main())
