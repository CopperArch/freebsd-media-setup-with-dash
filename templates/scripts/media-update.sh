#!/bin/sh
#
# freebsd-media-update — bring this media server up to the latest version
# published on GitHub. Installed as /usr/local/libexec/freebsd-media-update;
# the dashboard offers new versions in a popup (Update / Skip / Later) and its
# Update button runs this through the repair server (which is root).
#
#   freebsd-media-update --check   compare versions; changes nothing, needs no root
#   freebsd-media-update --notes   print the published CHANGELOG.md (no root)
#   freebsd-media-update           download the latest version and apply it (root)
#   freebsd-media-update --force   apply even when the versions already match
#
# An update replaces the project in /usr/local/freebsd-media-setup and re-runs
# its installer with the profile saved at install time, so new scripts,
# templates and the nightly routine actually land. Media, settings and the
# profile are kept. Packages and FreeBSD itself are not touched (that is
# `pkg upgrade` / `freebsd-update`).
#
# --check prints the three lines the dashboard parses:
#   installed=<version|unknown>
#   latest=<version|unknown>
#   available=<yes|no|unknown>

set -u

REPO="${MEDIA_REPO_SLUG:-CopperArch/freebsd-media-setup-with-dash}"
BRANCH="${MEDIA_BRANCH:-master}"
PROJ=/usr/local/freebsd-media-setup
LOG=/var/log/freebsd-media-update.log
RAW="https://raw.githubusercontent.com/$REPO/$BRANCH"
TARBALL="https://github.com/$REPO/archive/refs/heads/$BRANCH.tar.gz"
PROFILE=/root/.config/freebsd-media-setup/profile-used.yaml

say() { printf '%s\n' "$*"; }

installed_version()
{
    if [ -r "$PROJ/VERSION" ]; then head -n 1 "$PROJ/VERSION" | tr -d '[:space:]'; else printf unknown; fi
}

latest_version()
{
    v=$(fetch -T 20 -qo - "$RAW/VERSION" 2>/dev/null | head -n 1 | tr -d '[:space:]')
    case "$v" in
        [0-9]*.[0-9]*) printf '%s' "$v" ;;
        *)             printf unknown ;;
    esac
}

# yes when $2 is a strictly newer dotted version than $1
is_newer()
{
    [ "$1" = "$2" ] && return 1
    newest=$(printf '%s\n%s\n' "$1" "$2" | sort -t . -k1,1n -k2,2n -k3,3n | tail -n 1)
    [ "$newest" = "$2" ]
}

check()
{
    inst=$(installed_version)
    late=$(latest_version)
    say "installed=$inst"
    say "latest=$late"
    if [ "$late" = unknown ]; then
        say "available=unknown"
    elif [ "$inst" = unknown ] || is_newer "$inst" "$late"; then
        say "available=yes"
    else
        say "available=no"
    fi
}

notes()
{
    fetch -T 20 -qo - "$RAW/CHANGELOG.md" 2>/dev/null
}

python_bin()
{
    for p in python3.11 python3.12 python3; do
        command -v "$p" >/dev/null 2>&1 && { printf '%s' "$p"; return 0; }
    done
    return 1
}

apply()
{
    FORCE="$1"
    [ "$(id -u)" -eq 0 ] || { say "freebsd-media-update must run as root (try: doas $0)"; return 1; }
    [ -r "$PROFILE" ] || { say "no saved install profile at $PROFILE — run the setup once (./setup.sh) so updates know your settings"; return 1; }
    inst=$(installed_version)
    late=$(latest_version)
    if [ "$late" = unknown ]; then
        say "could not reach GitHub to read the latest version — nothing changed"
        return 1
    fi
    if [ "$FORCE" != yes ] && [ "$inst" != unknown ] && ! is_newer "$inst" "$late"; then
        say "version $inst is already the latest"
        return 0
    fi
    say "updating $inst -> $late"
    printf '\n=== %s  update %s -> %s ===\n' "$(date)" "$inst" "$late" >>"$LOG"

    WORK=$(mktemp -d /var/tmp/media-update.XXXXXX) || { say "could not create a work directory"; return 1; }
    trap 'rm -rf "$WORK"' EXIT INT TERM
    if ! fetch -T 60 -qo "$WORK/src.tar.gz" "$TARBALL" 2>>"$LOG"; then
        say "download failed — nothing changed"
        return 1
    fi
    if ! tar -xzf "$WORK/src.tar.gz" -C "$WORK" 2>>"$LOG"; then
        say "the download did not unpack — nothing changed"
        return 1
    fi
    SRC=$(find "$WORK" -mindepth 1 -maxdepth 1 -type d | head -n 1)
    # Refuse anything that is not a complete project before touching the
    # installed one.
    for need in VERSION install.py lib/steps.py templates/daily-routine.sh \
                templates/scripts/media-update.sh; do
        [ -e "$SRC/$need" ] || { say "the download is incomplete ($need missing) — nothing changed"; return 1; }
    done

    # Keep the previous project next to it until the new one is in place.
    rm -rf "$PROJ.previous"
    [ -d "$PROJ" ] && cp -a "$PROJ" "$PROJ.previous"
    install -d "$PROJ"
    # A git checkout keeps its history: only the working files are replaced.
    if ! (cd "$SRC" && tar -cf - .) | (cd "$PROJ" && tar -xf -) 2>>"$LOG"; then
        say "copying the new version failed — putting the previous one back"
        rm -rf "$PROJ" && mv "$PROJ.previous" "$PROJ"
        return 1
    fi

    # Replace this script by rename, never in place: sh is still reading it.
    install -m 555 "$SRC/templates/scripts/media-update.sh" \
        /usr/local/libexec/freebsd-media-update.new \
        && mv -f /usr/local/libexec/freebsd-media-update.new /usr/local/libexec/freebsd-media-update

    PY=$(python_bin) || { say "python not found"; return 1; }
    say "re-applying with your saved settings (this can take a few minutes)"
    if "$PY" "$PROJ/install.py" --cli --profile "$PROFILE" --yes >>"$LOG" 2>&1; then
        rm -f /var/db/freebsd-media-update.skip
        say "now version $late"
        return 0
    fi
    say "updated to $late, but the installer reported problems — see $LOG"
    return 1
}

main()
{
    case "${1:-}" in
        --check)   check ;;
        --notes)   notes ;;
        --force)   apply yes ;;
        "")        apply no ;;
        -h|--help) sed -n '3,12p' "$0" | sed 's/^# \{0,1\}//' ;;
        *)         say "usage: freebsd-media-update [--check|--notes|--force]"; return 2 ;;
    esac
}

# Everything above is parsed before anything runs, so replacing the file
# mid-update cannot change the code that is executing.
main "$@"
exit $?
