import json
import io
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import Mock, call, patch

from recorder import AudioBuffer, BYTES_PER_SECOND, MAX_SECONDS, SCRIPT_DIR, Recorder, main
from video_recorder import VideoRecorder


class FakePlayer:
    def __init__(self, status=0):
        self.closed = threading.Event()
        self.status = status
        self.terminated = False

    def poll(self):
        return self.status if self.closed.is_set() else None

    def wait(self, timeout=None):
        if not self.closed.wait(timeout):
            raise subprocess.TimeoutExpired("vlc", timeout)
        return self.status

    def terminate(self):
        self.terminated = True
        self.closed.set()

    kill = terminate


class RecorderTests(unittest.TestCase):
    def test_buffer_retains_only_last_300_seconds(self):
        buffer = AudioBuffer()
        for second in range(MAX_SECONDS + 15):
            buffer.append(bytes([second % 256]) * BYTES_PER_SECOND)
        self.assertEqual(buffer.size, MAX_SECONDS * BYTES_PER_SECOND)
        self.assertEqual(buffer.tail(MAX_SECONDS), b"".join(
            bytes([second % 256]) * BYTES_PER_SECOND for second in range(15, MAX_SECONDS + 15)
        ))
        self.assertEqual(buffer.tail(10), buffer.tail(20)[-10 * BYTES_PER_SECOND:])

    def test_empty_and_invalid_saves(self):
        recorder = Recorder()
        for seconds in (0, -1, 301):
            with self.assertRaises(ValueError):
                recorder.save(seconds)
        with self.assertRaisesRegex(ValueError, "No audio"):
            recorder.save(10)

    def test_encoding_failure_preserves_existing_output(self):
        recorder = Recorder()
        recorder.buffer.append(b"\0" * BYTES_PER_SECOND)
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "out.mp3"
            output.write_bytes(b"previous output")
            failed = subprocess.CompletedProcess([], 1, stderr=b"encoding failed")
            with patch("recorder.subprocess.run", return_value=failed):
                with self.assertRaisesRegex(RuntimeError, "encoding failed"):
                    recorder.save(1, output)
            self.assertEqual(output.read_bytes(), b"previous output")
            self.assertEqual(list(Path(directory).iterdir()), [output])

    def test_capture_and_repeated_mp3_exports(self):
        # A subprocess stands in for the microphone; FFmpeg actually encodes.
        with tempfile.TemporaryDirectory() as directory:
            fake = Path(directory) / "pw-record"
            fake.write_text(
                "#!/usr/bin/env python3\n"
                "import signal, sys\n"
                # pw-record 1.6.2 exits 1 on an ordinary SIGINT stop.
                "signal.signal(signal.SIGINT, lambda *_: sys.exit(1))\n"
                "sys.stdout.buffer.write(b'\\x00\\x01' * 48000 * 30)\n"
                "sys.stdout.buffer.flush()\n"
                "signal.pause()\n"
            )
            fake.chmod(0o755)
            output = Path(directory) / "out.mp3"
            recorder = Recorder()
            with patch.dict(os.environ, {"PATH": directory + os.pathsep + os.environ["PATH"]}):
                try:
                    self.assertEqual(recorder.on(), "Recording.")
                    self.assertEqual(recorder.on(), "Already recording.")
                    for requested, expected in ((10, 10), (20, 20), (300, 30), (None, 30)):
                        recorder.save(requested, output)
                        probe = subprocess.run(
                            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
                             "-of", "json", str(output)],
                            check=True, capture_output=True, text=True,
                        )
                        duration = float(json.loads(probe.stdout)["format"]["duration"])
                        self.assertAlmostEqual(duration, expected, delta=0.1)
                        self.assertIsNone(recorder.process)
                    self.assertEqual(recorder.buffer.size, 30 * BYTES_PER_SECOND)
                    self.assertEqual(recorder.buffer.tail(10), recorder.buffer.tail(20)[-10 * BYTES_PER_SECOND:])
                    recorder.on()
                    recorder.off()
                    self.assertEqual(recorder.buffer.size, 30 * BYTES_PER_SECOND)
                finally:
                    recorder.off()

    def test_capture_failure_reports_diagnostic(self):
        recorder = Recorder()
        with patch("recorder.subprocess.Popen", side_effect=FileNotFoundError("pw-record missing")):
            with self.assertRaises(FileNotFoundError):
                recorder.on()
        self.assertIsNone(recorder.process)
        self.assertIsNone(recorder.errors)

    def test_exit_one_is_only_accepted_for_requested_stop_with_audio(self):
        for already_exited, diagnostic, has_audio in (
            (True, b"", True),
            (False, b"microphone disconnected", True),
            (False, b"", False),
        ):
            with self.subTest(already_exited=already_exited, diagnostic=diagnostic, has_audio=has_audio):
                recorder = Recorder()
                if has_audio:
                    recorder.buffer.append(b"\0" * BYTES_PER_SECOND)
                process = Mock()
                process.poll.return_value = 1 if already_exited else None
                process.returncode = 1
                recorder.process = process
                recorder.reader = Mock()
                recorder.errors = io.BytesIO(diagnostic)
                with self.assertRaisesRegex(RuntimeError, "exit 1") as caught:
                    recorder.off()
                if diagnostic:
                    self.assertIn(diagnostic.decode(), str(caught.exception))
                self.assertIsNone(recorder.process)
                self.assertEqual(recorder.buffer.size, BYTES_PER_SECOND if has_audio else 0)

    def test_play_encodes_clip_before_launching_vlc(self):
        recorder = Recorder()
        recorder.buffer.append(b"\0\1" * 48000)
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "out.mp3"
            real_run = subprocess.run
            real_popen = subprocess.Popen

            def encode(*args, **kwargs):
                # Let the encoder spawn normally while mocking only VLC.
                with patch("subprocess.Popen", real_popen):
                    return real_run(*args, **kwargs)

            def launch(*args, **kwargs):
                self.assertTrue(output.is_file())
                self.assertGreater(output.stat().st_size, 0)
                return FakePlayer()

            with patch("recorder.shutil.which", return_value="/usr/bin/vlc"), patch(
                "recorder.subprocess.Popen", side_effect=launch
            ) as player, patch("recorder.subprocess.run", side_effect=encode), patch.object(
                recorder, "on", return_value="Recording."
            ) as resume:
                message = recorder.play(output=output)
                self.assertIn("Saved 1.00s", message)
                resume.assert_not_called()
                self.assertEqual(player.call_args.args[0],
                                 ["/usr/bin/vlc", "--no-one-instance", "--no-play-and-exit", str(output.resolve())])
                recorder.cleanup()

    def test_prompt_starts_recording_and_accepts_aliases(self):
        with patch("recorder.Recorder") as factory, patch(
            "recorder.shutil.which", return_value="/usr/bin/tool"
        ), patch("builtins.input", side_effect=[
            "f", "o", "s", "s 300", "p", "p 20", "m", "m video", "mode audio", "h", "q"
        ]), patch("builtins.print"):
            self.assertEqual(main(), 0)
            recorder = factory.return_value
            self.assertEqual(recorder.on.call_count, 2)
            self.assertEqual(recorder.off.call_count, 2)
            self.assertEqual(recorder.save.call_args_list, [call(None), call(300)])
            self.assertEqual(recorder.play.call_args_list, [call(None), call(20)])
            self.assertEqual(recorder.set_mode.call_args_list, [call("video"), call("audio")])
            recorder.cleanup.assert_called_once()

    def test_mode_switch_stops_old_segment_and_starts_new_one(self):
        recorder = Recorder()
        recorder.buffer.append(b"\0" * BYTES_PER_SECOND)
        with patch("recorder.VideoRecorder") as factory:
            video = factory.return_value
            video.on.return_value = "Recording video."
            self.assertIn("Mode: video", recorder.set_mode("video"))
            video.on.assert_called_once()
            self.assertEqual(recorder.buffer.size, 0)
            recorder.save(20)
            video.save.assert_called_once_with(20, SCRIPT_DIR / "out.mp4")
            with patch.object(recorder, "on", return_value="Recording.") as audio_on:
                recorder.set_mode("audio")
                video.off.assert_called_once()
                video.cleanup.assert_called_once()
                audio_on.assert_called_once()
            self.assertEqual(recorder.mode, "audio")
        with self.assertRaises(ValueError):
            recorder.set_mode("invalid")

    def test_video_play_uses_mp4(self):
        recorder = Recorder()
        recorder.mode = "video"
        recorder.video = Mock()
        recorder.video.save.return_value = "Saved video."
        recorder.video.on.return_value = "Recording video with microphone audio."
        with patch("recorder.shutil.which", return_value="/usr/bin/vlc"), patch(
            "recorder.subprocess.Popen"
        ) as player:
            player.return_value = FakePlayer()
            self.assertIn("Saved video.", recorder.play(10))
            recorder.video.save.assert_called_once_with(10, SCRIPT_DIR / "out.mp4")
            recorder.video.on.assert_not_called()
            self.assertEqual(player.call_args.args[0][-1], str(SCRIPT_DIR / "out.mp4"))
            recorder.cleanup()

    def test_play_resumes_only_after_vlc_exits(self):
        for status in (0, 1):
            with self.subTest(vlc_status=status):
                recorder = Recorder()
                player = FakePlayer(status)
                notified = threading.Event()
                messages = []

                def notify(text):
                    messages.append(text)
                    if text == "Recording.":
                        notified.set()

                recorder.notify = notify
                with patch.object(recorder, "save", return_value="Saved."), patch(
                    "recorder.shutil.which", return_value="/usr/bin/vlc"
                ), patch("recorder.subprocess.Popen", return_value=player), patch.object(
                    recorder, "on", return_value="Recording."
                ) as resume:
                    self.assertIn("Opened in VLC", recorder.play())
                    resume.assert_not_called()
                    player.closed.set()
                    self.assertTrue(notified.wait(2), "VLC close did not resume recording")
                    resume.assert_called_once()
                    self.assertEqual(messages[-1], "Recording.")
                    recorder.cleanup()

    def test_replacing_player_preserves_segment_until_latest_player_closes(self):
        recorder = Recorder()
        recorder.buffer.append(b"\0\1" * 48000 * 20)
        original = recorder.buffer.tail(20)
        old, new = FakePlayer(), FakePlayer()
        notified = threading.Event()
        recorder.notify = lambda message: notified.set()
        with patch.object(recorder, "save", return_value="Saved.") as save, patch(
            "recorder.shutil.which", return_value="/usr/bin/vlc"
        ), patch("recorder.subprocess.Popen", side_effect=[old, new]), patch.object(
            recorder, "on", return_value="Recording."
        ) as resume:
            recorder.play(10)
            recorder.play(20)
            self.assertTrue(old.terminated)
            self.assertIs(recorder.player, new)
            self.assertEqual(recorder.buffer.tail(20), original)
            self.assertEqual(save.call_args_list, [call(10, SCRIPT_DIR / "out.mp3"), call(20, SCRIPT_DIR / "out.mp3")])
            resume.assert_not_called()
            new.closed.set()
            self.assertTrue(notified.wait(2))
            resume.assert_called_once()
            recorder.cleanup()

    def test_cleanup_does_not_resume_recording(self):
        recorder = Recorder()
        player = FakePlayer()
        with patch.object(recorder, "save", return_value="Saved."), patch(
            "recorder.shutil.which", return_value="/usr/bin/vlc"
        ), patch("recorder.subprocess.Popen", return_value=player), patch.object(recorder, "on") as resume:
            recorder.play()
            recorder.cleanup()
            self.assertTrue(player.terminated)
            # Also deliver the late exit synchronously to check the identity guard.
            recorder._watch_player(player)
            resume.assert_not_called()

    def test_explicit_stop_cancels_auto_resume(self):
        recorder = Recorder()
        player = FakePlayer()
        recorder.player = player
        recorder.resume_after_playback = False
        player.closed.set()
        with patch.object(recorder, "on") as resume:
            recorder._watch_player(player)
            resume.assert_not_called()


class VideoRecorderTests(unittest.TestCase):
    def test_video_rollover_and_repeated_exports_with_real_encoding(self):
        # Generate 37 seconds quickly and use a 10-second cap to exercise wrap.
        recorder = VideoRecorder(max_seconds=10)
        inputs = [
            "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=30:duration=37",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=37",
        ]
        try:
            with patch.object(recorder, "capture_inputs", return_value=inputs):
                recorder.on()
                recorder.process.wait(timeout=30)
                recorder.off()
            original = recorder.segments()
            self.assertEqual(len(original), 3)
            self.assertAlmostEqual(sum(length for _, length in original), 12, delta=0.1)
            with tempfile.TemporaryDirectory() as directory:
                output = Path(directory) / "out.mp4"
                for seconds, expected in ((1, 1), (3, 3), (None, 10)):
                    recorder.save(seconds, output)
                    result = subprocess.run(
                        ["ffprobe", "-v", "error", "-show_entries",
                         "format=duration:stream=codec_type", "-of", "json", str(output)],
                        check=True, capture_output=True, text=True,
                    )
                    info = json.loads(result.stdout)
                    self.assertEqual({s["codec_type"] for s in info["streams"]}, {"video", "audio"})
                    self.assertAlmostEqual(float(info["format"]["duration"]), expected, delta=0.1)
                    self.assertEqual(recorder.segments(), original)
            with self.assertRaises(ValueError):
                recorder.save(11)
        finally:
            recorder.off()
            recorder.cleanup()

    def test_video_stops_gracefully_on_save(self):
        recorder = VideoRecorder()
        inputs = [
            "-re", "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=30",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
        ]
        try:
            with patch.object(recorder, "capture_inputs", return_value=inputs):
                recorder.on()
            with tempfile.TemporaryDirectory() as directory:
                output = Path(directory) / "out.mp4"
                recorder.save(output=output)
                self.assertTrue(output.is_file())
                self.assertIsNone(recorder.process)
        finally:
            recorder.off()
            recorder.cleanup()

    def test_missing_webcam_and_empty_save(self):
        recorder = VideoRecorder()
        with patch.dict(os.environ, {"RECORDER_CAMERA": "/nonexistent-camera"}):
            with self.assertRaisesRegex(RuntimeError, "Webcam not found"):
                recorder.on()
        with self.assertRaisesRegex(ValueError, "No video"):
            recorder.save()


if __name__ == "__main__":
    unittest.main()
