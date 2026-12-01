"""Synthetic filesystem and spawned-process contracts for the docs publisher."""

import io
import json
import multiprocessing
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase, mock

from filelock import FileLock, Timeout

from scripts import bundle_docs


def _write_sphinx_build(root, content):
    for name in (
        "index.html",
        "searchindex.js",
        "_static/styles/furo.css",
        "_static/scripts/furo.js",
        "_static/custom.css",
        "_static/mermaid-init.js",
    ):
        file = root / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(content, encoding="utf-8")


def _publish_worker(source, dest, messages, release):
    copytree = shutil.copytree
    source_path = Path(source).resolve()

    def paused_copy(tree, staging, *args, **kwargs):
        result = copytree(tree, staging, *args, **kwargs)
        if tree == source_path:
            messages.put(("copied", str(staging)))
            if not release.wait(15):
                raise TimeoutError("copy barrier timed out")
        return result

    try:
        with mock.patch.object(bundle_docs.shutil, "copytree", side_effect=paused_copy):
            bundle_docs._prepare_destination(Path(source), Path(dest))
        messages.put(("done", source))
    except BaseException as error:
        messages.put(("error", repr(error)))


def _interrupt_before_promotion(source, dest, ready, release):
    write_text, replace = Path.write_text, os.replace

    def pause_before_receipt(path, *args, **kwargs):
        if path.name == "recovery.json":
            ready.set()
            if not release.wait(15):
                raise TimeoutError("receipt barrier timed out")
        return write_text(path, *args, **kwargs)

    def interrupt_after_retirement(source, target):
        replace(source, target)
        if target.name == "backup":
            os._exit(23)

    with (
        mock.patch.object(Path, "write_text", autospec=True, side_effect=pause_before_receipt),
        mock.patch.object(bundle_docs.os, "replace", side_effect=interrupt_after_retirement),
    ):
        bundle_docs._prepare_destination(source, dest)


class BundleDocsTests(TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / "html"
        self.dest = self.root / "bundle"
        self.source.mkdir()
        self.dest.mkdir()
        _write_sphinx_build(self.source, "new")
        _write_sphinx_build(self.dest, "old")

    def assert_old(self):
        self.assertEqual((self.dest / "index.html").read_text(encoding="utf-8"), "old")

    def assert_no_staging(self):
        self.assertEqual(list(self.root.glob(".bundle-publish-*")), [])

    def test_partial_build_preserves_previous_bundle_until_rebuilt(self):
        manifest = self.dest / "bundle.json"
        manifest.write_text('{"generation": "old"}', encoding="utf-8")
        index = self.source / "index.html"
        stylesheet = Path("_static/styles/furo.css")
        for file, content in ((index, None), (self.source / stylesheet, "")):
            with self.subTest(file=file.name):
                if content is None:
                    file.unlink()
                else:
                    file.write_text(content, encoding="utf-8")
                with self.assertRaisesRegex(ValueError, r"Incomplete Sphinx build.*just docs-html"):
                    self._run_main()
                self.assert_old()
                self.assertEqual((self.dest / stylesheet).read_text(), "old")
                self.assertEqual(json.loads(manifest.read_text()), {"generation": "old"})
                self.assert_no_staging()
                file.write_text("new", encoding="utf-8")

        self._run_main()
        self.assertEqual((self.dest / "index.html").read_text(), "new")
        self.assertEqual((self.dest / stylesheet).read_text(), "new")
        self.assertEqual(json.loads(manifest.read_text())["source"], str(self.source.resolve()))
        self.assert_no_staging()

    def _interrupt_publication(self, rename_target):
        script = """
import os
import sys
from pathlib import Path
from scripts import bundle_docs

replace = os.replace

def crash_after_retirement(source, dest):
    replace(source, dest)
    if Path(dest).name == sys.argv[3]:
        os._exit(23)

bundle_docs.os.replace = crash_after_retirement
bundle_docs._prepare_destination(*map(Path, sys.argv[1:3]))
"""
        interrupted = subprocess.run(
            [sys.executable, "-c", script, str(self.source), str(self.dest), rename_target],
            timeout=20,
            check=False,
        )
        self.assertEqual(interrupted.returncode, 23)

    def test_retry_recovers_retired_bundle_before_validating_input(self):
        self._interrupt_publication("backup")
        self.assertFalse(self.dest.exists())
        (self.source / "index.html").unlink()

        with self.assertRaisesRegex(ValueError, "Incomplete Sphinx build"):
            self._run_main()
        self.assert_old()
        self.assertEqual(len(list(self.root.glob(".bundle-publish-*"))), 1)
        self.assertFalse((self.root / ".bundle.recovery.json").exists())

    def test_closed_stderr_does_not_interrupt_packaging_after_recovery(self):
        self._interrupt_publication("backup")
        receipt = self.root / ".bundle.recovery.json"
        (retained,) = self.root.glob(".bundle-publish-*")
        self.assertFalse(self.dest.exists())
        self.assertTrue(receipt.exists())
        copytree = shutil.copytree

        def copy_after_recovery(source, staging, *args, **kwargs):
            if source == self.source.resolve():
                self.assert_old()
                self.assertFalse(receipt.exists())
            return copytree(source, staging, *args, **kwargs)

        closed_stderr = io.StringIO()
        closed_stderr.close()
        with (
            mock.patch("sys.stderr", closed_stderr),
            mock.patch.object(bundle_docs.shutil, "copytree", side_effect=copy_after_recovery),
        ):
            self._run_main()

        self.assertEqual((self.dest / "index.html").read_text(), "new")
        self.assertFalse(receipt.exists())
        self.assertEqual(list(self.root.glob(".bundle-publish-*")), [retained])
        self.assertTrue((retained / "staging/index.html").is_file())
        self.assertFalse((retained / "backup").exists())

    def test_missing_source_waits_for_in_flight_publisher_before_recovery(self):
        ctx = multiprocessing.get_context("spawn")
        ready, release = ctx.Event(), ctx.Event()
        worker = ctx.Process(
            target=_interrupt_before_promotion, args=(self.source, self.dest, ready, release)
        )
        missing = self.root / "missing"
        receipt = self.root / ".bundle.recovery.json"
        resolve = Path.resolve

        def finish_interruption():
            release.set()
            worker.join(timeout=15)
            self.assertEqual(worker.exitcode, 23)
            self.assertTrue(receipt.is_file())
            self.assertFalse(self.dest.exists())

        def lock_after_interruption(path, **kwargs):
            with self.assertRaises(Timeout), FileLock(path, timeout=0):
                self.fail("publisher must still hold its lock before writing the receipt")
            finish_interruption()
            return FileLock(path, **kwargs)

        def resolve_source(path, **kwargs):
            if path == missing and kwargs.get("strict") and not release.is_set():
                finish_interruption()
            return resolve(path, **kwargs)

        worker.start()
        try:
            self.assertTrue(ready.wait(15))
            self.assertFalse(receipt.exists())
            with (
                mock.patch.object(bundle_docs, "FileLock", side_effect=lock_after_interruption),
                mock.patch.object(Path, "resolve", autospec=True, side_effect=resolve_source),
                self.assertRaises(FileNotFoundError),
            ):
                bundle_docs._prepare_destination(missing, self.dest)
            self.assert_old()
            self.assertFalse(receipt.exists())
        finally:
            release.set()
            if worker.is_alive():
                worker.terminate()
            worker.join(timeout=5)

    def test_retry_refuses_oversized_receipt(self):
        self._interrupt_publication("backup")
        receipt = self.root / ".bundle.recovery.json"
        original = receipt.read_bytes()
        receipt.write_bytes(original + b" " * 8192)

        with self.assertRaisesRegex(ValueError, "Recovery receipt exceeds") as caught:
            self._run_main()

        self.assertLess(len(str(caught.exception)), 200)
        self.assertFalse(self.dest.exists())
        backup = next(self.root.glob(".bundle-publish-*/backup"))
        self.assertEqual((backup / "index.html").read_text(), "old")
        self.assertEqual(receipt.read_bytes(), original + b" " * 8192)

    def test_retry_refuses_receipt_replaced_during_read(self):
        self._interrupt_publication("backup")
        receipt = self.root / ".bundle.recovery.json"
        replacement = self.root / "replacement.json"
        replacement.write_bytes(receipt.read_bytes())
        replacement_inode = replacement.stat().st_ino
        read = os.read

        def exchange_after_read(fd, count):
            data = read(fd, count)
            os.replace(replacement, receipt)
            return data

        with mock.patch.object(bundle_docs.os, "read", side_effect=exchange_after_read):
            with self.assertRaisesRegex(ValueError, "Recovery receipt changed") as caught:
                self._run_main()

        self.assertLess(len(str(caught.exception)), 200)
        self.assertFalse(self.dest.exists())
        backup = next(self.root.glob(".bundle-publish-*/backup"))
        self.assertEqual((backup / "index.html").read_text(), "old")
        self.assertEqual(receipt.stat().st_ino, replacement_inode)

    def test_retry_keeps_promoted_bundle_and_backup_after_interruption(self):
        self._interrupt_publication(self.dest.name)
        (self.source / "index.html").unlink()

        with self.assertRaisesRegex(ValueError, "Incomplete Sphinx build"):
            self._run_main()
        self.assertEqual((self.dest / "index.html").read_text(), "new")
        backup = next(self.root.glob(".bundle-publish-*/backup"))
        self.assertEqual((backup / "index.html").read_text(), "old")
        self.assertFalse((self.root / ".bundle.recovery.json").exists())

    def test_retry_preserves_ambiguous_recovery_copies(self):
        self._interrupt_publication("backup")
        _write_sphinx_build(self.dest, "unrelated")

        with self.assertRaisesRegex(ValueError, "Unexpected bundle or backup"):
            self._run_main()
        self.assertEqual((self.dest / "index.html").read_text(), "unrelated")
        backup = next(self.root.glob(".bundle-publish-*/backup"))
        self.assertEqual((backup / "index.html").read_text(), "old")
        self.assertTrue((self.root / ".bundle.recovery.json").is_file())

    def test_copy_failure_preserves_live_and_unowned_paths(self):
        legacy = [self.root / ".bundle.tmp", self.root / ".bundle.old"]
        for path in legacy:
            path.mkdir()
            (path / "sentinel").write_text("keep", encoding="utf-8")

        def fail_copy(source, staging):
            staging.mkdir()
            raise OSError("copy failed")

        with mock.patch.object(bundle_docs.shutil, "copytree", side_effect=fail_copy):
            with self.assertRaisesRegex(OSError, "copy failed"):
                bundle_docs._prepare_destination(self.source, self.dest)
        self.assert_old()
        self.assert_no_staging()
        for path in legacy:
            self.assertEqual((path / "sentinel").read_text(encoding="utf-8"), "keep")

    def test_invalid_intent_writes_never_move_live_bundle(self):
        receipt = self.root / ".bundle.recovery.json"
        old_inode = self.dest.stat().st_ino
        write_text = Path.write_text

        for failure in ("short count", "truncated receipt", "wrong identity"):
            with self.subTest(failure=failure):

                def write_intent(path, data, *args, **kwargs):
                    if path.name != "recovery.json":
                        return write_text(path, data, *args, **kwargs)
                    if failure == "short count":
                        return write_text(path, data[:-1], *args, **kwargs)
                    if failure == "truncated receipt":
                        write_text(path, data[:-1], *args, **kwargs)
                        return len(data)
                    payload = json.loads(data)
                    payload[2][1] ^= 1
                    return write_text(path, json.dumps(payload), *args, **kwargs)

                with (
                    mock.patch.object(Path, "write_text", autospec=True, side_effect=write_intent),
                    mock.patch.object(bundle_docs.os, "replace", wraps=os.replace) as replace,
                    self.assertRaisesRegex(ValueError, "recovery (intent|receipt)"),
                ):
                    self._run_main()

                replace.assert_not_called()
                self.assert_old()
                self.assertEqual(self.dest.stat().st_ino, old_inode)
                self.assertFalse(receipt.exists())
                self.assert_no_staging()

        self._run_main()
        self.assertEqual((self.dest / "index.html").read_text(), "new")
        self.assertFalse(receipt.exists())
        self.assert_no_staging()

    def test_syncs_receipt_and_swap_before_retiring_recovery_data(self):
        events = []
        parent_inode = self.root.stat().st_ino
        fsync, rename, replace, unlink = os.fsync, os.rename, os.replace, Path.unlink

        def record_sync(fd):
            info = os.fstat(fd)
            if stat.S_ISREG(info.st_mode):
                events.append("sync receipt")
            else:
                events.append("sync parent" if info.st_ino == parent_inode else "sync work")
            return fsync(fd)

        def record_rename(source, target):
            events.append("publish receipt")
            return rename(source, target)

        def record_replace(source, target):
            events.append(f"move to {target.name}")
            return replace(source, target)

        def record_unlink(path, *args, **kwargs):
            events.append("unlink receipt")
            return unlink(path, *args, **kwargs)

        def record_tree(root):
            events.append(f"sync {root.name} tree")

        with (
            mock.patch.object(bundle_docs, "_sync_tree", side_effect=record_tree),
            mock.patch.object(bundle_docs.os, "fsync", side_effect=record_sync),
            mock.patch.object(bundle_docs.os, "rename", side_effect=record_rename),
            mock.patch.object(bundle_docs.os, "replace", side_effect=record_replace),
            mock.patch.object(Path, "unlink", autospec=True, side_effect=record_unlink),
        ):
            self._run_main()

        self.assertEqual(
            events,
            [
                "sync staging tree",
                "sync receipt",
                "sync parent",
                "publish receipt",
                "sync parent",
                "move to backup",
                "move to bundle",
                "sync work",
                "sync parent",
                "unlink receipt",
                "sync parent",
            ],
        )

    def test_sync_failures_preserve_complete_bundles(self):
        fsync = os.fsync
        for failed_call in range(1, 7):
            with self.subTest(failed_call=failed_call), tempfile.TemporaryDirectory() as path:
                parent = Path(path).resolve()
                dest = parent / "bundle"
                receipt = parent / ".bundle.recovery.json"
                _write_sphinx_build(dest, "old")
                calls = 0
                error = OSError("sync failed")

                def fail_sync(fd):
                    nonlocal calls
                    calls += 1
                    if calls == failed_call:
                        raise error
                    return fsync(fd)

                with (
                    mock.patch.object(bundle_docs, "_sync_tree"),
                    mock.patch.object(bundle_docs.os, "fsync", side_effect=fail_sync),
                    self.assertRaises(OSError) as caught,
                ):
                    bundle_docs._prepare_destination(self.source, dest)
                self.assertIs(caught.exception, error)
                self.assertEqual(receipt.exists(), failed_call in (3, 4, 5))
                backups = list(parent.glob(".bundle-publish-*/backup"))
                self.assertEqual(len(backups), int(failed_call >= 4))
                if backups:
                    for member in bundle_docs.REQUIRED_HTML_FILES:
                        self.assertEqual((backups[0] / member).read_text(), "old")
                if failed_call <= 2:
                    self.assertEqual(list(parent.glob(".bundle-publish-*")), [])
                with self.assertRaises(FileNotFoundError):
                    bundle_docs._prepare_destination(parent / "missing", dest)
                self.assertFalse(receipt.exists())
                for member in bundle_docs.REQUIRED_HTML_FILES:
                    self.assertEqual(
                        (dest / member).read_text(), "old" if failed_call <= 3 else "new"
                    )

    def test_syncs_every_staged_member_before_publishing_receipt(self):
        synced = []
        fsync = os.fsync
        receipt = self.root / ".bundle.recovery.json"

        def record_sync(fd):
            info = os.fstat(fd)
            if stat.S_ISREG(info.st_mode) and not receipt.exists():
                synced.append((info.st_dev, info.st_ino))
            return fsync(fd)

        with mock.patch.object(bundle_docs.os, "fsync", side_effect=record_sync):
            self._run_main()

        for member in (*bundle_docs.REQUIRED_HTML_FILES, "bundle.json"):
            info = (self.dest / member).stat()
            self.assertIn((info.st_dev, info.st_ino), synced)

    def test_staged_tree_sync_failure_keeps_live_and_leaves_no_receipt(self):
        receipt = self.root / ".bundle.recovery.json"
        old_inode = self.dest.stat().st_ino
        for platform, patch in (
            ("posix", mock.patch.object(bundle_docs.os, "fsync", side_effect=OSError("no sync"))),
            ("nt", mock.patch.object(bundle_docs, "DIRECTORY_FSYNC", False)),
        ):
            with self.subTest(platform=platform):
                with patch, self.assertRaises(OSError):
                    self._run_main()
                self.assert_old()
                self.assertEqual(self.dest.stat().st_ino, old_inode)
                self.assertFalse(receipt.exists())
                self.assert_no_staging()
        self._run_main()
        self.assertEqual((self.dest / "index.html").read_text(), "new")

    def test_inaccessible_staged_subtree_keeps_live_and_leaves_no_receipt(self):
        nested = Path("_static/extra/nested")
        (self.source / nested).mkdir(parents=True)
        (self.source / nested / "asset.js").write_text("new", encoding="utf-8")
        receipt = self.root / ".bundle.recovery.json"
        old_inode = self.dest.stat().st_ino
        scandir = os.scandir
        error = PermissionError("Cannot scan staged subtree")

        def scan(path):
            if not isinstance(path, int) and Path(path).parts[-4:] == ("staging", *nested.parts):
                raise error
            return scandir(path)

        with (
            mock.patch.object(bundle_docs.os, "scandir", side_effect=scan),
            mock.patch.object(bundle_docs.os, "rename", wraps=os.rename) as rename,
            self.assertRaises(PermissionError) as caught,
        ):
            self._run_main()

        self.assertIs(caught.exception, error)
        rename.assert_not_called()
        self.assert_old()
        self.assertEqual(self.dest.stat().st_ino, old_inode)
        self.assertFalse(receipt.exists())
        self.assert_no_staging()

    def test_first_install_staging_sync_failure_leaves_destination_absent(self):
        shutil.rmtree(self.dest)
        fsync = os.fsync
        error = OSError("staged file sync failed")

        def fail_file_sync(fd):
            if stat.S_ISREG(os.fstat(fd).st_mode):
                raise error
            return fsync(fd)

        with (
            mock.patch.object(bundle_docs.os, "fsync", side_effect=fail_file_sync),
            self.assertRaises(OSError) as caught,
        ):
            self._run_main()

        self.assertIs(caught.exception, error)
        self.assertFalse(self.dest.exists())
        self.assertFalse((self.root / ".bundle.recovery.json").exists())
        self.assert_no_staging()

    def test_first_install_parent_sync_failure_reports_visible_bundle(self):
        shutil.rmtree(self.dest)
        sync_directory = bundle_docs._sync_directory
        error = OSError("destination parent sync failed")

        def fail_parent_sync(path):
            if path == self.dest.resolve().parent and self.dest.exists():
                raise error
            return sync_directory(path)

        with (
            mock.patch.object(bundle_docs, "_sync_directory", side_effect=fail_parent_sync),
            self.assertRaises(OSError) as caught,
        ):
            self._run_main()

        self.assertIs(caught.exception, error)
        self.assertIn("Publication durability is uncertain", " ".join(error.__notes__))
        self.assertIn(str(self.dest.resolve()), " ".join(error.__notes__))
        for member in bundle_docs.REQUIRED_HTML_FILES:
            self.assertEqual((self.dest / member).read_text(), "new")
        manifest = json.loads((self.dest / "bundle.json").read_text())
        self.assertEqual(manifest["source"], str(self.source.resolve()))
        self.assertFalse((self.root / ".bundle.recovery.json").exists())
        self.assertEqual(len(list(self.root.glob(".bundle-publish-*"))), 1)

    def test_first_install_without_directory_fsync_still_publishes(self):
        shutil.rmtree(self.dest)
        with (
            mock.patch.object(bundle_docs, "DIRECTORY_FSYNC", False),
            mock.patch.object(bundle_docs, "_sync_directory") as sync,
        ):
            self._run_main()

        sync.assert_not_called()
        self.assertEqual((self.dest / "index.html").read_text(), "new")
        self.assertFalse((self.root / ".bundle.recovery.json").exists())
        self.assert_no_staging()

    def test_recovery_sync_failure_keeps_receipt_after_restoring_old_bundle(self):
        self._interrupt_publication("backup")
        receipt = self.root / ".bundle.recovery.json"
        error = OSError("recovery sync failed")

        with mock.patch.object(bundle_docs.os, "fsync", side_effect=error):
            with self.assertRaises(OSError) as caught:
                bundle_docs._prepare_destination(self.root / "missing", self.dest)
        self.assertIs(caught.exception, error)
        self.assert_old()
        self.assertTrue(receipt.is_file())

        with self.assertRaises(FileNotFoundError):
            bundle_docs._prepare_destination(self.root / "missing", self.dest)
        self.assert_old()
        self.assertFalse(receipt.exists())

    def test_swap_failures_restore_old_or_report_recovery(self):
        for failures in ({1}, {2}, {2, 3}):
            with self.subTest(failures=failures):
                calls = []
                replace = os.replace
                original = OSError("original swap failure")

                def fail_replace(source, dest):
                    calls.append((source, dest))
                    if len(calls) in failures:
                        raise original if len(calls) < 3 else OSError("restore failed")
                    return replace(source, dest)

                with mock.patch.object(bundle_docs.os, "replace", side_effect=fail_replace):
                    with self.assertRaises(OSError) as caught:
                        bundle_docs._prepare_destination(self.source, self.dest)
                self.assertIs(caught.exception, original)
                self.assertEqual(len(calls), 1 if failures == {1} else 3)
                if failures == {2, 3}:
                    backup = next(self.root.glob(".bundle-publish-*/backup"))
                    self.assertFalse(self.dest.exists())
                    self.assertEqual((backup / "index.html").read_text(), "old")
                    self.assertIn(str(backup), " ".join(caught.exception.__notes__))
                    self.assertIn("restore failed", " ".join(caught.exception.__notes__))
                else:
                    self.assert_old()
                    self.assert_no_staging()

    def test_lock_timeout_and_interruption_preserve_live(self):
        lock_path = self.root / ".bundle.lock"
        with FileLock(lock_path):
            with mock.patch.object(
                bundle_docs, "FileLock", side_effect=lambda path, **kw: FileLock(path, timeout=0)
            ):
                with self.assertRaises(Timeout):
                    bundle_docs._prepare_destination(self.source, self.dest)
        self.assert_old()
        self.assert_no_staging()
        with mock.patch.object(bundle_docs, "FileLock", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                bundle_docs._prepare_destination(self.source, self.dest)
        self.assert_old()
        self.assert_no_staging()

    def test_interruption_during_promotion_restores_live(self):
        replace = os.replace

        def interrupt(source, dest):
            if Path(source).name == "staging":
                raise KeyboardInterrupt
            return replace(source, dest)

        with mock.patch.object(bundle_docs.os, "replace", side_effect=interrupt):
            with self.assertRaises(KeyboardInterrupt):
                bundle_docs._prepare_destination(self.source, self.dest)
        self.assert_old()
        self.assert_no_staging()

    def test_cleanup_failure_does_not_offer_incomplete_backup_for_recovery(self):
        error = OSError("cleanup failed")

        def fail_cleanup(work):
            (work / "backup" / "index.html").unlink()
            raise error

        with mock.patch.object(bundle_docs.shutil, "rmtree", side_effect=fail_cleanup):
            with self.assertRaises(OSError) as caught:
                bundle_docs._prepare_destination(self.source, self.dest)
        self.assertIs(caught.exception, error)
        self.assertEqual((self.dest / "index.html").read_text(), "new")
        notes = " ".join(error.__notes__)
        self.assertIn("New bundle installed", notes)
        self.assertIn("may be incomplete", notes)
        self.assertNotIn("Recovery copy", notes)

    def test_two_spawned_publishers_own_distinct_generations(self):
        other = self.root / "other-html"
        other.mkdir()
        _write_sphinx_build(other, "other")
        for source in (self.source, other):
            (source / "asset.txt").write_text((source / "index.html").read_text())
        ctx = multiprocessing.get_context("spawn")
        messages = ctx.Queue()
        release = ctx.Event()
        workers = [
            ctx.Process(
                target=_publish_worker, args=(str(source), str(self.dest), messages, release)
            )
            for source in (self.source, other)
        ]
        try:
            for worker in workers:
                worker.start()
            copied = [messages.get(timeout=20), messages.get(timeout=20)]
            self.assertEqual([item[0] for item in copied], ["copied", "copied"], copied)
            self.assertNotEqual(copied[0][1], copied[1][1])
            for _, path in copied:
                self.assertTrue((Path(path) / "index.html").is_file())
            self.assert_old()
            release.set()
            done = [messages.get(timeout=20), messages.get(timeout=20)]
            self.assertEqual([item[0] for item in done], ["done", "done"], done)
            for worker in workers:
                worker.join(timeout=20)
                self.assertEqual(worker.exitcode, 0)
        finally:
            release.set()
            for worker in workers:
                if worker.is_alive():
                    worker.terminate()
                worker.join(timeout=5)
            messages.close()
            messages.join_thread()
        content = (self.dest / "index.html").read_text()
        self.assertIn(content, {"new", "other"})
        self.assertEqual((self.dest / "asset.txt").read_text(), content)
        winning_source = self.source if content == "new" else other
        self.assertEqual(
            json.loads((self.dest / "bundle.json").read_text())["source"],
            str(winning_source.resolve()),
        )
        self.assert_no_staging()

    def _assert_refused(self, source, dest, error=ValueError):
        destination = dest.resolve()
        lock = destination.with_name(f".{destination.name}.lock").relative_to(self.root.resolve())
        before = {
            p.relative_to(self.root): p.read_bytes() if os.path.isfile(p) else None
            for p in self.root.rglob("*")
        }
        with (
            mock.patch.object(bundle_docs.shutil, "copytree") as copy,
            mock.patch.object(bundle_docs.os, "replace") as replace,
            mock.patch.object(bundle_docs.shutil, "rmtree") as cleanup,
            mock.patch.object(bundle_docs.tempfile, "mkdtemp") as staging,
        ):
            with self.assertRaises(error):
                bundle_docs._prepare_destination(source, dest)
            copy.assert_not_called()
            replace.assert_not_called()
            cleanup.assert_not_called()
            staging.assert_not_called()
        after = {
            p.relative_to(self.root): p.read_bytes() if os.path.isfile(p) else None
            for p in self.root.rglob("*")
        }
        if lock not in before and lock in after:
            self.assertEqual(after.pop(lock), b"")
        self.assertEqual(after, before)

    def test_overlapping_trees_refused_before_staging(self):
        nested_source = self.dest / "source"
        nested_source.mkdir()
        (nested_source / "sentinel").write_text("keep", encoding="utf-8")
        for source, dest in (
            (self.source, self.source),
            (nested_source, self.dest),
            (self.source, self.source / "nested"),
            (self.source, self.source / "missing" / "nested"),
        ):
            with self.subTest(source=source, dest=dest):
                self._assert_refused(source, dest)

    def test_case_alias_identity_refused_on_any_filesystem(self):
        source = self.root / "logical" / "html"
        alias = self.root / "logical" / "HTML"
        source.mkdir(parents=True)
        (self.source / "child").mkdir()
        stat = Path.stat
        exists = Path.exists
        is_dir = Path.is_dir

        def physical_path(path):
            for spelling in (source, alias):
                if path == spelling or spelling in path.parents:
                    return self.source / path.relative_to(spelling)
            return path

        def case_alias_stat(path, *args, **kwargs):
            return stat(physical_path(path), *args, **kwargs)

        # Model a filesystem where realpath preserves spelling but stat reports
        # the same identity for case aliases. No host case-sensitivity required.
        with (
            mock.patch.object(Path, "resolve", autospec=True, side_effect=lambda path, **kw: path),
            mock.patch.object(Path, "stat", autospec=True, side_effect=case_alias_stat),
            mock.patch.object(
                Path, "exists", autospec=True, side_effect=lambda path: exists(physical_path(path))
            ),
            mock.patch.object(
                Path, "is_dir", autospec=True, side_effect=lambda path: is_dir(physical_path(path))
            ),
        ):
            for tree, dest in (
                (source, alias),
                (source, alias / "missing" / "nested"),
                (source / "child", alias),
                (alias, source / "nested"),
            ):
                with self.subTest(source=tree, dest=dest):
                    self._assert_refused(tree, dest)

    def test_resolved_aliases_refused(self):
        # Simulate directory-symlink resolution without requiring symlink privileges.
        alias = self.root / "alias"
        resolve = Path.resolve

        def resolve_alias(path, *args, **kwargs):
            return self.dest.resolve() if path == alias else resolve(path, *args, **kwargs)

        with mock.patch.object(Path, "resolve", autospec=True, side_effect=resolve_alias):
            self._assert_refused(alias, self.dest)
            self._assert_refused(self.dest, alias)

    def test_source_must_be_real_directory(self):
        self._assert_refused(self.root / "missing", self.dest, FileNotFoundError)
        self._assert_refused(self.source / "index.html", self.dest, NotADirectoryError)

    def _run_main(self, dest=None):
        args = SimpleNamespace(source=self.source, dest=dest or self.dest)
        with (
            mock.patch.object(bundle_docs, "parse_args", return_value=args),
            mock.patch("sys.stdout", new_callable=io.StringIO),
        ):
            bundle_docs.main()

    def test_manifest_failures_leave_old_generation_paired(self):
        (self.dest / "bundle.json").write_text('{"generation": "old"}', encoding="utf-8")
        write_text = Path.write_text
        for failure in ("serialize", "write"):
            with self.subTest(failure=failure):
                error = OSError(f"{failure} failed")

                def fail_write(path, *args, **kwargs):
                    if path.name == "bundle.json":
                        # Model a partial write, not just failure before opening.
                        write_text(path, "partial", encoding="utf-8")
                        raise error
                    return write_text(path, *args, **kwargs)

                patcher = (
                    mock.patch.object(bundle_docs.json, "dumps", side_effect=error)
                    if failure == "serialize"
                    else mock.patch.object(
                        Path, "write_text", autospec=True, side_effect=fail_write
                    )
                )
                with patcher as injected:
                    with self.assertRaises(OSError) as caught:
                        self._run_main()
                self.assertIs(caught.exception, error)
                injected.assert_called_once()
                self.assert_old()
                self.assertEqual(
                    json.loads((self.dest / "bundle.json").read_text()), {"generation": "old"}
                )
                self.assert_no_staging()

    def test_short_manifest_write_preserves_live_bundle_and_recovery_receipt(self):
        manifest = self.dest / "bundle.json"
        manifest.write_text('{"generation": "old"}', encoding="utf-8")
        # A concurrent publisher can leave a receipt after the initial recovery check.
        work = self.root / ".bundle-publish-interrupted"
        replacement = work / "staging"
        _write_sphinx_build(replacement, "interrupted")
        receipt = self.root / ".bundle.recovery.json"
        payload = json.dumps(
            [
                work.name,
                bundle_docs._directory_identity(self.dest),
                bundle_docs._directory_identity(replacement),
            ]
        )
        write_text = Path.write_text

        def short_write(path, data, *args, **kwargs):
            if path.name == "bundle.json":
                write_text(receipt, payload, encoding="utf-8")
                data = data[:-1]
            return write_text(path, data, *args, **kwargs)

        with (
            mock.patch.object(Path, "write_text", autospec=True, side_effect=short_write),
            mock.patch.object(bundle_docs, "_sync_tree", wraps=bundle_docs._sync_tree) as sync,
            self.assertRaisesRegex(ValueError, "Incomplete offline docs manifest write"),
        ):
            self._run_main()

        sync.assert_not_called()
        self.assert_old()
        self.assertEqual(json.loads(manifest.read_text()), {"generation": "old"})
        self.assertEqual(receipt.read_text(), payload)
        self.assertEqual((replacement / "index.html").read_text(), "interrupted")
        self.assertEqual(list(self.root.glob(".bundle-publish-*")), [work])

    def test_custom_destination_publishes_html_and_manifest_together(self):
        dest = (self.root / "custom" / "offline").resolve()
        replace = os.replace
        promotions = []

        def promote(source, target):
            if Path(target) == dest:
                promotions.append(source)
                self.assertEqual((Path(source) / "index.html").read_text(), "new")
                manifest = json.loads((Path(source) / "bundle.json").read_text())
                self.assertEqual(manifest["source"], str(self.source.resolve()))
                self.assertTrue(manifest["generated_at"].endswith("+00:00"))
            return replace(source, target)

        with mock.patch.object(bundle_docs.os, "replace", side_effect=promote):
            self._run_main(dest=dest)
        self.assertEqual(len(promotions), 1)
        self.assertEqual((dest / "index.html").read_text(), "new")
        self.assertEqual(
            json.loads((dest / "bundle.json").read_text())["source"], str(self.source.resolve())
        )
