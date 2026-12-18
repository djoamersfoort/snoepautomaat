#!/bin/sh
set -e
# Key from up.sh (mounted), RevBank data seeded once, then sshd in the foreground.
install -d -o bank -g bank -m 700 /home/bank/.ssh
install -o bank -g bank -m 600 /keys/id_ed25519.pub /home/bank/.ssh/authorized_keys
if [ ! -d /home/bank/.revbank ]; then
  install -d -o bank -g bank /home/bank/.revbank
  cp /opt/revbank/data/plugins /opt/revbank/data/market /seed/accounts /seed/products /home/bank/.revbank/
  echo 1 > /home/bank/.revbank/nextid
  : > /home/bank/.revbank/undo
  chown -R bank:bank /home/bank/.revbank
fi
ssh-keygen -A >/dev/null
exec /usr/sbin/sshd -D -e
