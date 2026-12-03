#!/usr/bin/env python3
"""Interactive microphone/webcam recorder for Linux. No Python dependencies."""

import collections
import os
from pathlib import Path
import readline  # Enables input() line editing and up/down command history.
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading

from video_recorder import VideoRecorder


RATE = 48_000
BYTES_PER_FRAME = 2  # Mono signed 16-bit PCM.
BYTES_PER_SECOND = RATE * BYTES_PER_FRAME
MAX_SECONDS = 300
SCRIPT_DIR = Path(__file__).resolve().parent


class AudioBuffer:
    def __init__(self):
        self.chunks = collections.deque()
        self.size = 0
        self.lock = threading.Lock()

    def append(self, chunk):
        with self.lock:
            self.chunks.append(chunk)
            self.size += len(chunk)
            excess = self.size - MAX_SECONDS * BYTES_PER_SECOND
            while excess > 0:
                first = self.chunks.popleft()
                removed = min(excess, len(first))
                if removed < len(first):
                    self.chunks.appendleft(first[removed:])
                self.size -= removed
                excess -= removed

    def tail(self, seconds):
        with self.lock:
            data = b"".join(self.chunks)
        # Discard any incomplete frame before selecting the tail.
        data = data[:len(data) // BYTES_PER_FRAME * BYTES_PER_FRAME]
        return data[-seconds * BYTES_PER_SECOND:]


class Recorder:
    def __init__(self):
        self.buffer = AudioBuffer()
        self.process = None
        self.reader = None
        self.errors = None
        self.read_error = None
        self.mode = "audio"
        self.video = None
        self.lock = threading.RLock()
        self.player = None
        self.resume_after_playback = False
        self.notify = print

    def set_mode(self, mode):
        if mode not in ("audio", "video"):
            raise ValueError("Mode must be 'audio' or 'video'.")
        if mode == self.mode:
            return f"Mode: {mode}."
        self.off()
        if self.video is not None:
            self.video.cleanup()
        self.buffer = AudioBuffer()
        self.mode = mode
        if mode == "video":
            self.video = VideoRecorder(MAX_SECONDS)
        return f"Mode: {mode}. {self.on()}"

    def cleanup(self):
        with self.lock:
            self.close_player()
            if self.video is not None:
                self.video.cleanup()

    def close_player(self):
        """Close only our VLC instance, without triggering automatic recording."""
        with self.lock:
            player = self.player
            self.player = None
            self.resume_after_playback = False
            if player is not None:
                if player.poll() is None:
                    try:
                        player.terminate()
                    except ProcessLookupError:
                        pass
                try:
                    player.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    player.kill()
                    player.wait()

    def _watch_player(self, player):
        status = player.wait()
        with self.lock:
            # A replacement player or shutdown makes this notification stale.
            if self.player is not player:
                return
            self.player = None
            resume = self.resume_after_playback
            self.resume_after_playback = False
            if status != 0:
                self.notify(f"VLC exited with status {status}.")
            if resume:
                try:
                    self.notify(self.on())
                except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                    self.notify(f"Error: {exc}")

    def _read(self):
        try:
            while chunk := self.process.stdout.read(8192):
                self.buffer.append(chunk)
        except OSError as exc:
            self.read_error = str(exc)

    def on(self):
        if self.mode == "video":
            return self.video.on()
        if self.process is not None:
            if self.process.poll() is None:
                return "Already recording."
            self.off()  # Report a failed capture before discarding its audio.
        self.buffer = AudioBuffer()
        self.read_error = None
        self.errors = tempfile.TemporaryFile()
        try:
            self.process = subprocess.Popen(
                ["pw-record", "--raw", "--rate", str(RATE), "--channels", "1",
                 "--format", "s16", "-"],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=self.errors,
            )
        except OSError:
            self.errors.close()
            self.errors = None
            raise
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()
        # Detect common startup failures before announcing successful capture.
        try:
            self.process.wait(timeout=0.15)
        except subprocess.TimeoutExpired:
            return "Recording."
        self.off()
        raise RuntimeError("Audio capture ended immediately; check your microphone.")

    def off(self):
        if self.mode == "video":
            return self.video.off()
        if self.process is None:
            return "Stopped. Segment retained."
        process = self.process
        forced = False
        stop_requested = False
        if process.poll() is None:
            try:
                process.send_signal(signal.SIGINT)
                stop_requested = True
            except ProcessLookupError:
                pass  # Capture exited between poll() and send_signal().
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            forced = True
            process.kill()
            process.wait()
        self.reader.join()
        process.stdout.close()
        self.errors.seek(0)
        error = self.errors.read().decode(errors="replace").strip()
        self.errors.close()
        self.process = self.reader = self.errors = None
        # pw-record 1.6.2 returns EXIT_FAILURE unless the stream drained.
        # Stopping an unlimited recording via SIGINT does not mark it drained.
        expected_stop = (
            stop_requested and process.returncode == 1
            and not error and self.buffer.size > 0
        )
        if forced or (
            process.returncode not in (0, -signal.SIGINT, 128 + signal.SIGINT)
            and not expected_stop
        ):
            detail = error or "no diagnostic from pw-record"
            if forced:
                detail = f"stop timed out; {detail}"
            raise RuntimeError(
                f"Audio capture failed (exit {process.returncode}): {detail}. "
                "Any captured audio is retained."
            )
        if self.read_error:
            raise RuntimeError(f"Reading microphone audio failed: {self.read_error}")
        return "Stopped. Segment retained."

    def save(self, seconds=None, output=None):
        output = Path(output) if output is not None else SCRIPT_DIR / ("out.mp4" if self.mode == "video" else "out.mp3")
        if self.mode == "video":
            return self.video.save(seconds, output)
        if seconds is None:
            seconds = MAX_SECONDS
        if not 1 <= seconds <= MAX_SECONDS:
            raise ValueError(f"Seconds must be an integer from 1 to {MAX_SECONDS}.")
        self.off()
        data = self.buffer.tail(seconds)
        if not data:
            raise ValueError("No audio recorded. Use 'on' first.")
        output = Path(output)
        # Encode alongside the destination, then replace only on success.
        fd, temporary = tempfile.mkstemp(prefix=".recording-", suffix=".mp3", dir=output.parent)
        os.close(fd)
        try:
            result = subprocess.run(
                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                 "-f", "s16le", "-ar", str(RATE), "-ac", "1", "-i", "pipe:0",
                 "-c:a", "libmp3lame", "-q:a", "2", temporary],
                input=data, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                timeout=30,
            )
            if result.returncode:
                raise RuntimeError(result.stderr.decode(errors="replace").strip())
            os.replace(temporary, output)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
        return f"Saved {len(data) / BYTES_PER_SECOND:.2f}s to {output}."

    def play(self, seconds=None, output=None):
        with self.lock:
            output = Path(output) if output is not None else SCRIPT_DIR / ("out.mp4" if self.mode == "video" else "out.mp3")
            message = self.save(seconds, output)
            vlc = shutil.which("vlc")
            if vlc is None:
                raise RuntimeError(f"{message} Install VLC to play it.")
            self.close_player()
            player = subprocess.Popen(
                [vlc, "--no-one-instance", "--no-play-and-exit", str(output.resolve())],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, start_new_session=True,
            )
            self.player = player
            self.resume_after_playback = True
            threading.Thread(target=self._watch_player, args=(player,), daemon=True).start()
            return f"{message} Opened in VLC. Recording resumes when VLC closes."


ALIASES = {"o": "on", "f": "off", "s": "save", "p": "play",
           "q": "quit", "e": "exit", "h": "help", "m": "mode"}
HELP = (
    "on/o: new recording | off/f: stop | save/s [N]: save | play/p [N]: save + VLC\n"
    "mode/m [audio|video]: show/change mode\n"
    "N: last 1–300 seconds; omit for all retained media | quit/q, exit/e | help/h"
)


def main():
    missing = [name for name in ("pw-record", "ffmpeg") if not shutil.which(name)]
    if missing:
        print(f"Missing tools: {', '.join(missing)}. Install PipeWire tools and FFmpeg.")
        return 1
    recorder = Recorder()
    reading_input = threading.Event()

    def notify(message):
        if reading_input.is_set() and sys.stdin.isatty() and sys.stdout.isatty():
            # Preserve the command currently being edited when an alert arrives.
            print(f"\r\033[2K{message}\n{recorder.mode}> {readline.get_line_buffer()}",
                  end="", flush=True)
        else:
            print(message, flush=True)

    recorder.notify = notify
    print(HELP)
    try:
        try:
            print(recorder.on())
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            print(f"Error: {exc}")
        while True:
            try:
                reading_input.set()
                try:
                    line = input(f"{recorder.mode}> ")
                finally:
                    reading_input.clear()
                parts = shlex.split(line)
                if not parts:
                    continue
                with recorder.lock:
                    parts[0] = ALIASES.get(parts[0], parts[0])
                    if parts in (["on"], ["off"]) or (
                        len(parts) == 2 and parts[0] == "mode"
                        and parts[1] in ("audio", "video") and parts[1] != recorder.mode
                    ):
                        recorder.resume_after_playback = False
                    if parts == ["on"]:
                        print(recorder.on())
                    elif parts == ["off"]:
                        print(recorder.off())
                    elif parts == ["mode"]:
                        print(f"Mode: {recorder.mode}.")
                    elif len(parts) == 2 and parts[0] == "mode":
                        print(recorder.set_mode(parts[1]))
                    elif len(parts) in (1, 2) and parts[0] in ("save", "play"):
                        seconds = int(parts[1]) if len(parts) == 2 else None
                        action = recorder.save if parts[0] == "save" else recorder.play
                        print(action(seconds))
                    elif parts in (["quit"], ["exit"]):
                        break
                    elif parts == ["help"]:
                        print(HELP)
                    else:
                        print(HELP)
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                print(f"Error: {exc}")
    except (EOFError, KeyboardInterrupt):
        print()
    finally:
        with recorder.lock:
            try:
                recorder.close_player()
                recorder.off()
            except (OSError, RuntimeError) as exc:
                print(f"Error while stopping: {exc}")
            finally:
                recorder.cleanup()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
