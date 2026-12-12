#!/usr/bin/env bash
# hyprdictate installer: local, real-time speech-to-text for Hyprland + Quickshell.
#
#   git clone https://github.com/aditya-gupta-dev/hyprdictate && cd hyprdictate && ./install.sh
#   # or
#   curl -fsSL https://raw.githubusercontent.com/aditya-gupta-dev/hyprdictate/main/install.sh | bash
#
# Options:
#   --cpu            don't install the CUDA (cuBLAS) wheels; run whisper on the CPU
#   --model NAME     whisper model to download and use (default: small.en)
#                    tiny.en | base.en | small.en | medium.en | distil-small.en | ... (multilingual: base, small)
#   --bind           also add Super+Shift+Space / Super+Ctrl+Space binds to your Hyprland config
#   --uninstall      remove the launcher, venv and binds added by --bind (keeps your config)
#   --purge          with --uninstall: also remove the config, glow cache and log
#   -h, --help
set -euo pipefail

REPO_URL="https://github.com/aditya-gupta-dev/hyprdictate"
INSTALL_DIR="${DICTATE_HOME:-${XDG_DATA_HOME:-$HOME/.local/share}/dictate}"
BIN_DIR="$HOME/.local/bin"
CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/dictate"
HYPR_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/hypr"
MARK=">>> dictate keybinds >>>" # wrapped in "# " (conf) or "-- " (lua) comments
MARK_END="<<< dictate keybinds <<<"

GPU=auto MODEL=small.en BIND=0 UNINSTALL=0 PURGE=0
while (($#)); do
    case "$1" in
        --cpu) GPU=no ;;
        --model) MODEL="${2:?--model needs a name}"; shift ;;
        --bind) BIND=1 ;;
        --uninstall) UNINSTALL=1 ;;
        --purge) PURGE=1 ;;
        -h | --help) sed -n '2,17p' "${BASH_SOURCE[0]:-$0}" 2>/dev/null | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) echo "unknown option: $1 (try --help)" >&2; exit 2 ;;
    esac
    shift
done

if [[ -t 1 ]]; then B=$'\e[1m' G=$'\e[32m' Y=$'\e[33m' R=$'\e[31m' N=$'\e[0m'; else B= G= Y= R= N=; fi
say() { printf '%s==>%s %s\n' "$B$G" "$N" "$*"; }
warn() { printf '%swarn:%s %s\n' "$B$Y" "$N" "$*" >&2; }
die() { printf '%serror:%s %s\n' "$B$R" "$N" "$*" >&2; exit 1; }
have() { command -v "$1" >/dev/null 2>&1; }

# Hyprland config flavour: Lua (hyprland.lua) or classic (hyprland.conf)
bind_file() {
    if [[ -f $HYPR_DIR/hyprland.lua ]]; then
        if [[ -f $HYPR_DIR/custom/keybinds.lua ]]; then echo "$HYPR_DIR/custom/keybinds.lua"; else echo "$HYPR_DIR/hyprland.lua"; fi
    elif [[ -f $HYPR_DIR/custom/keybinds.conf ]]; then echo "$HYPR_DIR/custom/keybinds.conf" # end-4 dots (conf era)
    else echo "$HYPR_DIR/hyprland.conf"; fi
}
bind_lines() {
    local cmd="$BIN_DIR/dictate"
    if [[ $1 == *.lua ]]; then
        cat <<EOF
hl.bind("SUPER + SHIFT + Space", hl.dsp.exec_cmd("$cmd toggle"), { description = "Dictate: speech to text" })
hl.bind("SUPER + CTRL + Space", hl.dsp.exec_cmd("$cmd cancel"), { description = "Dictate: cancel" })
EOF
    else
        cat <<EOF
bind = SUPER SHIFT, SPACE, exec, $cmd toggle
bind = SUPER CTRL, SPACE, exec, $cmd cancel
EOF
    fi
}
strip_binds() { # remove a previously added block (between markers) from $1
    [[ -f $1 ]] && grep -qF "$MARK" "$1" || return 0
    sed -i "\|$MARK|,\|$MARK_END|d" "$1"
}

# ------------------------------------------------------------------ uninstall
if ((UNINSTALL)); then
    MANAGED_DIR="$INSTALL_DIR" # the clone the curl-installer makes; the only folder we ever delete whole
    if [[ -L $BIN_DIR/dictate ]]; then # find the real install (checkout or clone) via the launcher
        INSTALL_DIR="$(dirname "$(readlink -f "$BIN_DIR/dictate")")"
        "$BIN_DIR/dictate" cancel 2>/dev/null || true
    fi
    rm -f "$BIN_DIR/dictate"
    for f in "$HYPR_DIR/hyprland.lua" "$HYPR_DIR/custom/keybinds.lua" "$HYPR_DIR/custom/keybinds.conf" "$HYPR_DIR/hyprland.conf"; do
        strip_binds "$f"
    done
    if [[ $INSTALL_DIR == "$MANAGED_DIR" && -d $INSTALL_DIR/.git ]]; then
        rm -rf "$INSTALL_DIR"
        say "removed $INSTALL_DIR"
    else # your own checkout: only remove what the installer added to it
        rm -rf "$INSTALL_DIR/.venv"
        say "removed $INSTALL_DIR/.venv (your checkout itself is left alone)"
    fi
    if ((PURGE)); then
        rm -rf "$CONFIG_DIR" "${XDG_CACHE_HOME:-$HOME/.cache}/dictate" "${XDG_STATE_HOME:-$HOME/.local/state}/dictate.log"
        say "removed config, glow cache and log"
    else
        say "config kept in $CONFIG_DIR (add --purge to remove it)"
    fi
    say "uninstalled. Whisper models stay in ~/.cache/huggingface/hub (models--Systran--faster-whisper-*)"
    exit 0
fi

# ------------------------------------------------------------------ dependencies
say "checking dependencies"
missing=()
for c in qs:quickshell pw-record:pipewire wtype:wtype flock:util-linux setsid:util-linux; do
    have "${c%%:*}" || missing+=("${c#*:}")
done
have wl-copy || warn "wl-clipboard not found: only needed for output = \"paste\""
have magick || warn "imagemagick not found: the glow will use your theme colours instead of the wallpaper's"
have hyprctl || warn "hyprctl not found: dictate is built for Hyprland (other wlroots compositors may work)"
if ((${#missing[@]})); then
    pkgs=$(printf '%s\n' "${missing[@]}" | sort -u | tr '\n' ' ')
    warn "missing: $pkgs"
    if have pacman; then warn "Arch: sudo pacman -S --needed pipewire wtype wl-clipboard util-linux && yay -S quickshell-git"; fi
    if have dnf; then warn "Fedora: sudo dnf install pipewire-utils wtype wl-clipboard util-linux (quickshell: COPR errornointernet/quickshell)"; fi
    if have apt; then warn "Debian/Ubuntu: sudo apt install pipewire-bin wtype wl-clipboard util-linux (quickshell: build from source)"; fi
    die "install the packages above, then re-run"
fi
if ! have uv; then
    warn "uv not found; installing it to ~/.local/bin (https://docs.astral.sh/uv/)"
    curl -LsSf https://astral.sh/uv/install.sh | sh
    export PATH="$HOME/.local/bin:$PATH"
    have uv || die "uv install failed"
fi

# ------------------------------------------------------------------ source
SRC="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" 2>/dev/null && pwd || true)"
if [[ -n $SRC && -f $SRC/dictate.py && -f $SRC/overlay/shell.qml ]]; then
    INSTALL_DIR="$SRC" # running from a checkout: install in place
else
    have git || die "git is required"
    if [[ -d $INSTALL_DIR/.git ]]; then
        say "updating $INSTALL_DIR"
        git -C "$INSTALL_DIR" pull --ff-only
    else
        say "cloning into $INSTALL_DIR"
        git clone --depth 1 "$REPO_URL" "$INSTALL_DIR"
    fi
fi
cd "$INSTALL_DIR"

# ------------------------------------------------------------------ python env
if [[ $GPU == auto ]]; then
    if have nvidia-smi && nvidia-smi -L >/dev/null 2>&1; then GPU=yes; else GPU=no; fi
fi
extra=()
if [[ $GPU == yes ]]; then
    say "NVIDIA GPU found: installing faster-whisper + cuBLAS 12 wheels (no system CUDA needed)"
    extra=(--extra gpu)
else
    say "installing faster-whisper (CPU)"
fi
uv sync --locked "${extra[@]}" 2>/dev/null || uv sync "${extra[@]}"

# ------------------------------------------------------------------ model + smoke test
say "downloading model '$MODEL' and loading it once"
DEVICE=$([[ $GPU == yes ]] && echo auto || echo cpu)
DICTATE_CHECK_MODEL="$MODEL" DICTATE_CHECK_DEVICE="$DEVICE" .venv/bin/python - <<'EOF'
import os, sys, time
sys.path.insert(0, os.getcwd())
import dictate
from faster_whisper.utils import download_model
download_model(os.environ["DICTATE_CHECK_MODEL"])
cfg = dict(dictate.DEFAULTS, model=os.environ["DICTATE_CHECK_MODEL"], device=os.environ["DICTATE_CHECK_DEVICE"])
t = time.monotonic()
loader = dictate.ModelLoader(cfg)
loader.run()
if loader.model is None:
    sys.exit(f"model failed to load: {loader.error}")
print(f"    loaded {loader.desc} in {time.monotonic() - t:.1f}s")
sys.stdout.flush()
os._exit(0)
EOF

# ------------------------------------------------------------------ launcher + config
mkdir -p "$BIN_DIR" "$CONFIG_DIR"
ln -sf "$INSTALL_DIR/dictate" "$BIN_DIR/dictate"
chmod +x "$INSTALL_DIR/dictate"
say "launcher: $BIN_DIR/dictate"
case ":$PATH:" in *":$BIN_DIR:"*) ;; *) warn "$BIN_DIR is not in PATH (the keybinds use the full path, so they still work)" ;; esac

if [[ ! -f $CONFIG_DIR/config.toml ]]; then
    dev_sub='s/^device = "auto" /device = "auto" /'
    [[ $GPU == yes ]] || dev_sub='s/^device = "auto" /device = "cpu"  /'
    sed -e "s/^model = \"[^\"]*\"/model = \"$MODEL\"/" -e "$dev_sub" \
        config.example.toml >"$CONFIG_DIR/config.toml"
    say "config: $CONFIG_DIR/config.toml"
else
    say "keeping existing config: $CONFIG_DIR/config.toml"
fi

if ! id -nG | tr ' ' '\n' | grep -qx input; then
    warn "you're not in the 'input' group: dictate can't see whether Super is still held before"
    warn "typing, so it waits a fixed 150 ms instead. Optional fix: sudo usermod -aG input \$USER (then re-login)"
fi
if [[ ! -f "$HOME/.local/state/quickshell/user/generated/colors.json" ]]; then
    echo "    tip: set theme_colors in the config to your matugen colors.json to theme the overlay"
fi

# ------------------------------------------------------------------ keybinds
BF="$(bind_file)"
if ((BIND)); then
    [[ -f $BF ]] || die "no Hyprland config at $BF"
    strip_binds "$BF"
    c="#"; [[ $BF == *.lua ]] && c="--"
    { echo "$c $MARK"; bind_lines "$BF"; echo "$c $MARK_END"; } >>"$BF"
    say "added keybinds to $BF (Hyprland reloads it automatically)"
else
    say "add these keybinds to $BF (or re-run with --bind):"
    bind_lines "$BF" | sed 's/^/    /'
fi

cat <<EOF

${B}Done.${N} Press Super+Shift+Space, speak, and press Super+Shift+Space again: the text is typed into the focused window.
Click the pill to stop, right-click to cancel. Log: ~/.local/state/dictate.log
EOF
