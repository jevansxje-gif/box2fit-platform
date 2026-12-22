# Brief: card link for someone else who pays

Date: 2026-12-22 · Size: medium · Project: boxing gym membership platform (Flask, SQLAlchemy, Stripe)

## Goal
Let gym staff send the secure card link straight to another person (for example a child's other parent) who will pay for a membership, without changing the account holder's email or phone.

## Who it is for
Front desk staff, and the person paying.

## Hard rules
- An old saved card must never be charged because the new payer opened or finished a link.
- The payer sees the amount, how often it repeats, and the first charge date before agreeing.
- The payer never sees the account holder's email, phone or saved cards.
- The account holder keeps the account, login, class reminders and waivers.
- The email is about a requested payment. It carries no marketing and gives no marketing consent.

## What exists now
- The member page has "Send card update link". It goes to the account holder only.
- That link saves a card. With no live membership, the person must then press two more buttons to start one. People stop too early.
- The separate membership link starts the membership straight away if any card is already saved, even an old one.
- A new membership first charges 48 hours after it starts, or on a later agreed date.
- Saving a card makes it the default on all live memberships. If one is past due, the overdue amount is charged at once.
- The notice before the first charge and the failed-payment email go to the account holder only.
- Trigger case: a card failed, Stripe cancelled the membership, and the other parent now wants to pay.

## Done means
- Staff enter a name, an email and an optional phone on the member page, and the link goes to that person.
- A cancelled membership restarts on the new card in one step.
- A live membership moves to the new card.
- The payer gets the notice before the first charge and any failed-payment email.

## Out of scope
- Editing the account holder's email or phone.
- Splitting one membership between two payers.
- A login for the payer.

# Plan A

## Approach
Add a "Someone else is paying" form to the member page. It sends a signed link that expires in 14 days. The link names the child, the payer and the optional first charge date. One page handles both cases: restart a membership, or change the card on a live one.

## Changes
| Area | Change |
|---|---|
| Member page | Form: name, email, phone (optional), which child (if more than one), first charge date (optional, shown when there is no live membership). A confirm box repeats the recipient. The result says what was really sent, by email and by text. |
| Signed link | New link type holding account, child, payer details, charge date and issue time. It cannot be used as any existing link type. |
| Payer page, no live membership | Shows the child's first name, monthly price with tax (family rate if it applies), first charge date and cancellation terms. One button: "Save card and start membership". An already saved card is ignored. |
| Payer page, live membership | Says future payments move to this card. If a payment is overdue, it shows that amount and says it is charged today. |
| Return from Stripe | The server fetches the card setup from Stripe. It must have succeeded, belong to this Stripe customer, and carry this link's own ID. Only then is the card made default and the membership started on it. |
| Reuse guard | The link will not start a membership if one was created for that child after the link was issued. Reloading, or reopening an old link after a later cancellation, starts nothing. |
| Database | Payer name, email and phone added to the Stripe customer record (all optional). Filled in only once the payer's card is saved. Cleared if the account holder later saves their own card. |
| Emails | New payer link email. The notice before the first charge and the failed-payment email also go to the payer, whose copy uses the payer link. The account holder still gets theirs. |
| Member page | Shows "Paid by [name]" beside the card on file. |

## Tests that prove it works
- The link goes to the payer; the account holder's email and phone do not change.
- With an old card saved, opening the link starts nothing and charges nothing.
- A successful setup starts one membership on the new card, with the right price and date.
- A failed setup, another customer's setup, or a setup from another link starts nothing.
- Reloading the success page does not start a second membership.
- An old link reopened after a later cancellation does not restart it.
- A live membership moves to the new card with no second membership.
- An overdue amount is shown before the card is saved.
- The payer page source does not contain the account holder's email or phone.
- Notices go to both people; payer details clear when the account holder saves a card.
- The full existing test suite passes.

## Risks and how they are handled
- Link sent to the wrong person: the confirm box repeats the address and the link expires. Someone holding it can only add their own card.
- Two memberships from a double click: the server checks for a live one under a database lock, and the Stripe request uses a repeat-safe key.
- The Stripe webhook also saves the card and may arrive first: starting depends on the verified setup for this link, not on "a card is saved".
- Parents in conflict: the payer's notice keeps the one-click cancel link, because it is their card. The account holder is emailed if it is used.
- Texts may be switched off for this message type: staff are told the text was not sent.

## Open questions for Joey
- None that block the build. Default: the payer gets payment notices as well as the account holder.
