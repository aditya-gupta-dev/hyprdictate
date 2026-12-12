# hyprdictate

**Local, real-time speech-to-text for Hyprland.** Press **Super+Shift+Space** and talk: your words
are typed into whatever text box has focus *as you speak*, about half a second behind you. Press it
again to finish. Everything runs offline on your own GPU (or CPU) with
[faster-whisper](https://github.com/SYSTRAN/faster-whisper). Nothing sits in memory between
dictations.

![The overlay: live transcript above a waveform pill, with a wallpaper-coloured glow along the bottom of the screen](docs/preview.png)

- **Live typing.** Words appear while you talk and are corrected in place when a phrase ends.
- **Accurate by default.** Uses `small.en` with a beam-search final pass for every phrase.
- **Zero idle cost.** No daemon: RAM, VRAM and CPU are 0 until you press the key.
- **Built for small GPUs.** Tuned on a 4 GB GTX 1650; runs on CPU too.
- **Overlay.** A pill with a waveform that moves only while you speak, a live caption, and a soft
  glow in your wallpaper's colours rising from the bottom of the screen.
- **Plays nice with your shell.** The overlay is its own short-lived Quickshell instance and never
  touches your Quickshell config.

## Requirements

| | |
|---|---|
| Compositor | Hyprland (other wlroots compositors with layer-shell should work) |
| Required | [Quickshell](https://quickshell.org), PipeWire (`pw-record`), `wtype`, `git`, `curl` |
| Optional | `wl-clipboard` (paste mode), `imagemagick` (wallpaper-coloured glow), membership of the `input` group (see [Troubleshooting](#troubleshooting)) |
| GPU (optional) | NVIDIA with a recent driver. No CUDA toolkit needed: the installer pulls the cuBLAS wheels |

On Arch:
```sh
sudo pacman -S --needed pipewire wtype wl-clipboard imagemagick git curl
yay -S quickshell-git
```

## Install

One line (clones into `~/.local/share/dictate`):
```sh
curl -fsSL https://raw.githubusercontent.com/aditya-gupta-dev/hyprdictate/main/install.sh | bash -s -- --bind
```
or from a clone, if you want to hack on it (installs in place):
```sh
git clone https://github.com/aditya-gupta-dev/hyprdictate && cd hyprdictate && ./install.sh --bind
```

The installer:
1. checks the required tools, and installs [uv](https://docs.astral.sh/uv/) if it's missing;
2. creates a Python 3.12 venv with faster-whisper, adding the cuBLAS 12 wheels when it finds an
   NVIDIA GPU;
3. downloads the model and loads it once as a check;
4. links `~/.local/bin/dictate` and writes `~/.config/dictate/config.toml`;
5. with `--bind`, adds the keybinds to your Hyprland config (without it, it prints them for you to add).

| option | |
|---|---|
| `--bind` | add the keybinds to your Hyprland config (`hyprland.lua`, `custom/keybinds.lua` or `hyprland.conf`) |
| `--model NAME` | `small.en` (default), `base.en`, `tiny.en`, `medium.en`, `distil-small.en`, or multilingual `base`, `small` |
| `--cpu` | skip the CUDA wheels and run on the CPU |

Running the installer again updates an existing install.

### Keybinds

`--bind` adds these. To add them by hand, use `hyprland.conf`:
```ini
bind = SUPER SHIFT, SPACE, exec, ~/.local/bin/dictate toggle
bind = SUPER CTRL, SPACE, exec, ~/.local/bin/dictate cancel
# push-to-talk instead (hold to talk):
# bind  = SUPER SHIFT, SPACE, exec, ~/.local/bin/dictate start
# bindr = SUPER SHIFT, SPACE, exec, ~/.local/bin/dictate stop
```
or, for a Lua config (`hyprland.lua`):
```lua
hl.bind("SUPER + SHIFT + Space", hl.dsp.exec_cmd("$HOME/.local/bin/dictate toggle"), { description = "Dictate: speech to text" })
hl.bind("SUPER + CTRL + Space", hl.dsp.exec_cmd("$HOME/.local/bin/dictate cancel"), { description = "Dictate: cancel" })
```

## Uninstall

```sh
~/.local/share/dictate/install.sh --uninstall           # or ./install.sh --uninstall from your clone
~/.local/share/dictate/install.sh --uninstall --purge   # also remove config, glow cache and log
```
This removes the `dictate` launcher, the keybinds that `--bind` added, and the venv. A folder the
installer cloned is deleted. A clone you made yourself is kept, and only its `.venv` is removed.
The Whisper models are shared with other faster-whisper apps, so they're left in place. To free that
space too:
```sh
rm -rf ~/.cache/huggingface/hub/models--Systran--faster-whisper-*
```

## Usage

| | |
|---|---|
| **Super+Shift+Space** | start dictating; press again to finish |
| **Super+Ctrl+Space** | cancel: discards the recording and erases what was typed live |
| click the pill | finish |
| right-click the pill | cancel |

From a terminal:
```
dictate            # toggle: start, or finish
dictate start|stop # push-to-talk
dictate cancel
dictate status
```

## Resource usage

Measured on a GTX 1650 (4 GB) and a Ryzen 5 4600H with the default `small.en` model and live typing on.

**While idle: nothing.** There's no background process; every dictation starts and exits its own.

**While dictating:**

| | |
|---|---|
| RAM | ~870 MB for the dictation process (most of it is the CUDA/cuBLAS runtime) and ~260 MB for the overlay. Freed when it exits |
| VRAM | ~490 MB peak, back to 0 on exit |
| CPU | ~1.8 cores median while live-transcribing (audio features and decoding); 0 after |
| Start-up | the mic records from the key press. The model loads (~2–4 s) while you're already talking, so the first live words appear after about 3 s |

**On disk:**

| | |
|---|---|
| venv | ~1.4 GB, of which ~1.1 GB is the CUDA (cuBLAS) libraries. Much smaller with `--cpu` |
| model (`~/.cache/huggingface`) | `base.en` 141 MB · `small.en` 464 MB · `medium.en` 1.5 GB |

### Choosing a model

Whisper always encodes a 30 s window, so each pass costs about the same for 1 s or 20 s of audio.
That fixed cost sets how often the live text can refresh.

| model | one pass (GTX 1650) | final pass, 20 s of speech | load + warm-up | live typing |
|---|---|---|---|---|
| `base.en` | 0.15–0.22 s | 0.37 s | ~1–3 s | smooth, least accurate |
| **`small.en`** (default) | 0.46–0.50 s | 0.87 s | ~2–4 s | smooth, much better accuracy |
| `medium.en` | 1.1–1.3 s | 2.1 s | ~6.5 s | laggy: use it with `live = "off"` |

On the CPU, use `base.en` or `tiny.en` with `live = "off"`.

## Configuration

`~/.config/dictate/config.toml`. Every key is optional; [`config.example.toml`](config.example.toml)
lists them all with their defaults. The ones you're most likely to change:

| key | default | |
|---|---|---|
| `model` | `"small.en"` | see [Choosing a model](#choosing-a-model) |
| `live` | `"type"` | `type`: words appear as you speak · `preview`: live text only in the overlay, typed when you stop · `off`: transcribe once at the end |
| `initial_prompt` | `""` | names and jargon you use, e.g. `"Hyprland, Quickshell, Arch Linux"`. Noticeably helps accuracy |
| `phrase_pause` | `0.6` | a pause this long (seconds) ends a phrase and triggers its final pass |
| `beam_size` | `5` | beam width for each phrase's final pass (live passes are always greedy) |
| `output` | `"type"` | `paste` uses the clipboard (restored afterwards) for apps that drop typed characters; implies `live = "preview"` |
| `silence_stop_seconds` | `0` | e.g. `2.0` to stop by itself after 2 s of silence |
| `audio_target` | `""` | which mic to use (see `wpctl status`); empty = default |
| `glow`, `wallpaper` | `true`, `"auto"` | glow on/off; where its colours come from (`auto` = end-4 *ii*'s wallpaper, an image path, or `""` for the theme colours) |
| `theme_colors` | *ii*'s `colors.json` | Material/matugen-style colours for the pill; a neutral dark theme if missing |

## How it works

- **No resident daemon.** A key press starts `pw-record` first, then the overlay. The model loads in
  a background thread *while you talk*, with CUDA warm-up hidden behind your speech.
- **Live transcription.** The audio is split into phrases at pauses. While a phrase is being spoken
  it's re-decoded every `live_interval` (0.5 s), and words that two passes in a row agree on are
  typed right away (LocalAgreement); the word still being spoken waits. When the phrase ends, one
  careful beam-search pass, with your earlier phrases as context, gives the final text, and any typed
  word it disagrees with is fixed with backspaces. Pressing stop only waits for the last phrase.
- **No hallucinations on silence.** Phrases without speech are never decoded, so there's no stray
  "Thank you.".
- **Safe typing.** Text is typed with `wtype` only once Super, Ctrl, Alt and Shift are physically
  released (read from evdev), so it can't trigger your Super+letter shortcuts.
- **Offline.** The model is never fetched from the network while you dictate (`HF_HUB_OFFLINE`).
- **Overlay.** `qs -p overlay/shell.qml` is a separate Quickshell instance: a layer-shell overlay with
  `keyboardFocus: None`, so focus stays in your text box. Only the pill takes clicks. The glow uses the
  three most vivid hues of your wallpaper, read with ImageMagick and cached in
  `~/.cache/dictate/glow.json` until the wallpaper changes.

## Troubleshooting

- **Logs:** `~/.local/state/dictate.log`. For verbose output, run `DICTATE_DEBUG=1 dictate` from a terminal.
- **`input` group:** without it, dictate can't see whether your modifier keys are still held and
  waits a fixed 150 ms instead. Fix it with `sudo usermod -aG input $USER`, then log in again.
- **An app drops or garbles characters:** set `type_delay_ms = 3`, or `output = "paste"`.
- **Wrong microphone:** set `audio_target` to a node name from `wpctl status`.
- **No GPU or CUDA errors:** it falls back to the CPU automatically; `device = "cpu"` forces it.

## Testing without a mic or a desktop

```sh
# raw s16le 16 kHz mono in, text printed, no overlay, nothing typed
ffmpeg -i speech.wav -ac 1 -ar 16000 -f s16le clip.raw
DICTATE_TEST_AUDIO=clip.raw DICTATE_NO_OVERLAY=1 DICTATE_DRY_RUN=1 DICTATE_DEBUG=1 .venv/bin/python dictate.py
```

## License

[MIT](LICENSE)
