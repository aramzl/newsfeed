#!/bin/sh
# Render launchd/news-digest.plist.template with this machine's paths and the
# values in .env, write it to ~/Library/LaunchAgents/<label>.plist and (re)load
# it. Nothing personal is stored in the repository: the label and schedule come
# from .env, the paths from where the project and your home directory are.
#
#   scripts/install-launchd.sh            render and load
#   scripts/install-launchd.sh --print    print the rendered plist only
set -eu

PROJECT_DIR=$(cd "$(dirname "$0")/.." && pwd)
ENV_FILE="$PROJECT_DIR/.env"

# Read only the keys we need from .env, without executing it.
env_value() {
    [ -f "$ENV_FILE" ] || return 0
    sed -n "s/^[[:space:]]*\(export[[:space:]]*\)\{0,1\}$1[[:space:]]*=[[:space:]]*//p" "$ENV_FILE" \
        | tail -n 1 | sed -e 's/[[:space:]]#.*$//' -e 's/^"\(.*\)"$/\1/' -e "s/^'\(.*\)'$/\1/"
}

LABEL=$(env_value LAUNCHD_LABEL); LABEL=${LABEL:-local.news-digest}
HOUR=$(env_value LAUNCHD_HOUR); HOUR=${HOUR:-5}
MINUTE=$(env_value LAUNCHD_MINUTE); MINUTE=${MINUTE:-35}

case "$LABEL" in *[!A-Za-z0-9.-]*) echo "LAUNCHD_LABEL may only hold letters, digits, dots and dashes" >&2; exit 2;; esac
case "$HOUR$MINUTE" in *[!0-9]*) echo "LAUNCHD_HOUR and LAUNCHD_MINUTE must be numbers" >&2; exit 2;; esac

rendered=$(sed -e "s#{{LABEL}}#$LABEL#g" -e "s#{{PROJECT_DIR}}#$PROJECT_DIR#g" \
               -e "s#{{HOME}}#$HOME#g" -e "s#{{HOUR}}#$HOUR#g" -e "s#{{MINUTE}}#$MINUTE#g" \
               "$PROJECT_DIR/launchd/news-digest.plist.template")

if [ "${1:-}" = "--print" ]; then
    printf '%s\n' "$rendered"
    exit 0
fi

target="$HOME/Library/LaunchAgents/$LABEL.plist"
mkdir -p "$HOME/Library/Logs/news-digest" "$HOME/Library/LaunchAgents"
printf '%s\n' "$rendered" > "$target"
plutil -lint "$target" >/dev/null
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$target"
echo "Loaded $LABEL from $target (runs daily at $HOUR:$(printf '%02d' "$MINUTE"))"
