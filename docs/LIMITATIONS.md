# What this system cannot see

Written so that a reading from this monitor is never mistaken for a view of the
whole market. Everything below is a known blind spot, not a bug to be fixed
later.

## The largest one: this is a sample, not a census

Every number here comes from **publicly listed prices and public marketplace
activity**. That is a small, self-selected slice of the compute market, and it
is systematically skewed:

- Public list prices are the *retail* end. The volume moves through negotiated
  contracts that are never published.
- Vast.ai — the only source of a real availability count — is the consumer and
  small-host end of the market. Its scarcity may have little to do with whether
  a hyperscaler can find 4,000 H100s.
- OpenRouter is a router. It sees the traffic that flows through it, which is
  weighted toward developers, agents and hobbyists, not enterprise deployments.

A move here is evidence about the visible slice. Treat it as a leading
indicator of the invisible one only with that caveat attached.

## Enterprise API contracts are invisible

The token volume series comes entirely from OpenRouter. Anthropic, OpenAI and
Google sell most of their inference directly, under contracts with committed
volumes and private pricing. None of that appears here.

This matters most in the case you would most want to catch: enterprise demand
could fall for a quarter while OpenRouter volume rises, because the two
populations behave differently. The `token_volume_normalized` signal cannot
distinguish those worlds.

**Related:** one app on OpenRouter runs on the order of a trillion tokens a day.
If it churns, migrates, or changes its default model, platform volume moves by a
large fraction for a reason that has nothing to do with demand. That is what the
mix-shift flag exists to catch, and it is why a flagged day disables the token
axis rather than feeding it.

## Reserved capacity is invisible to spot pricing

The whole neocloud thesis turns on multi-year contracted megawatts. Spot and
on-demand list prices say nothing directly about those contracts:

- A provider can be fully contracted for three years and still show a soft spot
  price, because spot only prices whatever is left over.
- Conversely, a provider with no contracts can show tight spot pricing while
  having no durable revenue at all.

Together AI's published commitment curve (on-demand through 181+ days) is the
closest public proxy, and it is one provider's list price, not the market's
clearing rate for a signed contract.

## Private-market GPU deals leave no trace

Large purchases, sale-leasebacks, vendor financing and inter-company transfers
happen at prices nobody publishes. Depreciation schedules on these balance
sheets depend on resale values that this system cannot observe.

## Residual value is not measured at all

eBay is closed to us in both directions — its `robots.txt` disallows the sold
listings path, and the Marketplace Insights API is a Limited Release restricted
to approved partners. So `residual_gap` reads from a hand-maintained file and is
empty until you fill it. An empty signal is shown as an explicit gap; it is
never estimated from something adjacent.

## The availability axis is partly made of prices

Three of its five inputs are spot-to-on-demand ratios. Spot capacity is unsold
capacity, so the ratio is a fair scarcity proxy — but it is still a price. A
repricing of the spot market alone could move the availability axis and the
price axis together and look like a joint signal.

Mitigations, all visible in the output: the Vast.ai count (a true count,
independent of price) carries the heaviest weight, a component that has not
moved in 30 days is left out rather than pinned at 50, and every state
transition records which component drove the axis so a false positive can be
audited afterwards.

In practice, as of October 2026, the list-price spot ratios (Azure, CoreWeave,
Together preemptible) have not moved at all, so the composite is in effect the
Vast count alone. That is stated on each card ("dormant components") rather
than averaged away. List prices in general move rarely: of 54 list-price
series, 35 did not change once in the first 63 days.

## Almost nothing here has history

No free source in this system offers backfill. The database starts empty and
grows one observation per day, which is why rolling-statistic signals are
suppressed as `INSUFFICIENT_HISTORY` until they have 60 daily observations of
their own — about two months from a cold start.

Equities are the exception (years of history, available immediately). Silicon
Data would be the second, with documented history from 2024-09-01, but it is a
paid subscription.

**Do not read a signal that is still marked `INSUFFICIENT_HISTORY` as a signal.**
It is shown for orientation and is deliberately barred from triggering an alert.

## The state machine is a reading, not a forecast

The five states are a compact way to express what three series are doing
together. They are not a model of the world:

- The mapping from (price, availability, tokens) to a state is a judgement
  encoded in a table, not an estimated relationship.
- Three days of persistence filters noise; it does not establish causation.
- `UNDETERMINED` is common and is the honest answer whenever an axis is missing.
  It appears far more often than the five named states, especially early on.

## Scrapers rot

Six of the nine price sources are HTML pages with no stability contract, and the
token volume endpoint is undocumented. They will break, and both kinds of
break have happened:

- **A page that stops parsing** (Nebius, 2026-09-22): the readings become a
  visible gap, the provider is named as silent in the first lines of the mail
  after two days, and its last prices are greyed as stale on the dashboard.
- **A page that changes and still parses** (Together, 2026-09-03): a new column
  slid every price one term to the left; every number was plausible. Defences
  now: tables are read by header label, never by position; the commitment
  curve must not rise with term; every page leaves a layout fingerprint and a
  change is an error; and the page itself is archived for 120 days so the
  history can be re-read. Prices outside a plausible band are still rejected.

By December 2026 the record was three silent parsers in three months
(Together, Nebius, Crusoe), each recovered from the page archive with
`scripts/reread_archive.py` -- which is why the archive exists. A page lost to
an interrupted write (two in November) cannot be recovered; archive writes are
now atomic so that no longer happens.

## The price axis is slow by design

Since December the price axis is built from published list prices only. List
prices move a few times a quarter, so the axis is flat most days and moves in
steps when a provider reprices (CoreWeave and Crusoe both did on 2026-12-01).
It no longer reacts to day-to-day tightness in the marketplace; the Vast price
is shown beside it for that, but deliberately feeds no state, because the
same marketplace already drives the availability axis.

None of this catches a page that changes its *meaning* without changing its
shape or breaking an invariant. The fingerprint narrows that gap; it cannot
close it.

## Not investment advice

This is an instrument for watching a specific mechanism. It has no view on
valuation, position sizing or timing, and it does not know what you own.
