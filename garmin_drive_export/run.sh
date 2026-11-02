#!/usr/bin/with-contenv bashio
# with-contenv exposes SUPERVISOR_TOKEN and the other Supervisor variables.
# Options live in /data/options.json; export.py reads them directly.
bashio::log.info "Avvio Garmin Drive Export"
exec python3 -u /app/export.py
