#!/bin/zsh
# Prompts for the Polymarket US API Key ID and Secret Key (secret hidden) and
# saves them on the Oracle hedger server in ~/.config/jontay/pmus.env (mode 600).
# Nothing is written on this Mac and nothing is echoed back.
read -r "KID?Key ID: "
read -rs "SEC?Secret Key (hidden, paste then press Enter): "
echo
if [[ -z "$KID" || -z "$SEC" ]]; then echo "Both values are needed; nothing saved."; exit 1; fi
printf 'POLYMARKET_KEY_ID=%s\nPOLYMARKET_SECRET_KEY=%s\n' "$KID" "$SEC" |
  ssh -i ~/.ssh/oracle_hedger ubuntu@129.158.215.65 \
    'umask 077; mkdir -p ~/.config/jontay && cat > ~/.config/jontay/pmus.env && echo saved'
unset KID SEC
