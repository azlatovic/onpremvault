#!/bin/bash
# Installs opv for scheduled runs, separate from the working folder, and the systemd user units.
#
#   deploy/systemd-user/install.sh [ref]     ref: branch, tag or commit; default: main
#
# Run it again to update. It needs no root, does not fetch from GitHub, does not enable anything,
# and never touches the archive. If the status page is running, it is restarted with its worker. It refuses while an installed backup is running.
set -euo pipefail

ref=${1:-main}
repo=$(cd "$(dirname "$0")/../.." && git rev-parse --path-format=absolute --git-common-dir)
repo=${repo%/.git}
app=${OPV_APP_DIR:-$HOME/.local/share/onpremvault/app}
units=${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user
settings=$HOME/.config/onpremvault/schedule.env

commit=$(git -C "$repo" rev-parse --verify --quiet "$ref^{commit}") || {
    echo "ERROR: there is no branch, tag or commit '$ref' in $repo" >&2
    exit 2
}
if ! git -C "$repo" cat-file -e "$commit:deploy/systemd-user/install.sh" 2>/dev/null; then
    echo "ERROR: '$ref' is older than the status page and the schedule" >&2
    exit 2
fi
if ! git -C "$repo" cat-file -e "$commit:requirements.lock" 2>/dev/null; then
    echo "ERROR: '$ref' has no requirements.lock; use the install.sh of that version" >&2
    exit 2
fi
if pgrep -u "$(id -u)" -f "^$app/\.venv/bin/python[0-9.]* .*backup" >/dev/null; then
    echo "ERROR: a backup is running from $app; try again when it has ended" >&2
    exit 2
fi

if [ -e "$app/.git" ]; then
    if [ -n "$(git -C "$app" status --porcelain)" ]; then
        echo "ERROR: $app has local changes; it is only meant for installing" >&2
        exit 2
    fi
    git -C "$app" checkout --quiet --detach "$commit"
else
    mkdir -p "$(dirname "$app")"
    git -C "$repo" worktree add --quiet --detach "$app" "$commit"
fi
[ -x "$app/.venv/bin/python" ] || python3 -m venv "$app/.venv"
# Not editable: the installed code changes only here.
"$app/.venv/bin/python" -m pip install --quiet --disable-pip-version-check \
    --require-hashes --only-binary :all: -r "$app/requirements.lock"
"$app/.venv/bin/python" -m pip install --quiet --disable-pip-version-check \
    --force-reinstall --no-index --no-deps --no-build-isolation "$app"

mkdir -p "$units" "$(dirname "$settings")"
for unit in "$app"/deploy/systemd-user/opv-*.{service,timer}; do
    sed -e "s|@REPO@|$repo|g" -e "s|@APP@|$app|g" "$unit" >"$units/$(basename "$unit")"
done
if [ ! -e "$settings" ]; then
    cat >"$settings" <<'SETTINGS'
# Settings for scheduled backups and the status page. They win over those in .env.
# For example, to leave SharePoint out:
#OPV_FEATURES=mail,calendar,contacts,users
SETTINGS
    echo "Created $settings"
fi
opv() { # with the same settings as the units
    (
        set -a
        # shellcheck source=/dev/null
        . "$repo/.env"
        # shellcheck source=/dev/null
        . "$settings"
        set +a
        exec "$app/.venv/bin/opv" "$@"
    )
}
if systemctl --user daemon-reload 2>/dev/null; then
    if systemctl --user --quiet is-active opv-web.service; then
        systemctl --user restart opv-worker.service opv-web.service
        sleep 2
        if ! opv workers >/dev/null 2>&1; then
            opv worker-token 2>/dev/null | opv pair
        fi
    fi
else
    echo "WARNING: systemd for this user cannot be reached; run: systemctl --user daemon-reload" >&2
fi

echo "Installed: $("$app/.venv/bin/opv" --version)"
echo "From:      $ref, $(git -C "$repo" log -1 --format='%h %cs %s' "$commit")"
echo "Into:      $app"
echo "Units:     $units/opv-{backup,check,notify}.{service,timer}, opv-{worker,web}.service"
