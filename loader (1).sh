#!/data/data/com.termux/files/usr/bin/bash
# এই ফাইলটা আপনার সার্ভার /loader.sh থেকে দেয়, __API_URL__ অটো বসে যায়।

API="__API_URL__"

command -v curl >/dev/null 2>&1 || pkg install -y curl
command -v jq >/dev/null 2>&1 || pkg install -y jq

ID_FILE="$HOME/.tool_device_id"
[ -f "$ID_FILE" ] || cat /proc/sys/kernel/random/uuid > "$ID_FILE"
DEVICE_ID=$(cat "$ID_FILE")

printf "License key দিন: "
read -r KEY </dev/tty

RESP=$(curl -s -X POST "$API" \
  -H "Content-Type: application/json" \
  -d "$(jq -n --arg k "$KEY" --arg d "$DEVICE_ID" '{key:$k,device_id:$d}')")

if [ "$(echo "$RESP" | jq -r '.ok' 2>/dev/null)" = "true" ]; then
  echo "✅ সফল! মেয়াদ শেষ: $(echo "$RESP" | jq -r '.expires_at')"
  CMD=$(echo "$RESP" | jq -r '.command')
  bash -c "$CMD" </dev/tty
else
  echo "❌ $(echo "$RESP" | jq -r '.error // "সার্ভার এরর"' 2>/dev/null)"
  exit 1
fi
