#!/bin/bash
# The part of the installation inside the container. install.sh runs it as root; do not run it on
# a Proxmox host. Running it again upgrades to the commit that is checked out in
# /opt/onpremvault/repo. Settings, secrets and the archive in /data are never replaced or deleted.
set -euo pipefail
umask 022
readonly FILES=/opt/onpremvault/repo/deploy/proxmox
# shellcheck source-path=SCRIPTDIR source=common.sh
. "$(dirname "$0")/common.sh"

readonly OWNER=850      # fixed, because the files in /data belong to this number
readonly TUNNEL=851
readonly IMPORT=/root/opv-import

timezone='' tenant='' client='' mailboxes='' sites='' exports=no web_allow='' archive=''
new_role='' admin_address='' backup_time=''
while [ $# -gt 1 ]; do
    case $1 in
        --timezone) timezone=$2 ;;
        --tenant-id) tenant=$2 ;;
        --client-id) client=$2 ;;
        --mailboxes) mailboxes=$2 ;;
        --sites) sites=$2 ;;
        --exports) exports=$2 ;;                # only the first time
        --web-allow) web_allow=$2 ;;
        --archive) archive=$2 ;;
        --role) new_role=$2 ;;                  # only the first time
        --admin-address) admin_address=$2 ;;    # the only one that the worker answers
        --backup-time) backup_time=$2 ;;
        *) fail "unknown option $1" ;;
    esac
    shift 2
done
[ $# -eq 0 ] || fail "unknown option $1"
[ "$(id -u)" = 0 ] || fail "run this as root"
! command -v pveversion >/dev/null || fail "this is a Proxmox host; run install.sh instead"
[ -d "$APP/repo/.git" ] || fail "$APP/repo is missing; run install.sh on the Proxmox host"
role=$(read_role)
role=${role:-$new_role}
case $role in
    worker | admin | admin-new | both) ;;
    *) fail "the role of this container is not known; run install.sh on the Proxmox host" ;;
esac
[ -e "$SETTINGS" ] || ! has_worker || [ -n "$tenant" ] ||
    fail "there are no settings yet; run install.sh"

if backup_is_running; then
    echo "opv is working on the archive; try again when it has ended" >&2
    exit $BUSY
fi

# --- system

step "Packages"
packages=(python3 python3-venv openssl openssh-server ca-certificates tzdata procps
    iproute2 unattended-upgrades)
if ! dpkg-query -W -f '${Status}\n' "${packages[@]}" 2>/dev/null |
    awk '/ installed$/ { n++ } END { exit n != '${#packages[@]}' }'; then
    export DEBIAN_FRONTEND=noninteractive
    apt-get -qq update
    apt-get -qq -y -o Dpkg::Use-Pty=0 install --no-install-recommends "${packages[@]}"
fi

step "Security updates of Debian, every day"
install -m 0644 "$FILES/apt-security.conf" /etc/apt/apt.conf.d/99onpremvault
systemctl enable --quiet --now apt-daily.timer apt-daily-upgrade.timer

step "Time zone $timezone"
[ -n "$timezone" ] && [ -f "/usr/share/zoneinfo/$timezone" ] || fail "unknown time zone '$timezone'"
ln -sfn "/usr/share/zoneinfo/$timezone" /etc/localtime
echo "$timezone" >/etc/timezone

step "User and folders"
getent group opv >/dev/null || groupadd --system --gid $OWNER opv
getent passwd opv >/dev/null ||
    useradd --system --uid $OWNER --gid opv --home-dir $HOME_DIR --no-create-home \
        --shell /usr/sbin/nologin opv
[ "$(id -u opv):$(id -g opv)" = $OWNER:$OWNER ] || fail "the user opv has the wrong number"
install -d -o opv -g opv -m 0750 $HOME_DIR $HOME_DIR/state
install -d -o opv -g opv -m 0700 $HOME_DIR/config $SECRETS
install -d -m 0755 /etc/onpremvault
if has_worker; then install -d -o opv -g opv -m 0750 $HOME_DIR/index; fi
if [ "$role" = worker ]; then forget_admin; fi

# --- certificate and key; the key never leaves this folder and is never shown

if ! has_worker; then
    : # the admin has no access to Microsoft 365
elif [ -e $IMPORT/key.pem ]; then
    step "Certificate: the one from --cert"
    [ "$(openssl x509 -in $IMPORT/cert.pem -noout -pubkey)" = \
        "$(openssl pkey -in $IMPORT/key.pem -pubout -passin pass:)" ] ||
        fail "certificate and key do not belong together, or the key has a password"
    install -o opv -g opv -m 0600 $IMPORT/key.pem $SECRETS/key.pem
    install -o opv -g opv -m 0600 $IMPORT/cert.pem $SECRETS/cert.pem
elif [ ! -e $SECRETS/key.pem ] || [ ! -e $SECRETS/cert.pem ]; then
    step "Certificate: a new one for two years"
    (
        umask 077
        openssl req -x509 -newkey rsa:3072 -noenc -sha256 -days 730 -subj "/CN=OnPremVault" \
            -keyout $SECRETS/key.pem.new -out $SECRETS/cert.pem.new 2>/dev/null
    )
    chown opv:opv $SECRETS/key.pem.new $SECRETS/cert.pem.new
    mv $SECRETS/key.pem.new $SECRETS/key.pem
    mv $SECRETS/cert.pem.new $SECRETS/cert.pem
fi

# The certificate of the status page has nothing to do with Microsoft 365. Files that exist are kept,
# so they can be replaced: web-cert.pem (with the chain) and web-key.pem, then restart opv-web.
if has_page && { [ ! -e $SECRETS/web-key.pem ] || [ ! -e $SECRETS/web-cert.pem ]; }; then
    step "Certificate of the status page: a new one for ten years"
    names="DNS:$(hostname)"
    for address in $(hostname -I); do names+=",IP:$address"; done
    (
        umask 077
        openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -noenc -sha256 -days 3650 \
            -subj "/CN=$(hostname)" -addext "subjectAltName=$names" \
            -addext "basicConstraints=critical,CA:FALSE" -addext "keyUsage=critical,digitalSignature" \
            -addext "extendedKeyUsage=serverAuth" \
            -keyout $SECRETS/web-key.pem.new -out $SECRETS/web-cert.pem.new 2>/dev/null
    )
    chown opv:opv $SECRETS/web-key.pem.new $SECRETS/web-cert.pem.new
    mv $SECRETS/web-key.pem.new $SECRETS/web-key.pem
    mv $SECRETS/web-cert.pem.new $SECRETS/web-cert.pem
fi

# --- SSH: one user who can open the status page and nothing else; without a key, no SSH at all

step "SSH"
install -m 0644 "$FILES/sshd.conf" /etc/ssh/sshd_config.d/00-onpremvault.conf
mkdir -p /run/sshd
effective=$(sshd -T -C user=root,host=localhost,addr=127.0.0.1) || fail "the SSH settings are not valid"
for line in "passwordauthentication no" "kbdinteractiveauthentication no" "permitrootlogin no" \
    "allowusers tunnel"; do
    grep -qx "$line" <<<"$effective" || fail "another file in /etc/ssh prevents '$line'"
done
[ "$(grep -c '^allowusers ' <<<"$effective")" = 1 ] || fail "another file in /etc/ssh allows more users"
if [ -e $IMPORT/tunnel.pub ]; then
    ssh-keygen -l -f $IMPORT/tunnel.pub >/dev/null || fail "--ssh-key is not a public SSH key"
    getent passwd tunnel >/dev/null ||
        useradd --system --uid $TUNNEL --user-group --home-dir /nonexistent --no-create-home \
            --shell /usr/sbin/nologin --password '*' tunnel
    install -m 0644 $IMPORT/tunnel.pub $TUNNEL_KEYS
fi
# With the socket, systemd would start SSH on demand even if the service is off.
systemctl disable --quiet --now ssh.socket 2>/dev/null || true
if [ -s $TUNNEL_KEYS ]; then
    systemctl enable --quiet ssh.service
    systemctl restart ssh.service
else
    systemctl disable --quiet --now ssh.service
    echo "SSH is off, because there is no key for the tunnel."
fi
rm -rf $IMPORT

# --- settings; only the first time

if [ ! -e $SETTINGS ]; then
    step "Settings"
    write_role "$role"
    {
        cat <<SETTINGS
# Settings of OnPremVault; all of them are explained in .env.example in $APP/repo.
# After a change: systemctl restart $(has_worker && echo opv-worker || echo opv-web)
OPV_STATE_DIR="$HOME_DIR/state"
OPV_CONFIG_DIR="$HOME_DIR/config"
OPV_SECRETS_DIR="$SECRETS"
SETTINGS
        if has_worker; then
            features=mail,calendar,contacts,users,sharepoint
            if [ "$sites" = none ]; then
                features=mail,calendar,contacts,users sites=''
            fi
            cat <<SETTINGS
OPV_TENANT_ID="$tenant"
OPV_CLIENT_ID="$client"
OPV_CERT_FILE="$SECRETS/cert.pem"
OPV_KEY_FILE="$SECRETS/key.pem"
OPV_FEATURES="$features"
OPV_MAILBOXES="$mailboxes"
OPV_MAILBOX_EXCLUDE=""
OPV_SITES="$sites"
OPV_SITE_EXCLUDE=""
OPV_DATA_DIR="/data"
OPV_INDEX_DIR="$HOME_DIR/index"
OPV_FREE_WARN="50G"
OPV_FREE_MIN="10G"
OPV_WORKER_EXPORTS="$([ "$exports" = yes ] && echo 1 || echo 0)"
SETTINGS
        else
            cat <<SETTINGS
OPV_STATUS_MAX_AGE_HOURS="26"
OPV_WEB_HOST="0.0.0.0"
OPV_WEB_PORT="8443"
OPV_WEB_CERT_FILE="$SECRETS/web-cert.pem"
OPV_WEB_KEY_FILE="$SECRETS/web-key.pem"
OPV_WEB_HOSTS=""
SETTINGS
        fi
    } >$SETTINGS.new
    chown root:opv $SETTINGS.new
    chmod 0640 $SETTINGS.new
    mv $SETTINGS.new $SETTINGS
fi

if [ -n "$admin_address" ] && [ "$role" = worker ]; then
    step "Only $admin_address may ask this worker"
    set_setting OPV_WORKER_HOST "0.0.0.0"
    set_setting OPV_WORKER_ADMIN "$admin_address"
fi

if [ -n "$backup_time" ]; then
    [[ $backup_time =~ ^([01][0-9]|2[0-3]):[0-5][0-9]$ ]] || fail "not a time: $backup_time"
    step "Backup every night at $backup_time"
    install -d -m 0755 $UNITS/opv-backup.timer.d
    printf '# Written by install.sh --backup-time.\n[Timer]\nOnCalendar=\nOnCalendar=*-*-* %s\n' \
        "$backup_time" >$UNITS/opv-backup.timer.d/time.conf
fi

# Who may open the status page. A later run changes it only if it is given.
if [ -n "$web_allow" ] && has_page; then
    networks=$(python3 - "$web_allow" "$(ip -o -4 addr show scope global)" <<'PYTHON'
import ipaddress
import sys

found = []
for part in sys.argv[1].split(","):
    if part == "own":
        lines = [line.split() for line in sys.argv[2].splitlines()]
        found += [ipaddress.ip_interface(line[line.index("inet") + 1]).network for line in lines]
        if not lines:
            sys.exit("ERROR: the container has no IPv4 address; name the networks in --web-allow")
    elif part:
        try:
            found.append(ipaddress.ip_network(part))
        except ValueError as error:
            sys.exit(f"ERROR: --web-allow: {error}")
print(",".join(dict.fromkeys(map(str, found))))
PYTHON
    )
    [ -n "$networks" ] || fail "--web-allow contains no network"
    step "The status page can be opened from $networks"
    set_setting OPV_WEB_ALLOW "$networks"
fi

# --- program: every version has its own folder, 'current' points to one of them

commit=$(git -C $APP/repo rev-parse --short=12 HEAD)
new=$APP/versions/$commit
old=$(readlink $APP/current || true)
if [ ! -e "$new/.complete" ]; then
    step "Program, version $commit"
    rm -rf "$new"
    mkdir -p "$new/source"
    git -C $APP/repo rev-parse HEAD >"$new/commit" # the page shows commands for this version
    git -C $APP/repo archive HEAD | tar -x -C "$new/source"
    python3 -m venv "$new/venv"
    # Exactly the packages of this version, checked with their hashes, and nothing built from source.
    "$new/venv/bin/python" -m pip install --quiet --disable-pip-version-check \
        --require-hashes --only-binary :all: -r "$new/source/requirements.lock"
    "$new/venv/bin/python" -m pip install --quiet --disable-pip-version-check \
        --no-index --no-deps --no-build-isolation "$new/source"
    touch "$new/.complete"
fi
# Does it start at all? Until here, the old version is still in use.
runuser -u opv -- "$new/venv/bin/opv" --version >/dev/null
runuser -u opv -- "$new/venv/bin/python" -c 'import onpremvault.web.command, onpremvault.notify.command'

switch_to() { # units and program always change together
    install_units "$1"
    install -m 0755 "$1/source/deploy/proxmox/opv" /usr/local/bin/opv
    ln -sfn "$1" $APP/current.new
    mv -T $APP/current.new $APP/current
}

start_worker() {
    systemctl enable --quiet opv-worker.service
    systemctl restart opv-worker.service
    worker_runs || return 1
    [ "$role" = both ] || return 0 # install.sh connects the admin with it
    workers_answer && return
    # The token goes through a pipe: it is in no file, argument or output.
    { /usr/local/bin/opv worker-token 2>/dev/null | /usr/local/bin/opv pair; } && workers_answer
}

start_services() {
    # Without an archive there is nothing to answer about; it is created below.
    if has_worker && has_archive; then start_worker || return 1; fi
    has_page || return 0
    systemctl enable --quiet opv-web.service
    systemctl restart opv-web.service
    page_answers
}

show_log() { journalctl -u opv-worker.service -u opv-web.service -n 30 --no-pager >&2 || true; }

if backup_is_running; then
    echo "a backup has started in the meantime; try again when it has ended" >&2
    exit $BUSY
fi
step "Services"
switch_to "$new"
if ! start_services; then
    show_log
    if [ -n "$old" ] && [ "$old" != "$new" ] && [ -e "$old/.complete" ]; then
        switch_to "$old"
        for unit in opv-worker opv-web; do
            if [ -e $UNITS/$unit.service ]; then systemctl restart $unit.service; fi
        done
        if has_page; then page_answers; else worker_runs; fi ||
            echo "The previous version does not answer either." >&2
        fail "version $commit does not start; the previous version is back"
    fi
    fail "the services do not start"
fi

# --- archive

if has_worker && ! has_archive; then
    content=$(ls -A /data) || fail "cannot read /data"
    if [ -z "$content" ]; then
        step "New archive"
        line=$(/usr/local/bin/opv init | grep '^OPV_ARCHIVE_ID=')
        echo "$line" >>$SETTINGS
    elif [ -n "$archive" ]; then
        step "Existing archive: building the index"
        # The ID is saved only after opv has accepted the archive with it.
        OPV_ARCHIVE_ID=$archive /usr/local/bin/opv reindex
        echo "OPV_ARCHIVE_ID=$archive" >>$SETTINGS
    else
        fail "/data is not empty; run install.sh again"
    fi
    if ! start_services; then
        show_log
        fail "the services do not start"
    fi
fi
if has_worker; then
    systemctl enable --quiet --now opv-backup.timer opv-gc.timer opv-check.timer
    systemctl restart opv-backup.timer # its time may have changed
fi
# A new admin sends no mails before it knows which ones were sent already; see split.sh.
if [ "$role" = both ] || [ "$role" = admin ]; then
    systemctl enable --quiet --now opv-notify.timer
fi

# The newest three versions stay, so that an older --ref is a quick way back.
find $APP/versions -mindepth 1 -maxdepth 1 -type d -printf '%T@ %p\n' | sort -rn | tail -n +4 |
    while read -r _ folder; do
        [ "$folder" = "$(readlink $APP/current)" ] || [ "$folder" = "$old" ] || rm -rf "$folder"
    done
step "Done"
