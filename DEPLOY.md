# Put OmniStream on the web (Streamlit Community Cloud)

You need a free account at <https://share.streamlit.io>, signed in with the GitHub
account that owns this repository.

1. Push this code to GitHub.
2. On <https://share.streamlit.io>, click **Create app** and choose this repository.
   Set the branch, and set the main file to `app.py`.
3. Open **Advanced settings**. Choose **Python 3.12** and paste this under **Secrets**,
   with your own password:

   ```toml
   APP_PASSWORD = "choose-a-long-password"
   ```

4. Click **Deploy**. The first build takes several minutes.

The app notices that it runs on Streamlit Cloud and turns on web mode by itself.

## Set a password

Without `APP_PASSWORD`, anyone who finds the address can use your app to download
things in your name. Never put the password in a file in this repository. Secrets
belong only in the Streamlit settings page.

## Optional secrets

```toml
WEB_MAX_FILE_MB = "300"   # Largest file. Streamlit guarantees only about 690 MB of memory.
OMNISTREAM_MODE = "web"   # Only needed on other hosts. "pc" or "web".

[database]                # TiDB Cloud: shares history between your PC and the web app.
host = "gateway01.us-east-1.prod.aws.tidbcloud.com"
port = 4000
user = "your_cluster_prefix.root"
password = "your_cluster_password"
database = "omnistream"
```

To use Cloudflare D1 instead of TiDB, leave out `[database]` and add:

```toml
[d1]
account_id = "your_cloudflare_account_id"
database_id = "your_d1_database_id"
api_token = "your_api_token"   # Permission needed: Account > D1 > Edit. Nothing else.
```

Keep the plain lines above `[database]` or `[d1]`. History is kept permanently on the web only
when both `APP_PASSWORD` and the database are set.

## What will not work well on the web

- **YouTube** often answers cloud servers with "Sign in to confirm you're not a bot".
  A cookies.txt upload sometimes helps. Your PC is the reliable way.
- **Instagram profiles, Facebook and TikTok** may also block the server or ask for a login.
- **Long movies and big playlists** do not fit the limits. Use your PC.
- Files are deleted when the app restarts, and about an hour after a visitor leaves.
- The app goes to sleep after 12 hours without visitors. Opening it wakes it up.

## If the build fails

If the log shows an `apt-get` error, delete `packages.txt` and push again. OmniStream
brings its own FFmpeg, so only the listing of Instagram profiles is lost.

If sites stop working after a while, choose **Reboot app** in the Streamlit menu. If that
does not help, raise the `yt-dlp` version in `requirements.txt` and push.

# Run it on your PC

Double-click `run_app.bat`. Nothing else changes: every folder, every size, no password.
