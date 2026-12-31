#!/bin/bash
# Runs once, while the image is built: installs the apps with their demo data and makes every row change readable.
set -euo pipefail
conf=/etc/postgresql/16/main
sed -i "s/^#\?wal_level.*/wal_level = logical/; s/^#\?max_wal_size.*/max_wal_size = 256MB/" $conf/postgresql.conf
sed -i "s/^local\(.*\)peer$/local\1trust/" $conf/pg_hba.conf
pg_ctlcluster 16 main start
psql -U postgres -qc "create role odoo superuser login" 2>/dev/null || psql -U postgres -qc "alter role odoo superuser"
su odoo -s /bin/bash -c "odoo -d shop -i sale_management,stock,account --stop-after-init --log-level=error"
psql -U odoo -d shop -v ON_ERROR_STOP=1 -qf /takeback/settings.sql
pg_ctlcluster 16 main stop
