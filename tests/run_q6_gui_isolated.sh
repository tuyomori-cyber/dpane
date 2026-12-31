#!/bin/sh
# The GUI test must not connect to or write into the user's real session.
set -eu
DPANE_E_ARCHIVE_REL=${DPANE_E_ARCHIVE_REL-}
case "$DPANE_E_ARCHIVE_REL" in /*|*..*) echo "archive path must be relative to the repository" >&2; exit 1 ;; esac
DPANE_TEST_ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
exec bwrap --unshare-all --die-with-parent \
    --ro-bind / / --tmpfs /home --tmpfs /tmp --tmpfs /run --proc /proc --dev /dev \
    --ro-bind "$DPANE_TEST_ROOT" /mnt --chdir /mnt --clearenv \
    --setenv PATH /usr/bin:/bin \
    --setenv HOME /tmp/session/home \
    --setenv XDG_CONFIG_HOME /tmp/session/config \
    --setenv XDG_DATA_HOME /tmp/session/data \
    --setenv XDG_CACHE_HOME /tmp/session/cache \
    --setenv XDG_STATE_HOME /tmp/session/state \
    --setenv XDG_RUNTIME_DIR /tmp/session/runtime \
    --setenv XDG_CONFIG_DIRS /etc/xdg \
    --setenv XDG_DATA_DIRS /usr/local/share:/usr/share \
    --setenv XDG_CURRENT_DESKTOP XFCE --setenv XDG_SESSION_TYPE x11 \
    --setenv NO_AT_BRIDGE 1 --setenv PYTHONDONTWRITEBYTECODE 1 \
    --setenv DPANE_Q6_ISOLATED 1 --setenv DPANE_E_ARCHIVE "${DPANE_E_ARCHIVE_REL:+/mnt/$DPANE_E_ARCHIVE_REL}" \
    --setenv DBUS_SYSTEM_BUS_ADDRESS unix:path=/tmp/nonexistent-system-bus \
    /bin/sh -c '
        set -eu
        umask 077
        mkdir -p "$HOME" "$XDG_CONFIG_HOME" "$XDG_DATA_HOME" "$XDG_CACHE_HOME" "$XDG_STATE_HOME" "$XDG_RUNTIME_DIR"
        test ! -e /home/tuyomori
        test ! -e /run/user
        if touch /etc/dpane-q6-write-check 2>/dev/null; then
            echo "system filesystem is unexpectedly writable" >&2
            exit 1
        fi
        exec dbus-run-session -- xvfb-run -a /usr/bin/python3 -m unittest tests.test_q6_gui_isolated -v
    '
