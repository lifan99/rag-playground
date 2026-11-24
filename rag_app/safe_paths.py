"""Fixed local storage directories; no request-supplied paths or symlinks."""
import os
from pathlib import Path
import stat


ORIGINAL_MEDIA_TYPES = {
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}


def original_suffix(filename: str) -> str | None:
    name = filename.lower()
    return next((suffix for suffix in ORIGINAL_MEDIA_TYPES if name.endswith(suffix)), None)


def absolute_path(path):
    # 不先 resolve 跟随符号链接；让后面的逐层 O_NOFOLLOW 检查有机会拒绝它。
    return Path(os.path.abspath(path))


def identity(fd):
    info = os.fstat(fd)
    return info.st_dev, info.st_ino


def open_directory(path, *, create=False):
    path = absolute_path(path)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open(path.anchor, flags)
    try:
        for part in path.parts[1:]:
            try:
                child = os.open(part, flags, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(part, 0o700, dir_fd=fd)
                except FileExistsError:
                    # 可能被另一创建者抢先建立；仍需下面安全打开，不能据此认定目录可信。
                    pass
                child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def same_directory(path, expected):
    fd = open_directory(path)
    try:
        if identity(fd) != expected:
            raise OSError("Storage directory was replaced")
    finally:
        os.close(fd)


def unlink_originals(root, root_identity, originals_identity, ident):
    """Use pinned descriptors and basenames; missing files are idempotent.

    A file symlink itself may be removed, never followed. Directory replacement
    and non-file targets fail pending rather than declaring a false completion.
    """
    root_fd = open_directory(root)
    directory_fd = None
    try:
        if identity(root_fd) != root_identity:
            raise OSError("Storage root was replaced")
        directory_fd = os.open("originals", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=root_fd)
        if identity(directory_fd) != originals_identity:
            raise OSError("Originals directory was replaced")
        for suffix in (".part", *ORIGINAL_MEDIA_TYPES):
            name = ident + suffix
            try:
                item = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if not (stat.S_ISREG(item.st_mode) or stat.S_ISLNK(item.st_mode)):
                raise OSError("Unexpected original file type")
            os.unlink(name, dir_fd=directory_fd)
        os.fsync(directory_fd)
        for suffix in (".part", *ORIGINAL_MEDIA_TYPES):
            try:
                os.stat(ident + suffix, dir_fd=directory_fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            raise OSError("Original file cleanup unconfirmed")
        same_directory(root, root_identity)
        same_directory(root / "originals", originals_identity)
    finally:
        if directory_fd is not None:
            os.close(directory_fd)
        os.close(root_fd)
