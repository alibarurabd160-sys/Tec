#!/data/data/com.termux/files/usr/bin/bash
# Served by your server at /loader.sh, __API_URL__ is filled in automatically.

API="__API_URL__"

command -v curl >/dev/null 2>&1 || pkg install -y curl
command -v jq >/dev/null 2>&1 || pkg install -y jq

ID_FILE="$HOME/.tool_device_id"
[ -f "$ID_FILE" ] || cat /proc/sys/kernel/random/uuid > "$ID_FILE"
DEVICE_ID=$(cat "$ID_FILE")

ART=(
  "███   ███   ████  ██   ██  █     ███"
  "█  █ █       ██  █  █ █  █ █    █"
  "███   ██     ██  █  █ █  █ █     ██"
  "█       █    ██  █  █ █  █ █       █"
  "█    ███     ██   ██   ██  ████ ███"
)

frame() {
  local color="$1" out='\e7' r=1 l
  for l in "${ART[@]}"; do
    out+="\e[${r};2H${color}${l}\e[0m"
    r=$((r+1))
  done
  printf '%b' "${out}\e8"
}

trap 'stty echo 2>/dev/null; printf "\e[0m\e[?25h\n"' EXIT INT TERM

# Password input: blink and typing share one loop (no background process), so no characters are lost.
# Typed characters show as *, Backspace works, paste works.
read_key() {
  KEY=""
  local ch rc on=1
  printf '\e[8;1H\e[2K\e[1mEnter your password:\e[0m '
  while :; do
    IFS= read -rsn1 -t 0.5 ch </dev/tty
    rc=$?
    if [ $rc -eq 0 ]; then
      case "$ch" in
        "") break ;;                                   # Enter
        $'\x7f'|$'\b') if [ -n "$KEY" ]; then KEY="${KEY%?}"; printf '\b \b'; fi ;;
        $'\e') read -rsn2 -t 0.02 _ </dev/tty 2>/dev/null ;;   # ignore arrow keys etc.
        *) KEY+="$ch"; printf '*' ;;
      esac
    elif [ "$rc" -gt 128 ]; then                       # nothing typed for 0.5s -> blink
      if [ "$on" = 1 ]; then frame '\e[38;5;238m'; on=0; else frame '\e[1;36m'; on=1; fi
    else
      break
    fi
  done
  frame '\e[1;36m'
}

clear
frame '\e[1;36m'
read_key
printf '\e[10;1H\n'
KEY="$(printf '%s' "$KEY" | tr -d '[:space:]')"

RESP=$(curl -s --max-time 20 -X POST "$API" \
  -H "Content-Type: application/json" \
  -d "$(jq -n --arg k "$KEY" --arg d "$DEVICE_ID" '{key:$k,device_id:$d}')")

if [ "$(echo "$RESP" | jq -r '.ok' 2>/dev/null)" = "true" ]; then
  echo "✅ Success! Expires: $(echo "$RESP" | jq -r '.expires_at')"
  CMD=$(echo "$RESP" | jq -r '.command')
  bash -c "$CMD" </dev/tty
else
  echo "❌ $(echo "$RESP" | jq -r '.error // "Could not connect to server"' 2>/dev/null || echo "Could not connect to server")"
  exit 1
fi
