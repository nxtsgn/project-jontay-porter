#!/bin/zsh
# Saves a Kalshi API key on the Oracle server: ~/.config/jontay/kalshi.pem and kalshi.env (both mode 600).
# You type the Key ID and give the path of the private-key file Kalshi downloaded (e.g. ~/Downloads/xxx.txt or .pem).
# The key file is copied over SSH and never printed. Delete the downloaded copy afterwards if you like.
# Add --demo to store a key from Kalshi's fake-money demo exchange (demo.kalshi.co) instead.
NAME=kalshi; [[ "$1" == "--demo" ]] && NAME=kalshi-demo
read -r "KID?Kalshi Key ID: "
read -r "KEYFILE?Path to the private key file: "
KEYFILE=${~KEYFILE}
if [[ -z "$KID" || ! -f "$KEYFILE" ]]; then echo "Need the Key ID and an existing key file; nothing saved."; exit 1; fi
if ! grep -q "PRIVATE KEY" "$KEYFILE"; then echo "That file doesn't look like a private key; nothing saved."; exit 1; fi
S="ssh -i $HOME/.ssh/oracle_hedger ubuntu@129.158.215.65"
eval $S "'umask 077; mkdir -p ~/.config/jontay && cat > ~/.config/jontay/$NAME.pem'" < "$KEYFILE" &&
printf 'KALSHI_KEY_ID=%s\nKALSHI_PRIVATE_KEY_PATH=~/.config/jontay/%s.pem\n' "$KID" "$NAME" |
  eval $S "'umask 077; cat > ~/.config/jontay/$NAME.env && echo saved'"
unset KID KEYFILE
