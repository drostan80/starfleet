# Changelog

Newest first. One plain-language line per change; written by hand for every release and shown on the
Settings page (parsed by `src/lcars/changelog.py`: a `## vX.Y.Z — date` heading, then `- ` lines).

## v0.4.81 — 2027-01-02

- Reviews has a Badges tab: badges two weeks old, to keep for good. Click what is wrong, keep the rest; the menu reminds you once a week.
- Badges you keep never change by themselves, and stay when the details behind them expire.
- Does the Dog Die is asked once about every finished title, after all the others.
- Finished anime is looked up again after six months, a few an hour, for badges and places; every four weeks for the places of those that have some.
- The refresh button of a show also looks up its real places.
- Slow answers from Does the Dog Die no longer hold up the site.

## v0.4.80 — 2027-01-02

- The hourly look-up of real places did not run by itself.

## v0.4.79 — 2027-01-02

- Badges for anime also use Does the Dog Die, beside AniList and MAL: flashing lights, and more precise reasons where people voted.
- Badges and places fill in for the shows airing now first.

## v0.4.78 — 2027-01-02

- Real places: under the synopsis, a button opens a map and a list. For anime, the spots fans found, with the episode and usually a
  picture; for films and TV, where they were filmed. Those of episodes you have not watched wait until you ask.
- Stats: "Places you have seen", a world map of everything you watched, at the bottom. Anime places fill in over about three days.
- Placeholder episodes whose air time had changed could not be removed when TheTVDB dropped or replaced them.
- Badges set by hand follow when two shows are merged, and are part of the export.

## v0.4.77 — 2027-01-02

- Badges: small icons for what is in a show or film (sexual violence, porn, full gore, psychological, erotic, nudity, violence, ecchi,
  flashing lights), its mood (a sad or a happy mask), something after the credits, and the Bechdel test. On the show page and in
  Spotlight; a click gives the name and the reasons, possible spoilers hidden until you tap. They fill in over about three days.
- Badges can be corrected: "+" adds one, "Not right: take it off" removes one. What you choose stays.
- Spotlight's column shows up to three of them, and "…" when the details have more warnings.
- mpv: Tab skips the intro or the outro, for anime whose times are known. Install the mpv helper again from Settings to get it.
- Settings: Attribution, at the end, says where the data comes from.

## v0.4.76 — 2027-01-01

- The app's offline page sums up what is on the device: episodes and films to watch, how long they last, the space used and left.
- List, "Individual seasons — waiting for TVDB": each entry has a link that searches TheTVDB for its show.
- Spotlight: showing or hiding watched episodes keeps the column on today; it jumped to the end.
- Spotlight: "Next to watch" and "Today" are always in view, on a tablet or phone under the menu, and bring the episode they pick into view.

## v0.4.75 — 2027-01-01

- Running times wherever a show or film is described: the show page (each episode too), Spotlight, the Calendar cards, the List's
  details, Downloads, Add and Discover. A show without a length of its own uses the usual length of its episodes.
- Downloads, in the app: what there is to watch and how long it lasts, the space used and left, and whether the covers are saved.
- Android app 1.3 (to install once): a new offline page, one card per show with the next episode, its length and how many more there
  are. A tap on the cover slides out the synopsis, the year, the length and every episode. It goes on where you stopped, offers the
  next episode, asks for a score when a season or film is finished (sent later, after the watched marks), and deletes what you choose.
- Changes to the offline page's look now come with the server: no new app to install for those.
- A downloaded show or film without a synopsis gets one looked up.

## v0.4.74 — 2027-01-01

- Stats, Activity: click a day to see what was watched and when. A click outside, or Escape, closes it.
- A watch's date and time can be corrected there, or on the List page's table by a click on "Last watched". When it is the first or
  last episode of a season (or a film), the start or finish date follows here, on AniList and on MAL.
- MAL now gets the start and finish dates, as AniList did, and both get the day it was at home.
- A day on which old seasons were marked watched keeps its real watches: 28 December was missing. A season ticked in one go no
  longer counts as "last watched".
- Android app 1.2 (to install once): without a connection it opens on what is on the phone, with covers, to play and to mark
  watched. Marks keep their time and go out by themselves once there is a connection, mobile data included. Also with a long press
  on the app's icon: On this phone.
- Android app: an episode played to its very end in VLC counts as watched; the newest VLC no longer said how far it got.
- A film watched offline is finished on the day it was watched, not the day the app was back online.

## v0.4.73 — 2026-12-31

- Add page, Discover and Everything: "Open in Starfleet" is also on what TheTVDB does not have yet. It has no page of its own, so
  the link opens the individual seasons on the List page.

## v0.4.72 — 2026-12-31

- List: sort by the date a show was added to Starfleet (Recently added, Added longest ago), and a "Latest adds" view. With
  Seasons on, a new season of an old show counts from the day that season was added.
- Calendar, Month view: buttons for the month before and the month after at the bottom of the page.
- Spotlight: the days' headings have a colour of their own; today keeps its different one.

## v0.4.71 — 2026-12-30

- Calendar views load faster: each show's details are sent once, not again with every episode.
- Spotlight shows the three weeks before and after today first and reads the rest behind them; coming back to it is instant.
- Add page: a season no longer waits for the TheTVDB icons; they are put on a moment later.
- Add page: bigger search cards: the cover and the text in two boxes of the same size.

## v0.4.70 — 2026-12-30
- Spotlight: the list is set apart by day, with today always in it, and it opens on today, in the middle. The button that said Now
  says Today and brings it back; Next to watch is as before.
- Add page: a search result shows its cover and where it was found (TheTVDB or TMDB, and through Sonarr or Radarr), with a link to
  its page there.
- Add page: once a show is in Starfleet, its card has a link to its page: in the search, the seasons and Discover.

## v0.4.69 — 2026-12-30
- Dropping or skipping a show, or skipping a season, takes its planned seasons off AniList and MAL too. They stayed there as
  planned. A season with an episode watched or a score is left on the lists.
- Sync no longer calls it a difference when MAL shows a dropped or watching show as planned before it airs: MAL allows nothing else
  until then.
- No more review when AniList or MAL counts a finished season's episodes differently.

## v0.4.68 — 2026-12-30
- mpv helper 2.0, installed from Settings, mpv Helper: copy one line, paste it in a terminal (Linux). Run it again to update.
- ▶ plays the file straight from the network share when this computer has it connected, else it streams as before. The share is
  found by itself; one that does not answer within 2 seconds is left aside.
- The helper answers only this computer and only your Starfleet's pages, and plays only its files. Before, any website or device
  could send it an address.
- Settings shows whether the helper runs, its version, and when there is a newer one.
- An episode seen past 90% is marked watched also when you start the next one. A mark that cannot be sent is kept and sent later.
- Completed, paused or dropped picked on a show goes to the season you are watching, not to the last one.
- Dropping or skipping a show stops all of it: every season you have not started is skipped, earlier ones too. Before, only the
  last one was, and the others stayed planned.
- A season in parts stays skipped or dropped. It went back to planned at once, because its parts were left planned.
- Watching set on a season in parts goes to the part you are at, not to every unfinished part.
- New shows and films: the Sonarr and Radarr quality profile is set by name, so one made again is still found. A missing one is
  named, with those that exist.

## v0.4.67 — 2026-12-30
- Settings has a link to the latest Android app, with its version and the day it was published. In the app it opens the phone's
  browser, which downloads it.

## v0.4.66 — 2026-12-30
- Android app 1.1 (install it again from the same address): auto-download takes two at a time, earliest air date first; the next
  starts when one finishes or fails, with the app closed too. How many at once is in Settings, App Downloads (1 to 5).
- A failed download goes to the back and is tried again; after three failures it rests a few hours. Before, it was never retried.
- Downloads page in the app: the waiting list in order, progress, and Try again on a failed one. One you delete stays deleted.
- The app no longer keeps sending a watch the server has refused for good.

## v0.4.65 — 2026-12-30
- Show page, adding or changing a service's ID: every service has a link to its own search, and TMDB, TVDB, IMDb, AniList, MAL,
  AniDB and TVmaze list what they have under any of the show's titles. Each match opens its page, to check it is the same show,
  and says anime or live action, country and year where the site tells. "Use" takes its ID; nothing is saved before ✓.

## v0.4.64 — 2026-12-30
- Show pages list seasons, parts and films from old to new, so every episode reads in order from top to bottom.
- Only the season you are in the middle of starts open; with none, the next one to watch. A finished part is closed.
- Marking an episode by mistake and taking it back no longer leaves its season on watching: it gets its old status back.
- Watching picked on a show goes to the season you are at, not the last one. A show whose season you are watching reads watching,
  also when later seasons are planned.
- Skipping a season asks whether the later ones are skipped too; you can keep them planned.
- Skipped parts and minis leave the calendar, the backlog and the counts. Only whole seasons did before.
- Set air dates by hand: a weekly schedule also moves episodes that aired long ago and that you have not watched, so an old show
  can be given a viewing schedule. Times are always yours, for anime too, and stay the same when the clocks change.

## v0.4.63 — 2026-12-29
- Set air dates by hand: click an air date on a show page or the calendar, or "Set manually" in the 🗓 panel. One episode (a new
  date and time, or a shift, with the later ones following if you say so) or a whole season, one a week. "Back to automatic" undoes it.
- The next episode of a season can be added by hand with its date, before TVDB lists it. Syoboi still adds the rest once it has them.
- A ✎ marks a date set by hand. Such a date no longer makes a season lose its upcoming episodes.

## v0.4.61 — 2026-12-28
- Sync tab and the Sync part of show pages: "Update Starfleet" takes over the status and episode count AniList or MAL has, and
  passes them on to the other list. It says what will change and asks first.
- An AniList or MAL entry that covers several of a show's seasons (Hunter x Hunter: one entry, three seasons) is linked to all
  of them when you follow it.

## v0.4.60 — 2026-12-28
- Reviews has a Sync tab, and every show page a Sync part: the status and episode count AniList, MAL, Sonarr, Radarr and
  Jellyfin hold, next to Starfleet's, with a button to update the service and a link to open the entry there.
- AniList and MAL links on an episode open the page of its own season or part. They opened the first season's.
- Add page: browse by studio. Click a studio's name on a card, or type one next to the season.
- Searching for a series also asks TheTVDB directly: it finds more titles, also in Japanese, and answers when Sonarr is down.
- Spotlight: the background art fills the screen and is a new pick each time; it opens on the next episode to watch; keep,
  score and the show's links are in it.
- Every message can be closed with its ×.
- "Started, not finished" leaves out shows whose aired episodes you have all watched.
- When films or specials move a show's episode numbers, a season's parts keep their own episodes.

## v0.4.59 — 2026-12-27
- New calendar view: Spotlight (or the s key). One episode in full, over its show's background art, and beside it every episode
  in order as banners: scroll down for what comes, up for the past, Now to come back. Its details show the season's other
  episodes, with Play, Mark watched and Open the show.
- New on the show page: "Download season" on each season that is not complete on the server. Sonarr fetches the episodes that
  already aired too, not only the coming ones. A show Sonarr does not have is added first, after you say yes; a paused, dropped
  or skipped season becomes planned.
- Watching the first episode of a planned season no longer stops Sonarr fetching the episodes that aired before it.

## v0.4.58 — 2026-12-27
- When AniList withdraws an episode's date (a second half moved to another season), the old date leaves the calendar: the
  episode takes another source's date, or shows none until there is one.
- The calendar opens on the view you last chose (Today, 1D, 3D, Week or Month), on each device.
- New keys on every page: l opens the list, + the Add page, d the Discover view. On the calendar, l no longer means next day:
  use the right arrow.
- The Backlog no longer has the "Added recently" row: Recent grabs has its own view in the list.

## v0.4.57 — 2026-12-24
- When you finish a season or a film, the card always appears, also when it already has a score: change it or leave it. It says
  around which day the files are deleted, and you can keep the show, or stop keeping it, right there.
- Answering the card on one device answers it on all of them.

## v0.4.56 — 2026-12-24
- Phones: the show page fits the screen, with play, download and the watched tick always visible. Reviews shows the list or one
  review over the full width. The top bar is shorter, and the design is chosen in Settings.
- Changes are saved at once and sent to AniList and MAL in the background. If one of them does not answer, a small mark in the
  bar says how many changes are waiting, and they are sent again by themselves.
- A change that fails is undone completely.
- Search puts titles first, ignores accents and punctuation, and no longer lets an old answer replace a newer one.
- Episode counts are right: regular episodes of the seasons you follow, and a season cut in parts counts its parts.
- Synopses no longer show code such as <br>.
- Searching and loading seasons on the Add page no longer block the rest of the site; its two rows of type buttons are one.
- The calendar loads again only when something changed, and rests in a hidden tab.
- Show page: a season's tools are named, under one "Tools" button. New there: mark a range of episodes watched, and "Watched it
  again" for a rewatch. "Delete this show" is at the foot of the page. After a watch the page keeps its place.
- Taking a watch back in a completed season asks whether it goes back to watching.
- Settings: download your shows, watches and scores as a file.
- Starfleet's own question windows everywhere, "Planned" everywhere, and a status menu that works from the keyboard.

## v0.4.55 — 2026-12-24
- Adding a new season now finds the show it continues (AniList's own link, then the same title in any language) and
  proposes the season by episode order. One click puts it there; a second cour becomes a part of its season.
- "Waiting for TVDB" rows get the same suggestion with one button, and "Check this id" says what a TVDB id is before
  anything changes.
- What continues a show, or a full season, you paused, dropped or skipped is marked skipped by itself. It is under "Everything"
  on the Add page, where you can un-skip it.
- If you add something that continues a show you paused, dropped or skipped, a review asks first: add it, skip it, remove it, or
  add it as a different show.
- Discover shows which show an entry continues, and no longer offers again what you already added or skipped.
- Fixed: clicking a score opened the show page. The play button is back at full size, with the blue one for episodes
  stored on this device.
- Fixed: adding a film or show you had skipped left it skipped, and on no list.
- Fixed: a nightly job could renumber the first part of a split season.

## v0.4.54 — 2026-12-23
- Calendar banners are now only the picture, like the posters: point at one (or press and hold on a touchscreen) and a
  panel beside it shows the title, episode, time and links. In Month, and in the 3-day and week planner; the 1-day
  planner shows them over its banner.
- The 3-day and week planner have a Posters / Banners switch (key: b), each view remembering your choice. Posters are
  the same size as everywhere else.
- Leaving the Month view starts the next view at the top of the page.
- When a player reports a watched episode that Starfleet does not have, the message now names the show and episode.

## v0.4.53 — 2026-12-23
- Fixed: two hourly jobs (looking for shows you have not added yet, and checking TVDB links) no longer stop Starfleet
  answering for 3 to 4 seconds each.

## v0.4.52 — 2026-12-23
- New Statistics page ("Stats" in the menu), for everything or only anime, TV or films: an activity calendar, totals
  with milestones, scores, statuses, lengths, genres, studios, release years, what you watched per month and year, and
  at which hour. Point at anything for its exact numbers; "Numbers" shows a chart as a table.
- The Add page opens on Discover: posters of what you have not decided on yet, with Plan and Skip. "Everything" is the
  full list as before.
- List page: click a score to change it, in the table or on a poster (type it, or turn the mouse wheel).
- When a season or film is finished, here or in a player, a small card asks for your score.
- New "Ready to start" view: planned, with something unwatched on the server. "Surprise me" can pick from those only.
- After changing a status or a score on the List page you have a few seconds to undo it.
- TV shows and films without a length or genres get them from TMDB, a few at a time after the update.
- Fixed: opening a season on the Add page could stop Starfleet answering for up to 30 seconds.

## v0.4.51 — 2026-12-23
- New "Delete…" button for something added by mistake: on every show and film page, and on each individual season
  waiting for TVDB. It shows what will be removed (Sonarr or Radarr, AniList and MAL, files only if you tick them),
  then asks "Are you sure?" and needs the word DELETE. Anything you have watched, started, finished or scored needs
  its title typed too.
- Films on the server have a Play button on their page, using the same player as episodes. Watching a film
  marks it completed.
- The first and last episode of a season stand out more, in every calendar and planner view.
- New "Available" button on the List page: only shows, seasons and films that are on the server.
- Slab design: the menu moved from the dock at the bottom to the top bar.
- The Jellyfin sync no longer holds Starfleet up for about 7 seconds every hour.

## v0.4.50 — 2026-12-23
- New List page: ready-made views (Backlog, Watching, Planned, Recent grabs, Started not finished, Unscored, Needs
  attention) and your own saved ones, posters or a table, shows or seasons, and a title search that forgives typos.
- The List page opens on the Backlog, with "Added recently" on top; the separate Backlog page is gone. Click
  "to watch" on a poster to play, download or tick off its episodes.
- Fixed: Starfleet no longer stops answering for 20 to 60 seconds while background jobs run (after an update, and
  several times an hour).
- The year, genre, studio and airing filters and every sorting now work; a year can mean any season aired or first aired.
- Select several shows and move them to a status in one go; "Surprise me" picks something planned that is already out.
- Films now have a release date, looked up a few at a time after the update.
- Every design shows the poster alone: details and links appear when you hover, or on a long press on a touchscreen.
- Pages load faster away from home: the server compresses what it sends.

## v0.4.49 — 2026-12-23
- Six dark designs: Slab (the new default), Midnight (the original look), Glass, Modern, LCARS and Cinema. The
  round button at the bottom right switches the design on the device you are on.
- New Default Design setting on the Settings page, kept on the server: every device follows it unless it picked
  its own design with the button.
- Starfleet is now always dark, even on a device set to light mode.

## v0.4.48 — 2026-12-18
- Settings page now shows the version that is live and this changelog.
- A cour (part) of a season that has no episode range now gets one automatically each night, so its
  watched episodes reach AniList and MAL (one such part on prod: Haruhi Suzumiya S1).
- New rule check R1.11c lists episodes of a split season that no part holds.

## v0.4.47 — 2026-12-18
- New banner source priority order: TheTVDB, then AniList, then TVmaze, then fanart.tv. It applies to empty
  banner slots only; a banner already showing is never replaced.
- Fixed: a skipped mini-season (or special) could unmonitor its main season in Sonarr (it hit The Apothecary
  Diaries). Only a TVDB season and its parts now touch Sonarr, and a part stops its season only when every
  part is stopped.
- Completed shows that Sonarr still lists as continuing are refreshed weekly, so a new season is found and the
  show goes back to planned.

## v0.4.46 — 2026-12-17
- Added fanart.tv as a banner and background source, for shows and for seasons.
- A real banner now wins over a background.
- Art is re-checked on a schedule (open shows every 3 days), and shows without a banner are backfilled.
