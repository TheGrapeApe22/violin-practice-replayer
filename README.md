# Microphone and webcam recorder

Run `python3 /path/to/recorder.py` from any directory. Requires Python 3.8+, Linux with
a running PipeWire audio server, `pw-record`, and FFmpeg with `libmp3lame`.
There are no Python packages to install. Recording starts automatically when
the script launches in audio mode. Install VLC to use `play`.
Video mode also requires FFmpeg's `v4l2` and `pulse` inputs, `libx264`, and AAC
support (included in the FFmpeg installed here).

Use the up/down arrow keys to recall commands from the current session and edit
them before pressing Enter.

At the interactive prompt:

```text
save 10
save 20
on
p 5
o
s
quit
```

Use `mode video` (or `m video`) to switch to webcam + microphone capture;
`mode audio` returns to microphone-only capture. `mode` or `m` shows the current
mode. Switching modes stops and discards the old segment and immediately starts
a fresh recording. Selecting the current mode leaves its segment unchanged.
All other commands work in both modes, including repeated saves and VLC playback.

Video uses `/dev/video0` by default. To select another webcam:

```bash
RECORDER_CAMERA=/dev/video2 ./recorder.py
```

Audio mode saves `out.mp3`; video mode saves `out.mp4` with H.264 video and AAC
microphone audio. Video retains a rolling buffer in temporary files (about
305 seconds, including one partial segment), and exports at most 300 seconds.
Temporary video files are removed when starting a fresh segment, switching
modes, or exiting. Video exports re-encode to trim accurately between keyframes.

`on` records the default microphone into a rolling 300-second memory buffer.
Calling it while recording leaves the current recording running. Calling it
after stopping starts a new segment and discards the previous segment.

`off` stops capture and retains the segment. `save N` also stops capture, then
overwrites `out.mp3` (audio) or `out.mp4` (video) in the script's directory with
the last N seconds. N must
be an integer from 1 to 300. If less audio is available, it saves all of it.
`save` without N saves the entire retained segment (up to 300 seconds).
Repeated saves keep the same endpoint: `save 20` after `save 10` includes the
previous clip plus up to 10 earlier seconds. No new audio is captured between
these saves. Each save replaces the file only after encoding succeeds.

`play N` performs `save N`, then opens the saved MP3 or MP4 in VLC. `play` without N saves
and plays the entire retained segment (up to 300 seconds). The prompt stays
available while VLC is open, and VLC stays open when playback reaches the end.
To extend a clip, enter `play 20` after `play 10`: the script saves from the same
stopped segment, closes its previous VLC instance, and opens the longer clip.
You can also use `save` while reviewing without replacing the player.

When you close the current player, recording starts a fresh segment in the
current mode and prints the usual recording message. Explicit `on`, `off`, or a
mode change overrides that automatic restart. Quitting the script closes its
player. Other VLC instances are unaffected. `save` alone still leaves recording
stopped and supports repeated saves.

| Command | Abbreviation |
| --- | --- |
| `on` | `o` |
| `off` | `f` |
| `save [N]` | `s [N]` |
| `play [N]` | `p [N]` |
| `mode [audio\|video]` | `m [audio\|video]` |
| `quit` | `q` |
| `exit` | `e` |
| `help` | `h` |

`quit`, `exit`, Ctrl-D, or Ctrl-C stops capture and exits. Unsaved audio is lost
on exit; saved output files remain. `help` displays the commands.
