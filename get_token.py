"""
Needed for (1) the "learning loop" (the bot reads your video stats), (2) the comment-reply agent
(comments.py posts replies: scope youtube.force-ssl), (3) the series playlists (same scope) and
(4) the retention loop (reads average % watched per video: scope yt-analytics.readonly).

Your current YOUTUBE_CREDENTIALS token can probably only upload. This script makes a new token that
can upload, read stats, reply to comments, manage playlists AND read YouTube Analytics.

BEFORE you run it (once, only for the retention loop): Google Cloud Console > APIs & Services > Library >
search "YouTube Analytics API" > Enable. Without it everything else still works.

Run it ONCE (not as part of the GitHub Actions run).

A) On your own computer (a browser opens by itself):
    pip install google-auth-oauthlib
    python get_token.py client_secret.json

B) In a GitHub Codespace / any remote terminal (no browser on that machine):
    pip install google-auth-oauthlib
    python get_token.py client_secret.json --manual
   It prints a link. Open it, approve, and the browser then shows "This site can't be reached" -
   that is expected. Copy the WHOLE address from the address bar and paste it back into the terminal.
   (In a Codespace this mode starts by itself.)

Paste the JSON it prints into the GitHub secret YOUTUBE_CREDENTIALS (replace the old value).

Tip: in Google Cloud Console > OAuth consent screen, set the publishing status to "In production".
While it is on "Testing", Google expires refresh tokens after 7 days and your uploads will
silently stop working every week.

Never commit client_secret.json to the repository.
"""
import os
import sys
import json
from google_auth_oauthlib.flow import InstalledAppFlow

SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
    "https://www.googleapis.com/auth/youtube.force-ssl",     # comments.py replies + series playlists
    "https://www.googleapis.com/auth/yt-analytics.readonly",  # retention loop (average % watched per video)
]
MANUAL_PORT = 8765          # only used as the address Google sends you back to; nothing has to listen there


def manual_login(flow):
    """For machines without a browser: print the link, take the address the browser ends up on."""
    os.environ["OAUTHLIB_INSECURE_TRANSPORT"] = "1"          # the return address is http://localhost
    os.environ["OAUTHLIB_RELAX_TOKEN_SCOPE"] = "1"           # do not stop if Google lists the scopes in another order
    flow.redirect_uri = f"http://localhost:{MANUAL_PORT}/"
    url, _ = flow.authorization_url(access_type="offline", prompt="consent")
    print("\n1) Open this link in your browser, sign in with the YouTube channel's Google account and approve:\n")
    print(url)
    print("\n2) The browser will end on a page that says 'This site can't be reached' (localhost). That is normal.")
    print("   Copy the WHOLE address from the address bar (it starts with http://localhost:%d/?state=...)" % MANUAL_PORT)
    print("   and paste it here. Do it quickly: the code in it expires after a few minutes.\n")
    pasted = input("Paste the address here: ").strip().strip("\"'")
    if not pasted:
        sys.exit("Nothing pasted.")
    if "error=" in pasted and "code=" not in pasted:
        sys.exit("Google reported an error in that address (did you press Cancel / Deny?). Run the script again.")
    if pasted.startswith("http"):
        flow.fetch_token(authorization_response=pasted)
    else:                                                      # only the code= part was pasted
        flow.fetch_token(code=pasted)
    return flow.credentials


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    path = args[0] if args else "client_secret.json"
    manual = "--manual" in sys.argv or os.environ.get("CODESPACES") == "true"
    flow = InstalledAppFlow.from_client_secrets_file(path, SCOPES)
    if manual:
        creds = manual_login(flow)
    else:
        creds = flow.run_local_server(port=0, access_type="offline", prompt="consent")
    if not creds.refresh_token:
        sys.exit("Google did not return a refresh token. Go to https://myaccount.google.com/permissions , "
                 "remove this app's access, and run the script again.")
    print("\nCopy everything between the lines into the YOUTUBE_CREDENTIALS secret:\n")
    print("-" * 60)
    print(json.dumps({
        "refresh_token": creds.refresh_token,
        "client_id": creds.client_id,
        "client_secret": creds.client_secret,
        "token_uri": creds.token_uri,
    }))
    print("-" * 60)


if __name__ == "__main__":
    main()
