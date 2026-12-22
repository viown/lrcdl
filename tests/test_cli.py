import errno
import os
import sys
import tempfile
import unittest
from unittest import mock

import requests
from click.testing import CliRunner

from lrcdl import provider
from lrcdl.cli import lrcdl, read_cache, write_cache
from lrcdl.exceptions import RateLimited, RequestFailed, TrackNotFound

LYRICS = "[00:01.00] こんにちは世界"


class FakeAudioFile:
    class info:
        length = 180.0


def fake_metadata(_file):
    return {"title": "Title", "album": "Album", "artist": "Artist"}


class CliTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        # Resolve symlinks so paths match os.getcwd() after chdir
        self.tmp = os.path.realpath(self._tmp.name)
        self.runner = CliRunner()

        # Treat every file as a valid tagged track unless a test says otherwise
        patches = [
            mock.patch("lrcdl.track.mutagen.File", return_value=FakeAudioFile()),
            mock.patch("lrcdl.track.get_metadata", side_effect=fake_metadata),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        self._tmp.cleanup()

    def make_track(self, name):
        path = os.path.join(self.tmp, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        open(path, "w").close()
        return path

    def invoke(self, args, get_lyrics):
        with mock.patch("lrcdl.track.provider.get_lyrics", side_effect=get_lyrics):
            return self.runner.invoke(lrcdl, args)


class TestCacheRequiresRecursive(CliTestCase):
    def test_cache_without_recursive_is_rejected_and_left_untouched(self):
        track = self.make_track("song.mp3")
        cache = os.path.join(self.tmp, "cache.txt")
        with open(cache, "w") as f:
            f.write("/music/a.mp3\n/music/b.mp3")

        result = self.invoke([track, "--cache", cache], get_lyrics=lambda *a: {"syncedLyrics": LYRICS})

        self.assertIn("--cache can only be used with --recursive", result.output)
        with open(cache) as f:
            self.assertEqual(f.read(), "/music/a.mp3\n/music/b.mp3")
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "song.lrc")))


class TestRecursiveDownloadPath(CliTestCase):
    def test_download_path_with_recursive_is_rejected(self):
        self.make_track("a.mp3")
        self.make_track("b.mp3")
        out = os.path.join(self.tmp, "out.lrc")

        get_lyrics = mock.Mock(return_value={"syncedLyrics": LYRICS})
        result = self.invoke([self.tmp, "-r", "-p", out], get_lyrics=get_lyrics)

        self.assertIn("You cannot specify --download-path when --recursive is on", result.output)
        get_lyrics.assert_not_called()
        self.assertFalse(os.path.exists(out))


class TestUnrecognizedFile(CliTestCase):
    def test_unrecognized_file_reports_error_instead_of_crashing(self):
        track = self.make_track("empty.m4a")

        with mock.patch("lrcdl.track.mutagen.File", return_value=None):
            result = self.invoke([track], get_lyrics=lambda *a: {"syncedLyrics": LYRICS})

        self.assertIsNone(result.exception)
        self.assertIn("Failed to open file", result.output)

    def test_unrecognized_file_does_not_stop_recursive_run(self):
        self.make_track("a/bad.m4a")
        self.make_track("b/good.mp3")
        real_file = FakeAudioFile()

        def fake_file(path):
            return None if path.endswith("bad.m4a") else real_file

        with mock.patch("lrcdl.track.mutagen.File", side_effect=fake_file):
            result = self.invoke([self.tmp, "-r"], get_lyrics=lambda *a: {"syncedLyrics": LYRICS})

        self.assertIsNone(result.exception)
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "b", "good.lrc")))


class FakeClock:
    """Stands in for the time module, so that waiting is instant"""
    def __init__(self):
        self.now = 1000.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


class ProviderTestCase(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        for p in (
            mock.patch("lrcdl.provider.time", self.clock),
            mock.patch("lrcdl.provider.next_request_at", 0),
        ):
            p.start()
            self.addCleanup(p.stop)


def fake_response(status, **headers):
    response = mock.Mock(ok=status < 400, status_code=status, headers=headers, text="")
    response.json.return_value = {"syncedLyrics": LYRICS}
    return response


class TestRateLimiting(ProviderTestCase):
    def fetch(self, responses):
        with mock.patch("lrcdl.provider.requests.get", side_effect=responses) as get:
            self.get = get
            return provider.get_lyrics("t", "ar", "al", 180)

    def test_app_id_is_sent(self):
        self.fetch([fake_response(200)])
        self.assertTrue(self.get.call_args.kwargs["headers"]["Lrclib-App-Id"])

    def test_requests_are_spaced_out(self):
        self.fetch([fake_response(200)])
        self.assertEqual(self.clock.sleeps, [])
        self.fetch([fake_response(200)])
        self.assertAlmostEqual(self.clock.sleeps[0], provider.REQUEST_INTERVAL)

    def test_waits_for_retry_after_then_succeeds(self):
        for status in (429, 503):
            with self.subTest(status=status):
                self.clock.sleeps.clear()
                self.clock.now += 10
                lyrics = self.fetch([fake_response(status, **{"Retry-After": "7"}), fake_response(200)])
                self.assertEqual(lyrics["syncedLyrics"], LYRICS)
                self.assertEqual(len(self.clock.sleeps), 1)
                self.assertGreaterEqual(self.clock.sleeps[0], 6.999)
                self.assertLessEqual(self.clock.sleeps[0], 9.101)

    def test_backs_off_without_a_usable_retry_after(self):
        self.fetch([fake_response(429), fake_response(429, **{"Retry-After": "soon"}), fake_response(200)])
        self.assertGreaterEqual(self.clock.sleeps[0], 0.999)
        self.assertGreaterEqual(self.clock.sleeps[1], 1.999)

    def test_gives_up_after_max_retries(self):
        limited = [fake_response(429, **{"Retry-After": "1"})] * 20
        with self.assertRaises(RateLimited):
            self.fetch(limited)
        self.assertEqual(self.get.call_count, provider.MAX_RETRIES + 1)

    def test_long_wait_is_not_slept_through_or_ignored(self):
        with self.assertRaises(RateLimited):
            self.fetch([fake_response(429, **{"Retry-After": "3600"})])
        self.assertEqual(self.clock.sleeps, [])

        # Later calls must not send anything until the wait is over
        with self.assertRaises(RateLimited):
            self.fetch([fake_response(200)])
        self.get.assert_not_called()

    def test_persistent_overload_is_an_ordinary_failure(self):
        with self.assertRaises(RequestFailed) as caught:
            self.fetch([fake_response(503)] * 20)
        self.assertNotIsInstance(caught.exception, RateLimited)


class TestRateLimitedRun(CliTestCase):
    def test_run_stops_and_keeps_cache(self):
        for name in ("a.mp3", "b.mp3", "c.mp3"):
            self.make_track(name)
        cache = os.path.join(self.tmp, "cache.txt")
        get_lyrics = mock.Mock(side_effect=[TrackNotFound(), RateLimited("Slow down")])

        result = self.invoke([self.tmp, "-r", "-c", cache], get_lyrics=get_lyrics)

        self.assertIsNone(result.exception)
        self.assertEqual(get_lyrics.call_count, 2)
        self.assertIn("Slow down. Stopped at", result.output)
        self.assertIn("0 downloaded, 1 not found, 0 missing metadata, 1 failed", result.output)
        self.assertEqual(len(read_cache(cache)), 1)


class TestProviderErrors(ProviderTestCase):
    def test_version_lookup_falls_back_when_not_installed(self):
        self.assertTrue(provider.VERSION)
        self.assertIn(provider.VERSION, provider.DEFAULT_HEADERS["User-Agent"])

    def test_request_has_timeout(self):
        response = mock.Mock(ok=True, status_code=200)
        response.json.return_value = {"syncedLyrics": LYRICS}
        with mock.patch("lrcdl.provider.requests.get", return_value=response) as get:
            provider.get_lyrics("t", "ar", "al", 180)
        self.assertIsNotNone(get.call_args.kwargs.get("timeout"))

    def test_connection_error_becomes_request_failed(self):
        with mock.patch("lrcdl.provider.requests.get", side_effect=requests.ConnectionError("boom")):
            with self.assertRaises(RequestFailed):
                provider.get_lyrics("t", "ar", "al", 180)

    def test_timeout_becomes_request_failed(self):
        with mock.patch("lrcdl.provider.requests.get", side_effect=requests.Timeout("slow")):
            with self.assertRaises(RequestFailed):
                provider.get_lyrics("t", "ar", "al", 180)

    def test_invalid_json_becomes_request_failed(self):
        response = mock.Mock(ok=True, status_code=200)
        response.json.side_effect = requests.JSONDecodeError("bad", "doc", 0)
        with mock.patch("lrcdl.provider.requests.get", return_value=response):
            with self.assertRaises(RequestFailed):
                provider.get_lyrics("t", "ar", "al", 180)

    def test_404_is_still_track_not_found(self):
        response = mock.Mock(ok=False, status_code=404)
        with mock.patch("lrcdl.provider.requests.get", return_value=response):
            with self.assertRaises(TrackNotFound):
                provider.get_lyrics("t", "ar", "al", 180)


class TestCacheSavedOnInterrupt(CliTestCase):
    def test_cache_is_written_when_run_is_interrupted(self):
        self.make_track("a/first.mp3")
        self.make_track("b/second.mp3")
        cache = os.path.join(self.tmp, "cache.txt")
        calls = []

        def get_lyrics(*args):
            calls.append(args)
            if len(calls) == 1:
                raise TrackNotFound()
            raise KeyboardInterrupt()

        result = self.invoke([self.tmp, "-r", "--cache", cache], get_lyrics=get_lyrics)

        self.assertEqual(result.exit_code, 1)  # Click reports "Aborted!"
        self.assertEqual(len(calls), 2)
        with open(cache, encoding="utf-8") as f:
            self.assertEqual(len(f.read().splitlines()), 1)


class TestUtf8Output(CliTestCase):
    def test_lrc_file_is_utf8(self):
        track = self.make_track("song.mp3")

        self.invoke([track], get_lyrics=lambda *a: {"syncedLyrics": LYRICS})

        with open(os.path.join(self.tmp, "song.lrc"), "rb") as f:
            self.assertEqual(f.read(), LYRICS.encode("utf-8"))

    def test_cache_round_trips_non_ascii_paths(self):
        self.make_track("アーティスト/曲.mp3")
        cache = os.path.join(self.tmp, "cache.txt")

        def not_found(*a):
            raise TrackNotFound()

        self.invoke([self.tmp, "-r", "--cache", cache], get_lyrics=not_found)
        with open(cache, "rb") as f:
            self.assertIn("曲.mp3".encode("utf-8"), f.read())

        get_lyrics = mock.Mock(side_effect=not_found)
        self.invoke([self.tmp, "-r", "--cache", cache], get_lyrics=get_lyrics)
        get_lyrics.assert_not_called()


class TestCachePathsAreAbsolute(CliTestCase):
    def setUp(self):
        super().setUp()
        cwd = os.getcwd()
        self.addCleanup(os.chdir, cwd)

    def test_cache_matches_regardless_of_how_path_was_given(self):
        self.make_track("music/song.mp3")
        cache = os.path.join(self.tmp, "cache.txt")

        def not_found(*a):
            raise TrackNotFound()

        os.chdir(self.tmp)
        self.invoke(["music", "-r", "--cache", cache], get_lyrics=not_found)
        with open(cache, encoding="utf-8") as f:
            self.assertEqual(f.read(), os.path.join(self.tmp, "music", "song.mp3"))

        # Second run with an absolute path must hit the cache
        get_lyrics = mock.Mock(side_effect=not_found)
        self.invoke([os.path.join(self.tmp, "music"), "-r", "--cache", cache], get_lyrics=get_lyrics)
        get_lyrics.assert_not_called()

    def test_legacy_relative_cache_entries_still_match(self):
        self.make_track("music/song.mp3")
        cache = os.path.join(self.tmp, "cache.txt")
        with open(cache, "w", encoding="utf-8") as f:
            f.write(os.path.join("music", "song.mp3") + "\n")

        os.chdir(self.tmp)
        get_lyrics = mock.Mock(return_value={"syncedLyrics": LYRICS})
        self.invoke(["music", "-r", "--cache", cache], get_lyrics=get_lyrics)
        get_lyrics.assert_not_called()


class TestLogFile(CliTestCase):
    def setUp(self):
        super().setUp()
        self.log = os.path.join(self.tmp, "lrcdl.log")

    def read_log(self):
        with open(self.log, encoding="utf-8") as f:
            return f.read()

    def test_recursive_run_is_logged(self):
        for name in ("曲.mp3", "missing.mp3", "broken.mp3"):
            self.make_track(name)
        responses = [{"syncedLyrics": LYRICS}, TrackNotFound(), RequestFailed("HTTP 502: <html>\n" + "x" * 5000)]

        result = self.invoke([self.tmp, "-r", "--log-file", self.log], get_lyrics=responses)

        self.assertIsNone(result.exception)
        lines = self.read_log().splitlines()
        # Started, found, one per track, results
        self.assertEqual(len(lines), 6)
        for line in lines:
            self.assertRegex(line, r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d (INFO|ERROR) ")
            self.assertLess(len(line), 500)
        self.assertIn("曲.mp3", self.read_log())
        self.assertIn("ERROR Request failed", self.read_log())
        self.assertIn("Results: 1 downloaded, 1 not found, 0 missing metadata, 1 failed", lines[-1])

    def test_log_has_no_terminal_styling(self):
        track = self.make_track("song.mp3")
        with mock.patch("lrcdl.track.provider.get_lyrics", return_value={"syncedLyrics": LYRICS}):
            result = self.runner.invoke(lrcdl, [track, "-l", self.log], color=True)

        self.assertIn("\x1b[", result.output)
        self.assertNotIn("\x1b[", self.read_log())

    def test_runs_are_appended_without_duplicate_lines(self):
        for _ in range(2):
            self.invoke([os.path.join(self.tmp, "nope"), "-r", "-l", self.log], get_lyrics=None)

        self.assertEqual(self.read_log().count("INFO Started"), 2)
        self.assertEqual(self.read_log().count("ERROR You must specify a directory"), 2)

    def test_unexpected_error_is_logged_with_traceback(self):
        track = self.make_track("song.mp3")

        result = self.invoke([track, "-l", self.log], get_lyrics=RuntimeError("boom"))

        self.assertIsInstance(result.exception, RuntimeError)
        self.assertIn("ERROR Stopped by an unexpected error", self.read_log())
        self.assertIn("Traceback", self.read_log())

    def test_interruption_is_logged(self):
        track = self.make_track("song.mp3")

        self.invoke([track, "-l", self.log], get_lyrics=KeyboardInterrupt())

        self.assertIn("WARNING Interrupted", self.read_log())

    def test_unopenable_log_file_is_reported(self):
        track = self.make_track("song.mp3")
        get_lyrics = mock.Mock()

        result = self.invoke([track, "-l", os.path.join(self.tmp, "nope", "x.log")], get_lyrics=get_lyrics)

        self.assertIsNone(result.exception)
        self.assertIn("Could not open log file", result.output)
        get_lyrics.assert_not_called()


def not_found(*_args):
    raise TrackNotFound()


NOT_ROOT = not hasattr(os, "geteuid") or os.geteuid() != 0


@unittest.skipUnless(os.name == "posix" and NOT_ROOT, "needs enforced POSIX permissions")
class TestFolderPermissions(CliTestCase):
    def restrict(self, name, mode):
        folder = os.path.join(self.tmp, name)
        os.chmod(folder, mode)
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(lambda: os.path.exists(folder) and os.chmod(folder, 0o755))
        return folder

    def tearDown(self):
        pass  # Cleaned up once permissions are restored

    def test_read_only_folder_does_not_stop_run(self):
        self.make_track("locked/a.mp3")
        self.make_track("locked/b.mp3")
        self.make_track("ok/c.mp3")
        self.restrict("locked", 0o555)

        result = self.invoke([self.tmp, "-r"], get_lyrics=lambda *a: {"syncedLyrics": LYRICS})

        self.assertIsNone(result.exception)
        self.assertEqual(result.output.count("Could not save lyrics for"), 2)
        self.assertIn("1 downloaded, 0 not found, 0 missing metadata, 2 failed", result.output)

    def test_unreadable_folder_is_reported(self):
        self.make_track("locked/a.mp3")
        self.make_track("ok/b.mp3")
        folder = self.restrict("locked", 0)

        result = self.invoke([self.tmp, "-r"], get_lyrics=lambda *a: {"syncedLyrics": LYRICS})

        self.assertIn(f"Could not read folder {folder}: Permission denied", result.output)
        self.assertIn("1 downloaded", result.output)

    def test_cache_in_read_only_folder_is_still_updated(self):
        cache = self.make_track("locked/cache.txt")
        folder = self.restrict("locked", 0o555)

        write_cache(cache, {"/music/a.mp3"})

        self.assertEqual(read_cache(cache), {os.path.abspath("/music/a.mp3")})
        self.assertEqual(os.listdir(folder), ["cache.txt"])


class TestFailedWrites(CliTestCase):
    def test_partial_lyrics_are_removed(self):
        track = self.make_track("song.mp3")
        real_open = open

        def full_disk(path, *args, **kwargs):
            f = real_open(path, *args, **kwargs)
            f.write = mock.Mock(side_effect=OSError(errno.ENOSPC, "No space left on device"))
            return f

        with mock.patch("lrcdl.track.open", side_effect=full_disk, create=True):
            result = self.invoke([track], get_lyrics=lambda *a: {"syncedLyrics": LYRICS})

        self.assertIsNone(result.exception)
        self.assertIn("No space left on device", result.output)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "song.lrc")))

    def test_failed_save_keeps_old_cache(self):
        cache = os.path.join(self.tmp, "cache.txt")
        write_cache(cache, {"/music/a.mp3"})

        with mock.patch("lrcdl.cli.os.replace", side_effect=OSError(errno.ENOSPC, "No space left on device")):
            with self.assertRaises(OSError):
                write_cache(cache, {"/music/b.mp3"})

        self.assertEqual(read_cache(cache), {os.path.abspath("/music/a.mp3")})
        self.assertEqual(os.listdir(self.tmp), ["cache.txt"])


class TestUnusualFileNames(CliTestCase):
    def assert_cached_on_second_run(self):
        cache = os.path.join(self.tmp, "cache.txt")
        result = self.invoke([self.tmp, "-r", "-c", cache], get_lyrics=not_found)
        self.assertIsNone(result.exception)
        self.assertIn("1 not found", result.output)

        get_lyrics = mock.Mock(side_effect=not_found)
        self.invoke([self.tmp, "-r", "-c", cache], get_lyrics=get_lyrics)
        get_lyrics.assert_not_called()

    @unittest.skipUnless(sys.platform.startswith("linux"), "needs a file system that allows any bytes")
    def test_name_that_is_not_utf8(self):
        self.make_track(os.fsdecode(b"caf\xe9.mp3"))
        self.assert_cached_on_second_run()

    def test_name_with_unicode_line_separator(self):
        self.make_track("a\u2028b.mp3")
        self.assert_cached_on_second_run()


if __name__ == "__main__":
    unittest.main()
