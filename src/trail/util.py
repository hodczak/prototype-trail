from __future__ import annotations

import errno
import json
import os
import shutil
from pathlib import Path
from uuid import UUID, uuid4

# anything a path can be made from, including any object implementing __fspath__
PathLike = str | os.PathLike[str] | Path


def normalize_id(identifier: str | int) -> str:
    if isinstance(identifier, int):
        return UUID(int=identifier).hex
    return UUID(hex=identifier).hex


def resolve_parent(path: PathLike) -> Path:
    # ai: review docstring
    """
    Return an absolute path whose parent is resolved and whose last name is kept.

    For a symlink, this is the path of the link. `Path.resolve` returns the path of its target. A
    filesystem event about a link says nothing about the target.
    """
    path = Path(path).expanduser()
    out = path.parent.resolve() / path.name
    return out


def open_refusing_link(
        path: PathLike,
        flags: int,
        mode: int = 0o666,
) -> int:
    # ai: review docstring
    """
    Open a file as `os.open` does, unless its path is a symlink.

    Trail writes files with fixed names, such as `.trail/lock`. A project from someone else can
    hold a symlink at such a name. A write through it changes a file outside the project.

    Returns:
        The file descriptor.

    Raises:
        OSError:
            The path is a symlink, or the file cannot be opened.
    """
    # Windows has no such flag, and creating a symlink there takes a privilege
    flags |= getattr(os, 'O_NOFOLLOW', 0)
    try:
        out = os.open(path, flags, mode)
    except OSError as error:
        if error.errno != errno.ELOOP:
            raise
        message = 'Trail does not write through a symlink'
        raise OSError(errno.ELOOP, message, str(path)) from None
    return out


def json_line(record: dict[str, object]) -> str:
    # ai: review docstring
    """
    Return a record as one line of a JSONL file, with its newline.

    Text is kept readable, such as 'é'. A record with a file name that is not UTF-8 is written in
    ASCII, since only JSON escapes can hold such a name.
    """
    out = json.dumps(record, ensure_ascii=False)
    try:
        out.encode('utf-8')
    except UnicodeEncodeError:
        out = json.dumps(record)
    out += '\n'
    return out


def replace_text(
        path: Path,
        text: str,
) -> None:
    # ai: review docstring
    """
    Replace the text of a file, or create the file.

    The text is written to a new file beside it, which then takes its place. No crash and no other
    process finds the file half written. The permissions of the file are kept.

    Args:
        path:
            File to replace. Its directory must exist.
        text:
            Whole text of the file.
    """
    staged = path.with_name(f'{path.name}.{uuid4().hex}.tmp')
    try:
        with staged.open('x', encoding='utf-8') as file:
            file.write(text)
        if path.exists():
            shutil.copymode(path, staged)
        staged.replace(path)
    finally:
        staged.unlink(missing_ok=True)
