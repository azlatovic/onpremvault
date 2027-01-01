#!/bin/bash
# Installs OnPremVault on a Proxmox host. Run it as root on the host.
#
#   ./install.sh --dry-run --data /mnt/backup/onpremvault     show every step, change nothing
#   ./install.sh --data /mnt/backup/onpremvault               install; it asks for the rest
#   ./install.sh                                              run again: upgrade everything
#   ./install.sh --new                                        add another tenant
#   ./install.sh --remove-worker 102 --dry-run                show how a tenant would be removed
#
# There is one admin container (status page and mails, no access to archives) and one worker
# container for each archive. An installation from before that, with everything in one container,
# is split: it becomes the worker, and the page moves to a new admin container.
#
# What it changes on the host: it downloads a Debian template, creates unprivileged containers,
# gives a new or empty data folder to the user of its container, and makes a Proxmox backup of an
# older installation before it is split. A data folder with content is never changed, except by
# --remove-worker together with --delete-archive, after you have typed the ID of the archive. An existing
# container is only used if this script has created it. Everything else happens inside the
# containers, in setup.sh and split.sh next to this file.
set -euo pipefail
umask 022
# 'pct exec' hands the locale of the host to the container, where it usually does not exist.
export LC_ALL=C.UTF-8

usage() {
    cat <<'USAGE'
Usage: install.sh [options]

  Without --data, everything that exists is upgraded: first the workers, then the admin.
  --dry-run            show the values and every command, change nothing
  --yes                do not ask before starting (values that are missing are still asked for)
  --ref REF            branch, tag or commit to install (default: main)
  --repo URL           where to get it from             (default: the project on GitHub)

Worker, one for each archive:
  --new                add a worker for another tenant; it asks for the domain and suggests the rest
  --data FOLDER        folder on the host for the archive, on a mounted disk. A folder that no
                       worker uses means a new worker
  --ctid ID            container ID of the new worker   (default: the first free one from 101).
                       Of a container that exists: upgrade only this one
  --hostname NAME      host name                        (default: opv- and the name of the domain)
  --disk GB            size of the system disk          (default: 16)
  --ip ADDRESS         dhcp, or an address such as 192.0.2.10/24   (default: dhcp)
  --gateway ADDRESS    gateway, only with a fixed address
  --memory MB          memory                           (default: 2048)
  --cores N            processors                       (default: 2)
  --domain NAME        a domain of the Microsoft 365 tenant, to look up its ID (asked for)
  --tenant-id ID       the ID itself, instead of the domain
  --client-id ID       app registration, if it exists. Otherwise the worker waits until you enter
                       it on the status page
  --mailboxes LIST     all, or addresses with commas    (asked for)
  --sites LIST         all, none, or site addresses with commas    (asked for)
  --exports yes|no     whether the status page can export mail and files from this archive. Whoever
                       controls the page can then read the whole archive    (asked for, default: no;
                       with --yes: no). Later: OPV_WORKER_EXPORTS in the settings of the worker
  --cert FILE --key FILE    use this certificate and key; default: create new ones in the
                       container, which is safer. Never the ones of another worker
  --backup-time HH:MM  start of the backup every night  (default: 01:30, and 30 minutes later for
                       each further worker). Can be used again later to change it

Admin, one for all workers:
  --admin-ctid ID      container ID                     (default: 100)
  --admin-hostname NAME     host name                   (default: opv-admin)
  --admin-ip ADDRESS   dhcp, or an address with its network size   (default: dhcp). The workers
                       answer only this address, so with DHCP reserve it on your router
  --admin-gateway ADDRESS   gateway, only with a fixed address
  --web-allow LIST     networks that may open the status page, with commas, such as 192.0.2.0/24;
                       'own' is the network of the container (asked for, default: own).
                       Can be used again later to change them
  --ssh-key FILE       also allow an SSH tunnel to the status page with this public key
                       (default: no SSH at all)

Removing a tenant:
  --remove-worker ID   disconnect this worker from the admin and delete its container. ID is the number
                       of the container, or the ID of its archive as the status page shows it. The
                       archive on the host stays. Only --dry-run and --yes can be used with it, and:
  --delete-archive     delete the archive, too. You must type the start of its ID, also with --yes

Both, only for new containers:
  --storage NAME       storage of the system disk       (default: local-lvm)
  --template-storage NAME   storage for the template    (default: local)
  --bridge NAME        network bridge                   (default: vmbr0)

Before an older installation is split:
  --backup-storage NAME     storage for its Proxmox backup    (default: the first that can)
  --no-backup          split it without a backup. Then there is no way back to one container
USAGE
}

fail() {
    echo "ERROR: $*" >&2
    exit 2
}

# --- options

dry_run='' yes='' data='' ctid='' name='' add='' domain='' storage=local-lvm disk=16
template_storage=local bridge=vmbr0 ip=dhcp gateway='' memory=2048 cores=2
ref=main repo=https://github.com/azlatovic/onpremvault.git
tenant='' client='' mailboxes='' sites='' exports='' web_allow='' ssh_key='' cert='' key=''
admin='' admin_name=opv-admin admin_ip=dhcp admin_gateway='' backup_time=''
backup_storage='' no_backup='' remove='' delete_archive='' others=()
readonly ADMIN_DISK=8 ADMIN_MEMORY=1024 ADMIN_CORES=2
for_worker=() for_admin=() for_new=() for_one=() # options that need a new container, or just one

while [ $# -gt 0 ]; do
    option=$1
    shift
    case $option in
        --dry-run) dry_run=1; continue ;;
        --yes) yes=1; continue ;;
        --new) add=1; others+=("$option"); continue ;;
        --no-backup) no_backup=1; others+=("$option"); continue ;;
        --delete-archive) delete_archive=1; continue ;;
        -h | --help) usage; exit 0 ;;
    esac
    [ $# -gt 0 ] || fail "$option is unknown or needs a value; see --help"
    value=$1
    shift
    [ "$option" = --remove-worker ] || others+=("$option")
    case $option in
        --hostname | --disk | --ip | --gateway | --memory | --cores | --domain | --tenant-id | \
            --client-id | --mailboxes | --sites | --exports) for_worker+=("$option") ;;
        --admin-hostname | --admin-ip | --admin-gateway) for_admin+=("$option") ;;
        --storage | --template-storage | --bridge) for_new+=("$option") ;;
        --cert | --key | --backup-time) for_one+=("$option") ;;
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
        --domain) domain=${value,,} ;;
        --tenant-id) tenant=$value ;;
        --client-id) client=$value ;;
        --mailboxes) mailboxes=$value ;;
        --sites) sites=$value ;;
        --exports) exports=$value ;;
        --web-allow) web_allow=$value ;;
        --ssh-key) ssh_key=$value ;;
        --cert) cert=$value ;;
        --key) key=$value ;;
        --backup-time) backup_time=$value ;;
        --admin-ctid) admin=$value ;;
        --admin-hostname) admin_name=$value ;;
        --admin-ip) admin_ip=$value ;;
        --admin-gateway) admin_gateway=$value ;;
        --backup-storage) backup_storage=$value ;;
        --remove-worker) remove=${value,,} ;;
        *) fail "unknown option $option; see --help" ;;
    esac
done

readonly TAG=onpremvault        # marks a container that this script has created
readonly OWNER=850              # user and group opv inside the container, see setup.sh
readonly HOST_OWNER=$((100000 + OWNER))   # the same user, seen from the host
readonly GUID='^[0-9A-Fa-f]{8}(-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}$'
readonly DOMAIN='^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]*[a-z0-9]$'
readonly LIST='^[A-Za-z0-9@._:/%+,~-]+$'  # nothing that a shell or systemd could interpret

matches() { [[ $1 =~ $2 ]]; }

to_number() { # an IPv4 address as a number
    local a b c d
    IFS=. read -r a b c d <<<"$1"
    echo $(((a << 24) + (b << 16) + (c << 8) + d))
}

contains_address() { # contains_address NETWORK ADDRESS, both IPv4
    local bits=32 mask
    [[ $1 != */* ]] || bits=${1#*/}
    mask=$(((0xFFFFFFFF << (32 - bits)) & 0xFFFFFFFF))
    [ $(($(to_number "${1%/*}") & mask)) = $(($(to_number "$2") & mask)) ]
}

check_networks() { # a comma list of IPv4 or IPv6 networks, or 'own'; setup.sh checks IPv6 fully
    local part byte='(25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])' networks
    IFS=, read -r -a networks <<<"$1"
    [ ${#networks[@]} -gt 0 ] || return 1
    for part in "${networks[@]}"; do
        if [ "$part" = own ] || matches "$part" '^[0-9A-Fa-f]*:[0-9A-Fa-f:]*(/[0-9]{1,3})?$'; then
            continue
        fi
        if ! matches "$part" "^$byte(\\.$byte){3}(/(3[0-2]|[12]?[0-9]))?\$"; then
            echo "Not a network such as 192.0.2.0/24: $part" >&2
            return 1
        fi
        if ! contains_address "${part%/*}/32" "$(network_start "$part")"; then
            echo "$part is an address inside a network; the network is" \
                "$(network_start "$part")/${part#*/}" >&2
            return 1
        fi
    done
}

network_start() { # the first address of an IPv4 network
    local bits=32 start
    [[ $1 != */* ]] || bits=${1#*/}
    start=$(($(to_number "${1%/*}") & (0xFFFFFFFF << (32 - bits)) & 0xFFFFFFFF))
    echo "$((start >> 24)).$((start >> 16 & 255)).$((start >> 8 & 255)).$((start & 255))"
}
if [ -n "$remove" ]; then
    matches "$remove" '^[1-9][0-9]{2,8}$' || matches "$remove" "$GUID" ||
        fail "--remove-worker needs the number of a container, or the ID of an archive"
    [ ${#others[@]} -eq 0 ] || fail "${others[*]} cannot be used with --remove-worker"
fi
[ -z "$delete_archive" ] || [ -n "$remove" ] || fail "--delete-archive needs --remove-worker"
matches "$disk$memory$cores" '^[0-9]+$' || fail "--disk, --memory and --cores need numbers"
[ -z "$ctid" ] || matches "$ctid" '^[1-9][0-9]{2,8}$' || fail "--ctid needs a number from 100"
[ -z "$admin" ] || matches "$admin" '^[1-9][0-9]{2,8}$' || fail "--admin-ctid needs a number from 100"
[ -z "$name" ] || matches "$name" '^[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?$' || fail "--hostname is not valid"
matches "$admin_name" '^[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?$' ||
    fail "--admin-hostname is not valid"
[ -z "$backup_time" ] || matches "$backup_time" '^([01][0-9]|2[0-3]):[0-5][0-9]$' ||
    fail "--backup-time needs a time such as 02:30"
matches "$ref" '^[A-Za-z0-9][A-Za-z0-9._/-]*$' || fail "--ref is not valid"
matches "$storage,$template_storage,$bridge,$backup_storage" '^[A-Za-z0-9._,-]+$' || fail "a name is not valid"
check_address() { # check_address OPTION_PREFIX ADDRESS GATEWAY
    if [ "$2" = dhcp ]; then
        [ -z "$3" ] || fail "--$1gateway needs a fixed address in --$1ip"
        return
    fi
    matches "$2" '^[0-9]{1,3}(\.[0-9]{1,3}){3}/([0-9]|[12][0-9]|3[0-2])$' ||
        fail "--$1ip must be 'dhcp' or an address with its network size, such as 192.0.2.10/24"
    matches "$3" '^[0-9]{1,3}(\.[0-9]{1,3}){3}$' || fail "a fixed address needs --$1gateway"
}
check_address '' "$ip" "$gateway"
check_address admin- "$admin_ip" "$admin_gateway"
[ -z "$domain" ] || matches "$domain" "$DOMAIN" || fail "--domain is not a domain such as example.com"
[ -z "$tenant" ] || matches "$tenant" "$GUID" || fail "--tenant-id is not an ID"
[ -z "$client" ] || matches "$client" "$GUID" || fail "--client-id is not an ID"
[ -z "$mailboxes" ] || matches "$mailboxes" "$LIST" || fail "--mailboxes contains strange characters"
[ -z "$sites" ] || matches "$sites" "$LIST" || fail "--sites contains strange characters"
[ -z "$exports" ] || matches "$exports" '^(yes|no)$' || fail "--exports is yes or no"
[ -z "$web_allow" ] || check_networks "$web_allow" || fail "--web-allow is not valid"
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
        "$@" 9>&- # no child may keep the lock of this script
    fi
}

inside() { # inside ID COMMAND...
    local id=$1
    shift
    run pct exec "$id" -- "$@" </dev/null
}

# Only reads, so it also runs with --dry-run.
look_inside() { # look_inside ID COMMAND...
    local id=$1
    shift
    pct exec "$id" -- "$@" </dev/null 2>/dev/null
}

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


mount_of() { pct config "$1" | sed -n 's/^mp0: *\([^,]*\),.*/\1/p'; }

find_role() { # worker, admin, admin-new or both; a container that is not finished has no role yet
    local role=''
    if [ "$(pct status "$1")" = "status: running" ]; then
        role=$(look_inside "$1" cat /etc/onpremvault/role) || true
        if [ -z "$role" ] && look_inside "$1" test -e "$settings"; then role=both; fi
        echo "${role:-unfinished}"
    elif [ -n "$(mount_of "$1")" ]; then
        echo worker
    else
        echo admin
    fi
}

readonly settings=/etc/onpremvault/opv.env
readonly REPO=/opt/onpremvault/repo/deploy/proxmox

free_id() { # is this number free in the whole cluster?
    ! pct config "$1" >/dev/null 2>&1 && ! { command -v qm >/dev/null && qm config "$1" >/dev/null 2>&1; } &&
        [ "$(pvesh get /cluster/nextid --vmid "$1" 2>/dev/null)" = "$1" ]
}

# --- remove a worker; nothing else in this script runs then

mounted='' paused='' begun=''
readonly LXC=${OPV_TEST_LXC:-/var/lib/lxc}
archive_in() { # archive_in FOLDER: the ID of the archive there, or nothing
    sed -n 's/.*"archive_id": *"\([0-9a-f-]*\)".*/\1/p' "$1/.system/install.json" 2>/dev/null || true
}

leave_removal() {
    local code=$?
    trap - EXIT INT TERM HUP
    set +e
    [ -z "$mounted" ] || pct unmount "$remove" >/dev/null
    if [ -n "$paused" ]; then
        echo "Starting the schedule of worker $remove again ..." >&2
        resume_worker
    fi
    [ -z "$begun" ] || [ "$code" = 0 ] ||
        echo "The worker was not removed completely. You can run the same command again." >&2
    exit "$code"
}

# Without the schedule and the service for the admin, nothing can start a backup any more.
pause_worker() {
    inside "$remove" sh -c 'cd /etc/systemd/system && for unit in opv-*.timer opv-worker.service; do
        [ ! -e "$unit" ] || systemctl stop "$unit" || exit; done'
}
resume_worker() {
    inside "$remove" sh -c 'cd /etc/systemd/system && for unit in opv-*.timer opv-worker.service; do
        [ ! -e "$unit" ] || systemctl start "$unit"; done'
}

refuse_if_busy() {
    local answer
    answer=$(look_inside "$remove" sh -c 'id opv >/dev/null 2>&1 || { echo free; exit; }
        pgrep -u opv -f "^/opt/onpremvault/.* (backup|reindex|gc)( |\$)" >/dev/null
        case $? in 0) echo busy ;; 1) echo free ;; esac') || true
    case $answer in
        free) ;;
        busy) fail "a backup of worker $remove is running. Wait until it has finished, or stop it on the" \
            "status page. Nothing was removed" ;;
        *) fail "cannot find out whether a backup of worker $remove is running. Nothing was removed" ;;
    esac
}

read_worker() { # read_worker FILE: from the worker, also if it is stopped; or nothing
    local path
    if [ -z "$stopped" ]; then
        look_inside "$remove" cat "$1" || true
    elif [ -n "$mounted" ]; then
        # A link in there must not lead to a file of the host.
        path=$(realpath -e "$LXC/$remove/rootfs$1" 2>/dev/null) || return 0
        case $path in "$(realpath "$LXC/$remove/rootfs")"/*) cat "$path" ;; esac
    fi
}

check_archive_folder() { # may everything in it be deleted?
    local each other path entry
    [ -d "$folder" ] && [ -n "$(ls -A "$folder")" ] ||
        fail "there is no archive in $folder. Is its disk mounted? Without --delete-archive, only the" \
            "container is removed"
    [ "$(realpath "$folder")" = "$folder" ] && [ ! -L "$folder/.system" ] &&
        [ ! -L "$folder/.system/install.json" ] || fail "$folder contains a link where none may be"
    [ -n "$archive" ] && [ "$(archive_in "$folder")" = "$archive" ] ||
        fail "$folder is not the archive of worker $remove, or its install.json is damaged"
    for each in $(pct list | awk 'NR > 1 { print $1 }'); do
        [ "$each" != "$remove" ] || continue
        for other in $(pct config "$each" | sed -n 's|^mp[0-9]*: *\(/[^,]*\).*|\1|p'); do
            case $other/ in "$folder"/*) fail "container $each uses $other, which is in this archive" ;; esac
            case $folder/ in "$other"/*) fail "container $each uses $other, which contains this archive" ;; esac
        done
    done
    path=$(findmnt -rn -o TARGET | awk -v folder="$folder/" 'index($0, folder) == 1' | head -n 1)
    [ -z "$path" ] || fail "another disk is mounted in the archive: $path"
    for path in "$folder"/* "$folder"/.[!.]* "$folder"/..?*; do
        entry=${path##*/}
        [ -e "$path" ] || [ -L "$path" ] || continue
        case $entry in
            store | runs | .system) ;;
            lost+found) ;; # of the filesystem; it stays
            *) fail "$folder also contains something that is not part of the archive: $entry." \
                "Move it away first" ;;
        esac
    done
}

delete_the_archive() {
    # rm deletes a link itself and never what it points to. The ID goes last, so that this can be
    # repeated if it stops halfway.
    run rm -rf --one-file-system -- "$folder/store" "$folder/runs"
    run rm -rf --one-file-system -- "$folder/.system"
    if [ "$(findmnt -n -o TARGET -T "$folder")" != "$folder" ]; then run rmdir -- "$folder"; fi
}

list_backups() { # list_backups ID: the Proxmox backups of a container, protected ones marked
    local place answer
    for place in $(pvesm status --content backup | awk 'NR > 1 && $3 == "active" { print $1 }'); do
        if ! answer=$(pvesh get "/nodes/localhost/storage/$place/content" --content backup \
            --vmid "$1" --output-format json 2>/dev/null) ||
            ! perl -MJSON::PP -e 'local $/; for (@{ decode_json(<STDIN>) }) {
                print "  $_->{volid}", ($_->{protected} ? "  (protected)" : ""), "\n" }' <<<"$answer"
        then echo "  $place: cannot be read; look there yourself"; fi
    done
}

remove_worker() {
    local each stopped='' role found='' admins=() archive='' folder more='' config print='' tenant='' \
        text answer backups known=1
    if matches "$remove" "$GUID"; then
        for each in $(pct list | awk 'NR > 1 { print $1 }'); do
            is_ours "$each" || continue
            folder=$(mount_of "$each")
            [ -n "$folder" ] && [ "$(archive_in "$folder")" = "$remove" ] || continue
            [ -z "$found" ] || fail "containers $found and $each use this archive; name one by its number"
            found=$each
        done
        [ -n "$found" ] || fail "no worker on this host has the archive $remove. If its disk is not" \
            "mounted, use the number of the container"
        remove=$found
    fi
    config=$(pct config "$remove" 2>/dev/null) || fail "there is no container $remove"
    is_ours "$remove" || fail "container $remove was not created by this script"
    folder=$(mount_of "$remove")
    [ -n "$folder" ] || fail "container $remove is not a worker. The admin is never removed"
    [[ $folder == /* ]] || fail "the archive is on a disk of the container itself, $folder. Deleting the" \
        "container would delete it; this is not supported"
    [ "$(pct status "$remove")" = "status: running" ] || stopped=1
    role=$(find_role "$remove")
    [ "$role" = worker ] || [ "$role" = unfinished ] ||
        fail "container $remove also has the status page. Upgrade it first: run this script without options"
    ! contains '^lock:' <<<"$config" ||
        fail "container $remove is locked by Proxmox ($(sed -n 's/^lock: *//p' <<<"$config")). Try again later"
    ! contains '^protection: *1' <<<"$config" ||
        fail "container $remove is protected against removal in Proxmox (Options > Protection)"
    [ -n "$stopped" ] || refuse_if_busy

    for each in $(pct list | awk 'NR > 1 { print $1 }'); do
        if is_ours "$each" && [ -z "$(mount_of "$each")" ]; then admins+=("$each"); fi
    done
    [ ${#admins[@]} -le 1 ] || fail "there are several admin containers: ${admins[*]}"
    if [ ${#admins[@]} = 1 ]; then
        [ "$(pct status "${admins[0]}")" = "status: running" ] ||
            fail "admin ${admins[0]} is not running. It must forget the worker, so start it first"
        look_inside "${admins[0]}" /usr/local/bin/opv unpair --help >/dev/null ||
            fail "admin ${admins[0]} is too old for this. Upgrade first: run this script without options"
    fi

    trap leave_removal EXIT
    trap 'exit 130' INT TERM HUP
    if [ -z "$dry_run" ]; then
        exec 9>"${OPV_TEST_RUN:-/run}/onpremvault-install.lock"
        flock -n 9 || fail "this script is running already"
    fi
    if [ -n "$stopped" ]; then
        # Not started: that could begin a backup.
        if [ -n "$dry_run" ]; then
            known=''
        elif pct mount "$remove" >/dev/null 9>&-; then
            mounted=1
        else
            known=''
        fi
    fi
    text=$(read_worker "$settings")
    archive=$(sed -n 's/^OPV_ARCHIVE_ID="\{0,1\}\([0-9a-f-]*\)"\{0,1\}$/\1/p' <<<"$text")
    tenant=$(sed -n 's/^OPV_TENANT_ID="\{0,1\}\([0-9A-Fa-f-]*\)"\{0,1\}$/\1/p' <<<"$text")
    [ -n "$archive" ] || archive=$(archive_in "$folder")
    [ -z "$archive" ] || matches "$archive" "$GUID" || fail "the ID of the archive is damaged"
    # Without the ID, the admin would go on asking for this worker, and send mails.
    [ -n "$archive" ] || [ "$role" = unfinished ] || [ ${#admins[@]} -eq 0 ] ||
        fail "cannot find out the ID of the archive of worker $remove, so the admin cannot forget it." \
            "Start the container and try again"
    print=$(read_worker /var/lib/onpremvault/secrets/cert.pem |
        openssl x509 -noout -fingerprint -sha1 2>/dev/null | sed 's/.*=//; s/://g') || print=''
    if [ -n "$mounted" ]; then
        pct unmount "$remove" >/dev/null 9>&-
        mounted=''
    fi
    [ -z "$delete_archive" ] || check_archive_folder
    backups=$(list_backups "$remove")
    more=$(grep -E '^(mp[1-9][0-9]*|unused[0-9]+): *[^/ ]' <<<"$config") || true

    cat <<PLAN

Remove worker $remove ($(sed -n 's/^hostname: *//p' <<<"$config"))
  Tenant         ${tenant:-not known}
  Archive        ${archive:-none} in $folder
PLAN
    if [ -n "$delete_archive" ]; then
        echo "                 WILL BE DELETED, with $(find "$folder/runs" -mindepth 2 -maxdepth 2 \
            -name run.json 2>/dev/null | wc -l) finished backups. There is no way back"
    else
        echo "                 stays as it is"
    fi
    if [ ${#admins[@]} = 1 ]; then
        echo "  Admin ${admins[0]}      forgets this worker. Nothing else changes there"
    else
        echo "  Admin          there is none"
    fi
    echo "  Container      is stopped and deleted with its system disk, key and local history"
    [ -z "$more" ] || printf '                 and with these disks:\n%s\n' "$more"
    echo "  Other workers are not touched."
    echo
    if [ -n "$print" ]; then
        echo "Afterwards, remove this certificate from the app in Microsoft Entra (thumbprint):"
        echo "  $print"
    elif [ -z "$known" ]; then
        echo "The thumbprint of the certificate is not known, because the container is not running."
    else
        echo "The worker has no certificate that can be read."
    fi
    echo "Proxmox backups of container $remove. They stay, and contain its key:"
    echo "${backups:-  none}"
    echo

    if [ -n "$delete_archive" ] && [ -z "$dry_run" ]; then
        read -r -p "To DELETE the archive, type the first 8 characters of its ID ($archive): " answer || answer=''
        [ "$answer" = "${archive:0:8}" ] || fail "not confirmed; nothing was removed"
    fi
    if [ -z "$yes" ] && [ -z "$dry_run" ]; then
        read -r -p "Remove worker $remove? [y/N] " answer || answer=''
        [ "$answer" = y ] || [ "$answer" = Y ] || fail "nothing was removed"
    fi

    if [ -z "$stopped" ]; then
        [ -n "$dry_run" ] || paused=1
        pause_worker || fail "the schedule of worker $remove cannot be stopped"
        [ -n "$dry_run" ] || refuse_if_busy # one can have started in the meantime
    fi
    if [ ${#admins[@]} = 1 ] && [ -n "$archive" ]; then
        inside "${admins[0]}" /usr/local/bin/opv unpair "$archive" \
            ${delete_archive:+--forget-history} || fail "admin ${admins[0]} could not forget the worker"
    fi
    paused='' # from here on, it can only go forward
    [ -n "$dry_run" ] || begun=1
    [ -n "$stopped" ] || run pct stop "$remove"
    [ -z "$delete_archive" ] || delete_the_archive
    run pct destroy "$remove" --purge 1

    echo
    if [ -n "$dry_run" ]; then
        echo "Dry run: nothing was changed."
        return
    fi
    echo "Worker $remove is removed."
    if [ -n "$delete_archive" ]; then
        echo "Its archive in $folder is deleted."
    else
        echo "Its archive is still in $folder. To use it again: install.sh --data $folder"
    fi
    echo "Still to do in Microsoft Entra: remove the certificate ${print:-of this worker} from the app, or"
    echo "delete the app if nothing else uses it."
    if [ -n "$backups" ]; then
        echo "The Proxmox backups listed above still contain the key. Delete them when you no longer need them;"
        echo "protected ones must be unprotected first."
    fi
}
if [ -n "$remove" ]; then
    remove_worker
    exit 0
fi

workers=() old='' found_admin='' admin_role=''
declare -A folder_of
for id in $(pct list | awk 'NR > 1 { print $1 }'); do
    is_ours "$id" || continue
    if [ "$(pct status "$id")" != "status: running" ]; then
        if [ -n "$dry_run" ]; then
            echo "Container $id is not running; --dry-run assumes that its installation is complete."
        else
            echo "Starting container $id ..."
            run pct start "$id"
        fi
    fi
    role=$(find_role "$id")
    folder_of[$id]=$(mount_of "$id")
    if [ -z "${folder_of[$id]}" ]; then
        [ "$role" != worker ] && [ "$role" != both ] || fail "container $id has no data folder (mp0)"
        [ -z "$found_admin" ] || fail "there are two admin containers, $found_admin and $id"
        found_admin=$id admin_role=$role
        continue
    fi
    if [ "$role" = both ]; then
        [ -z "$old" ] || fail "there are two older installations, $old and $id; this is not supported"
        old=$id
    fi
    workers+=("$id")
done

if [ -n "$found_admin" ]; then
    [ -z "$admin" ] || [ "$admin" = "$found_admin" ] || fail "the admin is container $found_admin already"
    admin=$found_admin
else
    admin=${admin:-100}
fi

# Which worker is new, and which ones are upgraded?
new='' targets=() upgrade_admin=''
if [ -n "$data" ]; then
    matches "$data" '^/[A-Za-z0-9._/-]+$' || fail "--data must be a full path without special characters"
    [ "$(realpath -m "$data")" = "$data" ] || fail "--data must be written as $(realpath -m "$data")"
fi
if [ -n "$ctid" ] && pct config "$ctid" >/dev/null 2>&1; then
    is_ours "$ctid" || fail "container $ctid exists, but this script has not created it"
    if [ "$ctid" = "$found_admin" ]; then
        [ -z "$data" ] || fail "container $ctid is the admin; it has no data folder"
        upgrade_admin=1
    else
        [ -z "$data" ] || [ "$data" = "${folder_of[$ctid]}" ] ||
            fail "container $ctid uses the data folder ${folder_of[$ctid]}, not $data"
        targets=("$ctid")
    fi
elif [ -n "$ctid" ] || [ -n "$data" ] || [ -n "$add" ]; then
    for id in "${workers[@]}"; do
        if [ -n "$data" ] && [ "${folder_of[$id]}" = "$data" ]; then
            [ -z "$ctid" ] && [ -z "$add" ] || fail "container $id uses the data folder $data already"
            targets=("$id")
        fi
    done
    [ ${#targets[@]} -gt 0 ] || new=1
elif [ ${#workers[@]} -gt 0 ] || [ -n "$found_admin" ]; then
    targets=("${workers[@]}")
    [ -z "$found_admin" ] || upgrade_admin=1
else
    fail "--data is missing: the folder on the host for the archive; see --help"
fi

[ -z "$add" ] || [ -n "$new" ] || fail "--new is only for a new container"

check_folder() { # an archive must not be inside another one
    local id
    for id in "${workers[@]}"; do
        case $data/ in "${folder_of[$id]}"/*) fail "$data is inside the archive of container $id" ;; esac
        case ${folder_of[$id]}/ in "$data"/*) fail "$data contains the archive of container $id" ;; esac
    done
}
if [ -n "$new" ]; then
    [ -z "$old" ] || fail "upgrade the older installation in container $old first: run this without --data"
    [ -z "$data" ] || check_folder
    # An archive that exists says itself which tenant it is for.
    if [ -z "$domain$tenant" ] && { [ -z "$data" ] || [ ! -f "$data/.system/install.json" ]; }; then
        ask domain "A domain of the Microsoft 365 tenant, such as example.com (empty: enter its ID)" \
            "$DOMAIN|^\$"
    fi
    short=''
    if matches "$domain" "$DOMAIN"; then short=${domain%%.*}; else domain=''; fi
    if [ -z "$name" ] && [ -n "$short" ]; then
        name=opv-${short:0:50}
        name=${name%-}
    fi
    if [ -z "$data" ] && [ -n "$add" ]; then
        # Beside the archive that exists, but never on the system disk.
        suggestion=''
        if [ ${#workers[@]} -gt 0 ]; then
            beside=$(dirname "${folder_of[${workers[0]}]}")
            [ "$(findmnt -n -o TARGET -T "$beside")" = / ] ||
                suggestion=$beside/${short:-$(printf 'tenant-%s' $((${#workers[@]} + 1)))}
        fi
        ask data "Folder on this host for the archive, new or empty" '^/[A-Za-z0-9._/-]+$' "$suggestion"
        [ "$data" != "<asked for>" ] || fail "--dry-run needs --data here"
        [ "$(realpath -m "$data")" = "$data" ] || fail "write the folder as $(realpath -m "$data")"
        check_folder
    fi
fi
if [ -n "$new" ]; then
    [ -n "$data" ] || fail "--data is missing: the folder on the host for the archive; see --help"
    if [ -z "$ctid" ]; then
        for ctid in $(seq 101 999); do
            if [ "$ctid" != "$admin" ] && free_id "$ctid"; then break; fi
            ctid=''
        done
        [ -n "$ctid" ] || fail "there is no free number for the container; choose one with --ctid"
    fi
    [ "$ctid" != "$admin" ] && [ "$ctid" != 100 ] || fail "$ctid is reserved for the admin"
    free_id "$ctid" || fail "the number $ctid is in use already"
    if [ -z "$name" ]; then
        name=onpremvault
        [ ${#workers[@]} -eq 0 ] || name=opv-$ctid
    fi
    for id in "${workers[@]}"; do # pages and mails show this name
        if pct config "$id" | contains -Fxi "hostname: $name"; then
            [ ${#for_worker[@]} -eq 0 ] || [[ " ${for_worker[*]} " != *" --hostname "* ]] ||
                fail "container $id has the host name $name already"
            name=$name-$ctid
            break
        fi
    done
fi

# An archive needs an admin, also if somebody has removed it.
new_admin=''
if [ -z "$found_admin" ]; then
    new_admin=1
    free_id "$admin" ||
        fail "container $admin is used by something else; choose a number for the admin with --admin-ctid"
fi

# A container that was created, but whose installation stopped halfway, is finished like a new one.
fresh='' configured='' archive_known=''
if [ -n "$new" ]; then
    fresh=$ctid
else
    for id in "${targets[@]}"; do
        if [ -n "$dry_run" ] && [ "$(pct status "$id")" != "status: running" ]; then continue; fi
        if look_inside "$id" grep -q '^OPV_ARCHIVE_ID=.' "$settings"; then continue; fi
        [ -z "$fresh" ] || fail "containers $fresh and $id are not finished; choose one with --ctid"
        [ "$id" != "$old" ] ||
            fail "container $id is not finished; finish it with the installer of its own version first"
        fresh=$id
        ! look_inside "$id" test -e "$settings" || configured=1
        data=${folder_of[$id]}
    done
fi
[ -n "$fresh" ] || archive_known=1

[ ${#for_worker[@]} -eq 0 ] || { [ -n "$fresh" ] && [ -z "$configured" ]; } ||
    fail "${for_worker[*]} can only be used for a new worker"
[ ${#for_admin[@]} -eq 0 ] || [ -n "$new_admin" ] ||
    fail "container $admin exists; ${for_admin[*]} can only be used for a new admin"
[ ${#for_new[@]} -eq 0 ] || [ -n "$new_admin" ] || [ -n "$new" ] ||
    fail "${for_new[*]} can only be used for new containers"
if [ ${#for_one[@]} -gt 0 ]; then
    if [ -n "$fresh" ]; then one=$fresh; else one=${targets[0]:-}; fi
    if [ -z "$one" ] || { [ -z "$new" ] && [ ${#targets[@]} != 1 ]; }; then
        fail "${for_one[*]} is for one worker; choose it with --ctid"
    fi
fi

if [ -n "$fresh" ]; then
    [ -d "$data" ] || [ -d "$(dirname "$data")" ] || fail "$(dirname "$data") does not exist"
    nearest=$data
    [ -d "$data" ] || nearest=$(dirname "$data")
    [ "$(findmnt -n -o TARGET -T "$nearest")" != / ] ||
        fail "$data is on the system disk of the host. Is the data disk mounted?"
fi
for id in "${targets[@]}"; do
    [ "$(findmnt -n -o TARGET -T "${folder_of[$id]}")" != / ] ||
        fail "${folder_of[$id]} is on the system disk of the host. Is the data disk mounted?"
done

prepare_folder='' archive='' archive_tenant=''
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
        archive_tenant=$(sed -n 's/.*"tenant_id": *"\([0-9A-Fa-f-]*\)".*/\1/p' "$data/.system/install.json")
        [ -z "$tenant" ] || [ -z "$archive_tenant" ] || [ "${tenant,,}" = "${archive_tenant,,}" ] ||
            fail "the archive in $data belongs to another tenant, $archive_tenant. Nothing was changed."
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
if [ -n "$new" ] || [ -n "$new_admin" ]; then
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

splitting=''
for id in "${targets[@]}"; do [ "$id" != "$old" ] || splitting=1; done
[ -z "$old" ] || [ -n "$splitting" ] || [ -z "$new_admin" ] ||
    fail "upgrade the older installation in container $old first: run this without --ctid"

# The Proxmox backup of an older installation, the only way back to one container.
readonly BACKUP_NOTE=/etc/onpremvault/backup-before-split
backups() { pvesm list "$backup_storage" --content backup --vmid "$old" | awk 'NR > 1 { print $1 }' | sort; }
backup='' make_backup=''
if [ -n "$splitting" ] && [ -z "$no_backup" ]; then
    noted=$(look_inside "$old" cat "$BACKUP_NOTE" || true)
    if [ -n "$noted" ]; then
        backup_storage=${noted%%:*}
        if backups | contains -Fx -- "$noted"; then backup=$noted; fi
    fi
    if [ -z "$backup" ]; then
        make_backup=1
        able=$(pvesm status --content backup | awk 'NR > 1 && $3 == "active" { print $1 }')
        backup_storage=${backup_storage:-${able%%$'\n'*}}
        contains -Fx -- "$backup_storage" <<<"${able:-none}" ||
            fail "no storage can hold the Proxmox backup of container $old (--backup-storage)." \
                "Without a backup, only --no-backup continues"
    fi
fi

# --- the time of the backup: the first free half hour from 01:30

time_of() {
    look_inside "$1" sed -n 's/^OnCalendar=\*-\*-\* \([0-9:]*\)$/\1/p' \
        /etc/systemd/system/opv-backup.timer.d/time.conf | grep . || echo 01:30
}
if [ -n "$fresh" ] && [ -z "$backup_time" ]; then
    taken=' '
    for id in "${workers[@]}"; do [ "$id" = "$fresh" ] || taken+="$(time_of "$id") "; done
    for minutes in $(seq 90 30 1410) 30 60; do
        backup_time=$(printf '%02d:%02d' $((minutes / 60)) $((minutes % 60)))
        [[ $taken == *" $backup_time "* ]] || break
    done
fi

# --- the certificate for Microsoft 365

print_of() { openssl x509 -noout -fingerprint -sha256 | sed 's/.*=//'; }
if [ -n "$cert" ]; then
    given=$(print_of <"$cert") || fail "$cert is not a certificate in PEM format"
    for id in "${workers[@]}"; do
        [ "$id" != "${fresh:-${targets[0]:-}}" ] || continue
        [ "$(look_inside "$id" cat /var/lib/onpremvault/secrets/cert.pem | print_of 2>/dev/null)" != "$given" ] ||
            fail "worker $id uses this certificate. Every worker needs its own, or one of them could" \
                "read the other tenant. Without --cert, a new one is created"
    done
    echo "WARNING: with --cert, the key exists in more than one place. Without it, a new key is created"
    echo "         inside the container and never leaves it. Delete $key when the installation works."
fi

# --- which tenant? Microsoft tells the ID of a domain to everybody, without signing in

find_tenant() { # find_tenant DOMAIN: print its ID, or nothing
    local url="https://login.microsoftonline.com/$1/v2.0/.well-known/openid-configuration" answer
    if command -v curl >/dev/null; then
        answer=$(curl -s --max-time 20 --proto =https "$url")
    else
        answer=$(wget -q -T 20 -t 1 -O - "$url")
    fi || true
    sed -n 's|.*"token_endpoint" *: *"https://login\.microsoftonline\.com/\([0-9A-Fa-f-]*\)/.*|\1|p' <<<"$answer"
}
if [ -n "$fresh" ] && [ -z "$configured" ] && [ -z "$tenant" ]; then
    if [ -z "$domain" ] && [ -z "$archive_tenant" ] && [ -z "$new" ]; then
        ask domain "A domain of the Microsoft 365 tenant, such as example.com (empty: enter its ID)" \
            "$DOMAIN|^\$"
    fi
    found_tenant=''
    if matches "$domain" "$DOMAIN"; then
        found_tenant=$(find_tenant "$domain")
        if ! matches "$found_tenant" "$GUID"; then
            found_tenant=''
            echo "Microsoft does not know $domain, or cannot be reached. Enter the ID of the tenant:" \
                "Entra admin center > Overview."
        fi
    fi
    if [ -n "$archive_tenant" ]; then
        [ -z "$found_tenant" ] || [ "${found_tenant,,}" = "${archive_tenant,,}" ] ||
            fail "the archive in $data belongs to another tenant than $domain. Nothing was changed."
        tenant=$archive_tenant
        echo "Tenant ID: $tenant (from the archive)"
    elif [ -n "$found_tenant" ]; then
        echo "The tenant of $domain has the ID $found_tenant."
        if [ -n "$dry_run" ]; then tenant=$found_tenant; fi
        ask tenant "Press Enter if that is right, or type another ID" "$GUID" "$found_tenant"
    else
        ask tenant "Tenant ID" "$GUID"
    fi
fi

# --- what is going to happen

network_text() { echo "$bridge, $1${2:+, gateway $2}"; }
echo
if [ -n "$splitting" ]; then
    cat <<PLAN
Container $old has everything in one. It is upgraded and then split:
  Container $old   becomes the worker: archive, key for Microsoft 365, backups
  Container $admin   the admin: status page, mails and their passwords, history. No access to the archive
  The page moves to the address of container $admin and is off for a few minutes. Your password stays.
  Nothing in ${folder_of[$old]} is changed.
PLAN
    if [ -n "$backup" ]; then
        echo "  Proxmox backup of container $old: $backup (from an earlier try)"
    elif [ -n "$make_backup" ]; then
        echo "  Proxmox backup of container $old: first of all, on $backup_storage"
    else
        echo "  WARNING: --no-backup: there is no way back to one container"
    fi
fi
for id in "${targets[@]}"; do
    if [ "$id" != "$old" ] && [ "$id" != "$fresh" ]; then
        echo "Upgrade of worker $id, archive in ${folder_of[$id]}"
    fi
done
[ -z "$upgrade_admin" ] || echo "Upgrade of admin $admin"
if [ -n "$new_admin" ]; then
    cat <<PLAN
New admin container
  ID             $admin
  Host name      $admin_name
  System disk    $ADMIN_DISK GB on $storage
  Network        $(network_text "$admin_ip" "$admin_gateway")
  Size           $ADMIN_MEMORY MB memory, $ADMIN_CORES processors
PLAN
fi
if [ -n "$new" ]; then
    cat <<PLAN
New worker container
  ID             $ctid
  Host name      $name
  System disk    $disk GB on $storage
  Network        $(network_text "$ip" "$gateway")
  Size           $memory MB memory, $cores processors
PLAN
elif [ -n "$fresh" ]; then
    echo "Worker $fresh: finish its installation"
fi
if [ -n "$fresh" ]; then
    echo "  Data folder    $data, visible in the container as /data"
    echo "  Backup         every night at $backup_time"
    [ -z "$tenant" ] || echo "  Tenant         $tenant${domain:+ ($domain)}"
    for id in "${workers[@]}"; do
        [ "$id" != "$fresh" ] || continue
        other=$(look_inside "$id" sed -n 's/^OPV_TENANT_ID="\{0,1\}\([^"]*\)"\{0,1\}$/\1/p' "$settings" || true)
        if [ -n "$other" ] && [ "${other,,}" = "${tenant,,}" ]; then
            echo "  WARNING: worker $id backs up this tenant already. This would be a second archive of it."
        fi
    done
    [ -z "$prepare_folder" ] || echo "  Archive        new; the folder gets the owner $HOST_OWNER"
    [ -z "$archive" ] || echo "  Archive        existing one, $archive"
fi
echo "Time zone $timezone (that of this host), version $ref from $repo"
echo

if [ -n "$fresh" ] && [ -z "$configured" ]; then
    ask client "Client ID of the app, if it exists already (empty: a script creates the app later)" \
        "$GUID|^\$"
    ask mailboxes "Mailboxes: all, or addresses with commas" "$LIST" all
    ask sites "SharePoint sites: all, none, or addresses with commas" "$LIST" all
    [ -z "$yes" ] || exports=${exports:-no}
    ask exports "Allow exports on the status page? Whoever controls it can then read this archive (yes/no)" \
        '^(yes|no)$' no
fi

web_setting() { look_inside "$1" sed -n 's/^OPV_WEB_ALLOW="\(..*\)"$/\1/p' "$settings"; }
web_change='' # whether the networks are given or asked for now
if [ -n "$web_allow" ]; then
    web_change=1
elif [ -n "$splitting" ]; then
    web_allow=$(web_setting "$old" || true)
fi
web_known=1
if [ -n "$new_admin" ]; then
    web_known=$web_allow
elif [ -z "$web_allow" ] && [ -z "$dry_run" ]; then
    web_known=$(web_setting "$admin" || true)
fi
if [ -z "$web_known" ]; then
    web_change=1
    while true; do
        ask web_allow "Networks that may open the status page, such as 192.0.2.0/24; own = the \
network of the admin container" '^[0-9A-Za-z:./,]+$' own
        if check_networks "$web_allow"; then break; fi
        web_allow=''
    done
fi

# Not an error: the page can be meant for other networks only.
warn_if_outside() { # warn_if_outside ADDRESS...
    local network address networks
    IFS=, read -r -a networks <<<"$web_allow"
    for network in "${networks[@]}"; do
        [ "$network" != own ] || return 0
        [[ $network != *:* ]] || continue
        for address in "$@"; do
            if contains_address "$network" "$address"; then return 0; fi
        done
    done
    echo
    echo "WARNING: the container's own address ($*) is not in the allowed networks: $web_allow"
    echo "         Computers in the same network as the container cannot open the status page."
    if [ -z "$yes" ] && [ -z "$dry_run" ]; then
        read -r -p "Continue anyway? [y/N] " answer || answer=''
        [ "$answer" = y ] || [ "$answer" = Y ] || fail "choose other networks with --web-allow"
    fi
}
if [ -n "$web_allow" ] && [ -n "$new_admin" ] && [ "$admin_ip" != dhcp ]; then
    warn_if_outside "${admin_ip%/*}"
fi
[ -z "$web_allow" ] || echo "The status page can be opened from: $web_allow"
if [ -n "$archive" ] && [ -z "$dry_run" ]; then
    echo "$data already contains an archive. It will be used for new backups; nothing is deleted."
    read -r -p "To confirm, type the first 8 characters of its ID ($archive): " answer || answer=''
    [ "$answer" = "${archive:0:8}" ] || fail "not confirmed; nothing was changed"
fi
if [ -n "$make_backup" ] && [ -z "$yes" ] && [ -z "$dry_run" ]; then
    echo "The Proxmox backup of container $old contains its key and passwords, but not the archive."
    read -r -p "Create it now on $backup_storage? [y/N] " answer || answer=''
    [ "$answer" = y ] || [ "$answer" = Y ] ||
        fail "nothing was changed. To split container $old without a backup, use --no-backup"
fi
if [ -z "$yes" ] && [ -z "$dry_run" ]; then
    read -r -p "Continue? [y/N] " answer || answer=''
    [ "$answer" = y ] || [ "$answer" = Y ] || fail "nothing was changed"
fi

# --- tools for the work

temporary='' undo='' done_all=''
at_the_end() {
    local code=$?
    trap - EXIT INT TERM HUP
    set +e
    [ -z "$temporary" ] || rm -rf "$temporary"
    if [ -n "$undo" ]; then
        echo "The split did not work. Container $old gets page and mails back ..." >&2
        if inside "$old" bash "$REPO/split.sh" undo; then
            echo "Everything runs in container $old as before." >&2
        else
            echo "ERROR: that did not work either. See: pct exec $old -- journalctl -n 50" >&2
        fi
        run pct stop "$admin"
    fi
    [ -n "$done_all" ] || echo "Not finished. You can safely run the same command again." >&2
    exit "$code"
}
trap at_the_end EXIT
trap 'exit 130' INT TERM HUP
if [ -z "$dry_run" ]; then
    exec 9>"${OPV_TEST_RUN:-/run}/onpremvault-install.lock"
    flock -n 9 || fail "this script is running already"
fi

# Secrets pass through the host only like this: as files of root in memory, removed right after.
transfer() { # transfer FROM_ID FILE TO_ID FILE
    if [ -n "$dry_run" ]; then
        echo "  would copy $2 from container $1 to $4 in container $3"
        return
    fi
    temporary=$(mktemp -d "${OPV_TEST_RUN:-/run}/onpremvault.XXXXXXXX") # only root can open it
    local code=0
    { pct pull "$1" "$2" "$temporary/file" --perms 0600 &&
        pct push "$3" "$temporary/file" "$4" --perms 0600; } || code=$?
    rm -rf "$temporary"
    temporary=''
    return $code
}

create_container() { # create_container ID NAME DISK MEMORY CORES IP GATEWAY [DATA]
    local template network more=()
    run pveam update
    template=$(pveam available --section system |
        awk '$2 ~ /^debian-13-standard_.*_amd64/ { print $2 }' | sort -V | tail -n 1)
    [ -n "$template" ] || fail "there is no Debian 13 template; try 'pveam update'"
    if ! pveam list "$template_storage" | contains -F "/$template "; then
        run pveam download "$template_storage" "$template"
    fi
    network="name=eth0,bridge=$bridge,ip=$6${7:+,gw=$7}"
    [ -z "${8:-}" ] || more=(--mp0 "$8,mp=/data")
    run pct create "$1" "$template_storage:vztmpl/$template" \
        --unprivileged 1 --features nesting=1 --onboot 1 --tags "$TAG" \
        --hostname "$2" --timezone host --memory "$4" --swap 512 --cores "$5" \
        --rootfs "$storage:$3" --net0 "$network" "${more[@]}" \
        --description "OnPremVault. Created and upgraded by deploy/proxmox/install.sh."
    run pct start "$1"
}

wait_for_network() {
    [ -z "$dry_run" ] || return 0
    local try
    for try in $(seq 60); do
        if look_inside "$1" getent hosts deb.debian.org >/dev/null; then return 0; fi
        [ "$try" != 2 ] || echo "Waiting for the network of container $1 ..."
        sleep 1
    done
    echo "ERROR: container $1 has no network or no DNS; check bridge and address" >&2
    return 2
}

address_of() { # the first IPv4 address
    local each
    for each in $(look_inside "$1" hostname -I); do
        if [[ $each != *:* ]]; then
            echo "$each"
            return
        fi
    done
    [ -n "$dry_run" ] || fail "container $1 has no IPv4 address"
    echo "ADDRESS-OF-$1"
}
mac_of() { pct config "$1" | sed -n 's/^net0:.*hwaddr=\([0-9A-Fa-f:]*\).*/\1/p'; }

get_program() { # get_program ID: the chosen version, in a folder of the container
    inside "$1" sh -c 'command -v git >/dev/null || { apt-get -qq update && \
        DEBIAN_FRONTEND=noninteractive apt-get -qq -y -o Dpkg::Use-Pty=0 install --no-install-recommends git ca-certificates; }' ||
        return
    # shellcheck disable=SC2016  # $1 and $2 belong to the shell in the container
    inside "$1" sh -c '
        set -e
        cd /
        [ -d /opt/onpremvault/repo/.git ] || git clone --quiet --no-checkout "$1" /opt/onpremvault/repo
        cd /opt/onpremvault/repo
        git remote set-url origin "$1"
        git fetch --quiet --prune --tags --force origin
        commit=$(git rev-parse --verify --quiet "origin/$2^{commit}" ||
            git rev-parse --verify --quiet "$2^{commit}") ||
            { echo "ERROR: there is no branch, tag or commit $2" >&2; exit 2; }
        git cat-file -e "$commit:deploy/proxmox/split.sh" 2>/dev/null ||
            { echo "ERROR: $2 is from before admin and worker had their own containers." \
                "There is no way back to it" >&2; exit 2; }
        git checkout --quiet --force --detach "$commit"
    ' sh "$repo" "$ref"
}

setup() { # setup ID OPTION...
    local id=$1
    shift
    wait_for_network "$id" || return
    get_program "$id" || return
    inside "$id" bash "$REPO/setup.sh" --timezone "$timezone" "$@"
}

import_file() { # import_file ID FILE NAME
    inside "$1" install -d -m 0700 /root/opv-import
    run pct push "$1" "$2" "/root/opv-import/$3" --perms 0600
}
import_certificate() { # import_certificate ID
    [ -n "$cert" ] || return 0
    import_file "$1" "$cert" cert.pem
    import_file "$1" "$key" key.pem
}

problems=()
upgrade() { # upgrade ID KIND OPTION...
    local id=$1 kind=$2 code=0
    shift 2
    echo
    echo "=== $kind $id"
    setup "$id" "$@" || code=$?
    case $code in
        0) ;;
        3) problems+=("$kind $id was skipped, because a backup is running. Run this again later.") ;;
        *) problems+=("$kind $id was not upgraded; see the error above.") ;;
    esac
    return "$code"
}

is_connected() { # is_connected WORKER: does the admin get answers from it?
    local id
    id=$(look_inside "$1" sed -n 's/^OPV_ARCHIVE_ID="\{0,1\}\([0-9a-f-]*\)"\{0,1\}$/\1/p' "$settings")
    [ -n "$id" ] && { look_inside "$admin" /usr/local/bin/opv workers || true; } |
        contains -E "archive $id  OK\$"
}

connect() { # connect WORKER: only if they are not connected
    if [ -n "$dry_run" ]; then
        [ "$1" = "$fresh" ] || return 0 # normally there is nothing to do
    elif is_connected "$1"; then
        return 0
    fi
    echo "Connecting admin $admin with worker $1 ..."
    inside "$1" sh -c 'umask 077; mkdir -p /root/opv-move; /usr/local/bin/opv worker-token >/root/opv-move/pair 2>/dev/null' ||
        return
    inside "$admin" sh -c 'umask 077; mkdir -p /root/opv-move' || return
    transfer "$1" /root/opv-move/pair "$admin" /root/opv-move/pair || return
    inside "$admin" sh -c '/usr/local/bin/opv pair </root/opv-move/pair; code=$?; rm -rf /root/opv-move; exit $code' ||
        return
    inside "$1" rm -rf /root/opv-move
}

# --- 1. an older installation: Proxmox backup, then a normal upgrade

if [ -n "$make_backup" ]; then
    echo
    echo "=== Proxmox backup of container $old"
    before=$([ -n "$dry_run" ] || backups) || fail "cannot read the list of backups on $backup_storage"
    # Protected and without pruning: other backups stay, and no schedule removes this one.
    run vzdump "$old" --storage "$backup_storage" --mode snapshot --compress zstd --remove 0 \
        --protected 1 --notes-template "OnPremVault before the split into admin and worker"
    if [ -z "$dry_run" ]; then
        backup=$(comm -13 <(echo "$before") <(backups) | tail -n 1)
        [ -n "$backup" ] || fail "the backup is not on $backup_storage"
        echo "Stored: $backup ($(pvesm path "$backup" 2>/dev/null || echo "see $backup_storage"))"
        # shellcheck disable=SC2016  # $1 belongs to the shell in the container
        inside "$old" sh -c 'echo "$1" >"$2"' sh "$backup" "$BACKUP_NOTE"
    fi
fi
if [ -n "$splitting" ]; then
    more=()
    [ -z "$web_change" ] || more+=(--web-allow "$web_allow")
    [ -z "$backup_time" ] || more+=(--backup-time "$backup_time")
    import_certificate "$old"
    upgrade "$old" "Container" "${more[@]}" || fail "${problems[0]}"
fi

# --- 2. the admin, if there is none

if [ -n "$splitting" ]; then admin_role="admin-new"; fi
[ -n "$admin_role" ] && [ "$admin_role" != unfinished ] || admin_role="admin"
prepare_admin() { # prepare_admin OPTION...
    local more=() addresses=() each
    if [ -n "$web_allow" ] && [ -z "$dry_run" ] && { [ -z "$new_admin" ] || [ "$admin_ip" = dhcp ]; }; then
        for each in $(look_inside "$admin" hostname -I); do
            [[ $each == *:* ]] || addresses+=("$each")
        done
        [ ${#addresses[@]} -eq 0 ] || warn_if_outside "${addresses[@]}"
    fi
    [ -z "$ssh_key" ] || import_file "$admin" "$ssh_key" tunnel.pub
    [ -z "$web_allow" ] || more+=(--web-allow "$web_allow")
    upgrade "$admin" "Admin" "${more[@]}" "$@"
}
if [ -n "$new_admin" ] || [ -n "$splitting" ]; then
    if [ -n "$new_admin" ]; then
        create_container "$admin" "$admin_name" $ADMIN_DISK $ADMIN_MEMORY $ADMIN_CORES \
            "$admin_ip" "$admin_gateway"
    fi
    wait_for_network "$admin" || exit 2 # its address is needed
    prepare_admin --role "$admin_role" || fail "${problems[0]}"
    upgrade_admin=''
fi
admin_address=$(address_of "$admin")

# --- 3. the split

if [ -n "$splitting" ]; then
    echo
    echo "=== Split: page and mails move from container $old to $admin"
    [ -n "$dry_run" ] || undo=1
    inside "$old" bash "$REPO/split.sh" give "$admin_address"
    inside "$admin" install -d -m 0700 /root/opv-move
    transfer "$old" /root/opv-move/move.tar "$admin" /root/opv-move/move.tar
    inside "$admin" bash "$REPO/split.sh" take "$(address_of "$old")"
    if ! inside "$old" bash "$REPO/split.sh" "done"; then
        # Once it is a worker, the rest can only go forward; running this again does that.
        [ "$(look_inside "$old" cat /etc/onpremvault/role)" != worker ] || undo=''
        fail "the split could not be finished"
    fi
    undo=''
    inside "$admin" bash "$REPO/split.sh" "done"
fi

# --- 4. workers, then the admin

good=()
for id in "${targets[@]}"; do
    if [ "$id" = "$old" ]; then
        good+=("$id")
        continue
    fi
    [ "$id" != "$fresh" ] || continue
    more=(--admin-address "$admin_address")
    [ -z "$backup_time" ] || [ -n "$fresh" ] || more+=(--backup-time "$backup_time")
    import_certificate "$id"
    if upgrade "$id" "Worker" "${more[@]}"; then good+=("$id"); fi
done
if [ -z "$new_admin" ] && [ -z "$splitting" ] && [ -n "$upgrade_admin$web_change$ssh_key" ]; then
    prepare_admin --role "$admin_role" || true
fi

# --- 5. a new worker

if [ -n "$fresh" ]; then
    if [ -n "$prepare_folder" ]; then
        [ -d "$data" ] || run mkdir "$data"
        # The folder is empty, so this never changes the owner of anybody's files.
        run chown "$HOST_OWNER:$HOST_OWNER" "$data"
        run chmod 0750 "$data"
    fi
    if [ -n "$new" ]; then
        create_container "$fresh" "$name" "$disk" "$memory" "$cores" "$ip" "$gateway" "$data"
    fi
    import_certificate "$fresh"
    more=(--role worker --admin-address "$admin_address" --backup-time "$backup_time")
    if [ -z "$configured" ]; then
        more+=(--tenant-id "$tenant" --client-id "$client" --mailboxes "$mailboxes" --sites "$sites")
        [ "$exports" != yes ] || more+=(--exports yes)
    fi
    [ -z "$archive" ] || more+=(--archive "$archive")
    upgrade "$fresh" "Worker" "${more[@]}" || fail "${problems[*]}"
    good+=("$fresh")
fi

# --- 6. do they know each other? Also after an address has changed

if [ -n "$upgrade_admin" ] && [ ${#targets[@]} -eq 0 ]; then good=("${workers[@]}"); fi
for id in "${good[@]}"; do
    connect "$id" || problems+=("Admin $admin cannot use worker $id. Is there a firewall between them?")
done
# After a split that stopped at the very end
if [ -z "$dry_run" ] && [ "$(look_inside "$admin" cat /etc/onpremvault/role)" = admin-new ]; then
    inside "$admin" bash "$REPO/split.sh" "done"
fi

# --- summary; no secrets here

if [ -n "$dry_run" ]; then
    done_all=1
    echo
    echo "Dry run: nothing was changed."
    exit 0
fi
# shellcheck disable=SC2016  # for the shell in the container
port=$(look_inside "$admin" sh -c '. /etc/onpremvault/opv.env; echo "${OPV_WEB_PORT:-8443}"')
page_print=$(look_inside "$admin" openssl x509 -in /var/lib/onpremvault/secrets/web-cert.pem \
    -noout -fingerprint -sha256 | sed 's/.*=//')
cat <<SUMMARY

================================================================
Status page: https://$admin_address:$port/
  Allowed networks    $(web_setting "$admin")
  Its certificate     signed by itself, so the browser warns the first time. Compare (SHA-256):
                      $page_print

Admin      container $admin ($(look_inside "$admin" hostname)), $admin_address, MAC $(mac_of "$admin")
           $(look_inside "$admin" /usr/local/bin/opv --version)
           Passwords, history and mail settings. Set up a scheduled Proxmox backup of this
           container: it contains everything the admin needs. Store it safely.
SUMMARY
for id in "${good[@]}"; do
    cat <<SUMMARY
Worker     container $id ($(look_inside "$id" hostname)), $(address_of "$id"), MAC $(mac_of "$id")
           $(look_inside "$id" /usr/local/bin/opv --version)
           Archive: ${folder_of[$id]:-$data} on this host. NOT part of Proxmox backups
           Backup every night at $(time_of "$id") $(look_inside "$id" date +%Z)
SUMMARY
done
echo
echo "The addresses must stay the same: reserve them for these MAC addresses on your router, or run"
echo "this script again after a change."
if [ -n "$backup" ]; then
    echo
    echo "Proxmox backup of container $old from before the split: $backup"
    echo "It is protected. Delete it when you are sure that you do not want to go back."
fi
if [ -n "$splitting" ]; then
    echo
    echo "The page has moved to a new address, with a new certificate. Log in with the same password."
fi
opv="pct exec $admin -- /usr/local/bin/opv"
if [ -n "$fresh" ] || [ -n "$cert" ]; then
    id=${fresh:-${good[0]:-$ctid}}
    page="https://$admin_address:$port"
    in_entra=$(look_inside "$id" openssl x509 -in /var/lib/onpremvault/secrets/cert.pem \
        -noout -fingerprint -sha1 | sed 's/.*=//; s/://g')
    archive=$(look_inside "$id" sed -n 's/^OPV_ARCHIVE_ID="\{0,1\}\([0-9a-f-]*\)"\{0,1\}$/\1/p' "$settings")
    # The link gives a script without any secret. Still, it works only once and for one hour.
    link=$(look_inside "$admin" /usr/local/bin/opv script-link "$archive" || true)
    if [ -n "$link" ]; then
        link=$page$link
    else
        link='(there is no link now; use "Download script" on the page: Settings > Microsoft 365)'
    fi
    cat <<SUMMARY

Next steps
1. Set the password for the page, if there is none:  $opv web-password
2. On a Windows computer in an allowed network, open this link. It works once, for one hour:
   $link
   The script there creates the app in Microsoft Entra, or adds the certificate to the app that you
   name. It keeps the other certificates of the app.
3. Open the status page:  $page/
   Enter the client ID that the script shows:  Settings > Microsoft 365
4. Once, for mails about problems:  Settings > Mail > Save > "Send test mail"
5. Press "Run now" for the first backup, or wait for the night

Without the script: upload this certificate to the app yourself (Certificates & secrets >
Certificates > Upload). ADD it; keep the ones that are there. Thumbprint in Entra: $in_entra

$(look_inside "$id" cat /var/lib/onpremvault/secrets/cert.pem)
SUMMARY
fi
if look_inside "$admin" test -s /etc/ssh/opv_tunnel_keys; then
    echo
    echo "SSH tunnel: ssh -N -L 8443:127.0.0.1:8443 tunnel@$admin_address"
    echo "            and then https://localhost:8443/"
fi
echo "================================================================"
done_all=1
if [ ${#problems[@]} -gt 0 ]; then
    printf 'WARNING: %s\n' "${problems[@]}" >&2
    exit 1
fi
