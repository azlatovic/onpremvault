#!/bin/bash
# Moves the status page and the mails of an older installation into a container of their own.
# install.sh runs these steps as root, in the worker (W) or in the new admin (A):
#
#   W: give ADMIN_ADDRESS     stop page and mails, pack what the admin needs, answer the admin
#   A: take WORKER_ADDRESS    unpack it, connect with the worker, compare everything
#   W: done                   from now on only a worker; forget the passwords of the page
#   A: done                   send the mails from here
#   W: undo                   after a failure of give or take: page and mails are back here
#
# Nothing here reads or writes /data.
set -euo pipefail
umask 022
# shellcheck source-path=SCRIPTDIR source=common.sh
. "$(dirname "$0")/common.sh"

[ "$(id -u)" = 0 ] || fail "run this as root"
! command -v pveversion >/dev/null || fail "this is a Proxmox host; run install.sh instead"
role=$(read_role)
cd /

readonly FILES=(state/workers state/notify.json config/workers config/smtp.json secrets/workers
    secrets/smtp-password.json secrets/web-password.json)
readonly SETTINGS_TO_MOVE=(OPV_WEB_HOSTS OPV_WEB_PORT OPV_STATUS_MAX_AGE_HOURS)

# Attempts that are finished up to a number, and their sums.
totals() { # totals HISTORY_FILE [LAST]
    # As its owner, because SQLite may create files next to it.
    runuser -u opv -- python3 - "$@" <<'PYTHON'
import sqlite3
import sys

db = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
done = "FROM attempts WHERE finished IS NOT NULL"
last = sys.argv[2] if len(sys.argv) > 2 else db.execute(f"SELECT coalesce(max(id), 0) {done}").fetchone()[0]
sums = ", ".join(f"coalesce(sum({name}), 0)" for name in ("items", "size", "added", "changed", "deleted", "errors"))
print(last, *db.execute(f"SELECT count(*), {sums} {done} AND id <= ?", (int(last),)).fetchone())
PYTHON
}

give() {
    [ "$role" = both ] || fail "this container is no older installation"
    has_archive || fail "this container has no archive"
    if backup_is_running; then
        echo "opv is working on the archive; try again when it has ended" >&2
        exit $BUSY
    fi
    step "Page and mails stop here"
    systemctl stop opv-notify.timer
    # Never in the middle of a mail: it would be sent again.
    for _ in $(seq 330); do
        [ "$(systemctl is-active opv-notify.service)" = activating ] || break
        sleep 1
    done
    systemctl stop opv-notify.service opv-web.service

    step "Packing what the admin needs"
    rm -rf $MOVE
    install -d -m 0700 $MOVE $MOVE/more
    (
        umask 077
        for name in "${SETTINGS_TO_MOVE[@]}"; do echo "$name=\"$(setting "$name")\""; done >$MOVE/more/settings
        setting OPV_ARCHIVE_ID >$MOVE/more/archive
        if [ -s $TUNNEL_KEYS ]; then cp $TUNNEL_KEYS $MOVE/more/tunnel_keys; fi
        [ ! -e $HOME_DIR/state/history.sqlite ] || totals $HOME_DIR/state/history.sqlite >$MOVE/more/totals
        found=()
        for path in "${FILES[@]}"; do [ ! -e "$HOME_DIR/$path" ] || found+=("$path"); done
        tar -C $HOME_DIR -cf $MOVE/move.tar "${found[@]}" -C $MOVE more
    )

    step "Only $1 may ask this worker"
    set_setting OPV_WORKER_HOST "0.0.0.0"
    set_setting OPV_WORKER_ADMIN "$1"
    systemctl restart opv-worker.service
    worker_runs || fail "the worker does not start"
}

take() {
    [ "$role" = admin-new ] || fail "this admin is in use already"
    [ -s $MOVE/move.tar ] || fail "$MOVE/move.tar is missing"
    systemctl stop opv-web.service
    step "Unpacking"
    rm -rf $MOVE/files
    install -d -m 0700 $MOVE/files
    tar -C $MOVE/files --no-same-owner -xf $MOVE/move.tar
    for path in "${FILES[@]}"; do
        rm -rf "${HOME_DIR:?}/$path"
        [ -e "$MOVE/files/$path" ] || continue
        cp -a "$MOVE/files/$path" "$HOME_DIR/$path"
        chown -R opv:opv "$HOME_DIR/$path"
    done
    while IFS='=' read -r name value; do
        value=${value#\"} value=${value%\"}
        [ -z "$value" ] || set_setting "$name" "$value"
    done <$MOVE/files/more/settings
    if [ -e $MOVE/files/more/tunnel_keys ] && [ ! -s $TUNNEL_KEYS ]; then
        install -m 0644 $MOVE/files/more/tunnel_keys $TUNNEL_KEYS
    fi

    step "Connecting with the worker at $1"
    archive=$(cat $MOVE/files/more/archive)
    python3 - "$HOME_DIR/config/workers/$archive.json" "$1" <<'PYTHON'
import json
import sys

with open(sys.argv[1], "r+") as file:  # keeps owner and mode
    data = json.load(file) | {"address": sys.argv[2]}
    file.seek(0)
    file.truncate()
    json.dump(data, file, indent=2)
PYTHON
    # This checks the certificate, the token, the archive ID and the tenant ID.
    if ! workers_answer; then
        /usr/local/bin/opv workers >&2 || true
        fail "the admin cannot use the worker. Is there a firewall between the containers?"
    fi

    step "Comparing the history"
    if [ -e $MOVE/files/more/totals ]; then
        read -r last expected <$MOVE/files/more/totals
        now=$(totals "$HOME_DIR/state/workers/$archive/history.sqlite" "$last")
        [ "$now" = "$last $expected" ] || fail "the history differs: $now, not $last $expected"
        echo "The same ${expected%% *} attempts in both."
    fi
    systemctl start opv-web.service
    page_answers || fail "the status page does not start"
}

finish() {
    case $role in
        both | worker)
            # From here on, this container is a worker. Everything after it can be repeated.
            role=worker
            write_role worker
            install_units "$(readlink $APP/current)"
            forget_admin
            systemctl disable --quiet --now ssh.service 2>/dev/null || true
            ;;
        admin-new | admin)
            write_role admin
            if [ -s $TUNNEL_KEYS ]; then
                getent passwd tunnel >/dev/null ||
                    useradd --system --uid 851 --user-group --home-dir /nonexistent --no-create-home \
                        --shell /usr/sbin/nologin --password '*' tunnel
                systemctl enable --quiet --now ssh.service
            fi
            systemctl enable --quiet --now opv-notify.timer
            ;;
    esac
    rm -rf $MOVE
}

undo() {
    [ "$role" = both ] || fail "there is nothing to undo"
    step "Page and mails start here again"
    set_setting OPV_WORKER_HOST ""
    set_setting OPV_WORKER_ADMIN ""
    systemctl restart opv-worker.service
    systemctl start opv-web.service opv-notify.timer
    rm -rf $MOVE
    page_answers || fail "the status page does not start; see: journalctl -u opv-web"
}

case ${1:-} in
    give) give "${2:?}" ;;
    take) take "${2:?}" ;;
    done) finish ;;
    undo) undo ;;
    *) fail "unknown step" ;;
esac
