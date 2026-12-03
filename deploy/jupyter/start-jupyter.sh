#!/bin/sh
set -eu

if [ -z "${JUPYTER_TOKEN:-}" ]; then
    echo "JUPYTER_TOKEN must be set at container runtime." >&2
    exit 1
fi

if [ -z "${JUPYTER_ROOT_DIR:-}" ]; then
    echo "JUPYTER_ROOT_DIR must not be empty." >&2
    exit 1
fi

# Only root can start each kernel under its own user's UID. Any other
# server runs every kernel as itself, so every user's code can read every
# other user's files: acceptable for a local test stack, nowhere else.
if [ "$(id -u)" -ne 0 ] && [ "${JUPYTER_SHARED_KERNEL_UID:-}" != "1" ]; then
    echo "Run this container as root (UID 0) so that users are isolated;" \
        "set JUPYTER_SHARED_KERNEL_UID=1 only for local tests." >&2
    exit 1
fi

exec /opt/venvs/jupyter/bin/jupyter lab "$@"
