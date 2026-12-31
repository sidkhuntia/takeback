# One company's office in one machine: Odoo 18 with its demo data, its Postgres, and the browser an agent works in.
# boot.sh and driver.py are not in here: the engine puts its own in when it boots the machine, so they always match it.
# Odoo itself is not changed. Only its settings are: the mail server, two pop-ups, and how much Postgres logs.
FROM mcr.microsoft.com/playwright/python:v1.66.1-noble
ARG ODOO=18.0.20261231
RUN apt-get update -q \
 && apt-get install -yq --no-install-recommends postgresql postgresql-client curl \
 && curl -sSfo /tmp/odoo.deb https://nightly.odoo.com/18.0/nightly/deb/odoo_${ODOO}_all.deb \
 && apt-get install -yq --no-install-recommends /tmp/odoo.deb \
 && rm -rf /tmp/odoo.deb /var/lib/apt/lists/*
RUN pip install --break-system-packages -q playwright==1.66.1
COPY prepare.sh settings.sql /takeback/
RUN bash /takeback/prepare.sh
