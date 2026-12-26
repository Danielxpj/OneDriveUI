#!/usr/bin/env bash
# OneDriveUI in one command:
#
#     curl -fsSL https://raw.githubusercontent.com/Danielxpj/OneDriveUI/master/install.sh | bash
#
# Downloads OneDriveUI and hands over to scripts/install.sh, which does the
# actual work and takes the same options (after `bash -s --` when piped):
# --check, --yes, --no-deps, --uninstall, --help. Run it again to update.
#
# From a checkout, ./install.sh installs that checkout and downloads nothing.
#
# The copy goes to ~/.local/share/onedriveui-app, or to $ONEDRIVEUI_DIR. When
# OneDriveUI is already installed from somewhere else, that copy is updated
# instead: two copies would fight over one launcher and one set of services.

set -euo pipefail

URL="${ONEDRIVEUI_REPO:-https://github.com/Danielxpj/OneDriveUI}"
BRANCH="master"
LINK="${BINDIR:-$HOME/.local/bin}/onedriveui"

die() { printf '%s\n' "$@" >&2; exit 1; }

# Run the real installer. Piped, stdin is this script and not the keyboard, so
# its questions are asked on the terminal, when there is one.
installer() {
    local dir="$1"; shift
    if [ ! -t 0 ] && { : </dev/tty; } 2>/dev/null; then
        bash "$dir/scripts/install.sh" "$@" </dev/tty
    else
        bash "$dir/scripts/install.sh" "$@"
    fi
}

# The checkout the installed launcher belongs to, or nothing.
installed_dir() {
    local target
    target="$(readlink "$LINK" 2>/dev/null)" || return 0
    target="${target%/.venv/bin/onedriveui}"
    if [ -f "$target/scripts/install.sh" ]; then printf '%s' "$target"; fi
}

update() {
    local dir="$1"
    git -C "$dir" rev-parse --git-dir >/dev/null 2>&1 \
        || die "$dir exists and is not a git checkout; not touching it."
    [ "$(git -C "$dir" symbolic-ref --short -q HEAD)" = "$BRANCH" ] \
        || die "$dir is not on the $BRANCH branch; update it by hand."
    [ -z "$(git -C "$dir" status --porcelain --untracked-files=no)" ] \
        || die "$dir has changes of your own; commit or undo them first."
    printf 'Updating %s\n' "$dir"
    git -C "$dir" fetch --quiet "$URL" "$BRANCH"
    git -C "$dir" merge --quiet --ff-only FETCH_HEAD \
        || die "$dir has commits that $URL does not; update it by hand."
}

# In a function, so that a download cut short runs nothing at all.
main() {
    local here="" dir arg action=install before after
    if [ -n "${BASH_SOURCE[0]:-}" ] && [ -f "${BASH_SOURCE[0]}" ]; then
        here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
        if [ -f "$here/scripts/install.sh" ]; then
            installer "$here" "$@"
            return
        fi
    fi

    for arg in "$@"; do
        case "$arg" in
            --uninstall) action=uninstall ;;
            --check|--dry-run|--help|-h) action=look ;;
        esac
    done

    dir="${ONEDRIVEUI_DIR:-$(installed_dir)}"
    dir="${dir:-${XDG_DATA_HOME:-$HOME/.local/share}/onedriveui-app}"

    if [ "$action" = uninstall ]; then
        [ -f "$dir/scripts/install.sh" ] || die "OneDriveUI is not installed in $dir."
        installer "$dir" "$@"
        printf '  The downloaded program is still in %s\n' "$dir"
        return
    fi

    command -v git >/dev/null 2>&1 \
        || die "git is needed to download OneDriveUI. Install it and run this again."

    if [ "$action" = look ]; then           # changes nothing, so keeps nothing
        TMP="$(mktemp -d)"
        trap 'rm -rf "$TMP"' EXIT
        git clone --quiet --depth 1 --branch "$BRANCH" "$URL" "$TMP/app"
        installer "$TMP/app" "$@"
        return
    fi

    before=""
    if [ -e "$dir" ]; then
        before="$(git -C "$dir" rev-parse HEAD 2>/dev/null || true)"
        update "$dir"
    else
        printf 'Downloading OneDriveUI to %s\n' "$dir"
        mkdir -p "$(dirname "$dir")"
        git clone --quiet --branch "$BRANCH" "$URL" "$dir"
    fi
    installer "$dir" "$@"

    after="$(git -C "$dir" rev-parse HEAD)"
    if [ -n "$before" ] && [ "$before" != "$after" ] \
            && systemctl --user is-active --quiet onedriveui.service 2>/dev/null; then
        # The client only; the mount and its uploads are other services.
        systemctl --user restart onedriveui.service
        printf '  Restarted the running client, so that it uses the new version.\n'
    fi
}

main "$@"
