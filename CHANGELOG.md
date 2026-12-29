# Changelog

Each merge into `main` is a release with a tag (`v0.1.0`, `v0.2.0`, …) and a GitHub Release built from its
section below. To move the hub to a release on the Mac: `git checkout v0.2.0` (or back to `main` for the latest),
then `.venv/bin/pip install -r requirements.txt` and restart the hub (Admin → Restart).

When opening a pull request to `main`, add a new section at the top. The version in its heading becomes the tag.

## v0.7.4 — Winter mode and Leviton API token

### Added
- **Winter mode for the sprinklers** (Insights → Water, and Sprinklers → Smart programs). While the lawn is dormant, the
  hub's sprinkler programs don't start and the water advice stops asking for more. Automatic goes by the last two weeks'
  temperature (below 55°F on average); it can also be set on or off. Run still works.
- **Sprinklers ran in winter mode**: an alert on Home when a zone waters anyway. It uses the controller's runs and the
  water meter, so it also works while the controller is offline, about a day later. It clears after three dry days.
- **Settings → Leviton switches takes a Personal API token** from My Leviton. The hub checks it with Leviton before
  saving it. Usage still comes through the Leviton login until the token is shown to give the same figures.

### Changed
- **What's using CPU?** gives each part's true share of a CPU core. It used to call waiting threads “busy 100%”.

### Fixed
- After the Mac had slept, the search for Dyson devices repeated without pause and kept the hub at about 17% of a core.
- Atmos Energy: when its sign-in had expired, the hub kept asking for the gas file every minute or so without getting it.
  It now signs in again, and waits 10 minutes after a failure.
- A device that doesn't answer gets one line in the log when it stops and one when it's back, not a page of errors for
  each try, and the hub no longer leaves connections open to it.

## v0.7.3 — What each light uses

### Added
- **Usage by switch name** (Insights → Electricity → Lights and switches): kWh, cost and hours a day for each Leviton
  switch, by day as a chart or a table, for the dates chosen. A light left on all day on many days gets a suggestion.
- **Set W** on each switch. Leviton assumes 50 W unless told otherwise; the bulbs' real watts correct its figures.

### Fixed
- Leviton's figures per switch were dropped, leaving only the home's total: its answers name switches by serial number.
- The latest week of Leviton usage could be missing days or keep a part-day figure, and its hours showed an hour late.
- The cost of Leviton usage changed with the time of day it was viewed. It now uses the average price over 24 hours.

## v0.7.2 — Every schedule in one calendar

### Added
- **The Schedules tab shows schedules wherever they are kept:** Kasa plugs and switches, Hue app automations, Sonos alarms,
  timed Home Assistant automations, the sprinkler controller, the pool pump, the Lennox program and this hub. Arrange
  them by time, room or app, and filter by kind.
- **A calendar for them,** by day or by week, or the plain list. What turns on and off is one block from start to end,
  sprinklers and the pool pump show how long they run, night is shaded from sunset to sunrise, and a line marks now.
  Colors go by type, room or app. Tap a block to change it or an empty spot to add one; with a mouse, drag it to another time.
- **Change them where they live.** Kasa schedules: action, time and days. Home Assistant automations with one start time:
  time and days, leaving the rest as it is. Hue automations and Sonos alarms: on and off. The others open the page, or
  name the app, that changes them. A schedule that can't be edited can often be copied to this hub, turning off the original.
- **Blinds:** schedules open them, close them or move them to a position, with a matching close time in the same step.
- **Sunrise and sunset** for schedules run by this hub, up to 2 hours before or after.
- Schedules made here can be edited; before, they had to be deleted and made again.
- **Speaker groups made in the Google Home and Alexa apps** show as groups, beside the ones made in Home Assistant. Media →
  Sync has Home Assistant look for new ones.
- **What used the water** (Insights → Water): log a stretch of time as baths, laundry or anything else. Once the meter's
  hours are posted, the hub shows the gallons beyond what those hours usually take, and for each bath or load.

### Changed
- Turning off an Alexa speaker stops what it plays; Home Assistant can't turn those off.
- **Update the hub** lists previews (branches with something newer than what's running) at the top, by version. While
  the hub ran a release, the branches were folded away and easy to miss. Previews, releases and branches start closed;
  tap one to read it. Whole sections fold too, and the hub remembers which.

### Fixed
- **Smart Life can be set up from the hub.** Brands that only come from Home Assistant said “Moved” even with no devices
  and had no way to set them up; the code to scan wasn't drawn either.

### Not possible
- Govee, Nest, Dyson, LG ThinQ, Leviton and Smart Life don't let the hub read the schedules made in their apps.

## v0.7.1 — Rooms reach your other apps; versions by name

### Added
- **Rooms go to Home Assistant.** Setting or approving a room also sets the device's area in Home Assistant, creating
  it when needed. Undo after "Approve all" puts both back.
- **Rooms go to the Hue app, once you approve.** More → Rooms (or the note on Home) lists every light whose Hue room
  differs, with where it moves. Approve all or some; Undo puts the Hue rooms back. If the bridge refuses a step,
  nothing is changed. Kasa, Govee and other brands don't let the hub change rooms, so theirs stay in their own apps.

### Changed
- **Versions are named, not coded.** The label at the top, What's new, Update and the messages say "v0.7.0" for a
  release and "v0.7.1 preview 3" for a build on the way to the next one. The short commit code stays in the details.
- On a phone, the version and time sit on their own line under the title, so titles are no longer cut off.

## v0.7.0 — A new look: Now tab, a Home that says what matters, tidier More

### Added
- **Now tab**: what the house uses right now (power by device, heating or cooling, sprinklers, pool pump), updated
  every 15 seconds, next to the meters: the latest 24 hours of electricity and water and two weeks of gas. Each meter
  says how fresh it is (Smart Meter Texas is about a day late, water a few hours, gas daily).
- **Home**: a short list of what needs attention (a door unlocked, a low battery, devices not responding, the air
  filter, gas above what the weather explains, a missed backup) and cards for power in use
  and yesterday's electricity (with its cost), water and gas. Tap one to go to its insight. Scenes are a row of
  shortcuts at the top; the full list is one tap away.
- **Tiles show the value that matters** (68°, 80%, 42 W) large. Meters and sensors get their own icons and group.
- **Tile gestures**: tap a tile to turn it on or off, hold it for its controls, slide across a light or blind to set
  its brightness or position. Turning something on or off offers **Undo**.
- **Favorites** at the top of Home: hold a device (or right-click) and turn on "Show in Favorites".
- **Lights, Climate, Security and Media** at the top of Home, each with its state. Tap one for all its devices by
  room. Lights and Media have **All off** with Undo; Security has **Lock all** when a door is unlocked.
- **Which version is live** is always clear: a label at the top of every tab names it, More says since
  when, the Update sheet says whether an update is still being tried or has taken over, and a page left open through an update offers to load the new one.
  Tap the label for what's new: the live version's notes, then the previous version's, then older ones.
- **Speaker groups** made in Home Assistant show on Home and under Media, to play, stop or set the volume of all at once.
- **Devices without a room** are called out at the top of Home with a proposal: one tap approves it, with Undo.
- **Search** (⌘K, Ctrl+K or the magnifier): devices, rooms, scenes, pages, settings and actions such as "turn off
  reading lamp". Anything else can go straight to Ask Home. Search never unlocks a door.

### Security
- The hub no longer loads **orjson**, which has critical holes and no fixed release. Libraries that would pick it up
  use Python's own JSON instead.

### Changed
- Five tabs instead of six: Home, Now, Insights, Schedules, More. Settings and Admin live under **More**: a short
  grouped list (Devices, Utilities, Assistant and AI, Data, Hub) with each one's status; tap for its page.
- **Hub health** (was Admin): a one-line summary of anything wrong, four key numbers, the tools as a list, and the
  rest folded under System details.
- New buttons throughout: filled and tinted, with a pressed state and a spinner while working. Confirmations and
  questions are in-app dialogs instead of the browser's pop-ups.
- **Every Insights view (Water, Electricity, Pool, HVAC, Gas) reads summary → what to do → evidence.** One card with the verdict and
  the four numbers that matter; then numbered actions, only those the readings point to, biggest saving first,
  each with its "Why" folded; then the evidence: the other findings in one line each, charts and tables folded.
- **Pool: a suggested schedule you can set in one tap.** Enter the pool's gallons once. The hub works out the flow
  that filters it all once inside the free hours, prices it from what your pump actually drew at that flow, and
  shows the saving against what it runs now. "Set on the pump" changes the pump's own programs (the one kept is
  re-timed, the rest turned off), reads them back to confirm, and Undo restores them. Nothing is suggested
  without the pool size, or when the pump already runs only in free hours at about one turnover.
- **Leviton switches**: connect My Leviton in More → Utilities (email, password and the verification code if
  Leviton sends one). The hub reads each Decora Smart switch and dimmer's kWh, the figures the app's Energy Trends
  shows, about two months back and then every 30 minutes. Now shows today by hour and by switch; Electricity
  insights show 30 days per switch with cost. Home Assistant keeps controlling the switches. Sign-in and endpoints
  follow aioleviton and decora_wifi (MIT).
- **AI jobs** shows what's happening: each Mac and what it's working on; running jobs with their stage (loading the
  model, writing), how long so far, tokens per second and the answer as it's written; each waiting job's place in
  line and why it's waiting; and for any job, what was asked, the full answer and a timeline (queued, started on
  which Mac, finished or why it failed). Answers now stream from Ollama.
- **The log** opens full screen, one entry per row with time, level and source; filter by Warnings or Errors, by
  source or by text; tracebacks fold under their entry; routine HTTP request lines are hidden unless asked for;
  a Latest button when you've scrolled up; Copy what's shown.
- **Updates that can't take the hub down.** A new version is first started beside the running one with a copy of the
  data. The hub switches only if that copy answers, requests wait a few seconds instead of failing, and if the new
  version then can't start, the previous one comes back by itself. (The update that installs this still restarts the
  old way.)
- **Branches read like releases** in Update: notes, changes since main, and what installing one adds or leaves out.
- **Sprinkler water by zone**: gallons and share for each zone whose flow is known. The rest is shown as not matched
  to a zone, not guessed. Test each zone to fill it in.
- **Pick any dates, the same way everywhere.** Now and every Insights section share one control: earlier and later
  arrows, 1 to 90 days, or any two dates up to a year apart. Now shows one day by the hour and longer ranges by day,
  with heating and cooling time and Leviton switches. Reports for past dates use only readings from those dates, and
  suggestions show only for the latest ones.
- **Try a schedule, compare, undo.** One tap changes it, the hub keeps what was there before, shows the numbers
  before and after, and Undo puts it back.
  - **Sprinklers: test each zone.** Every zone runs alone for 10 minutes, one every 2 hours after midnight, so the
    hourly meter shows each zone's gallons per minute and its share of a week's watering, and names the biggest
    user. A rain delay holds the controller's programs (they aren't rewritten) and the hub's own programs wait. It
    won't start if a night may freeze.
  - **Pool: skim, then filter.** The suggested schedule now skims at 55 GPM for 3 hours at the start of the free
    window, then filters slowly for the rest of one turnover. Skimming flow and hours can be changed under Pump
    programs. The result shows the flow the pump really reached. Undo always returns to the original programs,
    even after a second change.
  - **Heating and cooling: Try it.** Heat 2 °F lower for the 4 hours after free power ends, or cooling 2 °F higher
    for the 4 hours before it starts. The previous setting comes back daily, unless someone changed it meanwhile.
- **Chart or table, section by section.** Daily water, electricity, gas, pool pump electricity and each
  heating/cooling system have a Chart / Table switch on the section itself, remembered per section. It replaces
  the page-wide Show table button.
- **Sort into rooms.** The proposal suggests a room for each device
  from its name: an existing room when its name appears ("Kitchen speaker" goes to Kitchen), otherwise the usual
  room for words like island, porch or vanity, or the obvious place for a pool pump or sprinklers. Rooms that
  don't exist yet are marked new and created on apply. Every row can be unticked or given another room first;
  devices nothing points to are listed, not guessed.
- **Ask Home is a full screen, not a small pop-up.** On a phone it fills the screen; on a laptop it's a
  panel on the right, so the page stays in view. The message box stays at the bottom,
  grows with what you type, and Enter sends (Shift+Enter for a new line). Suggestions are cards, replies show
  lists and bold, and a typing indicator shows while it thinks. The model picker and New sit in the header.
- **Laptop layout.** From 1024 px wide the tabs become a sidebar and content widens to 1240 px. Home's
  readings wrap instead of scrolling sideways and the tiles use more columns. Each Insights summary sits beside its
  "What to do", and More's groups flow into two or three columns.
- **Home tiles are consistent.** Every device tile is the same height with one type scale (name, value, detail),
  however long the name is; "46 %" reads "46%".
- **Water: sprinklers are read from the meter.** The share used to count only zones whose gallons per minute
  were known, and only runs the hub had recorded, so it could show 1% when most water went to the lawn. Now
  hours of the day that jump far above their usual use on several days count as watering (with the hour before
  and after when a program spans two), even without a recorded run. The summary says when the meter shows
  watering. Replayed program runs longer than 3 hours are ignored as misreads.
- **Pool: priming isn't a fault.** The pump reports when it changes speed, which is when it primes (full speed, no
  flow for a few minutes), so hourly readings caught it often. A priming reading now counts for 5 minutes and the
  rest of the hour at the flow the pump settles into; the "full speed with no flow" warning is gone, and how often
  it primes is shown as evidence.
- **Pool**: Pentair reports about hourly while nobody watches, and each reading counted for only 5 minutes, so run
  time, gallons and cost came out far too low. A reading now counts until the next while the pump runs.
- Gas readings Atmos reports that no house could burn in a day (a meter swap or reset) are left out of every figure.

## v0.6.0 — Everything in Home Assistant on the hub; Energy dashboard; Atmos gas insights

### Added
- **Every Home Assistant device shows on the hub**, from every integration, not just the brands that moved:
  Sony Bravia, Samsung, Android TV, Apple TV, Chromecast and Nest speakers and displays, WiiM, DLNA, HomeKit, Matter…
  - TVs and speakers: on/off, volume, mute, play/pause and their **inputs and apps**.
  - Each device's other Home Assistant entities show on it: sensors and binary sensors as **readings** (battery,
    power, motion, ink levels, internet speed…), and selects, numbers, buttons and remotes as **controls**.
  - Devices with only sensors (the printer, the router, Home Assistant's backup) show as sensor devices.
  - Brands the hub reads itself (Rain Bird, LG ThinQ, Govee, Dyson, Pentair, Ring, Nest, Lennox) aren't shown
    twice. Hue rooms and zones, settings toggles, and Home Assistant's own system entities (sun, zones, people,
    text-to-speech, the shopping list) aren't devices.
  - Controls only reach entities of the same device, and never a lock.
- **Home Assistant Energy dashboard:** the hub sends its electricity (Smart Meter Texas, 15-minute) and water
  (My Water Advisor, hourly) history to Home Assistant every hour as long-term statistics, `smarthome:electricity`
  and `smarthome:water`, and sets them as the dashboard's grid and water sources if none are set. Home Assistant
  doesn't read the meters again (Smart Meter Texas allows about two reads an hour). Settings → Home Assistant
  shows when it last sent, with **Send now**.
- **Electricity cost in the Energy dashboard**, from your TXU bills: each 15-minute reading priced with the bill
  that covers its day (energy plus delivery in paid hours, delivery only in the free-night window, fees, taxes and
  the base charge), sent as `smarthome:electricity_cost`. Over the last three bills it comes within about 3% of what
  TXU charged; a newly imported bill reprices its period.

- **Atmos Energy gas, read by the hub itself** (Settings → Atmos Energy gas). Daily gas for about two years back,
  independent of Home Assistant. The sign-in and download follow the community integration ha-atmos-energy-sensor
  (MIT, credited in the code). Insights → **Gas**:
  - always-on gas (water heater, stove, dryer) separated from heating;
  - heating per degree of cold, and recent days against what the weather explains;
  - CCF per hour of furnace heating, from the thermostats' run time, and whether it's creeping up;
  - the same weeks last year, weather-adjusted.

### Changed
- Home Assistant's copy of a brand is hidden only while the hub reads that brand itself; if the hub's own
  connection isn't set up, Home Assistant's devices for it show.
- Removed the libraries of the connectors dropped in v0.5.0 (python-kasa, soco, aiowebostv, deebot-client,
  pyschlage, tinytuya, zeroconf). New: xlrd, for Atmos's spreadsheet.
- Community integrations (Lennox S30, Dyson Local, Govee cloud) come from Home Assistant's built-in **Marketplace**
  (Settings → Marketplace). HACS doesn't run on Home Assistant 2026.11 and newer.

## v0.5.0 — Home Assistant runs the devices; replica hubs on two Macs

### Changed
- **Hue, Kasa, Sonos and Schlage now come only from Home Assistant**, as do LG TV, Ecovacs and Smart Life. The hub's
  own connectors for them are removed (about 2,000 lines), so each device has one connection, not two.
  Insights, Ask Home, rooms and hub schedules keep working with the Home Assistant devices.
- When a device's id changes (`kasa:…` → `ha:switch.…`), the hub carries over its room, the watts you entered and
  any hub schedules for it, matched by name. Past history stays and still lines up by name.
- Devices without a hub room go into a room named after their Home Assistant area.
- Hue scenes come from Home Assistant (dynamic scenes included).
- Hub schedules run at set times; for sunrise and sunset, use a Home Assistant automation.

### Added
- **Replica hubs:** run the hub on two (or more) Macs that keep each other in step (Settings → Replica hubs).
  Each Mac has a full copy of the data and answers the app on its own; one Mac, the leader, runs the schedules,
  sprinkler programs, backup and data collection, and the other takes over by itself if it stops. A Tailscale
  Service can put both behind one address. See README → Replica hubs.
- **Set up in Home Assistant**, per brand, in Settings → Home Assistant → Move to Home Assistant. The hub runs Home
  Assistant's own setup for that integration and shows its questions, help text, errors and QR codes in the hub.
  Brands Home Assistant has already found on the network (Hue, Sonos, Kasa, LG TV, Govee) are one tap: *Add to Home
  Assistant*. Sign-ins typed there go straight to Home Assistant; the hub doesn't keep or log them.
- Each brand shows what's already set up in Home Assistant (and whether it loaded), and which ones still need
  HACS first (Lennox S30, Dyson Local).
- **Admin → Home Assistant:** start, stop and restart Home Assistant. Restart restarts Home Assistant itself (about a
  minute). Stop shuts it down cleanly and powers its UTM virtual machine off. Start boots the machine. If several
  UTM machines are named "Home Assistant", the running one is used, or the one you pick.

### Kept in the hub
- Rain Bird (watering insights edit its programs and log its runs) and LG ThinQ (the washer and dryer's
  running state feeds the electricity insights). Both are also in Home Assistant.
- Ring, Nest, Lennox, Dyson, Govee's cloud devices, Pentair, Smart Meter Texas and My Water Advisor, until each
  has been set up in Home Assistant.

### Fixed
- Devices from an integration added while the hub is running are matched to their brand straight away (the hub
  re-reads Home Assistant's device lists when they change), instead of after a restart.
- Home Assistant's Hue rooms and zones, and settings toggles such as a plug's LED or Sonos crossfade, are no longer
  shown as devices. They would have shown every bulb twice and counted its power twice.

## v0.3.0 — Sonos alarms and favorites

### Added
- **Sonos alarms on the speakers.** A schedule that turns a Sonos speaker on at a set time is saved as a Sonos
  alarm (Sonos chime, plays for an hour, at the volume you set), so it runs even when the Mac is off. Alarms made in
  the Sonos app show up in Schedules and can be switched on or off or deleted. Turn-off and sunrise/sunset speaker
  schedules still run in the hub.
- **Play a Sonos favorite** from the speaker's panel.

### Changed
- A room's *All on* no longer starts the speakers playing; *All off* still pauses them.

## v0.2.0 — Local AI, DeepLens camera, Home Assistant groundwork

### Highlights
- **Local AI on your own Macs.** Settings → Local AI adds Macs running Ollama, each with a role: *Quick* (answers
  Ask Home) or *Background* (takes queued work). Ask Home uses the local model for everyday commands by default,
  and moves to the next Mac with the same model if one doesn't answer.
- **AI job queue** (Admin → AI jobs) with three priorities: *now*, *soon* and *when idle*. Idle-time work waits
  until nothing more urgent is running, the hub isn't collecting history, and, on the quick Mac, nobody is using
  the app. One job per Mac; work from a Mac that drops off moves to another.
- **DeepLens as a motion camera.** `deeplens/hubcam.py` runs on the camera and spots motion there. The hub keeps
  each snapshot for 7 days and asks the local AI whether it shows a person, vehicle, animal or package.
  Settings → Camera shows the live picture and the events.
- **Admin → Data:** every stored table as a grid (sort, filter, group with sums and averages, hide columns, CSV
  export), and a check that tonight's backup is complete and opens with this Mac's key.

### Added
- Find Macs running Ollama on the tailnet and, optionally, the home network.
- Install Ollama on the hub's Mac from Settings (signature- and notarisation-checked) and download models onto
  any Mac with progress.
- Home Assistant connection and the "Move to Home Assistant" checklist for moving each brand's control to HA.
- Nest: live thermostat events through Google Pub/Sub.
- `scripts/install-deeplens.sh` to install the camera program as a service on the DeepLens.
- **Admin → Update shows releases:** each version's notes, which one the Mac runs and which are newer, and
  *Install vX and restart* (or go back to an older one). Branches are still there for changes before a release.
- Every merge into `main` is tagged and published as a GitHub Release with its notes from this file.

### Changed
- After the hub was off, history collection catches up from where the stored water and electricity data stops
  (up to 90 days), not a fixed 4 weeks.
- A missed nightly backup runs as soon as the hub is back, rather than waiting for 3:30 AM; Admin warns when there
  has been no good backup for more than a day.

### Fixed
- Intel Macs: `webauthn`, `cbor2` and `cryptography` are held at versions with Intel builds, so installing no
  longer needs a Rust compiler. Apple-silicon Macs still get the newest versions. Same code, same branch.
- Google sign-in works on python.org's macOS Python without running "Install Certificates" (uses certifi).

### Upgrade notes
- `pip install -r requirements.txt` adds `certifi`.
- Nothing changes for existing data; new tables are created on start.

## v0.1.0 — The hub (first merge to main, 26 Nov 2026)

### Highlights
- **One app for the whole home**, served by a hub on the Mac and reached over Tailscale, with Google sign-in and
  Face ID passkeys.
- **Ask Home:** a chat that controls the home and tidies names and schedules, on Gemini (free tier), Claude or
  OpenAI, with models chosen per task.
- **Insights:** watering (weather, smart programs, zone photos, flow tests), electricity (15-minute meter data,
  per-device watts, always-on load, time-of-use and bill reconciliation), heating and cooling run time and cost,
  and pool pump health.

### Added
- Devices: Kasa, Hue, Sonos, LG webOS TV and ThinQ laundry, Govee, Dyson, Ecovacs, Pentair Home, Schlage Encode
  (with unlock safety rules), Rain Bird (with schedule editing), Ring, Nest, Lennox iComfort, Smart Life blinds.
- Utilities: TXU through Smart Meter Texas, McKinney water through My Water Advisor, TXU bills.
- Hub-run schedules and scenes.
- Encrypted nightly backups to your own S3 bucket.
- Admin: telemetry, log tail, update with branch switching, restart, CPU profiler, MCP clients.
- MCP server at `/mcp` and a Claude Desktop extension.
- Runs as a launchd login service (`scripts/install-service.sh`); iPhone app sign-in handoff.

### Changed
- Work follows use: when nobody is using the app, the hub does only what insights need.
- Numbers shown in natural units everywhere.
