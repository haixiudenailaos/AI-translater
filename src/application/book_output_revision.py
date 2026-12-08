"""Small filesystem revision tokens for checking a view before acquiring write access."""

from pathlib import Path

from ..infrastructure.mapping_repository import resolve_mapping_file

OutputRevision = tuple[tuple[str, int, int, int, int], ...]


def read_output_revision(
    target_path: Path | None, mapping_dir: Path | None = None
) -> OutputRevision:
    """Read file identities under the output lease, without hashing the book on Tk.

    Mapping generations replace their content file, so its resolved path is part
    of the identity. Missing files are also recorded: a later create/delete must
    not silently authorise overwriting an outdated view.
    """
    paths = [Path(target_path)] if target_path is not None else []
    if mapping_dir is not None:
        paths.append(resolve_mapping_file(Path(mapping_dir), "content_mapping.json"))
    revision: list[tuple[str, int, int, int, int]] = []
    for path in paths:
        key = str(path.resolve())
        try:
            info = path.stat()
        except FileNotFoundError:
            revision.append((key, -1, -1, -1, -1))
        else:
            revision.append((key, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns))
    return tuple(revision)
