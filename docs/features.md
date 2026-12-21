# Using OpsDeck

A tour of what each tab does. Setup is in the [README](../README.md).

## GitHub

A **feed** follows one organization, whole or a list of its repositories, optionally limited to some kinds of events (pushes, pull requests, reviews, comments, issues, branches, releases).

### Timeline

Each day opens with a histogram of its activity per half hour and a strip of who contributed, busiest first. Hovering a person shows what they did (kinds, repositories, first and last event) and highlights their share of the histogram; clicking filters the timeline to them. Events the GitHub events API has not published yet (it can lag by hours) come from a search and carry a ⚡.

Clicking an event shows its details; **Full context →** opens a side panel with the whole text of the comment, review, issue, pull request or release, rendered like on GitHub, and the conversation around it: the whole thread of a review comment (with the code it refers to), the line comments of a review, and the size, branches, labels and reviewers of a pull request. With the panel open, clicking another event or pressing ↑/↓ moves to it, and Esc closes it.

### Contributors

The **contributors** switch shows the feed's daily volume per person: one row per person, one column per day for the last 2, 4 or 8 weeks, under the team's volume per day. It counts commits that reached a default branch, pull requests and issues opened, and reviews of other people's pull requests (a person's reviews of one pull request count once per day), read from the repositories, so it reaches weeks back. Pushes to other branches and comments are not counted.

Kind and repository chips filter the grid, and hovering a day or the bar at the end of a row shows the breakdown. Clicking a day lists what the person did, each item linked to GitHub, and opens the day in the timeline filtered by person and day (or in GitHub search, for days the timeline no longer has). The first read of a whole organization takes several seconds; it is cached for ten minutes.

### Network

The **network** switch draws the same contributions as a map: repositories are the anchors (size = activity in the period) and each person is linked to the repositories they contributed to, the link's width showing how much they did there and its length how large a share of their work it was. People linked to two or more repositories are *bridges*, and a repository where one person made 60 % or more of the work is *concentrated*; the side panel lists both, and shows a person's repositories or a repository's people when a node is hovered or pinned with a click.

A slider hides a person's minor repositories (under 5 % of their work by default), nodes can be dragged into place (double-click releases one) and the drawing zooms with ctrl + scroll or the buttons in its corner.

### Work in progress

The **wip** switch shows what each person has that is not merged yet: every open pull request, drafts included, however old, and every pushed branch that never had a pull request and got a commit in the last 2, 4 or 8 weeks. A branch that open pull requests merge into (a `develop` branch, say) is an integration branch and is left out, and a branch belongs to whoever wrote its newest commit.

Each item is a line on one time axis, from when the work started to now: solid up to its last commit, hatched while it sits idle, with a tick per commit. Its stage says whose move it is: a pull request *awaiting review* waits on its reviewers; *changes requested*, *approved, not merged*, a *draft* and a *branch with no PR* wait on their author. A reviewer asked to review again after their verdict has the next move, so the pull request waits on its reviewers again, timed from that request. A red dot marks conflicts or failing checks, and an item idle for a week or more says so in the warning color. Above the people, the team's totals: how much is with the authors, how much waits on reviewers (and for how long), how much is idle, and a bar of the stages whose chips, like the repository chips, filter the list.

Each person shows how much they have in flight, its mix of stages and how many reviews are asked of them, with the oldest wait; the list can be sorted by load, by idle work, by age or by name. Clicking a line says whose move it is and since when, with the dates, size, branches, checks and verdicts; **Full context** opens the pull request in the side panel (↑/↓ move to the next one), and **In the timeline** filters the timeline to that person and repository. The read is cached for two minutes.

### Notifications

Hover a feed and click its bell to get desktop notifications of its new events. The browser asks for permission once and a test notification confirms they reach the desktop (if it does not show up, check the system's do-not-disturb settings for the browser). Notifications arrive while OpsDeck is open in some tab, even in the background, and clicking one opens the feed. Browsers only allow them on `localhost` or HTTPS.

## Projects

Logs and Shield read the same **projects**: the places OpsDeck watches, a Google Cloud project each for now. The **projects** button in the top bar, next to those two tabs, lists them from any tab and adds, edits or removes one; with none yet it reads **Add a project**, and so do the empty Logs and Shield tabs, which open the same form in place. Its dot turns red when the credentials that read the projects are missing.

A project feeds both views until one is turned off for it: the **Logs** and **Shield** switches beside its name. A project added only for the Shield needs no filters, and a project turned off for the Shield leaves its rounds and its badge (what was accepted there is kept for when it comes back). The logs cannot be turned off while a filter still reads the project.

Saving a project first reads a little from it and answers one line per view: whether the logs can be queried and whether the Shield can read its metrics, and, for the Shield, each part it could not read with the role to grant (the Cloud Run services, the load balancers, the Cloud SQL instances, the buckets, the audit log settings, who reads the buckets). A mistyped project, a display name instead of the ID, a missing permission or expired credentials show up in the form, with what to do; **Save anyway** keeps the project regardless (when offline, for example) and **Save as is** keeps one that only parts of cannot be read. A project with no log entries in the last 30 days says so, to check it is the right one. The pulse button of a project in the list asks the same again later.

## Logs

Each saved filter runs on one project. Clicking a severity, a resource or a field of an entry refines the results, **Save as new filter** keeps the refined query, and clicking an entry's trace shows every entry of the same request, optionally across the other projects.

### Watched filters

The eye button of a filter **watches** it: in the background the app counts the entries that arrived since you last opened the filter and shows them on its card, one chip per severity, with the total on the Logs tab. Its menu offers *count only* or, marked with a bell, desktop notifications too (see below); *off* stops watching.

- Clicking a chip shows exactly those entries, even when they are older than the filter's window.
- Opening the filter marks the new entries with a dot. When some are older than its window, or more than its limit, a bar above the results says so and leads to them.
- The count starts over once a view has shown every new entry, or when you click **✓ mark seen**.

### Log notifications

A watched filter can also send desktop notifications when its count grows: pick *errors* (the one suggested), *warnings+* or *everything* in the eye button's menu. The button and the mark after the filter's name then show a bell instead of the eye, and *count only* or *off* stops the notifications. Like a feed's, they need permission once, arrive while OpsDeck is open in some tab, even in the background, and clicking one shows the new entries. Nothing is sent for entries you have on screen, and the installed app's icon badge adds the new log entries to the GitHub events.

Each round reads only the minutes since the previous one, one API call per watched filter (Cloud Logging does not bill reads; its quota is 60 per minute per project). A round that reaches 1000 entries shows the number as a lower bound, like `1000+`.

### Deploy markers

When a filter's entries come from Cloud Run services or jobs or App Engine services, their deploys over the histogram's span are drawn on it, a diamond at each one, and listed as rows between the entries, so errors that start right after a deploy stand out. Hover a mark for the revision or version, the image and who deployed (a person or the CI's service account); click it to find its row, whose **only this revision** (or version) keeps just the entries the new code wrote, and shift+click hides them.

- An App Engine version created and promoted reads as one deploy; one created without traffic (a preview) is drawn hollow, and moving traffic later gets its own dashed mark.
- A failed deploy is red, with Google's message.

The deploys come from the project's Admin Activity audit log, which is always on and readable with the same `roles/logging.viewer`: no other permission or setup. They are one more read per query, made after the entries show; if it fails, the legend says so and the logs stay as they are.

## Shield

One block per project (see [Projects](#projects)): the tab watches the same Google Cloud projects the Logs tab reads, with nothing else to configure. It finds what each project uses on its own, from the metrics Google Cloud writes anyway: Cloud Armor policies, load balancers, Cloud Run services, App Engine services and Cloud SQL instances. A project lists them outside-in, in the order a request crosses them, and one with services but no protection policy says so. A project that hosts a Cloud Monitoring metrics scope also reports what the other projects of that scope use: those rows name their project next to the platform, unless that project is one of yours that the Shield watches, in which case they are shown in its block only.

Each row draws the chosen window (1 h, 6 h, 24 h or 7 d) as stacked bars: answered requests, 4xx, 5xx and requests blocked by a policy; a database shows its open connections, with a dot where connections failed. Opening a row shows larger charts, one of them with the refused requests only, and each number against what is usual. Under them, **How it was judged** has a line per kind of flag (4xx, 5xx, blocked, all requests, failed or open connections) saying how it came out: flagged, *reached before* (an earlier day got this high as a pattern), *within the usual*, *too few to tell* or *no history yet*. Opening a line shows this window and each earlier day on one scale, the day used as the reference and the days set aside as incidents marked, with a dashed line where watching starts and a sentence such as "Mon, Dec 7 reached 150 at these hours, so this is not new: it would take 225". The flagged lines and the ones held back by an earlier day are open from the start.

**Usual** is the median of the same hours on the previous 7 days (the previous 4 weeks for the 7 d window), so a quiet night is compared with other nights. A number is flagged when it is at least 3 times the usual and 1.5 times the high those earlier days reach as a pattern, above a small floor; 10 times and 3 times make it an alert. That high is the second highest earlier day, or the same weekday a week before when it is higher: a level reached on one day only is read as an incident, often yesterday's part of the same trouble, so it does not hide today's, while a weekly job still counts as usual. The flagged surfaces of every project are listed at the top, the most urgent first, and the tab shows how many stand out in the last hour. A surface with less than three days of history is marked *new* and never flagged. Each flagged number says since when it stands out and whether it is still going, e.g. "since 19:03, still going" or "16:49–17:44". Next to each one at the top, **logs ↗** opens the evidence in the Logs Explorer: what the surface logged over that stretch only, i.e. the requests that ended as the flagged number (every request for a traffic flag) or, for a database, everything its instance logged. A row of another project of the metrics scope opens that project's logs; a load balancer the platform runs, whose requests cannot be told apart, gets no link.

### The map

The **list | map** switch in the toolbar draws each project as its ways in instead of rows (on screens at least 800 px wide; the choice is remembered). Every line leaves the *Internet* rail on the left, so a line is a way a stranger can knock:

- **Through a load balancer**: from the rail to the balancer, on to the Cloud Armor policy that judges that way in and to the service behind it. A way in no policy judges runs straight past the policies' column, dashed and tagged "no policy". A ring at the service's end means people sign in on the way. A balancer and a service that both stand out are joined by a line in the alert's color: one incident, one line.
- **At its own address**: a service that also answers at its `*.run.app` or `*.appspot.com` address gets a line of its own under its row, which meets no balancer and no policy. It is dashed in the warning color when a policy judges the service's other ways in and nobody is asked who is calling (solid when requests from outside were answered that way), dotted when the platform asks for an identity first, and tagged with how many requests came that way.
- **Databases**: a line when networks on the internet may connect (dotted for the connectors only, in the warning color for any address), none for a private one.

A node shows what its row shows in short: the door, the requests and the flag. Pointing at a node or a line lights that way back to the rail and dims the rest; a line's tooltip names its hosts, policy and sign-in. Clicking a node opens its row under the map, with everything the list shows. Backends that lead to nothing the tab draws a surface for (a URL mask, instance groups) end in a dashed box, and a balancer with no line onward only redirects or is run by the platform itself.

### Look into

The opened row of a service, a load balancer or a policy starts with **Look into**: its 4xx, its 5xx (or what a policy blocked) and all its requests, each one a button. Opening a row that stands out reads the flagged one right away; the others are read on a click. The answer comes from the newest 500 such requests in the surface's own request log and begins with a verdict, since who is behind the requests decides what to do next:

- **A job of your own**: most are calls from Cloud Tasks, Cloud Scheduler, Pub/Sub or an uptime check, told by their user agent. A failing job is retried, so its 5xx keep coming; it is the application's problem, not an attack.
- **One address**: it sent most of them, and a button follows it across the projects.
- **A scan**: many ask for what scanners look for; what matters is whether anything was answered.
- **Everyone**: many senders and none stands out. For 5xx that is an outage rather than an attack.

Below the verdict: what was asked for (method and path, with statuses and how many addresses), who sent them (the platform's callers by name, the addresses from outside with a follow button each) and what changed in the window, i.e. the deploys of that Cloud Run or App Engine service, the ones up to 30 minutes before it started marked, and the project's changes to access and defenses. With no deploy and no change it says so: the cause is then outside the release. A link opens the same requests in the Logs Explorer, and the stretch the flagged number stands out in is a link to its requests alone. A surface living in another project of the metrics scope, whose logs this source does not read, says so instead.

### Changes to access and defenses

The last 7 days of each project's audit log, reduced to what matters here: roles granted and revoked (a grant to everyone is an alert, an owner, editor or admin role a warning), access policies that open a resource to everyone, service account keys, Cloud Armor rules, firewall rules, and Cloud SQL users and settings. Repeats on the same day are folded into one line with a count.

### Who is refused

On demand, the newest 1,000 requests answered 4xx or 5xx in the window, summed up by address and by path: how many, with which statuses, from which country and network when a load balancer logged it, and whether the paths are the ones scanners try (secret files, WordPress, admin panels, path traversal, injection). A request logged by both a load balancer and the service behind it counts once. Each address links to its requests in the Logs Explorer, and refused Cloud SQL logins are listed by user and host. Query strings are never read.

### Who gets in

Each service says how it lets requests in, read from its configuration (the Cloud Run and App Engine Admin APIs) and from the load balancers in front of it (the Compute Engine API), next to its platform: **open** (nobody is asked who they are before the application runs: `allUsers` may invoke the Cloud Run service or its invoker check is off, and App Engine has no check of its own), **identity** (only callers IAM allows get an answer, anyone else is refused before the application runs), **sign-in** (people sign in at Identity-Aware Proxy first), and **balancer only** or **internal only** for an open service that takes requests only through a load balancer or from inside the project.

Identity-Aware Proxy is often switched on at the load balancer rather than on the service: on the backend service that leads to it. The tab follows each backend a load balancer uses to the App Engine or Cloud Run service it serves, and counts that sign-in only when every way to the service asks for it. A service that takes requests through the load balancer alone is then **sign-in** like the others. One that also answers at its own address (ingress "all") reads **sign-in at balancer**: the sign-in covers the domain behind the load balancer, while a request sent to the service's `*.appspot.com` or `*.run.app` address skips it and only the application stands in the way. Setting the ingress to "internal and Cloud Load Balancing" closes that.

The mark is brighter for a service with a way in that asks nothing: open to anyone from anywhere, or signed in at the balancer only. A `?` means the door could not be read, and its tooltip says why (usually a missing role or a disabled API). Opening the row spells it out under "Who gets in". Doors are read again every 10 minutes.

### Who reaches a database

A Cloud SQL instance has a door too, read from its configuration (the Cloud SQL Admin API): the networks that may connect to it. **private network** means it has no public address. **connectors only** means it has one but no network is authorized, so only the Cloud SQL connectors get through, and they ask IAM first. **N networks** means only the authorized networks on its list may connect; opening the row names them. **open to the internet**, in the warning color and repeated in a line under the databases, means `0.0.0.0/0` is on that list: any address may try, and only users and passwords stand in the way.

A row also counts the settings worth a look, listed when it is opened: SSL not required on an instance that networks reach directly, automated backups off (not on a replica, which has none of its own) and deletion protection off. PostgreSQL instances are found by their own connections metric, since the one MySQL reports does not exist for them.

### What is kept in Cloud Storage

Buckets are listed whole under the databases, whatever their traffic: a forgotten bucket nobody reads is the one most likely to be public. The list says how many there are and how much they hold, names any bucket readable by anyone, and counts the settings worth a look across them; the buckets themselves come in order, the public ones first and then the largest, eight at a time.

**public**, in the warning color, means the bucket's IAM policy grants something to `allUsers` or `allAuthenticatedUsers` (any Google account), or its default object ACL makes every new object readable by anyone, and public access prevention is not enforced on it. **private** means only the accounts granted on the bucket or its project get in; the files are still reached through the Storage API from anywhere, by whoever holds one of those accounts or a key of it. Opening a bucket says why, lists its settings worth a look and links to its permissions in the console:

- public access prevention not enforced on the bucket itself, so a grant to `allUsers` would make it public (an organization policy may still prevent that, which the tab does not read);
- access also set object by object (fine-grained ACLs), where an object made public on its own shows nowhere here;
- neither soft delete nor versioning on, so a deleted or overwritten object cannot be brought back;
- grants to everyone that public access prevention keeps from taking effect, which would open the bucket the day prevention is switched off.

The sizes come from Cloud Monitoring (written about once a day) and only help to rank: without them the list still works. Listing the buckets and reading their permissions takes `roles/iam.securityReviewer`, which reads permissions and no data; a project with more than 400 buckets has the permissions of the rest left unread.

### Who reads the files

Under the buckets, the Readers layer lists who read their files over the window: each account with what it read (files and reads, the buckets and folders it read most), from where and with what, the reads that were refused, the keys it signed in with and, for a service account of another project, which one ("from proj-dev"): a workload there reads these files. Nobody signed in has a line of its own: refused tries are scanners guessing names, and a file answered to it is a file anyone can read. The ones worth a look come first: files read without signing in, then accounts that used a key (a password that does not expire, which works from anywhere for whoever holds a copy), then the busiest.

It comes from the Data Access audit log of Cloud Storage, which records every file read and every folder listed. That log is off unless the project, a folder or the organization turns on Data Read for Cloud Storage (it is billed by volume): a project that does not log reads says so, with a link to its audit settings, and one whose settings exempt some accounts names them, since their reads never reach the list. Reading the log takes `roles/logging.privateLogViewer`, since Data Access logs are private, and whether it is on is read from the project's IAM policy (`roles/iam.securityReviewer`).

A busy project reads thousands of files an hour, so the newest 1,000 reads are read and, apart, with their own cap, the reads of whoever is not known yet: a pipeline reading all day does not hide a newcomer's few reads. The readers are remembered per project. The first time, OpsDeck meets everyone who read over the last week, which can take a minute on a busy project, and from then on a reader nobody accepted yet joins "When something opens" below: a warning for a new account, an alert for files read without signing in, a warning for a known account signing in with a new key. An account that stops reading is never "gone": readers only add up.

### What stands on each way in

A Cloud Armor policy and a sign-in are attached to a load balancer's backend, not to the service, so a project can have policies and still leave one way in without any. The tab reads which backend each load balancer sends each host to, the policy and the sign-in on it and the service behind it, and ties the three layers together. Backends no load balancer uses are left out: they are not a way in.

- A policy's row says how many ways in it judges, or that it covers nothing now; opening it lists them under "What it covers".
- A load balancer's row, opened, lists "Where it leads": each host, the service behind it, the policy and the sign-in. A balancer the platform runs itself, in front of a domain mapped straight to a service, has no backend to put a policy on, and says so.
- A service's "Who gets in" lists the ways to it through the load balancer.
- A way in that no policy judges is marked on its service and its load balancer ("no policy", "2 without policy") and counted in a line under the project's policies.

The names on those lines are links to their rows. Hosts are read from the load balancer's configuration, never from requests.

### Around the protection

A Cloud Run service and an App Engine app answer at an address of their own (`*.run.app`, `*.appspot.com`) besides any domain behind a load balancer, and a request sent there never meets the load balancer or its Cloud Armor policy. With every refresh the tab reads those requests from the request logs and tells two groups apart: the platform's own callers (Cloud Scheduler, Cloud Tasks, Pub/Sub, uptime checks and App Engine cron and task queues, the first four recognized by a user agent anyone can send, so they are listed "by what they say they are") and everyone else. Each group is read up to its newest 1,000 requests, so a scheduler that fires every minute does not push strangers out of the reading.

A service that got requests from outside this way shows a "N direct" mark. What it means depends on the service's door. A service that asks for an identity or sits behind a sign-in answered callers it knows (or sent a stranger to the sign-in page), so its mark stays calm: that is your own applications and colleagues calling it. A service that asks nobody anything gets the mark in the warning color when a protection policy stands on its way in through a load balancer and some of those requests were answered: they are the ones that went around it. When the door could not be read, the request logs alone do not say whether an answered request carried credentials, so the senders and their user agents are what tells a colleague's tool from a stranger. Opening the row lists who sent them, how they were answered and which platform callers use the address; each address can be followed. Under the project's policies a line says how many requests went around them and to which services, or that nothing did, and names the services that can be reached around them whether or not anybody tried: the ones a policy covers that also answer at their own address without the platform asking who is calling. The address panel warns when the address it follows also arrived this way, since a deny rule in a policy does not stop those requests.

### When something opens

The tab remembers what each door and each way in through a load balancer lets in: who a service asks (nobody, an identity, a sign-in), where it takes requests from, whether its load balancer asks for a sign-in, which policy and sign-in stand on each route and where it leads, the networks on a database's list, whether a bucket is readable by anyone and the settings worth a look, and who reads the buckets' files with which keys. The first reading of a project is its starting point and says nothing. From then on every reading is compared with what you last accepted, and what differs is listed at the top of the project until you accept it, whichever window is on screen and across restarts.

Something that now lets more in stands out like a traffic signal does: it joins "Standing out", the tab's count and the notifications, and its row and its node on the map get an "opened" mark. It is an alert when the door now stands open to anyone on the internet and did not before: a service that asks nobody anything and is not internal, a database any network may connect to, a bucket readable by anyone, including a new one. Files read by someone who did not sign in are an alert as well. Any other opening is a warning: a network added to a database's list, a route that lost its policy or its sign-in, a new route nothing judges, a setting that weakens what is there, a new reader of the files or a new key one of them signs in with. Something that closed or only changed (another policy, a route or a bucket that is gone, a new private bucket) is told in a quiet line and settles by itself after a week.

"Accept" takes what it lets in now as the new normal, so a later change is compared with that; if you did not mean it, close it in Google Cloud and the line goes away with the next reading. The time on each line is when OpsDeck noticed, not when it happened: doors and routes are read again every 10 minutes while the tab or its badge is being refreshed, and "Changes to access and defenses" below may say who did it.

Three limits. A service or database is only read while it has traffic in the window on screen (the last hour for the badge), so a quiet one is compared the next time it shows up, and one seen for the first time is taken as it is; buckets are listed whole, so they have no such gap. A route or a bucket is news only in a project whose load balancers, or buckets, were read before. And a door or a project that could not be read says nothing instead of looking closed.

### Following an address

Click an address in "Who is refused", or "⌖ Follow an address" at the top of the tab, to see every request that IP address sent to all your projects over the window on screen, the answered ones included: the refused lists only show what was turned away, and what matters in an attack is what got through. The panel opens with the verdict: whether a path scanners ask for was served (a 2xx; those paths come first under Answered, and some apps answer 200 to any path, so check what came back), how many requests were answered, or that nothing was. Each project the address reached then shows a timeline of how its requests ended, the surfaces it reached, the user agents it used and the paths it was answered and refused on. A reading stops at the newest 1,000 log entries per project; when it does, the panel says how far back it went and hatches the part of the timeline that was not read.

For a project whose requests were judged by a Cloud Armor policy, the panel writes the `gcloud` command that adds a deny rule for the address to that policy, with a button to copy it. OpsDeck never runs it, and the rule's priority is left as the word `PRIORITY`: only you know which numbers are free and which rules must keep running first.

### Shield notifications

The bell announces a new alert of the last hour on the desktop, also while the tab is in the background: a number far above the usual, or a door that now stands open to anyone (see "When something opens"). An alert is announced once; if it goes away and comes back, it is announced again.

OpsDeck only checks while it is open in a browser, so this is not a pager: keep alerting policies in Cloud Monitoring for the hours nobody is looking.

## Alerts

What the Cloud Monitoring alert policies of your projects say, without opening one console per project. Every project (see [Projects](#projects)) feeds the tab with nothing else to configure; turn the Alerts off for the ones that should stay out. The tab only reads: the policies, their thresholds and who they notify stay in Cloud Monitoring.

**Open now** lists the incidents that are open, of every project, the most severe first and then the newest: the policy, what it fired on (the subscription, the service, the instance), the project and for how long. The number on the tab is the size of this list. When it is empty, one line says that nothing is firing; a project that could not be read says why, without hiding the others.

Click an incident to open it in place: when it opened and closed, the resource with its labels, how often the same policy fired in the window, and **what the policy says**: the documentation its author wrote, with the placeholders filled for this incident. A policy without documentation says so, which is the cue to write one. From there, two links open the incident and the policy in the Google Cloud console.

Under the incident, **How the policy is set** shows the settings that decide when the policy speaks and when it goes quiet, which is where an alert that never closes or fires all day usually explains itself:

- the condition that fired: its metric, what the value is compared with and for how long (`> 600 for 5 min`; `> 0, at the first point` is a threshold that any single event crosses), the window behind each point and how it is summed up, and the filter or query as written. A match in the logs shows its log query. When the policy has several conditions and the incident does not tell which one fired, they are all listed, with whether any or all of them must be met;
- who is notified, channel by channel (a count when the channels cannot be read, **nobody** when there is none), the least time between two notifications and how often an open incident is announced again;
- who created the policy and who changed it last, with when: the people to ask about it;
- when an open incident closes by itself. An incident from the logs stays open until that long has passed without a new match, so a week there and an event that happens every day make an incident that never closes.

**Timeline** draws the chosen window (24 h, 7 d or 30 d) with every project on the same clock, so trouble that crossed projects lines up. A project is one lane with all its incidents, its count of open ones and how many there were; unfold it for one lane per policy, with how many times it fired and for how long an incident stood open. Click a bar to open that incident, a policy to list its incidents.

- **keeps firing** marks a policy with 5 incidents or more in the window: its threshold sits where the measure usually is, or the trouble keeps coming back. Either way it is teaching people to ignore it.
- Under each project, a line counts its policies and points at the ones that are **turned off** and the ones that **notify nobody** (no notification channel): those open incidents that only this tab shows.
- A reading stops at 1,000 incidents per project; the tab says when a window had more.

**Mute** a policy that is known noise (one that stays open for weeks by design, say): its incidents leave the list of what is open and the number on the tab, and its lane turns grey. Muted incidents stay one click away under the list, and muting is kept in this browser only: nothing changes in Cloud Monitoring and whoever the policy notifies is still notified.

### Alert notifications

The bell announces an incident that opened since the last check on the desktop, while the tab is in the background or another view is open. An incident is announced once, and the incidents of a muted policy never are. What was already open is not news: not when a project is added, not when a policy is unmuted, and not when a project could not be read for a while.

OpsDeck only checks while it is open in a browser, so this complements the notification channels of the policies and does not replace them.

## Background updates

Feed badges, notifications, the auto refresh of the open feed (**◷ auto**) and the count of watched filters run in the background. The Shield tab's check of the last hour runs the same way (every 2 to 15 min), and so does the Alerts tab's check of what is open (every 1 to 15 min). A thin line under the feed list, the filter list, the open feed and the Shield and Alerts titles fills up until the next update; hover it to see when that is, and click it to choose how often (every 1 to 15 min; the open feed every 30 s to 5 min).

The **● live** switch at the top of the feed list pauses all of it: the lines turn dashed, and feeds and filters only update when you open them or click Refresh. These choices are saved with the theme.

## The app

OpsDeck can be installed as an app in Chrome, Edge or other Chromium browsers: open it on `localhost` or over HTTPS and use the install icon in the address bar. The installed app runs in its own window and shows the count of unseen GitHub events on its icon. It caches nothing, so the server must be running; when it is not, the app shows a notice instead of an error page.

A reload reopens the tab you were on. Cards, filters and feeds can be exported and imported with the ⇅ button of each tab, to share some of them.

## Backup

The box button in the top bar downloads a **backup**: one JSON file with every card (uploaded images included), project, filter, feed and setting, down to which filters are watched and what has been seen. **Restore from backup…** reads such a file, says what it holds and, once confirmed, replaces everything with it; the page reloads with the restored dashboard. A file the restore cannot use (another kind of file, a newer OpsDeck, an invalid item) is refused before anything changes. It is also how you move to another machine, or from a MySQL database to the default SQLite file.
