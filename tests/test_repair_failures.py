import atexit
import json
import os
import shutil
import types
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from unittest import mock

from repair_support import call, close_server, load_server, temporary


class FailureCase(unittest.TestCase):
    def setUp(self):
        self.tmp = temporary()
        self.addCleanup(self.tmp.cleanup)
        self.s = load_server(self.tmp.name)
        self.addCleanup(close_server, self.s)
        atexit.unregister(self.s._stop_all_jobs)

    def snapshot(self, tree=False):
        s = self.s
        s.HIST_BLOBS.mkdir(parents=True, exist_ok=True)
        blob = s.HIST_BLOBS / "test-backup"
        target = s.WORK / "target"
        if tree:
            blob.mkdir()
            (blob / "restored.txt").write_bytes(b"backup")
            target.mkdir()
            (target / "current.txt").write_bytes(b"keep current")
        else:
            blob.write_bytes(b"backup")
            target.write_bytes(b"keep current")
        entry = {"op": "write", "snaps": [{"path": str(target), "state": "tree" if tree else "file",
                                           "blob": blob.name}]}
        return target, blob, entry


class UndoFailures(FailureCase):
    def test_file_restore_temp_collision_preserves_current_and_foreign_data(self):
        s = self.s
        target, _, entry = self.snapshot()
        # Both the old temp name and the new staging directory must be exclusive.
        conflict = target.with_name(".target.fixed.tmp")
        conflict.write_bytes(b"foreign temporary file")
        stage = target.with_name(".target.fixed.restore")
        stage.mkdir()
        (stage / "foreign.txt").write_bytes(b"foreign staging directory")
        with mock.patch.object(s.uuid, "uuid4", return_value=types.SimpleNamespace(hex="fixed")):
            with self.assertRaises(FileExistsError):
                s._restore(entry)
        self.assertEqual(target.read_bytes(), b"keep current")
        self.assertEqual(conflict.read_bytes(), b"foreign temporary file")
        self.assertEqual((stage / "foreign.txt").read_bytes(), b"foreign staging directory")

    def test_file_restore_replace_failure_keeps_original(self):
        s = self.s
        target, _, entry = self.snapshot()
        with mock.patch.object(s.os, "replace", side_effect=PermissionError("test-only")):
            with self.assertRaises(PermissionError):
                s._restore(entry)
        self.assertEqual(target.read_bytes(), b"keep current")
        self.assertEqual(list(s.WORK.glob(".target.*")), [])

    def test_tree_copy_failure_never_removes_current_folder(self):
        s = self.s
        target, _, entry = self.snapshot(tree=True)
        def failed_copy(source, destination, **kwargs):
            Path(destination).mkdir(exist_ok=True)
            (Path(destination) / "partial.txt").write_bytes(b"partial backup")
            raise shutil.Error("injected copy failure")
        with mock.patch.object(s.shutil, "copytree", side_effect=failed_copy):
            with self.assertRaises(shutil.Error):
                s._restore(entry)
        self.assertTrue(target.is_dir())
        self.assertEqual((target / "current.txt").read_bytes(), b"keep current")
        self.assertEqual(list(s.WORK.glob(".target.*")), [])

    def test_tree_install_failure_rolls_back_current_folder(self):
        s = self.s
        target, _, entry = self.snapshot(tree=True)
        original = s.os.replace
        def replace(source, destination):
            if Path(destination) == target and Path(source).name != "previous":
                raise PermissionError("injected install failure")
            return original(source, destination)
        with mock.patch.object(s.os, "replace", side_effect=replace):
            with self.assertRaises(PermissionError):
                s._restore(entry)
        self.assertEqual((target / "current.txt").read_bytes(), b"keep current")
        self.assertEqual(list(s.WORK.glob(".target.*")), [])

    def test_failed_rollback_retains_current_data_for_recovery(self):
        s = self.s
        target, _, entry = self.snapshot(tree=True)
        original = s.os.replace
        def replace(source, destination):
            if Path(destination) == target:
                raise PermissionError("injected install and rollback failure")
            return original(source, destination)
        with mock.patch.object(s.os, "replace", side_effect=replace):
            with self.assertRaises((OSError, RuntimeError)):
                s._restore(entry)
        preserved = list(s.WORK.glob(".target.*/previous/current.txt"))
        self.assertEqual(len(preserved), 1)
        self.assertEqual(preserved[0].read_bytes(), b"keep current")

    def test_successful_tree_restore_and_file_over_directory(self):
        s = self.s
        target, blob, entry = self.snapshot(tree=True)
        s._restore(entry)
        self.assertEqual((target / "restored.txt").read_bytes(), b"backup")
        self.assertFalse((target / "current.txt").exists())
        file_blob = s.HIST_BLOBS / "file-backup"
        file_blob.write_bytes(b"file backup")
        entry["snaps"][0].update(state="file", blob=file_blob.name)
        s._restore(entry)
        self.assertEqual(target.read_bytes(), b"file backup")
        self.assertTrue(blob.is_dir())
        self.assertEqual(list(s.WORK.glob(".target.*")), [])

    def test_snapshot_collision_does_not_overwrite_existing_backup(self):
        s = self.s
        target, blob, _ = self.snapshot()
        collision = s.HIST_BLOBS / "same_0"
        collision.write_bytes(b"older backup")
        with self.assertRaises(FileExistsError):
            s._snap(target, "same", 0)
        self.assertEqual(collision.read_bytes(), b"older backup")
        self.assertEqual(blob.read_bytes(), b"backup")


class TemporaryFiles(FailureCase):
    def test_zip_collision_never_overwrites_or_deletes_foreign_temp(self):
        s = self.s
        source = s.WORK / "source.txt"
        source.write_bytes(b"source")
        archive = s.WORK / "archive.zip"
        old = archive.with_name(".archive.zip.fixed1.tmp")
        new = archive.with_name(".archive.zip.fixed123.tmp")
        old.write_bytes(b"foreign old-name temp")
        new.write_bytes(b"foreign new-name temp")
        with mock.patch.object(s.uuid, "uuid4", return_value=types.SimpleNamespace(hex="fixed123")):
            with self.assertRaises(FileExistsError):
                call(s.make_zip, source=str(source), zip_path=str(archive))
        self.assertFalse(archive.exists())
        self.assertEqual(old.read_bytes(), b"foreign old-name temp")
        self.assertEqual(new.read_bytes(), b"foreign new-name temp")

    def test_zip_replace_failure_keeps_existing_archive_and_cleans_own_temp(self):
        s = self.s
        source = s.WORK / "source.txt"
        source.write_bytes(b"source")
        archive = s.WORK / "archive.zip"
        archive.write_bytes(b"keep archive")
        with mock.patch.object(s.os, "replace", side_effect=PermissionError("test-only")):
            with self.assertRaises(PermissionError):
                call(s.make_zip, source=str(source), zip_path=str(archive), overwrite=True)
        self.assertEqual(archive.read_bytes(), b"keep archive")
        self.assertEqual(list(s.WORK.glob(".archive.zip.*.tmp")), [])

    def test_dialog_collision_is_not_deleted_and_never_launches(self):
        s = self.s
        req = s.LOGS / "confirm_fixed.json"
        req.write_bytes(b"foreign approval request")
        with mock.patch.object(s.uuid, "uuid4", return_value=types.SimpleNamespace(hex="fixed")), \
                mock.patch.object(s, "run") as run:
            self.assertIsNone(s._dialog("test-only command", [], str(s.WORK), False))
            run.assert_not_called()
        self.assertEqual(req.read_bytes(), b"foreign approval request")

    def test_dialog_write_failure_cleans_only_owned_request(self):
        s = self.s
        with mock.patch.object(s.json, "dump", side_effect=OSError("test-only")), mock.patch.object(s, "run") as run:
            self.assertIsNone(s._dialog("test-only command", [], str(s.WORK), False))
            run.assert_not_called()
        self.assertEqual(list(s.LOGS.glob("confirm_*.json")), [])


class DownloadFailures(FailureCase):
    def client(self, chunks, headers=None, error=None):
        class Response:
            def raise_for_status(self):
                pass
            async def aiter_bytes(self, *args):
                for chunk in chunks:
                    yield chunk
                if error:
                    raise error
        response = Response()
        response.headers = headers or {}
        class Client:
            @asynccontextmanager
            async def stream(self, *args):
                yield response
        @asynccontextmanager
        async def client(*args):
            yield Client()
        return mock.patch.object(self.s, "_client", side_effect=client)

    def test_stream_failure_keeps_destination_and_cleans_owned_partial(self):
        s = self.s
        dest = s.WORK / "download.bin"
        dest.write_bytes(b"keep destination")
        with self.client([b"partial"], error=OSError("test-only")):
            with self.assertRaises(OSError):
                call(s.download_file, url="https://test.invalid/private", save_as=str(dest))
        self.assertEqual(dest.read_bytes(), b"keep destination")
        self.assertEqual(list(s.WORK.glob("download.bin.part_*")), [])

    def test_partial_collision_is_never_truncated_or_deleted(self):
        s = self.s
        dest = s.WORK / "download.bin"
        dest.write_bytes(b"keep destination")
        foreign = dest.with_name("download.bin.part_fixed")
        foreign.write_bytes(b"foreign partial")
        with self.client([b"replacement"]), mock.patch.object(s.uuid, "uuid4", return_value=types.SimpleNamespace(hex="fixed")):
            with self.assertRaises(FileExistsError):
                call(s.download_file, url="https://test.invalid/private", save_as=str(dest))
        self.assertEqual(dest.read_bytes(), b"keep destination")
        self.assertEqual(foreign.read_bytes(), b"foreign partial")

    def test_declared_and_streamed_limits_do_not_replace_original(self):
        s = self.s
        dest = s.WORK / "download.bin"
        dest.write_bytes(b"keep destination")
        with mock.patch.object(s, "MAX_DOWNLOAD_MB", 1):
            for chunks, headers in (([b"unused"], {"content-length": "1048577"}), ([b"x" * 1048577], {})):
                with self.subTest(headers=headers), self.client(chunks, headers):
                    with self.assertRaises(ValueError):
                        call(s.download_file, url="https://test.invalid/private", save_as=str(dest))
                self.assertEqual(dest.read_bytes(), b"keep destination")
                self.assertEqual(list(s.WORK.glob("download.bin.part_*")), [])

    def test_replace_failure_preserves_destination(self):
        s = self.s
        dest = s.WORK / "download.bin"
        dest.write_bytes(b"keep destination")
        with self.client([b"replacement"]), mock.patch.object(s.os, "replace", side_effect=PermissionError("test-only")):
            with self.assertRaises(PermissionError):
                call(s.download_file, url="https://test.invalid/private", save_as=str(dest))
        self.assertEqual(dest.read_bytes(), b"keep destination")
        self.assertEqual(list(s.WORK.glob("download.bin.part_*")), [])
