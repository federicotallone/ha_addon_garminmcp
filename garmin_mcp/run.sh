#!/usr/bin/with-contenv bashio
# with-contenv exposes SUPERVISOR_TOKEN and the other Supervisor variables.
# Options live in /data/options.json; server.py reads them directly.
bashio::log.info "Avvio Garmin MCP"
rm -f /tmp/public_base_url

if bashio::config.true 'tailscale_enabled'; then
    TS_STATE=/data/tailscale
    TS_SOCK=/var/run/tailscale/tailscaled.sock
    TS_HOST="$(bashio::config 'tailscale_hostname')"
    mkdir -p "${TS_STATE}" /var/run/tailscale

    # Userspace networking: no TUN device or extra privileges needed. Serve/Funnel
    # proxy straight to 127.0.0.1:8099 inside this container.
    tailscaled --tun=userspace-networking --state="${TS_STATE}/tailscaled.state" \
        --statedir="${TS_STATE}" --socket="${TS_SOCK}" >"${TS_STATE}/tailscaled.log" 2>&1 &

    for _ in $(seq 1 30); do
        [ -S "${TS_SOCK}" ] && break
        sleep 1
    done

    TS="tailscale --socket=${TS_SOCK}"
    UP_ARGS=(--hostname="${TS_HOST}" --accept-dns=false)
    if bashio::config.has_value 'tailscale_authkey'; then
        UP_ARGS+=(--auth-key="$(bashio::config 'tailscale_authkey')")
    fi

    if ! ${TS} up "${UP_ARGS[@]}" --timeout=60s; then
        bashio::log.error "Tailscale: accesso non riuscito. Controlla 'tailscale_authkey' (chiave valida, non già usata se monouso)."
        bashio::log.error "Il server MCP parte comunque, raggiungibile solo in rete locale sulla porta 8099."
    else
        if bashio::config.true 'tailscale_funnel'; then
            MODE=funnel
        else
            MODE=serve
        fi
        ${TS} serve reset >/dev/null 2>&1 || true
        if ${TS} "${MODE}" --bg http://127.0.0.1:8099 >/dev/null; then
            DNS="$(${TS} status --json | python3 -c 'import json,sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))')"
            if [ "${MODE}" = funnel ]; then
                bashio::log.info "Tailscale Funnel attivo. Indirizzo per il connettore di claude.ai:"
            else
                bashio::log.info "Tailscale Serve attivo (solo dispositivi della tua tailnet). Indirizzo:"
            fi
            bashio::log.info "  https://${DNS}/<access_token>/mcp"
            # used by the server to build download links for GPX routes
            echo "https://${DNS}" > /tmp/public_base_url
        else
            bashio::log.error "Tailscale: ${MODE} non attivato. Se è il Funnel, abilitalo per questo dispositivo"
            bashio::log.error "nella policy della tailnet (nodeAttrs 'funnel') e attiva i certificati HTTPS. Vedi la Documentazione."
        fi
    fi
fi

exec /opt/venv/bin/python -u /app/server.py
