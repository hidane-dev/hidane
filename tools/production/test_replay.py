"""Tests of tools/production/replay.py against a stand-in for production on 127.0.0.1."""

import base64
import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import commits  # noqa: E402
import datastore  # noqa: E402
import id_tokens  # noqa: E402
import release  # noqa: E402
import replay  # noqa: E402
from test_indexes import index_link  # noqa: E402

PROJECT = "own-project"
# The version of what the Datastore-mode stand-in writes: the microseconds of its time,
# 2026-01-01T00:00:01Z.
WRITTEN = "1767225601000000"


def partitions(value):
    """Every `partitionId` in a request."""
    if isinstance(value, dict):
        yield from ([value["partitionId"]] if isinstance(value.get("partitionId"), dict) else [])
        for v in value.values():
            yield from partitions(v)
    elif isinstance(value, list):
        for v in value:
            yield from partitions(v)


class StandIn(BaseHTTPRequestHandler):
    """Answers as a database holding `documents`; records what it was sent."""

    documents = {}
    seen = []
    commits = 0
    targets = []
    listened = []
    # The Rules API's rulesets (name: content), the project's release (a ruleset's name), what it
    # released, in order, and how many requests after a release the one before still decides.
    rulesets = {}
    release = None
    released = []
    lag = 0
    lagging = 0
    # A Datastore-mode database's entities (by namespace and path), and how many IDs it allocated.
    entities = {}
    allocated = 0
    transactions = 0
    # Whether it stores arrays in arrays, as production has since late October 2026 (D119); and
    # how many more commits holding a text it refuses with 429 (-1: every one).
    nested_arrays = False
    throttle = {}
    # The claims of the custom tokens it signed, and the ID tokens it issued (`Bearer …`: uid).
    signed = []
    id_tokens = {}

    def log_message(self, *args):
        pass

    def answer(self, status, body):
        data = json.dumps(body, indent=2).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=UTF-8")
        self.end_headers()
        self.wfile.write(data)

    @staticmethod
    def refused(write):
        """Why production refuses a write of `cc` or a name `lacks-a-slash`, as a status, or None:
        a value too long (here 50 characters), or an update of a missing document."""
        name = write.get("update", {}).get("name", "")
        if name.endswith("/documents/lacks-a-slash"):
            return {"code": 3, "message": f'Document name "{name}" lacks "/" at index {len(name)}.'}
        if "/documents/cc/" not in name:
            return None
        if '"' + "x" * 50 in json.dumps(write):
            return {"code": 3, "message": f"Document '{name}' cannot be written because its size (1,200,058 bytes) "
                                          "exceeds the maximum allowed size of 1,048,576 bytes."}
        if write.get("currentDocument", {}).get("exists") and name not in StandIn.documents:
            return {"code": 5, "message": f"No document to update: {name}"}
        return None

    def handle_one(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        if self.headers.get("Content-Type") == "application/x-protobuf":
            StandIn.seen.append((self.command, self.path, self.headers.get("Authorization"), raw))
            return self.protobuf(raw)
        body = raw.decode() if length else None
        StandIn.seen.append((self.command, self.path, self.headers.get("Authorization"), body))
        root = f"/v1/projects/{PROJECT}/databases/(default)/documents"
        if self.path.startswith("/google.firestore.v1.Firestore/Listen/channel"):
            return self.channel(body)
        if self.path == f"/v1/projects/{PROJECT}:test":
            return self.rules_api(json.loads(body))
        if self.path.startswith("/v1/projects/-/serviceAccounts/") and self.path.endswith(":signJwt"):
            return self.sign(body)
        if self.path == "/v1/accounts:signInWithCustomToken":
            return self.sign_in(body)
        if self.path.startswith((f"/v1/projects/{PROJECT}/rulesets", f"/v1/projects/{PROJECT}/releases")):
            return self.deployments(body)
        verb = re.fullmatch(rf"/v1/projects/{PROJECT}:(lookup|commit|runQuery|allocateIds|beginTransaction|rollback)", self.path)
        if verb:
            return self.datastore(verb.group(1), body)
        if f"/v1/projects/{PROJECT}/databases/ds/" in self.path:
            return self.answer(400, {"error": {"code": 400, "status": "FAILED_PRECONDITION", "message":
                "The Cloud Firestore API is not available for Firestore in Datastore Mode database "
                f"projects/{PROJECT}/databases/ds."}})
        user = StandIn.id_tokens.get(self.headers.get("Authorization"))
        if (self.headers.get("Authorization") is None or user is not None) and not self.decided(user):
            # A streamed method's error inside an array (D098).
            denied = {"error": {"code": 403, "message": "Missing or insufficient permissions.", "status": "PERMISSION_DENIED"}}
            return self.answer(403, [denied] if self.path.endswith((":runQuery", ":runAggregationQuery", ":batchGet")) else denied)
        if self.path.endswith(":listCollectionIds"):
            parent = urllib.parse.unquote(self.path[len("/v1/"):-len(":listCollectionIds")]) + "/"
            ids = sorted({n[len(parent):].split("/")[0] for n in StandIn.documents if n.startswith(parent)})
            return self.answer(200, {"collectionIds": ids} if ids else {})
        if self.command == "GET" and "showMissing=true" in self.path:
            # The collection's documents, and the missing ones that have documents below them.
            prefix = urllib.parse.unquote(self.path.split("?")[0][len("/v1/"):]) + "/"
            names = sorted({prefix + n[len(prefix):].split("/")[0] for n in StandIn.documents if n.startswith(prefix)})
            return self.answer(200, {"documents": [{"name": n} for n in names]} if names else {})
        if self.path == f"{root}:commit":
            throttled = next((text for text, n in StandIn.throttle.items() if text in body and n), None)
            if throttled:
                StandIn.throttle[throttled] -= 1
                return self.answer(429, {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message":
                    "This database has exceeded their maximum bandwidth for writes, please retry with exponential backoff."}})
            if '"xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx' in body:
                # As production refuses a document over 1 MiB, here one with a string of 50 characters.
                name = json.loads(body)["writes"][0]["update"]["name"]
                return self.answer(400, {"error": {"code": 400, "status": "INVALID_ARGUMENT", "message":
                    f"Document '{name}' cannot be written because its size (1,200,058 bytes) exceeds the maximum "
                    "allowed size of 1,048,576 bytes."}})
            if '"arrayValue": {"values": [{"arrayValue"' in body and not StandIn.nested_arrays:
                return self.answer(400, {"error": {"code": 400, "message": "Nested arrays are not allowed",
                                                   "status": "INVALID_ARGUMENT"}})
            for write in json.loads(body)["writes"]:
                refused = self.refused(write)
                if refused:
                    return self.answer({3: 400, 5: 404}[refused["code"]], {"error": {
                        "code": {3: 400, 5: 404}[refused["code"]], "message": refused["message"],
                        "status": {3: "INVALID_ARGUMENT", 5: "NOT_FOUND"}[refused["code"]]}})
            StandIn.commits += 1
            now = f"2026-01-01T00:00:{StandIn.commits:02d}.000001Z"
            results = []
            for write in json.loads(body)["writes"]:
                if "update" in write:
                    StandIn.documents[write["update"]["name"]] = {"fields": write["update"].get("fields", {}), "time": now}
                    results.append({"updateTime": now})
                elif "verify" in write:
                    # The document's time, or for a missing one the commit's (D128).
                    results.append({"updateTime": StandIn.documents.get(write["verify"], {}).get("time", now)})
                else:
                    results.append({})
                StandIn.documents.pop(write.get("delete"), None)
            return self.answer(200, {"writeResults": results, "commitTime": now})
        if self.path == f"{root}:batchWrite":
            throttled = next((text for text, n in StandIn.throttle.items() if text in body and n), None)
            if throttled:
                # Production answers so, each write refused for the database's bandwidth.
                StandIn.throttle[throttled] -= 1
                writes = json.loads(body)["writes"]
                return self.answer(200, {"writeResults": [{} for _ in writes], "status": [{"code": 8, "message":
                    "This database has exceeded their maximum bandwidth for writes, please retry with exponential "
                    "backoff."} for _ in writes]})
            # Each write on its own: refused, or applied.
            results, statuses = [], []
            for write in json.loads(body)["writes"]:
                nested = '"arrayValue": {"values": [{"arrayValue"' in json.dumps(write) and not StandIn.nested_arrays
                refused = {"code": 3, "message": "Nested arrays are not allowed"} if nested else self.refused(write)
                if refused:
                    results.append({})
                    statuses.append(refused)
                    continue
                StandIn.documents[write["update"]["name"]] = {"fields": write["update"].get("fields", {}),
                                                             "time": "2026-01-01T00:00:00.000001Z"}
                results.append({"updateTime": "2026-01-01T00:00:00.000001Z"})
                statuses.append({})
            return self.answer(200, {"writeResults": results, "status": statuses})
        path = urllib.parse.unquote(self.path.split("?")[0][len("/v1/"):])
        below = path.split("/documents/", 1)[1].split("/") if "/documents/" in path else []
        if self.command == "GET" and "showMissing" not in self.path and (path.endswith("/") or len(below) % 2):
            # ListDocuments: a collection's documents, or without a collection ID (a path that ends
            # with a slash) those right below the parent, by name.
            prefix, depth = (path, 1) if path.endswith("/") else (path + "/", 0)
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            names = sorted(n for n in StandIn.documents if n.startswith(prefix) and n[len(prefix):].count("/") == depth)
            size, start = int(query.get("pageSize", ["0"])[0]), int(query.get("pageToken", ["0"])[0])
            page = names[start:start + size] if size else names[start:]
            listing = {"documents": [{"name": n, "fields": StandIn.documents[n]["fields"]} for n in page]} if page else {}
            if size and start + size < len(names):
                listing["nextPageToken"] = str(start + size)
            return self.answer(200, listing)
        name = urllib.parse.unquote(self.path.split("?")[0][len("/v1/"):])
        if self.command == "GET" and name in StandIn.documents:
            document = StandIn.documents[name]
            return self.answer(200, {"name": name, "fields": document["fields"], "createTime": document.get("time"),
                                     "updateTime": document.get("time")})
        if self.path.endswith(":batchGet"):
            # As production answers: a transaction it began in an element of its own, first.
            request = json.loads(body)
            now = "2026-01-01T00:00:00Z"
            results = [{"found": {"name": n, "fields": StandIn.documents[n]["fields"]}, "readTime": now}
                       if n in StandIn.documents else {"missing": n, "readTime": now} for n in request["documents"]]
            return self.answer(200, ([{"transaction": "dHgx"}] if "newTransaction" in request else []) + results)
        if self.path.endswith(":rollback"):
            return self.answer(200, {})
        if self.path.endswith((":runQuery", ":runAggregationQuery")):
            # As production answers: no `done`, an offset's count in a result of its own.
            parent, verb = urllib.parse.unquote(self.path[len("/v1/"):]).rsplit(":", 1)
            # As proto3 JSON, field names in either spelling: `structured_query` or `structuredQuery`.
            request = json.loads(re.sub(r'"(\w+)":', lambda m: '"%s":' % re.sub(r"_(\w)", lambda c: c.group(1).upper(), m.group(1)), body))
            query = request.get("structuredQuery") or request["structuredAggregationQuery"]["structuredQuery"]
            if "collectionId" not in query["from"][0]:
                # Every collection below the parent, by name, as the replay's emptying asks.
                after = query.get("startAt", {}).get("values", [{}])[0].get("referenceValue", "")
                names = sorted(n for n in StandIn.documents if n.startswith(parent + "/") and n > after)
                return self.answer(200, [{"document": {"name": n}, "readTime": "2026-01-01T00:00:00Z"}
                                         for n in names[:query["limit"]]] or [{"readTime": "2026-01-01T00:00:00Z"}])
            collection = query["from"][0]["collectionId"]
            if collection == "ix":
                link = index_link(PROJECT, "ix", [("a", 1), ("__name__", 1)])
                return self.answer(400, [{"error": {"code": 400, "message": f"The query requires an index. You can create it here: {link}",
                                                    "status": "FAILED_PRECONDITION"}}])
            if query["from"][0].get("allDescendants"):
                names = sorted(n for n in StandIn.documents if n.split("/")[-2] == collection)
            else:
                names = sorted(n for n in StandIn.documents if n.rsplit("/", 1)[0] == f"{parent}/{collection}")
            if query.get("orderBy"):
                # Numbers by value, then arrays.
                names.sort(key=lambda n: (0, int(v["integerValue"])) if "integerValue" in (v := StandIn.documents[n]["fields"]["v"])
                           else (1, 0))
            now = "2026-01-01T00:00:00Z"
            if verb == "runAggregationQuery":
                return self.answer(200, [{"result": {"aggregateFields": {"n": {"integerValue": str(len(names))}}}, "readTime": now}])
            offset = query.get("offset", 0)
            results = [{"readTime": now, "skippedResults": offset}] if offset else []
            results += [{"document": {"name": n, "fields": StandIn.documents[n]["fields"], "createTime": now, "updateTime": now},
                         "readTime": now} for n in names[offset:]]
            return self.answer(200, results or [{"readTime": now}])
        if self.command == "PATCH":
            name = f"projects/{PROJECT}/databases/(default)/documents/" + self.path.split("/documents/")[1]
            StandIn.documents[name] = json.loads(body)
            return self.answer(200, {"name": name, "fields": json.loads(body).get("fields", {}),
                                     "createTime": "2026-01-01T00:00:00Z", "updateTime": "2026-01-01T00:00:00Z"})
        return self.answer(404, {"error": {"code": 404, "message": "not found", "status": "NOT_FOUND"}})

    def rules_api(self, request):
        """As the Rules API answers `projects.test`: `bad(` does not compile, `foo()` and `&& 1`
        warn; a test passes for `true`, or for a document whose ID the ruleset names (`'x'`), and
        fails where the ruleset calls `debug()`, which the API does not have. It takes one file,
        which is not empty, and refuses fields it does not know."""
        def refused(message, details=False):
            error = {"code": 400, "message": message, "status": "INVALID_ARGUMENT"}
            if details:
                error["details"] = [{"@type": "type.googleapis.com/google.rpc.BadRequest"}]
            return self.answer(400, {"error": error})
        unknown = sorted(request.keys() - {"source", "testSuite"})
        if unknown:
            return refused(f'Invalid JSON payload received. Unknown name "{unknown[0]}": Cannot find field.', True)
        files = request["source"]["files"]
        if len(files) > 1:
            return refused("Currently only one file source can be passed to firebase rules.")
        if not files[0].get("content"):
            return refused("Content must not be blank.")
        source = files[0]["content"]
        at = {"fileName": files[0]["name"], "line": 5, "column": 22, "currentOffset": 137, "endOffset": 139}
        issues = [{"sourcePosition": at, "description": "mismatched input", "severity": "ERROR"}] if "bad(" in source else []
        issues += [{"sourcePosition": at, "description": "Invalid function name: foo.", "severity": "WARNING"}] if "foo()" in source else []
        issues += [{"description": "Invalid type.", "severity": "WARNING"}] if "&& 1" in source else []
        answer = {"issues": issues} if issues else {}
        if any(i["severity"] == "ERROR" for i in issues):
            return self.answer(200, answer)
        cases = request.get("testSuite", {}).get("testCases", [])
        if cases and "debug(" in source:
            answer["testResults"] = [{"state": "FAILURE", "debugMessages": [
                "Error: firestore.rules line [5], column [22]. Function not found error: Name: [debug]."]} for _ in cases]
        elif cases:
            answer["testResults"] = [{"state": "SUCCESS" if "if true;" in source or "'" + c["request"]["path"].rsplit("/", 1)[1] + "'" in source
                                      else "FAILURE"} for c in cases]
        return self.answer(200, answer)

    def deployments(self, body):
        """As the Rules API keeps rulesets and the project's release: a ruleset that does not
        compile (`bad(`) is refused, and one the release uses is not deleted."""
        kind, _, rest = self.path.split("?")[0][len(f"/v1/projects/{PROJECT}/"):].partition("/")
        missing = {"error": {"code": 404, "message": "not found", "status": "NOT_FOUND"}}
        if kind == "rulesets" and self.command == "POST":
            content = json.loads(body)["source"]["files"][0]["content"]
            if "bad(" in content:
                return self.answer(400, {"error": {"code": 400, "message": "Syntax error", "status": "INVALID_ARGUMENT"}})
            name = f"projects/{PROJECT}/rulesets/made-{len(StandIn.released)}-{len(StandIn.rulesets)}-{time.monotonic_ns()}"
            StandIn.rulesets[name] = content
            return self.answer(200, {"name": name, "createTime": "2026-01-01T00:00:00Z"})
        if kind == "rulesets" and not rest:
            return self.answer(200, {"rulesets": [{"name": n} for n in sorted(StandIn.rulesets)]})
        if kind == "rulesets":
            name = f"projects/{PROJECT}/rulesets/{rest}"
            if name not in StandIn.rulesets:
                return self.answer(404, missing)
            if self.command == "DELETE":
                if StandIn.release == name:
                    return self.answer(400, {"error": {"code": 400, "message": "in use", "status": "FAILED_PRECONDITION"}})
                del StandIn.rulesets[name]
                return self.answer(200, {})
            return self.answer(200, {"name": name, "source": {"files": [{"name": "firestore.rules", "content": StandIn.rulesets[name]}]}})
        if self.command in ("GET", "DELETE") and StandIn.release is None:
            return self.answer(404, missing)
        if self.command == "DELETE":
            StandIn.release = None
            return self.answer(200, {})
        if self.command == "POST" and StandIn.release is not None:
            return self.answer(409, {"error": {"code": 409, "message": "exists", "status": "ALREADY_EXISTS"}})
        if self.command == "PATCH" and StandIn.release is None:
            return self.answer(404, missing)
        if self.command in ("POST", "PATCH"):
            request = json.loads(body)
            StandIn.release = request.get("release", request)["rulesetName"]
            StandIn.released.append(StandIn.rulesets[StandIn.release])
            StandIn.lagging = StandIn.lag
        return self.answer(200, {"name": f"projects/{PROJECT}/releases/cloud.firestore", "rulesetName": StandIn.release})

    def sign(self, body):
        """As IAM's `signJwt`, for the token's service account: the claims, as the token's payload."""
        if self.headers.get("Authorization") != "Bearer a-token":
            return self.answer(403, {"error": {"code": 403, "message": "Permission denied", "status": "PERMISSION_DENIED"}})
        claims = json.loads(json.loads(body)["payload"])
        StandIn.signed.append(claims)
        payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
        return self.answer(200, {"keyId": "k", "signedJwt": f"h.{payload}.s"})

    def sign_in(self, body):
        """As Identity Toolkit's `signInWithCustomToken`, with the API key `an-api-key` and no
        credentials: an ID token for the custom token's uid."""
        if self.headers.get("X-Goog-Api-Key") != "an-api-key" or self.headers.get("Authorization"):
            return self.answer(400, {"error": {"code": 400, "message": "API key not valid. Please pass a valid API key.",
                                               "status": "INVALID_ARGUMENT"}})
        claims = json.loads(id_tokens.unpadded(json.loads(body)["token"].split(".")[1]))
        token = f"id-token-{len(StandIn.id_tokens)}-for-{claims['uid']}"
        StandIn.id_tokens[f"Bearer {token}"] = claims["uid"]
        return self.answer(200, {"idToken": token, "refreshToken": "r", "expiresIn": "3600", "isNewUser": False})

    def decided(self, user=None):
        """Whether the rules released allow a request without credentials, or of `user`'s ID
        token. The release before decides the first `lag` requests after each release, which has
        not reached every server. A rule is `allow <methods>: if <condition>` in
        `match /<collection>/{id}` or `match /{document=**}`, and a condition `true`, `false`,
        `resource.data.n == <n>`, `request.auth != null` or `request.auth.uid == '<uid>'`."""
        source = StandIn.rulesets.get(StandIn.release)
        if StandIn.lagging:
            StandIn.lagging -= 1
            source = StandIn.released[-2] if len(StandIn.released) > 1 else None
        if source is None:
            return False
        name = urllib.parse.unquote(self.path.split("?")[0][len("/v1/"):])
        if "/documents/" not in name:
            return False
        below = name.split("/documents/", 1)[1].split("/")
        document = StandIn.documents.get(name)
        op = {"GET": "get" if len(below) % 2 == 0 else "list", "DELETE": "delete"}.get(
            self.command, "update" if document else "create")
        for where, allows in re.findall(r"match /(\{document=\*\*\}|\w+)(?:/\{\w+\})? \{\s*((?:allow [^;]+;\s*)+)\}", source):
            if where not in ("{document=**}", below[0]):
                continue
            for methods, condition in re.findall(r"allow ([\w, ]+): if ([^;]+);", allows):
                methods = {m.strip() for m in methods.split(",")}
                if op not in methods and not ("read" in methods and op in ("get", "list")) and \
                        not ("write" in methods and op in ("create", "update", "delete")):
                    continue
                n = re.fullmatch(r"resource\.data\.n == (\d+)", condition.strip())
                uid = re.fullmatch(r"request\.auth\.uid == '(\w+)'", condition.strip())
                if condition.strip() == "true" or (n and document and
                                                   document["fields"].get("n", {}).get("integerValue") == n.group(1)) \
                        or (condition.strip() == "request.auth != null" and user is not None) \
                        or (uid and uid.group(1) == user):
                    return True
        return False

    def channel(self, body):
        """A WebChannel Listen stream, as production serves one: a session for the first request's
        target, then the stream, in frames: the target's documents by name, then `CURRENT`; or its
        removal (a collection `ix` needs an index, and one named `sel` stands for a projection)."""
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)

        def frames(chunks):
            text = json.dumps([[n, chunk] for n, chunk in enumerate(chunks)])
            data = f"{len(text)}\n{text}".encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("X-HTTP-Session-Id", "a-session")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        if "SID" not in query:
            form = urllib.parse.parse_qs(body)
            StandIn.listened.append(form["headers"][0])
            StandIn.targets.append(json.loads(form["req0___data__"][0])["addTarget"])
            return frames([["c", f"session-{len(StandIn.targets)}", "", 8, 15, 30000]])
        if query.get("TYPE") == ["terminate"]:
            return frames([])
        assert query.get("gsessionid") == ["a-session"]
        target = StandIn.targets[int(query["SID"][0].split("-")[1]) - 1]["query"]
        collection = target["structuredQuery"]["from"][0]["collectionId"]
        if collection in ("ix", "sel"):
            message = ("'select' clauses are not supported for real-time queries." if collection == "sel" else
                       "The query requires an index. You can create it here: " + index_link(PROJECT, "ix", [("a", 1), ("__name__", 1)]))
            return frames([[{"targetChange": {"targetChangeType": "REMOVE", "targetIds": [2], "cause": {"code": 9, "message": message}}}]])
        # A collection `qr` stands for `q` with the target reset once, its documents sent again.
        names = sorted(n for n in StandIn.documents if n.rsplit("/", 1)[0] == f"{target['parent']}/{collection.rstrip('r')}")
        changes = [[{"documentChange": {"document": {"name": n}, "targetIds": [2]}}] for n in names]
        if collection == "qr":
            changes += [[{"targetChange": {"targetChangeType": "RESET", "targetIds": [2]}}]] + changes
        return frames([[{"targetChange": {"targetChangeType": "ADD", "targetIds": [2]}}]] + changes
                      + [[{"targetChange": {"targetChangeType": "CURRENT", "targetIds": [2]}}]])

    def protobuf(self, raw):
        """Answers a request of the Datastore API in protobuf to the database `ds`, which its
        body names (`database_id`): `allocateIds` with a key of its own ID, the project and the
        database in its partition; a lookup with an error, a `google.rpc.Status`; any other with
        nothing."""
        def field(number, value):
            if isinstance(value, int):
                return datastore.encoded_varint(number << 3) + datastore.encoded_varint(value)
            value = value.encode() if isinstance(value, str) else value
            return datastore.encoded_varint(number << 3 | 2) + datastore.encoded_varint(len(value)) + value

        status, data = 200, b""
        if self.headers.get("x-goog-request-params") != f"project_id={PROJECT}&database_id=ds" or (9, b"ds") not in datastore.fields(raw):
            status, data = 400, field(1, 3) + field(2, "Not the database.")
        elif self.path == f"/v1/projects/{PROJECT}:allocateIds":
            StandIn.allocated += 1
            data = field(1, field(1, field(2, PROJECT) + field(3, "ds")) + field(2, field(1, "T") + field(2, 7000000000000000 + StandIn.allocated)))
        elif self.path == f"/v1/projects/{PROJECT}:lookup":
            status, data = 400, field(1, 3) + field(2, "Key path id is invalid. Must not be zero.")
        self.send_response(status)
        self.send_header("Content-Type", "application/x-protobuf")
        self.end_headers()
        self.wfile.write(data)

    def datastore(self, verb, body):
        """Answers as a Datastore-mode database `ds` holding `entities` (by namespace and path):
        lookups, commits (one that writes a key named `slow` after 1.2 s, as if it waited for a
        lock), queries of a kind or of none (a cursor is the number of results before it), IDs it
        allocates, and transactions begun and rolled back. As production, it refuses a request
        without the routing header, and answers a commit without `commitTime`."""
        if self.headers.get("x-goog-request-params") != f"project_id={PROJECT}&database_id=ds":
            return self.answer(400, {"error": {"code": 400, "message": "Missing routing header.", "status": "INVALID_ARGUMENT"}})
        request = json.loads(body)
        if request.get("databaseId") != "ds":
            return self.answer(400, {"error": {"code": 400, "message": "Not the database.", "status": "INVALID_ARGUMENT"}})
        # As production, a partition that names the project is of `(default)` unless it names the
        # database, and one that names the database and no project is of none.
        if any(("projectId" in p) != (p.get("databaseId") == "ds") for p in partitions(request)):
            return self.answer(400, {"error": {"code": 400, "message": "mismatched databases within request",
                                               "status": "INVALID_ARGUMENT"}})

        def key(path, namespace=""):
            return {"partitionId": {"projectId": PROJECT, "databaseId": "ds", **({"namespaceId": namespace} if namespace else {})},
                    "path": path}

        def stored(k):
            return json.dumps([k.get("partitionId", {}).get("namespaceId", ""), k["path"]])

        if verb == "allocateIds":
            keys = []
            for k in request["keys"]:
                StandIn.allocated += 1
                keys.append(key(k["path"][:-1] + [{**k["path"][-1], "id": str(7000000000000000 + StandIn.allocated)}]))
            return self.answer(200, {"keys": keys})
        if verb == "beginTransaction":
            StandIn.transactions += 1
            return self.answer(200, {"transaction": f"tx{StandIn.transactions}"})
        if verb == "rollback":
            return self.answer(200, {})
        if verb == "lookup":
            found = [StandIn.entities[stored(k)] for k in request["keys"] if stored(k) in StandIn.entities]
            missing = [{"key": key(k["path"])} for k in request["keys"] if stored(k) not in StandIn.entities]
            return self.answer(200, {**({"found": [{"entity": e, "version": WRITTEN} for e in found]} if found else {}),
                                     **({"missing": [{"entity": e, "version": WRITTEN} for e in missing]} if missing else {}),
                                     "readTime": "2026-01-01T00:00:02Z"})
        if verb == "commit":
            if '"name": "slow"' in body:
                # A write that waits for a lock.
                time.sleep(1.2)
            for mutation in request["mutations"]:
                (operation, value), = mutation.items()
                if operation == "delete":
                    StandIn.entities.pop(stored(value), None)
                else:
                    namespace = value["key"].get("partitionId", {}).get("namespaceId", "")
                    StandIn.entities[stored(value["key"])] = {"key": key(value["key"]["path"], namespace),
                                                              **({"properties": value["properties"]} if value.get("properties") else {})}
            results = [{"version": WRITTEN, "updateTime": "2026-01-01T00:00:01Z", "createTime": "2026-01-01T00:00:01Z"}
                       for _ in request["mutations"]]
            return self.answer(200, {"mutationResults": results, "indexUpdates": len(results)})
        namespace = request.get("partitionId", {}).get("namespaceId", "")
        query = request["query"]
        kind = (query.get("kind") or [{}])[0].get("name")
        if kind == "Ix":
            return self.answer(400, {"error": {"code": 400, "status": "FAILED_PRECONDITION", "message":
                "no matching index found. recommended index is:\n- kind: Ix\n  properties:\n  - name: a\n  - name: b\n"
                "    direction: desc\n"}})
        if kind == "__x__" and query.get("order"):
            return self.answer(400, {"error": {"code": 400, "status": "FAILED_PRECONDITION", "message":
                "One possible index to serve the query is:\n- kind: __x__\n  properties:\n  - name: b\n  - name: a\n"
                "The query contains range and inequality filters on multiple fields, please refer to the documentation"}})
        if kind == "__namespace__":
            names = sorted({json.loads(s)[0] for s in StandIn.entities})
            entities = [{"key": key([{"kind": "__namespace__", **({"name": n} if n else {"id": "1"})}])} for n in names]
        else:
            entities = [e for s, e in sorted(StandIn.entities.items())
                        if json.loads(s)[0] == namespace and kind in (None, e["key"]["path"][-1]["kind"])]
        if query.get("projection"):
            entities = [{"key": e["key"]} for e in entities]
        start = int(query.get("startCursor", "0"))
        page = entities[start:start + int(query.get("limit", len(entities)))]
        return self.answer(200, {"batch": {"entityResultType": "KEY_ONLY" if query.get("projection") else "FULL",
                                           "entityResults": [{"entity": e, "cursor": str(start + n + 1)} for n, e in enumerate(page)],
                                           "endCursor": str(start + len(page)), "moreResults": "NO_MORE_RESULTS"}})

    do_GET = do_POST = do_PATCH = do_DELETE = handle_one


class ReplayTest(unittest.TestCase):
    def setUp(self):
        StandIn.documents = {f"projects/{PROJECT}/databases/(default)/documents/old/x": {}}
        StandIn.seen = []
        StandIn.commits = 0
        StandIn.targets, StandIn.listened = [], []
        StandIn.rulesets, StandIn.release, StandIn.released, StandIn.lag, StandIn.lagging = {}, None, [], 0, 0
        StandIn.entities, StandIn.allocated, StandIn.transactions = {}, 0, 0
        StandIn.nested_arrays, StandIn.throttle = False, {}
        StandIn.signed, StandIn.id_tokens = [], {}
        self.waits = release.SETTLE, replay.RETRY_AFTER, replay.LAST_SETTLE, release.PER_MINUTE, replay.THROTTLED_WAITS
        release.SETTLE = replay.RETRY_AFTER = replay.LAST_SETTLE = 0
        release.PER_MINUTE = 10 ** 9
        replay.THROTTLED_WAITS = (0, 0, 0)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), StandIn)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.dir = tempfile.TemporaryDirectory()

    def tearDown(self):
        release.SETTLE, replay.RETRY_AFTER, replay.LAST_SETTLE, release.PER_MINUTE, replay.THROTTLED_WAITS = self.waits
        self.server.shutdown()
        self.server.server_close()
        self.dir.cleanup()

    def fixture(self, cases):
        path = Path(self.dir.name) / "recording.json"
        path.write_text(json.dumps({"cases": cases}))
        return str(path)

    def test_cases_are_chosen_sent_and_compared(self):
        base = "/v1/projects/{project}/databases/(default)/documents"
        owner = {"Authorization": "Bearer owner"}
        written = {"status": 200, "contentType": "application/json",
                   "body": json.dumps({"name": "projects/{project}/databases/(default)/documents/c/a",
                                       "fields": {}, "createTime": "<time>", "updateTime": "<time>"}, indent=2)}
        cases = [
            {"name": "write", "method": "PATCH", "path": base + "/c/a", "headers": owner, "body": {"fields": {}},
             "compare": "exact", "outcome": written},
            {"name": "read a missing one", "method": "GET", "path": base + "/c/b", "headers": owner, "compare": "status",
             "outcome": {"status": 404, "contentType": "application/json", "body": "{}"}},
            {"name": "differs", "method": "GET", "path": base + "/c/z", "headers": owner, "compare": "exact",
             "outcome": {"status": 200, "contentType": "application/json", "body": "{}"}},
            {"name": "as a user", "method": "GET", "path": base + "/c/a", "headers": {"Authorization": "Bearer x"},
             "compare": "exact", "outcome": written},
            {"name": "another project", "method": "GET", "path": base + "/c/a", "headers": owner,
             "body": {"name": "projects/other/databases/(default)/documents/c/a"}, "compare": "exact", "outcome": written},
            {"name": "v1beta1", "method": "GET", "path": "/v1beta1/projects/{project}/databases/(default)/documents/c/a",
             "headers": owner, "compare": "exact", "outcome": written},
            {"name": "the emulator's own", "method": "DELETE", "path": "/emulator/v1/projects/{project}/databases/(default)/documents",
             "headers": owner, "compare": "exact", "outcome": written},
        ]
        production = replay.Production(self.base, PROJECT, "a-token", 100)
        result = replay.replay(production, self.fixture(cases))
        self.assertEqual((result["sent"], result["emulatorDeletes"]), (3, 1))
        self.assertEqual(result["same"], 2)
        self.assertEqual([d["name"] for d in result["differ"]], ["differs"])
        self.assertEqual(result["skipped"], {"not sent as the owner": 1, "names another project": 1,
                                             "not the (default) database's": 1})
        # The token replaces the owner's, the project its placeholder, and the database is
        # emptied before and after: the stand-in's document and the one written are gone.
        self.assertTrue(all(auth == "Bearer a-token" for _, _, auth, _ in StandIn.seen))
        self.assertIn(("PATCH", f"/v1/projects/{PROJECT}/databases/(default)/documents/c/a"),
                      [(m, p) for m, p, _, _ in StandIn.seen])
        self.assertEqual(StandIn.documents, {})

    def test_the_emulators_own_delete_empties_that_part_of_production(self):
        root = f"projects/{PROJECT}/databases/(default)/documents"
        StandIn.documents = {f"{root}/{name}": {} for name in ("ws/c", "ws/d", "ws/a/sub/x", "ws/a/other/y", "z/e")}
        production = replay.Production(self.base, PROJECT, "a-token", 100)
        # The emulator trims whitespace around each segment.
        case = {"method": "DELETE", "path": "/emulator/v1/projects/%20{project}/databases/(default)%09/documents/ws%20/c%E3%80%80"}
        production.empty(replay.emulator_delete(case))
        self.assertNotIn(f"{root}/ws/c", StandIn.documents)
        production.empty(replay.emulator_delete({"method": "DELETE", "path": case["path"].split("/documents")[0]
                                                 + "/documents/%20ws/a%20/sub"}))
        self.assertEqual(sorted(StandIn.documents), [f"{root}/ws/a/other/y", f"{root}/ws/d", f"{root}/z/e"])
        production.empty(replay.emulator_delete({"method": "DELETE",
                                                 "path": "/emulator/v1/projects/{project}%20/databases/(default)/documents"}))
        self.assertEqual(StandIn.documents, {})
        for other in ("/emulator/v1/projects/other/databases/(default)/documents",
                      "/emulator/v1/projects/{project}/databases/named/documents",
                      "/v1/projects/{project}/databases/(default)/documents/c/a"):
            self.assertIsNone(replay.emulator_delete({"method": "DELETE", "path": other}))
        self.assertIsNone(replay.emulator_delete({"method": "GET", "path": case["path"]}))

    def test_a_difference_is_located(self):
        def official(status, body):
            return {"status": status, "contentType": "application/json", "body": body}
        self.assertEqual(replay.difference(official(200, "{}"), official(400, "{}")), "status 200, production 400")
        self.assertEqual(replay.difference(official(404, '{"error":{"message":"Document (a) gone."}}'),
                                           official(404, '{"error": {"message": "No document a."}}')),
                         '$.error.message: "Document (a) gone.", production "No document a."')
        # A difference the parity exceptions record is not where they differ.
        self.assertEqual(replay.difference(official(404, '{"error":{"message":"Document (a) not found.", "x": 1}}'),
                                           official(404, '{"error": {"message": "Document \\"a\\" not found.", "x": 2}}')),
                         "$.error.x: 1, production 2")
        self.assertEqual(replay.difference(official(200, '[{"readTime":"<time>","done":true}]'),
                                           official(200, '[{"readTime":"2026-01-01T00:00:00Z", "x": 1}]')),
                         "$[0]: keys only the official has [], only production has ['x']")
        self.assertEqual(replay.difference(official(200, '{"a":[1]}'), official(200, '{"a":[1,2]}')),
                         "$.a: 1 items, production 2")

    def test_differences_the_exceptions_record_are_known(self):
        def known(official, production):
            found = set()
            return replay.same_json(official, production, found) and found
        error = {"error": {"code": 404, "message": "Document (p/c/d) not found.", "status": "NOT_FOUND"}}
        ours = {"error": {"code": 404, "message": 'Document "p/c/d" not found.', "status": "NOT_FOUND",
                          "details": [{"@type": "type.googleapis.com/google.rpc.BadRequest"}]}}
        self.assertEqual(known(error, ours), {"D097"})
        self.assertEqual(known(error, [ours]), {"D097", "D098"})
        self.assertEqual(known([{"readTime": "<time>", "done": True}], [{"readTime": "2026-01-01T00:00:00Z"}]), {"D099"})
        self.assertFalse(known(error, {"error": dict(ours["error"], status="INTERNAL")}))
        self.assertFalse(replay.same_json(error, ours))
        result = {"same": 0, "knownCases": 0, "known": {}, "differ": []}
        replay.tally(result, error, ours, lambda: "differs")
        replay.tally(result, error, error, lambda: "differs")
        replay.tally(result, error, {}, lambda: "differs")
        self.assertEqual(result, {"same": 1, "knownCases": 1, "known": {"D097": 1}, "differ": ["differs"]})
        # An error whose status differs too, and a case about a recorded difference.
        self.assertEqual(known({"status": 403, "error": "PERMISSION_DENIED", "message": "No matching allow statements"},
                               {"status": 403, "error": "PERMISSION_DENIED", "message": "Missing or insufficient permissions."}),
                         {"D118"})
        # A base version that does not match, whose versions production has not named since 2026-12-05.
        self.assertEqual(known({"status": 400, "error": "FAILED_PRECONDITION",
                                "message": "the stored version (0) does not match the required base version (1)"},
                               {"status": 400, "error": "FAILED_PRECONDITION",
                                "message": "the stored version does not match the required base version"}), {"D097"})
        self.assertEqual(known({"status": "FAILED_PRECONDITION", "message": "Only a single array-contains clause is allowed in a query"},
                               {"status": "INVALID_ARGUMENT", "message": "A maximum of 1 'ARRAY_CONTAINS' filter is allowed per disjunction."}),
                         {"D106"})
        result = {"fixture": "rest.json", "same": 0, "knownCases": 0, "known": {}, "differ": []}
        replay.tally(result, {"status": 200}, {"status": 400}, lambda: "differs", 'JsonFormat: {"stringValue": 1}')
        replay.tally(result, {"status": 200}, {"status": 400}, lambda: "differs", "something new")
        self.assertEqual(result, {"fixture": "rest.json", "same": 0, "knownCases": 1, "known": {"D100": 1}, "differ": ["differs"]})

    def test_a_query_that_needs_an_index_is_counted_apart(self):
        base = "/v1/projects/{project}/databases/(default)/documents"
        cases = [{"name": "ordered", "method": "POST", "path": base + ":runQuery", "headers": {"Authorization": "Bearer owner"},
                  "body": {"structuredQuery": {"from": [{"collectionId": "ix"}]}}, "compare": "exact",
                  "outcome": {"status": 200, "contentType": "application/json", "body": "[]"}}]
        result = replay.replay(replay.Production(self.base, PROJECT, "a-token", 100), self.fixture(cases))
        self.assertEqual((result["sent"], result["same"], result["differ"]), (1, 0, []))
        self.assertEqual(result["needsIndex"], ["ordered"])
        self.assertEqual(result["indexes"], [{
            "collectionGroup": "ix", "queryScope": "COLLECTION",
            "fields": [{"fieldPath": "a", "order": "ASCENDING"}, {"fieldPath": "__name__", "order": "ASCENDING"}]}])

    def test_a_recording_of_queries_is_seeded_run_and_compared(self):
        recording = {"dataset": [{"name": f"q/{x}", "fields": {"v": {"integerValue": "1"}}} for x in "abc"], "cases": [
            {"name": "all", "parent": "", "query": {"from": [{"collectionId": "q"}]},
             "outcome": {"status": "OK", "responses": [{"document": "q/a"}, {"document": "q/b"}, {"document": "q/c", "done": True}]}},
            {"name": "offset 1", "parent": "", "query": {"from": [{"collectionId": "q"}], "offset": 1},
             "outcome": {"status": "OK", "responses": [{"document": "q/b", "skipped": 1}, {"document": "q/c", "skipped": 1, "done": True}]}},
            {"name": "a projection", "parent": "", "query": {"from": [{"collectionId": "q"}], "select": {"fields": []}, "offset": 2},
             "outcome": {"status": "OK", "responses": [{"document": "q/c", "skipped": 2, "done": True}],
                         "fields": {"q/c": {"v": {"integerValue": "1"}}}}},
            {"name": "differs", "parent": "", "query": {"from": [{"collectionId": "q"}]},
             "outcome": {"status": "OK", "responses": [{"document": "q/a", "done": True}]}},
            {"name": "needs an index", "parent": "", "query": {"from": [{"collectionId": "ix"}]},
             "outcome": {"status": "OK", "responses": [{"done": True}]}},
            {"name": "count", "parent": "", "query": {"from": [{"collectionId": "q"}]}, "aggregations": [{"count": {}, "alias": "n"}],
             "outcome": {"status": "OK", "responses": [{"result": {"aggregateFields": {"n": {"integerValue": "3"}}},
                                                        "readTime": "<time>", "done": True}]}},
            {"name": "another project", "parent": "", "query": {"from": [{"collectionId": "q"}], "where": {"fieldFilter": {
                "field": {"fieldPath": "__name__"}, "op": "EQUAL",
                "value": {"referenceValue": "projects/other/databases/(default)/documents/q/a"}}}},
             "outcome": {"status": "OK", "responses": [{"done": True}]}},
        ]}
        path = Path(self.dir.name) / "queries.json"
        path.write_text(json.dumps(recording))
        result = replay.replay(replay.Production(self.base, PROJECT, "a-token", 100), str(path))
        self.assertEqual((result["sent"], result["same"]), (6, 4))
        self.assertEqual([d["name"] for d in result["differ"]], ["differs"])
        self.assertEqual(result["differ"][0]["difference"], "$.documents: 1 items, production 3")
        self.assertEqual(result["needsIndex"], ["needs an index"])
        self.assertEqual(result["skipped"], {"names another project": 1})
        self.assertEqual(StandIn.documents, {})
        # A case about a recorded difference, by its name, is known.
        replay.KNOWN_CASES["queries.json"].append(("D000", r"^differs$"))
        self.addCleanup(replay.KNOWN_CASES["queries.json"].pop)
        result = replay.replay(replay.Production(self.base, PROJECT, "a-token", 100), str(path))
        self.assertEqual((result["differ"], result["known"]), ([], {"D000": 1}))

    def test_a_recording_of_limits_commits_each_document(self):
        recording = {"cases": [
            {"name": "small", "path": ["c", ["repeat", "d", 3]], "fields": {"s": ["string", 2, "\u20ac"], "f": ["nest", 3, True]},
             "outcome": {"status": 200, "message": ""}},
            {"name": "too big", "path": ["c", "x"], "fields": {"s": ["string", 60, "x"]},
             "outcome": {"status": 400, "message": "maximum entity size is 1048576 bytes"}},
            {"name": "differs", "path": ["c", "x"], "fields": {"b": ["bytes", 3], "m": ["map", {"a": ["array", [["int"]]]}]},
             "outcome": {"status": 400, "message": "too long"}},
        ]}
        path = Path(self.dir.name) / "limits.json"
        path.write_text(json.dumps(recording))
        result = replay.replay(replay.Production(self.base, PROJECT, "a-token", 100), str(path))
        self.assertEqual((result["sent"], result["same"], result["known"]), (3, 1, {"D075": 1}))
        self.assertEqual([(d["name"], d["difference"]) for d in result["differ"]], [("differs", "$.status: 400, production 200")])
        self.assertNotIn(PROJECT, json.dumps(result))
        first = next(w["update"] for method, path, _, body in StandIn.seen if path.endswith(":commit")
                     for w in json.loads(body)["writes"] if "update" in w)
        self.assertEqual(first, {"name": f"projects/{PROJECT}/databases/(default)/documents/c/ddd", "fields": {
            "s": {"stringValue": "\u20ac\u20ac"},
            "f": {"arrayValue": {"values": [{"mapValue": {"fields": {"m": {"arrayValue": {"values": [{"integerValue": "1"}]}}}}}]}}}})
        self.assertEqual(replay.limit_value(["bytes", 3]), {"bytesValue": "eHh4"})
        self.assertEqual(StandIn.documents, {})

    def test_commits_with_problems_are_sent_over_rest(self):
        StandIn.nested_arrays = True
        nested = {"arrayValue": {"values": [{"arrayValue": {"values": [{"integerValue": "1"}]}}]}}
        refused = {"code": "INVALID_ARGUMENT", "message": "refused"}
        size = "maximum entity size is 1048576 bytes"
        recording = {"oracle": "a jar", "generated_by": "a recorder", "order": [
            {"name": "a name that does not parse", "project": "cc-1",
             "writes": [{"update": {"name": "{base}/lacks-a-slash", "fields": {}}}],
             "outcomes": {
                 "commit": {"status": 400, "code": "INVALID_ARGUMENT", "message":
                            'Document name "projects/cc-1-commit/databases/(default)/documents/lacks-a-slash" lacks "/" at index 63.'},
                 "grpc_commit": refused,
                 "batch_write": {"status": 200, "code": "OK", "statuses": [{"code": "INVALID_ARGUMENT", "message":
                                 'Document name "projects/cc-1-batch-write/databases/(default)/documents/lacks-a-slash" lacks "/" at index 68.'}]},
                 "write_stream": refused}},
            {"name": "an array in an array, then a long value", "project": "cc-2",
             "writes": [{"update": {"name": "{base}/cc/a", "fields": {"n": nested}}},
                        {"update": {"name": "{base}/cc/b", "fields": {"s": {"stringValue": "{repeat:x:60}"}}}}],
             "outcomes": {
                 "commit": {"status": 400, "code": "INVALID_ARGUMENT", "message": "Nested arrays are not allowed"},
                 "batch_write": {"status": 200, "code": "OK", "statuses": [
                     {"code": "INVALID_ARGUMENT", "message": "Nested arrays are not allowed"},
                     {"code": "INVALID_ARGUMENT", "message": size}]}}},
            {"name": "an update of a missing document", "project": "cc-3",
             "writes": [{"update": {"name": "{base}/cc/a", "fields": {}}, "currentDocument": {"exists": True}}],
             "outcomes": {
                 "commit": {"status": 404, "code": "NOT_FOUND", "message": 'no entity to update: app: "dev~cc-3-commit"'},
                 "batch_write": {"status": 200, "code": "OK", "statuses": [
                     {"code": "NOT_FOUND", "message": 'no entity to update: app: "dev~cc-3-batch-write"'}]}}},
            {"name": "a write", "project": "cc-4", "writes": [{"update": {"name": "{base}/cc/c", "fields": {}}}],
             "outcomes": {"commit": {"status": 200, "code": "OK", "results": 1},
                          "batch_write": {"status": 200, "code": "OK", "statuses": [{"code": "OK", "message": ""}]}}},
            {"name": "differs", "project": "cc-5", "writes": [{"update": {"name": "{base}/cc/d", "fields": {}}}],
             "outcomes": {"commit": {"status": 400, "code": "INVALID_ARGUMENT", "message": "refused"}}},
            # Production refuses the document's size before the official emulator's first error,
            # the missing document of the next write (D075).
            {"name": "a long value, then an update of a missing document", "project": "cc-6",
             "writes": [{"update": {"name": "{base}/cc/e", "fields": {"s": {"stringValue": "{repeat:x:50}"}}}},
                        {"update": {"name": "{base}/cc/f", "fields": {}}, "currentDocument": {"exists": True}}],
             "outcomes": {
                 "commit": {"status": 404, "code": "NOT_FOUND", "message": 'no entity to update: app: "dev~cc-6-commit"'},
                 "batch_write": {"status": 200, "code": "OK", "statuses": [
                     {"code": "INVALID_ARGUMENT", "message": size},
                     {"code": "NOT_FOUND", "message": 'no entity to update: app: "dev~cc-6-batch-write"'}]}}},
            # A case whose difference an entry records, by its name.
            {"name": "a verify of a document ID over 1500 bytes", "project": "cc-7",
             "writes": [{"update": {"name": "{base}/cc/g", "fields": {}}}],
             "outcomes": {"commit": {"status": 400, "code": "INVALID_ARGUMENT", "message": "refused"}}},
        ], "other_database": [{"name": "a document of another database", "op": "commit"}]}
        path = Path(self.dir.name) / "commit_checks.json"
        path.write_text(json.dumps(recording))
        result = replay.replay(replay.Production(self.base, PROJECT, "a-token", 100), str(path))
        self.assertEqual((result["cases"], result["sent"], result["same"], result["knownCases"]), (15, 12, 6, 5))
        self.assertEqual(result["skipped"], {"over gRPC": 2, "another database's or project's": 1})
        self.assertEqual(result["known"], {"D119": 2, "D075": 4})
        self.assertEqual([d["name"] for d in result["differ"]], ["differs / commit"])
        self.assertNotIn(PROJECT, json.dumps(result))
        # `{repeat}` is expanded; the missing document is missing, as what the array in an array
        # wrote was emptied; the database is emptied at the end.
        self.assertTrue(any('"' + "x" * 60 + '"' in (body or "") for _, path, _, body in StandIn.seen
                            if path.endswith(":batchWrite")))
        self.assertEqual(StandIn.documents, {})

    def test_a_batch_write_production_throttles_is_sent_again(self):
        commits.THROTTLED_WAITS, waits = (0, 0, 0), commits.THROTTLED_WAITS
        self.addCleanup(setattr, commits, "THROTTLED_WAITS", waits)
        recording = {"oracle": "a jar", "generated_by": "a recorder", "order": [
            {"name": "a write", "project": "cc-4", "writes": [{"update": {"name": "{base}/cc/c", "fields": {}}}],
             "outcomes": {"batch_write": {"status": 200, "code": "OK", "statuses": [{"code": "OK", "message": ""}]}}}],
            "other_database": []}
        path = Path(self.dir.name) / "commit_checks.json"
        path.write_text(json.dumps(recording))
        StandIn.throttle = {'cc/c"': 2}
        result = replay.replay(replay.Production(self.base, PROJECT, "a-token", 100), str(path))
        self.assertEqual((result["sent"], result["same"], result["differ"]), (1, 1, []))
        self.assertEqual(sum(path.endswith(":batchWrite") for _, path, _, _ in StandIn.seen), 3)
        # Not past its waits: then the answer is production's.
        StandIn.throttle = {'cc/c"': -1}
        result = replay.replay(replay.Production(self.base, PROJECT, "a-token", 100), str(path))
        self.assertEqual([d["difference"] for d in result["differ"]],
                         ['$.statuses[0].status: "OK", production "RESOURCE_EXHAUSTED"'])

    def test_the_order_of_values_and_names_is_redone(self):
        def item(label, n):
            return {"label": label, "value": {"integerValue": str(n)}}
        recording = {"values": {"groups": [[item("1", 1)], [item("2a", 2), item("2b", 2)], [item("3", 3)]], "rejected": [
            {"label": "[[]]", "value": {"arrayValue": {"values": [{"arrayValue": {}}]}}, "error": "Nested arrays are not allowed"}]},
            "paths": {"order": ["c/a/items/x", "items/top"], "rejected": []}}
        path = Path(self.dir.name) / "value_order.json"
        path.write_text(json.dumps(recording))
        result = replay.replay(replay.Production(self.base, PROJECT, "a-token", 100), str(path))
        self.assertEqual((result["cases"], result["sent"], result["same"], result["differ"]), (4, 4, 4, []))
        self.assertEqual(StandIn.documents, {})
        # Values the official emulator held apart, where production finds them equal, differ.
        recording["values"]["groups"][1:2] = [[item("2a", 2)], [item("2b", 2)]]
        path.write_text(json.dumps(recording))
        result = replay.replay(replay.Production(self.base, PROJECT, "a-token", 100), str(path))
        self.assertEqual([(d["name"], d["difference"]) for d in result["differ"]], [
            ("values: groups of equal values, in order", "$: 4 items, production 3")])
        recording["values"]["groups"][1:3] = [[item("2a", 2), item("2b", 2)]]
        path.write_text(json.dumps(recording))
        # A nested array production stores is set aside (D119).
        StandIn.nested_arrays = True
        result = replay.replay(replay.Production(self.base, PROJECT, "a-token", 100), str(path))
        self.assertEqual((result["same"], result["knownCases"], result["known"], result["differ"]), (2, 2, {"D119": 2}, []))
        # A value production would not write a second time would read as equal to its neighbour.
        StandIn.throttle = {'orderB/002"': -1}  # 2b, the third value of five
        result = replay.replay(replay.Production(self.base, PROJECT, "a-token", 100), str(path))
        self.assertEqual([(d["name"], d["production"]) for d in result["differ"]], [(
            "values: groups of equal values, in order", "writing a value again was refused: 2b: This database has "
            "exceeded their maximum bandwidth for writes, please retry with exponential backoff.")])

    def test_a_request_production_throttles_is_sent_again(self):
        StandIn.throttle = {'documents/c/d"': 2}
        cases = [{"name": "write", "method": "POST", "path": "/v1/projects/{project}/databases/(default)/documents:commit",
                  "headers": {"Authorization": "Bearer owner"},
                  "body": {"writes": [{"update": {"name": "projects/{project}/databases/(default)/documents/c/d"}}]},
                  "outcome": {"status": 200, "contentType": "application/json",
                              "body": '{"writeResults": [{"updateTime": "<time>"}], "commitTime": "<time>"}'}}]
        result = replay.replay(replay.Production(self.base, PROJECT, "a-token", 100), self.fixture(cases))
        self.assertEqual((result["same"], result["differ"]), (1, []))
        self.assertEqual(sum(path.endswith(":commit") and '"update"' in (body or "") for _, path, _, body in StandIn.seen), 3)
        # Not past its waits: then the answer is production's.
        StandIn.throttle = {'documents/c/d"': -1}
        result = replay.replay(replay.Production(self.base, PROJECT, "a-token", 100), self.fixture(cases))
        self.assertEqual([d["difference"] for d in result["differ"]], ["status 200, production 429"])

    def test_list_documents_is_replayed_over_rest(self):
        both = ["m", "n"]
        recording = {"seed": [["c/a", "d/b"], ["c/b"]], "grpc": [
            {"name": "a collection", "request": {"collection_id": "c"}, "parent": "", "owner": True,
             "outcome": {"documents": [{"name": "c/a", "fields": both}, {"name": "c/b", "fields": both}]}},
            {"name": "a collection, anonymous", "request": {"collection_id": "c"}, "parent": "", "owner": False,
             "outcome": {"code": "PERMISSION_DENIED", "message": "denied"}},
            {"name": "every collection", "request": {}, "parent": "", "owner": True, "outcome": {"documents": []}},
            {"name": "pages of 1", "request": {"collection_id": "c", "page_size": 1, "pages": True}, "parent": "",
             "owner": True, "outcome": {"pages": [["c/a"], ["c/b"]]}},
            {"name": "differs", "request": {"collection_id": "c", "page_size": 1}, "parent": "", "owner": True,
             "outcome": {"documents": []}},
        ], "rest": [
            {"name": "root with a slash", "path": "/", "outcome": {"status": 200, "documents": ["c/a", "c/b", "d/b"],
                                                                   "next_page": False}},
        ]}
        path = Path(self.dir.name) / "list_documents.json"
        path.write_text(json.dumps(recording))
        result = replay.replay(replay.Production(self.base, PROJECT, "a-token", 100), str(path))
        self.assertEqual((result["cases"], result["sent"], result["same"]), (6, 4, 3))
        self.assertEqual(result["skipped"], {"not sent as the owner": 1, "lists every collection, which REST cannot ask": 1})
        self.assertEqual([(d["name"], d["difference"]) for d in result["differ"]], [("differs", "$.documents: 0 items, production 1")])
        sent = [p for m, p, _, _ in StandIn.seen if m == "GET"]
        self.assertIn(f"/v1/projects/{PROJECT}/databases/(default)/documents/c?pageSize=1&pageToken=1", sent)
        self.assertEqual(StandIn.documents, {})

    def test_reads_at_a_read_time_go_to_a_collection_of_their_own(self):
        documents = "projects/read-time/databases/(default)/documents"
        recording = {"databases": {}, "read_time": {"reads": [
            {"name": "GetDocument", "transport": "grpc", "method": "GetDocument",
             "body": {"name": f"{documents}/c/d", "readTime": "{readTime}"}},
            {"name": "elsewhere", "transport": "grpc", "method": "GetDocument",
             "body": {"name": "projects/read-time-empty/databases/(default)/documents/c/d", "readTime": "{readTime}"}},
            {"name": "REST :runQuery", "transport": "rest", "method": "POST", "path": f"/v1/{documents}:runQuery",
             "body": {"structuredQuery": {"from": [{"collectionId": "c"}]}, "readTime": "{readTime}"}},
        ], "cases": [{"age": 0, "answers": [
            {"status": "OK", "message": "", "documents": ["c/d"]},
            {"status": "NOT_FOUND", "message": "not found"},
            {"status": 200, "response": [{"document": {"name": f"{documents}/c/d", "fields": {"a": {"integerValue": "1"}},
                                                       "createTime": "<time>", "updateTime": "<time>"},
                                          "readTime": "<time>", "done": True}]},
        ]}]}}
        path = Path(self.dir.name) / "read_time_and_databases.json"
        path.write_text(json.dumps(recording))
        result = replay.replay(replay.Production(self.base, PROJECT, "a-token", 100), str(path))
        self.assertEqual((result["cases"], result["sent"], result["same"], result["known"], result["differ"]),
                         (3, 2, 1, {"D099": 1}, []))
        self.assertEqual(result["skipped"], {"names another project": 1})
        read = next(p for m, p, _, _ in StandIn.seen if m == "GET" and "readTime=" in p)
        self.assertRegex(read, r"/documents/read-time-\d+/d\?readTime=\d{4}-\d\d-\d\dT")
        self.assertEqual(StandIn.documents, {})

    def test_the_order_of_fields_is_compared_and_known(self):
        def case(name, written, read):
            database = f"projects/fo-{len(name)}/databases/(default)"
            time = "2026-10-11T08:29:42.523502Z"
            fields = lambda names: {n: {"stringValue": n} for n in names}
            return {"name": name, "steps": [
                {"method": "POST", "path": f"{database}/documents:commit", "status": 200,
                 "body": {"writes": [{"update": {"name": f"{database}/documents/c/d", "fields": fields(written)}}]},
                 "response": {"writeResults": [{"updateTime": time}], "commitTime": time}},
                {"method": "GET", "path": f"{database}/documents/c/d", "body": None, "status": 200,
                 "response": {"name": f"{database}/documents/c/d", "fields": fields(read), "createTime": time,
                              "updateTime": time}}]}
        recording = [case("in the written order", ["zeta", "alpha"], ["zeta", "alpha"]),
                     case("in another order", ["zeta", "alpha"], ["alpha", "zeta"]),
                     case("other fields", ["zeta", "alpha"], ["zeta", "beta"])]
        path = Path(self.dir.name) / "field_order.json"
        path.write_text(json.dumps(recording))
        result = replay.replay(replay.Production(self.base, PROJECT, "a-token", 100), str(path))
        self.assertEqual((result["cases"], result["same"], result["known"]), (3, 1, {"D115": 1}))
        self.assertEqual([d["name"] for d in result["differ"]], ["other fields, step 2"])
        self.assertEqual(replay.order_difference({"f": {"a": 1, "b": 2}}, {"f": {"b": 2, "a": 1}}),
                         "$.f: keys in the order ['a', 'b'], production ['b', 'a']")

    def test_vector_search_is_replayed(self):
        vector = {"mapValue": {"fields": {"__type__": {"stringValue": "__vector__"},
                                          "value": {"arrayValue": {"values": [{"doubleValue": 1}]}}}}}
        one = {"integerValue": "1"}
        recording = {"seed": {"v/a": {"v": vector, "k": one}, "v/b": {"v": vector}}, "queries": [
            {"name": "nearest", "query": {"from": [{"collectionId": "v"}], "findNearest": {}},
             "outcome": [{"name": "v/a", "fields": {"k": one}}, {"name": "v/b", "fields": {}}]},
            {"name": "needs an index", "query": {"from": [{"collectionId": "ix"}], "findNearest": {}}, "outcome": []},
        ], "aggregations": [
            {"name": "count", "request": {"structuredAggregationQuery": {"structuredQuery": {"from": [{"collectionId": "v"}]},
                                                                        "aggregations": [{"alias": "n", "count": {}}]}},
             "outcome": [{"n": {"integerValue": "2"}}]},
        ], "writes": [
            {"name": "an array in an array", "fields": {"a": {"arrayValue": {"values": [{"arrayValue": {}}]}}},
             "outcome": {"status": 400, "message": "Nested arrays are not allowed"}},
        ]}
        path = Path(self.dir.name) / "find_nearest.json"
        path.write_text(json.dumps(recording))
        result = replay.replay(replay.Production(self.base, PROJECT, "a-token", 100), str(path))
        self.assertEqual((result["cases"], result["sent"], result["same"], result["differ"]), (4, 4, 3, []))
        self.assertEqual(result["needsIndex"], ["needs an index"])
        self.assertEqual(len(result["indexes"]), 1)
        self.assertEqual(StandIn.documents, {})

    def test_emptying_reads_the_names_in_pages_and_puts_none_in_a_url(self):
        self.addCleanup(setattr, replay, "EMPTYING_PAGE", replay.EMPTYING_PAGE)
        replay.EMPTYING_PAGE = 2
        root = f"projects/{PROJECT}/databases/(default)/documents"
        StandIn.documents = {f"{root}/{n}": {"fields": {}} for n in ("a/1", "a/2", "a/1/s/x", "b/\u0000", "ab/1")}
        production = replay.Production(self.base, PROJECT, "a-token", 100)
        self.assertEqual(production.empty("a"), 3)
        self.assertEqual(sorted(StandIn.documents), [f"{root}/ab/1", f"{root}/b/\u0000"])
        self.assertEqual(production.empty(), 2)
        self.assertEqual(StandIn.documents, {})
        self.assertFalse([p for _, p, _, _ in StandIn.seen if "%00" in p])

    def test_what_the_official_emulator_ignores_is_sent_in_its_rest_form(self):
        documents = "projects/unsupported/databases/(default)/documents"
        recording = {"grpc": [
            {"name": "RunQuery", "rpc": "RunQuery", "authorization": "Bearer owner",
             "request": {"parent": documents, "structured_query": {"from": [{"collection_id": "c"}]}},
             "outcome": {"documents": ["c/a", "c/b"], "aggregations": [], "explain_metrics": False, "done": True}},
            {"name": "RunQuery, explain", "rpc": "RunQuery", "authorization": "Bearer owner",
             "request": {"parent": documents, "structured_query": {"from": [{"collection_id": "c"}]}, "explain_options": {}},
             "outcome": {"documents": ["c/a"], "aggregations": [], "explain_metrics": False, "done": True}},
            {"name": "anonymous", "rpc": "RunQuery", "authorization": None, "request": {"parent": documents},
             "outcome": {"code": "PERMISSION_DENIED", "message": "denied"}},
        ], "rest": [
            {"name": ":runQuery", "verb": "runQuery", "body": {"structuredQuery": {"from": [{"collectionId": "c"}]}},
             "outcome": {"status": 200, "body": json.dumps([{"document": {
                 "name": f"{documents}/c/{x}", "fields": {"n": {"integerValue": str(n)}}, "createTime": "<time>",
                 "updateTime": "<time>"}, "readTime": "<time>"} for n, x in ((1, "a"), (2, "b"))])}},
        ]}
        path = Path(self.dir.name) / "unsupported.json"
        path.write_text(json.dumps(recording))
        result = replay.replay(replay.Production(self.base, PROJECT, "a-token", 100), str(path))
        self.assertEqual((result["cases"], result["sent"], result["same"]), (4, 3, 2))
        self.assertEqual(result["skipped"], {"not sent as the owner": 1})
        self.assertEqual((result["known"], result["differ"]), ({"D079": 1}, []))
        self.assertEqual(StandIn.documents, {})

    def test_listen_targets_are_replayed_over_webchannel(self):
        def case(name, collection, outcome):
            return {"name": name, "parent": "", "query": {"from": [{"collectionId": collection}]}, "outcome": outcome}
        recording = {"dataset": [{"name": f"q/{x}", "fields": {"v": {"integerValue": "1"}}} for x in "ab"], "cases": [
            case("all of q", "q", {"documents": ["q/a", "q/b"]}),
            case("all of q, the target reset", "qr", {"documents": ["q/a", "q/b"]}),
            case("a projection", "sel", {"documents": []}),
            case("needs an index", "ix", {"documents": []}),
            case("differs", "q", {"documents": ["q/a"]}),
            {"name": "another project", "parent": "", "query": {"from": [{"collectionId": "q"}], "where": {"fieldFilter": {
                "field": {"fieldPath": "__name__"}, "op": "EQUAL",
                "value": {"referenceValue": "projects/other/databases/(default)/documents/q/a"}}}},
             "outcome": {"documents": []}},
        ]}
        path = Path(self.dir.name) / "listen_queries.json"
        path.write_text(json.dumps(recording))
        production = replay.Production(self.base, PROJECT, "a-token", 100)
        result = replay.replay(production, str(path))
        self.assertEqual((result["cases"], result["sent"], result["same"], result["known"]), (6, 5, 2, {"D117": 1}))
        self.assertEqual(result["needsIndex"], ["needs an index"])
        self.assertEqual([(d["name"], d["difference"]) for d in result["differ"]], [("differs", "$.documents: 1 items, production 2")])
        self.assertEqual(result["skipped"], {"names another project": 1})
        # The token goes in the first request's headers, as the SDK sends it; three requests a stream.
        self.assertEqual(StandIn.listened, ["Authorization:Bearer a-token\r\n"] * 5)
        self.assertEqual(production.firestore, len([p for _, p, _, _ in StandIn.seen]))
        self.assertEqual(StandIn.documents, {})

    def test_a_pace_spaces_the_requests(self):
        pace, started = replay.Pace(1200), time.monotonic()
        for _ in range(5):
            pace.wait()
        self.assertGreaterEqual(time.monotonic() - started, 0.2)

    def test_rules_are_tested_with_the_rules_api(self):
        template = "service cloud.firestore {\n  match /rooms/{room} {\n    allow read: if %s;\n  }\n}\n"
        recording = {"document": {}, "rules": template, "results": [
            {"name": "true", "condition": "true", "outcome": "allow"},
            {"name": "a warning", "condition": "false && 1", "issues": ["Invalid type."], "outcome": "deny", "message": "…"},
            {"name": "does not compile", "condition": "bad(", "outcome": "compile", "message": "…"},
            {"name": "differs", "condition": "false", "outcome": "allow"},
            {"name": "a whole ruleset", "rules": template.replace("%s", "true"), "outcome": "allow"},
            {"name": "reads the document", "condition": "resource.data.n is int", "outcome": "allow"},
            {"name": "a batch", "condition": "true", "writes": [], "outcome": "allow"},
            # The Rules API has no `debug()` (D113).
            {"name": "debug", "condition": "debug(true)", "outcome": "allow"},
            # A case about a difference an entry records, by its name (D138).
            {"name": "in/6", "condition": "false", "outcome": "allow"},
        ]}
        path = Path(self.dir.name) / "rules_eval.json"
        path.write_text(json.dumps(recording))
        production = replay.Production(self.base, PROJECT, "a-token", 100, rules=self.base)
        result = replay.replay(production, str(path))
        self.assertEqual((result["sent"], result["same"]), (7, 4))
        self.assertEqual((result["knownCases"], result["known"]), (2, {"D113": 1, "D138": 1}))
        self.assertEqual([d["name"] for d in result["differ"]], ["differs"])
        self.assertEqual(result["differ"][0]["difference"], '$.outcome: "allow", production "deny"')
        self.assertEqual(result["skipped"], {"reads the document, the request or other documents": 1,
                                             "a batch of writes": 1})

    def test_rulesets_are_compiled_with_the_rules_api(self):
        def ruleset(condition):
            return "service cloud.firestore {\n  match /rooms/{room} {\n    allow read: if %s;\n  }\n}\n" % condition
        at = {"line": 5, "column": 22, "currentOffset": 137, "endOffset": 139}
        warned = {"issues": [{"sourcePosition": {"fileName": "firestore.rules", **at},
                              "description": "Invalid function name: foo.", "severity": "WARNING"}]}
        files = {"files": [{"name": "a.rules", "content": ruleset("true")}]}
        recording = [
            {"name": "compiles", "content": ruleset("true"), "status": 200, "response": {}},
            {"name": "a warning", "content": ruleset("foo()"), "status": 200, "response": warned},
            {"name": "does not compile", "content": ruleset("bad( && foo()"), "status": 400, "response": {"error": {
                "code": 400, "message": "Error compiling rules:\nL5:22 mismatched input\nL5:22 Invalid function name: foo.",
                "status": "INVALID_ARGUMENT"}}},
            {"name": "differs", "content": ruleset("false"), "status": 200, "response": warned},
            {"name": "empty", "content": "", "status": 400, "response": {"error": {
                "code": 400, "message": "Error compiling rules:\nL0:0 Rules content empty. Compilation aborted.",
                "status": "INVALID_ARGUMENT"}}},
            {"name": "one file", "request": {"rules": files}, "status": 200, "response": {}},
            {"name": "an unknown field", "request": {"rules": files, "x": 1}, "status": 400, "response": {"error": {
                "code": 400, "message": "Payload isn't valid for request.", "status": "INVALID_ARGUMENT"}}},
            {"name": "two files", "request": {"rules": {"files": files["files"] * 2}}, "status": 200, "response": {}},
            {"name": "no files", "request": {"rules": {"files": []}}, "status": 500, "response": {}},
            {"name": "not JSON", "raw": "not json", "status": 400, "response": {}},
        ]
        path = Path(self.dir.name) / "rules_compile.json"
        path.write_text(json.dumps(recording))
        result = replay.replay(replay.Production(self.base, PROJECT, "a-token", 100, rules=self.base), str(path))
        self.assertEqual((result["cases"], result["sent"], result["same"]), (10, 7, 4))
        # The error of the emulator's own request, and one of the Rules API (D097); a file without
        # content, which the Rules API refuses (D114).
        self.assertEqual((result["knownCases"], result["known"]), (2, {"D097": 1, "D114": 1}))
        self.assertEqual([(d["name"], d["difference"]) for d in result["differ"]], [
            ("differs", "$.issues: 1 items, production 0")])
        self.assertEqual(result["skipped"], {"several files: the Rules API tests one": 1, "the emulator's own request": 2})
        # Without a test suite, which compiles the ruleset; the request's `rules` are the source.
        sent = [json.loads(body) for _, _, _, body in StandIn.seen]
        self.assertTrue(all("testSuite" not in body for body in sent))
        self.assertIn({"source": files, "x": 1}, sent)

    def test_warnings_are_compared_with_their_positions(self):
        template = "service cloud.firestore {\n  match /rooms/{room} {\n    allow read: if %s;\n  }\n}\n"
        recording = {"rules": template, "results": [
            {"name": "none", "condition": "true"},
            {"name": "a warning", "condition": "foo()", "issues": [[5, 22, 137, 139, "WARNING", "Invalid function name: foo."]]},
            {"name": "an error", "condition": "bad(", "error": "Error compiling rules:\nL5:22 mismatched input"},
            {"name": "elsewhere", "condition": "foo()", "issues": [[5, 23, 138, 140, "WARNING", "Invalid function name: foo."]]},
            {"name": "no position", "condition": "false && 1", "issues": [[None, None, None, None, "WARNING", "Invalid type."]]},
            {"name": "a whole ruleset", "rules": template.replace("%s", "true")},
        ]}
        path = Path(self.dir.name) / "rules_warnings.json"
        path.write_text(json.dumps(recording))
        # Tests of rules are not in the budget, which is Firestore's.
        result = replay.replay(replay.Production(self.base, PROJECT, "a-token", 0, rules=self.base), str(path))
        self.assertEqual((result["sent"], result["same"]), (6, 5))
        self.assertEqual([(d["name"], d["difference"]) for d in result["differ"]], [("elsewhere", "$.issues[0][1]: 23, production 22")])
        self.assertEqual(result["differ"][0]["rules"], "foo()")

    def test_paths_are_read_with_a_test_case_per_document(self):
        recording = {"documents": ["c/d", "c/x"], "results": [
            {"version": 2, "match": ["/c/{d}"], "condition": "true", "reads": {"c/d": "allow", "c/x": "allow"}},
            {"version": 1, "match": ["/c/{d}", "/{rest=**}"], "condition": "d == 'x'", "reads": {"c/d": "deny", "c/x": "allow"}},
            {"version": 2, "match": ["/c/{d}"], "condition": "foo()", "issues": ["Invalid function name: foo."],
             "reads": {"c/d": "deny", "c/x": "deny"}},
            {"version": 2, "match": ["/c/{d}"], "condition": "bad(",
             "compile": {"status": 400, "message": "Error compiling rules:\nL5:22 mismatched input"}},
            {"version": 2, "match": ["/c/{d}"], "condition": "false", "reads": {"c/d": "allow", "c/x": "deny"}},
            {"version": 2, "match": ["/c/{d}"], "condition": "debug(true)", "reads": {"c/d": "allow", "c/x": "allow"}},
        ]}
        path = Path(self.dir.name) / "rules_paths.json"
        path.write_text(json.dumps(recording))
        result = replay.replay(replay.Production(self.base, PROJECT, "a-token", 100, rules=self.base), str(path))
        self.assertEqual((result["sent"], result["same"]), (6, 4))
        self.assertEqual((result["knownCases"], result["known"]), (1, {"D113": 1}))
        self.assertEqual([(d["name"], d["difference"]) for d in result["differ"]],
                         [("version 2, /c/{d}: false", '$.reads.c/d: "allow", production "deny"')])
        # The ruleset `rules_paths.py` loaded, and a `get` of each document without `auth`.
        sent = next(b for b in map(json.loads, (body for _, _, _, body in StandIn.seen)) if "'x'" in json.dumps(b))
        self.assertEqual(sent["source"]["files"][0]["content"], (
            "service cloud.firestore {\n  match /databases/{database}/documents {\n    match /c/{d} {\n"
            "      match /{rest=**} {\n        allow read: if d == 'x';\n      }\n    }\n  }\n}\n"))
        self.assertEqual(sent["testSuite"]["testCases"], [
            {"expectation": "ALLOW", "request": {"auth": None, "method": "get", "path": f"/databases/(default)/documents/{d}"}}
            for d in ("c/d", "c/x")])

    def test_a_recording_of_steps_runs_each_case_on_an_empty_database(self):
        def step(method, path, status, response, body=None):
            return {"method": method, "path": path, "body": body, "status": status, "response": response}
        d = "projects/s-1/databases/(default)/documents"
        written = "2026-10-13T14:35:37.991178Z"
        recording = {"cases": [
            {"name": "write then read", "steps": [
                step("POST", f"{d}:commit", 200, {"writeResults": [{"updateTime": written}], "commitTime": written},
                     {"writes": [{"update": {"name": f"{d}/c/d", "fields": {"v": {"integerValue": "1"}}}}]}),
                step("GET", f"{d}/c/d", 200, {"name": f"{d}/c/d", "fields": {"v": {"integerValue": "1"}},
                                              "createTime": written, "updateTime": written})]},
            {"name": "a missing document", "steps": [
                step("GET", "projects/s-2/databases/(default)/documents/c/d", 404,
                     {"error": {"code": 404, "message": "not found", "status": "NOT_FOUND"}})]},
            {"name": "differs", "steps": [step("GET", "projects/s-3/databases/(default)/documents/c/x", 200, {})]},
            {"name": "a status alone", "steps": [{"method": "POST", "path": "/v1/projects/s-4/databases/(default)/documents:commit",
                                                  "body": {"writes": []}, "owner": True, "status": 200}]},
            {"name": "with rules", "rules": True, "steps": [dict(step("GET", f"{d}/c/d", 403, {}), owner=False)]},
        ]}
        path = Path(self.dir.name) / "same_document_writes.json"
        path.write_text(json.dumps(recording))
        result = replay.replay(replay.Production(self.base, PROJECT, "a-token", 100), str(path))
        self.assertEqual((result["sent"], result["same"]), (4, 3))
        self.assertEqual([d["name"] for d in result["differ"]], ["differs, step 1"])
        self.assertEqual(result["skipped"], {"evaluates rules": 1})
        # A step the exceptions record is known, and the steps after it are still compared.
        replay.KNOWN_STEPS["same_document_writes.json"] = [("D000", r"^differs, step 1$")]
        self.addCleanup(replay.KNOWN_STEPS.pop, "same_document_writes.json")
        result = replay.replay(replay.Production(self.base, PROJECT, "a-token", 100), str(path))
        self.assertEqual((result["knownCases"], result["known"], result["differ"]), (1, {"D000": 1}, []))
        recording["cases"][2]["steps"].append(step("GET", "projects/s-3/databases/(default)/documents/c/y", 200, {}))
        path.write_text(json.dumps(recording))
        result = replay.replay(replay.Production(self.base, PROJECT, "a-token", 100), str(path))
        self.assertEqual([d["name"] for d in result["differ"]], ["differs, step 2"])

    def test_times_sent_follow_the_commits(self):
        official, production = ["2026-10-10T02:41:04.131568Z"], ["2026-10-18T05:00:00.000010Z"]
        path = "c/d?readTime=2026-10-10T02%3A41%3A04.131567Z&x=2026-10-10T03%3A41%3A04.131568Z&y=2001-01-01T00:00:00Z"
        self.assertEqual(replay.shift(path, official, production),
                         "c/d?readTime=2026-10-18T05%3A00%3A00.000009Z&x=2026-10-18T06%3A00%3A00.000010Z&y=2001-01-01T00:00:00Z")
        body = '{"currentDocument": {"updateTime": "2026-10-10T02:41:04.131568Z"}}'
        self.assertEqual(replay.shift(body, official, production), '{"currentDocument": {"updateTime": "2026-10-18T05:00:00.000010Z"}}')
        self.assertEqual(replay.shift(body, official, []), body)

    def test_what_an_answer_hands_out_is_carried(self):
        found = {}
        replay.carried({"documents": [], "nextPageToken": "Cj/x="}, {"documents": [], "nextPageToken": "AFT"}, found)
        replay.carried([{"transaction": "T1"}], [{"transaction": "P1"}], found)
        self.assertEqual(found, {"Cj/x=": "AFT", "T1": "P1"})
        self.assertEqual(replay.handed_on("c?pageToken=Cj%2Fx%3D", found), "c?pageToken=AFT")
        self.assertEqual(replay.handed_on('{"transaction": "T1"}', found), '{"transaction": "P1"}')

    def test_templates_are_filled_with_the_commits(self):
        commits = ["2026-10-18T05:00:00.000010Z", "2026-10-18T05:00:01Z"]
        self.assertEqual(replay.filled('{"updateTime": "{C1+1}"} {C2} {C3}', commits),
                         '{"updateTime": "2026-10-18T05:00:00.000011Z"} 2026-10-18T05:00:01.000000Z {C3}')
        self.assertEqual(replay.filled("the stored version ({V1}) does not match", commits),
                         "the stored version (1792299600000010) does not match")

    def test_times_are_read_against_the_commits(self):
        commits = []
        answer = {"writeResults": [{"updateTime": "2026-01-01T00:00:01.5Z", "transformResults": [
            {"timestampValue": "2026-01-01T00:00:01.2Z"}, {"timestampValue": "2020-01-01T00:00:00Z"}]}],
            "commitTime": "2026-01-01T00:00:01.5Z"}
        self.assertEqual(replay.step_answer(200, answer, "p", commits)["body"], {
            "writeResults": [{"updateTime": "<commit 1>", "transformResults": [
                {"timestampValue": "<near commit 1>"}, {"timestampValue": "2020-01-01T00:00:00Z"}]}],
            "commitTime": "<commit 1>"})
        self.assertEqual(replay.step_answer(200, {"readTime": "2027-01-01T00:00:00Z"}, "p", commits)["body"],
                         {"readTime": "<time>"})
        missing = {"error": {"status": "NOT_FOUND", "message": "The database second does not exist for project own-1 Please visit "
                                                          "https://console.cloud.google.com/datastore/setup?project=own-1"}}
        self.assertNotIn("own-1", json.dumps(replay.step_answer(404, missing, "own-1", [])))
        listed = {"documents": [{"name": "projects/p/databases/(default)/documents/c/TCvDCsQgNWUpqCrYXQTB"}], "nextPageToken": "x"}
        self.assertEqual(replay.step_answer(200, listed, "p", [])["body"],
                         {"documents": [{"name": "projects/{project}/databases/(default)/documents/c/<auto>"}], "nextPageToken": "<token>"})
        self.assertEqual(replay.step_answer(400, {"error": {"status": "FAILED_PRECONDITION", "message":
                                                            "the stored version (1792261663729293) does not match"}}, "p", [])["message"],
                         "the stored version (<version>) does not match")

    def test_a_placeholder_matches_within_a_string(self):
        official = '{"error":{"message":"the stored version (<version>) does not match (42)"}}'
        self.assertTrue(replay.same_body(official, '{\n  "error": {"message": "the stored version (1792) does not match (42)"}\n}'))
        self.assertFalse(replay.same_body(official, '{"error": {"message": "the stored version (1792) does not match (43)"}}'))
        self.assertFalse(replay.same_body(official, '{"error": {"message": "the stored version () does not match (42)"}}'))
        self.assertFalse(replay.same_body('{"a": "<time>"}', '{"a": 1}'))
        self.assertTrue(replay.same_body('{"a": "x.y"}', '{"a": "x.y"}'))
        # An index into a resource name counts the project ID's characters.
        self.assertTrue(replay.same_body('{"m": "Document name \\"x\\" lacks \\"/\\" at index 53."}',
                                         '{"m": "Document name \\"x\\" lacks \\"/\\" at index 52."}'))
        self.assertFalse(replay.same_body('{"m": "lacks \\"/\\" at index 53."}', '{"m": "has \\"/\\" at index 52."}'))
        # Numbers by value; a boolean is not a number.
        self.assertTrue(replay.same_body('{"doubleValue": 1.0}', '{"doubleValue": 1}'))
        self.assertFalse(replay.same_body('{"doubleValue": 1.5}', '{"doubleValue": 1}'))
        self.assertFalse(replay.same_body('{"a": true}', '{"a": 1}'))
        self.assertFalse(replay.same_body('{"a": "x.y"}', '{"a": "xzy"}'))

    def test_the_budget_stops_a_run_and_the_report_is_written(self):
        base = "/v1/projects/{project}/databases/(default)/documents"
        cases = [{"name": f"read {i}", "method": "GET", "path": f"{base}/c/{i}", "headers": {"Authorization": "Bearer owner"},
                  "compare": "status", "outcome": {"status": 404, "contentType": "application/json", "body": "{}"}}
                 for i in range(20)]
        out = Path(self.dir.name) / "out"
        os.environ[replay.TOKEN_ENV] = "a-token"
        try:
            with self.assertRaisesRegex(RuntimeError, "budget of 10"):
                replay.main(["--project", PROJECT, "--out", str(out), "--base", self.base, "--budget", "10",
                             self.fixture(cases)])
        finally:
            del os.environ[replay.TOKEN_ENV]
        report = json.loads((out / "report.json").read_text())
        self.assertEqual(report["requests"], 10)
        self.assertEqual(report["project"], "{project}")
        self.assertNotIn("a-token", (out / "report.json").read_text() + (out / "report.md").read_text())


    def deploy(self, *fixtures, shard=None):
        """Runs the replay with rules deployed (`--deploy-rules`); its report."""
        out = Path(self.dir.name) / "out"
        os.environ[replay.TOKEN_ENV] = "a-token"
        try:
            replay.main(["--project", PROJECT, "--out", str(out), "--base", self.base, "--rules-base", self.base,
                         "--deploy-rules", *(["--shard", shard] if shard else []), *fixtures])
        finally:
            del os.environ[replay.TOKEN_ENV]
        return json.loads((out / "report.json").read_text())

    def rules_recording(self, cases):
        path = Path(self.dir.name) / "rules_request.json"
        path.write_text(json.dumps(cases))
        return str(path)

    def test_recordings_of_rules_are_sent_with_their_rules_deployed(self):
        def step(method, path, auth, status, response=None, body=None):
            return {"method": method, "path": path, "body": body, "auth": auth, "status": status, "response": response}

        def load(condition):
            rules = ("rules_version = '2';\nservice cloud.firestore {\n  match /databases/{database}/documents {\n"
                     f"    match /c/{{d}} {{\n      allow read: if {condition};\n    }}\n  }}\n}}\n")
            return step("PUT", "/emulator/v1/projects/req:securityRules", None, 200, {},
                        {"rules": {"files": [{"name": "firestore.rules", "content": rules}]}})
        d, owner = "/v1/projects/req/databases/(default)/documents", "Bearer owner"
        write = step("PATCH", f"{d}/c/d", owner, 200, None, {"fields": {"n": {"integerValue": "1"}}})
        denied = {"error": {"code": 403, "message": "\nfalse for 'get' @ L5", "status": "PERMISSION_DENIED"}}
        cases = [
            {"name": "allowed", "steps": [write, load("true"), step("GET", f"{d}/c/d", None, 200)]},
            {"name": "missing", "steps": [load("true"), step("GET", f"{d}/c/x", None, 404)]},
            {"name": "denied", "steps": [write, load("false"), step("GET", f"{d}/c/d", None, 403, denied)]},
            {"name": "differs", "steps": [write, load("false"), step("GET", f"{d}/c/d", None, 200)]},
            {"name": "a user's", "steps": [load("true"), step("GET", f"{d}/c/d", "Bearer e30.e30.", 200)]},
            {"name": "coverage", "steps": [load("true"), step("GET", "/emulator/v1/projects/req:ruleCoverage", None, 200)]},
            {"name": "too early", "steps": [step("GET", f"{d}/c/d", None, 404), load("true")]},
        ]
        report = self.deploy(self.rules_recording(cases))
        result = report["recordings"][0]
        self.assertEqual((result["sent"], result["same"], result["knownCases"], result["known"]), (4, 2, 1, {"D118": 1}))
        self.assertEqual([d["name"] for d in result["differ"]], ["differs, step 3"])
        self.assertEqual(result["skipped"], {"sends a user's token": 1, "uses the official emulator's own API": 1,
                                             "sends a request before it loads rules": 1})
        # A ruleset for each, and twice again for the case that differed; each marked, and all
        # gone at the end with the release.
        self.assertEqual(len(StandIn.released), 4)
        self.assertTrue(all(content.endswith(release.MARK) for content in StandIn.released))
        self.assertEqual((StandIn.release, StandIn.rulesets), (None, {}))
        # The owner's steps carry the token, the others no credentials.
        sent = [(m, p.rsplit("/", 1)[-1], auth) for m, p, auth, _ in StandIn.seen if "/documents/c/" in p]
        self.assertIn(("PATCH", "d", "Bearer a-token"), sent)
        self.assertIn(("GET", "d", None), sent)
        self.assertNotIn(("GET", "d", "Bearer a-token"), sent)
        self.assertEqual(report["deployed"], "0/1")
        self.assertIn("rules deployed", (Path(self.dir.name) / "out" / "report.md").read_text())

    def test_a_user_s_steps_are_sent_with_a_real_id_token(self):
        def step(method, path, auth, status, response=None, body=None):
            return {"method": method, "path": path, "body": body, "auth": auth, "status": status, "response": response}

        def load(condition):
            rules = ("rules_version = '2';\nservice cloud.firestore {\n  match /databases/{database}/documents {\n"
                     f"    match /c/{{d}} {{\n      allow read: if {condition};\n    }}\n  }}\n}}\n")
            return step("PUT", "/emulator/v1/projects/list:securityRules", None, 200, None,
                        {"rules": {"files": [{"name": "firestore.rules", "content": rules}]}})
        d, owner = "/v1/projects/list/databases/(default)/documents", "Bearer owner"
        # `rules_list.json`'s token, {"alg":"none"}.{"sub":"u1"}., and one with an email too.
        u1 = "Bearer eyJhbGciOiJub25lIn0.eyJzdWIiOiJ1MSJ9."
        email = "Bearer eyJhbGciOiJub25lIn0.eyJzdWIiOiJ1MSIsImVtYWlsIjoiYUBleGFtcGxlLmNvbSJ9."
        write = step("PATCH", f"{d}/c/d", owner, 200, None, {"fields": {"n": {"integerValue": "1"}}})
        denied = {"error": {"code": 403, "message": "\nfalse for 'get' @ L5", "status": "PERMISSION_DENIED"}}
        cases = [
            {"name": "the user's", "steps": [write, load("request.auth.uid == 'u1'"), step("GET", f"{d}/c/d", u1, 200)]},
            {"name": "another user's", "steps": [write, load("request.auth.uid == 'u2'"),
                                                 step("GET", f"{d}/c/d", u1, 403, denied)]},
            {"name": "signed in", "steps": [load("request.auth != null"), step("GET", f"{d}/c/x", u1, 404)]},
            {"name": "with an email", "steps": [load("true"), step("GET", f"{d}/c/d", email, 200)]},
        ]
        out, signer = Path(self.dir.name) / "out", f"parity@{PROJECT}.iam.gserviceaccount.com"
        os.environ[replay.TOKEN_ENV], os.environ[id_tokens.API_KEY_ENV] = "a-token", "an-api-key"
        try:
            replay.main(["--project", PROJECT, "--out", str(out), "--base", self.base, "--rules-base", self.base,
                         "--deploy-rules", "--id-tokens", "--signer", signer, "--iam-base", self.base,
                         "--identity-base", self.base, self.rules_recording(cases)])
        finally:
            del os.environ[replay.TOKEN_ENV], os.environ[id_tokens.API_KEY_ENV]
        result = json.loads((out / "report.json").read_text())["recordings"][0]
        self.assertEqual((result["sent"], result["same"], result["knownCases"], result["known"]), (3, 2, 1, {"D118": 1}))
        self.assertEqual((result["differ"], result["skipped"]), ([], {"sends a token no real one stands for": 1}))
        # One custom token, signed as the signer, for the run's every step as u1; exchanged without
        # credentials but the API key.
        self.assertEqual(len(StandIn.signed), 1)
        claims = StandIn.signed[0]
        self.assertEqual((claims["iss"], claims["sub"], claims["uid"], claims["aud"], claims["exp"] - claims["iat"]),
                         (signer, signer, "u1", id_tokens.AUDIENCE, 3600))
        self.assertIn(("POST", "/v1/accounts:signInWithCustomToken", None),
                      [(m, p, auth) for m, p, auth, _ in StandIn.seen])
        sent = {auth for m, p, auth, _ in StandIn.seen if m == "GET" and "/documents/c/" in p}
        self.assertEqual(sent, {"Bearer id-token-0-for-u1"})
        written = (out / "report.json").read_text() + (out / "report.md").read_text()
        self.assertNotIn("an-api-key", written)
        self.assertNotIn("id-token-0", written)

    def test_only_a_token_a_real_one_stands_for_is_replaced(self):
        def token(header, payload, signature=""):
            def part(value):
                return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")
            return f"Bearer {part(header)}.{part(payload)}.{signature}"
        none = {"alg": "none"}
        self.assertEqual(id_tokens.uid("Bearer eyJhbGciOiJub25lIn0.eyJzdWIiOiJ1MSJ9."), "u1")
        self.assertEqual(id_tokens.uid(token(none, {"sub": "u2", "user_id": "u2"})), "u2")
        for auth in (None, "Bearer owner", "Bearer e30.e30.", token(none, {"sub": "u1", "user_id": "u2"}),
                     token(none, {"sub": "u1", "exp": 1}), token(none, {"sub": ""}), token({"alg": "RS256"}, {"sub": "u1"}),
                     token(none, {"sub": "u1"}, "signature")):
            self.assertIsNone(id_tokens.uid(auth), auth)

    def test_an_id_token_is_made_again_before_it_ends(self):
        production = replay.Production(self.base, PROJECT, "a-token", 100)
        tokens = id_tokens.IdTokens(production, f"parity@{PROJECT}.iam.gserviceaccount.com", "an-api-key", self.base, self.base)
        first = tokens.token("u1")
        self.assertEqual(tokens.token("u1"), first)
        tokens.made["u1"] = (first, time.time() + id_tokens.REMAKE_BEFORE - 1)
        self.assertNotEqual(tokens.token("u1"), first)
        self.assertEqual(len(StandIn.signed), 2)
        # A refusal stops the run, and does not show the key.
        tokens.api_key, tokens.made = "a-wrong-key", {}
        with self.assertRaisesRegex(RuntimeError, "exchanging a custom token answered 400") as raised:
            tokens.token("u1")
        self.assertNotIn("a-wrong-key", str(raised.exception))

    def test_id_tokens_need_rules_deployed_a_signer_and_an_api_key(self):
        os.environ[replay.TOKEN_ENV] = "a-token"
        try:
            for args in (["--id-tokens", "--signer", "s"], ["--deploy-rules", "--id-tokens"],
                         ["--deploy-rules", "--id-tokens", "--signer", "s"]):
                with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                    replay.main(["--project", PROJECT, "--out", str(Path(self.dir.name) / "out"), *args, "f.json"])
        finally:
            del os.environ[replay.TOKEN_ENV]

    def test_what_production_does_with_transactions_and_verifies_is_known(self):
        def step(method, path, auth, status, response=None, body=None):
            return {"method": method, "path": path, "body": body, "auth": auth, "status": status, "response": response}
        rules = ("rules_version = '2';\nservice cloud.firestore {\n  match /databases/{database}/documents {\n"
                 "    match /c/{d} {\n      allow read, write: if true;\n    }\n  }\n}\n")
        load = step("PUT", "/emulator/v1/projects/req:securityRules", None, 200, {},
                    {"rules": {"files": [{"name": "firestore.rules", "content": rules}]}})
        d = "/v1/projects/req/databases/(default)/documents"

        def commit(write, written, at):
            """A commit of one write by the owner, its result written at `written` and the commit at `at`."""
            return step("POST", f"{d}:commit", "Bearer owner", 200, {"writeResults": [{"updateTime": written}],
                                                                       "commitTime": at}, {"writes": [write]})
        # The first commit of each case: a document written, as each case of a recording writes first.
        first = commit({"update": {"name": "projects/req/databases/(default)/documents/c/a", "fields": {}}},
                       "2026-10-12T12:12:59.960176Z", "2026-10-12T12:12:59.960176Z")
        cases = [
            # Begun without credentials by the official emulator, refused by production (D127):
            # the commit in it is not sent.
            {"name": "in a transaction", "steps": [
                load, step("POST", f"{d}:beginTransaction", None, 200, {"transaction": "EQMAAAAAAAAA"}, {}),
                step("POST", f"{d}:commit", None, 200, {"writeResults": [], "commitTime": "2026-10-12T12:13:02.204156Z"},
                     {"writes": [], "transaction": "EQMAAAAAAAAA"})]},
            # A time just before the commit on the official emulator, the commit's in production (D128).
            {"name": "a missing document", "steps": [load, first, commit(
                {"verify": "projects/req/databases/(default)/documents/c/m", "currentDocument": {"exists": False}},
                "2026-10-12T12:13:00.416070Z", "2026-10-12T12:13:00.422289Z")]},
            # Not the time of a verify of a missing document: a difference.
            {"name": "an update", "steps": [load, first, commit(
                {"update": {"name": "projects/req/databases/(default)/documents/c/b", "fields": {}}},
                "2026-10-12T12:13:00.416070Z", "2026-10-12T12:13:00.422289Z")]},
        ]
        result = self.deploy(self.rules_recording(cases))["recordings"][0]
        self.assertEqual((result["sent"], result["knownCases"], result["known"]), (3, 2, {"D127": 1, "D128": 1}))
        self.assertEqual([d["name"] for d in result["differ"]], ["an update, step 3"])
        self.assertFalse(any(path.endswith(":commit") and "EQMAAAAAAAAA" in (body or "") for _, path, _, body in StandIn.seen))

    def test_what_an_earlier_case_of_a_recording_of_rules_wrote_is_written_first(self):
        def step(method, path, auth, status, response=None, body=None):
            return {"method": method, "path": path, "body": body, "auth": auth, "status": status, "response": response}

        rules = ("rules_version = '2';\nservice cloud.firestore {\n  match /databases/{database}/documents {\n"
                 "    match /{document=**} {\n      allow read, write: if true;\n    }\n  }\n}\n")
        load = step("PUT", "/emulator/v1/projects/req:securityRules", None, 200, {},
                    {"rules": {"files": [{"name": "firestore.rules", "content": rules}]}})
        d, owner = "/v1/projects/req/databases/(default)/documents", "Bearer owner"
        before, at, later = "2026-10-12T08:38:10.654259Z", "2026-10-12T08:38:10.762508Z", "2026-10-12T08:38:10.900000Z"
        n = {"n": {"integerValue": "1"}}
        write = step("PATCH", f"{d}/c/d", owner, 200, {"name": "projects/req/databases/(default)/documents/c/d", "fields": n,
                                                       "createTime": at, "updateTime": at}, {"fields": n})
        group = {"structuredQuery": {"from": [{"collectionId": "s", "allDescendants": True}]}}
        # The official emulator found a document an earlier case wrote, before this one's write.
        found = [{"document": {"name": "projects/req/databases/(default)/documents/c/d/s/e", "fields": n,
                               "createTime": before, "updateTime": before}, "readTime": later, "done": True}]
        commit = {"writes": [{"update": {"name": "projects/req/databases/(default)/documents/c/w", "fields": n}}]}
        denied = {"error": {"code": 403, "message": "\nfalse for 'list' @ L6", "status": "PERMISSION_DENIED"}}
        cases = [
            {"name": "found", "steps": [write, load, step("POST", f"{d}:runQuery", owner, 200, found, group)]},
            {"name": "rewritten", "steps": [write, load, step("POST", f"{d}:commit", owner, 200, {
                "writeResults": [{"updateTime": before}], "commitTime": later}, commit)]},
            {"name": "counted", "steps": [load, step("POST", f"{d}:runAggregationQuery", owner, 200, [
                {"result": {"aggregateFields": {"n": {"integerValue": "1"}}}, "readTime": later, "done": True}], {
                "structuredAggregationQuery": {"structuredQuery": group["structuredQuery"], "aggregations": [
                    {"alias": "n", "count": {}}]}})]},
            {"name": "denied", "steps": [load, step("POST", f"{d}:runQuery", None, 403, denied, group)]},
            {"name": "skipped", "steps": [load, step("POST", f"{d}:runQuery", owner, 200, [{"readTime": later, "done": True}], {
                "structuredQuery": {"from": [{"collectionId": "c"}], "offset": 1}})]},
            {"name": "needs an index", "steps": [load, step("POST", f"{d}:runQuery", owner, 200, [{"readTime": later, "done": True}],
                                                            {"structuredQuery": {"from": [{"collectionId": "ix"}]}})]},
        ]
        report = self.deploy(self.rules_recording(cases))
        result = report["recordings"][0]
        self.assertEqual(result["differ"], [])
        self.assertEqual(result["skipped"], {"writes what an earlier case of its recording wrote": 1,
                                             "counts what an earlier case of its recording wrote": 1})
        # Written first, the document is found; production sends no `done` (D099), puts a denial
        # in an array (D098) with its own message (D118), and what an offset skipped in a result
        # of its own (D099).
        self.assertEqual((result["sent"], result["same"], result["knownCases"]), (4, 0, 3))
        self.assertEqual(result["known"], {"D099": 2, "D098": 1, "D118": 1})
        self.assertTrue(any(path.endswith(":commit") and "documents/c/d/s/e" in (body or "") for _, path, _, body in StandIn.seen))
        self.assertEqual(result["needsIndex"], ["needs an index"])
        self.assertEqual([i["collectionGroup"] for i in result["indexes"]], ["ix"])

    def test_a_link_to_create_an_index_is_masked_in_a_step_s_answer(self):
        link = index_link(PROJECT, "ix", [("a", 1), ("__name__", 1)])
        answer = replay.step_answer(400, [{"error": {"code": 400, "message": f"The query requires an index. You can create it here: {link}",
                                                     "status": "FAILED_PRECONDITION"}}], PROJECT, [])
        self.assertEqual(answer["body"][0]["error"]["message"], "The query requires an index. You can create it here: <index link>")
        self.assertNotIn("create_composite", json.dumps(answer))

    def test_a_case_sent_before_its_release_reached_every_server_is_sent_again(self):
        StandIn.lag = 1
        rules = ("rules_version = '2';\nservice cloud.firestore {\n  match /databases/{database}/documents {\n"
                 "    match /c/{d} {\n      allow read: if true;\n    }\n  }\n}\n")
        case = {"name": "allowed", "steps": [
            {"method": "PUT", "path": "/emulator/v1/projects/req:securityRules", "auth": None, "status": 200, "response": {},
             "body": {"rules": {"files": [{"name": "firestore.rules", "content": rules}]}}},
            {"method": "GET", "path": "/v1/projects/req/databases/(default)/documents/c/x", "auth": None, "status": 404,
             "body": None, "response": None}]}
        report = self.deploy(self.rules_recording([case]))
        result = report["recordings"][0]
        self.assertEqual((result["same"], result["settled"], result["differ"]), (1, 1, []))
        self.assertIn("were the same when sent again", (Path(self.dir.name) / "out" / "report.md").read_text())

    def test_a_case_answered_by_the_release_before_when_sent_again_is_sent_a_third_time(self):
        # Each release decides the request after it as the one before did: sent again, each case
        # comes after the other's ruleset, released again seconds before.
        StandIn.lag = 1

        def case(name, condition, status, response=None):
            rules = ("rules_version = '2';\nservice cloud.firestore {\n  match /databases/{database}/documents {\n"
                     f"    match /c/{{d}} {{\n      allow read: if {condition};\n    }}\n  }}\n}}\n")
            return {"name": name, "steps": [
                {"method": "PUT", "path": "/emulator/v1/projects/req:securityRules", "auth": None, "status": 200,
                 "response": {}, "body": {"rules": {"files": [{"name": "firestore.rules", "content": rules}]}}},
                {"method": "GET", "path": "/v1/projects/req/databases/(default)/documents/c/x", "auth": None,
                 "status": status, "body": None, "response": response}]}
        denied = {"error": {"code": 403, "message": "\nfalse for 'get' @ L5", "status": "PERMISSION_DENIED"}}
        settles = []
        deploy = release.Rules.deploy

        def deployed(rules, source, settle=None):
            settles.append(settle)
            return deploy(rules, source, settle)
        with mock.patch.object(release.Rules, "deploy", deployed):
            report = self.deploy(self.rules_recording([case("allowed", "true", 404), case("denied", "false", 403, denied)]))
        result = report["recordings"][0]
        self.assertEqual((result["same"], result["knownCases"], result["settled"], result["differ"]), (1, 1, 2, []))
        # Each released, then each again, and, differing again, a third time, given `LAST_SETTLE`.
        self.assertEqual(settles, [None, None, None, replay.LAST_SETTLE, None, replay.LAST_SETTLE])
        self.assertEqual(len(StandIn.released), 6)

    def test_a_case_that_loads_two_rulesets_has_each_released_in_turn(self):
        def step(method, path, auth, status, response=None, body=None):
            return {"method": method, "path": path, "body": body, "auth": auth, "status": status, "response": response}

        def load(condition):
            rules = ("rules_version = '2';\nservice cloud.firestore {\n  match /databases/{database}/documents {\n"
                     f"    match /c/{{d}} {{\n      allow read: if {condition};\n    }}\n  }}\n}}\n")
            return step("PUT", "/emulator/v1/projects/expressions:securityRules", None, 200, None,
                        {"rules": {"files": [{"name": "firestore.rules", "content": rules}]}})
        d = "/v1/projects/expressions/databases/(default)/documents"
        write = step("PATCH", f"{d}/c/d", "Bearer owner", 200, None, {"fields": {"n": {"integerValue": "1"}}})
        denied = {"error": {"code": 403, "message": "\nfalse for 'get' @ L5", "status": "PERMISSION_DENIED"}}
        cases = [
            {"name": "allowed, then denied", "steps": [
                write, load("true"), step("GET", f"{d}/c/d", None, 200), load("false"), step("GET", f"{d}/c/d", None, 403, denied)]},
            {"name": "denied, then denied again", "steps": [
                write, load("false"), step("GET", f"{d}/c/d", None, 403, denied), load("true"), step("GET", f"{d}/c/d", None, 403, denied)]},
            {"name": "one", "steps": [load("true"), step("GET", f"{d}/c/x", None, 404)]},
        ]
        path = Path(self.dir.name) / "rules_expressions.json"
        path.write_text(json.dumps(cases))
        result = self.deploy(str(path))["recordings"][0]
        self.assertEqual((result["sent"], result["same"], result["knownCases"], result["known"]), (3, 1, 1, {"D118": 1}))
        self.assertEqual([d["name"] for d in result["differ"]], ["denied, then denied again, step 5"])
        # Each case's rulesets as it comes to them, the ruleset of the case that loads one once,
        # and those of the case that differed in turn, twice again.
        conditions = [re.search(r"allow read: if (\w+);", content).group(1) for content in StandIn.released]
        self.assertEqual(conditions, ["true", "false", "false", "true", "true", "false", "true", "false", "true"])
        self.assertEqual((StandIn.release, StandIn.rulesets), (None, {}))

    def test_the_documents_a_case_set_up_are_written_for_the_cases_after_it(self):
        # `rules_expressions.json` keeps no successful answer: the cases after its `documents`
        # read what that case wrote, and of a read that began a transaction it kept the
        # transaction alone.
        def step(method, path, auth, status, response=None, body=None):
            return {"method": method, "path": path, "body": body, "auth": auth, "status": status, "response": response}

        def load(condition):
            rules = ("rules_version = '2';\nservice cloud.firestore {\n  match /databases/{database}/documents {\n"
                     f"    match /c/{{d}} {{\n      allow read: if {condition};\n    }}\n  }}\n}}\n")
            return step("PUT", "/emulator/v1/projects/expressions:securityRules", None, 200, None,
                        {"rules": {"files": [{"name": "firestore.rules", "content": rules}]}})
        d = "/v1/projects/expressions/databases/(default)/documents"
        missing = {"error": {"code": 404, "message": "not found", "status": "NOT_FOUND"}}
        n = {"fields": {"n": {"integerValue": "1"}}}
        cases = [
            {"name": "before", "steps": [load("true"), step("GET", f"{d}/c/e", None, 404, missing)]},
            {"name": "documents", "steps": [step("DELETE", f"{d}/c/e", "Bearer owner", 200), step("PATCH", f"{d}/c/e", "Bearer owner", 200, None, n),
                                            step("PATCH", f"{d}/c/x", "Bearer owner", 200, None, n), step("DELETE", f"{d}/c/x", "Bearer owner", 200)]},
            {"name": "after", "steps": [load("resource.data.n == 1"), step("GET", f"{d}/c/e", None, 200)]},
            {"name": "a batchGet that begins a transaction", "steps": [
                load("false"),
                step("POST", f"{d}:batchGet", "Bearer owner", 200, [{"transaction": "EZIVAAAAAAAA"}],
                     {"documents": ["projects/expressions/databases/(default)/documents/c/e"], "newTransaction": {}}),
                step("POST", f"{d}:rollback", "Bearer owner", 200, None, {"transaction": "EZIVAAAAAAAA"})]},
        ]
        path = Path(self.dir.name) / "rules_expressions.json"
        path.write_text(json.dumps(cases))
        result = self.deploy(str(path))["recordings"][0]
        self.assertEqual(result["differ"], [])
        self.assertEqual((result["sent"], result["same"], result["skipped"]), (3, 3, {"does not load a ruleset": 1}))
        # What is left written, what is deleted not; and the transaction production began rolled back.
        sent = [(method, path, body) for method, path, _, body in StandIn.seen]
        self.assertEqual(sum(1 for _, path, body in sent if path.endswith(":commit") and "documents/c/e\"" in (body or "")
                             and "\"update\"" in body), 2)
        self.assertFalse(any("documents/c/x" in (body or "") for _, _, body in sent))
        self.assertIn(("POST", f"{d}:rollback".replace("expressions", PROJECT), '{"transaction": "dHgx"}'), sent)

    def test_conditions_that_read_are_deployed(self):
        rules = ("rules_version = '2';\nservice cloud.firestore {\n  match /databases/{database}/documents {\n"
                 "    match /rooms/{room} {\n      allow read: if %s;\n    }\n  }\n}\n")
        recording = {
            "document": {"n": {"integerValue": "1"},
                         "ref": {"referenceValue": "projects/rules-eval/databases/(default)/documents/rooms/r2"}},
            "rules": rules,
            "results": [
                {"name": "a", "condition": "resource.data.n == 1", "outcome": "allow"},
                {"name": "b", "condition": "resource.data.n == 2", "outcome": "deny", "message": "\nfalse for 'get' @ L5"},
                {"name": "c", "condition": "request.path[0] == 'databases'", "outcome": "allow"},
                {"name": "d", "condition": "true", "outcome": "allow"},
                {"name": "e", "condition": "resource.data.n == 1 && bad(", "outcome": "compile", "message": "x"},
                {"name": "f", "condition": "resource.data.n == 1 && foo()", "outcome": "deny",
                 "issues": ["Invalid function name: foo."]},
                {"name": "batch", "condition": "getAfter(/databases/$(database)/documents/c/$(d)) != null",
                 "writes": ["+w"], "outcome": "allow"},
            ]}
        path = Path(self.dir.name) / "rules_eval.json"
        path.write_text(json.dumps(recording))
        result = self.deploy(str(path))["recordings"][0]
        self.assertEqual((result["sent"], result["same"]), (5, 4))
        self.assertEqual([d["name"] for d in result["differ"]], ["c"])
        self.assertEqual(result["skipped"], {"a batch of writes": 1, "tested with projects.test, not deployed": 1})
        # Those that do not depend on where the document is, together, each on a collection of its
        # own; the other alone, then twice again; the one that does not compile not at all.
        self.assertEqual(len(StandIn.released), 4)
        self.assertEqual(re.findall(r"match /(\w+)/", StandIn.released[0]), ["databases", "e0", "e1", "e4"])
        self.assertIn("match /rooms/{room}", StandIn.released[1])
        # The document is written in the replay's project, its reference too.
        commits = [b for m, p, _, b in StandIn.seen if p.endswith(":commit") and b and "rooms/r1" in b]
        self.assertIn(f"projects/{PROJECT}/databases/(default)/documents/rooms/r2", commits[0])
        self.assertNotIn("rules-eval", commits[0])

    def test_rules_the_replay_did_not_make_are_left_alone(self):
        theirs = f"projects/{PROJECT}/rulesets/theirs"
        StandIn.rulesets, StandIn.release = {theirs: "rules_version = '2';\n"}, theirs
        with self.assertRaisesRegex(RuntimeError, "did not make"):
            self.deploy(self.rules_recording([]))
        self.assertEqual((StandIn.release, list(StandIn.rulesets)), (theirs, [theirs]))
        self.assertFalse([p for _, p, _, _ in StandIn.seen if "/databases/" in p])

    def test_what_a_stopped_run_left_is_taken_down(self):
        def left():
            mine = [f"projects/{PROJECT}/rulesets/left-{i}" for i in range(2)]
            StandIn.rulesets = {mine[0]: "a\n" + release.MARK, mine[1]: "b\n" + release.MARK,
                                f"projects/{PROJECT}/rulesets/theirs": "c\n"}
            StandIn.release = mine[0]
        left()
        self.deploy(self.rules_recording([]))
        self.assertEqual((StandIn.release, list(StandIn.rulesets)), (None, [f"projects/{PROJECT}/rulesets/theirs"]))
        # As the workflow takes them down after a run, whatever happened, isolated (`-I`).
        left()
        script = Path(__file__).resolve().parent / "release.py"
        done = subprocess.run([sys.executable, "-I", "-B", str(script), "--project", PROJECT, "--rules-base", self.base],
                              env={**os.environ, replay.TOKEN_ENV: "a-token"}, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual((StandIn.release, list(StandIn.rulesets)), (None, [f"projects/{PROJECT}/rulesets/theirs"]))

    def test_shards_share_out_what_deploys_rules(self):
        production = replay.Production(self.base, PROJECT, "a-token", 100)
        keys = [f"resource.data.n == {i}" for i in range(50)]
        shared = []
        for i in range(7):
            production.shard = (i, 7)
            shared += [k for k in keys if replay.in_shard(production, k)]
        self.assertEqual(sorted(shared), sorted(keys))
        self.assertTrue(0 < len([k for k in keys if replay.in_shard(production, k)]) < len(keys))
        for wrong in (["--shard", "7/7", "--deploy-rules"], ["--shard", "1/7"], ["--shard", "x"]):
            with self.assertRaises(SystemExit):
                replay.main(["--project", PROJECT, "--out", self.dir.name, *wrong, "f.json"])

    def datastore_recording(self, every_case=False):
        """A recording in Datastore mode: an ID allocated, then written and read; a query's cursor
        carried to the next; a query that needs an index; requests to another database and another
        project, one of the emulator's own and one of the Firestore API. With `every_case`, what
        most cases have is given once, and only the recorder says the mode, as in
        `datastore_gql_errors.json`."""
        def answer(status, body):
            return {"status": status, "contentType": "application/json", "body": json.dumps(body, indent=2)}

        def case(name, method, body, outcome, **more):
            return {"name": name, "method": "POST", "path": "/v1/projects/{project}:" + method,
                    "headers": {"Content-Type": "application/json"}, "body": body, "compare": "exact",
                    "outcome": outcome, **more}

        task = [{"kind": "Task", "id": "5629499534213120"}]
        key = {"partitionId": {"projectId": "{project}"}, "path": task}
        properties = {"a": {"integerValue": "1"}}
        dataset = [{"key": {"path": [{"kind": "P", "name": n}]}, "properties": {"n": {"stringValue": n}}} for n in ("p1", "p2")]
        p2 = {"entity": {"key": {"partitionId": {"projectId": "{project}"}, "path": [{"kind": "P", "name": "p2"}]},
                         "properties": {"n": {"stringValue": "p2"}}}, "cursor": "<cursor>"}
        cases = [
            case("allocate", "allocateIds", {"keys": [{"path": [{"kind": "Task"}]}]}, answer(200, {"keys": [key]})),
            case("write it", "commit", {"mode": "NON_TRANSACTIONAL", "mutations": [{"upsert": {"key": {"path": task},
                                                                                         "properties": properties}}]},
                 answer(200, {"mutationResults": [{"version": "<version>", "updateTime": "<time>", "createTime": "<time>"}],
                              "commitTime": "<time>"})),
            case("read it", "lookup", {"keys": [{"partitionId": {"projectId": "{project}"}, "path": task}]},
                 answer(200, {"found": [{"entity": {"key": key, "properties": properties}, "version": "<version>"}],
                              "readTime": "<time>"})),
            case("the first P", "runQuery", {"query": {"kind": [{"name": "P"}], "limit": 1}},
                 answer(200, {"batch": {"entityResultType": "FULL", "entityResults": [{**p2, "entity": {
                     "key": {"partitionId": {"projectId": "{project}"}, "path": [{"kind": "P", "name": "p1"}]},
                     "properties": {"n": {"stringValue": "p1"}}}}], "endCursor": "<cursor>", "moreResults": "NO_MORE_RESULTS"}}),
                 defines={"c1": "batch.endCursor"}),
            case("after it", "runQuery", {"query": {"kind": [{"name": "P"}], "startCursor": "<c1>"}},
                 answer(200, {"batch": {"entityResultType": "FULL", "entityResults": [p2], "endCursor": "<cursor>",
                                        "moreResults": "NO_MORE_RESULTS"}})),
            case("needs an index", "runQuery", {"query": {"kind": [{"name": "Ix"}], "order": [{"property": {"name": "b"}}]}},
                 answer(200, {"batch": {}})),
            case("another database's", "lookup", {"databaseId": "other", "keys": [{"path": task}]}, answer(200, {})),
            {**case("another project's", "lookup", {"keys": [{"path": task}]}, answer(200, {})),
             "path": "/v1/projects/{project}-ids1:lookup"},
            {"name": "the emulator's own", "method": "DELETE", "path": "/emulator/v1/projects/{project}/databases/(default)/documents",
             "headers": {}, "compare": "exact", "outcome": answer(200, {})},
            {"name": "the Firestore API", "method": "GET", "path": "/v1/projects/{project}/databases/(default)/documents/c/d",
             "headers": {"Content-Type": "application/json"}, "compare": "exact",
             "outcome": answer(400, {"error": {"code": 400, "status": "FAILED_PRECONDITION", "message":
                 "The Cloud Firestore API is not available for Firestore in Datastore Mode database "
                 "projects/{project}/databases/(default)."}})},
        ]
        path = Path(self.dir.name) / "datastore.json"
        if every_case:
            every = {"method": "POST", "headers": {"Content-Type": "application/json"}, "compare": "exact"}
            cases = [{k: v for k, v in c.items() if k not in every or every[k] != v} for c in cases]
            path.write_text(json.dumps({"generated_by": "tools/oracle/datastore_x.py", "every_case": every,
                                        "dataset": dataset, "cases": cases}))
        else:
            path.write_text(json.dumps({"mode": "datastore-mode", "dataset": dataset, "cases": cases}))
        return str(path)

    def test_a_recording_in_datastore_mode_goes_to_the_datastore_mode_database(self):
        # An entity a run before left, in a namespace.
        StandIn.entities = {json.dumps(["ns", [{"kind": "Old", "name": "x"}]]): {"key": {
            "partitionId": {"projectId": PROJECT, "databaseId": "ds", "namespaceId": "ns"}, "path": [{"kind": "Old", "name": "x"}]}}}
        production = replay.Production(self.base, PROJECT, "a-token", 100)
        production.datastore = datastore.Database(production, "ds", self.base)
        result = replay.replay(production, self.datastore_recording())
        self.assertEqual(result["skipped"], {"another database's": 1, "another project's": 1,
                                             "the official emulator's own API": 1})
        # Production's ID took the official emulator's place, and was read back as it; the
        # cursor of the first query went to the next. A commit production answers without
        # `commitTime`, and with `indexUpdates`, is known (D120).
        self.assertEqual((result["sent"], result["same"], result["knownCases"], result["known"]), (7, 5, 1, {"D120": 1}))
        self.assertEqual(result["differ"], [])
        self.assertEqual(result["needsIndex"], ["needs an index"])
        self.assertEqual(result["datastoreIndexes"], [{"kind": "Ix", "ancestor": False, "properties": [
            {"name": "a", "direction": "asc"}, {"name": "b", "direction": "desc"}]}])
        commits = [json.loads(body) for _, path, _, body in StandIn.seen if path.endswith(":commit")]
        self.assertIn({"upsert": {"key": {"path": [{"kind": "Task", "id": "7000000000000001"}]}, "properties": {"a": {"integerValue": "1"}}}},
                      [m for c in commits for m in c["mutations"]])
        # Every request of the Datastore API named the database; the Firestore API's went to it.
        sent = [json.loads(body) for _, path, _, body in StandIn.seen if re.search(r":(lookup|commit|runQuery|allocateIds)$", path)]
        self.assertTrue(all(body["databaseId"] == "ds" for body in sent))
        self.assertIn(f"/v1/projects/{PROJECT}/databases/ds/documents/c/d", [p for _, p, _, _ in StandIn.seen])
        # The database was emptied before (the entity left in a namespace) and after.
        self.assertEqual(StandIn.entities, {})
        self.assertLessEqual(production.firestore, 100)
        self.assertEqual(production.firestore, len(StandIn.seen))

    def test_an_index_of_a_reserved_kind_is_not_asked_for(self):
        # Production asks for one, and refuses to make it: its refusal is known (D132).
        empty = {"status": 200, "contentType": "application/json", "body": json.dumps({"batch": {}})}
        query = {"kind": [{"name": "__x__"}], "order": [{"property": {"name": "b"}}],
                 "filter": {"propertyFilter": {"property": {"name": "a"}, "op": "LESS_THAN", "value": {"integerValue": "1"}}}}
        path = Path(self.dir.name) / "datastore.json"
        path.write_text(json.dumps({"mode": "datastore-mode", "cases": [
            {"name": "a reserved kind", "method": "POST", "path": "/v1/projects/{project}:runQuery",
             "headers": {"Content-Type": "application/json"}, "body": {"query": query}, "outcome": empty}]}))
        production = replay.Production(self.base, PROJECT, "a-token", 100)
        production.datastore = datastore.Database(production, "ds", self.base)
        result = replay.replay(production, str(path))
        self.assertEqual((result["sent"], result["knownCases"], result["known"]), (1, 1, {"D132": 1}))
        self.assertEqual((result["needsIndex"], result["differ"]), ([], []))
        self.assertNotIn("datastoreIndexes", result)

    def test_a_recording_of_a_datastore_recorder_is_sent_there_with_what_every_case_gives(self):
        production = replay.Production(self.base, PROJECT, "a-token", 100)
        production.datastore = datastore.Database(production, "ds", self.base)
        result = replay.replay(production, self.datastore_recording(every_case=True))
        self.assertEqual(result["skipped"], {"another database's": 1, "another project's": 1,
                                             "the official emulator's own API": 1})
        self.assertEqual((result["sent"], result["same"], result["knownCases"], result["differ"]), (7, 5, 1, []))
        # The case of the Firestore API kept its own method.
        self.assertIn(("GET", f"/v1/projects/{PROJECT}/databases/ds/documents/c/d"), [(m, p) for m, p, _, _ in StandIn.seen])

    def test_rest_in_protobuf_is_sent_with_the_database_named_in_its_body(self):
        def field(number, value):
            if isinstance(value, int):
                return datastore.encoded_varint(number << 3) + datastore.encoded_varint(value)
            value = value.encode() if isinstance(value, str) else value
            return datastore.encoded_varint(number << 3 | 2) + datastore.encoded_varint(len(value)) + value

        def answer(status, data):
            return {"status": status, "contentType": "application/x-protobuf", "body": base64.b64encode(data).decode()}

        def case(name, verb, body, outcome, headers=None):
            return {"name": name, "method": "POST", "path": f"/v1/projects/demo-protobuf:{verb}",
                    "headers": {"Content-Type": "application/x-protobuf"} if headers is None else headers,
                    "body": base64.b64encode(body).decode(), "compare": "exact", "outcome": outcome}

        def key(ident):
            return field(2, field(1, "T") + (b"" if ident is None else field(2, ident)))

        no_mode = field(1, 3) + field(2, "transactional commit requires a transaction")
        path = Path(self.dir.name) / "datastore_protobuf.json"
        path.write_text(json.dumps({"generated_by": "tools/oracle/datastore_protobuf.py", "mode": "datastore-mode", "cases": [
            case("reserveIds", "reserveIds", field(1, key(5)), answer(200, b"")),
            case("allocateIds", "allocateIds", field(1, key(None)),
                 answer(200, field(1, field(1, field(2, "demo-protobuf")) + key(5629499534213120)))),
            case("lookup, an ID 0", "lookup", field(3, key(0)),
                 answer(400, field(1, 3) + field(2, "Key path id is invalid. Must not be zero."))),
            case("commit, no mode", "commit", field(6, b""), answer(400, no_mode)),
            case("reserveIds, Content-Type None", "reserveIds", b"{}", answer(200, b""), headers={}),
        ]}))
        production = replay.Production(self.base, PROJECT, "a-token", 100)
        production.datastore = datastore.Database(production, "ds", self.base)
        result = replay.replay(production, str(path))
        # urllib sends a body without a Content-Type as a form's.
        self.assertEqual(result["skipped"], {"without a Content-Type": 1})
        # The ID production allocated was read back as the official emulator's, its project and
        # database left out of the key; the error compared as its `google.rpc.Status`.
        self.assertEqual((result["sent"], result["same"], result["knownCases"]), (4, 3, 0))
        (differ,) = result["differ"]
        self.assertEqual((differ["name"], differ["difference"]), ("commit, no mode", "status 400, production 200"))
        self.assertEqual(json.loads(differ["official"]["body"]), {"error": {
            "code": 3, "status": "INVALID_ARGUMENT", "message": "transactional commit requires a transaction"}})
        self.assertEqual(json.loads(differ["production"]["body"]), {})
        # Each body named the database, after what the recording gave.
        sent = [body for _, _, _, body in StandIn.seen if isinstance(body, bytes)]
        self.assertEqual(len(sent), 4)
        self.assertTrue(all(body.endswith(field(9, "ds")) for body in sent))

    def test_each_case_of_a_seeded_recording_finds_the_seed_and_its_runs_written_out(self):
        def answer(status):
            return {"status": status, "contentType": "application/json", "body": "{}"}

        seed = {"mode": "NON_TRANSACTIONAL", "mutations": [{"upsert": {"key": {"path": [{"kind": "K", "name": "b"}]}}}]}
        path = Path(self.dir.name) / "datastore_commit_checks.json"
        path.write_text(json.dumps({
            "generated_by": "tools/oracle/datastore_commit_checks.py", "seed": seed,
            "every_case": {"method": "POST", "headers": {"Content-Type": "application/json"}, "compare": "status"},
            "cases": [
                {"name": "a long name", "path": "/v1/projects/{project}:lookup", "outcome": answer(200),
                 "body": {"keys": [{"path": [{"kind": "K", "name": "{repeat:s:300}"}]}]}},
                {"name": "a write", "path": "/v1/projects/{project}:commit", "outcome": answer(200), "body": {
                    "mode": "NON_TRANSACTIONAL", "mutations": [{"upsert": {"key": {"path": [{"kind": "K", "name": "a"}]}}}]}},
                {"name": "a sequence", "steps": [
                    {"path": "/v1/projects/{project}:beginTransaction", "body": {}, "outcome": answer(200)},
                    {"path": "/v1/projects/{project}:commit", "outcome": answer(200), "body": {
                        "mode": "TRANSACTIONAL", "transaction": "{tx}",
                        "mutations": [{"upsert": {"key": {"path": [{"kind": "K", "name": "c"}]}}}]}}]},
            ]}))
        production = replay.Production(self.base, PROJECT, "a-token", 100)
        production.datastore = datastore.Database(production, "ds", self.base)
        result = replay.replay(production, str(path))
        self.assertEqual((result["sent"], result["same"], result["differ"], result["skipped"]), (4, 4, [], {}))
        sent = [(p.rsplit(":", 1)[1], json.loads(b)) for _, p, _, b in StandIn.seen if ":" in p and b]
        # The run of 300 characters went written out.
        self.assertIn({"keys": [{"path": [{"kind": "K", "name": "s" * 300}]}], "databaseId": "ds"}, [b for v, b in sent if v == "lookup"])
        # The seed was written before the first case, and again, the database emptied, after the
        # write (not the read), before the sequence and after it; the sequence's commit went in the
        # transaction it began.
        commits = [b for v, b in sent if v == "commit"]
        written = {"upsert": {"key": {"path": [{"kind": "K", "name": "b"}]}}}
        self.assertEqual([n for n, c in enumerate(commits) if c["mutations"] == [written]], [0, 3, 5, 8])
        self.assertEqual(commits[6]["transaction"], "tx1")
        self.assertIn([{"delete": {"partitionId": {"projectId": PROJECT, "databaseId": "ds"}, "path": [{"kind": "K", "name": "a"}]}},
                       {"delete": {"partitionId": {"projectId": PROJECT, "databaseId": "ds"}, "path": [{"kind": "K", "name": "b"}]}}],
                      [c["mutations"] for c in commits])

    def test_a_shard_of_a_datastore_recording_sends_its_part_of_the_cases(self):
        production = replay.Production(self.base, PROJECT, "a-token", 100)
        production.datastore = datastore.Database(production, "ds", self.base)
        production.datastore_shard = (1, 2)
        result = replay.replay(production, self.datastore_recording())
        # The second of each two: "write it", "the first P", "needs an index", "another project's"
        # (not sent either way) and the Firestore API's.
        self.assertEqual(result["skipped"], {"another part's": 5, "another project's": 1})
        self.assertEqual(result["sent"], 4)
        # A shard without the database, or past the last part, is refused.
        os.environ[replay.TOKEN_ENV] = "a-token"
        try:
            for wrong in (["--datastore-shard", "1/2"], ["--datastore-shard", "2/2", "--datastore-database", "ds"]):
                with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()) as said:
                    replay.main(["--project", PROJECT, "--out", self.dir.name, *wrong, "f.json"])
                self.assertIn("--datastore-shard takes i/n", said.getvalue())
        finally:
            del os.environ[replay.TOKEN_ENV]

    def test_a_write_waits_for_a_lock_while_the_reader_is_kept_in_use(self):
        def answer(status, body):
            return {"status": status, "contentType": "application/json", "body": json.dumps(body)}

        def commit(name, transaction=None):
            return {"path": "/v1/projects/{project}:commit", "outcome": answer(200, {}), "body": {
                "mode": "TRANSACTIONAL" if transaction else "NON_TRANSACTIONAL", **({"transaction": transaction} if transaction else {}),
                "mutations": [{"upsert": {"key": {"path": [{"kind": "K", "name": name}]}}}]}}

        def case(name, write, waited):
            began = {"path": "/v1/projects/{project}:beginTransaction", "body": {}, "outcome": answer(200, {"transaction": "<id>"})}
            read = {"path": "/v1/projects/{project}:lookup", "outcome": answer(200, {}),
                    "body": {"keys": [{"path": [{"kind": "K", "name": "a"}]}], "readOptions": {"transaction": "{reader}"}}}
            return {"name": name, "steps": [commit("a"), began, read, *([began] if "{writer}" in json.dumps(write) else []), write],
                    "waited": waited}

        # Not named as the recording, whose waits production answers otherwise (D130): its recorder
        # says what it is.
        path = Path(self.dir.name) / "locks.json"
        path.write_text(json.dumps({
            "generated_by": "tools/oracle/datastore_locks.py", "mode": "datastore-mode", "keep_alive_seconds": 0.4,
            "every_case": {"method": "POST", "headers": {"Content-Type": "application/json"}, "compare": "status"},
            "cases": [case("waits in a transaction", commit("slow", "{writer}"), 1), case("waits outside one", commit("b"), 60)]}))
        production = replay.Production(self.base, PROJECT, "a-token", 100)
        production.datastore = datastore.Database(production, "ds", self.base)
        result = replay.replay(production, str(path))
        # Each step, and the first write's wait, within 5 s of the official emulator's; the
        # second wrote at once, where the official emulator waited 60 s.
        self.assertEqual((result["sent"], result["same"]), (9, 10))
        (differ,) = result["differ"]
        self.assertEqual((differ["name"], differ["difference"]), ("waits outside one, the wait", "the write waited 60 s, production 0 s"))
        sent = [(path.rsplit(":", 1)[1], json.loads(body)) for _, path, _, body in StandIn.seen if ":" in path]
        # The writer was the second transaction begun; while it waited, the reader, the first,
        # looked up the key that keeps it in use.
        self.assertIn(("commit", {"mode": "TRANSACTIONAL", "transaction": "tx2", "databaseId": "ds", "mutations": [
            {"upsert": {"key": {"path": [{"kind": "K", "name": "slow"}]}}}]}), sent)
        kept = [body for verb, body in sent if verb == "lookup" and body["keys"][0]["path"][0]["name"] == "z"]
        self.assertGreaterEqual(len(kept), 2)
        self.assertTrue(all(body["readOptions"] == {"transaction": "tx1"} for body in kept))
        # Every transaction was rolled back after its case.
        self.assertEqual(sorted(body["transaction"] for verb, body in sent if verb == "rollback"), ["tx1", "tx2", "tx3"])

    def test_the_steps_of_a_sequence_are_sent_with_production_times_and_its_times_labelled(self):
        def answer(status, body):
            return {"status": status, "contentType": "application/json", "body": json.dumps(body, indent=2)}

        key = {"path": [{"kind": "A", "name": "a"}]}
        found = {"entity": {"key": {"partitionId": {"projectId": "{project}"}, **key}}}
        lookup = "/v1/projects/{project}:lookup"
        cases = [
            {"name": "written, then read when it was", "steps": [
                {"path": "/v1/projects/{project}:commit",
                 "body": {"mode": "NON_TRANSACTIONAL", "mutations": [{"upsert": {"key": key}}]},
                 "outcome": answer(200, {"mutationResults": [{"version": "<t1>", "updateTime": "<t1>", "createTime": "<t1>"}],
                                         "commitTime": "<t1>"})},
                {"path": lookup, "body": {"keys": [key], "readOptions": {"readTime": "{time:0:commitTime}"}},
                 "outcome": answer(200, {"found": [{**found, "version": "<t1>"}], "readTime": "<t2>"})},
                # The entity's version is the write's, <t1>, in production.
                {"path": lookup, "body": {"keys": [key]},
                 "outcome": answer(200, {"found": [{**found, "version": "<t2>"}], "readTime": "<t2>"})}]},
            {"name": "of another database", "steps": [
                {"path": lookup, "body": {"databaseId": "other", "keys": [key]}, "outcome": answer(200, {})}]},
            {"name": "given up", "steps": [
                {"path": lookup, "body": {"keys": [key]}, "gives_up_after": 2, "outcome": {"status": None}}]},
        ]
        path = Path(self.dir.name) / "datastore_sequences.json"
        path.write_text(json.dumps({"generated_by": "tools/oracle/datastore_sequences.py", "mode": "datastore-mode",
                                    "every_case": {"method": "POST", "headers": {"Content-Type": "application/json"}},
                                    "cases": cases}))
        production = replay.Production(self.base, PROJECT, "a-token", 100)
        production.datastore = datastore.Database(production, "ds", self.base)
        result = replay.replay(production, str(path))
        self.assertEqual(result["skipped"], {"another database's": 1, "a client that gives up waiting": 1})
        # The commit production answered without `commitTime` is known (D120).
        self.assertEqual((result["sent"], result["same"], result["knownCases"], result["known"]), (3, 1, 1, {"D120": 1}))
        self.assertEqual([d["name"] for d in result["differ"]], ["written, then read when it was, step 2"])
        # The commit's time, which production did not answer, was its mutation's.
        reads = [json.loads(body) for _, p, _, body in StandIn.seen if p.endswith(":lookup")]
        self.assertEqual(reads[0]["readOptions"], {"readTime": "2026-01-01T00:00:01.000000Z"})
        self.assertEqual(StandIn.entities, {})

    def test_a_sequence_s_times_are_compared_label_for_time(self):
        times, known = {}, set()

        def compared(body, official, production):
            return [answer["body"] for answer in datastore.compared(
                {"body": body}, {"status": 200, "media": "application/json", "body": official},
                {"status": 200, "media": "application/json", "body": production}, times, known)]

        # Production reads at the time of the write before (D120).
        official = {"found": [{"version": "<t1>"}], "readTime": "<t2>"}
        self.assertEqual(compared({"keys": []}, official, {"found": [{"version": WRITTEN}], "readTime": WRITTEN}),
                         [official, official])
        self.assertEqual((times, known), ({"<t1>": int(WRITTEN)}, {"D120"}))
        # A label stands for one time all along a case, and a time for one label.
        self.assertEqual(datastore.timed({"v": "<t1>", "w": "<t3>"}, {"v": "6", "w": WRITTEN}, times, set()),
                         {"v": "6", "w": "<t1>"})
        # A transaction's deletion of a key not there answers the commit's version (D120).
        later = str(int(WRITTEN) + 1000)
        official = {"mutationResults": [{"version": "<t4>"}], "commitVersion": "<t5>"}
        self.assertEqual(compared({"mutations": [{"delete": {"path": [{"kind": "A", "name": "x"}]}}]}, official,
                                  {"mutationResults": [{"version": later}], "commitVersion": later})[1], official)
        self.assertEqual(times["<t5>"], int(later))
        # A transaction that only deletes may commit at a time already seen, the time it read at
        # (D120); not a commit outside a transaction.
        known.clear()
        deletion = {"mutations": [{"delete": {"path": [{"kind": "A", "name": "y"}]}}]}
        official = {"mutationResults": [{"version": "<t7>"}], "commitVersion": "<t8>", "commitTime": "<t8>"}
        again = {"mutationResults": [{"version": later}], "commitVersion": later, "commitTime": datastore.stamp(int(later))}
        self.assertEqual(compared({"mode": "TRANSACTIONAL", **deletion}, official, again)[1], official)
        self.assertEqual(known, {"D120"})
        self.assertNotIn("<t8>", times)
        self.assertEqual(compared({"mode": "NON_TRANSACTIONAL", **deletion}, official, again)[1],
                         {**official, "commitVersion": "<t5>", "commitTime": "<t5>"})
        # A query's snapshot version is its read time (D121); `__kind__` lists only the kinds
        # stored, and its results carry cursors (D122).
        known.clear()
        kind = {"entity": {"key": {"path": [{"kind": "__kind__", "name": "A"}]}}}
        official = {"batch": {"entityResults": [kind, {"entity": {"key": {"path": [{"kind": "__kind__", "name": "B"}]}}}],
                              "snapshotVersion": "<seconds>", "readTime": "<t6>"}}
        self.assertEqual(compared({"query": {"kind": [{"name": "__kind__"}]}}, official, {"batch": {
            "entityResults": [{**kind, "cursor": "<cursor>"}], "snapshotVersion": "1767225603000000",
            "readTime": "2026-01-01T00:00:03Z"}}), [{"batch": {**official["batch"], "entityResults": [kind]}}] * 2)
        self.assertEqual(known, {"D121", "D122"})
        self.assertEqual(datastore.relabelled({"a": [WRITTEN, "2026-01-01T00:00:00Z"]}, times),
                         {"a": ["<t1>", "2026-01-01T00:00:00Z"]})
        # Results in the order of the IDs production allocated are the emulator's in its order.
        x, y = ({"entity": {"key": {"path": [{"kind": "A", "id": i}]}}} for i in ("5", "6"))
        self.assertEqual(datastore.compared({"body": {}}, {"status": 200, "body": {"batch": {"entityResults": [x, y]}}},
                                            {"status": 200, "body": {"batch": {"entityResults": [y, x]}}}, times, set(),
                                            {"5": "8", "6": "7"})[1]["body"], {"batch": {"entityResults": [x, y]}})
        self.assertEqual(datastore.compared({"body": {}}, {"status": 200, "body": {"batch": {"entityResults": [x, y]}}},
                                            {"status": 200, "body": {"batch": {"entityResults": [y, x]}}}, times, set(),
                                            {})[1]["body"], {"batch": {"entityResults": [y, x]}})
        # Under a limit, which of them comes first is the order of the IDs too; not of a named key.
        limited = {"body": {"query": {"kind": [{"name": "A"}], "limit": 1}}}
        self.assertEqual(datastore.compared(limited, {"status": 200, "body": {"batch": {"entityResults": [x]}}},
                                            {"status": 200, "body": {"batch": {"entityResults": [y]}}}, times, set(),
                                            {"5": "8", "6": "7"})[1]["body"], {"batch": {"entityResults": [x]}})
        named = {"entity": {"key": {"path": [{"kind": "A", "name": "a"}]}}}
        self.assertEqual(datastore.compared(limited, {"status": 200, "body": {"batch": {"entityResults": [x]}}},
                                            {"status": 200, "body": {"batch": {"entityResults": [named]}}}, times, set(),
                                            {"5": "8", "6": "7"})[1]["body"], {"batch": {"entityResults": [named]}})
        self.assertEqual(datastore.compared({"body": {"query": {"kind": [{"name": "A"}]}}},
                                            {"status": 200, "body": {"batch": {"entityResults": [x]}}},
                                            {"status": 200, "body": {"batch": {"entityResults": [y]}}}, times, set(),
                                            {"5": "8", "6": "7"})[1]["body"], {"batch": {"entityResults": [y]}})

    def test_the_index_production_recommends_is_read(self):
        message = ("no matching index found. recommended index is:\n- kind: C\n  ancestor: yes\n  properties:\n"
                   "  - name: n\n  - name: __key__\n    direction: desc\n")
        self.assertEqual(datastore.recommended(message), [{"kind": "C", "ancestor": True, "properties": [
            {"name": "n", "direction": "asc"}, {"name": "__key__", "direction": "desc"}]}])
        self.assertEqual(datastore.recommended("no matching index found."), [])
        # For inequalities on several properties, production suggests one; or it needs several.
        message = ("One possible index to serve the query is:\n- kind: P\n  properties:\n  - name: a\n  - name: b\n"
                   "The query contains range and inequality filters on multiple fields, please refer to the documentation")
        self.assertTrue(datastore.NEEDS_INDEX.search(message))
        self.assertEqual(datastore.recommended(message), [{"kind": "P", "ancestor": False, "properties": [
            {"name": "a", "direction": "asc"}, {"name": "b", "direction": "asc"}]}])
        message = ("The query requires multiple indexes. The recommended indexes are:\n- kind: P\n  properties:\n"
                   "  - name: a\n- kind: Q\n  properties:\n  - name: b\n    direction: desc\n")
        self.assertEqual([(i["kind"], i["properties"]) for i in datastore.recommended(message)], [
            ("P", [{"name": "a", "direction": "asc"}]), ("Q", [{"name": "b", "direction": "desc"}])])

    def test_what_the_exceptions_record_of_datastore_mode_is_set_aside(self):
        def answer(body, status=200):
            return {"status": status, "media": "application/json", "body": body}

        def set_aside(official, production):
            known = set()
            theirs, ours = datastore.set_aside(official, production, known)
            return replay.same_json(theirs, ours), sorted(known)

        key = {"partitionId": {"projectId": "p"}, "path": [{"kind": "K", "name": "a"}]}
        other = {"partitionId": {"projectId": "p"}, "path": [{"kind": "K", "name": "b"}]}
        # A commit without a transaction, and a lookup (D120).
        self.assertEqual(set_aside(answer({"mutationResults": [{"version": "<version>"}], "commitTime": "<time>"}),
                                   answer({"mutationResults": [{"version": "1"}], "indexUpdates": 2})), (True, ["D120"]))
        self.assertEqual(set_aside(answer({"missing": [{"entity": {"key": key}}, {"entity": {"key": other}}], "readTime": "<time>"}),
                                   answer({"missing": [{"entity": {"key": other}, "version": "1"},
                                                       {"entity": {"key": key}, "version": "1"}], "readTime": "t"})),
                         (True, ["D120"]))
        # A batch: an entity once, though two values of its array match; at most 300 (D121).
        many = [{"entity": {"key": {"path": [{"kind": "K", "id": str(n)}]}}} for n in range(301)]
        self.assertEqual(set_aside(
            answer({"batch": {"entityResults": [{"entity": {"key": key}}, {"entity": {"key": key}}, {"entity": {"key": other}}],
                              "moreResults": "NO_MORE_RESULTS"}}),
            answer({"batch": {"entityResults": [{"entity": {"key": key}}, {"entity": {"key": other}}],
                              "endCursor": "c", "moreResults": "NO_MORE_RESULTS"}})), (True, ["D121"]))
        self.assertEqual(set_aside(answer({"batch": {"entityResults": many, "moreResults": "NO_MORE_RESULTS"}}),
                                   answer({"batch": {"entityResults": many[:300], "endCursor": "c", "moreResults": "NOT_FINISHED"}})),
                         (True, ["D121"]))
        excluded = [{"integerValue": "1", "excludeFromIndexes": True}, {"integerValue": "7"}]
        self.assertEqual(set_aside(answer({"found": [{"entity": {"properties": {"v": {"arrayValue": {"values": excluded}}}}}]}),
                                   answer({"found": [{"entity": {"properties": {"v": {"arrayValue": {"values": excluded[::-1]}}}}}]})),
                         (True, ["D121"]))
        # Errors: of an unknown transaction (D124), and those of the Firestore API (D126).
        self.assertEqual(set_aside(answer({"error": {"code": 500, "status": "UNKNOWN"}}, 500),
                                   answer({"error": {"code": 400, "status": "INVALID_ARGUMENT", "message": "Invalid transaction."}}, 400)),
                         (True, ["D124"]))
        ended = "The referenced transaction has expired or is no longer valid."
        self.assertEqual(set_aside(answer({"error": {"code": 409, "status": "ABORTED", "message": ended}}, 409),
                                   answer({"error": {"code": 400, "status": "INVALID_ARGUMENT",
                                                     "message": "Cannot insert then insert an entity in the same request."}}, 400)),
                         (True, ["D124"]))
        self.assertEqual(set_aside(answer("Not Found\n", 404), answer({"error": {
            "code": 400, "status": "FAILED_PRECONDITION", "message": "The Cloud Firestore API is not available for Firestore "
            "in Datastore Mode database projects/p/databases/(default)."}}, 400)), (True, ["D126"]))

        def refused(message):
            return answer({"error": {"code": 400, "status": "INVALID_ARGUMENT", "message": message}}, 400)

        # A key by ID in a `__kind__` query (D122); a point's longitude, whatever the emulator
        # answers (D125); a lone resolution strategy, named first (D131); an entity's limits (D133).
        self.assertEqual(set_aside(answer({"batch": {"entityResultType": "FULL"}}), refused(
            "Key filter on __kind__ is invalid (must be a named key for __kind__) - received: x")), (True, ["D122"]))
        self.assertEqual(set_aside(answer({"batch": {"aggregationResults": []}}), refused("Geo point longitude is not a number.")),
                         (True, ["D125"]))
        self.assertEqual(set_aside(refused("Cannot insert an entity with a base version greater than zero: app: x"),
                                   refused("cannot set a conflict resolution strategy if no detection strategy was set")),
                         (True, ["D131"]))
        self.assertEqual(set_aside(refused("maximum entity size is 1048576 bytes"), refused("entity is too big")), (True, ["D133"]))
        self.assertEqual(set_aside(refused("Too many indexed properties"), answer({"mutationResults": [{"version": "1"}]})),
                         (True, ["D133"]))
        # Production's own checks since 2026-12-05: named before the emulator's faults (D131), and
        # refusing what the emulator fails on or serves (D125).
        self.assertEqual(set_aside(refused("Missing filter operator."), refused("a filter must have exactly one of its fields set")),
                         (True, ["D131"]))
        self.assertEqual(set_aside(refused("Legacy user value property email has unexpected meaning 1."),
                                   refused('The user entity property "email" has a meaning.')), (True, ["D131"]))
        self.assertEqual(set_aside(answer({"error": {"code": 500, "status": "UNKNOWN"}}, 500), refused("Limit must be non-negative.")),
                         (True, ["D125"]))
        self.assertEqual(set_aside(answer({"batch": {"entityResultType": "FULL"}}),
                                   refused("All disjunctions must have a common and unique ancestor constraint.")), (True, ["D125"]))
        # More of them, seen in aggregations: an empty composite filter named before the rest, and a
        # legacy value's or a list's properties and meanings in production's words (D131); an
        # integer of meaning 7, which the emulator serves (D125); and an update at base version
        # zero named before an insert above zero that comes first (D131).
        self.assertEqual(set_aside(refused("multiple kinds not supported"),
                                   refused("A composite filter must have at least one sub-filter.")), (True, ["D131"]))
        self.assertEqual(set_aside(refused("Legacy user value property user_id is not a string."),
                                   refused('The user entity property "user_id" is the wrong type.')), (True, ["D131"]))
        self.assertEqual(set_aside(refused("Regex value contains unexpected property x."),
                                   refused('The regex entity property "x" is not allowed.')), (True, ["D131"]))
        self.assertEqual(set_aside(refused('Meaning "14" is not valid for type "ARRAY".'),
                                   refused("A Value containing a list_value cannot specify a meaning.")), (True, ["D131"]))
        self.assertEqual(set_aside(answer({"batch": {"aggregationResults": []}}), refused(
            "A timestamp in range [0001-01-01T00:00:00Z, 9999-12-31T23:59:59.999999Z] must be stored as a timestamp value.")),
                         (True, ["D125"]))
        self.assertEqual(set_aside(refused("Cannot insert an entity with a base version greater than zero: app: x"),
                                   refused("Cannot update an entity with a base version set to zero: app: x")), (True, ["D131"]))
        self.assertEqual(set_aside(refused("Missing filter operator."), refused("Missing operator.")), (False, []))
        # No count of filters in production, and `-0.0` and `0.0` two values of an `in` (D107); an
        # index of `__kind__` asked for (D122).
        self.assertEqual(set_aside(refused("The query may not have more than 100 filters + sort orders + ancestor total. …"),
                                   answer({"batch": {"entityResultType": "FULL"}})), (True, ["D107"]))
        self.assertEqual(set_aside(answer({"batch": {"entityResultType": "FULL"}}), refused(
            "Too many disjunctions after normalization. Result had 33 disjunctions which is more than the maximum of 30")),
                         (True, ["D107"]))
        self.assertEqual(set_aside(refused("Only ascending order on __key__ supported"), answer({"error": {
            "code": 400, "status": "FAILED_PRECONDITION",
            "message": "no matching index found. recommended index is:\n- kind: __kind__\n  properties:\n  - name: e0\n"}}, 400)),
                         (True, ["D122"]))
        self.assertEqual(set_aside(refused("ancestor queries on __kind__ not allowed"),
                                   answer({"batch": {"entityResultType": "FULL"}})), (True, ["D122"]))
        self.assertEqual(set_aside(refused("Projections are not supported for the kind: __kind__"), answer({"error": {
            "code": 400, "status": "FAILED_PRECONDITION",
            "message": "no matching index found. recommended index is:\n- kind: __kind__\n  properties:\n  - name: e0\n"}}, 400)),
                         (True, ["D122"]))
        # Production's statistics, which a query of no kind finds, and `__kind__` lists (D121).
        statistics = [{"entity": {"key": {"path": [{"kind": "__Stat_Total__", "name": "total_entity_usage"}]}}},
                      {"entity": {"key": {"path": [{"kind": "__kind__", "name": "__Stat_Kind__"}]}}},
                      {"entity": {"key": {"path": [{"kind": "__kind__", "name": "__Stat_Kind__"},
                                                   {"kind": "__property__", "name": "count"}]}}}]
        self.assertEqual(set_aside(answer({"batch": {"entityResults": [{"entity": {"key": key}}]}}),
                                   answer({"batch": {"entityResults": [{"entity": {"key": key}}] + statistics}})), (True, ["D121"]))
        self.assertEqual(set_aside(answer({"batch": {"entityResultType": "KEY_ONLY"}}),
                                   answer({"batch": {"entityResultType": "KEY_ONLY", "entityResults": statistics}})),
                         (True, ["D121"]))
        self.assertEqual(set_aside(answer({"batch": {"entityResults": statistics[:1]}}), answer({"batch": {"entityResults": []}})),
                         (False, []))
        # The default namespace `__namespace__` lists for them alone, given that it holds them.
        default = {"batch": {"entityResults": [{"entity": {"key": {"path": [{"kind": "__namespace__", "id": "1"}]}}}]}}
        known = set()
        self.assertEqual(datastore.without_statistics(answer({"batch": {}}), answer(default), known, {"": 3})["body"],
                         {"batch": {}})
        self.assertEqual((known, datastore.without_statistics(answer({"batch": {}}), answer(default), set(), {"ns": 3})),
                         ({"D121"}, answer(default)))
        # What the exceptions do not record stays: another entity, another error, the same answer.
        self.assertEqual(set_aside(answer({"found": [{"entity": {"key": key}}]}), answer({"found": [{"entity": {"key": other}}]})),
                         (False, []))
        self.assertEqual(set_aside(answer({"error": {"code": 500, "status": "UNKNOWN"}}, 500),
                                   answer({"error": {"code": 400, "status": "INVALID_ARGUMENT", "message": "x"}}, 400)), (False, []))
        self.assertEqual(set_aside(answer({"commitTime": "<time>"}), answer({"commitTime": "t"})), (True, []))

    def test_an_aggregation_of_no_kind_counts_production_statistics(self):
        def counted(request, theirs, ours, statistics):
            known = set()
            answer = datastore.counted(request, {"body": theirs}, {"body": ours}, statistics, known)
            return answer["body"], sorted(known)

        def counts(**values):
            return {"batch": {"aggregationResults": [{"aggregateProperties": {
                alias: {"integerValue": str(n)} for alias, n in values.items()}}]}}

        of_no_kind = {"aggregationQuery": {"aggregations": [{"count": {}}, {"count": {"upTo": "3"}, "alias": "u"}]}}
        # The namespace's three entities of statistics in a count, and up to the count's limit.
        self.assertEqual(counted(of_no_kind, counts(property_1=401, u=1), counts(property_1=404, u=3), {"": 3}),
                         (counts(property_1=401, u=1), ["D121"]))
        # A GQL aggregation, the query read from production's answer, in a namespace of its own.
        gql = {"gqlQuery": {"queryString": "SELECT COUNT(*)"}, "partitionId": {"namespaceId": "ns"}}
        production = {**counts(property_1=2), "query": {"nestedQuery": {}, "aggregations": [{"count": {}}]}}
        self.assertEqual(counted(gql, counts(property_1=0), production, {"ns": 2}),
                         ({**counts(property_1=0), "query": production["query"]}, ["D121"]))
        # Not of a kind's, nor of a namespace without statistics, nor by another number.
        of_a_kind = {"aggregationQuery": {"nestedQuery": {"kind": [{"name": "K"}]}, "aggregations": [{"count": {}}]}}
        self.assertEqual(counted(of_a_kind, counts(property_1=1), counts(property_1=4), {"": 3}), (counts(property_1=4), []))
        self.assertEqual(counted(of_no_kind, counts(property_1=1), counts(property_1=4), {"ns": 3}), (counts(property_1=4), []))
        self.assertEqual(counted(of_no_kind, counts(property_1=1), counts(property_1=3), {"": 3}), (counts(property_1=3), []))

    def test_a_case_that_sends_what_production_did_not_hand_out_is_not_sent(self):
        empty = {"status": 200, "contentType": "application/json", "body": json.dumps({"batch": {}})}
        path = Path(self.dir.name) / "datastore.json"
        path.write_text(json.dumps({"mode": "datastore-mode", "cases": [
            {"name": "a cursor of another database's", "method": "POST", "path": "/v1/projects/{project}:runQuery",
             "body": {"databaseId": "other", "query": {"kind": [{"name": "K"}]}}, "defines": {"c": "batch.endCursor"},
             "outcome": empty},
            {"name": "from that cursor", "method": "POST", "path": "/v1/projects/{project}:runQuery",
             "body": {"query": {"kind": [{"name": "K"}], "startCursor": "<c>"}}, "outcome": empty}]}))
        production = replay.Production(self.base, PROJECT, "a-token", 100)
        production.datastore = datastore.Database(production, "ds", self.base)
        result = replay.replay(production, str(path))
        self.assertEqual((result["sent"], result["skipped"]),
                         (0, {"another database's": 1, "what production did not hand out": 1}))

    def test_the_database_is_taken_out_of_production_messages(self):
        answer = {"error": {"message": 'no entity to update: app: "p"\npath <\n  Element {\n    type: "T"\n  }\n>\n'
                                       'database_id: "ds"\n'},
                  "keys": [{"partitionId": {"projectId": "p", "databaseId": "ds"}}],
                  "other": "mismatched databases within request: <unknown!>~p#ds vs. <unknown!>~elsewhere"}
        self.assertEqual(datastore.without_database(answer, "p", "ds"), {
            "error": {"message": 'no entity to update: app: "p"\npath <\n  Element {\n    type: "T"\n  }\n>\n'},
            "keys": [{"partitionId": {"projectId": "p"}}],
            "other": "mismatched databases within request: <unknown!>~p vs. <unknown!>~elsewhere"})

    def test_without_a_datastore_mode_database_a_recording_in_that_mode_is_not_sent(self):
        result = replay.replay(replay.Production(self.base, PROJECT, "a-token", 100), self.datastore_recording())
        self.assertEqual((result["sent"], result["skipped"]), (0, {"no Datastore-mode database (--datastore-database)": 10}))
        self.assertEqual(StandIn.seen, [])

if __name__ == "__main__":
    unittest.main()
