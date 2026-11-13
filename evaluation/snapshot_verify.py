"""Read-only comparison of an isolated bundle with its current capture manifest.

Agreement does not authenticate the manifest, certify freshness or restore safety,
or reconstruct acknowledgment of an earlier capture call. No SQLite is opened.
"""
import argparse
from collections.abc import Mapping
from datetime import datetime
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys


CAPTURE_LIMITS = {"manifest_bytes": 4194304, "db_bytes": 268435456,
                  "original_bytes": 1073741824, "entries": 10000}
DEFAULT_LIMITS = dict(CAPTURE_LIMITS, json_depth=16, json_nodes=120000)
LIMITATIONS = {"manifest_authenticity": "unverified", "source_authenticity": "unverified",
               "latest_deletion_facts": "unverified", "common_historical_epoch": "unverified",
               "restore_safety": "unverified", "sqlite_integrity": "not_checked",
               "capture_acknowledgment": "not_reconstructed", "quiescence": "not_verified"}
_HEX32 = re.compile(r"[0-9a-f]{32}\Z")
_HEX64 = re.compile(r"[0-9a-f]{64}\Z")
_TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z\Z", re.ASCII)
_FIXED = {"knowledge": "knowledge.sqlite3", "jobs": "jobs.sqlite3", "trace": "query-traces.sqlite3"}
_MISMATCH = {"EXPECTED_CAPTURE_ID_MISMATCH", "BUNDLE_LAYOUT_MISMATCH", "FILE_SET_MISMATCH",
             "FILE_SIZE_MISMATCH", "FILE_HASH_MISMATCH"}
_UINT64 = 2 ** 64 - 1


class _Fault(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _checkpoint(name):
    """Internal test seam; no external callback/configuration mechanism."""


def _signature(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_size,
            info.st_mtime_ns, info.st_ctime_ns)


def _reference(name):
    return hashlib.sha256(os.fsencode(name)).hexdigest()


def _is_hex(value, pattern):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _integer(value, minimum=0, maximum=_UINT64):
    return type(value) is int and minimum <= value <= maximum


def _keys(value, keys):
    return type(value) is dict and set(value) == set(keys)


def _timestamp(value):
    if not isinstance(value, str) or _TIME.fullmatch(value) is None:
        return False
    try:
        datetime.fromisoformat(value[:-1] + "+00:00")
        return True
    except ValueError:
        return False


def _base_result():
    return {"schema_version": "rag-snapshot-verify/1", "status": "unavailable", "code": "VERIFICATION_FAILED",
            "capture_id": None, "expected_capture_id_matched": None, "manifest_sha256": None,
            "checked_files": 0, "checked_bytes": 0, "limitations": dict(LIMITATIONS)}


class _Directory:
    def __init__(self, owner, path):
        self.owner, self.path = owner, path
        self.fd, self.chain = owner.pin(path)
        self.signature = _signature(os.fstat(self.fd))
        if self.signature[:2] in owner.directory_ids:
            raise _Fault("BUNDLE_PATH_UNSUPPORTED")
        owner.directory_ids.add(self.signature[:2])
        self.names = self.entries()
        owner.directories.append(self)

    def entries(self):
        names = []
        with os.scandir(self.fd) as iterator:
            for entry in iterator:
                if len(names) >= self.owner.effective["entries"]:
                    raise _Fault("VERIFICATION_LIMIT_EXCEEDED")
                names.append(entry.name)
        return tuple(sorted(names, key=os.fsencode))

    def recheck(self):
        other = None
        try:
            other, chain = self.owner.pin(self.path)
            if (chain != self.chain or _signature(os.fstat(other)) != self.signature or
                    _signature(os.fstat(self.fd)) != self.signature or self.entries() != self.names):
                raise _Fault("BUNDLE_CHANGED_DURING_VERIFY")
        except OSError:
            raise _Fault("BUNDLE_CHANGED_DURING_VERIFY") from None
        finally:
            if other is not None:
                self.owner.close(other)


class _Verifier:
    def __init__(self):
        self.report = _base_result()
        self.descriptors, self.directory_ids, self.file_ids = set(), set(), set()
        self.directories, self.files = [], []
        self.bounds = dict(DEFAULT_LIMITS)
        self.effective = dict(CAPTURE_LIMITS)
        self.manifest_file = None

    def opened(self, name, flags, *, dir_fd=None):
        fd = os.open(name, flags, dir_fd=dir_fd)
        self.descriptors.add(fd)
        return fd

    def close(self, fd):
        # A failed close can already have released the number; never retry it.
        self.descriptors.remove(fd)
        os.close(fd)

    def pin(self, path):
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        fd = self.opened(path.anchor, flags)
        chain = [_signature(os.fstat(fd))[:2]]
        try:
            for part in path.parts[1:]:
                child = self.opened(part, flags, dir_fd=fd)
                self.close(fd)
                fd = child
                chain.append(_signature(os.fstat(fd))[:2])
            return fd, tuple(chain)
        except BaseException:
            if fd in self.descriptors:
                self.close(fd)
            raise

    def directory(self, path, *, root=False):
        try:
            return _Directory(self, path)
        except FileNotFoundError:
            raise _Fault("BUNDLE_MISSING" if root else "BUNDLE_CHANGED_DURING_VERIFY") from None
        except OSError as error:
            raise _Fault("BUNDLE_PATH_UNSUPPORTED" if error.errno in (errno.ELOOP, errno.ENOTDIR)
                         else "BUNDLE_READ_FAILED") from None

    def file(self, directory, name):
        try:
            info = os.stat(name, dir_fd=directory.fd, follow_symlinks=False)
        except FileNotFoundError:
            raise _Fault("BUNDLE_CHANGED_DURING_VERIFY") from None
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or (info.st_dev, info.st_ino) in self.file_ids:
            raise _Fault("BUNDLE_PATH_UNSUPPORTED")
        item = {"directory": directory, "name": name, "signature": _signature(info), "bytes": info.st_size}
        self.file_ids.add((info.st_dev, info.st_ino))
        self.files.append(item)
        return item

    def check_file(self, item):
        try:
            info = os.stat(item["name"], dir_fd=item["directory"].fd, follow_symlinks=False)
        except OSError:
            raise _Fault("BUNDLE_CHANGED_DURING_VERIFY") from None
        if _signature(info) != item["signature"]:
            raise _Fault("BUNDLE_CHANGED_DURING_VERIFY")

    def read(self, item, *, collect=False):
        self.check_file(item)
        fd = None
        try:
            fd = self.opened(item["name"], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                             dir_fd=item["directory"].fd)
            if _signature(os.fstat(fd)) != item["signature"]:
                raise _Fault("BUNDLE_CHANGED_DURING_VERIFY")
            digest, remaining, parts = hashlib.sha256(), item["bytes"], []
            while remaining:
                data = os.read(fd, min(remaining, 1024 * 1024))
                if not data:
                    raise _Fault("BUNDLE_READ_FAILED")
                digest.update(data)
                if collect:
                    parts.append(data)
                remaining -= len(data)
            if os.read(fd, 1) or _signature(os.fstat(fd)) != item["signature"]:
                raise _Fault("BUNDLE_CHANGED_DURING_VERIFY")
            self.check_file(item)
            return digest.hexdigest(), b"".join(parts) if collect else None
        except OSError:
            self.check_file(item)
            raise _Fault("BUNDLE_READ_FAILED") from None
        finally:
            if fd is not None:
                self.close(fd)

    def decode(self, raw):
        try:
            value = raw.decode("utf-8")
        except UnicodeError:
            raise _Fault("MANIFEST_INVALID") from None
        depth = structural = 0
        quoted = escaped = False
        for character in value:
            if quoted:
                if escaped:
                    escaped = False
                elif character == "\\":
                    escaped = True
                elif character == '"':
                    quoted = False
            elif character == '"':
                quoted = True
            elif character in "[]{}:,":
                structural += 1
                if character in "[{":
                    depth += 1
                elif character in "]}":
                    depth -= 1
                if depth > self.bounds["json_depth"] or structural > self.bounds["json_nodes"]:
                    raise _Fault("VERIFICATION_LIMIT_EXCEEDED")

        def pairs(items):
            result = {}
            for key, item in items:
                if key in result:
                    raise _Fault("MANIFEST_INVALID")
                result[key] = item
            return result

        def integer(token):
            if len(token.lstrip("-")) > 20:
                raise _Fault("MANIFEST_INVALID")
            return int(token)

        def invalid(_):
            raise _Fault("MANIFEST_INVALID")

        try:
            decoded = json.loads(value, object_pairs_hook=pairs, parse_int=integer,
                                 parse_float=invalid, parse_constant=invalid)
        except (ValueError, TypeError, RecursionError):
            raise _Fault("MANIFEST_INVALID") from None
        pending, nodes = [decoded], 0
        while pending:
            item = pending.pop()
            nodes += 1
            if nodes > self.bounds["json_nodes"]:
                raise _Fault("VERIFICATION_LIMIT_EXCEEDED")
            if type(item) is dict:
                pending.extend(item.keys())
                pending.extend(item.values())
            elif type(item) is list:
                pending.extend(item)
        return decoded

    def schema(self, value, size):
        bad = lambda: _Fault("MANIFEST_INVALID")
        if type(value) is not dict:
            raise bad()
        if not isinstance(value.get("schema_version"), str):
            raise bad()
        if value["schema_version"] != "rag-snapshot-capture-manifest/1":
            raise _Fault("MANIFEST_SCHEMA_UNSUPPORTED")
        if value.get("status") == "incomplete":
            if not _keys(value, ("schema_version", "capture_id", "status")) or not _is_hex(value["capture_id"], _HEX32):
                raise bad()
            raise _Fault("MANIFEST_INCOMPLETE")
        keys = ("schema_version", "capture_id", "status", "started_at", "source_verified_at", "method", "limits",
                "assumptions", "limitations", "sources", "files", "copied_files", "copied_bytes")
        if not _keys(value, keys):
            raise bad()
        if not isinstance(value["method"], str):
            raise bad()
        if value["method"] != "stopped-standalone-byte-copy/1":
            raise _Fault("MANIFEST_SCHEMA_UNSUPPORTED")
        if (value["status"] != "complete" or not _is_hex(value["capture_id"], _HEX32) or
                not all(_timestamp(value[key]) for key in ("started_at", "source_verified_at"))):
            raise bad()
        declared = value["limits"]
        if not _keys(declared, CAPTURE_LIMITS) or any(
                not _integer(declared[key], 1, ceiling) for key, ceiling in CAPTURE_LIMITS.items()):
            raise bad()
        if size > declared["manifest_bytes"] or declared["entries"] < 3:
            raise bad()
        assumptions = ("all_sqlite_connections_closed", "stable_namespaces_declared", "cooperating_lock_only")
        if not _keys(value["assumptions"], assumptions) or any(value["assumptions"][key] is not True for key in assumptions):
            raise bad()
        limitations = {key: "unverified" for key in ("latest_deletion_facts", "common_historical_epoch",
                      "source_authenticity", "standalone_image_provenance", "restore_safety")}
        limitations["power_loss_durability"] = "not_tested"
        if value["limitations"] != limitations:
            raise bad()
        if not _keys(value["sources"], ("documents", "traces")):
            raise bad()
        for source in value["sources"].values():
            if (not _keys(source, ("path_ref", "device", "inode")) or not _is_hex(source["path_ref"], _HEX64) or
                    not _integer(source["device"]) or not _integer(source["inode"])):
                raise bad()
        records = value["files"]
        if type(records) is not list or len(records) > declared["entries"] + 3:
            raise bad()
        if len(records) > self.bounds["entries"] + 3:
            raise _Fault("VERIFICATION_LIMIT_EXCEEDED")
        pairs, by_pair, total, originals, original_bytes, fixed = [], {}, 0, 0, 0, set()
        for item in records:
            if (not _keys(item, ("role", "name_ref", "bytes", "sha256")) or
                    not isinstance(item["role"], str) or item["role"] not in (*_FIXED, "original") or
                    not _is_hex(item["name_ref"], _HEX64) or not _is_hex(item["sha256"], _HEX64) or
                    not _integer(item["bytes"])):
                raise bad()
            role, pair = item["role"], (item["role"], item["name_ref"])
            if pair in by_pair:
                raise bad()
            if role == "original":
                originals += 1
                original_bytes += item["bytes"]
            else:
                if role in fixed or item["name_ref"] != _reference(_FIXED[role]) or item["bytes"] > declared["db_bytes"]:
                    raise bad()
                fixed.add(role)
            pairs.append(pair)
            by_pair[pair] = item
            total += item["bytes"]
        if (fixed != set(_FIXED) or pairs != sorted(pairs) or originals > declared["entries"] or
                original_bytes > declared["original_bytes"] or not _integer(value["copied_files"]) or
                not _integer(value["copied_bytes"]) or value["copied_files"] != len(records) or value["copied_bytes"] != total):
            raise bad()
        self.effective = {key: min(self.bounds[key], declared[key]) for key in CAPTURE_LIMITS}
        if (self.effective["entries"] < 3 or originals > self.effective["entries"] or
                original_bytes > self.effective["original_bytes"] or any(
                    item["role"] != "original" and item["bytes"] > self.effective["db_bytes"] for item in records)):
            raise _Fault("VERIFICATION_LIMIT_EXCEEDED")
        return by_pair

    def run(self, root, declared, expected, limits):
        if declared is not True:
            raise _Fault("BUNDLE_STOP_NOT_DECLARED")
        if expected is not None and not _is_hex(expected, _HEX32):
            raise _Fault("INVALID_ARGUMENT")
        if limits is not None:
            if not isinstance(limits, Mapping) or any(key not in DEFAULT_LIMITS or
                    not _integer(value, 1, DEFAULT_LIMITS[key]) for key, value in limits.items()):
                raise _Fault("INVALID_ARGUMENT")
            self.bounds.update(limits)
        self.effective = {key: self.bounds[key] for key in CAPTURE_LIMITS}
        try:
            root = Path(root)
            if not root.is_absolute() or ".." in root.parts or b"\0" in os.fsencode(root):
                raise ValueError
            root = Path(os.path.abspath(root))
        except (ValueError, TypeError, OSError):
            raise _Fault("INVALID_ARGUMENT") from None
        if sys.platform != "linux" or any(not hasattr(os, key) for key in ("O_DIRECTORY", "O_NOFOLLOW", "O_NONBLOCK", "O_CLOEXEC")):
            raise _Fault("UNSUPPORTED_PLATFORM")
        bundle = self.directory(root, root=True)
        if ".manifest.next.json" in bundle.names:
            raise _Fault("CANDIDATE_MANIFEST_PRESENT")
        if "manifest.json" not in bundle.names:
            raise _Fault("MANIFEST_MISSING")
        self.manifest_file = self.file(bundle, "manifest.json")
        if self.manifest_file["bytes"] > self.bounds["manifest_bytes"]:
            raise _Fault("VERIFICATION_LIMIT_EXCEEDED")
        manifest_hash, raw = self.read(self.manifest_file, collect=True)
        manifest = self.decode(raw)
        records = self.schema(manifest, len(raw))
        self.report.update(capture_id=manifest["capture_id"], manifest_sha256=manifest_hash,
                           expected_capture_id_matched=None if expected is None else expected == manifest["capture_id"])
        _checkpoint("after_manifest_validated")
        if expected is not None and expected != manifest["capture_id"]:
            raise _Fault("EXPECTED_CAPTURE_ID_MISMATCH")
        if set(bundle.names) != {"manifest.json", "documents", "traces"}:
            raise _Fault("BUNDLE_LAYOUT_MISMATCH")
        documents, traces = self.directory(root / "documents"), self.directory(root / "traces")
        for directory, names in ((documents, ("knowledge.sqlite3", "jobs.sqlite3")), (traces, ("query-traces.sqlite3",))):
            if any(entry.startswith(name + "-") for entry in directory.names for name in names):
                raise _Fault("SQLITE_SIDECARS_UNSUPPORTED")
        if set(documents.names) != {"knowledge.sqlite3", "jobs.sqlite3", "originals"} or set(traces.names) != {"query-traces.sqlite3"}:
            raise _Fault("BUNDLE_LAYOUT_MISMATCH")
        originals = self.directory(root / "documents" / "originals")
        selected = [("knowledge", self.file(documents, "knowledge.sqlite3")), ("jobs", self.file(documents, "jobs.sqlite3"))]
        selected.extend(("original", self.file(originals, name)) for name in originals.names)
        selected.append(("trace", self.file(traces, "query-traces.sqlite3")))
        actual_pairs = [(role, _reference(item["name"])) for role, item in selected]
        if len(set(actual_pairs)) != len(actual_pairs) or set(actual_pairs) != set(records):
            raise _Fault("FILE_SET_MISMATCH")
        if (sum(item["bytes"] for role, item in selected if role == "original") > self.effective["original_bytes"] or
                any(role != "original" and item["bytes"] > self.effective["db_bytes"] for role, item in selected)):
            raise _Fault("VERIFICATION_LIMIT_EXCEEDED")
        for role, item in selected:
            record = records[(role, _reference(item["name"]))]
            if item["bytes"] != record["bytes"]:
                raise _Fault("FILE_SIZE_MISMATCH")
            digest, _ = self.read(item)
            self.report["checked_files"] += 1
            self.report["checked_bytes"] += item["bytes"]
            if digest != record["sha256"]:
                raise _Fault("FILE_HASH_MISMATCH")
        self.report.update(status="consistent", code="BUNDLE_CONSISTENT")

    def finish(self):
        _checkpoint("before_final_verification")
        for directory in self.directories:
            directory.recheck()
        for item in self.files:
            self.check_file(item)
        digest, _ = self.read(self.manifest_file)
        if digest != self.report["manifest_sha256"]:
            raise _Fault("BUNDLE_CHANGED_DURING_VERIFY")
        # Recheck bindings after the final manifest read as well.
        for directory in self.directories:
            directory.recheck()
        for item in self.files:
            self.check_file(item)

    def fail(self, code, *, unavailable=False):
        self.report.update(status="inconsistent" if not unavailable and code in _MISMATCH else "unavailable", code=code)


def verify(bundle_root, *, bundle_stopped=False, expected_capture_id=None, limits=None):
    """Compare current local bytes only; never follow historical source metadata."""
    operation = _Verifier()
    try:
        try:
            operation.run(bundle_root, bundle_stopped, expected_capture_id, limits)
        except _Fault as error:
            operation.fail(error.code)
        if operation.report["status"] in ("consistent", "inconsistent"):
            operation.finish()
    except _Fault as error:
        operation.fail(error.code, unavailable=True)
    except (KeyboardInterrupt, SystemExit):
        operation.fail("VERIFICATION_INTERRUPTED", unavailable=True)
    except OSError:
        operation.fail("BUNDLE_READ_FAILED", unavailable=True)
    except BaseException:
        operation.fail("VERIFICATION_FAILED", unavailable=True)
    finally:
        for fd in tuple(operation.descriptors):
            try:
                operation.close(fd)
            except BaseException:
                operation.fail("VERIFICATION_FAILED", unavailable=True)
    if operation.report["status"] == "unavailable":
        operation.report.update(capture_id=None, expected_capture_id_matched=None, manifest_sha256=None,
                                checked_files=0, checked_bytes=0)
    return operation.report


def exit_code(result):
    return {"consistent": 0, "inconsistent": 1}.get(result.get("status"), 2)


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise _Fault("INVALID_ARGUMENT")


def main(argv=None):
    parser = _Parser(description=__doc__)
    parser.add_argument("--bundle-root", required=True)
    parser.add_argument("--bundle-stopped", action="store_true")
    parser.add_argument("--expected-capture-id")
    try:
        args = parser.parse_args(argv)
    except _Fault as error:
        result = _base_result()
        result["code"] = error.code
    except SystemExit as error:
        return 0 if error.code == 0 else 2
    except BaseException as error:
        result = _base_result()
        result["code"] = "VERIFICATION_INTERRUPTED" if isinstance(error, KeyboardInterrupt) else "VERIFICATION_FAILED"
    else:
        result = verify(args.bundle_root, bundle_stopped=args.bundle_stopped, expected_capture_id=args.expected_capture_id)
    try:
        print(json.dumps(result, sort_keys=True, ensure_ascii=True, allow_nan=False))
        sys.stdout.flush()
    except BaseException:
        try:
            sys.stdout.close()
        except BaseException:
            pass
        sys.stdout = None
        return 2
    return exit_code(result)


if __name__ == "__main__":
    raise SystemExit(main())
