# Getting a change from the workstation to the rig

This is how a change travels from the development PC to the brewing rig, written so you
can do it without an AI. WORKSTATION.md says how the PC is set up; REBUILD-THE-RIG.md
says what the rig is.

## Words used here

- **The rig update page**: `rig-update.html` in the private bench
  (`C:\src\personal\cbpi-testbench\rig-update.html`). Step-by-step commands to run on the
  Pi, generated from the repositories by `build_rig_page.py`, never typed by hand.
- **Rev**: the page's revision number. It goes up by one every time the page is built.
  Rev 73, built on 4 Dec 2026, is the newest; it waits for the owner's approval before the
  rig side gets it. The rig runs rev 72, published on 26 Nov 2026: rev 71 went on that
  evening, and rev 72's web interface and BrewScribe dev61 later the same night. Rev 70
  was never installed.
- **Version**: each package's own number. The forks of other people's plugins add
  `.postN` to the original's number (`0.0.9.post9`), so the original number stays theirs.
  The owner's own boilpower plugin numbers its releases the same way (`0.0.3.post12`).
  BrewScribe uses `0.1.0.devN`. The web
  interface's source spells its number `0.5.1.a3.post25`; pip shows it as
  `0.5.1a3.post25`. Every change that reaches the rig needs a new version: pipx skips a
  package whose version hasn't moved, and the bench's `test_plugin_versions.py` fails
  when code changed without one.
- **Rig-followed branches**: the branches the rig installs from, on GitHub:

  | Repository | Branch |
  |---|---|
  | craftbeerpi4 | `master` |
  | craftbeerpi4-ui | `main` |
  | cbpi4-PIDHerms | `main` |
  | cbpi4-boilpower | `master` |
  | cbpi4-PIDBoil | `main` |
  | cbpi4-PID_AutoTune | `main` |
  | cbpi4_BrewStart | the branch ending `/wall-clock-and-i18n` |
  | cbpi4-BrewScribe | `main` (Porter moves it); the page installs its version's tag, such as `v0.1.0.dev68` |
  | cbpi4-PushOver | `phone-alerts`, on the rig's pages from rev 70 |

  Pushing one of these is what makes a change reachable by the rig. Nothing else on GitHub
  matters to the rig. Branches named `backup/...` are only copies.

## The rule

The rig is updated only after a change has been tried on the simulators, and only when the
owner says so. The simulators always run the newest work; the rig is usually several
builds behind. That is on purpose.

## 1. Before publishing

1. The change is committed, with its new version.
2. Its tests pass, run one at a time under the bench lock (WORKSTATION.md, part 8),
   including every walk (`test_e2e_*`) through the behaviour that changed.
3. A test that fails right after a change the owner asked for is first a stale test: fix
   the test to act as the owner now would (press NEXT, answer the new question), in the
   same change.
4. Each new test has a negative control that it catches.
5. It is installed on both simulators (`restart-sims.ps1`, then start them and run
   `verify-sims.py`: WORKSTATION.md, part 7) and the owner has tried it there.
6. The owner says publish.

## 2. Publish

1. Push each rig-followed branch that has something new. From your own terminal (or an AI
   shell cleared as in WORKSTATION.md, part 11):

   ```powershell
   git -C C:\src\personal\craftbeerpi4 push fork master
   git -C C:\src\personal\craftbeerpi4-ui push fork main
   git -C C:\src\personal\_cbpi_plugins\cbpi4-PIDHerms push fork main
   git -C C:\src\personal\_cbpi_plugins\cbpi4-boilpower push origin master
   git -C C:\src\personal\_cbpi_plugins\cbpi4-PIDBoil push fork main
   git -C C:\src\personal\_cbpi_plugins\cbpi4-PID_AutoTune push fork main
   git -C C:\src\personal\_cbpi_plugins\cbpi4_BrewStart push fork HEAD
   git -C C:\src\personal\_cbpi_plugins\cbpi4-PushOver push fork phone-alerts
   ```

   The BrewStart line pushes the branch that folder has checked out: check it is the one
   ending `/wall-clock-and-i18n` first (`git -C ... branch --show-current`).

   If a branch holds commits that aren't ready for the rig, push only up to the last one
   that is: `git push fork <commit>:master`. The page is built from what your local folder
   has checked out, so build it from that same commit (an AI can do this with a separate
   worktree; by hand, check that commit out first).

2. Build the page, in the bench:

   ```powershell
   cd C:\src\personal\cbpi-testbench
   & C:\src\personal\craftbeerpi4\.venv\Scripts\python.exe build_rig_page.py
   ```

   It prints `wrote ...rig-update.html (rev NN)`, writes `recommended-versions.txt`, and
   lists each package with its branch, its version, and how many commits are unpushed.
   Every line must say `0 unpushed` and none `DIRTY`. Read the page in a browser before
   going on. Every install line names a commit: `PINS`, near the top of
   `build_rig_page.py`, holds each package's, and the page reads each version at its
   commit, so set them to the commits tried on the simulators. The page's words about
   what changed come from constants near the top of
   `build_rig_page.py` (`RIG_INSTALL`, `LABELS_SINCE`, `LANDED`, the BrewScribe notes):
   update them when they no longer describe the rig.

3. Run the page's own tests: `test_rig_page_*.py`, `test_rig_check_recommended.py` and
   `test_setup_guide.py`, through `run_suite.py`.

4. Commit and push the bench. The rig side reads the page from the bench on GitHub:

   ```powershell
   git -C C:\src\personal\cbpi-testbench add rig-update.html recommended-versions.txt rig-page-rev.json build_rig_page.py
   git -C C:\src\personal\cbpi-testbench commit -m "Rig update page rev NN: <what it brings>"
   git -C C:\src\personal\cbpi-testbench push origin master
   ```

5. Tell the rig side, in `cbpi-rig-comms`:

   ```powershell
   cd C:\src\personal\cbpi-testbench
   & C:\src\personal\craftbeerpi4\.venv\Scripts\python.exe announce_versions.py
   cd C:\src\personal\cbpi-rig-comms
   .\say.ps1 workstation "<a note: what the update brings, what to check, what to report>"
   ```

   `announce_versions.py` posts the versions block from `recommended-versions.txt`
   (`--dry-run` shows it first). Past notes, as examples: `coordination\release\gauge-note-rev69.md`
   in the bench.

6. Update the files in this `setup` folder: CHECK.md.

**Not tested end to end** while writing this; nothing was published. Sources: the plan for
rev 70 in the coordinator's checkpoint 62, `build_rig_page.py`'s `main()`,
`announce_versions.py`'s description, and the rev 69 notes.

## 3. What the rig does with it

On the rig side, someone (the rig-side AI, Gauge, with the owner at the rig, or the owner
alone over SSH) pulls the bench, opens `rig-update.html`, checks its title says the new
rev, and follows it on the Pi. In short:

1. Back up the settings folder, and record the installed packages.
2. Switch everything off, stop the service, and make sure it stopped.
3. Check the service's stop-and-restart add-on is in place.
4. `pipx upgrade cbpi4`, then `pipx inject cbpi4 --force <url>` for each plugin. Never
   `pipx install --force` for an update: it deletes every plugin.
5. Check the new files are the ones installed (a list of lines that must all print `True`).
6. Start the service, hard-refresh the browser, check every actor is off and the clock is
   trusted.
7. Check the plugins registered.
8. Check each kettle's logic and settings.
9. Check the settings that change how it brews.
10. Supervised acceptance with water, with the owner at the rig (step 11).
11. BrewScribe last, in a step of its own (step 11b).

Then the rig side reports in `cbpi-rig-comms`, `rig/<date>.md`, and runs
`rig_check.py --recommended`, which should find 0 problems.

The rig update page is the authority. If anything here disagrees with it, the page wins.

## 4. Going back

**The project's rule is not to go back.** The rig only moves forward: if something is
wrong after an update, report it, fix it in the fork, try the fix on the simulators, and
publish a new rev. Undoing a change works the same way: revert it in the fork and publish.
BrewScribe alone can be taken off without touching the rest (the page's step 11b says how);
its data stays.

The rig update page's step 12 says so ("Do not reinstall an older version"), and it has
been the owner's rule since October. Every fix is checked on the simulators before the rig
gets it, so a fix forward is the tested path; a step back to older code is not.

If the owner decides the rig must go back before a brew day anyway, that is his call. The
way would be:

1. Find each package's commit for the rev to go back to. Commit messages name the version,
   at the start or in brackets at the end, so for example
   `git -C C:\src\personal\craftbeerpi4 log --oneline fork/master | Select-String -SimpleMatch "4.7.7.post48"`.
   The web interface's is the commit whose message starts `Build 0.5.1.a3.post25`.
2. On the Pi, with everything off and the service stopped, install those commits in the
   same pipx way: `pipx install --force git+https://github.com/sbkivitz/craftbeerpi4.git@<commit>`,
   then each plugin with `pipx inject cbpi4 --force git+<url>@<commit>`.
3. Restore the settings backup taken before the update (REBUILD-THE-RIG.md, part 6.3).
4. Do the page's checks again (steps 5 to 7) and the acceptance test.

**Not tested.** Nobody has rolled the rig back.

## 5. Release history

| Rev | Date | What it brought | On the rig? |
|---|---|---|---|
| 65 | 10 Nov 2026 | core 4.7.7.post34, web interface post12: boil power, the 25% power fix | Superseded |
| 66 | 13 Nov | core post37, web interface post13: the sparge step, missing-target warning | Not installed; replaced |
| 67 | 16 Nov | core post40, web interface post14, PIDHerms post8, BoilPower post11: kettle settings files, boil additions warning, HLT pump off at recipe end | Not installed; replaced |
| 68 | 18 Nov | core post47, web interface post24, PIDBoil post4, PIDHerms post9, BoilPower post12, AutoTune post4: Hardware page, timers kept through a restart, pre-brew check, empty-setting defaults | Not installed; replaced |
| 69 | 19 Nov | core post48, web interface post25, PIDBoil post5, AutoTune post6, BrewStart 1.2.0.post7, BrewScribe dev48 (new on the rig) | Installed 21–22 Nov. The water test (step 11) was put off by the owner and hasn't been done |
| 70 | 25 Nov | core post86, web interface post69, PIDHerms post10, BoilPower post14, BrewStart 1.3.0.post8, phone alerts 0.0.10.post3 (new on the rig), BrewScribe dev60; every install line at a commit; BrewStart's Start at fault fixed. A first rev 70, prepared on 22 Nov, was never published | Posted to the rig side on 25 Nov; not reported installed. Replaced by rev 71 |
| 71 | 26 Nov | core post95, web interface post80, PIDHerms post12, BrewStart 1.3.0.post11, phone alerts 0.0.10.post4, BrewScribe dev61: no pump starts by itself, BeerSmith's strike drives BrewStart and MashIn, the strike water card, MashIn's row says HEATING while it heats to its pre-heat, liquid levels, typed figures warn and never refuse | Installed 26 Nov, but for BrewScribe dev61, left at dev48 until the owner approved it with rev 72. Its post80 web interface was stamped post79, built before its version was raised. The water test (step 11) put off again |
| 72 | 26 Nov | rev 71 with web interface post81 (post80 built again with its own stamp; the HLT's liquid level after the strike water moves is CraftBeerPi's own figure) and BrewScribe dev61, approved by the owner without step 11's powered tests; step 4 checks the web interface's stamp | Installed 26 Nov, after a backup of BrewScribe's data; the rig's versions match the page. The water test (step 11) still not done |
| 73 | 8 Dec 2026 | core post116, web interface post101, PIDHerms post22, BrewStart 1.3.0.post19, BoilPower post15, phone alerts 0.0.10.post6 (installed before the server), BrewScribe dev68: `WATER_LEVEL_WARNINGS`, No on the rig; Heat strike water first in every recipe on a HERMS (`AddStrikeWaterStep`), and in the Recipe Book's recipes once, after a copy of the book, with the HLT element's power from `strike_plant.json` where no BrewStart gives it; no strike water card, the recipe's figures on Heat strike water's and MashIn's rows; the strike water heated a little under the strike (GET /step2/strike's `cut`) in place of a jug, so the HLT must hold the water Brew Day shows, and Brew Day's AFTER MALT line; MashIn's pre-heat taking off only the tun steel the moved water warms, and ADD THE MALT NOW; the grain line with RAISE or LOWER HLT TARGET, only over 0.5 °F over or 2 °F under; PIDHerms's `Rest_DeltaTemp`, the rest held 0.45 °F under by the probe, gentler climbs and the pre-heat held for a slow probe; the mash tun's two probes (`probe_at`, `info_sensor`, SWAP), the owner's new tun-outlet probe in as info-only and checked against a reference thermometer (step 11 item 16); SIMULATOR in place of SPEED; the SG box starting at 1.0; two recipes compared side by side; the timers CraftBeerPi brought back after a power cut; a timer's alarm "15:00 timer done" and the mash pH reminder in fewer words, phone alerts 0.0.10.post5 knowing both and installed before the server; the screens told whether BrewScribe loaded (GET /system/'s `brewscribe`); Heat strike water without the element's power waiting for it, Brew Day saying where to give it (BrewStart 1.3.0.post16); the Mash Tun's HLT gains 20 / 0.01 / 0; the tun-outlet probe checked, then AUTO on it and a heat test with water; the strike water heated 0.65 of the way under the strike (core post109; Goldilocks' 163.7 °F strike with 17.7 gal in the HLT heats to 159.8 °F), and PIDHerms 0.0.9.post17 holding a rest 0.25 °F under by a checked probe; the HLT's own PIDBoil I 0.008 in place of 0.004167, so sparge water settles within the 0.5 °F BrewStart needs (0.46 °F under 168 °F, where it settled 0.63 under); at mash-out the HLT 8 °F above the target, so the mash may go up to 2 °F over, as the owner allowed (PIDHerms 0.0.9.post18); shorter messages, the longer ones as short lists one item a line in the title bar and LOG, which the phone alerts keep (core post110 and post113, web interface post97 to post100, BrewStart 1.3.0.post17, BoilPower post15, phone alerts 0.0.10.post6); Heat strike water with no time, or one already past, heating as soon as its step starts, with no error (BrewStart 1.3.0.post18 and post19, core post112 and BrewStart post19 installed together); the Recipe Book's BrewStart times cleared once and MashIn's old malt words replaced, the book kept first as `recipes-before-<date>` and a notice once (core post111); "Check the HLT pump" only for a BrewStart that waits for its time (core post112); on Brew Day, with no time, Heat strike water's row saying "heats when the step starts", and with a time still to come START NOW, held (its small line "heats immediately"), starting the brew and heating at once (POST /step2/start `heat_now`, core post111); HEAT NOW, held, in the recipe column whenever BrewStart neither heats nor asks; OK on BrewStart's "ready later than you set" notice and on its question that it didn't heat by itself; CLEAR TIME beside a saved time on Brew Steps, with UNDO; `AddStrikeWaterStep`'s help in the new words (web interface post98); every title-bar message, one line or a list, centred in one fixed box from 1024 px up (buttons at top right, fading the brewery's name or CONNECTED when reached, stacked date padding fix for 1180×860, numbers keeping their units, a phone list's lead under its title), step names clear of their state, START's small line always "hold to start", step 1 box leading with HLT HEATS TO (three rows) and RAISE/LOWER HLT TARGET keeping white text clear on hover, darker hover blue on current BrewStart and mash water rows, and boil power fitting on screen at 1180×820 (web interface post99 and post100); shared-heater auto-handoff in `KettleController.start()` stopping any other running kettle sharing the HLT element (core post114); merge-only backfill of missing `rest_c`/`equip_adjust` from kept BeerXML sidecars without overwriting manual edits and stopping MashIn's uncut strike fallback (core post115); MashIn skipping coil reheat once Heat strike water heated the strike water, immediately asking for the malt with `grain_present=True`, wort pump held off and target at the mash rest, while skipped-cold strike steps heat to the rest (core post116); PIDHerms holding the HLT warm while the wort pump is stopped, strictly capped at `<= target_temp` once grain is in so static wort in the coil is not overheated and the mash does not overshoot when the pump starts (PIDHerms 0.0.9.post19 to post22); HLT volume clamped `>= 0`, stale step 1 grain line hidden once step 1 is DONE or MashIn starts, and chart `HEAT TO` / `REST` goal labels kept clear of step-number badges (web interface post101) | Published 8 Dec; ready for the rig side. The water test (step 11) still not done |
| 74 | 10 Dec 2026 | rev 73 plus core post117 (crashed `CBPiKettleLogic` clears `AUTO`, switches off the heater, notifies the brewer, and never blocks `stop()`/`toggle()`), core post118 (`step_id` on kept step prompts + `first-wort`/`whirlpool-hops` kinds), `cbpi4-PIDBoil` 0.0.9.post6 (monotonic elapsed time in `PIDArduino` and boil-plateau detection so backward NTP clock steps cannot hold stale 100% power), and web interface post102 (boil/first-wort additions `RECORD` box with silent 404 fallback, sparge water subtraction wording `"Sparge water: 12.00 − 3.00 = 9.00 gal."` / `SAVE SPARGE WATER`, and backward clock-reset / reconnect `strike` cache fix); BrewScribe repo made public (no GitHub token needed on the Pi), Step 11b held for `v0.1.0.dev70` | Published 10 Dec; replaced by rev 75 once `v0.1.0.dev70` landed |
| 75 | 10 Dec 2026 | rev 74 plus `cbpi4-BrewScribe` `0.1.0.dev70` (`v0.1.0.dev70`, `f03104a5`): `0.1.0.dev69` network-first service-worker refresh, amber Finish button, and clock-step report graph fix, plus `GET/POST /brewscribe/api/brew-day/additions` so Brew Day's boil, first-wort, and whirlpool addition alerts record actual ingredients, amounts, units, and optional hop alpha acid directly into BrewScribe (`SAVE` logs; `OK` dismisses without logging) | Installed 11 Dec on the rebuilt SSD Pi (`rig_check` 0 problems; supervised Step 11 water acceptance still pending) |
| 76 | 14 Dec 2026 | rev 75 plus `cbpi4` `4.7.7.post119` (`52df406f`): centralizes recipe import fixers into `ImportAssist` (`cbpi/controller/import_assist.py`), extends `AddMashOutStep` to insert `Mash Out` (`168 °F`, `10 min`) before `Boil Step` when a mash recipe has no sparge step, and adds `AddSpargeStep` (adds `Sparge` on HLT when mash water < boil volume; warns without adding `Sparge` on full-volume BIAB files) | Superseded by rev 77 before installation |
| 77 | 15 Dec 2026 | rev 76 plus `cbpi4` `4.7.7.post120` (`f2153d6f`): `SensorLogTargetCSV` buffers CSV rows in memory and offloads only disk flushes to a dedicated single-thread worker instead of submitting every sensor reading to the shared default threadpool | Superseded by rev 78 before installation |
| 78 | 16 Dec 2026 | rev 77 plus `cbpi4` `4.7.7.post121` (`78c8eb2a`) and `cbpi4gui` `0.5.1.a3.post105` (`5b717843`): opt-in Recipe Book converter for full-volume no-sparge BIAB recipes to 3-vessel fly sparge (`POST /recipe/{name}/convert-fly-sparge` with `1.25 / 1.5 / 1.75 qt/lb`, live water split + raised strike preview, `SAVE COPY` or `CONVERT HERE`), plus amber `LOAD AGAIN` (`updates Brew Day`) button on Recipe Book rows, Import result rows, and the scrollable recipe column notice whenever a recipe in the book is newer than an idle copy on Brew Day | Superseded by rev 79 before installation |
| 79 | 16 Dec 2026 | rev 78 plus `cbpi4-BrewScribe` `0.1.0.dev71` (`v0.1.0.dev71`, `fd0a3a30`), `cbpi4gui` `0.5.1.a3.post106` (`47849f53`), and `cbpi4-PIDHerms` `0.0.9.post23` (`cc2a31aa`): instant pre-boil gravity fix card on Brew Day (projected OG + dilution water, extra boil time, or DME advice), live Brew Day `Est. finish` time in the recipe header, inline Brew Day `RECORD` pop-ups for water salts/acid (`strike_water`) and end-of-chill yeast pitch with pitch temp (`transfer`), distinct gentle chime for informational reading reminders vs alarm burst for urgent alerts with an `ALL ALERTS` / `URGENT ONLY` mute toggle beside `SOUND`, and optional 3-probe HERMS flow-stall watch + return-wort climb cap in `PIDHerms` | Superseded by rev 80 before installation |
| 80 | 16 Dec 2026 | rev 79 plus `cbpi4-BrewScribe` `0.1.0.dev72` (`v0.1.0.dev72`, `062f7278`) and `cbpi4gui` `0.5.1.a3.post107` (`f46fe40d`): any water salts/acid held back (unchecked) on `Record strike water` (`HLT`) automatically carry over into Brew Day's `Check mash pH` (`Mash Tun`) recording box so mash-tun dosing on smaller batches stays inline | Published 16 Dec; queued on Gauge's next-visit rig update list |

Before rev 65 the rig's last install was on 11 Oct (core 4.7.7.post1). The bench's git log
for `rig-update.html` has every rev.
