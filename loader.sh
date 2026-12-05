#!/data/data/com.termux/files/usr/bin/bash
# এই ফাইলটা আপনার সার্ভার /loader.sh থেকে দেয়, __API_URL__ অটো বসে যায়।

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

blink() {
  while :; do
    frame '\e[1;36m'; sleep 0.6
    frame '\e[38;5;238m'; sleep 0.4
  done
}

BLINK_PID=""
stop_blink() {
  if [ -n "$BLINK_PID" ]; then
    kill "$BLINK_PID" 2>/dev/null
    wait "$BLINK_PID" 2>/dev/null
    BLINK_PID=""
    frame '\e[1;36m'
  fi
}
trap 'stop_blink; printf "\e[0m\n"' EXIT INT TERM

clear
blink &
BLINK_PID=$!

printf '\e[8;1H\e[1mEnter your password:\e[0m '
read -rs KEY </dev/tty

stop_blink
printf '\e[10;1H\n'

RESP=$(curl -s --max-time 20 -X POST "$API" \
  -H "Content-Type: application/json" \
  -d "$(jq -n --arg k "$KEY" --arg d "$DEVICE_ID" '{key:$k,device_id:$d}')")

if [ "$(echo "$RESP" | jq -r '.ok' 2>/dev/null)" = "true" ]; then
  echo "✅ সফল! মেয়াদ শেষ: $(echo "$RESP" | jq -r '.expires_at')"
  CMD=$(echo "$RESP" | jq -r '.command')
  bash -c "$CMD" </dev/tty
else
  echo "❌ $(echo "$RESP" | jq -r '.error // "সার্ভারের সাথে কানেক্ট হয়নি"' 2>/dev/null || echo "সার্ভারের সাথে কানেক্ট হয়নি")"
  exit 1
fi
