#!/bin/bash
# Installs OnPremVault in its own container on a Proxmox host. Run it as root on the host.
#
#   ./install.sh --dry-run --data /mnt/backup/onpremvault     show every step, change nothing
#   ./install.sh --data /mnt/backup/onpremvault               install; it asks for the rest
#   ./install.sh                                              run again: upgrade
#
# What it changes on the host: it downloads a Debian template, creates ONE unprivileged container,
# and gives a new or empty data folder to the user of that container. A data folder with content
# is never changed. An existing container is only used if this script has created it.
# Everything else happens inside the container, in setup.sh next to this file.
set -euo pipefail
umask 022

usage() {
    cat <<'USAGE'
Usage: install.sh [options]

  --dry-run            show the values and every command, change nothing
  --yes                do not ask before starting (values that are missing are still asked for)

Container, only for a new one:
  --data FOLDER        folder on the host for the archive, on its own mounted disk (required)
  --ctid ID            container ID                     (default: the next free one)
  --hostname NAME      host name                        (default: onpremvault)
  --storage NAME       storage of the system disk       (default: local-lvm)
  --disk GB            size of the system disk          (default: 16)
  --template-storage NAME   storage for the template    (default: local)
  --bridge NAME        network bridge                   (default: vmbr0)
  --ip ADDRESS         dhcp, or an address such as 192.0.2.10/24   (default: dhcp)
  --gateway ADDRESS    gateway, only with a fixed address
  --memory MB          memory                           (default: 2048)
  --cores N            processors                       (default: 2)

OnPremVault:
  --ref REF            branch, tag or commit to install (default: main)
  --repo URL           where to get it from             (default: the project on GitHub)
  --tenant-id ID       Microsoft 365 tenant             (asked for)
  --client-id ID       app registration                 (asked for)
  --mailboxes LIST     all, or addresses with commas    (asked for)
  --sites LIST         all, none, or site addresses with commas    (asked for)
  --ssh-key FILE       public SSH key that may open the status page (asked for)
  --cert FILE --key FILE    use this certificate and key; default: create new ones in the container
USAGE
}

fail() {
    echo "ERROR: $*" >&2
    exit 2
}

# --- options

dry_run='' yes='' data='' ctid='' name=onpremvault storage=local-lvm disk=16
template_storage=local bridge=vmbr0 ip=dhcp gateway='' memory=2048 cores=2
ref=main repo=https://github.com/azlatovic/onpremvault.git
tenant='' client='' mailboxes='' sites='' ssh_key='' cert='' key=''
only_new=() # options that make no sense for a container that exists

while [ $# -gt 0 ]; do
    option=$1
    shift
    case $option in
        --dry-run) dry_run=1; continue ;;
        --yes) yes=1; continue ;;
        -h | --help) usage; exit 0 ;;
    esac
    [ $# -gt 0 ] || fail "$option is unknown or needs a value; see --help"
    value=$1
    shift
    case $option in
        --hostname | --storage | --disk | --template-storage | --bridge | --ip | --gateway | \
            --memory | --cores) only_new+=("$option") ;;
    esac
    case $option in
        --data) data=$value ;;
        --ctid) ctid=$value ;;
        --hostname) name=$value ;;
        --storage) storage=$value ;;
        --disk) disk=$value ;;
        --template-storage) template_storage=$value ;;
        --bridge) bridge=$value ;;
        --ip) ip=$value ;;
        --gateway) gateway=$value ;;
        --memory) memory=$value ;;
        --cores) cores=$value ;;
        --ref) ref=$value ;;
        --repo) repo=$value ;;
        --tenant-id) tenant=$value ;;
        --client-id) client=$value ;;
        --mailboxes) mailboxes=$value ;;
        --sites) sites=$value ;;
        --ssh-key) ssh_key=$value ;;
        --cert) cert=$value ;;
        --key) key=$value ;;
        *) fail "unknown option $option; see --help" ;;
    esac
done

readonly TAG=onpremvault        # marks a container that this script has created
readonly OWNER=850              # user and group opv inside the container, see setup.sh
readonly HOST_OWNER=$((100000 + OWNER))   # the same user, seen from the host
readonly GUID='^[0-9A-Fa-f]{8}(-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}$'
readonly LIST='^[A-Za-z0-9@._:/%+,~-]+$'  # nothing that a shell or systemd could interpret

matches() { [[ $1 =~ $2 ]]; }
matches "$disk$memory$cores" '^[0-9]+$' || fail "--disk, --memory and --cores need numbers"
[ -z "$ctid" ] || matches "$ctid" '^[1-9][0-9]{2,8}$' || fail "--ctid needs a number from 100"
matches "$name" '^[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?$' || fail "--hostname is not valid"
matches "$ref" '^[A-Za-z0-9][A-Za-z0-9._/-]*$' || fail "--ref is not valid"
matches "$storage,$template_storage,$bridge" '^[A-Za-z0-9._,-]+$' || fail "a name is not valid"
if [ "$ip" = dhcp ]; then
    [ -z "$gateway" ] || fail "--gateway needs a fixed address in --ip"
else
    matches "$ip" '^[0-9]{1,3}(\.[0-9]{1,3}){3}/([0-9]|[12][0-9]|3[0-2])$' ||
        fail "--ip must be 'dhcp' or an address with its network size, such as 192.0.2.10/24"
    matches "$gateway" '^[0-9]{1,3}(\.[0-9]{1,3}){3}$' || fail "a fixed address needs --gateway"
fi
[ -z "$tenant" ] || matches "$tenant" "$GUID" || fail "--tenant-id is not an ID"
[ -z "$client" ] || matches "$client" "$GUID" || fail "--client-id is not an ID"
[ -z "$mailboxes" ] || matches "$mailboxes" "$LIST" || fail "--mailboxes contains strange characters"
[ -z "$sites" ] || matches "$sites" "$LIST" || fail "--sites contains strange characters"
[ -n "$cert" ] && [ -z "$key" ] && fail "--cert needs --key"
[ -n "$key" ] && [ -z "$cert" ] && fail "--key needs --cert"
for file in "$cert" "$key" "$ssh_key"; do
    [ -z "$file" ] || [ -r "$file" ] || fail "cannot read $file"
done
if [ -n "$ssh_key" ] && grep -q 'PRIVATE KEY' "$ssh_key"; then
    fail "$ssh_key is a private key; use the file that ends in .pub"
fi

# --- helpers

# Reads everything, unlike 'grep -q', which can make the command before it fail.
contains() { grep "$@" >/dev/null; }

# Everything that changes something goes through 'run', so --dry-run shows exactly that.
run() {
    if [ -n "$dry_run" ]; then
        printf '  would run:'
        printf ' %q' "$@"
        printf '\n'
    else
        "$@"
    fi
}

inside() { run pct exec "$ctid" -- "$@"; }

# Only reads, so it also runs with --dry-run.
look_inside() { pct exec "$ctid" -- "$@" </dev/null 2>/dev/null; }

ask() { # ask VARIABLE QUESTION PATTERN [DEFAULT]
    local answer
    [ -z "${!1}" ] || return 0
    if [ -n "$dry_run" ]; then
        printf -v "$1" '%s' "${4:-<asked for>}"
        return 0
    fi
    while true; do
        read -r -p "$2${4:+ [$4]}: " answer || fail "no answer to: $2"
        answer=${answer:-${4:-}}
        [[ $answer =~ $3 ]] && break
        echo "That does not look right."
    done
    printf -v "$1" '%s' "$answer"
}

# --- look at the host; nothing is changed here

[ "$(id -u)" = 0 ] || fail "run this as root on the Proxmox host"
command -v pct >/dev/null || fail "this is not a Proxmox host"
command -v pveversion >/dev/null || fail "this is not a Proxmox host"
version=$(pveversion | sed -n 's|^pve-manager/\([0-9]*\)\..*|\1|p')
[ "${version:-0}" -ge 8 ] || fail "Proxmox VE 8 or newer is needed; this is: $(pveversion)"
[ "$(uname -m)" = x86_64 ] || fail "only x86_64 is supported"

is_ours() { pct config "$1" | contains -E "^tags:(.*[ ;,])?$TAG(\$|[;,])"; }

exists=''
if [ -n "$ctid" ]; then
    if pct config "$ctid" >/dev/null 2>&1; then
        is_ours "$ctid" || fail "container $ctid exists, but this script has not created it"
        exists=1
    elif command -v qm >/dev/null && qm config "$ctid" >/dev/null 2>&1; then
        fail "$ctid is a virtual machine"
    fi
else
    ours=()
    for id in $(pct list | awk 'NR > 1 { print $1 }'); do
        if is_ours "$id"; then ours+=("$id"); fi
    done
    case ${#ours[@]} in
        0) ctid=$(pvesh get /cluster/nextid) ;;
        1) ctid=${ours[0]} exists=1 ;;
        *) fail "there are several OnPremVault containers (${ours[*]}); choose one with --ctid" ;;
    esac
fi

if [ -n "$exists" ]; then
    [ ${#only_new[@]} -eq 0 ] ||
        fail "container $ctid exists; ${only_new[*]} can only be used for a new one"
    mounted=$(pct config "$ctid" | sed -n 's/^mp0: *\([^,]*\),.*/\1/p')
    [ -n "$mounted" ] || fail "container $ctid has no data folder (mp0)"
    [ -z "$data" ] || [ "$data" = "$mounted" ] ||
        fail "container $ctid uses the data folder $mounted, not $data"
    data=$mounted
fi

[ -n "$data" ] || fail "--data is missing: the folder on the host for the archive; see --help"
matches "$data" '^/[A-Za-z0-9._/-]+$' || fail "--data must be a full path without special characters"
[ "$(realpath -m "$data")" = "$data" ] || fail "--data must be written as $(realpath -m "$data")"
[ -d "$data" ] || [ -d "$(dirname "$data")" ] || fail "$(dirname "$data") does not exist"
nearest=$data
[ -d "$data" ] || nearest=$(dirname "$data")
[ "$(findmnt -n -o TARGET -T "$nearest")" != / ] ||
    fail "$data is on the system disk of the host. Is the data disk mounted?"

# Is this the first time, or did an earlier installation stop halfway?
settings=/etc/onpremvault/opv.env
configured='' archive_known=''
if [ -n "$exists" ]; then
    if [ "$(pct status "$ctid")" != "status: running" ]; then
        if [ -n "$dry_run" ]; then
            configured=1 archive_known=1
            echo "Container $ctid is not running; --dry-run assumes a complete installation."
        else
            pct start "$ctid"
        fi
    fi
    if look_inside test -e "$settings"; then configured=1; fi
    if look_inside grep -q '^OPV_ARCHIVE_ID=.' "$settings"; then archive_known=1; fi
fi

prepare_folder='' archive=''
if [ -z "$archive_known" ]; then
    content=''
    if [ -d "$data" ]; then
        # Unreadable must never look like empty.
        content=$(ls -A "$data") || fail "cannot read $data"
    fi
    if [ -z "$content" ]; then
        prepare_folder=1
    elif [ -f "$data/.system/install.json" ]; then
        archive=$(sed -n 's/.*"archive_id": *"\([0-9a-f-]*\)".*/\1/p' "$data/.system/install.json")
        [ -n "$archive" ] || fail "the archive in $data has no ID; see 'opv init --existing'"
        for path in "$data" "$data"/* "$data/.system"; do
            [ "$(stat -c %u:%g "$path")" = "$HOST_OWNER:$HOST_OWNER" ] ||
                fail "$path belongs to $(stat -c %u:%g "$path"), not to $HOST_OWNER:$HOST_OWNER," \
                    "the user of the container. Nothing was changed."
        done
    else
        fail "$data is not empty and not an archive. Use an empty or new folder, for example" \
            "$data/onpremvault. Nothing was changed."
    fi
fi
if [ -z "$exists" ]; then
    for file in subuid subgid; do
        contains '^root:100000:65536$' "${OPV_TEST_ETC:-/etc}/$file" ||
            fail "this host maps the users of containers in an unusual way (/etc/$file)"
    done
    pvesm status --content rootdir | awk 'NR > 1 { print $1 }' | contains -x "$storage" ||
        fail "the storage $storage does not exist or cannot hold containers (--storage)"
    pvesm status --content vztmpl | awk 'NR > 1 { print $1 }' | contains -x "$template_storage" ||
        fail "the storage $template_storage cannot hold templates (--template-storage)"
    ip link show "$bridge" >/dev/null 2>&1 || fail "there is no bridge $bridge (--bridge)"
fi
timezone=$(timedatectl show --property=Timezone --value)
[ -n "$timezone" ] || fail "cannot find out the time zone of this host"

# --- what is going to happen

echo
if [ -n "$exists" ]; then
    echo "Upgrade of container $ctid"
else
    cat <<PLAN
New container
  ID             $ctid
  Host name      $name
  System disk    $disk GB on $storage
  Network        $bridge, $ip${gateway:+, gateway $gateway}
  Size           $memory MB memory, $cores processors
PLAN
fi
cat <<PLAN
  Data folder    $data, visible in the container as /data
  Time zone      $timezone (that of this host)
  Version        $ref from $repo
PLAN
[ -z "$prepare_folder" ] || echo "  Archive        new; the folder gets the owner $HOST_OWNER"
[ -z "$archive" ] || echo "  Archive        existing one, $archive"
echo

if [ -z "$configured" ]; then
    ask tenant "Tenant ID" "$GUID"
    ask client "Client ID of the app registration" "$GUID"
    ask mailboxes "Mailboxes: all, or addresses with commas" "$LIST" all
    ask sites "SharePoint sites: all, none, or addresses with commas" "$LIST" all
    if [ -z "$ssh_key" ] && [ -z "$dry_run" ]; then
        read -r -p "File with your PUBLIC SSH key for the status page (empty: later): " ssh_key || true
        [ -z "$ssh_key" ] || [ -r "$ssh_key" ] || fail "cannot read $ssh_key"
        [ -z "$ssh_key" ] || ! grep -q 'PRIVATE KEY' "$ssh_key" || fail "$ssh_key is a private key"
    fi
fi
if [ -n "$archive" ] && [ -z "$dry_run" ]; then
    echo "$data already contains an archive. It will be used for new backups; nothing is deleted."
    read -r -p "To confirm, type the first 8 characters of its ID ($archive): " answer || answer=''
    [ "$answer" = "${archive:0:8}" ] || fail "not confirmed; nothing was changed"
fi
if [ -z "$yes" ] && [ -z "$dry_run" ]; then
    read -r -p "Continue? [y/N] " answer || answer=''
    [ "$answer" = y ] || [ "$answer" = Y ] || fail "nothing was changed"
fi

# --- the host part

trap '[ $? = 0 ] || echo "Not finished. You can safely run the same command again." >&2' EXIT

if [ -n "$prepare_folder" ]; then
    [ -d "$data" ] || run mkdir "$data"
    # The folder is empty, so this never changes the owner of anybody's files.
    run chown "$HOST_OWNER:$HOST_OWNER" "$data"
    run chmod 0750 "$data"
fi

if [ -z "$exists" ]; then
    run pveam update
    template=$(pveam available --section system |
        awk '$2 ~ /^debian-13-standard_.*_amd64/ { print $2 }' | sort -V | tail -n 1)
    [ -n "$template" ] || fail "there is no Debian 13 template; try 'pveam update'"
    if ! pveam list "$template_storage" | contains -F "/$template "; then
        run pveam download "$template_storage" "$template"
    fi
    network="name=eth0,bridge=$bridge,ip=$ip${gateway:+,gw=$gateway}"
    run pct create "$ctid" "$template_storage:vztmpl/$template" \
        --unprivileged 1 --features nesting=1 --onboot 1 --tags "$TAG" \
        --hostname "$name" --timezone host --memory "$memory" --swap 512 --cores "$cores" \
        --rootfs "$storage:$disk" --net0 "$network" --mp0 "$data,mp=/data" \
        --description "OnPremVault. Created and upgraded by deploy/proxmox/install.sh."
    run pct start "$ctid"
fi

if [ -z "$dry_run" ]; then
    echo "Waiting for the network of the container ..."
    for try in $(seq 60); do
        if look_inside getent hosts deb.debian.org; then break; fi
        [ "$try" -lt 60 ] || fail "the container has no network or no DNS; check --bridge and --ip"
        sleep 1
    done >/dev/null
fi

# --- the container part

inside sh -c 'command -v git >/dev/null || { apt-get -qq update && \
    DEBIAN_FRONTEND=noninteractive apt-get -qq -y -o Dpkg::Use-Pty=0 install --no-install-recommends git ca-certificates; }'
# shellcheck disable=SC2016  # $1 and $2 belong to the shell in the container
inside sh -c '
    set -e
    cd /
    [ -d /opt/onpremvault/repo/.git ] || git clone --quiet --no-checkout "$1" /opt/onpremvault/repo
    cd /opt/onpremvault/repo
    git remote set-url origin "$1"
    git fetch --quiet --prune --tags --force origin
    commit=$(git rev-parse --verify --quiet "origin/$2^{commit}" ||
        git rev-parse --verify --quiet "$2^{commit}") ||
        { echo "ERROR: there is no branch, tag or commit $2" >&2; exit 2; }
    git checkout --quiet --force --detach "$commit"
    [ -f deploy/proxmox/setup.sh ] || { echo "ERROR: $2 is older than this installer" >&2; exit 2; }
' sh "$repo" "$ref"

if [ -n "$cert" ]; then
    inside install -d -m 0700 /root/opv-import
    run pct push "$ctid" "$cert" /root/opv-import/cert.pem --perms 0600
    run pct push "$ctid" "$key" /root/opv-import/key.pem --perms 0600
fi
if [ -n "$ssh_key" ]; then
    inside install -d -m 0700 /root/opv-import
    run pct push "$ctid" "$ssh_key" /root/opv-import/tunnel.pub --perms 0600
fi
arguments=(--timezone "$timezone")
if [ -z "$configured" ]; then
    arguments+=(--tenant-id "$tenant" --client-id "$client")
    arguments+=(--mailboxes "$mailboxes" --sites "$sites")
fi
[ -z "$archive" ] || arguments+=(--archive "$archive")
inside bash /opt/onpremvault/repo/deploy/proxmox/setup.sh "${arguments[@]}"

# --- summary; no secrets here

if [ -n "$dry_run" ]; then
    echo
    echo "Dry run: nothing was changed."
    exit 0
fi
address=$(look_inside hostname -I | awk '{ print $1 }')
thumbprint=$(look_inside openssl x509 -in /var/lib/onpremvault/secrets/cert.pem \
    -noout -fingerprint -sha1 | sed 's/.*=//; s/://g')
opv="pct exec $ctid -- /usr/local/bin/opv"
cat <<SUMMARY

================================================================
$([ -n "$exists" ] && echo "Upgraded" || echo "Created"): container $ctid ($(look_inside hostname)), address ${address:-unknown}
Version: $(look_inside /usr/local/bin/opv --version), $ref

Where things are
  Archive             $data on this host, /data in the container
                      NOT part of Proxmox backups of the container
  Settings            $settings
  Key, certificate    /var/lib/onpremvault/secrets
  Index, history      /var/lib/onpremvault
  Program             /opt/onpremvault

Schedule, time zone $(look_inside date +%Z)
  Backup              every night at 01:30
  Report of unused content   Sundays at 12:00; deletes nothing
  Mails about problems       checked every 10 minutes
SUMMARY
if [ -z "$archive_known" ] || [ -n "$cert" ]; then
    cat <<SUMMARY

Next steps
1. Upload this certificate to the app registration in Entra
   (Certificates & secrets > Certificates > Upload). ADD it; keep the ones that are there.
   Copy it from here, or: pct pull $ctid /var/lib/onpremvault/secrets/cert.pem /root/opv-cert.pem
   Thumbprint in Entra: $thumbprint

$(look_inside cat /var/lib/onpremvault/secrets/cert.pem)

2. Check the connection:           $opv check
3. Set the password for the page:  $opv web-password
4. Open the status page from your computer:
$(if look_inside test -s /etc/ssh/opv_tunnel_keys; then
        echo "     ssh -N -L 8080:127.0.0.1:8080 tunnel@${address:-ADDRESS}"
        echo "   and then http://localhost:8080"
    else
        echo "     first run this script again with --ssh-key FILE"
    fi)
5. On the page: Settings > mail server > Save > "Send test mail"
6. Press "Run now" for the first backup, or wait for the night
SUMMARY
fi
echo "================================================================"
