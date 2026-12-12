# Plex share

Plex can only play files it can see in a folder. It can't use web addresses or `.strm` files. The Plex share makes the films and series you pick in Tunerkit look like ordinary folders of video files, with nothing downloaded. When Plex reads a file, the data comes from your source through Tunerkit at that moment.

It takes three parts:

- **Tunerkit** lists the titles you added with **Add to library** at a private address (Settings → Films and series → Plex share).
- **rclone** (the container in this folder) turns that list into an NFS share, reachable from this machine only.
- **mount.sh** mounts the share in a folder your Plex container can see.

## Setting it up

1. In Tunerkit, open **Settings**, tick **Plex share** under Films and series, and press **Save changes**. Copy the **Address for rclone** that appears.
2. In this folder, create a file called `.env` with that address, and keep it private (anyone with the address can stream from it):

   ```sh
   echo 'SHARE_URL=http://192.168.1.10:8795/vfs/xxxxxxxx/' > .env && chmod 600 .env
   ```

3. In `compose.yaml`, set `user`, `--uid` and `--gid` to the user Plex runs as. Then start it:

   ```sh
   docker compose up -d
   ```

4. In `mount.sh`, set `MOUNT_DIR` to an empty folder inside a folder your Plex container can see, and `PLEX_CONTAINER` to your Plex container's name. Then run it:

   ```sh
   sudo bash mount.sh
   ```

   It mounts the share and restarts Plex, because a container only sees mounts that existed when it started. The machine needs the NFS client (`nfs-common` on Debian and Ubuntu; TrueNAS has it).

5. Run `mount.sh` at every start-up too: on TrueNAS, System → Advanced Settings → Init/Shutdown Scripts → Add, Type "Script", When "Post Init". Elsewhere, use a systemd unit or an `@reboot` cron line.

6. In Plex, add a **Movies** library for `<folder>/Films` and a **TV Shows** library for `<folder>/Series`, where `<folder>` is the mount folder as Plex sees it. **Before the first scan**, open the library's **Advanced** tab and switch off video preview thumbnails, chapter thumbnails, intro, credits and ad detection, and loudness analysis. Each of those reads every film from start to end.

7. Optional: on Tunerkit's Settings page, fill in **Plex address** and **Plex token**, and set **The share's folder in Plex** to the mount folder as Plex sees it. Tunerkit then asks Plex to rescan about a minute after you add or remove titles. Otherwise, use **Scan Library Files** in Plex.

## Things to know

- **Pick the mount folder carefully.** Anything that scans that folder will read your films from the source: virus scanners, transcoders like Tdarr, backup tools. A folder only Plex can see is best.
- **One connection, so one viewer.** The share uses at most one of your source's connections at a time, so live TV and recordings keep the rest. It's meant for one person watching from it at a time: a second film started alongside takes the connection whenever the first pauses to buffer, so both may stutter.
- **A title shows up once Tunerkit knows its size.** It checks each file in the background, about a second each, one at a time.
- **rclone keeps a cache** of the pieces of films it read recently (up to 30 GB, for 2 hours) in a Docker volume, so Plex's repeat reads don't go back to your source. Keep that volume out of your backups.
- **If your source stops working,** Plex still lists the titles but they won't play.

## Removing it

```sh
sudo umount /srv/tunerkit-vod     # your MOUNT_DIR
docker compose down -v            # stops rclone and deletes its cache
```

Then restart Plex, remove the start-up script, and untick **Plex share** in Tunerkit.
