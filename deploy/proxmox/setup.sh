#!/bin/bash
# The part of the installation inside the container. install.sh runs it as root; do not run it on
# a Proxmox host. Running it again upgrades to the commit that is checked out in
# /opt/onpremvault/repo. Settings, secrets and the archive in /data are never replaced or deleted.
set -euo pipefail
umask 022
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export LC_ALL=C.UTF-8   # always there; the locale of the host may not be

readonly OWNER=850      # fixed, because the files in /data belong to this number
readonly TUNNEL=851
readonly APP=/opt/onpremvault
readonly HOME_DIR=/var/lib/onpremvault
readonly SECRETS=$HOME_DIR/secrets
readonly SETTINGS=/etc/onpremvault/opv.env
readonly IMPORT=/root/opv-import
readonly TUNNEL_KEYS=/etc/ssh/opv_tunnel_keys   # also in sshd.conf
readonly FILES=$APP/repo/deploy/proxmox

fail() {
    echo "ERROR: $*" >&2
    exit 2
}
step() { echo "--- $*"; }

timezone='' tenant='' client='' mailboxes='' sites='' web_allow='' archive=''
while [ $# -gt 1 ]; do
    case $1 in
        --timezone) timezone=$2 ;;
        --tenant-id) tenant=$2 ;;
        --client-id) client=$2 ;;
        --mailboxes) mailboxes=$2 ;;
        --sites) sites=$2 ;;
        --web-allow) web_allow=$2 ;;
        --archive) archive=$2 ;;
        *) fail "unknown option $1" ;;
    esac
    shift 2
done
[ $# -eq 0 ] || fail "unknown option $1"
[ "$(id -u)" = 0 ] || fail "run this as root"
! command -v pveversion >/dev/null || fail "this is a Proxmox host; run install.sh instead"
[ -d "$APP/repo/.git" ] || fail "$APP/repo is missing; run install.sh on the Proxmox host"
[ -e "$SETTINGS" ] || [ -n "$tenant" ] || fail "there are no settings yet; run install.sh"

# Matches backups of the timer ('opv backup') and of the page ('python -m onpremvault backup').
backup_is_running() {
    pgrep -u opv -f "^$APP/.* (backup|reindex|gc)( |\$)" >/dev/null 2>&1
}
if backup_is_running; then
    fail "opv is working on the archive; try again when it has ended"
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
install -d -o opv -g opv -m 0750 $HOME_DIR $HOME_DIR/index $HOME_DIR/state
install -d -o opv -g opv -m 0700 $HOME_DIR/config $SECRETS
install -d -m 0755 /etc/onpremvault

# --- certificate and key; the key never leaves this folder and is never shown

if [ -e $IMPORT/key.pem ]; then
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
if [ ! -e $SECRETS/web-key.pem ] || [ ! -e $SECRETS/web-cert.pem ]; then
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
    features=mail,calendar,contacts,users,sharepoint
    if [ "$sites" = none ]; then
        features=mail,calendar,contacts,users sites=''
    fi
    cat >$SETTINGS.new <<SETTINGS
# Settings of OnPremVault; all of them are explained in .env.example in $APP/repo.
# After a change: systemctl restart opv-worker opv-web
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
OPV_STATE_DIR="$HOME_DIR/state"
OPV_CONFIG_DIR="$HOME_DIR/config"
OPV_SECRETS_DIR="$SECRETS"
OPV_STATUS_MAX_AGE_HOURS="26"
OPV_WEB_HOST="0.0.0.0"
OPV_WEB_PORT="8443"
OPV_WEB_CERT_FILE="$SECRETS/web-cert.pem"
OPV_WEB_KEY_FILE="$SECRETS/web-key.pem"
OPV_WEB_HOSTS=""
OPV_FREE_WARN="50G"
OPV_FREE_MIN="10G"
SETTINGS
    chown root:opv $SETTINGS.new
    chmod 0640 $SETTINGS.new
    mv $SETTINGS.new $SETTINGS
fi

# Who may open the status page. This is the only setting that a later run changes, if it is given.
if [ -n "$web_allow" ]; then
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
    grep -v '^OPV_WEB_ALLOW=' $SETTINGS >$SETTINGS.new
    echo "OPV_WEB_ALLOW=\"$networks\"" >>$SETTINGS.new
    chown root:opv $SETTINGS.new
    chmod 0640 $SETTINGS.new
    mv $SETTINGS.new $SETTINGS
fi

# --- program: every version has its own folder, 'current' points to one of them

commit=$(git -C $APP/repo rev-parse --short=12 HEAD)
new=$APP/versions/$commit
old=$(readlink $APP/current || true)
if [ ! -e "$new/.complete" ]; then
    step "Program, version $commit"
    rm -rf "$new"
    mkdir -p "$new/source"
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
    if [ ! -e "$1/source/deploy/proxmox/units/opv-worker.service" ]; then # a version without it
        systemctl disable --quiet --now opv-worker.service 2>/dev/null || true
        rm -f /etc/systemd/system/opv-worker.service
    fi
    install -m 0644 "$1"/source/deploy/proxmox/units/opv-* /etc/systemd/system/
    install -m 0755 "$1/source/deploy/proxmox/opv" /usr/local/bin/opv
    ln -sfn "$1" $APP/current.new
    mv -T $APP/current.new $APP/current
    systemctl daemon-reload
}

page_answers() { # from this container, so the certificate is not checked
    local port
    # shellcheck source=/dev/null
    port=$(. $SETTINGS && echo "${OPV_WEB_PORT:-8443}")
    for _ in $(seq 20); do
        if python3 -c 'import ssl, sys, urllib.request as u
u.urlopen(sys.argv[1], timeout=3, context=ssl._create_unverified_context())' \
            "https://127.0.0.1:$port/login" 2>/dev/null; then return 0; fi
        sleep 1
    done
    return 1
}

worker_answers() { # and accepts the token that the page has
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

start_worker() { # and connect the page with it, unless that was done before
    systemctl enable --quiet opv-worker.service
    systemctl restart opv-worker.service
    worker_answers && return
    # The token goes through a pipe: it is in no file, argument or output.
    { /usr/local/bin/opv worker-token 2>/dev/null | /usr/local/bin/opv pair; } && worker_answers
}

start_services() {
    # Without an archive there is nothing to answer about; it is created below.
    if has_archive; then start_worker || return 1; fi
    systemctl enable --quiet opv-web.service
    systemctl restart opv-web.service
    page_answers
}

has_archive() { grep -q '^OPV_ARCHIVE_ID=.' $SETTINGS; }

if backup_is_running; then
    fail "a backup has started in the meantime; try again when it has ended"
fi
step "Services"
switch_to "$new"
if ! start_services; then
    journalctl -u opv-worker.service -u opv-web.service -n 30 --no-pager >&2 || true
    if [ -n "$old" ] && [ "$old" != "$new" ] && [ -e "$old/.complete" ]; then
        switch_to "$old"
        if [ -e /etc/systemd/system/opv-worker.service ]; then systemctl restart opv-worker.service; fi
        systemctl restart opv-web.service
        page_answers || echo "The previous version does not answer either." >&2
        fail "the status page of version $commit does not start; the previous version is back"
    fi
    fail "the status page does not start"
fi

# --- archive

if ! has_archive; then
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
    start_services || fail "the status page does not start; see: journalctl -u opv-worker -u opv-web"
fi
systemctl enable --quiet --now opv-backup.timer opv-gc.timer opv-notify.timer \
    opv-check.timer

# The newest three versions stay, so that an older --ref is a quick way back.
find $APP/versions -mindepth 1 -maxdepth 1 -type d -printf '%T@ %p\n' | sort -rn | tail -n +4 |
    while read -r _ folder; do
        [ "$folder" = "$(readlink $APP/current)" ] || [ "$folder" = "$old" ] || rm -rf "$folder"
    done
step "Done"
