// The words of the dashboard, in one file.
//
// Two things happen here:
// 1. t('Some text', {n: 3}) returns a text of the new screens. The English text itself is the key.
// 2. The older pages still hold their technical words ("Dry run", "Enriched"). watchWords() swaps
//    them for the plain ones in PLAIN and PATTERNS just before they are painted, so those pages,
//    their addresses and their tests stay as they are.
//
// Another language: a file like js/texts.el.js that exports {english text: translated text} and one
// call of setWords(). Both the t() texts and the plain words below are looked up there. What is not
// in the file stays English. fake-engine/words.mjs lists every text a walk through all pages shows.

let words = Object.create(null);

/** Use a translation: {english text: text}. null goes back to English. */
export function setWords(map) {
  words = Object.assign(Object.create(null), map || {});
}

/** A text of the new screens, with {name} filled in from vars. */
export function t(text, vars = null) {
  const out = words[text] || text;
  return vars ? out.replace(/\{(\w+)\}/g, (all, name) => (name in vars ? String(vars[name]) : all)) : out;
}

/** t() for a count: one text for 1, one for the rest; {n} is the number. */
export function tn(n, one, many, vars = {}) {
  return t(Number(n) === 1 ? one : many, { n: new Intl.NumberFormat('en-US').format(Number(n) || 0), ...vars });
}

// ---------------------------------------------------------------------------------------------
// Plain words for the older pages: the exact text on the page -> the text to show
// ---------------------------------------------------------------------------------------------

export const PLAIN = {
  // The mode
  'Dry run': 'Practice mode',
  'Practice mode (dry run)': 'Practice mode',
  'Dry run is on.': 'Practice mode is on.',
  'Dry-run sent': 'Practised, not sent',
  'dry run': 'practice mode',
  'Live': 'For real',
  'Live sending on': 'Sending for real',
  'Approved pitches are emailed to businesses, within your daily limit.': 'Letters you approve are really emailed, within your daily limit.',
  'Practice mode: pitches are written, nothing is sent. Go live from Setup when you are ready.': 'Letters are written, nothing is sent. Setup shows what is missing to start for real.',
  'Practice mode: nothing is sent to businesses.': 'Nothing is sent to businesses.',
  'Turn on autopilot (dry run)': 'Turn on autopilot (practice)',
  'Run dry-run pitch': 'Write the letters (practice)',
  'Run live pitch': 'Send for real',

  // Where a lead stands
  'Discovered': 'Found',
  'Verifying': 'Being checked',
  'Worth pitching': 'Worth contacting',
  'Preview built': 'Preview ready',
  'Previews built': 'Previews ready',
  'Enriched': 'Contact found',
  'Outreach queued': 'Ready to contact',
  Queued: 'Waiting',
  'Pitched': 'Contacted',
  'Closed': 'Sold',
  'Disqualified': 'Set aside',
  'Retrying (transient error)': 'Will be checked again',
  'Preview QA failed': 'Preview needs another try',
  'Inactive in sources': 'Seems closed',
  'Parked domain': 'Web address without a website',
  'Unresolved': 'Could not be checked',
  'Unknown': 'Not known',
  'Low confidence': 'Too unsure',
  'Contact found': 'Contact found',
  'No contact': 'No contact found',

  // "No website" is only said after a completed independent check; lists do not know that yet.
  'No website': 'No website found so far',
  'No website found': 'No website found so far',
  'No site: confirmed by web search': 'No website: confirmed by a web search',
  'No site: free checks only, review first': 'No website found so far: check first',
  'Most certain no website': 'Surest first',

  // Pages and columns
  'Campaigns': 'Searches',
  'Campaign': 'Search',
  'All campaigns': 'All searches',
  'New campaign': 'New search',
  'Start a campaign': 'Start a search',
  'Start campaign': 'Start the search',
  'Open campaign': 'Open the search',
  'Open in Campaigns': 'Open in Searches',
  'Outreach': 'Letters and calls',
  'Outreach and cost': 'Letters, calls and cost',
  'Every business your campaigns found. Open one to see its preview website, the evidence and its messages.': 'Every business your searches found. Open one to see its preview, what was checked and its letters.',
  'Each campaign searches one region for one kind of business. Autopilot starts them for you; you can also start one by hand.': 'Each search looks through one place for one trade. Start one here, or let Autopilot do it.',
  'Every email and call task across your campaigns. Approve what is waiting, settle unclear deliveries, and work your call list.': 'Every letter and call of all your searches: approve what is waiting, and work through your call list.',
  'Self-test': 'Practice sale',
  'Start self-test': 'Start the practice sale',
  'Delete self-test': 'Delete the practice sale',
  'Region': 'Place',
  'Regions': 'Places',
  'Kind of business': 'Trade',
  'Kinds of business': 'Trades',
  'All kinds': 'All trades',
  'Business': 'Business',
  'Confidence': 'How sure',
  'Commercial': 'Sales potential',
  'Commercial score': 'Sales potential',
  'Stage': 'Where it stands',
  'State': 'Where it stands',
  'All stages': 'All',
  'All states': 'All',
  'Sort': 'Order',
  'Channel': 'Way',
  'SMS': 'Text message',
  'Pipeline progress': 'Progress',
  'In the pipeline now': 'Where the businesses stand now',
  'Sources': 'Where they were found',
  'Pitch': 'Letters',
  'Pitch selected': 'Write to the selected',
  'Approval queue': 'Waiting for your approval',
  'Every eligible lead in this campaign': 'Every ready business of this search',
  'Businesses found': 'Businesses found',
  'Discovery & verification': 'Cost of finding and checking',
  'Tracked API budget today': 'Paid lookups today',
  'Tracked API budget · selected period': 'Paid lookups in this period',
  'No ledger entries today': 'None today',
  'No tracked provider costs': 'None',
  'Your sales funnel': 'From found to sold',
  'Pipeline': 'Progress',
  'Copy source': 'Text written by',
  'Template': 'Design',
  'QA': 'Quality check',
  'Evidence': 'What was checked',
  'Conversions': 'Replies and orders',
  'Coordinates': 'Map position',
  'LLM copywriter': 'AI text writer',
  'How sure the verifier is that the business has no working website.': 'How sure the check is that this business has no working website.',
  'Trade value, reviews and reachable contacts.': 'How much this trade usually pays, reviews, and whether you can reach them.',

  // Starting a search
  'A city (“Austin, TX”), county (“Travis County, TX”), ZIP code (“78701”) or a box “min_lon,min_lat,max_lon,max_lat”.': 'A town (“Austin, TX”), a county (“Travis County, TX”) or a ZIP code (“78701”).',
  'Nothing is sent to any business: pitches are written and logged only.': 'Letters are written for you to read. Nothing is sent.',
  'Nothing is sent to any business: pitches are written and logged only. Live sending unlocks when setup is finished.': 'Letters are written for you to read. Nothing is sent. Sending for real opens when Setup is finished.',
  'Enter a city, county, ZIP code or bounding box.': 'Type a town with its state, like Austin, TX.',

  // Autopilot
  'Searches your regions, builds preview websites and writes the pitches on a schedule. You stay in control of anything that gets sent.': 'Searches your places for your trades every day, builds the previews and writes the letters. You decide what is sent.',
  'Autopilot searches each region for each kind of business you pick, one campaign at a time.': 'Autopilot searches each place for each trade you pick, one after the other.',
  'Writes the pitch emails, in dry run: nothing is sent until you go live.': 'Writes the letters. Nothing is sent until you start for real.',
  'Finds businesses in your regions and checks which have no working website or an outdated one.': 'Finds businesses in your places and checks which have no working website, or an old one.',

  // Setup and system
  'Connect an email sender': 'Connect your mailbox',
  'Improve lead quality': 'Check more businesses for certain',
  'Keep the engine online': 'Keep the engine reachable',
  'AI-written website copy': 'Friendlier preview texts',
  'Let prospects book a call': 'Let them book a call with you',
  'Go live': 'Start for real',
  'Values set here override the engine’s settings file. Keys and passwords are stored encrypted and are never shown again after you save them.': 'Keys and passwords are stored encrypted and never shown again after you save them.',
  'Set here': 'Saved here',
  // Sentences of the older pages, page by page
  'Turn it on to search your regions and build previews on a schedule.': 'Turn it on to search your places and build previews every day.',
  'Start the next due campaigns now': 'Start the next searches now',
  'Campaigns started': 'Searches started',
  'Campaigns today': 'Searches today',
  'Practice emails': 'Practice letters',
  'Add at least one region and one kind of business to the plan, then save it.': 'Add at least one place and one trade to the plan, then save it.',
  'Add at least one region and one kind of business to the plan first.': 'Add at least one place and one trade to the plan first.',
  'Autopilot is on. It starts the first due campaign within a minute or two.': 'Autopilot is on. It starts the first search within a minute or two.',
  'Autopilot is paused. Running campaigns finish what they started.': 'Autopilot is paused. Running searches finish what they started.',
  'Add regions and kinds of business above; every combination becomes a campaign here.': 'Add places and trades above; each pair becomes a search here.',
  'What autopilot does appears here: campaigns started and finished, pitches written, and anything that held it back.': 'What autopilot does appears here: searches started and finished, letters written, and anything that held it back.',
  'Add a region': 'Add a place',
  'Regions in the plan': 'Places in the plan',
  'For example: Austin, TX · Travis County, TX · 78701. Each region is searched for each kind of business below.': 'For example: Austin, TX · Travis County, TX · 78701. Each place is searched for each trade below.',
  'Businesses per campaign': 'Businesses per search',
  'The most businesses one campaign looks at.': 'The most businesses one search looks at.',
  'New campaigns per day': 'New searches per day',
  'Campaigns at the same time': 'Searches at the same time',
  'Search a region again after': 'Search a place again after',
  'Write the pitches when a campaign finishes': 'Write the letters when a search finishes',
  'Runs the pitch in dry run, or live once you have gone live.': 'In practice mode they are only written. Once you have started for real they wait for your approval, unless you skip it below.',
  'Approve messages automatically': 'Send without my approval',
  'Skips your review of each batch.': 'Skips your look at each batch.',
  'That region is already in the plan.': 'That place is already in the plan.',

  'Loading campaign…': 'Loading the search…',
  'Campaign unavailable': 'This search cannot be shown',
  'Could not load the campaign.': 'Could not load this search.',
  'Pitches from this campaign default to dry run': 'Practice mode: nothing is sent',
  'This campaign may send live outreach': 'This search may send for real',
  'The campaign stopped with an error': 'The search stopped with an error',
  'Campaign no longer exists': 'This search no longer exists',
  'This campaign has no leads.': 'This search has no leads.',
  'Cancel this campaign?': 'Stop this search?',
  'Discovery, verification and preview building stop, and so does this campaign’s outreach: approved messages are not sent and call outcomes are refused. Leads found so far are kept, and you can resume later.': 'The search stops, and so do its letters and calls: approved letters are not sent. The leads found so far are kept, and you can go on later.',
  'Cancel campaign': 'Stop the search',
  'Campaign cancelled.': 'Search stopped.',
  'Campaign resumed.': 'The search goes on.',
  'Leads in this campaign': 'Leads of this search',
  'Leads across all campaigns': 'Leads of all searches',
  'Provider spend': 'Paid services',
  'Discovery sources': 'Where they were found',
  'Openstreetmap': 'OpenStreetMap',
  'Call tasks': 'Calls to make',
  'your campaigns': 'your searches',
  'No campaigns yet': 'No searches yet',
  'Turn on autopilot to start campaigns for you, or start one by hand.': 'Start one with a trade and a town, or let Autopilot do it.',
  'No campaigns match this filter.': 'No searches match this filter.',
  'The campaign could not be started.': 'The search could not be started.',
  'Show campaigns': 'Show searches',
  'Refresh campaigns': 'Refresh the searches',
  'Campaign sections': 'Parts of this search',
  'Outreach sections': 'Letters or calls',
  'Nothing is sent to any business: pitches are written and logged only. Untick to allow live outreach for this campaign; each live run still asks for confirmation.': 'Letters are written for you to read. Nothing is sent. Untick to allow sending for real in this search; you are asked again each time.',

  'the API address': 'the engine’s address',
  'Enter the API address, for example http://localhost:8000.': 'Type your engine’s address, for example 12-34-56-78.sslip.io.',
  'Could not reach the API.': 'Your engine did not answer. Check your internet connection, then try again.',
  'The API rejected the request.': 'The engine did not accept this. Reload the page and try again.',
  'The API needs a valid token.': 'This browser’s key is not valid any more. Connect it again with a new pairing code.',
  'The API refused access.': 'The engine refused this. Connect this browser again with a new pairing code.',

  'campaign started': 'search started',
  'campaigns started': 'searches started',
  'campaign finished': 'search finished',
  'campaigns finished': 'searches finished',
  'business worth pitching found': 'business worth contacting found',
  'businesses worth pitching found': 'businesses worth contacting found',
  'Practice mode (dry run) is on, so approved messages are only logged, never sent.': 'Practice mode is on: approved letters are only noted, never sent.',
  'Practice mode (dry run) is on. Switch it off below when everything else is ready.': 'Practice mode is on. Switch it off below when everything else is ready.',
  'Connect your own mailbox (SMTP) to send pitches. Resend only sends the welcome email, because its rules forbid cold email.': 'Connect your own mailbox to send letters. Resend only sends the welcome email to customers who paid, because its rules forbid letters to strangers.',
  'Approval is switched off (Safety switches): every pitch is sent without your review.': 'Approval is switched off (Safety switches): every letter is sent without your look at it.',

  'QA summary': 'Quality check in detail',
  'No QA summary.': 'No details of the quality check.',
  'Only the free checks (web index, guessed domains) found nothing. That is not proof of no website: check before you pitch. The pitch wording stays neutral.': 'Only the free checks found nothing. That is no proof: search the name before you contact them. The letter does not claim that they have no website.',
  'How sure the verifier is that the outdated site is this business\'s own.': 'How sure the check is that the old website is really theirs.',
  'Previews are built for verified leads that have no website.': 'Previews are built for checked businesses without a working website.',
  'This version did not pass QA.': 'This version did not pass the quality check.',
  'Shown from this API without scripts. The new-tab link opens the address that pitches use.': 'A picture of the page. The link opens the page itself, as the business sees it.',
  'Same business in other campaigns': 'The same business in other searches',
  'Another campaign': 'Another search',
  'No verification evidence recorded yet.': 'No checks noted yet.',
  'No outreach for this lead yet.': 'No letter or call for this business yet.',
  'Own index': 'Free list of websites',

  'Run a pitch to generate outreach for leads with a preview and a contact.': 'Letters are written for businesses with a preview and a contact.',
  'Live sending is turned off (dry run is on).': 'Practice mode is on: nothing is sent.',
  'Dry run: messages are written and logged, nothing is sent and no provider is contacted.': 'Practice mode: letters are written for you to read. Nothing is sent.',
  'Switch to live outreach?': 'Send for real?',
  'Sends still respect suppression, the send window, the daily caps and per-batch approval.': 'The do-not-contact list, the sending hours, the daily limit and your approval still count.',
  'Live pitch run finished.': 'Done: sent for real.',
  'Dry-run pitch finished.': 'Done: the letters are written.',
  'The pitch run failed.': 'The letters could not be written. Try again in a minute.',
  'Live pitch run complete': 'Done: sent for real',
  'Dry-run pitch complete (nothing was sent)': 'The letters are written (nothing was sent)',
  'Approved messages are sent by the next live pitch run or scheduled send.': 'Approved letters go out within your sending hours.',
  'While dry run is on, approved messages are only logged, never sent.': 'In practice mode approved letters are only noted, never sent.',
  'The pipeline adds a call task as soon as a lead with a preview and a phone number, but no usable email, is enriched.': 'A business with a preview and a phone number, but no email, is put on this list by itself.',
  'Businesses with a phone but no usable email get a call task. Nothing is dialed automatically: call the business, then record what happened.': 'Businesses with a phone number but no email. Nothing is dialled for you: call them, then note what happened.',
  'Dry run: do not call. Run a live pitch to turn this into a workable call with your business details.': 'Practice: this text is for you to read. To note real calls here, finish Setup and start for real.',
  'The phone number is added to the suppression list and the lead is disqualified as opted out. This cannot be undone from the dashboard.': 'The number goes on the do-not-contact list and the business is set aside. This cannot be taken back here.',
  'Messages appear here once autopilot or a pitch writes them.': 'Letters appear here once they are written.',
  'Manual call': 'Call by hand',

  'Autopilot is on and starts your first campaign at its next run. You can also start it right now from the Autopilot page.': 'Autopilot is on and starts your first search soon. You can also start it now on the Autopilot page.',
  'Your plan is ready. Turn on autopilot and it starts finding businesses, in dry run, so nothing is sent.': 'Your plan is ready. Turn on autopilot and it starts finding businesses. Nothing is sent in practice mode.',
  'Pick the areas and kinds of business you want, then turn on autopilot. Everything runs in dry run until you go live.': 'Pick your places and trades, then turn on autopilot. Nothing is sent until you start for real.',
  'Start one campaign': 'Start one search',
  'Autopilot is working on a campaign right now.': 'Autopilot is working on a search right now.',
  'Real pitches only': 'Real letters and calls only',
  'Recorded discovery and verification costs. Not a complete provider bill; overlaps with tracked API costs.': 'What finding and checking cost, as noted here. Not a bill.',
  'Budget accounting, not an invoice. Includes reservations and unknown outcomes; do not add to discovery costs.': 'How much of your daily budget is used. Not a bill.',
  'No provider entries': 'No paid lookups',
  'Your funnel fills in as soon as the first campaign finds businesses.': 'This fills in as soon as the first search finds businesses.',
  'worth pitching': 'worth contacting',
  '100% of worth pitching': '100% of worth contacting',
  'Once campaigns run, the best kinds of business and regions show here.': 'Once searches have run, the best trades and places show here.',
  'Unnamed region': 'Place without a name',

  'Walk one pretend business, which is you, through every stage of a sale: its demo website, the pitch email, their reply, their payment and delivery. It runs in practice mode: nothing is sent to anyone and no money moves.': 'Play one whole sale with yourself as the customer: the preview, the letter, the answer, the payment and the delivery. Nothing is sent to anyone and no money moves.',
  'Building the demo website, finding the contact details and writing the pitch email. This takes a few seconds.': 'Building the preview, finding the contact details and writing the letter. This takes a few seconds.',
  'Next: send the pitch': 'Next: send the letter',
  'The pitch email': 'The letter',
  'The pitch email is written and waiting for your approval, just as a real one would. Read it below, then send it. In practice mode it is recorded, not delivered.': 'The letter is written and waits for your approval, as a real one would. Read it below, then send it. In practice mode it is noted, not delivered.',
  'Pretend to be the business owner replying to the pitch. The reply goes through the same handler a real reply email does, which reads what they want.': 'Now play the business owner who answers. The engine reads the answer as it reads a real one.',
  'This removes the test business, its demo website, its practice emails and its test payment. Your real campaigns are not touched.': 'This removes the test business, its preview, its practice letters and its test payment. Your real searches are not touched.',

  'You can go live whenever you are ready.': 'You can start for real whenever you are ready.',
  'You are in dry run: practise safely while you finish the steps below.': 'Practice mode is on: try everything safely while you finish the steps below.',
  'Before you can go live': 'Before you can start for real',
  'Finish setup to go live': 'Finish Setup to start for real',
  'You are live. Approved pitches are now emailed to businesses.': 'You send for real now. Letters you approve are emailed to businesses.',
  'Back in dry run. Nothing is sent until you go live again.': 'Practice mode is on again. Nothing is sent.',
  'Practice mode (dry run) is on': 'Practice mode is on',
  'Approved pitches are emailed to businesses within your send window and daily limit.': 'Letters you approve are emailed within your sending hours and your daily limit.',
  'Needed to go live': 'Needed to start for real',
  'Needed to go live · Needed to send email': 'Needed to start for real and to send letters',
  'Go live and send real emails?': 'Start for real and send real letters?',
  'From now on, approved pitches are really emailed to businesses, with your name, business and postal address in the footer.': 'From now on, letters you approve are really emailed to businesses, with your name, business and postal address below them.',
  'Sent emails cannot be recalled. You can switch back to dry run at any time.': 'A sent letter cannot be called back. You can return to practice mode at any time.',
  'Anyone who unsubscribed, opted out or is on your suppression list is never contacted.': 'Anyone who asked you to stop is never contacted.',
  'Autopilot approves the pitches it writes, so they are emailed to businesses without you reading them first.': 'Autopilot approves the letters it writes, so they are emailed to businesses without you reading them first.',
  'The send window, daily limit, opt-outs and suppression list still apply. You can turn automatic approval off on the Autopilot page at any time.': 'The sending hours, the daily limit and the do-not-contact list still count. You can turn this off on the Autopilot page at any time.',
  'With this on and live sending turned on, emails go out without you reading them first. The send window, daily limit, opt-outs and suppression list still apply.': 'With this on, letters go out without you reading them first once you have started for real. The sending hours, the daily limit and the do-not-contact list still count.',
  'Go live without review': 'Start for real without review',
  'Still in practice mode. Before you can go live:': 'Still in practice mode. Before you can start for real:',
  'Lets the engine send your pitches and follow-ups once you go live, and stop at once for anyone who bounces, complains or unsubscribes.': 'The engine sends the letters you approve from your mailbox, and stops at once for anyone who asks it to.',
  'The engine then finds businesses, builds their previews and pitches them on its own, every day.': 'The engine then finds businesses, builds their previews and writes the letters by itself, every day.',
  'Optional. Without a web-search key, businesses are checked with the free checks (the engine\'s own web index and the websites it guesses) and leads found that way are marked for your review; pitches only say a preview was built. A key adds a web search, so a pitch can also say no website was found.': 'Optional. Without it, businesses are checked with the free checks, and you look up the unsure ones yourself. With it, a web search checks each one, and a letter may say that no website was found.',
  'Optional. Without a web-search key the engine checks businesses with its free checks, and pitches only say a preview was built. A key adds a search, so a pitch can also say no website was found.': 'Optional. Without it, businesses are checked with the free checks. With it, a web search checks each one, and a letter may say that no website was found.',
  'Connect one way to send email. Resend is the easiest; any SMTP mailbox works too. Nothing is sent while Practice mode (dry run) is on.': 'Your own mailbox sends the letters you approve. Nothing is sent while practice mode is on.',
  'These keep you safe while you set things up. Leave Practice mode (dry run) on until Setup says you are ready.': 'These keep you safe while you set things up. Leave practice mode on until Setup says you are ready.',
  'Get a message on your phone or in your chat app when a prospect replies, a customer pays or something needs you.': 'Get a message on your phone or in your chat app when a business answers, a customer pays or something needs you.',
  'Dry run (nothing is sent)': 'Practice (nothing is sent)',
  'Jobs run': 'Work is done',
  'Scheduler': 'Clock',

  'Add at least one region, for example your own city.': 'Add at least one place, for example your own town.',
  'Your engine is older than this dashboard and has no autopilot yet. You can still start campaigns by hand from Campaigns.': 'Your engine is older than this dashboard and has no autopilot yet. You can still start searches yourself.',
  'Autopilot is on, in dry run. The first campaign starts within a minute or two.': 'Autopilot is on, in practice mode. The first search starts within a minute or two.',
};

/** Whole sentences with a number or a name in them: [pattern, text]. $1, $2 are the parts kept. */
export const PATTERNS = [
  [/^Campaign started: (.+)$/, 'Search started: $1'],
  [/^Campaign finished: (.+)$/, 'Search finished: $1'],
  [/^Campaign stopped with a problem: (.+)$/, 'Search stopped with a problem: $1'],
  [/^Practice email for (.+) \(dry run: nothing was sent\)$/, 'Practice letter for $1 (nothing was sent)'],
  [/^Found a business with no website: (.+)$/, 'No website found so far: $1'],
  [/^(\d[\d,]*) setup steps left before you can go live$/, '$1 setup steps left before you can start for real'],
  [/^(.+)\. These are practice emails \(dry run\): approving them sends nothing\.$/, '$1. These are practice letters: approving them sends nothing.'],
  [/^1 emails? (?:is|are) waiting for your approval$/, '1 letter is waiting for your approval'],
  [/^(\d[\d,]*) emails are waiting for your approval$/, '$1 letters are waiting for your approval'],
  [/^1 businesses to call$/, '1 business to call'],
  [/^Dry run · (.+)$/, 'Practice · $1'],
  [/^Started (\d+) campaigns?\.$/, 'Searches started: $1.'],
  [/^Real pitches only\. (.+) practice pitches \(nothing sent\) are not counted\.$/, 'Real letters and calls only. $1 practice ones (nothing sent) are not counted.'],
  [/^Reply rate (.+) · close rate (.+) · preview rate (.+?)(?: · (.+) practice pitches \(nothing sent\) not counted)?$/, 'Answers $1 · sales $2 · previews $3'],
  [/^(.+) previews · (.+) pitched · (.+) replies$/, '$1 previews · $2 contacted · $3 answers'],
  [/^(.+) previews · (.+) pitched$/, '$1 previews · $2 contacted'],
  [/^(.+)% of worth pitching$/, '$1% of worth contacting'],
  [/^practice emails? written \(dry run\)$/, 'practice letters written'],
  [/^Confidence: (\d+) of 100$/, 'How sure: $1 of 100'],
  [/^Commercial score: (\d+) of 100$/, 'Sales potential: $1 of 100'],
  [/^Showing (.+) of (.+) call tasks?$/, 'Showing $1 of $2 calls'],
  [/^The API failed \((.+)\)\.$/, 'The engine had a problem ($1). Try again in a minute.'],
  [/^Evidence \((\d+)\)$/, 'What was checked ($1)'],
  [/^(.+) is not pitched again\.$/, '$1 is not contacted again.'],
  [/^Show (?:discovered|verifying|worth pitching|preview built|enriched|outreach queued|pitched|replied|closed|disqualified) leads$/, 'Show these leads'],
  [/^(\d[\d,]*) awaiting verification$/, '$1 still to check'],
  [/^(\d[\d,]*) ready to pitch$/, '$1 ready to contact'],
  [/^(\d[\d,]*) awaiting a reply$/, '$1 waiting for an answer'],
  [/^(.+); and (\d+) more\. Until then, outreach runs as a dry run\.$/, '$1; and $2 more. Until then nothing is really sent.'],
  [/^(.+)\. Until then, outreach runs as a dry run\.$/, '$1. Until then nothing is really sent.'],
];

/** The text to show instead of a text of the older pages (the same text when there is nothing to change). */
export function plain(text) {
  const core = text.trim();
  if (!core) return text;
  let out = Object.prototype.hasOwnProperty.call(PLAIN, core) ? PLAIN[core] : null;
  if (out === null && core.length > 8 && core.length < 600) {
    const rule = PATTERNS.find(([pattern]) => pattern.test(core));
    if (rule) out = core.replace(rule[0], rule[1]);
  }
  if (out === null) out = core;
  out = words[out] || words[core] || out;
  return out === core ? text : text.replace(core, () => out);
}

const SPOKEN = ['aria-label', 'placeholder', 'title', 'data-label'];
// Names, letters and what a business wrote are never changed.
const SKIP = 'code,pre,textarea,script,style,svg,blockquote,.prose-pre,[data-raw]';

function change(node) {
  if (node.nodeType === 3) {
    const next = plain(node.data);
    if (next !== node.data) node.data = next;
    return;
  }
  for (const name of SPOKEN) {
    const value = node.getAttribute(name);
    if (!value) continue;
    const next = plain(value);
    if (next !== value) node.setAttribute(name, next);
  }
}

/** Swap the words in one part of the page now. */
export function sayPlainly(root) {
  if (root.nodeType === 3) {
    if (root.parentElement && !root.parentElement.closest(SKIP)) change(root);
    return;
  }
  if (root.nodeType !== 1 || root.closest(SKIP)) return;
  const walker = document.createTreeWalker(root, 5, {
    acceptNode: (node) => (node.nodeType === 1 && node.matches(SKIP) ? 2 : 1),
  });
  for (let node = root; node; node = walker.nextNode()) change(node);
}

/**
 * Keep the words plain on everything the pages draw from now on. The observer runs before the next
 * paint, so the technical word is never seen. A plain text is not itself a key, so it settles at once.
 */
export function watchWords(root) {
  const seen = new MutationObserver((records) => {
    for (const record of records) {
      if (record.type === 'characterData') sayPlainly(record.target);
      else for (const node of record.addedNodes) if (node.isConnected) sayPlainly(node);
    }
  });
  seen.observe(root, { childList: true, subtree: true, characterData: true });
  return seen;
}
