"""Capture declared-stopped standalone artifacts into a fresh private bundle.

This experimental byte copier never connects to source SQLite databases. The
existing flock excludes cooperating owners only; all connections and namespace
changes must already be stopped by the caller. Completion is not restore safety.
"""
import argparse
from collections.abc import Mapping
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
from uuid import uuid4

try:
    import fcntl
except ImportError:  # The CLI can still report the unsupported platform safely.
    fcntl = None


DEFAULT_LIMITS = {"db_bytes": 256 * 1024 * 1024, "original_bytes": 1024 * 1024 * 1024,
                  "entries": 10000, "manifest_bytes": 4 * 1024 * 1024}
_CHUNK = 1024 * 1024


class _Fault(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _checkpoint(name):
    """Internal deterministic test seam; never configured by CLI/environment."""


def _signature(info):
    # Ordinary source reads may update atime.
    return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_size,
            info.st_mtime_ns, info.st_ctime_ns)


def _identity(info):
    return info.st_dev, info.st_ino


def _reference(name):
    return hashlib.sha256(os.fsencode(name)).hexdigest()


def _stamp():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _absolute(value):
    try:
        path = Path(value)
        if not path.is_absolute() or ".." in path.parts or b"\0" in os.fsencode(path):
            raise ValueError
        return Path(os.path.abspath(path))
    except (TypeError, ValueError, OSError):
        raise _Fault("INVALID_ARGUMENT") from None


class _Directory:
    def __init__(self, owner, path, fd, chain):
        self.owner, self.path, self.fd, self.chain = owner, path, fd, chain
        self.identity = _identity(os.fstat(fd))
        self.mode = os.fstat(fd).st_mode
        self.initial = None
        self.names = None
        self.expected = set()

    def names_now(self):
        names = []
        with os.scandir(self.fd) as iterator:
            for item in iterator:
                if len(names) >= self.owner.limits["entries"]:
                    raise _Fault("ENTRY_LIMIT_EXCEEDED")
                names.append(item.name)
        return tuple(sorted(names, key=os.fsencode))

    def observe(self):
        self.initial = _signature(os.fstat(self.fd))
        self.names = self.names_now()

    def binding(self, code):
        check = None
        try:
            check, chain = self.owner.pin(self.path)
            if chain != self.chain or _identity(os.fstat(check)) != self.identity:
                raise _Fault(code)
        except OSError:
            raise _Fault(code) from None
        finally:
            if check is not None:
                self.owner.close(check)

    def verify_source(self):
        self.binding("SOURCE_CHANGED_DURING_CAPTURE")
        if (self.names_now() != self.names or
                _signature(os.fstat(self.fd)) != self.initial):
            raise _Fault("SOURCE_CHANGED_DURING_CAPTURE")


class _Capture:
    def __init__(self):
        self.result = {"schema_version": "rag-snapshot-capture-result/1", "capture_id": uuid4().hex,
                       "status": "refused", "code": "CAPTURE_FAILED", "destination_created": False,
                       "copied_files": 0, "copied_bytes": 0}
        self.descriptors = set()
        self.creation_attempted = False
        self.publishing = False
        self.sources, self.artifacts, self.targets, self.outputs = [], [], [], []
        self.source_identities = set()
        self.io_code = "SOURCE_READ_FAILED"
        self.limits = dict(DEFAULT_LIMITS)

    def opened(self, name, flags, mode=0o777, *, dir_fd=None):
        fd = os.open(name, flags, mode, dir_fd=dir_fd)
        self.descriptors.add(fd)
        return fd

    def close(self, fd):
        # A failed close may already have released/reused the number. Never retry.
        self.descriptors.remove(fd)
        os.close(fd)

    def pin(self, path):
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        fd = self.opened(path.anchor, flags)
        chain = [_identity(os.fstat(fd))]
        try:
            for part in path.parts[1:]:
                child = self.opened(part, flags, dir_fd=fd)
                self.close(fd)
                fd = child
                chain.append(_identity(os.fstat(fd)))
            return fd, tuple(chain)
        except BaseException:
            if fd in self.descriptors:
                self.close(fd)
            raise

    def directory(self, path, missing, unsupported):
        try:
            fd, chain = self.pin(path)
            return _Directory(self, path, fd, chain)
        except FileNotFoundError:
            raise _Fault(missing) from None
        except OSError:
            raise _Fault(unsupported) from None

    def regular(self, directory, name, unsupported, missing, expected=None):
        try:
            info = os.stat(name, dir_fd=directory.fd, follow_symlinks=False)
        except FileNotFoundError:
            raise _Fault(missing) from None
        except OSError:
            raise _Fault(unsupported) from None
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise _Fault(unsupported)
        if expected is not None and _signature(info) != expected:
            raise _Fault(unsupported)
        return info

    def input_fd(self, directory, name, expected, code):
        self.regular(directory, name, code, code, expected)
        fd = None
        try:
            fd = self.opened(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                             dir_fd=directory.fd)
            if _signature(os.fstat(fd)) != expected:
                raise _Fault(code)
            return fd
        except BaseException:
            if fd is not None:
                self.close(fd)
            raise

    def lock_check(self):
        self.regular(self.documents, ".local-service.lock", "LOCK_CHANGED", "LOCK_CHANGED", self.lock_signature)
        if _signature(os.fstat(self.lock_fd)) != self.lock_signature:
            raise _Fault("LOCK_CHANGED")

    def sidecars(self):
        for directory, basename in ((self.documents, "knowledge.sqlite3"),
                                    (self.documents, "jobs.sqlite3"), (self.traces, "query-traces.sqlite3")):
            if any(name.startswith(basename + "-") for name in directory.names_now()):
                raise _Fault("SQLITE_SIDECARS_UNSUPPORTED")

    def add_artifact(self, directory, name, role):
        info = self.regular(directory, name, "SOURCE_PATH_UNSUPPORTED", "SOURCE_MISSING")
        if _identity(info) in self.source_identities:
            raise _Fault("SOURCE_PATH_UNSUPPORTED")
        if role != "original" and info.st_size > self.limits["db_bytes"]:
            raise _Fault("DATABASE_LIMIT_EXCEEDED")
        self.artifacts.append({"directory": directory, "name": name, "role": role,
                               "signature": _signature(info), "bytes": info.st_size})
        self.source_identities.add(_identity(info))

    def admit(self, source_root, trace_root, destination, declared, limits):
        if type(declared) is not bool or not declared:
            raise _Fault("QUIESCENCE_NOT_DECLARED")
        if limits is not None:
            if not isinstance(limits, Mapping) or any(
                    key not in DEFAULT_LIMITS or type(value) is not int or
                    not 0 < value <= DEFAULT_LIMITS[key] for key, value in limits.items()):
                raise _Fault("INVALID_ARGUMENT")
            self.limits.update(limits)
        if fcntl is None or any(not hasattr(os, key) for key in
                               ("O_NOFOLLOW", "O_NONBLOCK", "O_DIRECTORY", "O_CLOEXEC")):
            raise _Fault("UNSUPPORTED_PLATFORM")
        source_root, trace_root, self.destination = map(_absolute, (source_root, trace_root, destination))
        self.started_at = _stamp()
        for path in (source_root, trace_root):
            if self.destination.is_relative_to(path) or path.is_relative_to(self.destination):
                raise _Fault("DESTINATION_OVERLAP")
        self.documents = self.directory(source_root, "SOURCE_MISSING", "SOURCE_PATH_UNSUPPORTED")
        self.traces = self.directory(trace_root, "SOURCE_MISSING", "SOURCE_PATH_UNSUPPORTED")
        self.parent = self.directory(self.destination.parent, "DESTINATION_PARENT_UNSUPPORTED",
                                     "DESTINATION_PARENT_UNSUPPORTED")
        if any(source.identity in self.parent.chain for source in (self.documents, self.traces)):
            raise _Fault("DESTINATION_OVERLAP")
        self.destination_absent()
        info = self.regular(self.documents, ".local-service.lock", "LOCK_UNSUPPORTED", "LOCK_MISSING")
        self.lock_signature = _signature(info)
        try:
            self.lock_fd = self.input_fd(self.documents, ".local-service.lock", self.lock_signature,
                                         "LOCK_UNSUPPORTED")
            fcntl.flock(self.lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise _Fault("LOCK_BUSY") from None
        except OSError:
            raise _Fault("LOCK_UNSUPPORTED") from None
        self.lock_check()
        _checkpoint("after_lock_acquired")
        self.lock_check()
        for directory in (self.documents, self.traces):
            directory.binding("SOURCE_CHANGED_DURING_CAPTURE")
        self.originals = self.directory(source_root / "originals", "SOURCE_MISSING", "SOURCE_PATH_UNSUPPORTED")
        self.sources = [self.documents, self.traces, self.originals]
        for directory in self.sources:
            directory.observe()
        self.sidecars()
        self.add_artifact(self.documents, "knowledge.sqlite3", "knowledge")
        self.add_artifact(self.documents, "jobs.sqlite3", "jobs")
        total = 0
        for name in self.originals.names:
            self.add_artifact(self.originals, name, "original")
            total += self.artifacts[-1]["bytes"]
            if total > self.limits["original_bytes"]:
                raise _Fault("ORIGINAL_BYTES_LIMIT_EXCEEDED")
        self.add_artifact(self.traces, "query-traces.sqlite3", "trace")

    def destination_absent(self):
        try:
            os.stat(self.destination.name, dir_fd=self.parent.fd, follow_symlinks=False)
        except FileNotFoundError:
            return
        raise _Fault("DESTINATION_EXISTS")

    def child_directory(self, parent, name, *, create=True):
        if create:
            os.mkdir(name, 0o700, dir_fd=parent.fd)
        fd = self.opened(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent.fd)
        if stat.S_IMODE(os.fstat(fd).st_mode) & ~0o700:
            raise _Fault("DESTINATION_WRITE_FAILED")
        directory = _Directory(self, parent.path / name, fd, parent.chain + (_identity(os.fstat(fd)),))
        parent.expected.add(name)
        self.targets.append(directory)
        return directory

    def encoded(self, record):
        encoded = (json.dumps(record, sort_keys=True, ensure_ascii=True, allow_nan=False,
                              separators=(",", ":")) + "\n").encode("utf-8")
        if len(encoded) > self.limits["manifest_bytes"]:
            raise _Fault("MANIFEST_LIMIT_EXCEEDED")
        return encoded

    def write_all(self, fd, data):
        remaining = memoryview(data)
        while remaining:
            written = os.write(fd, remaining)
            if written <= 0 or written > len(remaining):
                raise OSError("Invalid write length")
            remaining = remaining[written:]

    def output_fd(self, directory, name):
        try:
            fd = self.opened(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                             0o600, dir_fd=directory.fd)
        except FileExistsError:
            raise _Fault("DESTINATION_CHANGED") from None
        if stat.S_IMODE(os.fstat(fd).st_mode) & ~0o600:
            raise _Fault("DESTINATION_WRITE_FAILED")
        directory.expected.add(name)
        return fd

    def output_record(self, directory, name, signature, digest, size):
        self.regular(directory, name, "DESTINATION_CHANGED", "DESTINATION_CHANGED", signature)
        self.outputs.append({"directory": directory, "name": name, "signature": signature,
                             "sha256": digest, "bytes": size})

    def write_manifest(self, name, encoded):
        fd = None
        try:
            fd = self.output_fd(self.target, name)
            self.write_all(fd, encoded)
            os.fsync(fd)
            signature = _signature(os.fstat(fd))
            self.close(fd)
            fd = None
            self.output_record(self.target, name, signature, hashlib.sha256(encoded).hexdigest(), len(encoded))
        except OSError:
            raise _Fault("MANIFEST_WRITE_FAILED") from None
        finally:
            if fd is not None and fd in self.descriptors:
                self.close(fd)

    def create_target(self):
        initial = self.encoded({"schema_version": "rag-snapshot-capture-manifest/1",
                                "capture_id": self.result["capture_id"], "status": "incomplete"})
        self.parent.binding("DESTINATION_CHANGED")
        self.destination_absent()
        self.creation_attempted = True
        os.mkdir(self.destination.name, 0o700, dir_fd=self.parent.fd)
        self.result["destination_created"] = True
        self.target = self.child_directory(self.parent, self.destination.name, create=False)
        self.write_manifest("manifest.json", initial)
        _checkpoint("after_initial_manifest")
        self.document_target = self.child_directory(self.target, "documents")
        self.original_target = self.child_directory(self.document_target, "originals")
        self.trace_target = self.child_directory(self.target, "traces")

    def digest_fd(self, fd, size, code, output=None, read_code=None):
        read_code = read_code or code
        digest, remaining = hashlib.sha256(), size
        while remaining:
            try:
                data = os.read(fd, min(remaining, _CHUNK))
            except OSError:
                raise _Fault(read_code) from None
            if not data:
                raise _Fault(read_code)
            if output is not None:
                try:
                    self.write_all(output, data)
                except OSError:
                    raise _Fault("DESTINATION_WRITE_FAILED") from None
            digest.update(data)
            remaining -= len(data)
        try:
            extra = os.read(fd, 1)
        except OSError:
            raise _Fault(read_code) from None
        if extra:
            raise _Fault(code)
        return digest.hexdigest()

    def copy_artifact(self, artifact):
        role, name, source = artifact["role"], artifact["name"], artifact["directory"]
        destination = self.original_target if role == "original" else (
            self.trace_target if role == "trace" else self.document_target)
        incoming = outgoing = None
        try:
            incoming = self.input_fd(source, name, artifact["signature"], "SOURCE_CHANGED_DURING_CAPTURE")
            try:
                outgoing = self.output_fd(destination, name)
                digest = self.digest_fd(incoming, artifact["bytes"], "SOURCE_CHANGED_DURING_CAPTURE", outgoing,
                                        read_code="SOURCE_READ_FAILED")
                os.fsync(outgoing)
                signature = _signature(os.fstat(outgoing))
                self.close(outgoing)
                outgoing = None
            except OSError:
                raise _Fault("DESTINATION_WRITE_FAILED") from None
            if _signature(os.fstat(incoming)) != artifact["signature"]:
                raise _Fault("SOURCE_CHANGED_DURING_CAPTURE")
            self.close(incoming)
            incoming = None
            self.output_record(destination, name, signature, digest, artifact["bytes"])
            artifact["sha256"] = digest
            self.result["copied_files"] += 1
            self.result["copied_bytes"] += artifact["bytes"]
        except OSError:
            raise _Fault("SOURCE_READ_FAILED") from None
        finally:
            for fd in (incoming, outgoing):
                if fd is not None and fd in self.descriptors:
                    self.close(fd)

    def verify_outputs(self, *, hash_contents):
        self.parent.binding("DESTINATION_CHANGED")
        for directory in self.targets:
            directory.binding("DESTINATION_CHANGED")
            if (os.fstat(directory.fd).st_mode != directory.mode or
                    set(directory.names_now()) != directory.expected):
                raise _Fault("DESTINATION_CHANGED")
        for item in self.outputs:
            fd = None
            try:
                self.regular(item["directory"], item["name"], "DESTINATION_CHANGED",
                             "DESTINATION_CHANGED", item["signature"])
                if hash_contents or item["directory"] is self.target:
                    fd = self.input_fd(item["directory"], item["name"], item["signature"], "DESTINATION_CHANGED")
                    if self.digest_fd(fd, item["bytes"], "DESTINATION_VERIFY_FAILED") != item["sha256"]:
                        raise _Fault("DESTINATION_VERIFY_FAILED")
                    if _signature(os.fstat(fd)) != item["signature"]:
                        raise _Fault("DESTINATION_CHANGED")
            except OSError:
                raise _Fault("DESTINATION_VERIFY_FAILED") from None
            finally:
                if fd is not None:
                    self.close(fd)

    def verify_sources(self, *, hash_contents):
        self.lock_check()
        self.sidecars()
        for directory in self.sources:
            directory.verify_source()
        for item in self.artifacts:
            fd = None
            try:
                self.regular(item["directory"], item["name"], "SOURCE_CHANGED_DURING_CAPTURE",
                             "SOURCE_CHANGED_DURING_CAPTURE", item["signature"])
                if hash_contents:
                    fd = self.input_fd(item["directory"], item["name"], item["signature"], "SOURCE_CHANGED_DURING_CAPTURE")
                    if self.digest_fd(fd, item["bytes"], "SOURCE_CHANGED_DURING_CAPTURE",
                                      read_code="SOURCE_READ_FAILED") != item["sha256"]:
                        raise _Fault("SOURCE_CHANGED_DURING_CAPTURE")
                    if _signature(os.fstat(fd)) != item["signature"]:
                        raise _Fault("SOURCE_CHANGED_DURING_CAPTURE")
            except OSError:
                raise _Fault("SOURCE_READ_FAILED") from None
            finally:
                if fd is not None:
                    self.close(fd)

    def complete_manifest(self):
        return {"schema_version": "rag-snapshot-capture-manifest/1", "capture_id": self.result["capture_id"],
                "status": "complete", "started_at": self.started_at, "source_verified_at": _stamp(),
                "method": "stopped-standalone-byte-copy/1", "limits": self.limits,
                "assumptions": {"all_sqlite_connections_closed": True, "stable_namespaces_declared": True,
                                "cooperating_lock_only": True},
                "limitations": {"latest_deletion_facts": "unverified", "common_historical_epoch": "unverified",
                                "source_authenticity": "unverified", "standalone_image_provenance": "unverified",
                                "restore_safety": "unverified", "power_loss_durability": "not_tested"},
                "sources": {role: {"path_ref": _reference(str(directory.path)), "device": directory.identity[0],
                                    "inode": directory.identity[1]}
                            for role, directory in (("documents", self.documents), ("traces", self.traces))},
                "files": sorted(({"role": item["role"], "name_ref": _reference(item["name"]),
                                   "bytes": item["bytes"], "sha256": item["sha256"]} for item in self.artifacts),
                                key=lambda item: (item["role"], item["name_ref"])),
                "copied_files": self.result["copied_files"], "copied_bytes": self.result["copied_bytes"]}

    def execute(self):
        self.io_code = "DESTINATION_WRITE_FAILED"
        self.create_target()
        for role in ("knowledge", "jobs", "original", "trace"):
            for item in self.artifacts:
                if item["role"] == role:
                    self.copy_artifact(item)
                    _checkpoint("after_" + role + "_copy")
            if role == "original":
                _checkpoint("after_originals_copy")
        _checkpoint("before_final_verification")
        self.io_code = "DESTINATION_VERIFY_FAILED"
        self.verify_outputs(hash_contents=True)
        self.io_code = "SOURCE_READ_FAILED"
        self.verify_sources(hash_contents=True)
        self.write_manifest(".manifest.next.json", self.encoded(self.complete_manifest()))
        self.io_code = "DESTINATION_VERIFY_FAILED"
        self.verify_outputs(hash_contents=False)
        self.io_code = "SOURCE_READ_FAILED"
        self.verify_sources(hash_contents=False)
        # A replace that raises may already have taken effect. Never rewrite or
        # clean a manifest after crossing this boundary, regardless of outcome.
        self.publishing = True
        os.replace(".manifest.next.json", "manifest.json", src_dir_fd=self.target.fd, dst_dir_fd=self.target.fd)
        os.fsync(self.target.fd)
        self.result.update(status="complete", code="CAPTURE_COMPLETE")

    def failed(self, code):
        if self.publishing:
            self.result.update(status="unconfirmed", code="CAPTURE_PUBLICATION_UNCONFIRMED")
        elif self.creation_attempted and not self.result["destination_created"]:
            self.result.update(status="unconfirmed", code="DESTINATION_CREATION_UNCONFIRMED", destination_created=None)
        else:
            self.result.update(status="incomplete" if self.result["destination_created"] else "refused", code=code)


def capture(source_root, trace_root, destination, *, all_connections_closed=False, limits=None):
    """Copy only explicitly selected stopped artifacts; never initialize or restore."""
    operation = _Capture()
    try:
        operation.admit(source_root, trace_root, destination, all_connections_closed, limits)
        operation.execute()
    except _Fault as error:
        operation.failed(error.code)
    except (KeyboardInterrupt, SystemExit):
        operation.failed("CAPTURE_INTERRUPTED")
    except OSError:
        operation.failed(operation.io_code)
    except BaseException:
        operation.failed("CAPTURE_FAILED")
    finally:
        for fd in tuple(operation.descriptors):
            try:
                operation.close(fd)
            except BaseException:
                operation.failed("CAPTURE_FAILED")
    return operation.result


def exit_code(result):
    return 0 if result.get("status") == "complete" else 2


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise _Fault("INVALID_ARGUMENT")


def main(argv=None):
    parser = _Parser(description=__doc__)
    parser.add_argument("--source-root", required=True)
    parser.add_argument("--trace-root", required=True)
    parser.add_argument("--destination", required=True)
    parser.add_argument("--all-connections-closed", action="store_true",
                        help="Declare all SQLite clients stopped and input/output namespaces stable")
    try:
        args = parser.parse_args(argv)
    except _Fault as error:
        result = {"schema_version": "rag-snapshot-capture-result/1", "capture_id": None,
                  "status": "refused", "code": error.code, "destination_created": False,
                  "copied_files": 0, "copied_bytes": 0}
    except SystemExit as error:
        return 0 if error.code == 0 else 2
    except BaseException as error:
        result = {"schema_version": "rag-snapshot-capture-result/1", "capture_id": None,
                  "status": "refused", "code": "CAPTURE_INTERRUPTED" if isinstance(error, KeyboardInterrupt)
                  else "CAPTURE_FAILED", "destination_created": False, "copied_files": 0, "copied_bytes": 0}
    else:
        result = capture(args.source_root, args.trace_root, args.destination,
                         all_connections_closed=args.all_connections_closed)
    try:
        print(json.dumps(result, sort_keys=True, ensure_ascii=True, allow_nan=False))
        sys.stdout.flush()
    except BaseException:
        # Do not leave a failed buffered stdout to flush again at interpreter
        # shutdown, printing a raw BrokenPipeError or replacing exit 2 with 120.
        try:
            sys.stdout.close()
        except BaseException:
            pass
        sys.stdout = None
        return 2
    return exit_code(result)


if __name__ == "__main__":
    raise SystemExit(main())
