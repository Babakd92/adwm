# Drainage dashboard

A public web page with the newest readings from smartdrainagesystem.com and ZENTRA Cloud, and precipitation from Open-Meteo.

GitHub fetches new readings about once an hour. Each time you open or reload the page, it loads the latest readings that
GitHub has fetched, and asks Open-Meteo for fresh precipitation.

## Put it on GitHub (once)

1. **Create the repository.** On github.com press **+**, then **New repository**. Name it, for example,
   `drainage-dashboard`, choose **Public**, and press **Create repository**.
2. **Upload the files.** Unzip the download. In the new repository press **uploading an existing file**, drag in everything
   that is *inside* the unzipped folder, and press **Commit changes**.
3. **Check that `.github/workflows/update.yml` is there.** Folders that start with a dot are hidden on a Mac (press
   **Cmd + Shift + .** in Finder to see them) and are easy to miss. If it is missing: **Add file > Create new file**, type
   `.github/workflows/update.yml` as the name, paste in the text of that file, and commit.
4. **Add the login and token as secrets.** Go to **Settings > Secrets and variables > Actions > New repository secret** and
   add these three, spelled exactly like this:

   | Name | Value |
   |---|---|
   | `SMART_DRAINAGE_USERNAME` | your smartdrainagesystem.com username or email |
   | `SMART_DRAINAGE_PASSWORD` | your smartdrainagesystem.com password |
   | `ZENTRA_TOKEN` | your ZENTRA Cloud API token |

   GitHub encrypts them and never shows them again. Never put them in a file here.
5. **Turn the web page on.** Go to **Settings > Pages**. Under **Source** choose **GitHub Actions**.
6. **Run it the first time.** Go to **Actions > Update the dashboard > Run workflow**. When it has a green check, the page is
   at `https://YOUR-GITHUB-NAME.github.io/drainage-dashboard/`. The address is also shown under **Settings > Pages**.

## How fresh the readings are

- The update is scheduled for 17 minutes past every hour. GitHub can start it late, or skip one when it is busy.
- A reading can only appear after its logger has sent it to its own website.
- To get new readings right now, use **Actions > Update the dashboard > Run workflow**, wait for the green check, then
  reload the page.
- The bottom of the page says when the readings were updated. The page warns you if that was more than 6 hours ago.
- GitHub turns off the hourly schedule in a public repository after 60 days without activity in it. If that happens, open
  **Actions > Update the dashboard** and press **Enable workflow**.

## What is public

- Everyone can see the page and everything in this repository: site names and locations, water levels, set points, valve
  status, structure depths and sensor readings.
- The login, password and token are not visible.
- **Farmer contacts are left out.** The page only has the example names. If you press **Edit contact** on the page, what you type
  stays in your own browser. Do not type real contacts into the files here.

## What it does on the drainage website

It signs in, reads each site's Status page, and presses only Previous, Next, Data Export and Export to CSV. It never presses anything that
changes a valve, a pump, a set point, a schedule or a setting.

## Changing things

- **Add a data logger:** in `smart_drainage.py`, find `"loggers"` near the top and add the site number and the logger's serial
  number, such as `"1298": "z6-27971"`.
- **Correct a structure's depth:** change it under `"structure_depths"`, just above.
- **Fetch older data:** use **Run workflow** and fill in the date.

## If something goes wrong

- A red or yellow line at the top of the page says what failed. The older readings stay.
- **Sign-in failed:** correct the two `SMART_DRAINAGE` secrets, then use **Run workflow**. A failed sign-in is only repeated
  once a day by itself, so it does not keep trying a wrong password.
- **No page at all:** open the latest run under **Actions** to see which step failed. Usually step 5 above was missed.

## Files

| File | What it is |
|---|---|
| `.github/workflows/update.yml` | Tells GitHub when to update and what to run |
| `smart_drainage.py` | Fetches the readings and makes the page |
| `start_history.db.gz` | The readings collected so far, so the page is not empty on the first day |
| `requirements.txt` | The Python packages it needs |
| `docs/run-on-your-computer.md` | How to run it on your own computer instead |

After the first run, the history is kept in a separate branch called `history`.
