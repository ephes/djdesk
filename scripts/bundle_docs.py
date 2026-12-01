#!/usr/bin/env python3
"""Copy the Sphinx HTML build into the offline docs bundle directory."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import stat
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from filelock import FileLock

from djdesk.docs_bundle import REQUIRED_HTML_FILES
from djdesk.inspector.filesystem import sync_descriptor

MAX_RECOVERY_RECEIPT_BYTES = 4096
# Windows cannot open directories for fsync.
DIRECTORY_FSYNC = os.name != "nt"


def _contains_directory(tree: Path, path: Path) -> bool:
    return any(ancestor.exists() and tree.samefile(ancestor) for ancestor in (path, *path.parents))


def _missing_html_member(root: Path) -> str | None:
    for relative in REQUIRED_HTML_FILES:
        asset = root / relative
        if not asset.is_file() or asset.stat().st_size == 0:
            return relative
    return None


def _directory_identity(path: Path) -> list[int] | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError(f"Expected a real directory at {path}")
    return [info.st_dev, info.st_ino]


def _receipt_generation(info: os.stat_result) -> tuple[int, ...]:
    return (
        info.st_mode,
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def _check_receipt_generation(receipt: Path, expected: tuple[int, ...]) -> None:
    try:
        current = receipt.lstat()
    except FileNotFoundError:
        raise ValueError("Recovery receipt changed") from None
    if _receipt_generation(current) != expected:
        raise ValueError("Recovery receipt changed")


def _read_recovery_receipt(
    dest: Path, receipt: Path, *, persist: bool = False
) -> tuple[str, list[int], list[int], tuple[int, ...]]:
    initial = receipt.lstat()
    if not stat.S_ISREG(initial.st_mode):
        raise ValueError("Recovery receipt must be a regular file")

    flags = os.O_RDWR if persist else os.O_RDONLY
    for flag in ("O_NOFOLLOW", "O_NONBLOCK", "O_BINARY"):
        flags |= getattr(os, flag, 0)
    fd = os.open(receipt, flags)
    try:
        opened = os.fstat(fd)
        generation = _receipt_generation(opened)
        if generation != _receipt_generation(initial):
            raise ValueError("Recovery receipt changed while opening")
        if opened.st_size > MAX_RECOVERY_RECEIPT_BYTES:
            raise ValueError(f"Recovery receipt exceeds {MAX_RECOVERY_RECEIPT_BYTES} bytes")
        data = os.read(fd, opened.st_size + 1)
        if len(data) != opened.st_size or _receipt_generation(os.fstat(fd)) != generation:
            raise ValueError("Recovery receipt changed or could not be read completely")
        if persist:
            sync_descriptor(fd)
        _check_receipt_generation(receipt, generation)
    finally:
        os.close(fd)

    try:
        payload = json.loads(data.decode("utf-8"))
    except (ValueError, RecursionError):
        raise ValueError("Invalid recovery receipt") from None
    if not isinstance(payload, list) or len(payload) != 3:
        raise ValueError("Invalid recovery receipt")
    work_name, old, new = payload
    if (
        not isinstance(work_name, str)
        or "\0" in work_name
        or Path(work_name).name != work_name
        or not work_name.casefold().startswith(f".{dest.name}-publish-".casefold())
        or not all(
            isinstance(identity, list)
            and len(identity) == 2
            and all(type(part) is int for part in identity)
            for identity in (old, new)
        )
        or old == new
    ):
        raise ValueError("Invalid recovery receipt")
    return work_name, old, new, generation


def _sync_directory(path: Path) -> None:
    if not DIRECTORY_FSYNC:
        raise OSError("Durable offline docs replacement requires directory fsync")
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        sync_descriptor(fd)
    finally:
        os.close(fd)


def _raise_walk_error(error: OSError) -> None:
    raise error


def _sync_tree(root: Path) -> None:
    # The backup is deleted after cutover, so the replacement contents must be durable.
    for directory, _dirnames, filenames in os.walk(root, topdown=False, onerror=_raise_walk_error):
        for name in filenames:
            path = Path(directory) / name
            if not stat.S_ISREG(path.lstat().st_mode):
                raise ValueError(f"Docs bundle member is not a regular file: {path}")
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            try:
                sync_descriptor(fd)
            finally:
                os.close(fd)
        _sync_directory(Path(directory))
    _sync_directory(root.parent)


def _sync_swap_directories(work: Path) -> None:
    # Both sides of the cross-directory renames must be durable.
    _sync_directory(work)
    _sync_directory(work.parent)


def _retire_receipt(receipt: Path) -> None:
    receipt.unlink()
    # A crash must not bring back a receipt after the workspace is removed.
    _sync_directory(receipt.parent)


def _recover_destination(dest: Path, receipt: Path) -> None:
    if not os.path.lexists(receipt):
        return
    try:
        work_name, old, new, generation = _read_recovery_receipt(dest, receipt)
        work = dest.parent / work_name
        if _directory_identity(work) is None:
            raise ValueError(f"Missing publication workspace {work}")
        backup = work / "backup"
        live = _directory_identity(dest)
        saved = _directory_identity(backup)
        if live is None and saved == old:
            if missing := _missing_html_member(backup):
                raise ValueError(f"Recovery copy {backup} is missing a nonempty {missing}")
            _check_receipt_generation(receipt, generation)
            os.replace(backup, dest)
        elif (live, saved) not in ((old, None), (new, old)):
            raise ValueError(f"Unexpected bundle or backup in {work}")
        _sync_swap_directories(work)
        _check_receipt_generation(receipt, generation)
        _retire_receipt(receipt)
    except (OSError, ValueError) as error:
        error.add_note(f"Inspect {receipt} and its publication workspace with publishers stopped.")
        raise
    try:
        print(
            f"Recovered offline docs at {dest}. Retained publication workspace {work}",
            file=sys.stderr,
        )
    except Exception:
        # Reporting to stderr is best effort once recovery has settled.
        pass


def _prepare_destination(source: Path, dest: Path) -> None:
    dest = dest.resolve()
    # Leave this lock file in place: unlinking it can split waiting writers.
    lock_path = dest.parent / f".{dest.name}.lock"
    receipt = dest.parent / f".{dest.name}.recovery.json"
    if dest.parent.is_dir():
        with FileLock(lock_path, timeout=10):
            _recover_destination(dest, receipt)
    source = source.resolve(strict=True)
    if not source.is_dir():
        raise NotADirectoryError(f"Docs build is not a directory: {source}")
    if _contains_directory(source, dest) or (dest.exists() and _contains_directory(dest, source)):
        raise ValueError(f"Docs source and destination must be separate trees: {source}, {dest}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=f".{dest.name}-publish-", dir=dest.parent))
    staging = work / "staging"
    backup = work / "backup"
    promoted = False
    publication_settled = False
    recovery_pending = False
    try:
        shutil.copytree(source, staging)
        if missing := _missing_html_member(staging):
            raise ValueError(
                f"Incomplete Sphinx build at {source}: {missing} must be a nonempty file. "
                "Run `just docs-html` and retry with the rebuilt HTML directory."
            )
        manifest = {
            "generated_at": datetime.now(tz=timezone.utc).isoformat(),
            "source": str(source),
        }
        payload = json.dumps(manifest, indent=2, ensure_ascii=True)
        written = (staging / "bundle.json").write_text(payload, encoding="utf-8", newline="")
        if written != len(payload):
            raise ValueError("Incomplete offline docs manifest write")
        # Sync before taking the lock so waiting writers do not time out.
        # Windows permits a first install without directory fsync, but refuses replacements.
        staging_synced = DIRECTORY_FSYNC or os.path.lexists(dest)
        if staging_synced:
            _sync_tree(staging)
        with FileLock(lock_path, timeout=10):
            _recover_destination(dest, receipt)
            old = _directory_identity(dest)
            if old is not None:
                if not staging_synced:
                    _sync_tree(staging)
                intent = work / "recovery.json"
                expected = (work.name, old, _directory_identity(staging))
                payload = json.dumps(expected)
                if intent.write_text(payload, encoding="utf-8") != len(payload):
                    raise ValueError("Incomplete recovery intent write")
                work_name, recorded_old, recorded_new, generation = _read_recovery_receipt(
                    dest, intent, persist=True
                )
                if (work_name, recorded_old, recorded_new) != expected:
                    raise ValueError("Staged recovery intent does not match publication identities")
                _check_receipt_generation(intent, generation)
                # Refuse before publishing a receipt that could never be retired.
                _sync_directory(dest.parent)
                try:
                    os.rename(intent, receipt)
                    recovery_pending = True
                except BaseException:
                    recovery_pending = os.path.lexists(receipt)
                    raise
                _sync_directory(dest.parent)
            try:
                if old is not None:
                    os.replace(dest, backup)
                os.replace(staging, dest)
            except BaseException as error:
                if recovery_pending:
                    try:
                        if _directory_identity(dest) is None and _directory_identity(backup) == old:
                            os.replace(backup, dest)
                        if _directory_identity(dest) == old and not os.path.lexists(backup):
                            _sync_swap_directories(work)
                            _retire_receipt(receipt)
                            recovery_pending = False
                    except BaseException as restore_error:
                        error.add_note(f"Restoration failed: {restore_error}")
                raise
            promoted = True
            if recovery_pending or DIRECTORY_FSYNC:
                _sync_swap_directories(work)
            if recovery_pending:
                _retire_receipt(receipt)
                recovery_pending = False
            publication_settled = True
            shutil.rmtree(work)
    except BaseException as error:
        if promoted and not publication_settled:
            error.add_note(
                f"New bundle visible at {dest}. Publication durability is uncertain. "
                f"Inspect retained workspace {work} and any receipt at {receipt}."
            )
        elif promoted:
            error.add_note(
                f"New bundle installed at {dest}; leftover workspace {work} may be incomplete"
            )
        elif recovery_pending:
            error.add_note(f"Inspect {receipt} and any backup at {backup}. Workspace retained.")
        else:
            try:
                shutil.rmtree(work)
            except OSError as cleanup_error:
                error.add_note(f"Could not clean staging directory {work}: {cleanup_error}")
        raise


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--source",
        type=Path,
        default=None,
        help="Path to the built HTML docs (defaults to docs/_build/html).",
    )
    parser.add_argument(
        "--dest",
        type=Path,
        default=None,
        help="Destination directory (defaults to var/docs_bundle).",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    repo_root = Path(__file__).resolve().parents[1]
    source = args.source or (repo_root / "docs" / "_build" / "html")
    dest = args.dest or (repo_root / "var" / "docs_bundle")

    try:
        _prepare_destination(source, dest)
    except FileNotFoundError:
        if not source.exists():
            raise SystemExit(
                f"Docs build not found at {source}. Run `just docs-html` first."
            ) from None
        raise

    print(f"Offline docs copied to {dest}")


if __name__ == "__main__":
    main()
