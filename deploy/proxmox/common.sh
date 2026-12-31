# shellcheck shell=bash
# Used by setup.sh and split.sh, inside a container.

export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export LC_ALL=C.UTF-8   # always there; the locale of the host may not be

readonly APP=/opt/onpremvault
readonly HOME_DIR=/var/lib/onpremvault
readonly SECRETS=$HOME_DIR/secrets
readonly SETTINGS=/etc/onpremvault/opv.env
readonly ROLE_FILE=/etc/onpremvault/role
# shellcheck disable=SC2034  # used by both scripts
readonly TUNNEL_KEYS=/etc/ssh/opv_tunnel_keys   # also in sshd.conf
# shellcheck disable=SC2034
readonly MOVE=/root/opv-move
readonly UNITS=/etc/systemd/system
readonly BUSY=3         # exit code: a backup is running, nothing was changed

fail() {
    echo "ERROR: $*" >&2
    exit 2
}
step() { echo "--- $*"; }

# worker: archive and backups. admin: page and mails. admin-new: an admin that does not have the
# data of an older installation yet. both: an installation from before there were two containers.
read_role() {
    if [ -e $ROLE_FILE ]; then
        cat $ROLE_FILE
    elif [ -e $SETTINGS ]; then
        echo both
    fi
}
write_role() {
    echo "$1" >$ROLE_FILE.new
    mv $ROLE_FILE.new $ROLE_FILE
}
has_worker() { [ "$role" = worker ] || [ "$role" = both ]; }
has_page() { [ "$role" != worker ]; }

# Matches backups of the timer ('opv backup') and of the page ('python -m onpremvault backup').
backup_is_running() {
    pgrep -u opv -f "^$APP/.* (backup|reindex|gc)( |\$)" >/dev/null 2>&1
}

set_setting() { # set_setting NAME VALUE
    { grep -v "^$1=" $SETTINGS || true; } >$SETTINGS.new
    echo "$1=\"$2\"" >>$SETTINGS.new
    chown root:opv $SETTINGS.new
    chmod 0640 $SETTINGS.new
    mv $SETTINGS.new $SETTINGS
}
setting() ( # setting NAME [DEFAULT]
    # shellcheck source=/dev/null
    . $SETTINGS
    echo "${!1:-${2:-}}"
)
has_archive() { grep -q '^OPV_ARCHIVE_ID=.' $SETTINGS; }

belongs_here() { # belongs_here UNIT: is it for the role of this container?
    case $1 in
        opv-web.* | opv-notify.*) has_page ;;
        *) has_worker ;;
    esac
}

install_units() { # install_units VERSION_FOLDER: exactly those of this version and role
    local path unit source=$1/source/deploy/proxmox/units
    for path in $UNITS/opv-*.service $UNITS/opv-*.timer; do
        unit=${path##*/}
        [ -e "$path" ] || continue
        if ! belongs_here "$unit" || [ ! -e "$source/$unit" ]; then
            systemctl disable --quiet --now "$unit" 2>/dev/null || true
            rm -f "$path"
        fi
    done
    for path in "$source"/opv-*; do
        if belongs_here "${path##*/}"; then install -m 0644 "$path" $UNITS/; fi
    done
    systemctl daemon-reload
}

answers() { # answers URL SECONDS: any answer counts, also a refusal; the certificate is not checked
    for _ in $(seq "$2"); do
        if python3 -c 'import ssl, sys, urllib.error, urllib.request as u
try:
    u.urlopen(sys.argv[1], timeout=3, context=ssl._create_unverified_context())
except urllib.error.HTTPError:
    pass' "$1" 2>/dev/null; then return 0; fi
        sleep 1
    done
    return 1
}
page_answers() { answers "https://127.0.0.1:$(setting OPV_WEB_PORT 8443)/login" 20; }
worker_runs() { answers "https://127.0.0.1:$(setting OPV_WORKER_PORT 8444)/v1/info" 20; }

workers_answer() { # and accept the token that the page has
    local result
    for _ in $(seq 15); do
        result=0
        /usr/local/bin/opv workers >/dev/null 2>&1 || result=$?
        [ "$result" != 0 ] || return 0
        [ "$result" != 2 ] || return 1 # the page knows no worker yet
        sleep 1
    done
    return 1
}

# What only the admin needs. In a worker, it is left over from before there were two containers.
forget_admin() {
    rm -rf $SECRETS/web-password.json $SECRETS/smtp-password.json $SECRETS/workers \
        $HOME_DIR/config/smtp.json $HOME_DIR/config/workers $TUNNEL_KEYS
}
