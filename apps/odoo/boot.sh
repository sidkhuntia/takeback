#!/bin/bash
# What the machine runs: Postgres, Odoo on its own loopback, and the driver. Nothing here listens to the network.
mountpoint -q /dev/shm || { mkdir -p /dev/shm; mount -t tmpfs tmpfs /dev/shm; }
chmod 1777 /dev/shm /tmp
install -d -o postgres -g postgres /var/run/postgresql
grep -q localhost /etc/hosts || echo "127.0.0.1 localhost" >>/etc/hosts
echo "$TAKEBACK_GATEWAY takeback-gateway" >>/etc/hosts
pg_ctlcluster 16 main start
# Scheduled jobs are off, so that nothing but the agent changes anything.
su odoo -s /bin/bash -c "exec odoo -d shop --db-filter=^shop$ --http-interface=127.0.0.1 --http-port=8069 --max-cron-threads=0 --log-level=warn" &>/tmp/odoo.log &
exec python3 -u /takeback/driver.py
