# PrintShare for OrcaSlicer

Posts what you're printing to your PrintShare feed when you send a print or when it finishes, with the plate picture, printer, filament, weight and print time.

It needs OrcaSlicer 2.6 or later (built and checked against `2.6.0-dev`) and has nothing else to install.

## Set up

1. **Install the plugin.**

   ```bash
   ./install.sh
   ```

   Use `--dry-run` to see what it would do, `--data-dir DIR` if OrcaSlicer keeps its data somewhere unusual, and `--uninstall` to remove it. On Windows, install `printshare_plugin.py` from OrcaSlicer's Plugins dialog.

2. **Turn it on.** In OrcaSlicer, open **File > Plugins**, press **Refresh** and enable **PrintShare**. OrcaSlicer asks you to allow:
   - access to `https://api.printshare.app`, to post
   - reading OrcaSlicer's own temporary folder, where it puts sliced plates and sent prints
   - starting threads, so uploading never holds up a print

3. **Copy your ingest token.** On <https://printshare.app>, go to **Profile > Connect Printer** and copy the token that starts with `ing_`, or the whole webhook URL.

4. **Add it to the plugin.** In the Plugins dialog, select **PrintShare Auto-Share**, open **Config**, paste what you copied and save. From a webhook URL, the plugin takes out the token, and also the server if you haven't set one.

5. **Check the connection.** Run **PrintShare Auto-Share** from the Plugins dialog. If you run your own server, this is also when OrcaSlicer asks to allow it: choose Yes, then run it again. It should say `Connected as @you (Your Name)`.

To share the plate that's open right now, run **Share Current Print to PrintShare**.

## When prints are shared

| Setting | OrcaSlicer event | Posts when |
| :--- | :--- | :--- |
| `on_upload_done` (default) | `PrintJobFinished` | The job has been **sent** to your printer. Cancelled and failed sends are skipped. The print itself is only starting. |
| `on_send` | `PrintJobStarted` | You press Send. It posts even if you then cancel. |
| `on_print_complete` | `PrintStateChanged` | The printer reports that the print has **finished**. |
| `on_export` | `GCodeExportFinished` | A plate finishes slicing, whether or not you print it. For printing from an SD card. |
| `manual_only` | | You run **Share Current Print to PrintShare**. |

`on_finish`, the name `on_upload_done` had before version 2, still works. If you saved your settings in an earlier version, they keep the mode you had.

**About `on_print_complete`:**

- OrcaSlicer has to stay open and connected to the printer from when you send the print until it finishes. If you close it in between, that print isn't posted.
- It covers prints sent from this OrcaSlicer. The event says which printer changed, not what it was printing, so prints started from the printer's screen, Bambu Handy or an SD card are skipped.
- Failed and cancelled prints aren't posted.
- If you haven't changed the caption, it says "Just finished on" instead of "Just sent to".

**In every mode:**

- Sending the same plate to the same printer again within 5 minutes doesn't post twice. Sending it to a second printer does make a second post. If a share fails, sending again retries it.
- Each post carries an `eventId`, so the server also recognises a repeat, for example if OrcaSlicer restarted in between. This needs a PrintShare server that supports `eventId` for these posts.
- Automatic sharing covers printers OrcaSlicer sends print jobs to, such as Bambu Lab printers. Uploads to OctoPrint, Klipper and other print hosts don't raise those events, so use `on_export` or the manual action.
- With `on_export`, Bambu Lab printers get no plate picture: OrcaSlicer only makes it when the print is sent. Other printers get one if thumbnails are turned on in the printer settings.
- When OrcaSlicer has no file for a job, such as reprinting one already on the printer, the post has only its name and your selected printer.

### Using it with `bambu-pp-bridge.sh`

`infra/ingestors/bambu-pp-bridge.sh` posts every finished print on a Bambu printer. Use the plugin **or** the bridge for a printer, not both: they identify prints differently, so the server can't tell that two posts are the same print.

- **Plugin:** nothing else to run, and it can post when you send. It only knows about prints sent from this OrcaSlicer.
- **Bridge:** needs `bambu-pp-cli` on a computer that stays on. It also catches prints started from Handy, the printer's screen or another computer, with OrcaSlicer closed.

If you want the bridge to post finished prints, set the plugin to `manual_only`. Run both only if you want two posts per print, one when it's sent and one when it's done.

## Settings

| Setting | Default | |
| :--- | :--- | :--- |
| Enabled | on | Off stops all sharing, including the manual action. |
| Personal ingest token | | The token or the webhook URL it's part of. Stored unencrypted in OrcaSlicer's `orca_plugins/config.json`. If it leaks, rotate it in PrintShare. |
| Share a print | `on_upload_done` | See above. |
| Caption | `Just sent to {printer}!` | Can use `{printer}`, `{title}`, `{filament}`, `{weight}` and `{duration}`. |
| Include the plate picture | on | |
| Server URL | `https://api.printshare.app` | Has to start with `https://`, because the token is sent with each post. A server on this computer, such as `http://127.0.0.1:4000` for local development, is the exception. |
| Allow a server without https | off | Turn on for an `http://` server elsewhere on your own network. Your token is then sent unencrypted, so anyone on that network can read it. |
| Dry run | off | Logs what would be posted instead of posting it. |

## If something doesn't show up

The log is in OrcaSlicer's data folder, at `orca_plugins/plugin_data/printshare_plugin/printshare.log`. The data folder is `~/Library/Application Support/OrcaSlicer` on macOS and `~/.config/OrcaSlicer` on Linux. Failed shares also show a notification. They never stop a print.

## Command line

The same file works without OrcaSlicer, on Python 3.12 or later:

```bash
python3 printshare_plugin.py --token ing_... --test-connection
python3 printshare_plugin.py --dry-run plate.gcode.3mf
python3 printshare_plugin.py --server http://127.0.0.1:4000 --token ing_... plate.gcode.3mf
```

It reads `.gcode.3mf`, `.3mf` and `.gcode`. Other options are `--caption`, `--title`, `--plate N`, `--no-preview` and `--repost`.

- `--test-connection` has the server check your token and prints whose it is. It fails if the token is rejected, or if the server is too old to check it. Without a token it only checks that the server answers.
- `--token` also accepts a whole webhook URL.
- `--plate N` fails if the `.3mf` has no such plate, and lists the ones it has.
- Sharing the same plate of the same file again doesn't make a second post, even with a new title or caption. Use `--repost` when you do want one.

Set `PRINTSHARE_TOKEN` to keep the token out of your shell history, and `PRINTSHARE_SERVER` to set the server. It exits with 0 on success, 1 on failure and 2 for wrong arguments.

- The server has to be `https://`, or on this computer (`localhost`, `127.0.0.1` or `[::1]`). For an `http://` server elsewhere on your own network, set `PRINTSHARE_ALLOW_INSECURE_HTTP=1`. The same variable works for OrcaSlicer itself, if you would rather not use the setting.
- The file has to be a regular `.3mf`, `.gcode`, `.gco` or `.bgcode` file. A link is judged by the file it leads to. The file itself is never uploaded: the plugin reads the print's details and the plate picture from it.

## Tests

From the repository root:

```bash
python3 -m unittest discover -s apps/orcaslicer-plugin/tests -v
```

The tests use a stand-in for OrcaSlicer's `orca` module and a local HTTP server, so they need neither OrcaSlicer nor PrintShare.
