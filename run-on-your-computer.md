# Run it on your own computer instead (optional)

Every week this signs in to smartdrainagesystem.com, exports the CSV for each of your sites, adds the new
readings to a history on your computer, adds past and projected precipitation, and opens a page of graphs.

## What the page shows

- **The picture at the top** is a cutaway of the ground, with the water in each control structure drawn at its measured
  depth. Click a structure to open its site. Press play, or drag the slider, to replay the days shown; the green bars on
  the slider are precipitation. The valve is the gate at
  the bottom, orange and raised when open. The numbers above the structures
  are the water height in each one. If a site has no depth entered, its bottom is only a placeholder. Each
  site's page has a side view; its boards, pipes, ditch and field water table are illustrations, not measurements.
- **All sites:** county, water depth from the surface, water height in the control structure, set point, valve status, projected precipitation for the next 7 days,
  and the time of the last reading, with a water level graph for each site.
- **Water level graphs:** the bars are each day's precipitation in inches, read on the right-hand axis. A paler bar is
  a day that was not over yet, so its total is partly projected.
- **One site** (click its name): a larger water level graph, showing when the valve was open, and projected
  precipitation for each of the next 14 days. Flow appears too if the site's export includes it.
- **Farmer** (on each site's page): the farmer's name and email. **Email farmer** drafts a message with the site's latest
  numbers. You can edit it, then open it in your own email app, where you press Send. The page never sends anything itself,
  and the email comes from whichever account your email app uses. If no email app opens, use **Copy message**.
- The contacts start as examples. Press **Edit contact** on a site's page to replace them. They are kept in that browser on
  that computer, so they are not in the file if you share it. To keep them in the tool instead, fill in `farmers`,
  `your_name` and `your_email` in `settings.json`; those are written into the dashboard file. What is typed on the page wins.
- **Sensors at this site** (OSU-Lima for now): readings from the site's ZENTRA Cloud data logger, with a switch between US
  and metric units. It warns when the rain gauge disagrees strongly with Open-Meteo or the station is not level.
- Water depth is inches from the field surface: negative is below it, positive is above it.
- Water height is inches above the bottom of the control structure. It is the depth
  of the structure plus the water depth, for example 54 − 37.1 = 16.9 in. The depths of the 12 structures are filled in.
  To correct one, or add a site, change `structure_depths` in `settings.json`, by site number (the number after `id=` in
  the site's web address), then run `python smart_drainage.py report`.
- Past and projected precipitation are from Open-Meteo (open-meteo.com, free for non-commercial use). The past amounts are
  estimates for each site's location, not rain gauge readings, so they can differ from a gauge in the field. They refresh every time you open
  the page while online. Site coordinates are sent to Open-Meteo to get them. The readings only change when the tool runs.

## Set it up (once)

1. Install Python 3.9 or newer from https://www.python.org/downloads/.
   On Windows, tick **Add python.exe to PATH** in the installer.
2. Save `smart_drainage.py` in your Downloads folder.
3. Open a terminal (Windows: Start menu, type `cmd`. Mac: open **Terminal**) and run:

   Windows:

       cd %USERPROFILE%\Downloads
       python smart_drainage.py setup

   Mac:

       cd ~/Downloads
       python3 smart_drainage.py setup

4. Type your username and password when asked. The password stays hidden as you type.
5. It fetches the last 30 days, opens the dashboard, and asks whether to repeat every week. Answer **Y**.

The default time is Monday at 7:00 AM. If the computer is asleep then, the run happens after it wakes up.
On Windows, if the computer was off, it runs once you are back on. On a Mac, a run missed while it was
switched off is skipped, and the next one catches up. You need to be logged in to the computer.

## What you get

Everything is in a folder called **SmartDrainage** in your home folder:

| Item | What it is |
|---|---|
| `dashboard.html` | The graphs. Double-click to open it any time. |
| `data` | One CSV per site with its whole history, for Excel |
| `raw` | The original files, exactly as the website sent them |
| `settings.json` | County names, structure depths, farmer contacts, time zones, how much history to show, and so on |
| `log.txt` | What happened on each run |

## Other commands

Run these in a terminal from inside the SmartDrainage folder (on a Mac, use `python3`):

| Command | What it does |
|---|---|
| `python smart_drainage.py run` | Fetch and update now |
| `python smart_drainage.py run --from 2026-01-01` | Also bring in older data, back to that date |
| `python smart_drainage.py run --show` | The same, with the browser window visible |
| `python smart_drainage.py schedule --day FRI --time 06:30` | Change the day and time |
| `python smart_drainage.py unschedule` | Stop the weekly run |
| `python smart_drainage.py login` | Save a new password |
| `python smart_drainage.py zentra` | Save a new ZENTRA Cloud token |
| `python smart_drainage.py forget` | Delete the saved login and token |

## ZENTRA Cloud sensors

- The tool needs your ZENTRA Cloud API token once: run `python smart_drainage.py zentra` and paste it. `setup` asks for it too.
- To add a logger for another site, add a line under `loggers` in `settings.json`: the site number, then the logger's
  serial number, such as `"1298": "z6-27971"`. Soil and water sensors on it get their own graphs automatically.
  The Lima and Hancock County (OWDA-InBody) loggers are already set up.
- A TEROS 54 probe is labeled 15, 30, 45 and 60 cm deep, which is right when it is installed level with the surface.
- ZENTRA Cloud allows about one request a minute for each logger, so fetching a long period can take several minutes.
- Every reading is also saved as a CSV in the `data` folder, in the logger's own metric units.

## Your password and token

They are kept in the computer's own password store (Windows Credential Manager or macOS Keychain), not in a file, and
never in the dashboard. The password is only sent to smartdrainagesystem.com, and the token only to zentracloud.com.

## What it does on the website

It reads each site's Status page, and presses only Sign In, Previous, Next, Data Export and Export to CSV. It never presses anything that changes
a valve, a pump, a set point, a schedule or a setting.

## If something goes wrong

- If a run fails, the dashboard says so in red at the top, and the old graphs stay.
- If sign-in fails, it tries only once, so it cannot lock your account. Run `login` to save the new password.
- If the website is redesigned, the tool may stop working and need an update.
