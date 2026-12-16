# Supervised pilot plan

Written 2026-12-16. The goal is not revenue yet: it is the first real answer to *do US tradespeople reply to,
and buy, a truthful priced website offer from us?* Everything here keeps practice mode as the default, approval
on for every first pitch, US-only outreach, no paid search, no cold SMS and no auto-dialing.

## Where the inventory comes from

| Source | Pitchable now | With email | With phone | Notes |
|---|---|---|---|---|
| Live VPS (Austin pest control, 2026-12-07) | 7 (2 no-site, 2 broken, 3 parked) | 0 | 7 | 5 already queued as call tasks |
| Legacy evidence store on this PC (6 Ohio metros, verified 2026-11-29) | 365 (316 poor site, 46 no site, 3 dead listed site) | 90 (70 poor site, 19 no site, 1 dead) | 365 | 23 poor-site plumbing/electrical/HVAC/roofing/auto with email |

The Austin campaign alone cannot run an email pilot. The Ohio leads can, once they are re-checked by the current
engine: their verdicts are 17 days old and the engine holds any first pitch whose website check is over 21 days old.

## Arms

- **Email arm:** the 50 highest-ranked poor-site Ohio leads with an email address, plumbing, electrical, HVAC,
  roofing and auto repair first. The pitch offers a redesign; it never says "you have no website".
- **Call arm (optional, needs a US phone number):** up to 25 owner calls to no-site Ohio leads, plus the 5 Austin
  call tasks. Manual calls only, US business hours (16:00–24:00 Athens time).
- Restaurants and general contractors are left out.

## One offer, stated up front

**Chosen 2026-12-16: `care`, $99/month with no setup fee** (`OFFER=care`, the default). One offer for the whole
pilot; do not test offers at this size (50 pitches cannot separate 1% from 2%). The price and what is included
appear in the first email, the last follow-up, the preview's claim bar and the claim page.

| Offer (already in `wse/config.py`) | Price | For |
|---|---|---|
| `starter` "Launch site" | $499 once | lowest commitment, no recurring revenue |
| `growth` "Site + hosting & updates" | $999 + $49/month | most revenue per sale, biggest first ask |
| `care` "Managed site, no setup fee" | $99/month | lowest first ask, recurring |

## Built for the pilot (code, no cost)

| Item | How to use it |
|---|---|
| Import the Ohio leads | On this PC: `python -m wse.app.cli legacy-export --out ohio.json` (336 records). On the VPS: copy it to the engine's `/data/imports/`, then one campaign per trade with `--region "-84.82,38.40,-80.52,42.33" --profession plumber --limits '{"sources": ["import"], "import_file": "ohio.json", "allow_large_region": true}'`. Every business is verified again; nothing is fetched to find them. |
| Price everywhere | `OFFER` (default `care`): first email, last follow-up, claim bar and claim page. Preview QA accepts only that price. |
| Follow-ups | 3 touches: day 0, day 4, day 10. The last says it is the last. |
| Preview views | A person's view of a pitched preview is counted (once per hour; bots, scanners and the first 10 minutes after a send are not). Two different hours puts "call now" at the top of the attention list. |
| Pilot report | `python -m wse.app.cli pilot-report` or `GET /api/pilot-report`: live funnel per channel with 95% intervals, owner minutes, spend and which stop rule applies. Log your minutes on each lead page ("Log my time"). |

## Owner setup (in parallel)

1. Choose the offer.
2. A separate domain and mailbox for pitches (never your main one), with SPF, DKIM and DMARC, and IMAP access.
3. Your name and a valid postal address for the email footer (a PO box or mail-forwarding address is fine).
4. Stripe: one test-mode purchase end to end, then live keys.
5. Label the lead-accuracy worksheet from `audit-export` (about 45 businesses, 1–2 hours); the go-live gate needs
   at least 30 decided no-site labels and 5 known-site controls.
6. Download one encrypted backup to this PC and save its passphrase in your password manager.
7. Optional: a US phone number for the call arm.

## Timeline

| When | What |
|---|---|
| Days 1–5 | Build items 1–5; owner setup 1–6; import and re-verify Ohio leads on the VPS |
| Days 6–7 | Audit labelled and scored; Stripe test purchase; deploy; go-live gates all clear |
| Days 8–14 | First pitches in approved batches under warm-up (5, 10, 15 … per day); calls if the call arm runs |
| Days 15–38 | Follow-ups and replies; evaluate on day 30 after the first send |

## Stop rules (agreed before the first send)

**Stop at once:** any spam complaint; more than 2 bounces in the first 20 sends; any complaint about a preview;
an opt-out not honoured within 1 business day; any send the approval step did not cover.

**Day 30 decision (email arm):**

| Result from 50 first pitches | Decision |
|---|---|
| 0 positive replies | Stop this arm. Either change one thing (the offer) and run 50 more once, or freeze. |
| 1–2 positive replies, no sale | Run 50 more with the same offer and segment. |
| 3+ positive replies or 1+ sale | Expand to the other 20 emailable Ohio poor-site leads and a second metro set. |

Also stop if owner time exceeds 60 minutes per positive reply: the engine exists to save that time.

## What the pilot cannot tell us

At 50 pitches a 2% reply rate and a 6% one look alike (0 positive replies still leaves up to about 7% possible).
The pilot can show the offer is dead, or that it works well enough to measure properly; it cannot measure a close
rate or profit. No pipeline value is quoted until real payments exist.
