# Decision: card link for someone else who pays

Date: 2026-12-22 · Critic verdict: Rework · Joey agreed with the recommendations.

## Chosen plan
Plan A, reworked. Account holder, member and payer are three separate roles. The biggest change:
**every payer gets their own Stripe customer**, and the payer belongs to one membership, not to the account.

## Critic points
| # | Point | Accepted? | Change made |
|---|---|---|---|
| 1 | A payer's card could pay for siblings | Yes | The card sits on the payer's own Stripe customer and is set on one subscription only. |
| 2 | An old card could still be charged | Yes | The payer's Stripe customer never holds the account holder's cards. The new subscription names the new card. |
| 3 | The webhook could collect old debts | Yes | The existing automatic collection skips payer memberships and never sees payer cards. |
| 4 | Consent must show amount, frequency, dates | Yes | All shown before the button. What was agreed, when, and from which address is stored. |
| 5 | Old links could be reused | Yes | Single use. Sending a new link cancels the last. Staff can cancel or resend. |
| 6 | A second payer could overwrite the first | Yes | Payer details live on their own record, tied to the membership. |
| 7 | Personal details in the web address | Yes | Random token. Only its hash is stored on the link record. |
| 8 | Things may change after sending | Yes | Rechecked at agreement and again before anything starts. Any change needs a fresh agreement. |
| 9 | Payer should not cancel the membership | Yes | "Stop paying" ends card authority only. The membership stays until the paid time runs out. Account holder and gym are emailed at once. |
| 10 | First charge date may have passed | Yes | Worked out when the page opens. Never under 48 hours away. |
| 11 | Browser closed too early | Yes | The Stripe webhook finishes the job too, through the same single-run step. |
| 12 | Account holder could use the payer's card | Yes | Separate Stripe customer. |
| 13 | Failed-payment email could leak details | Yes | Payer has their own templates. |
| 14 | Wrong recipient | Yes | Cancel and resend buttons. |
| 15 | Payer added to marketing | Yes | Payers are not user records, so no list or export includes them. |
| 16 | Family rate changes | Yes | The price agreed is fixed on that subscription. Nothing reprices it automatically. |

## Owner questions, settled
1. A payer is never charged for another child without agreeing separately.
2. A payer can stop paying without cancelling the membership.
3. A payer never takes on an old unpaid amount. It is not shown to them and not collected.

## Changed from Plan A
- Plan A said an overdue amount is charged when a new payer saves a card. Dropped. The only overdue amount a payer is ever asked for is their own missed payment, shown before they agree.

## Not done, for Joey
- Recording an e-transfer against a membership.
- Editing the account holder's email or phone.

## Code review (fresh eyes, two rounds)
Round 1 found 13 problems, mostly crashes part way between Stripe and our database. Round 2 confirmed the
rework and found 6 smaller ones. All fixed, with a test for each except where noted.
- Order is now: create at Stripe, save here, then end the old subscription. Every step can be resumed.
- A daily check (8am, with the payment self-audit) finishes or undoes anything left half done and tells staff.
- A missed payment blocks booking for that member only.

## Known limits
- Never run against real Stripe: there are no Stripe test keys on this machine. The first real use should be
  checked in Stripe before its first charge (always 48 hours or more away).
- When a payer takes over an overdue membership, they start at the end of the current month. The overdue
  month is not collected from anyone automatically.
