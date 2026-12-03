"""Bounded webcam + microphone recording using FFmpeg's segment muxer."""

import csv
import os
from pathlib import Path
import signal
import subprocess
import tempfile


class VideoRecorder:
    def __init__(self, max_seconds=300):
        self.max_seconds = max_seconds
        self.process = None
        self.errors = None
        self.directory = None

    def capture_inputs(self):
        camera = os.environ.get("RECORDER_CAMERA", "/dev/video0")
        if not Path(camera).exists():
            raise RuntimeError(
                f"Webcam not found: {camera}. Set RECORDER_CAMERA to your camera device."
            )
        return [
            "-thread_queue_size", "1024", "-f", "v4l2", "-i", camera,
            "-thread_queue_size", "1024", "-f", "pulse", "-i", "default",
        ]

    def on(self):
        if self.process is not None:
            if self.process.poll() is None:
                return "Already recording."
            self.off()
        inputs = self.capture_inputs()
        self.cleanup()
        self.directory = tempfile.TemporaryDirectory(prefix="webcam-recording-")
        directory = Path(self.directory.name)
        self.errors = tempfile.TemporaryFile()
        try:
            self.process = subprocess.Popen(
                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                 *inputs, "-map", "0:v:0", "-map", "1:a:0",
                 "-vf", "pad=ceil(iw/2)*2:ceil(ih/2)*2", "-r", "30",
                 "-c:v", "libx264", "-preset", "ultrafast", "-crf", "23",
                 "-pix_fmt", "yuv420p", "-force_key_frames", "expr:gte(t,n_forced*5)",
                 "-c:a", "aac", "-ar", "48000", "-ac", "1",
                 "-f", "segment", "-segment_time", "5",
                 "-segment_wrap", str(self.max_seconds // 5 + 1),
                 "-segment_list", str(directory / "segments.csv"),
                 "-segment_list_size", str(self.max_seconds // 5 + 1),
                 "-segment_list_flags", "+live", "-reset_timestamps", "1",
                 str(directory / "clip-%03d.mkv")],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=self.errors,
            )
        except OSError:
            self.errors.close()
            self.errors = None
            raise
        try:
            self.process.wait(timeout=0.3)
        except subprocess.TimeoutExpired:
            return "Recording video with microphone audio."
        self.off()
        raise RuntimeError("Video capture ended immediately; check the webcam and microphone.")

    def off(self):
        if self.process is None:
            return "Stopped. Segment retained."
        process = self.process
        stop_requested = False
        forced = False
        if process.poll() is None:
            try:
                process.send_signal(signal.SIGINT)
                stop_requested = True
            except ProcessLookupError:
                pass
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            forced = True
            process.kill()
            process.wait()
        self.errors.seek(0)
        diagnostic = self.errors.read().decode(errors="replace").strip()
        self.errors.close()
        self.process = self.errors = None
        expected_stop = stop_requested and process.returncode in (255, -signal.SIGINT, 130) and not diagnostic
        if forced or (process.returncode != 0 and not expected_stop):
            raise RuntimeError(
                f"Video capture failed (exit {process.returncode}): "
                f"{diagnostic or ('stop timed out' if forced else 'no diagnostic from FFmpeg')}. "
                "Any captured video is retained."
            )
        return "Stopped. Segment retained."

    def segments(self):
        if self.directory is None:
            return []
        directory = Path(self.directory.name)
        manifest = directory / "segments.csv"
        if not manifest.exists():
            return []
        with manifest.open(newline="") as stream:
            return [(directory / Path(name).name, float(end) - float(start))
                    for name, start, end in csv.reader(stream)]

    def save(self, seconds=None, output=None):
        output = Path(output) if output is not None else Path(__file__).resolve().parent / "out.mp4"
        if seconds is None:
            seconds = self.max_seconds
        if not 1 <= seconds <= self.max_seconds:
            raise ValueError(f"Seconds must be an integer from 1 to {self.max_seconds}.")
        self.off()
        segments = self.segments()
        if not segments:
            raise ValueError("No video recorded. Use 'on' first.")
        total = sum(duration for _, duration in segments)
        duration = min(seconds, total)
        # Retain only segments needed for this export; the source files stay intact.
        start = total - duration
        while len(segments) > 1 and start >= segments[0][1]:
            start -= segments.pop(0)[1]
        directory = Path(self.directory.name)
        playlist = directory / "export.ffconcat"
        playlist.write_text("ffconcat version 1.0\n" + "".join(
            f"file {path.name}\nduration {length:.9f}\n" for path, length in segments
        ))
        output = Path(output)
        fd, temporary = tempfile.mkstemp(prefix=".recording-", suffix=".mp4", dir=output.parent)
        os.close(fd)
        try:
            result = subprocess.run(
                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                 "-f", "concat", "-safe", "1", "-i", str(playlist),
                 "-ss", f"{start:.9f}", "-t", f"{duration:.9f}",
                 "-map", "0:v:0", "-map", "0:a:0",
                 "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                 "-pix_fmt", "yuv420p", "-c:a", "aac", "-movflags", "+faststart", temporary],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE, timeout=180,
            )
            if result.returncode:
                raise RuntimeError(result.stderr.decode(errors="replace").strip())
            os.replace(temporary, output)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
        return f"Saved {duration:.2f}s to {output}."

    def cleanup(self):
        if self.directory is not None:
            self.directory.cleanup()
            self.directory = None
