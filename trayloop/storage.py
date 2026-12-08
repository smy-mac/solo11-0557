import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from . import commands
from .validation import encode, require, text
from .world import TABLES, World

VERSION = 2


@contextmanager
def connect(path, *, create=False, readonly=False):
    if path == ':memory:':
        address = path
    else:
        mode = 'ro' if readonly else 'rwc' if create else 'rw'
        address = Path(path).resolve().as_uri() + '?mode=' + mode
    db = sqlite3.connect(address, uri=True, isolation_level=None)
    try:
        db.execute('PRAGMA foreign_keys=ON')
        yield db
    finally:
        db.close()


@contextmanager
def transaction(db, immediate=False):
    db.execute('BEGIN IMMEDIATE' if immediate else 'BEGIN')
    try:
        yield
        db.commit()
    except BaseException:
        db.rollback()
        raise


def initialize(db):
    with transaction(db, immediate=True):
        version = db.execute('PRAGMA user_version').fetchone()[0]
        if version:
            check(db)
            return
        require(not db.execute('SELECT name FROM sqlite_master LIMIT 1').fetchone(), 'SCHEMA_VERSION')
        db.execute('CREATE TABLE scenario (id INTEGER PRIMARY KEY CHECK(id=1), tick INTEGER NOT NULL, '
                   'revision INTEGER NOT NULL, config TEXT NOT NULL, cursor TEXT NOT NULL)')
        db.execute("INSERT INTO scenario VALUES(1,0,0,'{}','A')")
        db.execute('CREATE TABLE requests (revision INTEGER PRIMARY KEY, request_id TEXT NOT NULL UNIQUE, '
                   'tick INTEGER NOT NULL, command TEXT NOT NULL, payload TEXT NOT NULL)')
        db.execute('CREATE TABLE receipts (revision INTEGER PRIMARY KEY REFERENCES requests(revision), '
                   'result TEXT NOT NULL)')
        for table in TABLES:
            db.execute(f'CREATE TABLE {table} (identity TEXT PRIMARY KEY, value TEXT NOT NULL, '
                       'revision INTEGER NOT NULL REFERENCES requests(revision))')
        db.execute(f'PRAGMA user_version={VERSION}')


def check(db):
    require(db.execute('PRAGMA user_version').fetchone()[0] == VERSION, 'SCHEMA_VERSION')


def read_world(db):
    tick, revision, config, cursor = db.execute('SELECT tick,revision,config,cursor FROM scenario').fetchone()
    entities = {table: {key: json.loads(val) for key, val in db.execute(
        f'SELECT identity,value FROM {table} ORDER BY identity')} for table in TABLES}
    return World(tick, revision, json.loads(config), cursor, entities)


def persist(db, world):
    db.execute('UPDATE scenario SET tick=?,revision=?,config=?,cursor=?',
               (world.tick, world.revision, encode(world.config), world.cursor))
    for table, rows in world.entities.items():
        old = dict(db.execute(f'SELECT identity,value FROM {table}'))
        db.executemany(f'DELETE FROM {table} WHERE identity=?', ((key,) for key in old.keys() - rows.keys()))
        for key, row in sorted(rows.items()):
            value = encode(row)
            if old.get(key) != value:
                db.execute(f'INSERT INTO {table} VALUES(?,?,?) ON CONFLICT(identity) DO UPDATE '
                           'SET value=excluded.value,revision=excluded.revision', (key, value, world.revision))


def submit(db, command, data, before_commit=None):
    with transaction(db, immediate=True):
        check(db)
        require(type(data) is dict and 'request_id' in data, 'FIELDS')
        request_id = text(data['request_id'])
        payload = encode(data)
        previous = db.execute('SELECT command,payload,result FROM requests JOIN receipts USING(revision) '
                              'WHERE request_id=?', (request_id,)).fetchone()
        if previous:
            require(previous[:2] == (command, payload), 'REQUEST_CONFLICT')
            return json.loads(previous[2])
        commands.validate(command, data)
        world = read_world(db)
        receipt = commands.apply(world, command, data)
        db.execute('INSERT INTO requests VALUES(?,?,?,?,?)',
                   (world.revision, data['request_id'], world.tick, command, payload))
        persist(db, world)
        db.execute('INSERT INTO receipts VALUES(?,?)', (world.revision, encode(receipt)))
        if before_commit is not None:
            before_commit()
        return receipt


def journal(db, through=None):
    sql = ('SELECT revision,request_id,tick,command,payload,result FROM requests '
           'LEFT JOIN receipts USING(revision)')
    params = ()
    if through is not None:
        sql += ' WHERE tick <= ?'
        params = (through,)
    return db.execute(sql + ' ORDER BY revision', params)
