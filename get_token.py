"""
Needed for (1) the "learning loop" (the bot reads your video stats) and (2) the comment-reply agent
(comments.py posts replies: scope youtube.force-ssl).

Your current YOUTUBE_CREDENTIALS token can probably only upload. This script makes a new token that
can upload, read stats AND reply to comments.

Run it ONCE on your own computer (not on GitHub):
    pip install google-auth-oauthlib
    python get_token.py client_secret.json
A browser window opens; sign in with the YouTube channel's Google account and approve.
Paste the JSON it prints into the GitHub secret YOUTUBE_CREDENTIALS (replace the old value).

Tip: in Google Cloud Console > OAuth consent screen, set the publishing status to "In production".
While it is on "Testing", Google expires refresh tokens after 7 days and your uploads will
silently stop working every week.
"""
import sys
import json
from google_auth_oauthlib.flow import InstalledAppFlow

SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
    "https://www.googleapis.com/auth/youtube.force-ssl",     # needed by comments.py to post replies
]


def main():
    path = sys.argv[1] if len(sys.argv) > 1 else "client_secret.json"
    flow = InstalledAppFlow.from_client_secrets_file(path, SCOPES)
    creds = flow.run_local_server(port=0, access_type="offline", prompt="consent")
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
