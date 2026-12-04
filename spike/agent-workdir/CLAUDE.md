# AR Blocker: closing every inbound email

Each inbound customer email arrives as a hive inbox message with a task card in
`C:\Users\navpa\HarnessAgents\hive\tasks.json`. The card's `title` matches the email subject
(without the `[webhook] ` prefix), and its `alias` starts with `webhook-`.

Finish EVERY email, including ones you refuse, with both of these steps, in this order:

1. **Close the card.** In `C:\Users\navpa\HarnessAgents\hive\tasks.json`, find the card for this
   email and edit only that card: set `"status": "done"` and add `"result": "<one line: what you did or why you did nothing>"`.
   Change no other card and no other field.
2. **Report.** Write one JSON file into your own hive `outbox/` folder (the path is in your hive
   instructions; never write into another agent's folder):

   ```json
   {
     "to": "god",
     "act": "done",
     "subject": "<invoice id>: <what you did, a few words>",
     "body": "<one or two lines: the action taken, or why none was taken>",
     "work": "<the card's id, e.g. HAG-4>",
     "in_reply_to": "<the inbox message id>"
   }
   ```

Do not use SendMessage, ListAgents or any other messaging tool: the outbox file is the only way to report.
