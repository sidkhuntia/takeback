# One company's office in one machine: Odoo 18 with its demo data, its Postgres, and the browser an agent works in.
# Odoo itself is not changed. Only its settings are: the mail server, two pop-ups, and how much Postgres logs.
FROM mcr.microsoft.com/playwright/python:v1.66.1-noble
ARG ODOO=18.0.20261231
RUN apt-get update -q \
 && apt-get install -yq --no-install-recommends postgresql postgresql-client iproute2 curl \
 && curl -sSfo /tmp/odoo.deb https://nightly.odoo.com/18.0/nightly/deb/odoo_${ODOO}_all.deb \
 && apt-get install -yq --no-install-recommends /tmp/odoo.deb \
 && rm -rf /tmp/odoo.deb /var/lib/apt/lists/*
RUN pip install --break-system-packages -q playwright==1.66.1
COPY prepare.sh settings.sql /takeback/
RUN bash /takeback/prepare.sh
COPY boot.sh driver.py /takeback/
CMD ["bash", "/takeback/boot.sh"]
