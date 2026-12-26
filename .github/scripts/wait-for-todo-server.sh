#!/bin/sh
# waits until a todo-server container has its features: wait-for-todo-server.sh <container name> <port on this machine>
echo "Waiting for $1 on port $2..."
for i in $(seq 1 30); do
  if curl -sf "http://localhost:$2/health/readiness" > /dev/null 2>&1; then
    echo "$1 is ready"
    exit 0
  fi
  echo "  attempt $i/30 - not ready yet, retrying in 2s"
  sleep 2
done
echo "$1 did not become ready in time"
docker logs "$1"
exit 1
