#!/bin/sh
# AgentCore runs one container. This starts the workspace server as uid 10002, without
# credentials, and the agent as uid 10001: the same split as the two containers of the
# Helm chart. Both share the group 10000 for the checkouts and the socket.
set -eu
work=${REMEDY_WORK_DIR:-/work}
state=${REMEDY_STATE_DIR:-/var/lib/remedy}
socket_dir=${REMEDY_SOCKET_DIR:-/run/remedy}
sandbox_home=${REMEDY_SANDBOX_HOME:-/home/sandbox}
remedy=${REMEDY_BIN:-remedy}

mkdir -p "$work" "$state" "$socket_dir" "$sandbox_home"
chown 10001:10000 "$work" && chmod 2770 "$work"
chown 10002:10000 "$socket_dir" && chmod 2750 "$socket_dir"
chown 10001:10001 "$state" && chmod 700 "$state"
chown 10002:10002 "$sandbox_home" && chmod 700 "$sandbox_home"
umask 0002

# `env -i`: the server must not even inherit the credentials. The process limit keeps a
# fork bomb in a test away from the agent.
env -i PATH="$PATH" HOME="$sandbox_home" JAVA_HOME="${JAVA_HOME:-}" \
  RUSTUP_HOME="${RUSTUP_HOME:-}" \
  RUSTUP_TOOLCHAIN="${RUSTUP_TOOLCHAIN:-}" \
  GOTOOLCHAIN="${GOTOOLCHAIN:-}" \
  prlimit --nproc=4096 \
  setpriv --reuid 10002 --regid 10000 --clear-groups --no-new-privs \
  "$remedy" workspace --socket "$socket_dir/workspace.sock" --root "$work" \
  --home "$sandbox_home" &
server=$!
while [ ! -S "$socket_dir/workspace.sock" ]; do
  kill -0 "$server" || exit 1
  sleep 0.1
done
exec setpriv --reuid 10001 --regid 10000 --clear-groups --no-new-privs "$remedy" "$@"
