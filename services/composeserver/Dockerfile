# ComposeServer as a container.
#
#   cd services/composeserver && docker compose up -d --build
#
# The build context is the REPOSITORY ROOT (see docker-compose.yml: `context: ../..`), so the image holds only the
# trees the plug-ins import, each named below:
#   python/composeio  the package (host, loader, plug-ins)
#   python/composebus the ComposeBus kernel that composeio uses
#   services/<name>   bus_storage, time_service and the other service folders; a plug-in finds them under /app/services
# It does NOT hold services/composeserver/ (your .env, tenant.json and store/ live there), and
# Dockerfile.dockerignore (beside this file) keeps them out of the build context as a second guard. If you add a
# service folder that a plug-in needs, add a COPY line for it.
FROM python:3.13-slim

# Not root. The store (the folder you mount at /var/lib/composeio) must belong to this uid and gid.
# To use another one, set `user:` in docker-compose.yml to match the owner of your store.
RUN groupadd -g 1000 composeio && useradd -u 1000 -g 1000 -m -s /usr/sbin/nologin composeio

WORKDIR /app

# The few libraries a ComposeServer needs, not the render stack (that keeps the image small).
COPY services/composeserver/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt

COPY python/composeio /app/python/composeio
COPY python/composebus /app/python/composebus
COPY services/bus_storage /app/services/bus_storage
COPY services/can_mqtt_bridge /app/services/can_mqtt_bridge
COPY services/coordination_relay /app/services/coordination_relay
COPY services/fingerprint_service /app/services/fingerprint_service
COPY services/fingerprint_template_store /app/services/fingerprint_template_store
COPY services/print_services /app/services/print_services
COPY services/service_hub /app/services/service_hub
COPY services/storage_monitor /app/services/storage_monitor
COPY services/time_service /app/services/time_service
COPY services/uart_mqtt_bridge /app/services/uart_mqtt_bridge
COPY services/wake_word /app/services/wake_word

ENV PYTHONPATH=/app/python:/app/services \
    PYTHONUNBUFFERED=1

USER 1000:1000

# `docker stop` sends SIGTERM; the host stops its plug-ins cleanly.
ENTRYPOINT ["python", "-m", "composeio.composeserver_host"]
# The tenant manifest is mounted at this path by docker-compose.yml.
CMD ["/etc/composeio/tenant.json"]
