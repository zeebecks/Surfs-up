# Deploying SurfsUP

The live site is [surfsuplakemichigan.com](https://surfsuplakemichigan.com). It runs on an AWS EC2 instance (Ubuntu) as a systemd service, with nginx in front handling HTTPS.

This repository is public. Keep the login command, key files, key locations, passwords, and `.env` values out of it.

| | |
| --- | --- |
| App folder | `~/surfs-up-app/Surfs-up` |
| Service | `surfapp.service` |
| App port | 8000 |
| Branch | `main` |

## Release

1. Merge the work into `main` and push it to GitHub.
2. Log in to the server with SSH.
3. Get the new code. Note the commit `git log` prints; it is the way back.

   ```sh
   cd ~/surfs-up-app/Surfs-up
   git status
   git log -1 --oneline
   git switch main
   git pull
   ```

   If `git status` lists changed files, sort those out before pulling.

4. If `requirements.txt` changed, install the new packages in the app's virtual environment. `systemctl cat surfapp` shows which Python the service uses.
5. Restart the app. The site is down for a few seconds.

   ```sh
   sudo systemctl restart surfapp
   systemctl status surfapp --no-pager
   ```

6. Open the site and look for the change. Forecasts can take a minute to fill in after a restart.

## If something goes wrong

Read the recent logs:

```sh
journalctl -u surfapp -n 50 --no-pager
```

Go back to the commit noted in step 3:

```sh
git switch --detach <commit>
sudo systemctl restart surfapp
```
