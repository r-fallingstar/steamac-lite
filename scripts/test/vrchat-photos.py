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
        with patch.object(m.Path, "is_mount", return_value=True):
            threading.Thread(target=m.serve, args=(request, result), daemon=True).start()
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and not (result.exists() and " done " in result.read_text()):
                time.sleep(0.05)
        self.assertEqual(result.read_text(), f"{nonce} done 1 1 1 0")
        self.assertFalse(request.exists())
        self.assertEqual((m.SHARE/"2026-11/a.png").read_bytes(), b"a")


if __name__ == "__main__":
    unittest.main()
