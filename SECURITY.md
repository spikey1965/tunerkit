# Security

## Reporting a problem

If you find a security problem, please report it privately: open the **Security** tab of this repository and press **Report a vulnerability**. Please don't open a public issue for it. I'll reply as soon as I can and say when a fix is out in the changelog.

For anything that isn't a security problem, a normal issue is fine.

## What gets checked

Every build on GitHub runs the tests, **CodeQL**, **Bandit** (Python security checks), **Gitleaks** (leaked keys in any commit) and **Trivy** on the finished image. Each build's page on the **Actions** tab shows a short summary.

No scanner can prove an app is safe, so please still report anything that looks wrong.

## How Tunerkit is built to limit damage

- It runs on your own server. There's no Tunerkit account or cloud service.
- It doesn't use the Docker socket.
- The page has its own login with a lock-out after repeated wrong passwords. Set it as soon as it starts. Don't open the port to the internet: use a VPN, or a reverse proxy with a login in front.
- The tuner, playlist and guide addresses for each server carry a long random token, because media servers can't log in. Keep them private, and press **Make new addresses** if one leaks.
- Source passwords are kept in `/config`, which only the container's user can read, and are never shown in the page or the logs.
- The container starts as root only to give `/config` to your PUID:PGID, then runs as that user. The example compose file runs it read-only.

## Supported versions

Only the latest release gets fixes. Tunerkit is in beta.
