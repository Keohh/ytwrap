# ytwrap

A simple front end for [yt-dlp](https://github.com/yt-dlp/yt-dlp) on Windows, macOS and Linux. Use it from a page in your browser or from the command line.

It needs Python 3.9 or newer and nothing from pip.

## Start it

| System | How |
| --- | --- |
| Windows | Double-click `start-windows.bat` |
| macOS | In Terminal, run `sh start.sh` from this folder |
| Linux | Run `sh start.sh` from this folder |

On macOS you can also double-click `start-mac.command`. macOS may block it the first time because it was downloaded. Using Terminal avoids that.

Your browser opens with the app. On the first run, press **Install** to fetch what is missing:

- **yt-dlp** does the downloading.
- **FFmpeg** joins HD video with its sound and converts audio. There is no automatic install on macOS, so run `brew install ffmpeg`.
- **Deno** lets yt-dlp read every YouTube format. Node.js 22 or newer also works.

FFmpeg and Deno take about 450 MB on disk. Copies you already have are used instead.

## Command line

Use `start-windows.bat` or `sh start.sh` in place of `ytwrap` below.

```
ytwrap get URL                          best quality, to your Downloads folder
ytwrap get URL -q 1080                  1080p at most
ytwrap get URL --audio mp3              sound only (mp3, m4a, opus, wav, best)
ytwrap get URL --playlist               the whole playlist, in its own folder
ytwrap get URL --subs en,es             add subtitles
ytwrap get URL -o ~/Videos              choose the folder
ytwrap get URL --cookies-from firefox   use your sign-in from a browser
ytwrap get URL --dry-run                show the yt-dlp command without running it
ytwrap get URL -- --limit-rate 2M       anything after -- goes to yt-dlp as is

ytwrap raw -- ARGS                      run yt-dlp with only your own arguments
ytwrap setup                            install whatever is missing
ytwrap update                           get the newest yt-dlp
ytwrap doctor                           show what is installed and where
```

## From Python

```python
import ytwrap

files = ytwrap.download(
    "https://...",
    ytwrap.Options(quality="1080", folder="~/Videos"),
    on_event=lambda kind, value: print(kind, value),
)
```

`download` returns the paths of the saved files and raises `ytwrap.WrapperError` if something fails. Run setup once first.

## If something goes wrong

- **Downloads that used to work now fail.** Sites change often. Press **Update yt-dlp**, or run `ytwrap update`.
- **"Sign in to confirm you're not a bot".** Choose your browser under More options, Use sign-in from. On Windows this works best with Firefox.
- **You asked for MP4 and got MKV.** That video's best streams don't fit in an MP4. Choose 1080p or lower to get MP4 more often.

## Good to know

- Downloads of yt-dlp, FFmpeg and Deno come from their official GitHub releases and are checked against the published SHA-256 before they are installed.
- The page is only reachable from your own computer, and only with the one-time key in its address.
- Your `yt-dlp.conf` is ignored by `get` and the page. `raw` still uses it.
- Installed programs and settings are kept in `%LOCALAPPDATA%\ytwrap` on Windows, `~/Library/Application Support/ytwrap` on macOS and `~/.local/share/ytwrap` on Linux. Delete that folder to remove them. Set `YTWRAP_HOME` to use another place.
- Only download what you have the right to. Many sites' terms restrict downloading.

Run the tests with `python -m unittest` from this folder.
