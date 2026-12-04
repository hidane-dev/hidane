#!/usr/bin/env python3
"""Which problem of a Datastore commit or lookup does the official emulator report first? (#81)

Usage (from the repository root), with a jar freshly started with `--database-mode
datastore-mode` under an English locale:
    python3 -I tools/oracle/datastore_commit_checks.py 127.0.0.1:8086 \\
        > crates/hidane/tests/fixtures/datastore_commit_checks.json

The differential fuzzer (tools/fuzz/, `--mode datastore-mode`) found commits and lookups refused
for another problem than hidane reported, or not refused. Over REST, this sends each problem of
`MUTATION` alone (`:commit`, a mutation of entity `K/a`), every ordered pair of them as two
mutations (the second of `K/b`), and every ordered pair that fits in one mutation (two problems
that set the same part of a mutation do not); each problem of `REQUEST` (the commit's mode,
transaction and mutations) with each of `MUTATION`; each problem of `LOOKUP` (a key, the read
options) alone and every ordered pair; and the commits and lookups of `ALONE`, too large to
pair; the values of `VALUES` and each meaning from -1 to 41 on a value of each type
(`MEANING_TYPES`), each the only property of an upsert; and the requests of `SEQUENCES` in turn
(how mutations apply, base versions). Each runs in a project of its own, after `SEED` wrote
entity `K/b`.

What the recording shows. A commit's mode and transaction come first. Then each mutation in
turn: its operation, its entity's key, the key (namespace, then path), the properties (names,
flattened names, values: that there is one, a list's meaning, what it holds (key values, an
entity value's key and properties, a point's coordinates, a vector's doubles, a list's
elements), its meaning, its length), the key's project and database, a base version with an incomplete key, the property mask's
paths. Then a non-transactional commit's entities written twice, and the transaction. Then, each
mutation in turn: a resolution strategy without a detection strategy, nested arrays, more than
5,000 index values, the base version of an insert (none) and of an update (not zero), the
`FAIL` strategy against the stored version, whether the entity exists, and its size (1,048,576
bytes, counted as a Firestore document is). A base version that does not match is written over
unless the strategy is `FAIL`. The meanings run from 0 to 40, each with a value field; some
stand for values Datastore reads but does not store (a decimal, an object ID, a regular
expression, a timestamp of a request, a 32-bit integer, the least and greatest keys), refused
once what they hold is checked; a user (20) is an entity of strings, unindexed; a vector (31) is
1 to 2,048 doubles, none NaN. A lookup checks each key (reserved names and namespaces pass),
then its read options' shape (a consistency left unspecified, a read time before the epoch, an
empty transaction), the property mask, then the read time and the transaction. Keys print in
messages as protocol-buffer text: IDs from 2,000,000,000 up in hexadecimal, strings escaped in
octal up to U+00FF and as `\\u` above.

Each case is a request and its answer in the format of `datastore_entities.json` (without what
`every_case` gives them all), or its `steps`, each a request and its answer, on one line; a
`FAIL` strategy's stored version is masked in messages. A string recorded as `{repeat:<c>:<n>}` (in a request
or an answer) stands for `<c>` repeated `<n>` times, so the fixture stays small; the test
expands it the same way.
`crates/hidane/tests/datastore.rs` replays it. Stdlib only.
"""

import http.client
import itertools
import json
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import mask  # noqa: E402

HOST = sys.argv[1] if len(sys.argv) > 1 else "127.0.0.1:8086"
RUN = time.strftime("%H%M%S")
JSON = {"Content-Type": "application/json"}
EVERY_CASE = {"method": "POST", "headers": JSON, "compare": "exact"}
VERSION = re.compile(r'"(version|commitVersion|snapshotVersion)": "\d+"')
CURSOR = re.compile(r'"(cursor|endCursor|skippedCursor|startCursor)": "[^"]*"')
ONE = {"integerValue": "1"}


def key(*path, ns=None, project=None, database=None):
    elements = []
    for kind, id_ in zip(path[::2], path[1::2]):
        element = {"kind": kind}
        if isinstance(id_, str):
            element["name"] = id_
        elif id_ is not None:
            element["id"] = str(id_)
        elements.append(element)
    k = {"path": elements}
    partition = {}
    if ns is not None:
        partition["namespaceId"] = ns
    if project is not None:
        partition["projectId"] = project
    if database is not None:
        partition["databaseId"] = database
    if partition:
        k["partitionId"] = partition
    return k


# A problem of a mutation: the parts of it it sets. `op` is the mutation's operation, `key` its
# key (`None`: none), `properties` properties added, `entity` other fields of the entity, and the
# mutation's own `propertyMask`, `baseVersion`, `updateTime`, `conflictResolutionStrategy`.
MUTATION = {
    "no operation": {"op": None},
    "no key": {"key": None},
    "an empty path": {"key": {"path": []}},
    "an incomplete update": {"op": "update", "key": key("K", None)},
    "an incomplete delete": {"op": "delete", "key": key("K", None)},
    "an incomplete parent": {"key": key("P", None, "K", "a")},
    "a reserved kind": {"key": key("__x__", "a")},
    "an empty kind": {"key": key("", "a")},
    "a long kind": {"key": key("k" * 1501, "a")},
    "a reserved name": {"key": key("K", "__x__")},
    "an empty name": {"key": key("K", "")},
    "a long name": {"key": key("K", "a" * 1501)},
    "a zero ID": {"key": key("K", 0)},
    "a negative ID": {"key": key("K", -1)},
    "a reserved namespace": {"key": key("K", "a", ns="__x__")},
    "an illegal namespace": {"key": key("K", "a", ns="é")},
    "another project": {"key": key("K", "a", project="other")},
    "another database": {"key": key("K", "a", database="other")},
    "a reserved property": {"properties": {"__x__": ONE}},
    "an empty property name": {"properties": {"": ONE}},
    "a long property name": {"properties": {"p" * 1501: ONE}},
    "a long nested name": {"properties": {"e": {"entityValue": {"properties": {"q" * 1500: ONE}}}}},
    "a value without a type": {"properties": {"v": {}}},
    "an array in an array": {"properties": {"arr": {"arrayValue": {"values": [{"arrayValue": {}}]}}}},
    "an array excluded from indexes": {"properties": {"ex": {"arrayValue": {"values": [ONE]},
                                                             "excludeFromIndexes": True}}},
    "a long indexed string": {"properties": {"s": {"stringValue": "s" * 1501}}},
    "a long indexed blob": {"properties": {"b": {"blobValue": "A" * 2004}}},
    "a meaning on an integer": {"properties": {"m": {"integerValue": "1", "meaning": 14}}},
    "an incomplete key value": {"properties": {"k": {"keyValue": key("K", None)}}},
    "a key value with an empty path": {"properties": {"k2": {"keyValue": {"path": []}}}},
    "a key value of another project": {"properties": {"k3": {"keyValue": key("K", "x", project="other")}}},
    "a latitude out of range": {"properties": {"g": {"geoPointValue": {"latitude": 91, "longitude": 0}}}},
    "a reserved nested property": {"properties": {"e2": {"entityValue": {"properties": {"__y__": ONE}}}}},
    "a nested entity with a key": {"properties": {"e3": {"entityValue": {"key": key("K", None),
                                                                         "properties": {"x": ONE}}}}},
    "a mask with a space": {"propertyMask": {"paths": ["x y"]}},
    "a mask with an empty path": {"propertyMask": {"paths": [""]}},
    "a mask with two dots": {"propertyMask": {"paths": ["a..b"]}},
    "an insert at a base version": {"op": "insert", "baseVersion": "1"},
    "an update at base version zero": {"op": "update", "baseVersion": "0"},
    "a base version with an incomplete key": {"op": "insert", "key": key("K", None), "baseVersion": "1"},
    "a base version and an update time": {"baseVersion": "1", "updateTime": "2001-01-01T00:00:00Z"},
    "a resolution strategy alone": {"conflictResolutionStrategy": "SERVER_VALUE"},
    "an update of what does not exist": {"op": "update", "key": key("K", "nothing")},
}

# A problem of a commit request: its fields beside the mutations, or mutations added.
REQUEST = {
    "no mode": {"mode": None},
    "a transaction without the mode": {"mode": "NON_TRANSACTIONAL", "transaction": "AAAA"},
    "the mode without a transaction": {"mode": "TRANSACTIONAL"},
    "a transaction that is not base64": {"mode": "TRANSACTIONAL", "transaction": "*"},
    "an unknown transaction": {"mode": "TRANSACTIONAL", "transaction": "AAAAAAAAAAAAAAAAAAAAAAAA"},
    "the same entity twice": {"more": [{"upsert": {"key": key("K", "c")}}, {"delete": key("K", "c")}]},
    "another database ID": {"databaseId": "other"},
}

LOOKUP = {
    "no keys": {"keys": []},
    "an empty path": {"key": {"path": []}},
    "an incomplete key": {"key": key("K", None)},
    "a reserved kind": {"key": key("__x__", "a")},
    "a reserved name": {"key": key("K", "__x__")},
    "an empty kind": {"key": key("", "a")},
    "a zero ID": {"key": key("K", 0)},
    "a reserved namespace": {"key": key("K", "a", ns="__x__")},
    "an illegal namespace": {"key": key("K", "a", ns="é")},
    "another project": {"key": key("K", "a", project="other")},
    "another database": {"key": key("K", "a", database="other")},
    "a key twice": {"key": key("K", "b"), "twice": True},
    "an unspecified consistency": {"readOptions": {"readConsistency": "READ_CONSISTENCY_UNSPECIFIED"}},
    "a read time before the epoch": {"readOptions": {"readTime": "1969-12-31T23:59:59Z"}},
    "a read time too old": {"readOptions": {"readTime": "2001-01-01T00:00:00Z"}},
    "a read time in the future": {"readOptions": {"readTime": "2999-01-01T00:00:00Z"}},
    "an empty transaction": {"readOptions": {"transaction": ""}},
    "a transaction that is not base64": {"readOptions": {"transaction": "*"}},
    "an unknown transaction": {"readOptions": {"transaction": "AAAAAAAAAAAAAAAAAAAAAAAA"}},
    "a property mask with a space": {"propertyMask": {"paths": ["x y"]}},
    "a property mask with an empty path": {"propertyMask": {"paths": [""]}},
}

# What is too large to pair: entities at and over the limits (the size of `K/a` with a string `s`
# and 100 bytes in `t` is 158 bytes and the string's), a path too long, too many mutations.
def sized(n, name="big"):
    return {"mode": "NON_TRANSACTIONAL", "mutations": [{"upsert": {"key": key("K", "a"), "properties": {
        "s": {"stringValue": "x" * n, "excludeFromIndexes": True}, "t": {"stringValue": "y" * 100}}}}]}


def indexed(n):
    return {"mode": "NON_TRANSACTIONAL", "mutations": [{"upsert": {"key": key("K", "a"), "properties": {
        "arr": {"arrayValue": {"values": [ONE] * n}}}}}]}


ALONE = [
    ("an entity of 1,048,576 bytes", "commit", sized(1048418)),
    ("an entity of 1,048,577 bytes", "commit", sized(1048419)),
    ("a string of 1,048,488 bytes", "commit", {"mode": "NON_TRANSACTIONAL", "mutations": [{"upsert": {
        "key": key("K", "a"), "properties": {"s": {"stringValue": "x" * 1048488, "excludeFromIndexes": True}}}}]}),
    ("5,000 indexed values", "commit", indexed(5000)),
    ("5,001 indexed values", "commit", indexed(5001)),
    ("a path of 101 elements", "commit", {"mode": "NON_TRANSACTIONAL", "mutations": [
        {"upsert": {"key": {"path": [{"kind": "K", "name": "a"}] * 101}}}]}),
    ("a path of 101 elements, then a reserved kind", "commit", {"mode": "NON_TRANSACTIONAL", "mutations": [
        {"upsert": {"key": {"path": [{"kind": "K", "name": "a"}] * 101}}}, {"upsert": {"key": key("__x__", "a")}}]}),
    ("a reserved kind, then a path of 101 elements", "commit", {"mode": "NON_TRANSACTIONAL", "mutations": [
        {"upsert": {"key": key("__x__", "a")}}, {"upsert": {"key": {"path": [{"kind": "K", "name": "a"}] * 101}}}]}),
    ("a lookup of a path of 101 elements", "lookup", {"keys": [{"path": [{"kind": "K", "name": "a"}] * 101}]}),
    ("501 mutations", "commit", {"mode": "NON_TRANSACTIONAL", "mutations": [
        {"upsert": {"key": key("K", n + 1)}} for n in range(501)]}),
    ("500 mutations", "commit", {"mode": "NON_TRANSACTIONAL", "mutations": [
        {"upsert": {"key": key("K", n + 1)}} for n in range(500)]}),
] + [
    # A key's database: its ID's text is checked before the request's database is compared, and
    # before the key's namespace and path; in a key value too.
    (f"{name}, {what}", verb, body)
    for what, k in [("an illegal database", key("K", "a", database="Bad!")),
                    ("the default database's name", key("K", "a", database="(default)")),
                    ("a database of 101 characters", key("K", "a", database="d" * 101)),
                    ("an illegal database and namespace", key("K", "a", ns="Bad!", database="Bad?")),
                    ("an illegal database and an empty path", {"partitionId": {"databaseId": "Bad!"}, "path": []}),
                    ("an invalid project and an illegal database", key("K", "a", project="Bad", database="Bad!")),
                    ("another database", key("K", "a", database="other"))]
    for name, verb, body in [
        ("an upsert of a key", "commit", {"mode": "NON_TRANSACTIONAL", "mutations": [{"upsert": {"key": k}}]}),
        ("a delete of a key", "commit", {"mode": "NON_TRANSACTIONAL", "mutations": [{"delete": k}]}),
        ("a key value", "commit", {"mode": "NON_TRANSACTIONAL", "mutations": [{"upsert": {
            "key": key("K", "a"), "properties": {"v": {"keyValue": k}}}}]}),
        ("a lookup of a key", "lookup", {"keys": [k]}),
        ("an ID allocated for a key", "allocateIds", {"keys": [{**k, "path": [{"kind": "K"}]} if k["path"] else k]}),
    ]
]

# Values of their own, each the only property of an upsert: vectors, decimals, object IDs, users,
# regular expressions and timestamps of a request (meanings 20 and 31 to 39), a point's NaN, an
# entity value's key, and which of a value's checks comes first (its key and what an entity value
# holds before its meaning, its meaning before its length).
VALUES = [
    {"arrayValue": {"values": [{"doubleValue": 1}]}, "meaning": 31},
    {"arrayValue": {"values": [{"doubleValue": 1}, {"doubleValue": 2}]}, "meaning": 31},
    {"arrayValue": {"values": []}, "meaning": 31},
    {"arrayValue": {"values": [{"doubleValue": 1}]}, "meaning": 31, "excludeFromIndexes": True},
    {"arrayValue": {"values": [{"doubleValue": 1, "excludeFromIndexes": True}]}, "meaning": 31},
    {"arrayValue": {"values": [{"doubleValue": 1, "meaning": 1}]}, "meaning": 31},
    {"arrayValue": {"values": [{"integerValue": "1"}, {"doubleValue": 1}]}, "meaning": 31},
    {"arrayValue": {"values": [{"doubleValue": "NaN"}]}, "meaning": 31},
    {"arrayValue": {"values": [{"doubleValue": "Infinity"}]}, "meaning": 31},
    {"arrayValue": {"values": [{"doubleValue": 1}, {"arrayValue": {}}]}, "meaning": 31},
    {"arrayValue": {"values": [{"NoneValue": None}]}, "meaning": 31},
    {"arrayValue": {"values": []}, "meaning": 31, "excludeFromIndexes": True},
    {"stringValue": "1", "meaning": 32},
    {"stringValue": "1.5", "meaning": 32},
    {"stringValue": "-1.5E10", "meaning": 32},
    {"stringValue": "NaN", "meaning": 32},
    {"stringValue": "Infinity", "meaning": 32},
    {"stringValue": "-Infinity", "meaning": 32},
    {"stringValue": "1E6145", "meaning": 32},
    {"stringValue": "1E6144", "meaning": 32},
    {"stringValue": "1E-6176", "meaning": 32},
    {"stringValue": "1E-6177", "meaning": 32},
    {"stringValue": "12345678901234567890123456789012345", "meaning": 32},
    {"stringValue": "1234567890123456789012345678901234", "meaning": 32},
    {"stringValue": " 1", "meaning": 32},
    {"stringValue": "+1", "meaning": 32},
    {"stringValue": ".5", "meaning": 32},
    {"stringValue": "1.", "meaning": 32},
    {"stringValue": "0x1", "meaning": 32},
    {"stringValue": "inf", "meaning": 32},
    {"stringValue": "nan", "meaning": 32},
    {"stringValue": "-0", "meaning": 32},
    {"stringValue": "1", "meaning": 32, "excludeFromIndexes": True},
    {"stringValue": "", "meaning": 32},
    {"stringValue": "-", "meaning": 32},
    {"stringValue": "1e5", "meaning": 32},
    {"stringValue": "10E6144", "meaning": 32},
    {"stringValue": "10E-6177", "meaning": 32},
    {"stringValue": "12345678901234567890123456789012340", "meaning": 32},
    {"stringValue": "1.2345678901234567890123456789012345", "meaning": 32},
    {"stringValue": "0E-6200", "meaning": 32},
    {"stringValue": "0E7000", "meaning": 32},
    {"stringValue": "-Inf", "meaning": 32},
    {"stringValue": "INFINITY", "meaning": 32},
    {"stringValue": "Infinite", "meaning": 32},
    {"stringValue": "sNaN", "meaning": 32},
    {"stringValue": "1_000", "meaning": 32},
    {"stringValue": "١", "meaning": 32},
    {"stringValue": "1e", "meaning": 32},
    {"stringValue": "1e+", "meaning": 32},
    {"stringValue": "1e99999999999", "meaning": 32},
    {"stringValue": "0123456789abcdef01234567", "meaning": 34},
    {"stringValue": "0123456789ABCDEF01234567", "meaning": 34},
    {"stringValue": "0123456789abcdef0123456g", "meaning": 34},
    {"stringValue": "0123456789abcdef0123456", "meaning": 34},
    {"stringValue": "x", "meaning": 34},
    {"entityValue": {"properties": {"pattern": {"stringValue": "a"}}}, "meaning": 35},
    {"entityValue": {"properties": {"pattern": {"integerValue": "1"}}}, "meaning": 35},
    {"entityValue": {"properties": {"pattern": {"stringValue": "a"}, "x": {"stringValue": "i"}}}, "meaning": 35},
    {"entityValue": {"properties": {"options": {"stringValue": "i"}}}, "meaning": 35},
    {"entityValue": {"properties": {"pattern": {"stringValue": "a", "excludeFromIndexes": True}}}, "meaning": 35},
    {"entityValue": {"properties": {"pattern": {"stringValue": "a", "excludeFromIndexes": True}, "options": {"stringValue": "i", "excludeFromIndexes": True}}}, "meaning": 35},
    {"entityValue": {"properties": {"pattern": {"stringValue": "a", "excludeFromIndexes": True}, "x": {"stringValue": "i", "excludeFromIndexes": True}}}, "meaning": 35},
    {"entityValue": {"properties": {"x": {"stringValue": "i"}}}, "meaning": 35},
    {"entityValue": {}, "meaning": 35},
    {"entityValue": {"key": {"path": [{"kind": "K", "name": "x"}]}}, "meaning": 35},
    {"entityValue": {"properties": {"seconds": {"integerValue": "1", "excludeFromIndexes": True}, "increment": {"integerValue": "1", "excludeFromIndexes": True}}}, "meaning": 37},
    {"entityValue": {"properties": {"seconds": {"integerValue": "1", "excludeFromIndexes": True}}}, "meaning": 37},
    {"entityValue": {"properties": {"seconds": {"integerValue": "-1", "excludeFromIndexes": True}, "increment": {"integerValue": "1", "excludeFromIndexes": True}}}, "meaning": 37},
    {"entityValue": {"properties": {"seconds": {"integerValue": "4294967296", "excludeFromIndexes": True}, "increment": {"integerValue": "1", "excludeFromIndexes": True}}}, "meaning": 37},
    {"entityValue": {"properties": {"seconds": {"integerValue": "1", "excludeFromIndexes": True}, "increment": {"integerValue": "-5000000000", "excludeFromIndexes": True}}}, "meaning": 37},
    {"entityValue": {"properties": {"seconds": {"stringValue": "1"}, "increment": {"integerValue": "1"}}}, "meaning": 37},
    {"entityValue": {"key": {"path": [{"kind": "K", "name": "x"}]}}, "meaning": 37},
    {"entityValue": {"properties": {"email": {"stringValue": "e", "excludeFromIndexes": True}}}, "meaning": 20},
    {"entityValue": {"properties": {"email": {"stringValue": "e", "excludeFromIndexes": True}, "auth_domain": {"stringValue": "d", "excludeFromIndexes": True}}}, "meaning": 20},
    {"entityValue": {"properties": {"email": {"stringValue": "e", "excludeFromIndexes": True}, "auth_domain": {"integerValue": "1", "excludeFromIndexes": True}}}, "meaning": 20},
    {"entityValue": {"properties": {"email": {"stringValue": "e", "excludeFromIndexes": True}, "auth_domain": {"stringValue": "d", "excludeFromIndexes": True}, "user_id": {"integerValue": "1", "excludeFromIndexes": True}}}, "meaning": 20},
    {"entityValue": {"properties": {"auth_domain": {"stringValue": "d", "excludeFromIndexes": True}}}, "meaning": 20},
    {"entityValue": {"properties": {"x": {"stringValue": "d"}, "email": {"stringValue": "e"}}}, "meaning": 20},
    {"entityValue": {"properties": {"email": {"stringValue": "e"}, "x": {"stringValue": "d"}}}, "meaning": 20},
    {"entityValue": {"properties": {"email": {"stringValue": "e", "meaning": 1}}}, "meaning": 20},
    {"entityValue": {"properties": {"email": {"integerValue": "1", "meaning": 1}}}, "meaning": 20},
    {"entityValue": {"properties": {"": {"stringValue": "e"}}}, "meaning": 20},
    {"entityValue": {"properties": {"__x__": {"stringValue": "e"}}}, "meaning": 20},
    {"entityValue": {"key": {"path": [{"kind": "K", "name": "x"}]}, "properties": {"email": {"stringValue": "e", "excludeFromIndexes": True}}}, "meaning": 20},
    {"NoneValue": None, "meaning": 38},
    {"NoneValue": None, "meaning": 39},
    {"integerValue": "1", "meaning": 36},
    {"geoPointValue": {"latitude": "NaN"}},
    {"geoPointValue": {"longitude": "NaN"}},
    {"geoPointValue": {"latitude": "NaN", "longitude": 181}},
    {"entityValue": {"key": {"path": [{"kind": "K"}, {"kind": "K"}]}}},
    {"entityValue": {"key": {"path": []}}},
    {"entityValue": {"properties": {"": {"integerValue": "1"}}}, "meaning": 14},
    {"stringValue": "s" * 1501, "meaning": 14},
    {"geoPointValue": {"latitude": 91}, "meaning": 14},
    {"entityValue": {"key": {"path": []}}, "meaning": 14},
    {"keyValue": {"path": [{"kind": "K"}]}, "meaning": 14},
    {"keyValue": {"path": [{"kind": "K", "name": "x"}], "partitionId": {"namespaceId": "é"}}, "meaning": 14},
    {"arrayValue": {"values": [{"keyValue": {"path": [{"kind": "K"}]}}]}, "meaning": 14},
    {"arrayValue": {"values": [{"integerValue": "1"}]}, "excludeFromIndexes": True, "meaning": 14},
]
# Each meaning, -1 to 41, on a value of each type.
MEANING_TYPES = {
    "an integer": ONE, "a string": {"stringValue": "x"}, "a blob": {"blobValue": "YQ=="},
    "an entity": {"entityValue": {}}, "null": {"nullValue": None}, "a point": {"geoPointValue": {"latitude": 1}},
    "a key": {"keyValue": key("K", "a")}, "a timestamp": {"timestampValue": "2020-01-01T00:00:00Z"},
    "an array": {"arrayValue": {"values": [{"doubleValue": 1}]}},
}


def nontx(*mutations):
    return ("commit", {"mode": "NON_TRANSACTIONAL", "mutations": list(mutations)})


def tx(*mutations):
    return ("commit", {"mode": "TRANSACTIONAL", "transaction": "{tx}", "mutations": list(mutations)})


BEGIN = ("beginTransaction", {})
FAIL = {"conflictResolutionStrategy": "FAIL"}


def look(*names):
    return ("lookup", {"keys": [key("K", n) for n in names]})


def op_of(operation, name):
    """A mutation of `K/<name>`: "an insert", "an update", "an upsert" or "a delete"."""
    verb = operation.split()[-1]
    return {"delete": key("K", name)} if verb == "delete" else {verb: {"key": key("K", name), "properties": {"x": ONE}}}


# Requests in turn, in one project after `SEED`: how mutations apply, and base versions. `{tx}`
# stands for the transaction the last `beginTransaction` began.
SEQUENCES = [
    ("a non-transactional commit keeps the mutations before one that fails", [
        nontx({"upsert": {"key": key("K", "x")}}, {"update": {"key": key("K", "nothing")}}), look("x")]),
    ("a transaction writes nothing when a mutation fails", [
        BEGIN, tx({"upsert": {"key": key("K", "y")}}, {"update": {"key": key("K", "nothing")}}), look("y")]),
    ("a transaction's mutations see those before them", [
        BEGIN, tx({"insert": {"key": key("K", "f")}}, {"update": {"key": key("K", "f"), "properties": {"x": ONE}}}),
        look("f")]),
    ("an upsert, then a delete, in a transaction", [
        BEGIN, tx({"upsert": {"key": key("K", "d")}}, {"delete": key("K", "d")}), look("d")]),
    ("a delete, then an upsert, in a transaction", [
        BEGIN, tx({"delete": key("K", "b")}, {"upsert": {"key": key("K", "b"), "properties": {"z": ONE}}}),
        look("b")]),
    ("a base version that does not match is written over", [
        nontx({"upsert": {"key": key("K", "b"), "properties": {"a": {"integerValue": "2"}}}, "baseVersion": "7"}),
        nontx({"update": {"key": key("K", "b"), "properties": {"a": {"integerValue": "3"}}}, "baseVersion": "7",
               "conflictResolutionStrategy": "SERVER_VALUE"}),
        nontx({"delete": key("K", "b"), "updateTime": "2001-01-01T00:00:00Z"}), look("b")]),
    ("FAIL against the stored version", [
        nontx({"upsert": {"key": key("K", "m")}, "baseVersion": "0", **FAIL}),
        nontx({"upsert": {"key": key("K", "n")}, "baseVersion": "7", **FAIL}),
        nontx({"upsert": {"key": key("K", "b")}, "baseVersion": "7", **FAIL}),
        nontx({"delete": key("K", "b"), "baseVersion": "7", **FAIL}),
        nontx({"insert": {"key": key("K", "b")}, "baseVersion": "0", **FAIL}),
        nontx({"update": {"key": key("K", "nothing")}, "baseVersion": "7", **FAIL}),
        nontx({"upsert": {"key": key("K", "b")}, "updateTime": "2001-01-01T00:00:00Z", **FAIL}),
        nontx({"delete": key("K", "zz"), "baseVersion": "0", **FAIL}), look("b", "m", "n")]),
    ("read times about the epoch", [
        ("lookup", {"keys": [key("K", "b")], "readOptions": {"readTime": "1970-01-01T00:00:00Z"}}),
        ("lookup", {"keys": [key("K", "b")], "readOptions": {"readTime": "1970-01-01T00:00:00.000001Z"}}),
        ("lookup", {"keys": [key("K", "b")], "readOptions": {"readTime": "1969-12-31T23:59:59.999999Z"}})]),
    # One entity's key written two ways: which keys a commit's check of mutations affecting one
    # entity takes for the same, and how the mutations apply when it takes them for two.
    ("a delete of a key with an empty partition, then an upsert of the key without one", [
        nontx({"delete": {**key("K", "c"), "partitionId": {}}}, {"upsert": {"key": key("K", "c"), "properties": {"x": ONE}}}),
        look("c")]),
    ("an upsert of a key with an empty partition, then an insert of the key without one", [
        nontx({"upsert": {"key": {**key("K", "e"), "partitionId": {}}}}, {"insert": {"key": key("K", "e")}}), look("e")]),
    ("an upsert with an empty partition, an update of a key not there, an upsert without", [
        nontx({"upsert": {"key": {**key("K", "k"), "partitionId": {}}}}, {"update": {"key": key("K", "nothing")}},
              {"upsert": {"key": key("K", "k")}}), look("k")]),
    ("keys naming the project, and not", [
        nontx({"upsert": {"key": key("K", "g", project="{project}")}}, {"upsert": {"key": key("K", "g")}}), look("g")]),
    ("keys naming the default namespace, and with an empty partition", [
        nontx({"upsert": {"key": key("K", "h", ns="")}}, {"upsert": {"key": {**key("K", "h"), "partitionId": {}}}}),
        look("h")]),
    ("keys naming the default database, and with an empty partition", [
        nontx({"upsert": {"key": key("K", "i", database="")}}, {"upsert": {"key": {**key("K", "i"), "partitionId": {}}}}),
        look("i")]),
    ("keys naming the project, with the default namespace and without", [
        nontx({"upsert": {"key": key("K", "j", ns="", project="{project}")}},
              {"upsert": {"key": key("K", "j", project="{project}")}}), look("j")]),
    ("keys naming the project, and a namespace", [
        nontx({"upsert": {"key": key("K", "l", ns="n", project="{project}")}}, {"upsert": {"key": key("K", "l", ns="n")}}),
        ("lookup", {"keys": [key("K", "l", ns="n")]})]),
    ("a key by ID with an empty partition, and without", [
        nontx({"upsert": {"key": {**key("K", 7), "partitionId": {}}}}, {"delete": key("K", 7)}),
        ("lookup", {"keys": [key("K", 7)]})]),
    ("a key twice, with an empty partition both times", [
        nontx({"upsert": {"key": {**key("K", "o"), "partitionId": {}}}}, {"upsert": {"key": {**key("K", "o"), "partitionId": {}}}}),
        look("o")]),
    ("a key with an empty partition and without, in a transaction", [
        BEGIN, tx({"upsert": {"key": {**key("K", "p"), "partitionId": {}}}}, {"insert": {"key": key("K", "p")}}), look("p")]),
    ("an insert twice in a transaction already committed", [
        BEGIN, tx({"upsert": {"key": key("K", "r")}}), tx({"insert": {"key": key("K", "s")}}, {"insert": {"key": key("K", "s")}}),
        look("r", "s")]),
    ("a transaction after an insert twice in it", [
        BEGIN, tx({"insert": {"key": key("K", "u")}}, {"insert": {"key": key("K", "u")}}), tx({"upsert": {"key": key("K", "u")}}),
        look("u")]),
    ("an insert twice in a transaction rolled back", [
        BEGIN, ("rollback", {"transaction": "{tx}"}),
        tx({"insert": {"key": key("K", "t")}}, {"insert": {"key": key("K", "t")}}), look("t")]),
] + [
    # Two mutations of one entity in a transaction, of one there (`K/b`) and of one not (`K/q`).
    (f"in a transaction: {first}, then {then}, of an entity {where}", [
        BEGIN, tx(op_of(first, name), op_of(then, name)), look(name)])
    for name, where in (("b", "there"), ("q", "not there"))
    for first, then in itertools.product(("an insert", "an update", "an upsert", "a delete"), repeat=2)
] + [
    # And with base versions and update times: which preconditions of one entity may differ.
    (f"in a transaction: two upserts, {name}", [BEGIN, tx(*mutations), look("b")])
    for name, mutations in (
        ("a base version on the first", ({"upsert": {"key": key("K", "b")}, "baseVersion": "1"}, {"upsert": {"key": key("K", "b")}})),
        ("a base version on the second", ({"upsert": {"key": key("K", "b")}}, {"upsert": {"key": key("K", "b")}, "baseVersion": "1"})),
        ("the same base version on both", ({"upsert": {"key": key("K", "b")}, "baseVersion": "1"},
                                           {"upsert": {"key": key("K", "b")}, "baseVersion": "1"})),
        ("other base versions", ({"upsert": {"key": key("K", "b")}, "baseVersion": "1"},
                                 {"upsert": {"key": key("K", "b")}, "baseVersion": "2"})),
        ("base version 0 on the first", ({"upsert": {"key": key("K", "b")}, "baseVersion": "0"}, {"upsert": {"key": key("K", "b")}})),
        ("an update time on the second", ({"upsert": {"key": key("K", "b")}},
                                          {"upsert": {"key": key("K", "b")}, "updateTime": "2001-01-01T00:00:00Z"})),
        ("an update time on the first", ({"upsert": {"key": key("K", "b")}, "updateTime": "2001-01-01T00:00:00Z"},
                                         {"upsert": {"key": key("K", "b")}})),
        ("the same update time on both", ({"upsert": {"key": key("K", "b")}, "updateTime": "2001-01-01T00:00:00Z"},
                                          {"upsert": {"key": key("K", "b")}, "updateTime": "2001-01-01T00:00:00Z"})),
        ("other update times", ({"upsert": {"key": key("K", "b")}, "updateTime": "2001-01-01T00:00:00Z"},
                                {"upsert": {"key": key("K", "b")}, "updateTime": "2002-01-01T00:00:00Z"})),
        ("a base version, then an update time", ({"upsert": {"key": key("K", "b")}, "baseVersion": "1"},
                                                 {"upsert": {"key": key("K", "b")}, "updateTime": "2001-01-01T00:00:00Z"})),
        ("an update time, then a base version", ({"upsert": {"key": key("K", "b")}, "updateTime": "2001-01-01T00:00:00Z"},
                                                 {"upsert": {"key": key("K", "b")}, "baseVersion": "1"})),
        ("an upsert, then an insert with another base version", ({"upsert": {"key": key("K", "b")}, "baseVersion": "1"},
                                                                 {"insert": {"key": key("K", "b")}, "baseVersion": "2"})),
    )
] + [
    ("names of entity values", [
        nontx({"upsert": {"key": key("K", "a"), "properties": {"e": {"entityValue": {"properties": {
            "q" * 1498: ONE}}}}}}),
        nontx({"upsert": {"key": key("K", "a"), "properties": {"e": {"entityValue": {"properties": {
            "q" * 1499: ONE}}}}}}),
        nontx({"upsert": {"key": key("K", "a"), "properties": {"e": {"arrayValue": {"values": [{"entityValue": {
            "properties": {"q" * 1499: ONE}}}]}}}}}),
        nontx({"upsert": {"key": key("K", "a"), "properties": {"e": {"entityValue": {"properties": {
            "__q__" + "q" * 1500: ONE}}}}}}),
        nontx({"upsert": {"key": key("K", "a"), "properties": {"e" * 1501: {"entityValue": {"properties": {
            "q": ONE}}}}}})]),
]

SEED = {"mode": "NON_TRANSACTIONAL", "mutations": [{"upsert": {"key": key("K", "b"), "properties": {"a": ONE}}}]}


def mutation(problem, default_key):
    p = dict(problem)
    op = p.pop("op", "upsert")
    k = p.pop("key", default_key)
    properties = p.pop("properties", {})
    if op is None:
        return p
    if op == "delete":
        return {"delete": k, **p}
    entity = {"properties": properties}
    if k is not None:
        entity["key"] = k
    return {op: entity, **p}


def fits(a, b):
    return not ((set(a) & set(b)) - {"properties"})


def merged(a, b):
    out = dict(a)
    for part, value in b.items():
        out[part] = {**out[part], **value} if part == "properties" and part in out else value
    return out


def commit(*mutations, request=None):
    body = {"mode": "NON_TRANSACTIONAL", "mutations": list(mutations)}
    for part, value in (request or {}).items():
        if part == "more":
            body["mutations"] = body["mutations"] + value
        elif value is None:
            body.pop(part, None)
        else:
            body[part] = value
    return body


def lookup(*problems):
    body = {"keys": []}
    for p in problems:
        for part, value in p.items():
            if part == "key":
                body["keys"].append(value)
                if p.get("twice"):
                    body["keys"].append(value)
            elif part == "readOptions":
                body.setdefault("readOptions", {}).update(value)
            elif part == "propertyMask":
                body["propertyMask"] = value
    if not any("keys" in p for p in problems) and not body["keys"]:
        body["keys"].append(key("K", "b"))
    return body


def cases():
    a, b = key("K", "a"), key("K", "b")
    out = []
    for name, p in MUTATION.items():
        out.append((f"commit: {name}", "commit", commit(mutation(p, a))))
    for (n1, p1), (n2, p2) in itertools.permutations(MUTATION.items(), 2):
        out.append((f"commit: {n1}, then {n2}", "commit", commit(mutation(p1, a), mutation(p2, b))))
    for (n1, p1), (n2, p2) in itertools.permutations(MUTATION.items(), 2):
        if fits(p1, p2):
            out.append((f"commit: {n1} with {n2}", "commit", commit(mutation(merged(p1, p2), a))))
    for (n1, r), (n2, p) in itertools.product(REQUEST.items(), MUTATION.items()):
        out.append((f"commit: {n1}, {n2}", "commit", commit(mutation(p, a), request=r)))
    for (n1, r1), (n2, r2) in itertools.permutations(REQUEST.items(), 2):
        if not (set(r1) & set(r2)):
            out.append((f"commit: {n1}, {n2}", "commit", commit({"upsert": {"key": a}}, request={**r1, **r2})))
    for name, p in LOOKUP.items():
        out.append((f"lookup: {name}", "lookup", lookup(p)))
    for (n1, p1), (n2, p2) in itertools.permutations(LOOKUP.items(), 2):
        if not (set(p1) & set(p2) & {"keys", "propertyMask", "readOptions"}):
            out.append((f"lookup: {n1}, then {n2}", "lookup", lookup(p1, p2)))
    for name, verb, body in ALONE:
        out.append((f"{verb}: {name}", verb, body))
    for n, value in enumerate(VALUES):
        out.append((f"commit: value {n}", "commit", commit({"upsert": {"key": a, "properties": {"v": value}}})))
    for meaning in range(-1, 42):
        for name, value in MEANING_TYPES.items():
            out.append((f"commit: {name} meaning {meaning}", "commit",
                        commit({"upsert": {"key": a, "properties": {"v": {**value, "meaning": meaning}}}})))
    return out


def compress(text):
    """Runs of 200 or more of one character as `{repeat:<c>:<n>}`."""
    return re.sub(r"(.)\1{199,}", lambda m: f"{{repeat:{m.group(1)}:{len(m.group(0))}}}", text)


# The stored version a `FAIL` strategy prints: a time in microseconds.
STORED = re.compile(r"the stored version \(\d{16}\)")


def masked(text, project):
    text = STORED.sub("the stored version (<version>)", text)
    text = VERSION.sub(lambda m: f'"{m.group(1)}": "<version>"', mask(text, project))
    return CURSOR.sub(lambda m: f'"{m.group(1)}": "<cursor>"', text)


CONNECTION = []


def call(project, verb, body):
    """One request, on a connection kept open: thousands of new ones would use up local ports."""
    for attempt in range(2):
        if not CONNECTION:
            CONNECTION.append(http.client.HTTPConnection(*HOST.split(":"), timeout=60))
        conn = CONNECTION[0]
        try:
            conn.request("POST", f"/v1/projects/{project}:{verb}", body=json.dumps(body).encode(), headers=JSON)
            r = conn.getresponse()
            return r.status, r.getheader("content-type"), r.read().decode()
        except (http.client.HTTPException, OSError):
            conn.close()
            CONNECTION.clear()
            if attempt:
                raise


def main():
    recorded = []
    for n, (name, verb, body) in enumerate(cases()):
        project = f"cc{RUN}-{n}"
        status, _, text = call(project, "commit", SEED)
        assert status == 200, text
        status, ctype, text = call(project, verb, body)
        recorded.append({"name": name, "path": f"/v1/projects/{{project}}:{verb}",
                         "body": json.loads(compress(json.dumps(body))),
                         "outcome": {"status": status, "contentType": ctype,
                                     "body": compress(masked(text, project))}})
    for n, (name, steps) in enumerate(SEQUENCES):
        project = f"cs{RUN}-{n}"
        status, _, text = call(project, "commit", SEED)
        assert status == 200, text
        transaction = None
        recorded_steps = []
        for verb, body in steps:
            sent = json.loads(json.dumps(body).replace("{tx}", transaction or "{tx}").replace("{project}", project))
            status, ctype, text = call(project, verb, sent)
            if verb == "beginTransaction":
                transaction = json.loads(text)["transaction"]
            recorded_steps.append({"path": f"/v1/projects/{{project}}:{verb}", "body": json.loads(compress(json.dumps(body))),
                                   "outcome": {"status": status, "contentType": ctype,
                                               "body": compress(masked(text, project))}})
        recorded.append({"name": f"sequence: {name}", "steps": recorded_steps})
    sys.stdout.write('{\n "oracle": "cloud-firestore-emulator v1.22.0 (sha256 '
                     '9b6498b7f62714d67f48f59b3818883cd682dbcd46b9f59511de81c97bb5166c)",\n'
                     ' "generated_by": "tools/oracle/datastore_commit_checks.py",\n'
                     f' "every_case": {json.dumps(EVERY_CASE)},\n "seed": {json.dumps(SEED)},\n "cases": [\n')
    sys.stdout.write(",\n".join("  " + json.dumps(c, ensure_ascii=False, separators=(",", ":")) for c in recorded))
    sys.stdout.write("\n ]\n}\n")


if __name__ == "__main__":
    main()
