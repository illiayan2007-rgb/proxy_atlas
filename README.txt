PROXY ATLAS 1.6.3 - WINDOWS DESKTOP APPLICATION

FIRST LAUNCH
1. Extract this entire ZIP into a permanent folder, e.g. D:\Proxy_Atlas.
2. Double-click Launch_Proxy_Atlas.bat. Do not launch from inside the ZIP.
3. If Python 3.10+ is not detected, the launcher offers to download and install
   official Python 3.12.10 for your Windows user account (no administrator needed).
   The launcher tries installed interpreters through py.exe (including Python
   managed by Windows) before offering a download or requesting a path.
   You should not need to type the path reported by py -0p.
   Python, Pillow and pystray require internet on first launch.
4. The launcher creates a Proxy Atlas desktop shortcut and starts the native window.
   Later, open it from the desktop shortcut; it does not use a browser.

Only the app's files belong to the extracted folder; personal settings, favorites,
cache and proxy history remain under %LOCALAPPDATA%\ProxyAtlas.
The installer uses ASCII-only file names, script text and console output.
The interface supports English and Russian, with the supplied orange icon
and black/orange theme. To change language, open Settings > Display > Language,
select English or Russian and click Save. The new language is applied immediately
and is remembered after restart. The installer and its console output remain ASCII-only.

COUNTRY PICKER
Click the existing Country field and type a country in Russian or English,
or its two-letter ISO code (e.g. Украина, Ukraine, UA). The dropdown narrows
as you type. Select an entry or press Enter to start searching that country.
Escape cancels typing and preserves the previously selected country.
No separate country-search window or field is required.

NOT A STANDALONE EXE
This ZIP contains a native Python/Tkinter desktop app with a first-run installer.
If Python is not already available, an official Python installer is downloaded.
An active internet connection is also required to collect and test public proxies.

UPDATES
Only manifest-based update ZIPs with an externally provided SHA-256 can be queued.
There is no automatic update-discovery server. Keep this folder installed in a
permanent location; if you move it, run Launch_Proxy_Atlas.bat again to repair
the desktop shortcut.

TROUBLESHOOTING
Run Launch_Proxy_Atlas.bat and read the English error if setup fails.
Diagnostic logs: %LOCALAPPDATA%\ProxyAtlas\setup.log and python-install.log.
If Python is installed through py.exe, the launcher attempts py -3.x -m venv
directly. If the launcher still fails, collect setup.log from LOCALAPPDATA. The installer does not guarantee installation success.
Python download source: https://www.python.org/ftp/python/3.12.10/
The app cannot guarantee public proxy safety or availability.

UPDATING FROM 1.5.4
Open Updates and select the separate ProxyAtlas_Update_1.5.5.zip package.
You may instead extract the full ZIP over your existing installation folder.
Your database, favorites, verification history and settings are in LOCALAPPDATA.

COUNTRY-FIRST COLLECTION (1.5.6)
Select a country (for example, Ukraine (UA) / Украина (UA)) in the Country
combobox to launch a country-focused collection immediately. If a collection
or verification is in progress, the new search waits until it finishes.
The regular Collect + verify button also searches country-specific JSON feeds
from ProxyScrape and Proxifly whenever a country is selected, alongside the
normal global sources. Proxies for the selected country are prioritized when
the database capacity is reached. The country list includes ISO names even
when the current cache has no proxies for that country. The UI shows clear
country names such as Польша (PL), not PL - PL.
Country tags are supplied by the list publishers and are not a separate
verification of the proxy exit IP's current geographic location. An empty
country shard (HTTP 404) means that the source has no entries for the country.

STABILITY EXPLANATION
"No history" / "Нет истории": insufficient successful local checks.
"First check" / "Первая проверка": one successful local check.
"Under 1 day" / "Меньше суток": repeated successes, less than 24 hours apart.
Whole observed days accumulate only with successful local checks and no
failed check or >36-hour gap. Existing history is retained in
%LOCALAPPDATA%\ProxyAtlas\history.json; older installs cannot infer a past
month's uptime before this feature started recording it. A successful check
does not guarantee future uptime.

AUTHENTICATION
The open public lists expose IP, port and protocol; they do NOT provide
usernames or passwords. Proxy Atlas currently supports only proxies that
can be tested without authentication. It does not discover or generate
credentials for private/password-protected proxies. Never submit accounts,
passwords or sensitive traffic through untrusted public proxies.

UPDATE FROM 1.5.5
Place ProxyAtlas_Update_1.5.6.zip in the app's UPDATE directory and fully
exit/relaunch Proxy Atlas, or select the update ZIP in Updates. Do not unzip
the update package. Settings, favorites, cache and history are outside the
installation directory and are not part of the update package.


SOURCE CATALOG AND COUNTRY SEARCH (1.5.7)
The country-focused search applies to Ukraine, Poland and every other available
ISO country: select a country to request dedicated country feeds, then verify
proxies tagged for that country. It does not turn an unknown IP into a
country-specific proxy. An IP's country is publisher-reported, not independently
verified by Proxy Atlas. Selected-country results are prioritized if the
database size limit is reached; an empty result is possible.

The catalog starts with 13 HTTPS TXT/JSON endpoints from 6 publishers:
ProxyScrape, Proxifly, TheSpeedX, Monosans, HProxy and Databay. A selected
country additionally fetches its ProxyScrape, Proxifly and HProxy feeds, plus
Databay HTTP/SOCKS4/SOCKS5 country lists, when those feeds exist.

To add a feed, open Settings > Source catalog (Настройки > Каталог источников).
Enter a display name, a DIRECT public HTTPS link to a TXT or JSON list, the
format, and protocol. TXT with auto protocol requires protocol://ip:port lines;
for plain IP:PORT choose HTTP, HTTPS, SOCKS4 or SOCKS5. JSON supports
common arrays containing protocol, ip/host and port, plus optional country
metadata. Ordinary websites with HTML pages are not scraped automatically.
Click Add source; changes save immediately. Select a row and click Remove
selected to remove it. The same sources live in
%LOCALAPPDATA%\ProxyAtlas\sources.txt and may also be edited there.
Existing sources.txt is preserved when upgrading from 1.5.6; five new default
endpoints are appended only once, never re-added after you remove them.
Cache, favorites, settings and local verification history stay untouched.
You can register up to 60 direct feeds. A source without country metadata
can contribute proxies to the general collection but cannot reliably assign
country labels by itself. Source availability changes; a publisher's recent
verification does not replace Proxy Atlas's own checks from your computer.

UPDATE FROM 1.5.6
Put the standalone ProxyAtlas_Update_1.5.7.zip in UPDATE and restart after
exiting the program via the tray Exit command (do not merely close the window).
Alternatively, select the ZIP through Updates. Do not extract the patch.

Version 1.5.8: Automatic verify-all checks every eligible collected proxy in consecutive
stages of checks_per_batch (default 500), not just the first stage. The UI
shows cumulative progress. Stop cancels remaining stages. Verification may
take a long time for large public lists; parallel_checks and test_timeout
control network load. Display filters do not skip automatic tests.

Version 1.5.9: Discovered addresses appear as soon as each source returns.
Unknown/unverified addresses are NOT guaranteed to work. Automatic verification
starts after collection, checks the full queue in stages, and updates the list
while running. By default all records are visible; you can filter to good or
excellent. Older settings using the previous good-only default are migrated
once without changing the proxy database, favorites or check history.

Version 1.6.1 country picker:
Click the Country arrow to open the same-sized selector with a search field fixed
above "All countries" / "Все страны". Type a name or ISO code into that field,
then click a result or press Enter. Escape or click outside to cancel. The
selected country never changes while typing; a new country search starts only
after choosing a result. This replaces the old editable native combobox.

SIMPLIFIED TABLE CONTROLS (1.6.2)
Click the IP:PORT or adjacent copy icon to copy one proxy. Click the star to
add/remove a favorite. Select multiple rows and press Ctrl+C to copy them,
or right-click a table row for Copy selection, Copy working and other actions.
The redundant three-button toolbar was removed; favorites/current filters
and the clear-search control remain. Existing personal data is unchanged.

HIDE OUTDATED, KEEP FAVORITES (1.6.3)
In the main window, tick Hide outdated (keep star), or use
Settings > Display > Hide outdated except favorites. The setting is saved.
Entries with an expired check (older than Check freshness, default 15 minutes)
and archived entries missing from feeds are hidden unless starred. Newly
discovered unverified entries are NOT hidden. The records, favorites and
history are NOT deleted; untick the filter to show all rows again.
Even with Current only selected, starred archived entries stay visible while
this option is enabled. An explicit Good/Excellent-only filter can still hide
stale favorites, because those filters require a fresh successful check.
