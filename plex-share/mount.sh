#!/bin/bash
# Mounts Tunerkit's Plex share (the rclone container in this folder, NFS on 127.0.0.1:12049) for Plex.
# Run with sudo. To mount it at every start, run it from your system's start-up scripts
# (TrueNAS: System -> Advanced Settings -> Init/Shutdown Scripts, "Post Init"; others: a systemd unit or @reboot cron).
# Undo:  sudo umount "$MOUNT_DIR"   and restart Plex.

MOUNT_DIR=/srv/tunerkit-vod     # CHANGE: an empty folder inside one of the folders your Plex container can see.
                                #   Best: one only Plex sees. Apps that scan whole folders (virus scanners,
                                #   transcoders, backups) would otherwise read every film from your provider.
PLEX_CONTAINER=plex             # CHANGE: your Plex container's name, or leave empty to restart Plex yourself
PORT=12049

log() { logger -t tunerkit-share "$*" 2>/dev/null; echo "$*"; }

if mountpoint -q "$MOUNT_DIR"; then log "already mounted at $MOUNT_DIR"; exit 0; fi
mkdir -p "$MOUNT_DIR"
for i in $(seq 1 120); do                     # at start-up, wait up to 10 minutes for the rclone container
  ss -ltn | grep -q "127.0.0.1:$PORT " && break
  sleep 5
done
# read-only; "soft" so Plex gets an error instead of hanging if rclone or Tunerkit is down
if ! mount -t nfs -o vers=3,proto=tcp,port=$PORT,mountport=$PORT,nolock,ro,soft,timeo=150,retrans=3 127.0.0.1:/ "$MOUNT_DIR"; then
  log "mount failed: is the tunerkit-share container running, and is the NFS client installed (nfs-common)?"; exit 1
fi
log "mounted at $MOUNT_DIR"
# a container only sees mounts that existed when it started
if [ -n "$PLEX_CONTAINER" ] && docker ps --format '{{.Names}}' | grep -qx "$PLEX_CONTAINER"; then
  docker restart "$PLEX_CONTAINER" >/dev/null && log "restarted $PLEX_CONTAINER so it sees the share"
fi
