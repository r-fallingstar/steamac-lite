#!/usr/bin/env python3
"""VRChat photo export: copy boundaries, duplicates, repeats and the request/result states."""
import importlib.machinery
import importlib.util
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import uuid

ROOT = Path(__file__).resolve().parents[2]
loader = importlib.machinery.SourceFileLoader("vrchat_photos", str(ROOT/"guest/layer/usr/lib/steamac/vrchat-photos"))
spec = importlib.util.spec_from_loader(loader.name, loader)
m = importlib.util.module_from_spec(spec)
loader.exec_module(m)


class PhotoExportTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        m.SHARE, m.STEAM, m.STEAMOS_PICTURES = self.base/"Mac", self.base/"Steam", self.base/"Pictures/VRChat"
        m.SHARE.mkdir()
        self.proton = m.STEAM/m.PROTON_PICTURES
        self.reports = []

    def photo(self, path, content):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def export(self):
        return m.export(lambda *state: self.reports.append(state))

    def watcher(self):
        mount = patch.object(m.Path, "is_mount", return_value=True)
        mount.start()
        self.addCleanup(mount.stop)
        watcher = m.PhotoWatcher()
        watcher.poll()
        return watcher

    def mac_files(self):
        return {str(p.relative_to(m.SHARE)): p.read_bytes() for p in sorted(m.SHARE.rglob("*")) if p.is_file()}

    def test_copies_default_and_fallback_folders_with_month_folders(self):
        library = self.base/"SD"
        (m.STEAM/"steamapps").mkdir(parents=True)
        (m.STEAM/"steamapps/libraryfolders.vdf").write_text(
            f'"libraryfolders" {{ "0" {{ "path" "{m.STEAM}" }} "1" {{ "path" "{library}" }} }}')
        first = self.photo(self.proton/"2026-11/VRChat_a.png", b"proton")
        self.photo(self.proton/"loose.jpg", b"loose")
        self.photo(library/m.PROTON_PICTURES/"2026-10/VRChat_b.png", b"second library")
        self.photo(m.STEAMOS_PICTURES/"2026-09/VRChat_c.jpeg", b"pictures")
        before = first.stat()
        self.assertEqual(self.export(), (4, 4, 0))
        self.assertEqual(self.mac_files(), {"2026-11/VRChat_a.png": b"proton", "loose.jpg": b"loose",
                                            "2026-10/VRChat_b.png": b"second library",
                                            "2026-09/VRChat_c.jpeg": b"pictures"})
        # Photos in SteamOS are only read; copies keep their modification time.
        self.assertEqual((first.read_bytes(), first.stat().st_mtime_ns), (b"proton", before.st_mtime_ns))
        self.assertEqual((m.SHARE/"2026-11/VRChat_a.png").stat().st_mtime_ns, before.st_mtime_ns)

    def test_repeat_export_copies_nothing_twice(self):
        self.photo(self.proton/"2026-11/a.png", b"a")
        self.assertEqual(self.export(), (1, 1, 0))
        self.assertEqual(self.export(), (1, 0, 0))
        self.assertEqual(self.mac_files(), {"2026-11/a.png": b"a"})

    def test_same_size_and_time_with_different_bytes_is_kept_beside(self):
        source = self.photo(self.proton/"2026-11/a.png", b"new photo")
        existing = self.photo(m.SHARE/"2026-11/a.png", b"old photo")
        stamp = source.stat().st_mtime_ns
        os.utime(existing, ns=(stamp, stamp))
        self.assertEqual(existing.stat().st_size, source.stat().st_size)
        self.assertEqual(self.export(), (1, 1, 0))
        self.assertEqual(self.mac_files(), {"2026-11/a.png": b"old photo", "2026-11/a (2).png": b"new photo"})
        # The next export recognizes the copy by its bytes and leaves both files.
        self.assertEqual(self.export(), (1, 0, 0))
        self.assertEqual(len(self.mac_files()), 2)

    def test_photo_changed_after_a_comparison_is_compared_again(self):
        source = self.photo(self.proton/"a.png", b"first")
        self.export()
        stamp = source.stat().st_mtime_ns
        source.write_bytes(b"other")
        os.utime(source, ns=(stamp, stamp))
        self.assertEqual(self.export(), (1, 1, 0))
        self.assertEqual(self.mac_files(), {"a.png": b"first", "a (2).png": b"other"})

    def test_same_name_in_two_folders_and_edited_mac_copy_are_kept(self):
        self.photo(self.proton/"2026-11/same.png", b"proton")
        self.photo(m.STEAMOS_PICTURES/"2026-11/same.png", b"pictures")
        self.assertEqual(self.export(), (2, 2, 0))
        (m.SHARE/"2026-11/same.png").write_bytes(b"edited on the Mac")
        self.assertEqual(self.export(), (2, 1, 0))
        self.assertEqual(self.mac_files(), {"2026-11/same.png": b"edited on the Mac",
                                            "2026-11/same (2).png": b"pictures",
                                            "2026-11/same (3).png": b"proton"})

    def test_only_photos_in_the_folder_and_its_month_folders_are_read(self):
        outside = self.photo(self.base/"private/secret.png", b"secret")
        self.photo(self.proton/"2026-11/keep.png", b"keep")
        (self.proton/"2026-11/link.png").symlink_to(outside)
        (self.proton/"2026-12").symlink_to(outside.parent, target_is_directory=True)
        self.photo(self.proton/"2026-11/.hidden.png", b"hidden")
        self.photo(self.proton/"2026-11/notes.txt", b"text")
        self.photo(self.proton/"2026-11/deeper/nested.png", b"nested")
        self.photo(self.proton/"Prints/print.png", b"print")
        self.photo(self.proton/"2026-13/bad-month.png", b"bad month")
        self.assertEqual(self.export(), (1, 1, 0))
        self.assertEqual(self.mac_files(), {"2026-11/keep.png": b"keep"})

    def test_a_folder_that_resolves_into_the_mac_share_is_skipped(self):
        self.photo(m.SHARE/"2026-11/a.png", b"a")
        m.STEAMOS_PICTURES.parent.mkdir(parents=True)
        m.STEAMOS_PICTURES.symlink_to(m.SHARE, target_is_directory=True)
        self.assertEqual(m.photo_folders(), [self.proton])
        self.assertEqual(self.export(), (0, 0, 0))

    def test_symlinks_on_the_mac_side_are_never_followed(self):
        outside = self.photo(self.base/"outside/a.png", b"outside")
        self.photo(self.proton/"a.png", b"photo")
        (m.SHARE/"a.png").symlink_to(outside)
        self.photo(self.proton/"2026-11/b.png", b"b")
        (m.SHARE/"2026-11").symlink_to(outside.parent, target_is_directory=True)
        self.assertEqual(self.export(), (2, 1, 1))
        self.assertEqual((m.SHARE/"a (2).png").read_bytes(), b"photo")
        self.assertEqual(sorted(p.name for p in outside.parent.iterdir()), ["a.png"])
        self.assertEqual(outside.read_bytes(), b"outside")

    def test_stale_partial_copies_are_removed(self):
        self.photo(self.proton/"a.png", b"a")
        partial = self.photo(m.SHARE/(m.COPY_PREFIX + "partial"), b"partial")
        # An old modification time alone (a copy in progress has the photo's) is not stale.
        os.utime(partial, (0, 0))
        self.export()
        self.assertTrue(partial.exists())
        later = time.time() + m.STALE_COPY_SECONDS + 1
        with patch.object(m.time, "time", return_value=later):
            self.export()
        self.assertFalse(partial.exists())
        self.assertEqual((m.SHARE/"a.png").read_bytes(), b"a")

    def test_requests_are_claimed_once_and_malformed_ones_discarded(self):
        request = m.SHARE/".steamac-request-test"
        nonce = uuid.uuid4()
        request.write_text(str(nonce))
        self.assertEqual(m.take_request(request), nonce)
        self.assertEqual(sorted(p.name for p in m.SHARE.iterdir()), [])
        self.assertIsNone(m.take_request(request))
        request.write_text("not a uuid")
        self.assertIsNone(m.take_request(request))
        target = self.photo(self.base/"elsewhere", str(uuid.uuid4()).encode())
        request.symlink_to(target)
        self.assertIsNone(m.take_request(request))
        self.assertTrue(target.exists())
        self.assertEqual(sorted(p.name for p in m.SHARE.iterdir()), [])

    def result_after_answer(self):
        result = m.SHARE/".steamac-result-test"
        nonce = uuid.uuid4()
        m.answer(nonce, result)
        state = result.read_text().split()
        self.assertEqual(state[0], str(nonce))
        return state[1:]

    def test_result_states(self):
        self.assertEqual(self.result_after_answer(), ["done", "0", "0", "0", "0"])
        self.photo(self.proton/"2026-11/a.png", b"a")
        self.photo(self.proton/"2026-10/b.png", b"b")
        (m.SHARE/"2026-10").write_bytes(b"a file where the month folder goes")
        self.assertEqual(self.result_after_answer(), ["done", "2", "2", "1", "1"])
        self.assertEqual(self.result_after_answer(), ["done", "2", "2", "0", "1"])
        with patch.object(m, "find_photos", side_effect=PermissionError("denied")):
            self.assertEqual(self.result_after_answer(), ["error", "0", "0", "0", "0"])
        self.assertEqual(sorted(p.name for p in m.SHARE.iterdir() if p.name.startswith(".")),
                         [".steamac-result-test"])

    def test_progress_starts_with_the_photo_count(self):
        self.photo(self.proton/"a.png", b"a")
        self.photo(self.proton/"b.png", b"b")
        self.assertEqual(self.export(), (2, 2, 0))
        self.assertEqual(self.reports, [("running", 2, 0, 0, 0), ("running", 2, 1, 1, 0), ("running", 2, 2, 2, 0)])

    def test_service_answers_a_request_as_the_mac_app_sends_it(self):
        self.photo(self.proton/"2026-11/a.png", b"a")
        request, result = m.SHARE/".steamac-request-s", m.SHARE/".steamac-result-s"
        nonce = uuid.uuid4()
        request.write_text(str(nonce))
        started, stop = threading.Event(), threading.Event()

        def blocked_watcher(stop):
            started.set()
            stop.wait(10)

        with patch.object(m.Path, "is_mount", return_value=True), patch.object(m, "watch_photos", blocked_watcher):
            service = threading.Thread(target=m.serve, args=(request, result, stop), daemon=True)
            service.start()
            try:
                self.assertTrue(started.wait(2))
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline and not (result.exists() and " done " in result.read_text()):
                    time.sleep(0.02)
            finally:
                stop.set()
                service.join(2)
        self.assertFalse(service.is_alive())
        self.assertEqual(result.read_text(), f"{nonce} done 1 1 1 0")
        self.assertFalse(request.exists())
        self.assertEqual((m.SHARE/"2026-11/a.png").read_bytes(), b"a")

    def test_automatic_export_baselines_history_and_copies_new_photos_from_both_paths(self):
        self.photo(self.proton/"2026-11/old.png", b"history")
        self.photo(m.STEAMOS_PICTURES/"old.jpg", b"more history")
        watcher = self.watcher()
        watcher.poll()
        self.assertEqual(self.mac_files(), {})

        self.photo(self.proton/"2026-11/new.png", b"first")
        self.photo(m.STEAMOS_PICTURES/"2026-12/new.JPG", b"second")
        outside = self.photo(self.base/"private.png", b"private")
        (m.STEAMOS_PICTURES/"2026-12/link.png").symlink_to(outside)
        self.photo(m.STEAMOS_PICTURES/"2026-12/deep/skip.png", b"deep")
        watcher.poll()
        self.assertEqual(self.mac_files(), {})
        watcher.poll()
        self.assertEqual(self.mac_files(), {"2026-11/new.png": b"first", "2026-12/new.JPG": b"second"})
        self.assertEqual(self.export(), (4, 2, 0))

    def test_watcher_starts_its_baseline_only_after_the_share_is_mounted(self):
        stop = threading.Event()
        mounted = False
        tick = 0

        def advance(_interval):
            nonlocal mounted, tick
            tick += 1
            if tick == 1:
                self.photo(self.proton/"old.png", b"history")
                mounted = True
            elif tick == 2:
                self.photo(self.proton/"new.png", b"photo")
            elif tick == 4:
                stop.set()

        with patch.object(m.Path, "is_mount", side_effect=lambda: mounted), patch.object(stop, "wait", advance):
            m.watch_photos(stop)
        self.assertEqual(self.mac_files(), {"new.png": b"photo"})

    def test_idle_polls_do_not_list_unchanged_photo_directories(self):
        self.photo(self.proton/"2026-11/old.png", b"history")
        watcher = self.watcher()
        with patch.object(m.os, "scandir", wraps=m.os.scandir) as scandir:
            watcher.poll()
            watcher.poll()
            scandir.assert_not_called()
            self.photo(self.proton/"2026-11/new.png", b"new")
            watcher.poll()
            scandir.assert_called_once_with(self.proton/"2026-11")

    def test_late_mounted_library_gets_a_baseline_without_copying_its_history(self):
        library = self.base/"SD"
        config = m.STEAM/"steamapps/libraryfolders.vdf"
        config.parent.mkdir(parents=True)
        config.write_text(f'"libraryfolders" {{ "1" {{ "path" "{library}" }} }}')
        watcher = self.watcher()
        self.photo(library/m.PROTON_PICTURES/"2026-11/old.png", b"history")
        watcher.poll()
        self.photo(library/m.PROTON_PICTURES/"2026-11/new.png", b"new")
        watcher.poll()
        watcher.poll()
        self.assertEqual(self.mac_files(), {"2026-11/new.png": b"new"})

    def test_continued_writes_reset_stability_and_empty_files_wait(self):
        watcher = self.watcher()
        source = self.photo(self.proton/"new.png", b"")
        watcher.poll()
        watcher.poll()
        self.assertEqual(self.mac_files(), {})
        source.write_bytes(b"partial")
        watcher.poll()
        source.write_bytes(b"finished photo")
        watcher.poll()
        self.assertEqual(self.mac_files(), {})
        watcher.poll()
        self.assertEqual(self.mac_files(), {"new.png": b"finished photo"})

    def test_photo_changed_during_copy_is_not_published(self):
        watcher = self.watcher()
        source = self.photo(self.proton/"new.png", b"partial")
        watcher.poll()
        copyfileobj = m.shutil.copyfileobj

        def copy_then_change(photo, output):
            copyfileobj(photo, output)
            source.write_bytes(b"finished photo")

        with patch.object(m.shutil, "copyfileobj", side_effect=copy_then_change):
            watcher.poll()
        self.assertEqual(self.mac_files(), {})
        watcher.poll()
        self.assertEqual(self.mac_files(), {})
        watcher.poll()
        self.assertEqual(self.mac_files(), {"new.png": b"finished photo"})

    def test_failed_automatic_copy_is_attempted_once_and_manual_export_can_retry(self):
        watcher = self.watcher()
        self.photo(self.proton/"new.png", b"first")
        self.photo(self.proton/"other.png", b"second")
        watcher.poll()
        with patch.object(m, "copy_photo", side_effect=OSError("disk full")) as copy, patch.object(m, "log_error") as log:
            for _ in range(5):
                watcher.poll()
            self.assertEqual(copy.call_count, 2)
            log.assert_called_once()
        self.assertEqual(self.export(), (2, 2, 0))

    def test_unstable_candidate_expires_without_copying(self):
        watcher = self.watcher()
        with patch.object(m.time, "monotonic", return_value=100):
            self.photo(self.proton/"new.png", b"")
            watcher.poll()
        with patch.object(m.time, "monotonic", return_value=100 + m.STABILITY_TIMEOUT):
            watcher.poll()
            self.photo(self.proton/"new.png", b"finished late")
            watcher.poll()
            watcher.poll()
        self.assertEqual(self.mac_files(), {})
        self.assertEqual(watcher.pending, {})

    def test_concurrent_identical_copy_does_not_create_a_suffix(self):
        watcher = self.watcher()
        self.photo(self.proton/"new.png", b"photo")
        watcher.poll()
        link = m.os.link

        def other_export_wins(source, target, **kwargs):
            link(source, target, **kwargs)
            link(source, target, **kwargs)

        with patch.object(m.os, "link", side_effect=other_export_wins):
            watcher.poll()
        self.assertEqual(self.mac_files(), {"new.png": b"photo"})


if __name__ == "__main__":
    unittest.main()
