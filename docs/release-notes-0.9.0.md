# Home Assistant Sonos Scrobbler 0.9.0

**If scrobbles stopped and you use an existing Last.fm key without Pro**, update
the integration in place, restart Home Assistant, then open **Configure → Duplicate
checks**. Enable **Check for duplicates only in Home Assistant** and submit.

**Check whether Spotify or another app also scrobbles these plays.** Local checks
catch repeated reports from your Sonos speakers, but another app can still create
duplicates on Last.fm.

## Keeping queued plays

Leave scrobbling on and keep your linked account and speaker selection unchanged.
Local checks also apply to unexpired, unsent plays from the current scrobbling
period. They keep their original timestamps, retry delays and seven-day deadlines.
A play with an uncertain result is never automatically sent again.

## What changes on upgrade

- Last.fm history checks stay on by default. The delivery sensor now shows
  `pro_required` when Last.fm denies history access with error 33.
- [Last.fm requires Pro](https://support.last.fm/t/api-update-pro-will-not-be-required-to-use-scrobbling-methods/121188)
  to read history or create a new API key. Existing keys can still scrobble and
  update Now Playing without Pro.
- The update keeps the linked account, selected speakers and both switches.
  Now Playing works independently of the duplicate check setting.

Use **Settings → Updates** in Home Assistant or update through HACS. The minimum
supported Home Assistant version remains **2026.10.4**. For a manual update, use
`personal_sonos_scrobbler-0.9.0.zip` and its `.sha256` file as described in the
[installation guide](https://github.com/yo-han/home-assistant-sonos-scrobbler/blob/v0.9.0/README.md#manual-package).
